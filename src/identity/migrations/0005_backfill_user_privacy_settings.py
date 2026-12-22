from __future__ import annotations

from typing import Any

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def backfill_user_privacy_settings(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    User: Any = apps.get_model("identity", "User")
    UserPrivacySettings: Any = apps.get_model("identity", "UserPrivacySettings")

    users_without_settings = User.objects.exclude(
        pk__in=UserPrivacySettings.objects.values_list("user_id", flat=True)
    )

    batch_size = 1000
    batch: list[Any] = []
    for user_id in users_without_settings.values_list("pk", flat=True).iterator(
        chunk_size=batch_size
    ):
        batch.append(UserPrivacySettings(user_id=user_id))
        if len(batch) >= batch_size:
            UserPrivacySettings.objects.bulk_create(batch, ignore_conflicts=True)
            batch.clear()
    if batch:
        UserPrivacySettings.objects.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ("identity", "0004_userprivacysettings"),
    ]

    operations = [
        # Rolling back would discard user-configured choices; keep existing rows.
        migrations.RunPython(backfill_user_privacy_settings, migrations.RunPython.noop),
    ]
