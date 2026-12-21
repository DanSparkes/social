"""Pre-commit hook that checks for duplicate migration number prefixes.
Django allows multiple migrations with the same numeric prefix (e.g.,
0038_foo.py and 0038_bar.py) as long as they have unique full names and a
valid dependency graph. This convention violation is confusing and should
be caught before merge.
A collision is tolerated if a *reconciling* migration exists — a downstream
migration that directly depends on ALL of the colliding names. This allows
genuine merge-reconciliation patterns (e.g., 0009_merge reconciling two
0008_* migrations).
Prefixes are checked per app: the same prefix in different apps (e.g. each
app's 0001_initial) is not a collision.
Usage:
    python scripts/check_migration_prefixes.py"""

import logging
import re
import sys
from collections import defaultdict
from pathlib import Path

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent / "src"
APPS = ("identity", "graph", "forum", "dashboard")


def _parse_deps(filepath: Path, app_label: str) -> set[str]:
    deps: set[str] = set()
    content = filepath.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"""\(\s*['"]{re.escape(app_label)}['"]\s*,\s*['"]([^'"]+)['"]\s*\)"""
    )
    for match in pattern.finditer(content):
        deps.add(match.group(1))
    return deps


def _check_app(app_label: str, migrations_dir: Path) -> int:
    deps_by_name: dict[str, set[str]] = {}
    prefix_to_names: dict[str, list[str]] = defaultdict(list)

    for m in sorted(migrations_dir.glob("[0-9]*.py")):
        name = m.stem
        deps_by_name[name] = _parse_deps(m, app_label)
        if match := re.match(r"(\d{4})_", name):
            prefix_to_names[match.group(1)].append(name)

    exit_code = 0

    for prefix, names in sorted(prefix_to_names.items()):
        if len(names) < 2:
            continue

        colliding = set(names)

        # Check if any migration (not in the colliding set) lists
        # ALL colliding names in its direct dependencies.
        reconciled = any(
            colliding.issubset(deps)
            for mig_name, deps in deps_by_name.items()
            if mig_name not in colliding
        )

        if reconciled:
            logger.warning(
                "Reconciled prefix collision in %s (merge migration exists): "
                "%s all use %s",
                app_label,
                " and ".join(names),
                prefix,
            )
        else:
            logger.error(
                "Unreconciled prefix collision in %s: %s all use %s. "
                "Rename one of these migrations to a later prefix and "
                "update its dependencies.",
                app_label,
                " and ".join(names),
                prefix,
            )
            exit_code = 1

    return exit_code


def _targets(argv: list[str]) -> list[tuple[str, Path]]:
    if argv:
        # A path to a migrations directory; the app label is its parent name.
        return [(Path(p).resolve().parent.name, Path(p).resolve()) for p in argv]
    return [(app_label, REPO_ROOT / app_label / "migrations") for app_label in APPS]


def main(argv: list[str] | None = None) -> int:
    exit_code = 0
    for app_label, migrations_dir in _targets(sys.argv[1:] if argv is None else argv):
        if not migrations_dir.is_dir():
            logger.error(
                "Migrations directory not found for app %r: %s",
                app_label,
                migrations_dir,
            )
            exit_code = 1
            continue
        exit_code |= _check_app(app_label, migrations_dir)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
