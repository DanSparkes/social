"""Middleware gating incomplete accounts to the onboarding flow."""

from __future__ import annotations

from collections.abc import Callable

from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from identity.models import User

# Routes an incomplete account may still visit while onboarding. Entries
# ending in "/" match as prefixes; entries without a trailing slash match only
# the exact path or subpaths under "<entry>/" so "/onboarding" never allows
# "/onboarding-evil".
_ALLOWED_PATH_PREFIXES: tuple[str, ...] = (
    "/verify-email/",
    "/logout/",
    "/static/",
    "/media/",
    "/health/",
    "/admin/",
    "/api/",
    "/login/",
    "/request-access/",
    "/verify/",
    "/password-reset/",
    "/reset/",
)
_ALLOWED_EXACT_OR_SUBPATH_PATHS: tuple[str, ...] = (
    "/request_access",
    "/favicon.ico",
)


class OnboardingMiddleware:
    """Keep authenticated users without completed onboarding on onboarding."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response
        self._allowed_exact_or_subpath_paths = (
            *_ALLOWED_EXACT_OR_SUBPATH_PATHS,
            reverse("onboarding"),
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return self.get_response(request)
        if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
            return self.get_response(request)
        if getattr(user, "onboarding_step", None) == User.OnboardingStep.COMPLETED:
            return self.get_response(request)
        if self._is_allowed_path(request.path):
            return self.get_response(request)
        return self._redirect_to_onboarding(request)

    def _is_allowed_path(self, path: str) -> bool:
        if path.startswith(_ALLOWED_PATH_PREFIXES):
            return True
        return any(
            path == entry or path.startswith(f"{entry}/")
            for entry in self._allowed_exact_or_subpath_paths
        )

    def _redirect_to_onboarding(self, request: HttpRequest) -> HttpResponseRedirect:
        target = reverse("onboarding")
        next_path = self._safe_next_path(request)
        if next_path is not None:
            target = f"{target}?{urlencode({'next': next_path})}"
        return HttpResponseRedirect(target)

    @staticmethod
    def _safe_next_path(request: HttpRequest) -> str | None:
        if request.method != "GET":
            return None
        candidate = request.get_full_path()
        if not url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return None
        return candidate
