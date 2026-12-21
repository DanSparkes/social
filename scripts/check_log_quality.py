#!/usr/bin/env python3
"""Log value pre-commit hook.
Flags logging calls whose message is a generic failure token ("failed", "error",
"timeout", ...) or a bare verb ("created", "success", ...) with no state
attached: no lazy %-args, no f-string interpolation, no .format() args and no
extra=/json= payload. State is the exact input or parameter that explains the
event (ids, counts, status, parameters), which is what makes a line useful when
something fails.
Messages carrying a prefix or subject are not flagged: comparison is an exact
match after lower-casing and stripping surrounding whitespace and trailing
punctuation, so "failed to send email" or "[AUTH] invalid credentials" pass."""

import ast
import sys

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

GENERIC_FAILURES = frozenset(
    {
        "failed",
        "failure",
        "error",
        "errors",
        "exception",
        "crash",
        "crashed",
        "aborted",
        "abort",
        "timeout",
        "timed out",
        "something went wrong",
        "unknown error",
        "unexpected error",
        "an error occurred",
        "error occurred",
        "operation failed",
        "request failed",
        "internal error",
        "unexpected failure",
        "unknown failure",
    }
)

BARE_VERBS = frozenset(
    {
        "created",
        "updated",
        "deleted",
        "saved",
        "removed",
        "success",
        "successful",
        "ok",
        "done",
        "started",
        "finished",
        "completed",
        "processed",
        "handled",
        "received",
        "sent",
        "requested",
        "invalid",
    }
)

STATE_KEYWORDS = frozenset({"extra", "json"})

TRAILING_PUNCTUATION = ".,!?:"

REMEDIATION = (
    "name the operation and include the state that explains it "
    "(ids, counts, status, parameters)"
)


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


def _static_message(node: ast.AST) -> str | None:
    """Return the literal text when the message has no interpolation, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and not any(
        isinstance(value, ast.FormattedValue) for value in node.values
    ):
        parts = [
            value.value
            for value in node.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        ]
        return "".join(parts)
    return None


def _normalise(message: str) -> str:
    """Lower-case, collapse whitespace and drop trailing punctuation."""
    return " ".join(message.strip().split()).lower().rstrip(TRAILING_PUNCTUATION)


def _classify(message: str) -> str | None:
    """Return the violation category for a state-free message, else None."""
    normalised = _normalise(message)
    if normalised in GENERIC_FAILURES:
        return "generic failure"
    if normalised in BARE_VERBS:
        return "bare verb"
    return None


class LogQualityVisitor(ast.NodeVisitor):
    def __init__(self, filename: str) -> None:
        self.filename = filename
        self.findings: list[str] = []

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

        if lazy:
            return
        if any(keyword.arg in STATE_KEYWORDS for keyword in node.keywords):
            return

        text = _static_message(message)
        if text is None:
            return

        category = _classify(text)
        if category is None:
            return

        finding = (
            f"{self.filename}:{node.lineno}: ❌ Low-value log ({category}): "
            f"'{text.strip()}' has no state. {REMEDIATION}."
        )
        if finding not in self.findings:
            self.findings.append(finding)


def main() -> int:
    files = [name for name in sys.argv[1:] if name.endswith(".py")]
    if not files:
        sys.stderr.write(
            "usage: python scripts/check_log_quality.py <python files...>\n"
        )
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
        visitor = LogQualityVisitor(filename)
        visitor.visit(tree)
        findings.extend(visitor.findings)

    for finding in findings:
        sys.stderr.write(finding + "\n")

    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
