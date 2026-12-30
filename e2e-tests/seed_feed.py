"""Idempotent seed for the e2e database: a viewer, an author, a staff
moderator, a forum category, 25 threads (so home's first page of 20 has a
"Load more" button), a reportable post by the author, and a subscription
from the viewer to the category.

Run after `manage.py migrate` (see webServer in playwright.config.ts).
Uses DATABASE_URL / DJANGO_SETTINGS_MODULE from the environment.
"""

import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nexopia.test_settings")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
django.setup()

VIEWER_USERNAME = "e2e_viewer"
AUTHOR_USERNAME = "e2e_author"
MODERATOR_USERNAME = "e2e_moderator"
PASSWORD = "e2e-password-123"  # nosec B105
CATEGORY_SLUG = "e2e-forum"
THREAD_COUNT = 25  # > DEFAULT_FEED_LIMIT (20) so "Load more" renders
REPORTABLE_THREAD_TITLE = "E2E thread 25"
REPORTABLE_POST_CONTENT = "E2E reportable post for moderation workflow"


def main() -> None:
    from datetime import timedelta

    from dashboard.models import Subscription
    from django.contrib.contenttypes.models import ContentType
    from django.utils import timezone
    from forum.models import ForumCategory, Post, Thread
    from identity.models import User

    def _make_user(username: str, email: str, *, is_staff: bool = False) -> User:
        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email,
                "is_staff": is_staff,
                "onboarding_step": User.OnboardingStep.COMPLETED,
            },
        )
        update_fields: list[str] = []
        if created:
            user.set_password(PASSWORD)
            update_fields.append("password")
        if user.is_staff != is_staff:
            user.is_staff = is_staff
            update_fields.append("is_staff")
        if user.onboarding_step != User.OnboardingStep.COMPLETED:
            user.onboarding_step = User.OnboardingStep.COMPLETED
            update_fields.append("onboarding_step")
        if update_fields:
            user.save(update_fields=update_fields)
        return user

    viewer = _make_user(VIEWER_USERNAME, f"{VIEWER_USERNAME}@example.com")
    author = _make_user(AUTHOR_USERNAME, f"{AUTHOR_USERNAME}@example.com")
    _make_user(MODERATOR_USERNAME, f"{MODERATOR_USERNAME}@example.com", is_staff=True)

    category, _ = ForumCategory.objects.get_or_create(
        slug=CATEGORY_SLUG,
        defaults={
            "name": "E2E Forum",
            "description": "Seeded for end-to-end tests.",
        },
    )

    category_ct = ContentType.objects.get_for_model(ForumCategory)
    now = timezone.now()
    for index in range(1, THREAD_COUNT + 1):
        title = f"E2E thread {index:02d}"
        thread, created = Thread.objects.get_or_create(
            title=title,
            author=author,
            content_type=category_ct,
            object_id=category.pk,
            defaults={"created_at": now - timedelta(minutes=THREAD_COUNT - index)},
        )
        if created:
            Thread.objects.filter(pk=thread.pk).update(
                created_at=now - timedelta(minutes=THREAD_COUNT - index)
            )

    # get_or_create above leaves created_at at auto_now_add; force the
    # ordering so the oldest five ("E2E thread 01".."05") are on page 2.
    for index in range(1, THREAD_COUNT + 1):
        Thread.objects.filter(title=f"E2E thread {index:02d}", author=author).update(
            created_at=now - timedelta(minutes=THREAD_COUNT - index + 1)
        )

    reportable_thread = Thread.objects.get(
        title=REPORTABLE_THREAD_TITLE,
        author=author,
        content_type=category_ct,
        object_id=category.pk,
    )
    Post.objects.get_or_create(
        thread=reportable_thread,
        author=author,
        content=REPORTABLE_POST_CONTENT,
    )

    # Create directly, not via toggle_subscription: a toggle would
    # unsubscribe on repeated webServer runs.
    Subscription.objects.get_or_create(
        user=viewer, content_type=category_ct, object_id=category.pk
    )

    # A profile-space thread on the viewer's own profile so the owner-action
    # e2e test can exercise pin/lock/hide without depending on other specs.
    profile_owner_thread, _ = Thread.objects.get_or_create(
        title="E2E profile owner thread",
        author=viewer,
        content_type=ContentType.objects.get_for_model(User),
        object_id=viewer.pk,
    )
    Post.objects.get_or_create(
        thread=profile_owner_thread,
        author=viewer,
        content="E2E profile owner post body",
    )
    # Another profile thread with a risky payload to assert safe rendering.
    xss_thread, _ = Thread.objects.get_or_create(
        title="E2E profile xss thread",
        author=viewer,
        content_type=ContentType.objects.get_for_model(User),
        object_id=viewer.pk,
    )
    Post.objects.get_or_create(
        thread=xss_thread,
        author=viewer,
        content=f"Hello <script>window.__xss=1</script> @{AUTHOR_USERNAME}",
    )
    Thread.objects.filter(pk__in=[profile_owner_thread.pk, xss_thread.pk]).update(
        is_pinned=False,
        pinned_at=None,
        is_hidden=False,
        hidden_at=None,
        hidden_by=None,
        is_locked=False,
    )


if __name__ == "__main__":
    main()
