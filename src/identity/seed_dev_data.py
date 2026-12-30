from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast

from dashboard.models import Notification, NotificationPreference
from dashboard.notifications import mark_read
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Q
from django.test import override_settings
from django.utils import timezone
from faker import Faker
from forum.models import ForumCategory, Like, Post, Thread
from forum.utils import create_reply, create_thread_for_parent
from graph.models import Block, Relationship, RelationshipEvent, Status, Tier
from graph.services import (
    accept_connection,
    block_user,
    decline_connection,
    is_blocked,
    request_connection,
    set_tier,
    unblock_user,
)
from identity.models import (
    ProfileCustomization,
    User,
    UserPrivacySettings,
)
from identity.services import (
    ACCENT_PRESET_TOKENS,
    ALLOWED_ACCENT_PRESETS,
    ALLOWED_DENSITIES,
    ALLOWED_FONTS,
    ALLOWED_HERO_STYLES,
    ALLOWED_PROFILE_LAYOUTS,
    ALLOWED_PROFILE_SECTIONS,
    ALLOWED_TYPOGRAPHY_SCALES,
    default_theme_config,
    validate_theme_config,
)

logger = logging.getLogger(__name__)

SEED_EMAIL_DOMAIN = "seed.nexopia.dev"
SEED_PASSWORD = "SeedPass123!"  # nosec B105

USERNAMES: tuple[str, ...] = (
    "alice",
    "bob",
    "carol",
    "dave",
    "emma",
    "frankie",
    "grace",
    "henry",
    "iris",
    "jack",
    "kira",
    "liam",
    "maya",
    "noah",
)

BIO_OVERRIDES: dict[str, str] = {
    "alice": "Community moderator, playlist maker, and coffee enthusiast.",
    "bob": "Music nerd who spends too much time digging through record bins.",
}

SEED_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    (
        "seed-general",
        "General Discussion",
        "Introductions, everyday chat, and everything in between.",
    ),
    (
        "seed-music",
        "Music",
        "Albums, concerts, and recommendations from the community.",
    ),
    (
        "seed-tech",
        "Tech & Projects",
        "Side projects, tools, and technical questions.",
    ),
    (
        "seed-help",
        "Help & Feedback",
        "Account help, feature requests, and site feedback.",
    ),
)

SEED_CATEGORY_SLUGS: tuple[str, ...] = tuple(
    slug for slug, _name, _description in SEED_CATEGORIES
)

THREAD_AUTHORS: frozenset[str] = frozenset(
    {"alice", "bob", "carol", "dave", "emma", "grace"}
)
PUBLIC_MENTION_USERS: frozenset[str] = frozenset({"emma", "henry", "noah"})

TRUSTED_PAIRS: tuple[tuple[str, str], ...] = (
    ("alice", "bob"),
    ("carol", "grace"),
    ("henry", "liam"),
)

MUTUAL_PAIRS: tuple[tuple[str, str], ...] = (
    ("alice", "carol"),
    ("alice", "emma"),
    ("bob", "dave"),
    ("bob", "frankie"),
    ("dave", "henry"),
    ("emma", "iris"),
    ("frankie", "jack"),
    ("grace", "kira"),
    ("iris", "maya"),
    ("jack", "noah"),
    ("maya", "noah"),
)

KNOWN_PAIRS: tuple[tuple[str, str], ...] = (("kira", "liam"),)
PENDING_PAIRS: tuple[tuple[str, str], ...] = (
    ("carol", "dave"),
    ("grace", "henry"),
)
DECLINED_PAIRS: tuple[tuple[str, str], ...] = (("emma", "liam"),)
ACTIVE_BLOCKS: tuple[tuple[str, str, str], ...] = (
    ("maya", "dave", "Unwanted replies on my profile posts"),
)
REMOVED_BLOCKS: tuple[tuple[str, str, str], ...] = (
    ("frankie", "liam", "Disagreement that was later resolved"),
)


@dataclass(frozen=True)
class ReplySpec:
    author: str
    age: timedelta
    content: str


@dataclass(frozen=True)
class ThreadSpec:
    parent: str
    author: str
    title: str
    age: timedelta
    content: str
    replies: tuple[ReplySpec, ...] = ()
    pinned: bool = False
    locked: bool = False


def _hours(days: int = 0, hours: int = 0) -> timedelta:
    return timedelta(days=days, hours=hours)


