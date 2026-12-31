from importlib import import_module

import pytest
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.test import Client
from identity.models import Invitation, UserPrivacySettings
from identity.signals import create_privacy_settings

User = get_user_model()


@pytest.fixture
def client():
    """Provide a Django test client."""
    return Client()


@pytest.fixture
def test_user(db):
    """Create a test user with completed onboarding."""
    user = User.objects.create_user(
        username="testuser", email="test@example.com", password="password123"
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


@pytest.fixture
def authenticated_client(client, test_user):
    """Provide an authenticated client."""
    client.force_login(test_user)
    return client


@pytest.mark.django_db
class TestProfileView:
    """Tests for profile view."""

    def test_profile_view_requires_authentication(self, client, test_user):
        """Access control: Unauthenticated users are redirected to login."""
        url = f"/u/{test_user.username}/"
        response = client.get(url)

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    def test_profile_view_authenticated_success(self, authenticated_client, test_user):
        """Happy path: Authenticated user can view profile."""
        url = f"/u/{test_user.username}/"
        response = authenticated_client.get(url)

        assert response.status_code == 200
        assert test_user.username in str(response.content)

    def test_profile_view_authenticated_view_other_user(self, authenticated_client, db):
        """Happy path: Authenticated user can view another user's profile."""
        other_user = User.objects.create_user(
            username="otheruser", email="other@example.com", password="password123"
        )
        other_user.onboarding_step = User.OnboardingStep.COMPLETED
        other_user.save()

        url = f"/u/{other_user.username}/"
        response = authenticated_client.get(url)

        assert response.status_code == 200
        assert other_user.username in str(response.content)

    def test_profile_view_blocked_user_returns_friendly_404(
        self, authenticated_client, test_user, db
    ):
        """Blocked viewers get a friendly 404 instead of the debug URLconf page."""
        from graph import services

        blocker = User.objects.create_user(
            username="blocker", email="blocker@example.com", password="password123"
        )
        blocker.onboarding_step = User.OnboardingStep.COMPLETED
        blocker.save()
        services.block_user(blocker, test_user)

        response = authenticated_client.get(f"/u/{blocker.username}/")

        assert response.status_code == 404
        assert "identity/profile_unavailable.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "Profile unavailable" in content
        assert "Page not found" not in content
        assert "URLconf" not in content
        assert blocker.email not in content

    def test_profile_view_nonexistent_user_404(self, authenticated_client):
        """Error handling: 404 for non-existent user."""
        url = "/u/nonexistentuser999/"
        response = authenticated_client.get(url)

        assert response.status_code == 404

    def test_profile_view_empty_username(self, authenticated_client):
        """Edge case: Empty username returns 404."""
        url = "/u//"
        response = authenticated_client.get(url)

        assert response.status_code == 404

    def test_profile_view_max_length_username(self, authenticated_client, db):
        """Edge case: Maximum length username (150 chars for Django User)."""
        max_username = "a" * 150
        user = User.objects.create_user(
            username=max_username, email="maxuser@example.com", password="password123"
        )
        user.onboarding_step = User.OnboardingStep.COMPLETED
        user.save()

        url = f"/u/{max_username}/"
        response = authenticated_client.get(url)

        assert response.status_code == 200

    def test_profile_view_special_characters_username(self, authenticated_client, db):
        """Edge case: Username with allowed special characters."""
        special_user = User.objects.create_user(
            username="test_user-123",
            email="special@example.com",
            password="password123",
        )
        special_user.onboarding_step = User.OnboardingStep.COMPLETED
        special_user.save()

        url = f"/u/{special_user.username}/"
        response = authenticated_client.get(url)

        assert response.status_code == 200

    def test_profile_view_case_sensitive(self, authenticated_client, test_user):
        """Edge case: Username case sensitivity."""
        url = f"/u/{test_user.username.upper()}/"
        response = authenticated_client.get(url)

        # Django User model is case-sensitive, so uppercase should return 404
        assert response.status_code == 404

    def test_profile_view_sql_injection_attempt(self, authenticated_client):
        """Security: SQL injection attempt in username."""
        malicious_username = "admin'--"
        url = f"/u/{malicious_username}/"
        response = authenticated_client.get(url)

        assert response.status_code == 404

    def test_profile_view_with_incomplete_onboarding(self, client, db):
        """Access control: User with incomplete onboarding is redirected."""
        incomplete_user = User.objects.create_user(
            username="incomplete",
            email="incomplete@example.com",
            password="password123",
        )
        # Don't set onboarding_step to COMPLETED

        client.force_login(incomplete_user)
        url = f"/u/{incomplete_user.username}/"
        response = client.get(url)

        # Should redirect to onboarding with a safe next destination
        assert response.status_code == 302
        assert response.url == "/onboarding?next=%2Fu%2Fincomplete%2F"


@pytest.mark.django_db
class TestProfileEditView:
    """Tests for profile edit view with authorization."""

    def test_profile_edit_requires_authentication(self, client, test_user):
        """Access control: Unauthenticated users are redirected to login."""
        url = f"/u/{test_user.username}/edit/"
        response = client.get(url)

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    def test_profile_edit_own_profile_success(self, authenticated_client, test_user):
        """Happy path: User can edit their own profile."""
        url = f"/u/{test_user.username}/edit/"
        response = authenticated_client.get(url)

        assert response.status_code == 200

    def test_profile_edit_other_user_forbidden(self, client, db):
        """Error handling: 403 when editing another user's profile."""
        user1 = User.objects.create_user(
            username="user1", email="user1@example.com", password="password123"
        )
        user1.onboarding_step = User.OnboardingStep.COMPLETED
        user1.save()

        user2 = User.objects.create_user(
            username="user2", email="user2@example.com", password="password123"
        )
        user2.onboarding_step = User.OnboardingStep.COMPLETED
        user2.save()

        client.force_login(user1)
        url = f"/u/{user2.username}/edit/"
        response = client.get(url)

        assert response.status_code == 403

    def test_profile_edit_post_valid_data(self, authenticated_client, test_user):
        """Happy path: Successfully update profile with valid data."""
        url = f"/u/{test_user.username}/edit/"
        data = {"bio": "This is my updated bio"}
        response = authenticated_client.post(url, data)

        assert response.status_code == 200
        test_user.refresh_from_db()
        assert test_user.bio == "This is my updated bio"

    def test_profile_edit_post_empty_bio(self, authenticated_client, test_user):
        """Edge case: Empty bio is allowed."""
        url = f"/u/{test_user.username}/edit/"
        data = {"bio": ""}
        response = authenticated_client.post(url, data)

        assert response.status_code == 200
        test_user.refresh_from_db()
        assert test_user.bio == ""

    def test_profile_edit_post_max_length_bio(self, authenticated_client, test_user):
        """Edge case: Maximum length bio (500 chars)."""
        url = f"/u/{test_user.username}/edit/"
        max_bio = "a" * 500
        data = {"bio": max_bio}
        response = authenticated_client.post(url, data)

        assert response.status_code == 200
        test_user.refresh_from_db()
        assert test_user.bio == max_bio

    def test_profile_edit_post_exceeds_max_length_bio(
        self, authenticated_client, test_user
    ):
        """Edge case: Bio exceeding max length is rejected."""
        url = f"/u/{test_user.username}/edit/"
        too_long_bio = "a" * 501
        data = {"bio": too_long_bio}
        response = authenticated_client.post(url, data)

        # Should return the form with errors
        assert response.status_code == 200
        assert (
            b"error" in response.content.lower()
            or b"invalid" in response.content.lower()
        )

    def test_profile_edit_nonexistent_user_404(self, authenticated_client):
        """Error handling: 404 for non-existent user profile edit."""
        url = "/u/nonexistentuser999/edit/"
        response = authenticated_client.get(url)

        assert response.status_code == 404


@pytest.mark.django_db
class TestModelStr:
    """__str__ must not leak email or invite secrets into logs/debug output."""

    def test_user_str_is_username_not_email(self, test_user):
        assert str(test_user) == test_user.username
        assert test_user.email not in str(test_user)

    def test_invitation_str_excludes_code_and_recipient_email(self, db):
        invitation = Invitation.objects.create(
            code="secret-code", recipient_email="invitee@example.com"
        )
        assert str(invitation) == f"Invitation {invitation.pk}"
        assert invitation.code not in str(invitation)
        assert invitation.recipient_email not in str(invitation)

    def test_privacy_settings_str_uses_user_id_only(self, test_user):
        settings_obj = UserPrivacySettings.objects.get(user=test_user)
        rendered = str(settings_obj)

        assert str(test_user.pk) in rendered
        assert test_user.username not in rendered
        assert test_user.email not in rendered


@pytest.mark.django_db
class TestUserPrivacySettings:
    """Per-user privacy settings: canonical defaults and auto-creation."""

    def test_defaults_match_canonical_schema(self, test_user):
        settings_obj = UserPrivacySettings.objects.get(user=test_user)

        assert settings_obj.profile_visibility == "authenticated"
        assert settings_obj.profile_posts_visibility == "authenticated"
        assert settings_obj.who_can_post_on_profile == "mutuals"
        assert settings_obj.who_can_reply_to_my_threads == "everyone_authenticated"
        assert settings_obj.who_can_mention_me == "mutuals"
        assert settings_obj.show_activity is False
        assert settings_obj.created_at is not None
        assert settings_obj.updated_at is not None

    @pytest.mark.parametrize(
        ("choice_class", "expected_values"),
        [
            (
                UserPrivacySettings.Visibility,
                ["public", "authenticated", "mutuals", "trusted", "private"],
            ),
            (
                UserPrivacySettings.PostOnProfile,
                ["known", "mutuals", "trusted", "no_one"],
            ),
            (
                UserPrivacySettings.ReplyChoice,
                ["everyone_authenticated", "mutuals", "trusted"],
            ),
            (
                UserPrivacySettings.MentionChoice,
                ["everyone_authenticated", "mutuals", "trusted", "no_one"],
            ),
        ],
    )
    def test_choice_values_match_canonical_schema(self, choice_class, expected_values):
        assert list(choice_class.values) == expected_values

    def test_new_user_gets_privacy_settings(self, db):
        user = User.objects.create_user(
            username="privacyuser",
            email="privacy@example.com",
            password="password123",
        )

        settings_obj = UserPrivacySettings.objects.get(user=user)
        assert settings_obj.profile_visibility == "authenticated"
        assert settings_obj.who_can_post_on_profile == "mutuals"
        assert settings_obj.who_can_reply_to_my_threads == "everyone_authenticated"

    def test_saving_existing_user_does_not_duplicate_settings(self, test_user):
        test_user.bio = "updated"
        test_user.save()

        assert UserPrivacySettings.objects.filter(user=test_user).count() == 1

    def test_create_signal_handler_is_idempotent(self, test_user):
        UserPrivacySettings.objects.filter(user=test_user).delete()
        assert not UserPrivacySettings.objects.filter(user=test_user).exists()

        create_privacy_settings(sender=User, instance=test_user, created=True)
        create_privacy_settings(sender=User, instance=test_user, created=True)

        assert UserPrivacySettings.objects.filter(user=test_user).count() == 1

    def test_create_signal_handler_skips_existing_users(self, test_user):
        UserPrivacySettings.objects.filter(user=test_user).delete()

        create_privacy_settings(sender=User, instance=test_user, created=False)

        assert not UserPrivacySettings.objects.filter(user=test_user).exists()


@pytest.mark.django_db
class TestPrivacySettingsBackfill:
    """Data migration creates default rows for users that lack them."""

    def _run_backfill(self):
        module = import_module(
            "identity.migrations.0005_backfill_user_privacy_settings"
        )
        module.backfill_user_privacy_settings(django_apps, None)

    def test_backfill_creates_rows_for_existing_users(self):
        legacy_users = User.objects.bulk_create(
            [
                User(username="legacy1", email="legacy1@example.com"),
                User(username="legacy2", email="legacy2@example.com"),
            ]
        )
        assert UserPrivacySettings.objects.filter(user__in=legacy_users).count() == 0

        self._run_backfill()

        assert UserPrivacySettings.objects.filter(user__in=legacy_users).count() == 2
        for user in legacy_users:
            settings_obj = UserPrivacySettings.objects.get(user=user)
            assert settings_obj.profile_visibility == "authenticated"
            assert settings_obj.who_can_post_on_profile == "mutuals"
            assert settings_obj.who_can_reply_to_my_threads == "everyone_authenticated"

    def test_backfill_is_idempotent_and_preserves_existing_settings(self, test_user):
        UserPrivacySettings.objects.filter(user=test_user).update(
            profile_visibility=UserPrivacySettings.Visibility.PRIVATE
        )
        legacy_user = User.objects.bulk_create(
            [User(username="legacy3", email="legacy3@example.com")]
        )[0]

        self._run_backfill()
        self._run_backfill()

        assert UserPrivacySettings.objects.filter(user=test_user).count() == 1
        assert (
            UserPrivacySettings.objects.get(user=test_user).profile_visibility
            == UserPrivacySettings.Visibility.PRIVATE
        )
        assert UserPrivacySettings.objects.filter(user=legacy_user).count() == 1
