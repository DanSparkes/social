#!/usr/bin/env python3
"""Log PII pre-commit hook.
Flags logging calls that interpolate request bodies, credentials, reset tokens,
or the request principal. Identity fields are also flagged when they are
interpolated as an attribute access (``instance.user``, ``obj.user.email``,
``user.username``) because that renders a model repr or raw PII; safe scalars
such as ``user_id`` are allowed. A static message that merely mentions a
sensitive word (e.g. "password reset requested") is allowed: only values that
are actually formatted into the log record are reported."""

import ast
import sys
from collections.abc import Sequence

LOG_METHODS = {
    "debug",
    "info",
    "warning",
    "warn",
    "error",
    "exception",
    "critical",
    "fatal",
    "log",
}

# Dotted chains whose value is a Django request/form payload. Always banned:
# logging them is a leak regardless of where the expression appears.
ALWAYS_PAYLOAD_CHAINS = (
    "request.POST",
    "request.FILES",
    "request.body",
    ".cleaned_data",
)

# Chains that carry request input. Used to classify selections from a payload
# container, so an identity drawn from query parameters is still request-derived
# while a scalar non-identifying parameter can be logged.
PAYLOAD_CONTAINER_CHAINS = (
    *ALWAYS_PAYLOAD_CHAINS,
    "request.GET",
)

# Identifiers that are secrets, credentials, or the request principal on their
# own, independent of provenance.
ALWAYS_BANNED_IDENTIFIERS = frozenset(
    {
        # credentials
        "password",
        "passwd",
        "pwd",
        "confirm_password",
        "new_password",
        "old_password",
        "current_password",
        "encrypted_password",
        "decrypted_password",
        "raw_password",
        # reset tokens / links
        "password_reset_code",
        "reset_password_code",
        "reset_password_link",
        "reset_code",
        "reset_token",
        # request principal
        "principal",
        # form payloads named directly (not only via ``*.x``)
        "cleaned_data",
    }
)

# f-string debug syntax (``f"{x=}"``) prints ``repr(x)``. Model instances render
# their identifying state (``<User: username>``) and dicts render their contents,
# so interpolation is only safe for values that are provably scalar. Anything
# ending in ``_id`` is a database identifier; the remaining names are counters,
# flags, durations, exception objects, and short scalar fields.
DEBUG_SCALAR_NAMES = frozenset(
    {
        "id",
        "status",
        "status_code",
        "count",
        "length",
        "duration",
        "total",
        "index",
        "ordinal",
        "force",
        "stream",
        "mandatory",
        "language",
        "key",
        "stored",
        "expected",
        "e",
        "exc",
        "exception",
    }
)
DEBUG_SCALAR_SUFFIXES = ("_id",)
DEBUG_PAYLOAD_SUFFIX = "_data"

# Request-derived identity fields flagged by the taint rule. ``username`` is
# handled by USER_IDENTIFYING_ATTRIBUTES below instead.
TAINT_IDENTIFIERS = frozenset({"email", "first_name", "last_name"})

# Final attribute names that render a model repr (``instance.user`` ->
# username) or raw identity/PII when interpolated into a log record. Longer
# safe names (``user_id``, ``email_count``, ``*_email_verified``) do not match.
USER_IDENTIFYING_ATTRIBUTES = frozenset(
    {"user", "username", "email", "first_name", "last_name"}
)

# A bare ``user`` local is treated as a leak candidate: it is usually a Django
# ``User`` instance whose ``str()`` renders the username. Scalar identifiers
# must be logged through an explicit id name (``user_id``) instead.
USER_IDENTIFYING_NAMES = frozenset({"user"})

# Parameters that conventionally carry form input, even when the payload object
# itself is not named ``request`` (e.g. ``process(cleaned_data)``).
TAINT_PARAMS = frozenset({"cleaned_data"})

RESET_URL_MARKER = "?token="

REMEDIATION = "log only an event name, a count, or a non-identifying id instead"

REPORT = "report"
CONTAINER = "container"
NO_TAINT = "none"