THREAD_SPECS: tuple[ThreadSpec, ...] = (
    ThreadSpec(
        parent="forum:seed-general",
        author="alice",
        title="Welcome to the new Nexopia forums!",
        age=_hours(days=95),
        content=(
            "Welcome everyone! Introduce yourself and tell us what you would "
            "like to see around here. @alice is collecting ideas for the next "
            "community update."
        ),
        replies=(
            ReplySpec(
                author="bob",
                age=_hours(days=94, hours=3),
                content="Glad to be here. I mostly hang out in the music threads.",
            ),
            ReplySpec(
                author="carol",
                age=_hours(days=92, hours=6),
                content="@alice thanks for setting this up, the new layout feels great.",
            ),
            ReplySpec(
                author="grace",
                age=_hours(days=90, hours=1),
                content="Excited to meet everyone and share some album picks soon!",
            ),
        ),
        pinned=True,
    ),
    ThreadSpec(
        parent="forum:seed-general",
        author="alice",
        title="What are you listening to this week?",
        age=_hours(days=25),
        content="Drop a song or album you have had on repeat lately.",
        replies=(
            ReplySpec(
                author="bob",
                age=_hours(days=24, hours=2),
                content="A bunch of old post-punk records and a very loud jazz trio.",
            ),
            ReplySpec(
                author="emma",
                age=_hours(days=23, hours=7),
                content="Mostly ambient playlists while I work on my side project.",
            ),
            ReplySpec(
                author="dave",
                age=_hours(days=21, hours=4),
                content="Been revisiting synth albums all week, @emma you would like them.",
            ),
        ),
    ),
    ThreadSpec(
        parent="forum:seed-general",
        author="bob",
        title="Weekend plans check-in",
        age=_hours(days=5),
        content="What is everyone getting up to this weekend?",
        replies=(
            ReplySpec(
                author="frankie",
                age=_hours(days=4, hours=5),
                content="@bob hiking on Saturday if the weather holds up.",
            ),
            ReplySpec(
                author="alice",
                age=_hours(days=3, hours=2),
                content="@bob I am planning a board game night with a few friends.",
            ),
        ),
    ),
    ThreadSpec(
        parent="forum:seed-music",
        author="carol",
        title="Album club: pick one record for next month",
        age=_hours(days=18),
        content="Share one album you want the group to listen to together.",
        replies=(
            ReplySpec(
                author="grace",
                age=_hours(days=17, hours=4),
                content="I nominate something with lots of layered vocals.",
            ),
            ReplySpec(
                author="alice",
                age=_hours(days=16, hours=8),
                content="Anything with a good bass line gets my vote.",
            ),
            ReplySpec(
                author="bob",
                age=_hours(days=15, hours=1),
                content="I have a stack of recommendations ready for this.",
            ),
        ),
    ),
    ThreadSpec(
        parent="forum:seed-tech",
        author="dave",
        title="Show us your side projects",
        age=_hours(days=8),
        content="I have been building a small weather dashboard lately. What is everyone working on?",
        replies=(
            ReplySpec(
                author="henry",
                age=_hours(days=7, hours=3),
                content="A tiny keyboard shortcut trainer, mostly to practice testing.",
            ),
            ReplySpec(
                author="emma",
                age=_hours(days=6, hours=5),
                content="A photo organizer that finally sorts my old library.",
            ),
            ReplySpec(
                author="dave",
                age=_hours(days=5, hours=2),
                content="That sounds useful, @emma, let us know how it turns out.",
            ),
        ),
    ),
    ThreadSpec(
        parent="forum:seed-help",
        author="emma",
        title="Tips for customizing your profile theme?",
        age=_hours(days=2),
        content="I am trying to make my profile feel more personal without making it hard to read.",
        replies=(
            ReplySpec(
                author="alice",
                age=_hours(days=1, hours=20),
                content="@emma start with a readable palette and one strong accent color.",
            ),
            ReplySpec(
                author="iris",
                age=_hours(days=1),
                content="The compact layout is nice if you browse on a smaller screen.",
            ),
        ),
    ),
    ThreadSpec(
        parent="forum:seed-help",
        author="grace",
        title="Recovering an old account?",
        age=_hours(days=70),
        content="Sharing my notes on getting back into an old account after a long break.",
        replies=(
            ReplySpec(
                author="henry",
                age=_hours(days=69, hours=4),
                content="Check the email you originally registered with first.",
            ),
            ReplySpec(
                author="carol",
                age=_hours(days=68, hours=2),
                content="Good call, and support can help if the old address is gone.",
            ),
        ),
        locked=True,
    ),
    ThreadSpec(
        parent="profile:alice",
        author="bob",
        title="Happy birthday Alice!",
        age=_hours(days=7),
        content="Hope you have a great day @alice, thanks for everything you do here.",
        replies=(
            ReplySpec(
                author="alice",
                age=_hours(days=6, hours=3),
                content="Thank you @bob, that really made my day!",
            ),
            ReplySpec(
                author="carol",
                age=_hours(days=5, hours=4),
                content="@alice happy birthday, hope the year ahead is a good one.",
            ),
        ),
    ),
    ThreadSpec(
        parent="profile:bob",
        author="alice",
        title="Thanks for the playlist recommendations",
        age=_hours(days=4),
        content="Just wanted to say thanks @bob, the last playlist was excellent.",
        replies=(
            ReplySpec(
                author="bob",
                age=_hours(days=3, hours=5),
                content="Anytime @alice, I will send over another one soon.",
            ),
        ),
    ),
    ThreadSpec(
        parent="profile:carol",
        author="grace",
        title="Album recommendations wanted",
        age=_hours(days=12),
        content="@carol I would love to hear what records you are most excited about.",
        replies=(
            ReplySpec(
                author="carol",
                age=_hours(days=11, hours=3),
                content="Thanks @grace, I will put together a short list this weekend.",
            ),
            ReplySpec(
                author="alice",
                age=_hours(days=10, hours=2),
                content="Seconding the request, I need some new music too.",
            ),
        ),
    ),
)


