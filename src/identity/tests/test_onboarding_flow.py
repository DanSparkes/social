from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from identity.forms import ProfileActivationForm
from identity.models import User

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _make_user(
    *,
    username: str = "member",
    email: str = "member@example.com",
    onboarding_step: str = User.OnboardingStep.VERIFY_EMAIL,
    email_verified_at: Any = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=email,
        password="password123",  # nosec B106
    )
    user.onboarding_step = onboarding_step
    user.email_verified_at = email_verified_at
    user.save(update_fields=["onboarding_step", "email_verified_at"])
    return user


def _verified_profile_user() -> User:
    return _make_user(
        onboarding_step=User.OnboardingStep.PROFILE_SETUP,
        email_verified_at=timezone.now(),
    )


def _response_messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _followed_paths(response: Any) -> list[str]:
    return [urlsplit(url).path for url, _ in response.redirect_chain]


class TestOnboardingGating:
    def test_anonymous_user_redirects_to_login(self, client: Client) -> None:
        response = client.get(reverse("onboarding"))

        assert response.status_code == 302
        parsed = urlsplit(response.url)
        assert parsed.path == reverse("login")
        assert parse_qs(parsed.query) == {"next": [reverse("onboarding")]}

    def test_verify_email_step_redirects_to_pending_without_loop(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("onboarding"), follow=True)

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        assert _followed_paths(response) == [reverse("verify_email")]
        assert len(response.redirect_chain) == 1

    def test_verify_email_step_preserves_safe_next(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(f"{reverse('onboarding')}?next=%2Fforums%2F", follow=True)

        assert response.status_code == 200
        assert len(response.redirect_chain) == 1
        location, status = response.redirect_chain[0]
        assert status == 302
        parsed = urlsplit(location)
        assert parsed.path == reverse("verify_email")
        assert parse_qs(parsed.query) == {"next": ["/forums/"]}
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]

    def test_verify_email_step_drops_external_next(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(
            f"{reverse('onboarding')}?next=https%3A%2F%2Fevil.example%2Fsteal"
        )

        assert response.status_code == 302
        parsed = urlsplit(response.url)
        assert parsed.path == reverse("verify_email")
        assert parse_qs(parsed.query) == {}

    def test_unverified_user_blocked_from_app_route_follows_without_loop(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("home"), follow=True)

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        assert _followed_paths(response) == [
            reverse("onboarding"),
            reverse("verify_email"),
        ]
        assert len(response.redirect_chain) == 2

    @pytest.mark.parametrize("path", ["/forums/", "/u/member/"])
    def test_unverified_user_blocked_from_app_routes_redirects_to_onboarding(
        self, client: Client, path: str
    ) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(path)

        assert response.status_code == 302
        parsed = urlsplit(response.url)
        assert parsed.path == reverse("onboarding")
        assert parse_qs(parsed.query) == {"next": [path]}

    def test_profile_setup_without_verified_email_redirects_to_verify_email(
        self, client: Client
    ) -> None:
        user = _make_user(onboarding_step=User.OnboardingStep.PROFILE_SETUP)
        client.force_login(user)

        response = client.get(reverse("onboarding"), follow=True)

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        assert "identity/onboarding/profile_setup.html" not in [
            template.name for template in response.templates
        ]
        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert user.email_verified_at is None

    def test_profile_setup_without_verified_email_cannot_complete_by_post(
        self, client: Client
    ) -> None:
        user = _make_user(onboarding_step=User.OnboardingStep.PROFILE_SETUP)
        client.force_login(user)

        response = client.post(reverse("onboarding"), {"bio": "Bypass attempt"})

        assert response.status_code == 302
        parsed = urlsplit(response.url)
        assert parsed.path == reverse("verify_email")
        user.refresh_from_db()
        assert user.bio == ""
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert user.email_verified_at is None

    def test_verified_but_unadvanced_step_transitions_to_profile_setup(
        self, client: Client
    ) -> None:
        user = _make_user(email_verified_at=timezone.now())
        client.force_login(user)

        response = client.get(reverse("onboarding"))

        assert response.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in response.templates
        ]
        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP


