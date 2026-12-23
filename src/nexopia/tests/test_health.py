from __future__ import annotations

import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from django.test import Client
from django.urls import reverse
from nexopia.health import MigrationsHealthCheck

HEALTHY_CHECKS = {
    "Database",
    "Disk",
    "Memory",
    "MigrationsHealthCheck",
    "Storage",
}


@pytest.fixture
def healthy_psutil():
    disk = SimpleNamespace(percent=42.0)
    memory = SimpleNamespace(available=4 * 1024**3, total=8 * 1024**3, percent=50.0)
    with (
        patch(
            "health_check.contrib.psutil.backends.psutil.disk_usage", return_value=disk
        ) as disk_usage,
        patch(
            "health_check.contrib.psutil.backends.psutil.virtual_memory",
            return_value=memory,
        ) as virtual_memory,
    ):
        yield disk_usage, virtual_memory


@pytest.mark.django_db
class TestHealthEndpoint:
    def test_json_reports_all_checks_ok(
        self, client: Client, settings, tmp_path: Path, healthy_psutil
    ) -> None:
        settings.MEDIA_ROOT = str(tmp_path)
        disk_usage, virtual_memory = healthy_psutil

        response = client.get(
            reverse("health_check:health_check_home"), {"format": "json"}
        )

        assert response.status_code == 200
        data = response.json()
        assert {key.split("(")[0] for key in data} == HEALTHY_CHECKS
        assert set(data.values()) == {"OK"}
        disk_usage.assert_called_once_with("/")
        virtual_memory.assert_called_once_with()

    def test_html_returns_ok_without_deprecation_warnings(
        self, client: Client, settings, tmp_path: Path, healthy_psutil
    ) -> None:
        settings.MEDIA_ROOT = str(tmp_path)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            response = client.get(reverse("health_check:health_check_home"))

        assert response.status_code == 200
        assert b"System status" in response.content
        assert b"OK" in response.content
        assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []

    def test_unknown_subset_is_not_found(self, client: Client, healthy_psutil) -> None:
        response = client.get(
            reverse("health_check:health_check_subset", kwargs={"subset": "missing"})
        )

        assert response.status_code == 404


class TestMigrationsHealthCheck:
    def test_reports_pending_migrations(self) -> None:
        executor = MagicMock()
        executor.migration_plan.return_value = [object()]

        with patch("nexopia.health.MigrationExecutor", return_value=executor):
            check = MigrationsHealthCheck()
            check.run_check()

        assert [str(error) for error in check.errors] == [
            "unavailable: There are migrations to apply"
        ]

    def test_reports_database_error(self) -> None:
        with patch(
            "nexopia.health.MigrationExecutor",
            side_effect=DatabaseError("connection refused"),
        ):
            check = MigrationsHealthCheck()
            check.run_check()

        assert [str(error) for error in check.errors] == [
            "unavailable: Database is not ready"
        ]