@dataclass(frozen=True)
class SeedSummary:
    users: int
    categories: int
    forum_threads: int
    profile_threads: int
    posts: int
    likes: int
    relationships: int
    relationship_events: int
    blocks: int
    active_blocks: int
    removed_blocks: int
    notifications: int
    read_notifications: int
    unread_notifications: int
    reset_counts: dict[str, int] = field(default_factory=dict)


def _seed_user(username: str, index: int, faker: Faker, now: datetime) -> User:
    email = f"{username}@{SEED_EMAIL_DOMAIN}"
    user = User.objects.filter(username=username).first()
    created = False
    if user is None:
        if User.objects.filter(email=email).exists():
            raise CommandError(
                f"Cannot seed user {username!r}: email address is already in use."
            )
        user = User.objects.create_user(
            username=username,
            email=email,
            password=SEED_PASSWORD,
        )
        created = True
    else:
        if user.email != email:
            raise CommandError(
                f"Cannot seed user {username!r}: username belongs to another account."
            )
        if user.is_superuser:
            raise CommandError(
                f"Cannot seed user {username!r}: refusing to modify a superuser."
            )

    joined_at = now - timedelta(days=420 - index * 15)
    user.bio = BIO_OVERRIDES.get(username) or faker.sentence(nb_words=18)[:500]
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.email_verified_at = joined_at + timedelta(hours=2)
    user.is_active = True
    if not user.check_password(SEED_PASSWORD):
        user.set_password(SEED_PASSWORD)
    user.save()
    if created:
        User.objects.filter(pk=user.pk).update(
            date_joined=joined_at,
            created_at=joined_at,
        )
    return user


def _theme_config(preset: str, index: int) -> dict[str, Any]:
    config = default_theme_config()
    config["preset"] = preset
    config["colors"]["accent"] = ACCENT_PRESET_TOKENS[preset]
    config["typography"] = {
        "heading": ALLOWED_FONTS[index % len(ALLOWED_FONTS)],
        "body": ALLOWED_FONTS[(index + 1) % len(ALLOWED_FONTS)],
        "scale": ALLOWED_TYPOGRAPHY_SCALES[index % len(ALLOWED_TYPOGRAPHY_SCALES)],
    }
    sections = list(ALLOWED_PROFILE_SECTIONS)
    shift = index % len(sections)
    config["layout"] = {
        "hero_style": ALLOWED_HERO_STYLES[index % len(ALLOWED_HERO_STYLES)],
        "section_order": sections[shift:] + sections[:shift],
        "density": ALLOWED_DENSITIES[index % len(ALLOWED_DENSITIES)],
    }
    config["visibility"] = {
        "show_forums": index % 2 == 0,
        "show_about": True,
    }
    return validate_theme_config(config)


