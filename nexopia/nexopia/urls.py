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

from dashboard import views as dashboard_views
from django.contrib import admin
from django.urls import include, path
from forum import views as forum_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health/", include("health_check.urls")),
    path("", dashboard_views.home, name="home"),
    path("discover/", dashboard_views.discover, name="discover"),
    path("forums/", dashboard_views.forums, name="forums"),
    path("profile/", dashboard_views.profile, name="profile"),
    path("network/", dashboard_views.network, name="network"),
    path("messages/", dashboard_views.messages, name="messages"),
    path("topic/", dashboard_views.topic, name="topic"),
    path("trending-widget/", dashboard_views.trending_widget, name="trending_widget"),
    path("create-post/", forum_views.create_post, name="create_post"),
    path("feed-partial/", forum_views.feed_partial, name="feed_partial"),
    path("thread_detail", forum_views.feed_view, name="feed_view"),
]
