import pytest
from dashboard.models import Mute, Subscription
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from forum.models import ForumCategory, Like, Post, Thread
from identity.models import User

ALLOWED_KINDS: tuple[str, ...] = ("user", "category", "thread")
DISALLOWED_KINDS: tuple[str, ...] = ("post", "like")


def make_user(username: str = "alice", email: str = "alice@example.com") -> User:
    return User.objects.create_user(
        username=username,
        email=email,
        password="password123",
    )


def make_category(name: str, slug: str) -> ForumCategory:
    return ForumCategory.objects.create(name=name, slug=slug, description="")


def make_thread(
    author: User, category: ForumCategory, title: str = "Test thread"
) -> Thread:
    return Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )


def make_post(author: User) -> Post:
    category = make_category("Disallowed category", "disallowed-category")
    thread = make_thread(author, category, title="Disallowed thread")
    return Post.objects.create(thread=thread, author=author, content="Hello")


def allowed_target(kind: str, user: User) -> tuple[ContentType, int]:
    if kind == "user":
        return ContentType.objects.get_for_model(User), user.pk

    category = make_category(f"Category {kind}", f"category-{kind}")
    if kind == "category":
        return ContentType.objects.get_for_model(ForumCategory), category.pk

    if kind == "thread":
        thread = make_thread(user, category)
        return ContentType.objects.get_for_model(Thread), thread.pk

    raise ValueError(f"Unknown target kind: {kind}")


def disallowed_target(kind: str, user: User) -> tuple[ContentType, int]:
    if kind == "post":
        post = make_post(user)
        return ContentType.objects.get_for_model(Post), post.pk

    if kind == "like":
        return ContentType.objects.get_for_model(Like), 1

    raise ValueError(f"Unknown disallowed target kind: {kind}")


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ALLOWED_KINDS)
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_create_allowed_target(
    model: type[Subscription] | type[Mute], kind: str
) -> None:
    user = make_user()
    content_type, object_id = allowed_target(kind, user)

    row = model.objects.create(
        user=user, content_type=content_type, object_id=object_id
    )

    assert row.user_id == user.pk
    assert row.content_type_id == content_type.pk
    assert row.object_id == object_id
    assert row.content_object is not None
    assert row.content_object.pk == object_id
    assert row.content_object.__class__ is content_type.model_class()


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_duplicate_target_rejected(
    model: type[Subscription] | type[Mute],
) -> None:
    user = make_user()
    content_type, object_id = allowed_target("category", user)
    model.objects.create(user=user, content_type=content_type, object_id=object_id)

    with pytest.raises(IntegrityError), transaction.atomic():
        model.objects.create(user=user, content_type=content_type, object_id=object_id)


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_same_target_different_user_allowed(
    model: type[Subscription] | type[Mute],
) -> None:
    user = make_user()
    other_user = make_user(username="bob", email="bob@example.com")
    content_type, object_id = allowed_target("category", user)

    model.objects.create(user=user, content_type=content_type, object_id=object_id)
    model.objects.create(
        user=other_user, content_type=content_type, object_id=object_id
    )

    assert (
        model.objects.filter(content_type=content_type, object_id=object_id).count()
        == 2
    )


@pytest.mark.django_db
def test_mute_reason_defaults_to_blank() -> None:
    user = make_user()
    content_type, object_id = allowed_target("user", user)

    mute = Mute.objects.create(
        user=user, content_type=content_type, object_id=object_id
    )

    assert mute.reason == ""


@pytest.mark.django_db
def test_mute_reason_persists() -> None:
    user = make_user()
    content_type, object_id = allowed_target("user", user)

    mute = Mute.objects.create(
        user=user,
        content_type=content_type,
        object_id=object_id,
        reason="Too noisy",
    )
    mute.refresh_from_db()

    assert mute.reason == "Too noisy"


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ALLOWED_KINDS)
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_clean_accepts_existing_allowed_target(
    model: type[Subscription] | type[Mute], kind: str
) -> None:
    user = make_user()
    content_type, object_id = allowed_target(kind, user)

    row = model(user=user, content_type=content_type, object_id=object_id)
    row.full_clean()


@pytest.mark.django_db
@pytest.mark.parametrize("kind", DISALLOWED_KINDS)
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_clean_rejects_disallowed_content_type(
    model: type[Subscription] | type[Mute], kind: str
) -> None:
    user = make_user()
    content_type, object_id = disallowed_target(kind, user)

    row = model(user=user, content_type=content_type, object_id=object_id)
    with pytest.raises(ValidationError) as excinfo:
        row.full_clean()

    assert excinfo.value.message_dict == {"content_type": ["Unsupported target type."]}


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ALLOWED_KINDS)
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_clean_rejects_nonexistent_target(
    model: type[Subscription] | type[Mute], kind: str
) -> None:
    user = make_user()
    content_type, _ = allowed_target(kind, user)

    row = model(user=user, content_type=content_type, object_id=999999)
    with pytest.raises(ValidationError) as excinfo:
        row.full_clean()

    assert excinfo.value.message_dict == {
        "object_id": ["Target object does not exist."]
    }


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_clean_rejects_missing_content_type(
    model: type[Subscription] | type[Mute],
) -> None:
    user = make_user()

    row = model(user=user, object_id=1)
    with pytest.raises(ValidationError) as excinfo:
        row.clean()

    assert excinfo.value.message_dict == {"content_type": ["Content type is required."]}


@pytest.mark.django_db
@pytest.mark.parametrize("object_id", [None, 0, "not-an-int"])
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_clean_rejects_missing_or_invalid_object_id(
    model: type[Subscription] | type[Mute], object_id: object
) -> None:
    user = make_user()
    content_type = ContentType.objects.get_for_model(User)

    row = model(user=user, content_type=content_type, object_id=object_id)
    with pytest.raises(ValidationError) as excinfo:
        row.clean()

    expected = (
        ["Object id is required."]
        if object_id in (None, 0)
        else ["Target object does not exist."]
    )
    assert excinfo.value.message_dict == {"object_id": expected}


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Subscription, Mute])
def test_str_uses_ids_without_user_pii(
    model: type[Subscription] | type[Mute],
) -> None:
    user = make_user()
    content_type, object_id = allowed_target("category", user)

    row = model.objects.create(
        user=user, content_type=content_type, object_id=object_id
    )
    rendered = str(row)

    assert str(row.pk) in rendered
    assert str(user.pk) in rendered
    assert str(content_type.pk) in rendered
    assert str(object_id) in rendered
    assert user.username not in rendered
    assert user.email not in rendered