def _seed_profiles(users: dict[str, User], faker: Faker) -> None:
    privacy_values = (
        UserPrivacySettings.Visibility.AUTHENTICATED,
        UserPrivacySettings.Visibility.PUBLIC,
        UserPrivacySettings.Visibility.AUTHENTICATED,
        UserPrivacySettings.Visibility.MUTUALS,
    )
    post_visibility_values = (
        UserPrivacySettings.Visibility.AUTHENTICATED,
        UserPrivacySettings.Visibility.PUBLIC,
        UserPrivacySettings.Visibility.MUTUALS,
    )
    post_policy_values = (
        UserPrivacySettings.PostOnProfile.KNOWN,
        UserPrivacySettings.PostOnProfile.MUTUALS,
        UserPrivacySettings.PostOnProfile.TRUSTED,
        UserPrivacySettings.PostOnProfile.NO_ONE,
    )
    reply_policy_values = (
        UserPrivacySettings.ReplyChoice.MUTUALS,
        UserPrivacySettings.ReplyChoice.TRUSTED,
    )
    for index, username in enumerate(USERNAMES):
        user = users[username]
        privacy, _ = UserPrivacySettings.objects.get_or_create(user=user)
        privacy.profile_visibility = (
            UserPrivacySettings.Visibility.PRIVATE
            if username == "noah"
            else privacy_values[index % len(privacy_values)]
        )
        privacy.profile_posts_visibility = post_visibility_values[
            index % len(post_visibility_values)
        ]
        if username in {"alice", "bob", "carol", "grace"}:
            privacy.who_can_post_on_profile = UserPrivacySettings.PostOnProfile.MUTUALS
        else:
            privacy.who_can_post_on_profile = post_policy_values[
                index % len(post_policy_values)
            ]
        if username in THREAD_AUTHORS:
            privacy.who_can_reply_to_my_threads = (
                UserPrivacySettings.ReplyChoice.EVERYONE_AUTHENTICATED
            )
        else:
            privacy.who_can_reply_to_my_threads = reply_policy_values[
                index % len(reply_policy_values)
            ]
        if username in PUBLIC_MENTION_USERS:
            privacy.who_can_mention_me = (
                UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED
            )
        else:
            privacy.who_can_mention_me = UserPrivacySettings.MentionChoice.MUTUALS
        privacy.show_activity = index % 2 == 0
        privacy.save()

        customization, _ = ProfileCustomization.objects.get_or_create(user=user)
        preset = ALLOWED_ACCENT_PRESETS[index % len(ALLOWED_ACCENT_PRESETS)]
        customization.display_name = faker.name()[:60]
        customization.tagline = faker.sentence(nb_words=8)[:120]
        customization.location_text = faker.city()[:80]
        customization.website_url = f"https://example.com/{username}"
        customization.accent_preset = preset
        customization.profile_layout = ALLOWED_PROFILE_LAYOUTS[
            index % len(ALLOWED_PROFILE_LAYOUTS)
        ]
        customization.theme_config = _theme_config(preset, index)
        customization.save()

        NotificationPreference.objects.get_or_create(user=user)


def _pair_relationship(user_a: User, user_b: User) -> Relationship | None:
    return Relationship.objects.filter(
        Q(from_user=user_a, to_user=user_b) | Q(from_user=user_b, to_user=user_a)
    ).first()


def _ensure_active(user_a: User, user_b: User, tier: Tier) -> Relationship:
    relationship = _pair_relationship(user_a, user_b)
    if relationship is None or relationship.status == Status.DECLINED:
        request_connection(user_a, user_b)
        accept_connection(user_b, user_a)
    elif relationship.status == Status.PENDING:
        accept_connection(relationship.to_user, relationship.from_user)
    elif relationship.status == Status.BLOCKED:
        raise CommandError(
            "Cannot seed an active relationship for a blocked user pair."
        )

    relationship = _pair_relationship(user_a, user_b)
    if relationship is None or relationship.status != Status.ACTIVE:
        raise CommandError("Failed to create an active seeded relationship.")

    current_tier = Tier(relationship.tier)
    if tier == Tier.TRUSTED:
        if current_tier == Tier.KNOWN:
            set_tier(user_a, user_b, Tier.MUTUAL)
        set_tier(user_a, user_b, Tier.TRUSTED)
    elif tier == Tier.MUTUAL and current_tier != Tier.MUTUAL:
        set_tier(user_a, user_b, Tier.MUTUAL)
    elif tier == Tier.KNOWN and current_tier != Tier.KNOWN:
        set_tier(user_a, user_b, Tier.KNOWN)
    return _pair_relationship(user_a, user_b) or relationship


def _ensure_pending(user_a: User, user_b: User) -> None:
    relationship = _pair_relationship(user_a, user_b)
    if relationship is None or relationship.status == Status.DECLINED:
        request_connection(user_a, user_b)
    elif relationship.status == Status.PENDING:
        return
    else:
        raise CommandError("Cannot seed a pending request for this user pair.")


def _ensure_declined(requester: User, recipient: User) -> None:
    relationship = _pair_relationship(requester, recipient)
    if relationship is None:
        request_connection(requester, recipient)
        decline_connection(recipient, requester)
    elif relationship.status == Status.PENDING:
        decline_connection(relationship.to_user, relationship.from_user)
    elif relationship.status == Status.DECLINED:
        return
    else:
        raise CommandError("Cannot seed a declined request for this user pair.")


