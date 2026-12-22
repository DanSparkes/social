from __future__ import annotations

from typing import Any

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def backfill_profile_customization(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    User: Any = apps.get_model("identity", "User")
    ProfileCustomization: Any = apps.get_model("identity", "ProfileCustomization")

    users_without_customization = User.objects.exclude(
        pk__in=ProfileCustomization.objects.values_list("user_id", flat=True)
    )

    batch_size = 1000
    batch: list[Any] = []
    for user_id in users_without_customization.values_list("pk", flat=True).iterator(
        chunk_size=batch_size
    ):
        batch.append(ProfileCustomization(user_id=user_id))
        if len(batch) >= batch_size:
            ProfileCustomization.objects.bulk_create(batch, ignore_conflicts=True)
            batch.clear()
    if batch:
        ProfileCustomization.objects.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ("identity", "0006_profilecustomization"),
    ]

    operations = [
        # Rolling back would discard user-configured presentation choices; keep
        # existing rows.
        migrations.RunPython(backfill_profile_customization, migrations.RunPython.noop),
    ]
