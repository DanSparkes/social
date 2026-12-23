"""Health checks that are not provided by the installed django-health-check."""

from __future__ import annotations

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections
from django.db.migrations.executor import MigrationExecutor
from health_check.backends import HealthCheck
from health_check.exceptions import ServiceUnavailable


class MigrationsHealthCheck(HealthCheck):
    """Fail while the configured database has unapplied migrations."""

    def check_status(self) -> None:
        db_alias = getattr(settings, "HEALTHCHECK_MIGRATIONS_DB", DEFAULT_DB_ALIAS)
        try:
            executor = MigrationExecutor(connections[db_alias])
            plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        except DatabaseError as exc:
            raise ServiceUnavailable("Database is not ready") from exc
        except Exception as exc:
            raise ServiceUnavailable("Unexpected error") from exc
        if plan:
            raise ServiceUnavailable("There are migrations to apply")
