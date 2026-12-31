import logging

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from forum.models import ForumCategory, Like, Post, Thread
from forum.tests.test_forum import FakeRedis

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr("forum.views._redis", fake)
    monkeypatch.setattr("forum.templatetags.forum_likes._redis", fake)
    yield fake


def _make_user(username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user):
    client = Client()
    client.force_login(user)
    return client


def _make_forum_thread(author, *, title="Thread title", content="<p>Thread body</p>"):
    category = ForumCategory.objects.create(
        name="General",
        slug="general",
        description="General discussion",
    )
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    post = Post.objects.create(thread=thread, author=author, content=content)
    return category, thread, post


def _make_profile_thread(
    owner, *, author=None, title="Profile thread", content="<p>Body</p>"
):
    thread = Thread.objects.create(
        title=title,
        author=author or owner,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )
    post = Post.objects.create(thread=thread, author=thread.author, content=content)
    return thread, post


def _add_reply(thread, author, content="<p>Reply</p>"):
    return Post.objects.create(thread=thread, author=author, content=content)


def _delete_url(post):
    return reverse("delete_post", kwargs={"post_pk": post.pk})


def _thread_url(category, thread):
    return reverse(
        "thread_detail", kwargs={"slug": category.slug, "thread_pk": thread.pk}
    )


def _profile_thread_url(owner, thread):
    return reverse(
        "profile_thread_detail",
        kwargs={"username": owner.username, "thread_pk": thread.pk},
    )


@pytest.mark.django_db
def test_author_sees_delete_for_own_forum_op_without_replies():
    author = _make_user("alice")
    category, thread, op = _make_forum_thread(author)
    client = _client_for(author)

    response = client.get(_thread_url(category, thread))

    assert response.status_code == 200
    assert f'action="{_delete_url(op)}"' in response.content.decode()


@pytest.mark.django_db
def test_op_delete_button_hidden_once_thread_has_replies():
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, op = _make_forum_thread(author)
    _add_reply(thread, other)
    client = _client_for(author)

    response = client.get(_thread_url(category, thread))

    assert response.status_code == 200
    assert f'action="{_delete_url(op)}"' not in response.content.decode()


@pytest.mark.django_db
def test_author_sees_delete_for_own_replies_only():
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, op = _make_forum_thread(author)
    own_reply = _add_reply(thread, author)
    other_reply = _add_reply(thread, author=other)
    client = _client_for(author)

    response = client.get(_thread_url(category, thread))
    content = response.content.decode()

    assert response.status_code == 200
    assert f'action="{_delete_url(own_reply)}"' in content
    assert f'action="{_delete_url(other_reply)}"' not in content


@pytest.mark.django_db
def test_profile_page_shows_delete_only_for_viewers_own_replies():
    owner = _make_user("alice")
    other = _make_user("bob")
    thread, op = _make_profile_thread(owner)
    own_reply = _add_reply(thread, owner)
    other_reply = _add_reply(thread, other)

    owner_client = _client_for(owner)
    response = owner_client.get(reverse("profile", kwargs={"username": owner.username}))
    content = response.content.decode()

    assert response.status_code == 200
    assert f'action="{_delete_url(op)}"' not in content
    assert f'action="{_delete_url(own_reply)}"' in content
    assert f'action="{_delete_url(other_reply)}"' not in content

    other_client = _client_for(other)
    response = other_client.get(reverse("profile", kwargs={"username": owner.username}))
    content = response.content.decode()
    assert f'action="{_delete_url(own_reply)}"' not in content
    assert f'action="{_delete_url(op)}"' not in content


@pytest.mark.django_db
def test_profile_thread_detail_renders_delete_for_own_reply():
    owner = _make_user("alice")
    author = _make_user("bob")
    thread, _ = _make_profile_thread(owner)
    reply = _add_reply(thread, author)
    client = _client_for(author)

    response = client.get(_profile_thread_url(owner, thread))

    assert response.status_code == 200
    assert f'action="{_delete_url(reply)}"' in response.content.decode()