def _ensure_active_block(blocker: User, blocked: User, reason: str) -> None:
    active = Block.objects.filter(
        blocker=blocker,
        blocked=blocked,
        removed_at__isnull=True,
    ).first()
    if active is None:
        block_user(blocker, blocked, reason)


def _ensure_removed_block(blocker: User, blocked: User, reason: str) -> None:
    blocks = Block.objects.filter(blocker=blocker, blocked=blocked)
    active = blocks.filter(removed_at__isnull=True).first()
    if active is not None:
        unblock_user(blocker, blocked)
        return
    if blocks.exists():
        return
    block_user(blocker, blocked, reason)
    unblock_user(blocker, blocked)


def _backdate_graph(
    existing_event_ids: set[int],
    existing_block_ids: set[int],
    now: datetime,
) -> None:
    current_event_ids = set(RelationshipEvent.objects.values_list("pk", flat=True))
    new_event_ids = current_event_ids - existing_event_ids
    events = list(RelationshipEvent.objects.filter(pk__in=new_event_ids).order_by("pk"))
    for index, event in enumerate(events):
        created_at = now - timedelta(
            days=110 - index * 2,
            minutes=index * 5,
        )
        RelationshipEvent.objects.filter(pk=event.pk).update(created_at=created_at)

    touched_relationship_ids = {event.relationship_id for event in events}
    for relationship in Relationship.objects.filter(pk__in=touched_relationship_ids):
        relationship_events = list(relationship.events.order_by("created_at", "pk"))
        if not relationship_events:
            continue
        accepted_at = next(
            (
                relationship_event.created_at
                for relationship_event in relationship_events
                if relationship_event.event_type == RelationshipEvent.EventType.ACCEPTED
            ),
            None,
        )
        if relationship.status != Status.ACTIVE:
            accepted_at = None
        Relationship.objects.filter(pk=relationship.pk).update(
            created_at=relationship_events[0].created_at,
            updated_at=relationship_events[-1].created_at,
            accepted_at=accepted_at,
        )

    current_block_ids = set(Block.objects.values_list("pk", flat=True))
    new_block_ids = current_block_ids - existing_block_ids
    for block in Block.objects.filter(pk__in=new_block_ids):
        block_relationship = _pair_relationship(block.blocker, block.blocked)
        block_events = []
        if block_relationship is not None:
            block_events = list(
                block_relationship.events.filter(
                    event_type__in=(
                        RelationshipEvent.EventType.BLOCKED,
                        RelationshipEvent.EventType.UNBLOCKED,
                    )
                ).order_by("created_at", "pk")
            )
        blocked_event = next(
            (
                event
                for event in block_events
                if event.event_type == RelationshipEvent.EventType.BLOCKED
            ),
            None,
        )
        unblocked_event = next(
            (
                event
                for event in block_events
                if event.event_type == RelationshipEvent.EventType.UNBLOCKED
            ),
            None,
        )
        created_at = (
            blocked_event.created_at if blocked_event is not None else block.created_at
        )
        removed_at = block.removed_at
        if removed_at is not None and unblocked_event is not None:
            removed_at = unblocked_event.created_at
        Block.objects.filter(pk=block.pk).update(
            created_at=created_at,
            removed_at=removed_at,
        )


def _seed_graph(users: dict[str, User], now: datetime) -> None:
    existing_event_ids = set(RelationshipEvent.objects.values_list("pk", flat=True))
    existing_block_ids = set(Block.objects.values_list("pk", flat=True))

    for first, second in TRUSTED_PAIRS:
        _ensure_active(users[first], users[second], Tier.TRUSTED)
    for first, second in MUTUAL_PAIRS:
        _ensure_active(users[first], users[second], Tier.MUTUAL)
    for first, second in KNOWN_PAIRS:
        _ensure_active(users[first], users[second], Tier.KNOWN)
    for first, second in PENDING_PAIRS:
        _ensure_pending(users[first], users[second])
    for first, second in DECLINED_PAIRS:
        _ensure_declined(users[first], users[second])
    for blocker, blocked, reason in ACTIVE_BLOCKS:
        _ensure_active_block(users[blocker], users[blocked], reason)
    for blocker, blocked, reason in REMOVED_BLOCKS:
        _ensure_removed_block(users[blocker], users[blocked], reason)

    _backdate_graph(existing_event_ids, existing_block_ids, now)


