from django.urls import path

from graph import views

app_name = "graph"

urlpatterns = [
    path(
        "relationships/<str:username>/request/",
        views.relationship_request,
        name="relationship_request",
    ),
    path(
        "relationships/<str:username>/accept/",
        views.relationship_accept,
        name="relationship_accept",
    ),
    path(
        "relationships/<str:username>/decline/",
        views.relationship_decline,
        name="relationship_decline",
    ),
    path(
        "relationships/<str:username>/remove/",
        views.relationship_remove,
        name="relationship_remove",
    ),
    path(
        "relationships/<str:username>/tier/",
        views.relationship_set_tier,
        name="relationship_set_tier",
    ),
    path(
        "relationships/<str:username>/block/",
        views.block_user,
        name="block_user",
    ),
    path(
        "relationships/<str:username>/unblock/",
        views.unblock_user,
        name="unblock_user",
    ),
    path(
        "relationships/<str:username>/status/",
        views.relationship_status,
        name="relationship_status",
    ),
]

# Mounted at the project root (outside /graph/) but kept in the "graph" URL
# namespace by nexopia/urls.py alongside the patterns above.
settings_urlpatterns = [
    path(
        "settings/relationships/",
        views.relationship_settings,
        name="relationship_settings",
    ),
]