class TestProfileSetup:
    def test_verified_profile_user_renders_activation_form(
        self, client: Client
    ) -> None:
        user = _verified_profile_user()
        client.force_login(user)

        response = client.get(reverse("onboarding"))

        assert response.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in response.templates
        ]
        form = response.context["form"]
        assert isinstance(form, ProfileActivationForm)
        content = response.content.decode()
        assert f'action="{reverse("onboarding")}"' in content
        assert 'name="bio"' in content
        assert 'name="csrfmiddlewaretoken"' in content
        assert 'name="password1"' not in content
        assert 'name="password2"' not in content

    def test_post_valid_saves_bio_completes_and_redirects_home(
        self, client: Client, caplog: Any
    ) -> None:
        user = _verified_profile_user()
        verified_at = user.email_verified_at
        client.force_login(user)

        with caplog.at_level(logging.INFO, logger="identity.access"):
            response = client.post(
                reverse("onboarding"), {"bio": "Ready to join the network"}
            )

        assert response.status_code == 302
        assert response.url == reverse("home")
        user.refresh_from_db()
        assert user.bio == "Ready to join the network"
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert user.email_verified_at == verified_at
        messages = _response_messages(response)
        assert any("profile is ready" in message.lower() for message in messages)
        transitions = [
            record
            for record in caplog.records
            if record.name == "identity.access"
            and record.getMessage() == "identity.onboarding_step.transitioned"
        ]
        assert len(transitions) == 1
        assert vars(transitions[0]).get("user_id") == user.pk
        assert (
            vars(transitions[0]).get("from_step") == User.OnboardingStep.PROFILE_SETUP
        )
        assert vars(transitions[0]).get("to_step") == User.OnboardingStep.COMPLETED

    def test_post_valid_honors_safe_next(self, client: Client) -> None:
        user = _verified_profile_user()
        client.force_login(user)

        response = client.post(
            reverse("onboarding"),
            {"bio": "Hello", "next": "/forums/"},
        )

        assert response.status_code == 302
        assert response.url == "/forums/"
        user.refresh_from_db()
        assert user.bio == "Hello"
        assert user.onboarding_step == User.OnboardingStep.COMPLETED

    @pytest.mark.parametrize(
        "unsafe_next",
        [
            "https://evil.example/steal",
            "//evil.example/steal",
            "http://evil.example/steal",
        ],
    )
    def test_post_valid_drops_unsafe_next(
        self, client: Client, unsafe_next: str
    ) -> None:
        user = _verified_profile_user()
        client.force_login(user)

        response = client.post(
            reverse("onboarding"),
            {"bio": "Hello", "next": unsafe_next},
        )

        assert response.status_code == 302
        assert response.url == reverse("home")
        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.COMPLETED

    def test_invalid_post_rerenders_errors_and_preserves_state(
        self, client: Client
    ) -> None:
        user = _verified_profile_user()
        client.force_login(user)

        response = client.post(reverse("onboarding"), {"bio": "x" * 501})

        assert response.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in response.templates
        ]
        form = response.context["form"]
        assert "bio" in form.errors
        user.refresh_from_db()
        assert user.bio == ""
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        messages = _response_messages(response)
        assert any("correct the errors" in message.lower() for message in messages)

    def test_get_includes_safe_next_in_hidden_field(self, client: Client) -> None:
        user = _verified_profile_user()
        client.force_login(user)

        response = client.get(f"{reverse('onboarding')}?next=%2Fforums%2F")

        assert response.status_code == 200
        assert response.context["next"] == "/forums/"
        content = response.content.decode()
        assert '<input type="hidden" name="next" value="/forums/">' in content

    def test_get_drops_unsafe_next(self, client: Client) -> None:
        user = _verified_profile_user()
        client.force_login(user)

        response = client.get(
            f"{reverse('onboarding')}?next=https%3A%2F%2Fevil.example%2Fsteal"
        )

        assert response.status_code == 200
        assert response.context["next"] == ""
        assert "evil.example" not in response.content.decode()


class TestCompletedOnboarding:
    def test_completed_user_redirects_home(self, client: Client) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        response = client.get(reverse("onboarding"))

        assert response.status_code == 302
        assert response.url == reverse("home")

    def test_completed_user_honors_safe_next(self, client: Client) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        response = client.get(f"{reverse('onboarding')}?next=%2Fforums%2F")

        assert response.status_code == 302
        assert response.url == "/forums/"

    @pytest.mark.parametrize(
        "unsafe_next",
        [
            "https://evil.example/steal",
            "//evil.example/steal",
            "http%3A%2F%2Fevil.example%2Fsteal",
        ],
    )
    def test_completed_user_drops_unsafe_next(
        self, client: Client, unsafe_next: str
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        response = client.get(f"{reverse('onboarding')}?next={unsafe_next}")

        assert response.status_code == 302
        assert response.url == reverse("home")

    def test_onboarding_url_name_and_path(self, client: Client) -> None:
        assert reverse("onboarding") == "/onboarding"
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        response = client.get("/onboarding")

        assert response.status_code == 302
        assert response.url == reverse("home")

    def test_verified_user_redirected_from_verify_email_lands_on_profile_setup(
        self, client: Client
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
            email_verified_at=timezone.now() - timedelta(hours=1),
        )
        client.force_login(user)

        response = client.get(reverse("verify_email"), follow=True)

        assert response.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in response.templates
        ]
        assert _followed_paths(response) == [reverse("home"), reverse("onboarding")]

    def test_unverified_user_can_reach_verify_and_resend_routes(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)

        for url_name in ("verify_email", "verify_email_resend"):
            response = client.get(reverse(url_name))
            assert response.status_code == 200