def _seed_content(
    users: dict[str, User],
    *,
    now: datetime,
    user_content_type: ContentType,
    category_content_type: ContentType,
) -> tuple[list[int], list[int]]:
    categories: dict[str, ForumCategory] = {}
    for slug, name, description in SEED_CATEGORIES:
        category, _ = ForumCategory.objects.update_or_create(
            slug=slug,
            defaults={"name": name, "description": description},
        )
        categories[slug] = category

    thread_ids: set[int] = set()
    post_ids: set[int] = set()
    for spec in THREAD_SPECS:
        parent_type, parent_key = spec.parent.split(":", 1)
        if parent_type == "forum":
            content_type = category_content_type
            object_id = categories[parent_key].pk
        else:
            content_type = user_content_type
            object_id = users[parent_key].pk

        author = users[spec.author]
        thread = Thread.objects.filter(
            title=spec.title,
            author=author,
            content_type=content_type,
            object_id=object_id,
        ).first()
        created_thread = False
        thread_time = now - spec.age
        first_post: Post | None = None
        if thread is None:
            thread, first_post = create_thread_for_parent(
                author=author,
                content_type=content_type,
                object_id=object_id,
                title=spec.title,
                content=spec.content,
            )
            created_thread = True
            Thread.objects.filter(pk=thread.pk).update(
                created_at=thread_time,
                updated_at=thread_time,
            )
            Post.objects.filter(pk=first_post.pk).update(
                created_at=thread_time,
                updated_at=thread_time,
            )
            post_ids.add(first_post.pk)
        else:
            initial_post_id = (
                Post.objects.filter(thread=thread)
                .order_by("created_at", "pk")
                .values_list("pk", flat=True)
                .first()
            )
            if initial_post_id is not None:
                post_ids.add(initial_post_id)

        thread_ids.add(thread.pk)
        reply_times: list[datetime] = []
        for reply in spec.replies:
            reply_time = now - reply.age
            reply_author = users[reply.author]
            existing_reply = Post.objects.filter(
                thread=thread,
                author=reply_author,
                content=reply.content,
            ).first()
            if existing_reply is None:
                new_reply = create_reply(thread, reply_author, reply.content)
                Post.objects.filter(pk=new_reply.pk).update(
                    created_at=reply_time,
                    updated_at=reply_time,
                )
                post_ids.add(new_reply.pk)
            else:
                post_ids.add(existing_reply.pk)
            reply_times.append(reply_time)

        if created_thread:
            last_activity = reply_times[-1] if reply_times else thread_time
            updates: dict[str, Any] = {"updated_at": last_activity}
            if spec.pinned:
                updates.update(is_pinned=True, pinned_at=thread_time)
            if spec.locked:
                updates["is_locked"] = True
            Thread.objects.filter(pk=thread.pk).update(**updates)
        else:
            if spec.pinned and not thread.is_pinned:
                Thread.objects.filter(pk=thread.pk).update(
                    is_pinned=True,
                    pinned_at=thread.created_at,
                )
            if spec.locked and not thread.is_locked:
                Thread.objects.filter(pk=thread.pk).update(is_locked=True)

    return sorted(thread_ids), sorted(post_ids)


def _likers_for(
    author: User,
    users: list[User],
    count: int,
    start: int,
) -> list[User]:
    candidates = [
        user for user in users if user.pk != author.pk and not is_blocked(user, author)
    ]
    selected: list[User] = []
    if not candidates:
        return selected
    for offset in range(len(candidates)):
        candidate = candidates[(start + offset) % len(candidates)]
        if candidate not in selected:
            selected.append(candidate)
        if len(selected) == count:
            break
    return selected


def _seed_likes(
    users: dict[str, User],
    thread_ids: list[int],
    post_ids: list[int],
) -> None:
    ordered_users = [users[username] for username in USERNAMES]
    thread_content_type = ContentType.objects.get_for_model(Thread)
    post_content_type = ContentType.objects.get_for_model(Post)

    threads = list(Thread.objects.filter(pk__in=thread_ids).select_related("author"))
    for index, thread in enumerate(threads):
        for offset, liker in enumerate(
            _likers_for(cast(User, thread.author), ordered_users, 3, index * 2)
        ):
            like, created = Like.objects.get_or_create(
                user=liker,
                content_type=thread_content_type,
                object_id=thread.pk,
            )
            if created:
                Like.objects.filter(pk=like.pk).update(
                    created_at=thread.created_at + timedelta(hours=offset + 1)
                )

    posts = list(Post.objects.filter(pk__in=post_ids).select_related("author"))
    for index, post in enumerate(posts):
        for offset, liker in enumerate(
            _likers_for(cast(User, post.author), ordered_users, 2, index * 3)
        ):
            like, created = Like.objects.get_or_create(
                user=liker,
                content_type=post_content_type,
                object_id=post.pk,
            )
            if created:
                Like.objects.filter(pk=like.pk).update(
                    created_at=post.created_at + timedelta(hours=offset + 1)
                )


