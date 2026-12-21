import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from identity.models import Invitation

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

        # Should redirect to onboarding
        assert response.status_code == 302
        assert response.url == "/onboarding"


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
