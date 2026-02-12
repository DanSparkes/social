from django.shortcuts import redirect
from django.urls import reverse


class OnboardingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            if request.user.is_superuser:
                return self.get_response(request)
            allowed_paths = [
                reverse("onboarding"),
                reverse("logout"),
                "/static/",
                "/api/",
            ]

            if (
                request.user.onboarding_step != "COMPLETED"
                and request.path not in allowed_paths
            ):
                return redirect("onboarding")

        return self.get_response(request)
