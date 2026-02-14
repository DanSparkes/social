"""
URL configuration for nexopia project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from dashboard.views import home, htmx_hello
from django.contrib import admin
from django.contrib.auth.views import LogoutView
from django.urls import include, path
from identity.views import (
    login_view,
    onboarding_flow,
    profile_edit_view,
    profile_view,
    register,
    request_access_view,
)
from forum.views import forum_list_view, forum_detail_view

urlpatterns = [
    path("", home, name="home"),
    path("login/", login_view, name="login"),
    path("htmx/hello/", htmx_hello, name="htmx_hello"),
    path("admin/", admin.site.urls),
    path("health/", include("health_check.urls")),
    path("onboarding", onboarding_flow, name="onboarding"),
    path("logout/", LogoutView.as_view(next_page="login"), name="logout"),
    path("request_access", request_access_view, name="request_access"),
    path("verify/<str:invite_code>/", register, name="register"),
    path("u/<str:username>/", profile_view, name="profile"),
    path("u/<str:username>/edit/", profile_edit_view, name="profile_edit"),
    path("forums/", forum_list_view, name="forums"),
]