@pytest.mark.django_db
def test_new_profile_thread_response_includes_delete_for_op():
    owner = _make_user("alice")
    client = _client_for(owner)

    response = client.post(
        reverse("create_profile_thread", kwargs={"user_id": owner.pk}),
        {"title": "Hello", "content": "<p>Hi</p>"},
    )

    assert response.status_code == 200
    thread = Thread.objects.get(author=owner)
    post = thread.forum_posts.get()
    assert f'action="{_delete_url(post)}"' in response.content.decode()


@pytest.mark.django_db
def test_author_deletes_own_forum_reply(caplog):
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, op = _make_forum_thread(author)
    reply = _add_reply(thread, other)
    reply.author = author
    reply.save(update_fields=["author"])
    like = Like.objects.create(
        user=other,
        content_type=ContentType.objects.get_for_model(Post),
        object_id=reply.pk,
    )
    client = _client_for(author)
    caplog.set_level(logging.INFO, logger="forum.views")

    response = client.post(_delete_url(reply))

    assert response.status_code == 302
    assert response["Location"] == _thread_url(category, thread)
    assert not Post.objects.filter(pk=reply.pk).exists()
    assert not Like.objects.filter(pk=like.pk).exists()
    assert Thread.objects.filter(pk=thread.pk).exists()
    assert Post.objects.filter(pk=op.pk).exists()
    assert "forum.post.deleted" in caplog.text


@pytest.mark.django_db
def test_author_deletes_own_profile_reply():
    owner = _make_user("alice")
    author = _make_user("bob")
    thread, op = _make_profile_thread(owner)
    reply = _add_reply(thread, author)
    client = _client_for(author)

    response = client.post(_delete_url(reply))

    assert response.status_code == 302
    assert response["Location"] == _profile_thread_url(owner, thread)
    assert not Post.objects.filter(pk=reply.pk).exists()
    assert Post.objects.filter(pk=op.pk).exists()
    assert Thread.objects.filter(pk=thread.pk).exists()


@pytest.mark.django_db
def test_author_deletes_empty_forum_thread_and_cleans_likes():
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, op = _make_forum_thread(author)
    post_like = Like.objects.create(
        user=other,
        content_type=ContentType.objects.get_for_model(Post),
        object_id=op.pk,
    )
    thread_like = Like.objects.create(
        user=other,
        content_type=ContentType.objects.get_for_model(Thread),
        object_id=thread.pk,
    )
    client = _client_for(author)

    response = client.post(_delete_url(op))

    assert response.status_code == 302
    assert response["Location"] == reverse(
        "forum_detail", kwargs={"slug": category.slug}
    )
    assert not Thread.objects.filter(pk=thread.pk).exists()
    assert not Post.objects.filter(pk=op.pk).exists()
    assert not Like.objects.filter(pk=post_like.pk).exists()
    assert not Like.objects.filter(pk=thread_like.pk).exists()


@pytest.mark.django_db
def test_author_deletes_empty_profile_thread():
    owner = _make_user("alice")
    author = _make_user("bob")
    thread, op = _make_profile_thread(owner, author=author)
    client = _client_for(author)

    response = client.post(_delete_url(op))

    assert response.status_code == 302
    assert response["Location"] == reverse(
        "profile", kwargs={"username": owner.username}
    )
    assert not Thread.objects.filter(pk=thread.pk).exists()
    assert not Post.objects.filter(pk=op.pk).exists()


@pytest.mark.django_db
def test_op_delete_blocked_when_replies_exist(caplog):
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, op = _make_forum_thread(author)
    _add_reply(thread, other)
    client = _client_for(author)
    caplog.set_level(logging.INFO, logger="forum.views")

    response = client.post(_delete_url(op))

    assert response.status_code == 400
    assert b"Cannot delete a thread that already has replies." in response.content
    assert Thread.objects.filter(pk=thread.pk).exists()
    assert Post.objects.filter(pk=op.pk).exists()
    assert "forum.post.delete_rejected" in caplog.text


