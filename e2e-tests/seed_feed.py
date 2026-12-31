"""Idempotent seed for the e2e database: a viewer, an author, a staff
moderator, a forum category, 25 threads (so home's first page of 20 has a
"Load more" button), a reportable post by the author, a subscription
from the viewer to the category, and profile-space threads with rich and
unsafe HTML content.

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
REPORTABLE_OP_CONTENT = "E2E thread 25 opening post"
REPORTABLE_POST_CONTENT = "E2E reportable post for moderation workflow"
PROFILE_OWNER_THREAD_TITLE = "E2E profile owner thread"
PROFILE_OWNER_POST_CONTENT = "E2E profile owner post body"
PROFILE_RICH_THREAD_TITLE = "E2E profile rich thread"
PROFILE_RICH_POST_CONTENT = (
    "<p>E2E profile rich post with <strong>bold emphasis</strong> and "
    f"<em>italic style</em> plus @{AUTHOR_USERNAME}</p>"
    '<p><a href="https://example.com/safe">A safe link</a></p>'
)
PROFILE_XSS_THREAD_TITLE = "E2E profile xss thread"
PROFILE_XSS_POST_CONTENT = (
    "<p>E2E profile unsafe payload attempt</p>"
    "<script>window.__xss=1</script>"
    '<img src="x" onerror="window.__xss=2">'
    '<p><a href="javascript:window.__xss=3">bad link</a></p>'
)


def main() -> None:
    from datetime import timedelta

    from dashboard.models import Subscription
    from django.contrib.contenttypes.models import ContentType
    from django.utils import timezone
    from forum.models import ForumCategory, Post, Thread
    from identity.models import User, UserPrivacySettings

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

    # Mentions must link/notify in ticket-011 e2e tests; default policy is
    # mutual-only and these seeded users have no explicit relationship.
    author_privacy, _ = UserPrivacySettings.objects.get_or_create(user=author)
    if (
        author_privacy.who_can_mention_me
        != UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED
    ):
        author_privacy.who_can_mention_me = (
            UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED
        )
        author_privacy.save(update_fields=["who_can_mention_me"])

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
    # Thread detail treats the earliest post as the OP and excludes it from
    # replies, so seed a separate OP and a reportable reply by the author.
    op_post, _ = Post.objects.get_or_create(
        thread=reportable_thread,
        author=author,
        content=REPORTABLE_OP_CONTENT,
    )
    reply_post, _ = Post.objects.get_or_create(
        thread=reportable_thread,
        author=author,
        content=REPORTABLE_POST_CONTENT,
    )
    # auto_now_add wins on create, and a reply seeded by an older run would
    # otherwise stay earlier than a newly added OP; force the OP ordering.
    seed_time = timezone.now()
    Post.objects.filter(pk=op_post.pk).update(
        created_at=seed_time - timedelta(minutes=2)
    )
    Post.objects.filter(pk=reply_post.pk).update(
        created_at=seed_time - timedelta(minutes=1)
    )

    # Create directly, not via toggle_subscription: a toggle would
    # unsubscribe on repeated webServer runs.
    Subscription.objects.get_or_create(
        user=viewer, content_type=category_ct, object_id=category.pk
    )

    user_ct = ContentType.objects.get_for_model(User)

    def _seed_profile_thread(title: str, content: str) -> Thread:
        thread, _ = Thread.objects.get_or_create(
            title=title,
            author=viewer,
            content_type=user_ct,
            object_id=viewer.pk,
        )
        # Update the OP in place so repeated webServer runs refresh the
        # content without accumulating duplicate posts or replies.
        post = Post.objects.filter(thread=thread, author=viewer).order_by("pk").first()
        if post is None:
            Post.objects.create(thread=thread, author=viewer, content=content)
        elif post.content != content:
            Post.objects.filter(pk=post.pk).update(content=content)
        return thread

    # Profile-space threads on the viewer's own profile: one for owner
    # actions, one realistic Quill HTML post, and one unsafe payload for
    # sanitizer regression assertions.
    profile_threads = [
        _seed_profile_thread(PROFILE_OWNER_THREAD_TITLE, PROFILE_OWNER_POST_CONTENT),
        _seed_profile_thread(PROFILE_RICH_THREAD_TITLE, PROFILE_RICH_POST_CONTENT),
        _seed_profile_thread(PROFILE_XSS_THREAD_TITLE, PROFILE_XSS_POST_CONTENT),
    ]
    Thread.objects.filter(pk__in=[thread.pk for thread in profile_threads]).update(
        is_pinned=False,
        pinned_at=None,
        is_hidden=False,
        hidden_at=None,
        hidden_by=None,
        is_locked=False,
    )


if __name__ == "__main__":
    main()
