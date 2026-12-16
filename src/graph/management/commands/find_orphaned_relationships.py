from django.core.management.base import BaseCommand

from graph.integrity import find_orphaned_relationships, resolve_usernames


def _user_label(user_id, usernames):
    if user_id is None:
        return "none"
    username = usernames.get(user_id)
    if username is None:
        return f"missing:{user_id}"
    return f"{username} ({user_id})"


class Command(BaseCommand):
    help = "List orphaned or inconsistent relationship rows (read-only debug query)."

    def handle(self, *args, **options):
        orphans = find_orphaned_relationships()
        if not orphans:
            self.stdout.write("No orphaned relationships found.")
            return

        usernames = resolve_usernames(
            {
                user_id
                for orphan in orphans
                for user_id in (
                    orphan.relationship.from_user_id,
                    orphan.relationship.to_user_id,
                    orphan.relationship.requested_by_id,
                )
            }
        )
        for orphan in orphans:
            relationship = orphan.relationship
            self.stdout.write(
                f"Relationship {relationship.pk}: "
                f"from_user={_user_label(relationship.from_user_id, usernames)} "
                f"to_user={_user_label(relationship.to_user_id, usernames)} "
                f"requested_by={_user_label(relationship.requested_by_id, usernames)} "
                f"tier={relationship.tier} "
                f"status={relationship.status} "
                f"reasons={'; '.join(orphan.reasons)}"
            )