@pytest.mark.django_db
def test_op_delete_blocked_when_only_hidden_reply_exists():
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, op = _make_forum_thread(author)
    hidden_reply = _add_reply(thread, other)
    hidden_reply.is_hidden = True
    hidden_reply.save(update_fields=["is_hidden"])
    client = _client_for(author)

    response = client.post(_delete_url(op))

    assert response.status_code == 400
    assert Thread.objects.filter(pk=thread.pk).exists()


@pytest.mark.django_db
def test_non_author_cannot_delete_post():
    author = _make_user("alice")
    other = _make_user("bob")
    category, thread, _ = _make_forum_thread(author)
    reply = _add_reply(thread, author)
    client = _client_for(other)

    response = client.post(_delete_url(reply))

    assert response.status_code == 404
    assert Post.objects.filter(pk=reply.pk).exists()


@pytest.mark.django_db
def test_hidden_post_cannot_be_deleted_by_author():
    author = _make_user("alice")
    category, thread, _ = _make_forum_thread(author)
    reply = _add_reply(thread, author)
    reply.is_hidden = True
    reply.save(update_fields=["is_hidden"])
    client = _client_for(author)

    response = client.post(_delete_url(reply))

    assert response.status_code == 404
    assert Post.objects.filter(pk=reply.pk).exists()


@pytest.mark.django_db
def test_hidden_thread_cannot_be_deleted_by_author():
    author = _make_user("alice")
    category, thread, op = _make_forum_thread(author)
    thread.is_hidden = True
    thread.save(update_fields=["is_hidden"])
    client = _client_for(author)

    response = client.post(_delete_url(op))

    assert response.status_code == 404
    assert Thread.objects.filter(pk=thread.pk).exists()


@pytest.mark.django_db
def test_delete_requires_post():
    author = _make_user("alice")
    category, thread, reply = _make_forum_thread(author)
    reply = _add_reply(thread, author)
    client = _client_for(author)

    response = client.get(_delete_url(reply))

    assert response.status_code == 405
    assert Post.objects.filter(pk=reply.pk).exists()


@pytest.mark.django_db
def test_delete_requires_login():
    author = _make_user("alice")
    category, thread, reply = _make_forum_thread(author)
    reply = _add_reply(thread, author)
    client = Client()

    response = client.post(_delete_url(reply))

    assert response.status_code == 302
    assert "/login/" in response["Location"]
    assert Post.objects.filter(pk=reply.pk).exists()


@pytest.mark.django_db
def test_deleting_profile_reply_returns_to_profile_when_next_given():
    owner = _make_user("alice")
    author = _make_user("bob")
    thread, _ = _make_profile_thread(owner)
    reply = _add_reply(thread, author)
    client = _client_for(author)
    profile_url = reverse("profile", kwargs={"username": owner.username})
    next_url = f"{profile_url}#thread-{thread.pk}"

    response = client.post(_delete_url(reply), {"next": next_url})

    assert response.status_code == 302
    assert response["Location"] == next_url
    assert not Post.objects.filter(pk=reply.pk).exists()


@pytest.mark.django_db
def test_delete_ignores_unsafe_next_url():
    owner = _make_user("alice")
    author = _make_user("bob")
    thread, _ = _make_profile_thread(owner)
    reply = _add_reply(thread, author)
    client = _client_for(author)

    response = client.post(_delete_url(reply), {"next": "https://evil.example/phish"})

    assert response.status_code == 302
    assert response["Location"] == _profile_thread_url(owner, thread)


@pytest.mark.django_db
def test_profile_delete_uses_styled_confirmation_and_profile_return():
    owner = _make_user("alice")
    thread, _ = _make_profile_thread(owner)
    _add_reply(thread, owner)
    client = _client_for(owner)
    profile_url = reverse("profile", kwargs={"username": owner.username})

    response = client.get(profile_url)
    content = response.content.decode()

    assert response.status_code == 200
    assert 'onsubmit="return confirm(' not in content
    assert 'aria-label="Delete post?"' in content
    assert f'value="{profile_url}#thread-{thread.pk}"' in content
