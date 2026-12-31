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

from dashboard.sse import NOTIFICATION_EVENTS_PATH, notification_events
from dashboard.views import (
    feed,
    home,
    htmx_hello,
    mark_all_notifications_read,
    mark_notification_read,
    notification_item,
    notification_unread_status,
    notifications_page,
    open_notification,
    subscription_settings,
    toggle_mute,
    toggle_subscription,
)
from django.contrib import admin
from django.contrib.auth.views import LogoutView
from django.urls import URLPattern, URLResolver, include, path
from forum import discovery_views
from forum.views import (
    create_forum_category,
    create_thread,
    delete_post,
    forum_detail_view,
    forum_list_view,
    profile_thread_detail_view,
    search_forums,
    thread_detail_view,
    toggle_like,
)
from graph import urls as graph_urls
from health_check.views import HealthCheckView
from identity.password_reset import (
    password_reset_complete,
    password_reset_confirm,
    password_reset_done,
    password_reset_request,
)
from identity.request_access import request_access_view
from identity.views import (
    create_profile_thread,
    login_view,
    onboarding_flow,
    privacy_settings,
    profile_customization,
    profile_edit_view,
    profile_thread_action,
    profile_thread_reply,
    profile_view,
    register,
    verify_email_pending,
    verify_email_resend,
    verify_email_token,
)

# View-based health checks replace the deprecated health_check.urls include and
# sub-apps; keep the existing /health/ and /health/<subset>/ routes and checks.
_health_check_view = HealthCheckView.as_view(
    checks=[
        "health_check.Database",
        "health_check.Storage",
        "nexopia.health.MigrationsHealthCheck",
        ("health_check.Disk", {"path": "/", "max_disk_usage_percent": 90}),
        (
            "health_check.Memory",
            {
                "min_gibibytes_available": 100 / 1024,  # 100 MB
                "max_memory_usage_percent": 90,
            },
        ),
    ]
)

_health_check_urlpatterns: list[URLPattern | URLResolver] = [
    path("", _health_check_view, name="health_check_home"),
    path("<str:subset>/", _health_check_view, name="health_check_subset"),
]

# The graph app exposes /graph/... endpoints plus the root-level
# /settings/relationships/ page under a single "graph" namespace.
_graph_urlpatterns: list[URLPattern | URLResolver] = [
    path("graph/", include(graph_urls.urlpatterns)),
    *graph_urls.settings_urlpatterns,
]

urlpatterns = [
    path("", home, name="home"),
    path("feed/", feed, name="feed"),
    path("notifications/", notifications_page, name="notifications"),
    path(
        "notifications/<int:pk>/open/",
        open_notification,
        name="open_notification",
    ),
    path(
        "notifications/<int:pk>/read/",
        mark_notification_read,
        name="mark_notification_read",
    ),
    path(
        "notifications/read-all/",
        mark_all_notifications_read,
        name="mark_all_notifications_read",
    ),
    path(
        "notifications/unread-status/",
        notification_unread_status,
        name="notification_unread_status",
    ),
    path(
        "notifications/<int:pk>/item/",
        notification_item,
        name="notification_item",
    ),
    path(
        NOTIFICATION_EVENTS_PATH.lstrip("/"),
        notification_events,
        name="notification_events",
    ),
    path("subscriptions/toggle/", toggle_subscription, name="toggle_subscription"),
    path("mutes/toggle/", toggle_mute, name="toggle_mute"),
    path(
        "settings/subscriptions/",
        subscription_settings,
        name="subscription_settings",
    ),
    path("login/", login_view, name="login"),
    path("htmx/hello/", htmx_hello, name="htmx_hello"),
    path("admin/", admin.site.urls),
    path("health/", include((_health_check_urlpatterns, "health_check"))),
    path("onboarding", onboarding_flow, name="onboarding"),
    path("logout/", LogoutView.as_view(next_page="login"), name="logout"),
    path("request-access/", request_access_view, name="request_access"),
    path(
        "request_access",
        request_access_view,
        name="request_access_legacy",
    ),
    path("settings/privacy/", privacy_settings, name="privacy_settings"),
    path("settings/profile/", profile_customization, name="profile_customization"),
    path("password-reset/", password_reset_request, name="password_reset"),
    path("password-reset/done/", password_reset_done, name="password_reset_done"),
    path(
        "reset/<str:uidb64>/<str:token>/",
        password_reset_confirm,
        name="password_reset_confirm",
    ),
    path(
        "password-reset/complete/",
        password_reset_complete,
        name="password_reset_complete",
    ),
    path(
        "reset/done/",
        password_reset_complete,
        name="password_reset_complete_reset",
    ),
    path("verify-email/", verify_email_pending, name="verify_email"),
    path(
        "verify-email/resend/",
        verify_email_resend,
        name="verify_email_resend",
    ),
    path(
        "verify-email/<str:token>/",
        verify_email_token,
        name="verify_email_token",
    ),
    path("verify/<str:invite_code>/", register, name="register"),
    path("u/<str:username>/", profile_view, name="profile"),
    path(
        "u/<str:username>/threads/<int:thread_pk>/",
        profile_thread_detail_view,
        name="profile_thread_detail",
    ),
    path("u/<str:username>/edit/", profile_edit_view, name="profile_edit"),
    path(
        "u/<int:user_id>/threads/new/",
        create_profile_thread,
        name="create_profile_thread",
    ),
    path(
        "profile-threads/<int:thread_pk>/replies/",
        profile_thread_reply,
        name="profile_thread_reply",
    ),
    path(
        "profile-threads/<int:thread_pk>/<str:action>/",
        profile_thread_action,
        name="profile_thread_action",
    ),
    path("forums/", forum_list_view, name="forums"),
    path("forums/search/", search_forums, name="search_forums"),
    path("forums/create/", create_forum_category, name="create_forum_category"),
    path("forums/<slug:slug>/", forum_detail_view, name="forum_detail"),
    path(
        "forums/<slug:slug>/create-thread/",
        create_thread,
        name="create_thread",
    ),
    path(
        "forums/<slug:slug>/threads/<int:thread_pk>/",
        thread_detail_view,
        name="thread_detail",
    ),
    path("posts/<int:post_pk>/delete/", delete_post, name="delete_post"),
    path("search/", discovery_views.search_view, name="search"),
    path(
        "people/",
        discovery_views.people_directory_view,
        name="people_directory",
    ),
    path("explore/", discovery_views.explore_view, name="explore"),
    path(
        "like/<int:content_type_id>/<int:object_id>/",
        toggle_like,
        name="toggle_like",
    ),
    path("", include((_graph_urlpatterns, "graph"), namespace="graph")),
    path("moderation/", include("moderation.urls")),
]