def _finalize_notifications(
    existing_notification_ids: set[int],
    now: datetime,
) -> None:
    current_notification_ids = set(Notification.objects.values_list("pk", flat=True))
    new_notification_ids = current_notification_ids - existing_notification_ids
    notifications = list(
        Notification.objects.filter(pk__in=new_notification_ids).order_by("pk")
    )
    total = len(notifications)
    for index, notification in enumerate(notifications):
        created_at = now - timedelta(hours=(total - index) * 6 + 2)
        Notification.objects.filter(pk=notification.pk).update(created_at=created_at)

    ordered_notifications = list(
        Notification.objects.filter(pk__in=new_notification_ids)
        .select_related("recipient")
        .order_by("created_at", "pk")
    )
    read_count = len(ordered_notifications) // 2
    for notification in ordered_notifications[:read_count]:
        mark_read(notification.recipient, notification.pk)


def _reset_seeded_data() -> dict[str, int]:
    seeded_users = User.objects.filter(
        email__endswith=f"@{SEED_EMAIL_DOMAIN}",
        is_superuser=False,
    )
    preserved_superusers = User.objects.filter(
        email__endswith=f"@{SEED_EMAIL_DOMAIN}",
        is_superuser=True,
    ).count()
    if preserved_superusers:
        logger.warning(
            "identity.seed_dev_data.reset_preserved_superusers",
            extra={"count": preserved_superusers},
        )

    user_ids = list(seeded_users.values_list("pk", flat=True))
    categories = ForumCategory.objects.filter(slug__in=SEED_CATEGORY_SLUGS)
    category_ids = list(categories.values_list("pk", flat=True))
    user_content_type = ContentType.objects.get_for_model(User)
    category_content_type = ContentType.objects.get_for_model(ForumCategory)
    thread_content_type = ContentType.objects.get_for_model(Thread)
    post_content_type = ContentType.objects.get_for_model(Post)

    thread_query = (
        Q(author_id__in=user_ids)
        | Q(
            content_type=category_content_type,
            object_id__in=category_ids,
        )
        | Q(content_type=user_content_type, object_id__in=user_ids)
    )
    thread_ids = list(Thread.objects.filter(thread_query).values_list("pk", flat=True))
    post_query = Q(thread_id__in=thread_ids) | Q(author_id__in=user_ids)
    post_ids = list(Post.objects.filter(post_query).values_list("pk", flat=True))

    like_query = (
        Q(user_id__in=user_ids)
        | Q(content_type=thread_content_type, object_id__in=thread_ids)
        | Q(content_type=post_content_type, object_id__in=post_ids)
    )
    notification_query = (
        Q(recipient_id__in=user_ids)
        | Q(actor_id__in=user_ids)
        | Q(content_type=thread_content_type, object_id__in=thread_ids)
        | Q(content_type=post_content_type, object_id__in=post_ids)
        | Q(content_type=user_content_type, object_id__in=user_ids)
        | Q(content_type=category_content_type, object_id__in=category_ids)
    )
    subscription_query = (
        Q(user_id__in=user_ids)
        | Q(content_type=user_content_type, object_id__in=user_ids)
        | Q(content_type=category_content_type, object_id__in=category_ids)
        | Q(content_type=thread_content_type, object_id__in=thread_ids)
    )
    relationship_query = Q(from_user_id__in=user_ids) | Q(to_user_id__in=user_ids)
    relationship_ids = list(
        Relationship.objects.filter(relationship_query).values_list("pk", flat=True)
    )
    block_query = (
        Q(blocker_id__in=user_ids)
        | Q(blocked_id__in=user_ids)
        | Q(removed_by_id__in=user_ids)
    )

    from dashboard.models import Mute, Subscription

    counts: dict[str, int] = {}
    counts["likes"] = Like.objects.filter(like_query).count()
    Like.objects.filter(like_query).delete()
    counts["notifications"] = Notification.objects.filter(notification_query).count()
    Notification.objects.filter(notification_query).delete()
    counts["subscriptions"] = Subscription.objects.filter(subscription_query).count()
    Subscription.objects.filter(subscription_query).delete()
    counts["mutes"] = Mute.objects.filter(subscription_query).count()
    Mute.objects.filter(subscription_query).delete()
    counts["relationship_events"] = RelationshipEvent.objects.filter(
        Q(relationship_id__in=relationship_ids) | Q(actor_id__in=user_ids)
    ).count()
    RelationshipEvent.objects.filter(
        Q(relationship_id__in=relationship_ids) | Q(actor_id__in=user_ids)
    ).delete()
    counts["relationships"] = Relationship.objects.filter(
        pk__in=relationship_ids
    ).count()
    Relationship.objects.filter(pk__in=relationship_ids).delete()
    counts["blocks"] = Block.objects.filter(block_query).count()
    Block.objects.filter(block_query).delete()
    counts["posts"] = Post.objects.filter(
        Q(thread_id__in=thread_ids) | Q(author_id__in=user_ids)
    ).count()
    Post.objects.filter(
        Q(thread_id__in=thread_ids) | Q(author_id__in=user_ids)
    ).delete()
    counts["threads"] = Thread.objects.filter(pk__in=thread_ids).count()
    Thread.objects.filter(pk__in=thread_ids).delete()
    counts["categories"] = categories.count()
    categories.delete()
    counts["users"] = seeded_users.count()
    seeded_users.delete()

    logger.info(
        "identity.seed_dev_data.reset",
        extra=counts,
    )
    return counts


