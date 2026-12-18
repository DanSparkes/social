from django.core.management.base import BaseCommand

from forum.integrity import reap_orphaned_likes


class Command(BaseCommand):
    help = "Detect and delete Like rows whose target object no longer exists."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=True,
            help="Report orphaned likes without deleting them (default).",
        )
        parser.add_argument(
            "--no-dry-run",
            action="store_false",
            dest="dry_run",
            help="Actually delete orphaned likes.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        ids = reap_orphaned_likes(dry_run=dry_run)
        if not ids:
            self.stdout.write("No orphaned likes found.")
            return
        action = "Would reap" if dry_run else "Reaped"
        self.stdout.write(f"{action} {len(ids)} orphaned like(s): {ids}")
