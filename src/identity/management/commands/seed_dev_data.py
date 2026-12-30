from __future__ import annotations

import argparse
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from identity.seed_dev_data import SEED_PASSWORD, seed_dev_data


class Command(BaseCommand):
    help = "Seed deterministic development data for local use."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--force",
            action="store_true",
            help="Allow seeding even when DEBUG is disabled.",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete seeded development data before reseeding.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.DEBUG and not options["force"]:
            raise CommandError(
                "Refusing to seed data with DEBUG disabled. Pass --force to override."
            )

        summary = seed_dev_data(reset=bool(options["reset"]))
        self.stdout.write(self.style.SUCCESS("Seeded development data."))
        if summary.reset_counts:
            reset_text = ", ".join(
                f"{name}={count}"
                for name, count in sorted(summary.reset_counts.items())
            )
            self.stdout.write(f"Reset removed: {reset_text}")
        self.stdout.write("Demo accounts:")
        if settings.DEBUG:
            self.stdout.write(f"  alice / {SEED_PASSWORD}")
            self.stdout.write(f"  bob / {SEED_PASSWORD}")
        else:
            self.stdout.write("  alice")
            self.stdout.write("  bob")
        self.stdout.write("Counts:")
        self.stdout.write(f"  users={summary.users}")
        self.stdout.write(f"  categories={summary.categories}")
        self.stdout.write(
            f"  threads={summary.forum_threads + summary.profile_threads} "
            f"(forum={summary.forum_threads}, profile={summary.profile_threads})"
        )
        self.stdout.write(f"  posts={summary.posts}")
        self.stdout.write(f"  likes={summary.likes}")
        self.stdout.write(f"  relationships={summary.relationships}")
        self.stdout.write(f"  relationship_events={summary.relationship_events}")
        self.stdout.write(
            f"  blocks={summary.blocks} "
            f"(active={summary.active_blocks}, removed={summary.removed_blocks})"
        )
        self.stdout.write(
            f"  notifications={summary.notifications} "
            f"(read={summary.read_notifications}, "
            f"unread={summary.unread_notifications})"
        )