def _build_summary(
    users: dict[str, User],
    thread_ids: list[int],
    post_ids: list[int],
    reset_counts: dict[str, int],
) -> SeedSummary:
    user_ids = [user.pk for user in users.values()]
    user_content_type = ContentType.objects.get_for_model(User)
    category_content_type = ContentType.objects.get_for_model(ForumCategory)
    thread_content_type = ContentType.objects.get_for_model(Thread)
    post_content_type = ContentType.objects.get_for_model(Post)

    threads = Thread.objects.filter(pk__in=thread_ids)
    relationships = Relationship.objects.filter(
        from_user_id__in=user_ids,
        to_user_id__in=user_ids,
    )
    blocks = Block.objects.filter(
        blocker_id__in=user_ids,
        blocked_id__in=user_ids,
    )
    notifications = Notification.objects.filter(
        recipient_id__in=user_ids,
    ).filter(Q(actor_id__in=user_ids) | Q(actor__isnull=True))
    likes = Like.objects.filter(user_id__in=user_ids).filter(
        Q(content_type=thread_content_type, object_id__in=thread_ids)
        | Q(content_type=post_content_type, object_id__in=post_ids)
    )
    return SeedSummary(
        users=User.objects.filter(pk__in=user_ids).count(),
        categories=ForumCategory.objects.filter(slug__in=SEED_CATEGORY_SLUGS).count(),
        forum_threads=threads.filter(content_type=category_content_type).count(),
        profile_threads=threads.filter(content_type=user_content_type).count(),
        posts=Post.objects.filter(pk__in=post_ids).count(),
        likes=likes.count(),
        relationships=relationships.count(),
        relationship_events=RelationshipEvent.objects.filter(
            relationship__in=relationships
        ).count(),
        blocks=blocks.count(),
        active_blocks=blocks.filter(removed_at__isnull=True).count(),
        removed_blocks=blocks.filter(removed_at__isnull=False).count(),
        notifications=notifications.count(),
        read_notifications=notifications.filter(is_read=True).count(),
        unread_notifications=notifications.filter(is_read=False).count(),
        reset_counts=reset_counts,
    )


def seed_dev_data(*, reset: bool = False) -> SeedSummary:
    """Seed deterministic local development data and return generated counts."""
    with override_settings(REALTIME_BACKEND="memory"), transaction.atomic():
        reset_counts = _reset_seeded_data() if reset else {}
        existing_notification_ids = set(
            Notification.objects.values_list("pk", flat=True)
        )
        faker = Faker()
        faker.seed_instance(42)
        now = timezone.now()

        users = {
            username: _seed_user(username, index, faker, now)
            for index, username in enumerate(USERNAMES)
        }
        _seed_profiles(users, faker)
        _seed_graph(users, now)

        user_content_type = ContentType.objects.get_for_model(User)
        category_content_type = ContentType.objects.get_for_model(ForumCategory)
        thread_ids, post_ids = _seed_content(
            users,
            now=now,
            user_content_type=user_content_type,
            category_content_type=category_content_type,
        )
        _seed_likes(users, thread_ids, post_ids)
        _finalize_notifications(existing_notification_ids, now)
        summary = _build_summary(
            users,
            thread_ids,
            post_ids,
            reset_counts,
        )

    logger.info(
        "identity.seed_dev_data.completed",
        extra={
            "users": summary.users,
            "categories": summary.categories,
            "forum_threads": summary.forum_threads,
            "profile_threads": summary.profile_threads,
            "posts": summary.posts,
            "likes": summary.likes,
            "relationships": summary.relationships,
            "notifications": summary.notifications,
        },
    )
    return summary