def _dotted(node: ast.AST) -> str:
    """Return the dotted source path of a Name/Attribute/Subscript/Call chain."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Subscript):
        return f"{_dotted(node.value)}[]"
    if isinstance(node, ast.Call):
        return f"{_dotted(node.func)}()"
    return ""


def _chain_token(path: str, chains: tuple[str, ...]) -> str | None:
    """Return a matching chain token if the dotted path matches one, else None."""
    if not path:
        return None
    for chain in chains:
        if chain.startswith("."):
            if path.endswith(chain):
                return chain[1:]
        elif path == chain or path.endswith(f".{chain}"):
            return chain
    return None


def _identifier_token(name: str, identifiers: frozenset[str]) -> str | None:
    final = name.rsplit(".", 1)[-1]
    return final if final in identifiers else None


def _root_name(path: str) -> str:
    return path.split(".", 1)[0].split("[", 1)[0].split("(", 1)[0]


def _combine(kinds: list[str]) -> str:
    if REPORT in kinds:
        return REPORT
    if CONTAINER in kinds:
        return CONTAINER
    return NO_TAINT


def _is_payload(
    node: ast.AST | None, tainted: frozenset[str], containers: frozenset[str]
) -> bool:
    """True when an expression carries Django request/form payload data."""
    if node is None:
        return False
    if isinstance(node, ast.Name):
        return node.id in tainted or node.id in containers
    if isinstance(node, ast.Attribute):
        if _chain_token(_dotted(node), PAYLOAD_CONTAINER_CHAINS):
            return True
        return _is_payload(node.value, tainted, containers)
    if isinstance(node, ast.Subscript):
        return _is_payload(node.value, tainted, containers)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "pop"}:
            return _is_payload(node.func.value, tainted, containers)
        return False
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(value, ast.FormattedValue)
            and _is_payload(value.value, tainted, containers)
            for value in node.values
        )
    if isinstance(node, ast.BoolOp):
        return any(_is_payload(value, tainted, containers) for value in node.values)
    if isinstance(node, ast.IfExp):
        return _is_payload(node.body, tainted, containers) or _is_payload(
            node.orelse, tainted, containers
        )
    if isinstance(node, ast.BinOp):
        return _is_payload(node.left, tainted, containers) or _is_payload(
            node.right, tainted, containers
        )
    if isinstance(node, ast.Tuple):
        return any(_is_payload(element, tainted, containers) for element in node.elts)
    return False


def _classify_source(
    node: ast.AST | None, tainted: frozenset[str], containers: frozenset[str]
) -> str:
    """Classify what assigning from ``node`` propagates.
    ``REPORT`` marks the target as request-derived (logging it is a leak);
    ``CONTAINER`` marks it as a payload object whose sensitive-key selections
    are leaks while the object itself (or a non-identifying key) is not."""
    if node is None:
        return NO_TAINT
    if isinstance(node, ast.Name):
        if node.id in tainted:
            return REPORT
        return CONTAINER if node.id in containers else NO_TAINT
    if isinstance(node, ast.Attribute):
        path = _dotted(node)
        if _chain_token(path, ALWAYS_PAYLOAD_CHAINS):
            return REPORT
        if _chain_token(path, PAYLOAD_CONTAINER_CHAINS):
            return CONTAINER
        return _classify_source(node.value, tainted, containers)
    if isinstance(node, ast.Subscript):
        container = node.value
        base_payload = _is_payload(container, tainted, containers)
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            key = node.slice.value
            if _identifier_token(key, ALWAYS_BANNED_IDENTIFIERS):
                return REPORT
            if key in TAINT_IDENTIFIERS and base_payload:
                return REPORT
            return NO_TAINT
        return REPORT if base_payload else NO_TAINT
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in {"get", "pop"}:
            container = func.value
            if not _is_payload(container, tainted, containers):
                return NO_TAINT
            if not node.args:
                return REPORT
            key_node = node.args[0]
            if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                if _identifier_token(key_node.value, ALWAYS_BANNED_IDENTIFIERS):
                    return REPORT
                if key_node.value in TAINT_IDENTIFIERS:
                    return REPORT
            return NO_TAINT
        return NO_TAINT
    if isinstance(node, ast.JoinedStr):
        return _combine(
            [
                _classify_source(value.value, tainted, containers)
                for value in node.values
                if isinstance(value, ast.FormattedValue)
            ]
        )
    if isinstance(node, ast.BoolOp):
        return _combine(
            [_classify_source(value, tainted, containers) for value in node.values]
        )
    if isinstance(node, ast.IfExp):
        return _combine(
            [
                _classify_source(node.body, tainted, containers),
                _classify_source(node.orelse, tainted, containers),
            ]
        )
    if isinstance(node, ast.BinOp):
        return _combine(
            [
                _classify_source(node.left, tainted, containers),
                _classify_source(node.right, tainted, containers),
            ]
        )
    if isinstance(node, ast.Tuple):
        return _combine(
            [_classify_source(element, tainted, containers) for element in node.elts]
        )
    return NO_TAINT


def _is_logging_call(node: ast.Call) -> str | None:
    """Return 'log' for logger.log()-style calls, 'emit' for the rest, else None."""
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in LOG_METHODS:
        return None
    base = func.value
    if isinstance(base, ast.Name) and base.id in {"logging", "log"}:
        return "log" if func.attr == "log" else "emit"
    path = _dotted(base)
    last = path.rsplit(".", 1)[-1] if path else ""
    if last in {"logger", "log"} or last.endswith("logger") or last.endswith("_log"):
        return "log" if func.attr == "log" else "emit"
    if isinstance(base, ast.Call) and _dotted(base.func).endswith("getLogger"):
        return "log" if func.attr == "log" else "emit"
    return None


class _RecordFinder(ast.NodeVisitor):
    """Collect banned tokens from a single expression."""

    def __init__(
        self,
        tainted: frozenset[str] = frozenset(),
        containers: frozenset[str] = frozenset(),
    ) -> None:
        self.tokens: list[str] = []
        self.tainted = tainted
        self.containers = containers

    def _record(self, token: str | None) -> None:
        if token and token not in self.tokens:
            self.tokens.append(token)

    def _is_payload(self, node: ast.AST | None) -> bool:
        return _is_payload(node, self.tainted, self.containers)

    def visit_Name(self, node: ast.Name) -> None:
        token = _identifier_token(node.id, ALWAYS_BANNED_IDENTIFIERS)
        if token:
            self._record(token)
            return
        if node.id in self.tainted:
            self._record(f"request-derived '{node.id}'")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        path = _dotted(node)
        chain = _chain_token(path, ALWAYS_PAYLOAD_CHAINS)
        if chain:
            self._record(chain)
            return
        always = _identifier_token(path, ALWAYS_BANNED_IDENTIFIERS)
        if always:
            self._record(always)
            return
        final = path.rsplit(".", 1)[-1]
        if final in USER_IDENTIFYING_ATTRIBUTES:
            self._record(f"user-identifying attribute '{path}'")
            return
        if final in TAINT_IDENTIFIERS and self._is_payload(node.value):
            self._record(final)
            return
        root = _root_name(path)
        if root in self.tainted:
            self._record(f"request-derived '{root}'")
            return
        # Do not apply the user-identifying rule to a receiver segment: a safe
        # final attribute (``request.user.id``) must not be reported merely
        # because an intermediate segment is ``user``. Payload/credential
        # chains buried in the receiver still leak, so inspect those.
        self._visit_attribute_receiver(node.value)

    def _visit_attribute_receiver(self, node: ast.AST) -> None:
        """Inspect an attribute receiver for payload/credential chains only.
        This keeps ``request.user.id`` clean while still flagging receivers such
        as ``request.POST`` in ``request.POST.items()``."""
        if isinstance(node, ast.Attribute):
            path = _dotted(node)
            chain = _chain_token(path, ALWAYS_PAYLOAD_CHAINS)
            if chain:
                self._record(chain)
                return
            banned = _identifier_token(path, ALWAYS_BANNED_IDENTIFIERS)
            if banned:
                self._record(banned)
                return
            self._visit_attribute_receiver(node.value)
            return
        if isinstance(
            node,
            (ast.Call, ast.Subscript, ast.BoolOp, ast.IfExp, ast.BinOp, ast.Tuple),
        ):
            self.visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        container = node.value
        chain = _chain_token(_dotted(container), ALWAYS_PAYLOAD_CHAINS)
        if chain:
            self._record(chain)
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            key = node.slice.value
            always = _identifier_token(key, ALWAYS_BANNED_IDENTIFIERS)
            if always:
                self._record(always)
            elif key in TAINT_IDENTIFIERS and self._is_payload(container):
                self._record(key)
        elif self._is_payload(container):
            self._record(f"request-derived '{_root_name(_dotted(container))}'")

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in {"get", "pop"}:
            container = func.value
            chain = _chain_token(_dotted(container), ALWAYS_PAYLOAD_CHAINS)
            if chain:
                self._record(chain)
            container_payload = self._is_payload(container)
            if (
                node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                key = node.args[0].value
                always = _identifier_token(key, ALWAYS_BANNED_IDENTIFIERS)
                if always:
                    self._record(always)
                elif key in TAINT_IDENTIFIERS and container_payload:
                    self._record(key)
            elif not node.args and container_payload:
                self._record(f"request-derived '{_root_name(_dotted(container))}'")
            for arg in node.args:
                self.visit(arg)
            for keyword in node.keywords:
                self.visit(keyword.value)
            return
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        if any(isinstance(value, ast.FormattedValue) for value in node.values) and any(
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and RESET_URL_MARKER in value.value
            for value in node.values
        ):
            self._record(f"reset URL ('{RESET_URL_MARKER}')")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        return


def _iter_values(node: ast.AST) -> list[ast.AST]:
    """Return the expressions that are formatted into a log message."""
    if isinstance(node, ast.JoinedStr):
        return [
            value.value
            for value in node.values
            if isinstance(value, ast.FormattedValue)
        ]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        right = node.right
        return list(right.elts) if isinstance(right, ast.Tuple) else [right]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [node.left, node.right]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        return [*node.args, *(keyword.value for keyword in node.keywords)]
    if isinstance(node, ast.Constant):
        return []
    return [node]


def _debug_syntax_expression(values: Sequence[ast.expr], index: int) -> str | None:
    """Return the expression of an f-string debug field at ``index``.
    Debug syntax ``f"{x=}"`` is compiled to a constant ending in ``x=`` followed
    by a ``FormattedValue`` with ``repr`` conversion, so both signals are
    required to avoid flagging ordinary ``f"x={x!r}"`` formatting."""
    formatted = values[index]
    if not isinstance(formatted, ast.FormattedValue):
        return None
    if formatted.conversion != ord("r") or index == 0:
        return None
    previous = values[index - 1]
    if not isinstance(previous, ast.Constant) or not isinstance(previous.value, str):
        return None
    text = "".join(previous.value.split())
    expression = _dotted(formatted.value)
    if not expression or not text.endswith(f"{expression}="):
        return None
    return expression


def _is_debug_scalar(expression: str) -> bool:
    final = expression.rsplit(".", 1)[-1]
    return final in DEBUG_SCALAR_NAMES or final.endswith(DEBUG_SCALAR_SUFFIXES)


def _is_bare_user_identifier(node: ast.AST) -> bool:
    """True when a log value interpolates a bare ``user`` local.
    Attribute chains are left to the attribute rule: ``user.id`` is safe even
    though ``user`` is the receiver, while ``instance.user`` is flagged by its
    final attribute name. Scalars must be logged through an explicit id name."""
    if isinstance(node, ast.Name):
        return node.id in USER_IDENTIFYING_NAMES
    if isinstance(node, ast.Attribute):
        return False
    return any(_is_bare_user_identifier(child) for child in ast.iter_child_nodes(node))


def _debug_syntax_tokens(node: ast.AST) -> list[str]:
    """Return debug-syntax payload/object-repr tokens found in ``node``."""
    tokens: list[str] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.JoinedStr):
            continue
        for index in range(len(child.values)):
            expression = _debug_syntax_expression(child.values, index)
            if not expression:
                continue
            final = expression.rsplit(".", 1)[-1]
            if final == "data" or final.endswith(DEBUG_PAYLOAD_SUFFIX):
                token = f"f-string debug payload '{{{expression}=}}'"
            elif _is_debug_scalar(expression):
                continue
            else:
                token = f"f-string debug object repr '{{{expression}=}}'"
            if token not in tokens:
                tokens.append(token)
    return tokens


def _contains_reset_marker(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and RESET_URL_MARKER in node.value
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and RESET_URL_MARKER in value.value
            for value in node.values
        )
    if isinstance(node, ast.BinOp):
        return _contains_reset_marker(node.left) or _contains_reset_marker(node.right)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        return _contains_reset_marker(node.func.value)
    return False


class LogPIIVisitor(ast.NodeVisitor):
    def __init__(self, filename: str) -> None:
        self.filename = filename
        self.findings: list[str] = []
        self._tainted: list[set[str]] = [set()]
        self._containers: list[set[str]] = [set()]

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.AST) -> None:
        self._tainted.append(set())
        self._containers.append(set())
        args = getattr(node, "args", None)
        if isinstance(args, ast.arguments):
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                if arg.arg in TAINT_PARAMS:
                    self._containers[-1].add(arg.arg)
            for extra in (args.vararg, args.kwarg):
                if extra is not None and extra.arg in TAINT_PARAMS:
                    self._containers[-1].add(extra.arg)
        self.generic_visit(node)
        self._tainted.pop()
        self._containers.pop()

    def _visit_assignment(self, target: ast.AST, value: ast.AST | None) -> None:
        if not isinstance(target, ast.Name):
            return
        kind = _classify_source(
            value, frozenset(self._tainted[-1]), frozenset(self._containers[-1])
        )
        if kind == REPORT:
            self._tainted[-1].add(target.id)
            self._containers[-1].add(target.id)
        elif kind == CONTAINER:
            self._containers[-1].add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._visit_assignment(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_assignment(node.target, node.value)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        kind = _is_logging_call(node)
        if kind is not None:
            self._check_log_call(node, kind)
        self.generic_visit(node)

    def _check_log_call(self, node: ast.Call, kind: str) -> None:
        if kind == "log":
            if len(node.args) < 2:
                return
            message, lazy = node.args[1], node.args[2:]
        else:
            if not node.args:
                return
            message, lazy = node.args[0], node.args[1:]

        if _contains_reset_marker(message):
            self._record(node.lineno, f"reset URL ('{RESET_URL_MARKER}')")

        for token in _debug_syntax_tokens(message):
            self._record(node.lineno, token)

        values = _iter_values(message) + list(lazy)
        for keyword in node.keywords:
            if keyword.arg in {"extra", "json"}:
                values.extend(self._structured_values(keyword.value))

        tainted = frozenset(self._tainted[-1])
        containers = frozenset(self._containers[-1])
        for value in values:
            if _is_bare_user_identifier(value):
                self._record(node.lineno, "user-identifying identifier 'user'")
            finder = _RecordFinder(tainted, containers)
            finder.visit(value)
            for token in finder.tokens:
                self._record(node.lineno, token)

    def _structured_values(self, node: ast.AST) -> list[ast.AST]:
        """Return extra=/json= payload values, flagging sensitive field names."""
        if not isinstance(node, ast.Dict):
            return [node]
        tainted = frozenset(self._tainted[-1])
        containers = frozenset(self._containers[-1])
        values: list[ast.AST] = []
        for key, value in zip(node.keys, node.values, strict=False):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                always = _identifier_token(key.value, ALWAYS_BANNED_IDENTIFIERS)
                if always:
                    self._record(key.lineno, always)
                elif key.value in TAINT_IDENTIFIERS and _is_payload(
                    value, tainted, containers
                ):
                    self._record(key.lineno, key.value)
            values.append(value)
        return values

    def _record(self, lineno: int, token: str) -> None:
        finding = (
            f"{self.filename}:{lineno}: ❌ PII in log: '{token}' is formatted into a "
            f"log record. {REMEDIATION}."
        )
        if finding not in self.findings:
            self.findings.append(finding)


def main() -> int:
    files = [name for name in sys.argv[1:] if name.endswith(".py")]
    if not files:
        sys.stderr.write("usage: python scripts/check_log_pii.py <python files...>\n")
        return 2

    findings: list[str] = []
    for filename in files:
        if "/migrations/" in filename:
            continue
        try:
            with open(filename, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=filename)
        except (SyntaxError, UnicodeDecodeError) as exc:
            sys.stderr.write(f"{filename}: skipped, could not parse: {exc}\n")
            continue
        visitor = LogPIIVisitor(filename)
        visitor.visit(tree)
        findings.extend(visitor.findings)

    for finding in findings:
        sys.stderr.write(finding + "\n")

    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
