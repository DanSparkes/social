"""Views for the personal dashboard: feed, subscriptions, and mutes."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, cast

from dashboard import notifications as notification_service
from dashboard import services
from dashboard.models import ALLOWED_TARGET_MODELS, Mute, Subscription
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST
from forum.models import ForumCategory, Thread
from identity.models import User

logger = logging.getLogger(__name__)

FEED_PAGE_TEMPLATE = "dashboard/partials/feed_page.html"
TOGGLE_BUTTON_TEMPLATE = "dashboard/partials/toggle_button.html"
SUBSCRIPTION_SETTINGS_TEMPLATE = "dashboard/subscription_settings.html"
DEFAULT_FEED_LIMIT = 20
SUBSCRIPTION_CHANGED_EVENT = "subscriptionChanged"
MUTE_CHANGED_EVENT = "muteChanged"
NOTIFICATIONS_PAGE_TEMPLATE = "dashboard/notifications.html"
NOTIFICATION_LIST_TEMPLATE = "dashboard/partials/notification_list.html"
NOTIFICATION_LIST_RESPONSE_TEMPLATE = (
    "dashboard/partials/notification_list_response.html"
)
NOTIFICATION_ROW_TEMPLATE = "dashboard/partials/notification_row.html"
NOTIFICATION_ROW_RESPONSE_TEMPLATE = "dashboard/partials/notification_row_response.html"
NOTIFICATION_DOT_TEMPLATE = "partials/notification_dot.html"


def _safe_next_url(request: HttpRequest) -> str | None:
    next_url = request.POST.get("next", "")
    if not next_url:
        return None
    if url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return None


def _toggle_redirect(request: HttpRequest) -> HttpResponse:
    next_url = _safe_next_url(request)
    if next_url:
        return redirect(next_url)
    return redirect("home")


def _parse_toggle_target(request: HttpRequest) -> tuple[int, int]:
    raw_content_type = request.POST.get("content_type", "").strip()
    raw_object_id = request.POST.get("object_id", "").strip()
    if not raw_content_type or not raw_object_id:
        raise ValueError("Missing target.")
    return int(raw_content_type), int(raw_object_id)


def _parse_feed_limit(request: HttpRequest) -> int:
    raw_limit = request.GET.get("limit", "")
    if raw_limit == "":
        return DEFAULT_FEED_LIMIT
    return int(raw_limit)


def _target_url(target: object) -> str | None:
    if isinstance(target, User):
        return reverse("profile", args=[target.username])
    if isinstance(target, ForumCategory):
        return reverse("forum_detail", args=[target.slug])
    return None


def _resolve_thread_urls(entries: list[dict[str, Any]]) -> None:
    thread_entries = [entry for entry in entries if isinstance(entry["target"], Thread)]
    if not thread_entries:
        return

    category_ct = ContentType.objects.get_for_model(ForumCategory)
    user_ct = ContentType.objects.get_for_model(User)
    category_ids = {
        entry["target"].object_id
        for entry in thread_entries
        if entry["target"].content_type_id == category_ct.pk
    }
    owner_ids = {
        entry["target"].object_id
        for entry in thread_entries
        if entry["target"].content_type_id == user_ct.pk
    }
    categories = ForumCategory.objects.in_bulk(category_ids)
    owners = User.objects.in_bulk(owner_ids)

    for entry in thread_entries:
        thread = cast(Thread, entry["target"])
        if thread.content_type_id == category_ct.pk:
            category = categories.get(thread.object_id)
            if category is not None:
                entry["target_url"] = reverse(
                    "thread_detail", args=[category.slug, thread.pk]
                )
        elif thread.content_type_id == user_ct.pk:
            owner = owners.get(thread.object_id)
            if owner is not None:
                entry["target_url"] = reverse("profile", args=[owner.username])


def _build_target_entries(
    rows: Iterable[Subscription | Mute],
) -> list[dict[str, Any]]:
    grouped: dict[int, list[Subscription | Mute]] = {}
    content_types: dict[int, ContentType] = {}
    for row in rows:
        content_types[row.content_type_id] = row.content_type
        grouped.setdefault(row.content_type_id, []).append(row)

    entries: list[dict[str, Any]] = []
    for content_type_id, group in grouped.items():
        content_type = content_types[content_type_id]
        label = f"{content_type.app_label}.{content_type.model}"
        if label not in ALLOWED_TARGET_MODELS:
            continue
        model_class = content_type.model_class()
        if model_class is None:
            continue
        object_ids = [row.object_id for row in group]
        targets = model_class._base_manager.in_bulk(object_ids)
        for row in group:
            target = targets.get(row.object_id)
            if target is None:
                continue
            entries.append(
                {
                    "target": target,
                    "content_type_id": content_type_id,
                    "object_id": row.object_id,
                    "label": str(target),
                    "created_at": row.created_at,
                    "target_url": _target_url(target),
                }
            )

    _resolve_thread_urls(entries)
    entries.sort(
        key=lambda entry: (entry["created_at"], entry["object_id"]),
        reverse=True,
    )
    return entries


@login_required
def home(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    try:
        page = services.get_feed_for_user(viewer)
    except ValueError:
        logger.warning(
            "dashboard.feed.home_invalid",
            extra={"user_id": viewer.pk},
        )
        page = services.FeedPage(items=[], next_cursor=None)
    has_subscriptions = Subscription.objects.filter(user=viewer).exists()
    return render(
        request,
        "home.html",
        {
            "items": page.items,
            "next_cursor": page.next_cursor,
            "has_subscriptions": has_subscriptions,
        },
    )


@login_required
def htmx_hello(request: HttpRequest) -> HttpResponse:
    return render(request, "partials/hello.html")


@login_required
@require_GET
def feed(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    cursor = request.GET.get("cursor") or None
    try:
        limit = _parse_feed_limit(request)
        page = services.get_feed_for_user(viewer, cursor=cursor, limit=limit)
    except ValueError:
        logger.warning(
            "dashboard.feed.invalid_request",
            extra={"user_id": viewer.pk},
        )
        return HttpResponseBadRequest("Invalid feed request")
    return render(
        request,
        FEED_PAGE_TEMPLATE,
        {"items": page.items, "next_cursor": page.next_cursor},
    )


@login_required
@require_POST
@csrf_protect
def toggle_subscription(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    try:
        content_type_id, object_id = _parse_toggle_target(request)
        is_active = services.toggle_subscription(viewer, content_type_id, object_id)
    except ValueError:
        logger.warning(
            "dashboard.subscription.toggle_invalid",
            extra={"user_id": viewer.pk},
        )
        return HttpResponseBadRequest("Invalid subscription request")

    if cast(Any, request).htmx:
        response = render(
            request,
            TOGGLE_BUTTON_TEMPLATE,
            {
                "action": "subscription",
                "is_active": is_active,
                "content_type_id": content_type_id,
                "object_id": object_id,
            },
        )
        response["HX-Trigger"] = SUBSCRIPTION_CHANGED_EVENT
        return response
    return _toggle_redirect(request)


@login_required
@require_POST
@csrf_protect
def toggle_mute(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    reason = request.POST.get("reason", "")
    try:
        content_type_id, object_id = _parse_toggle_target(request)
        is_active = services.toggle_mute(
            viewer, content_type_id, object_id, reason=reason
        )
    except ValueError:
        logger.warning(
            "dashboard.mute.toggle_invalid",
            extra={"user_id": viewer.pk},
        )
        return HttpResponseBadRequest("Invalid mute request")

    if cast(Any, request).htmx:
        response = render(
            request,
            TOGGLE_BUTTON_TEMPLATE,
            {
                "action": "mute",
                "is_active": is_active,
                "content_type_id": content_type_id,
                "object_id": object_id,
            },
        )
        response["HX-Trigger"] = MUTE_CHANGED_EVENT
        return response
    return _toggle_redirect(request)


@login_required
@require_GET
def subscription_settings(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    subscription_rows = Subscription.objects.filter(user=viewer).select_related(
        "content_type"
    )
    mute_rows = Mute.objects.filter(user=viewer).select_related("content_type")
    subscription_entries = _build_target_entries(subscription_rows)
    mute_entries = _build_target_entries(mute_rows)
    return render(
        request,
        SUBSCRIPTION_SETTINGS_TEMPLATE,
        {
            "subscription_entries": subscription_entries,
            "mute_entries": mute_entries,
            "has_subscriptions": bool(subscription_rows),
        },
    )


def _is_htmx(request: HttpRequest) -> bool:
    return bool(cast(Any, request).htmx)


def _listing_context(
    listing: services.NotificationListing,
) -> dict[str, Any]:
    return {
        "notification_items": listing.items,
        "page_obj": listing.page_obj,
        "has_unread": listing.has_unread,
    }


def _notifications_redirect(page_param: object) -> HttpResponse:
    target = reverse("notifications")
    if isinstance(page_param, str) and page_param.isdigit() and int(page_param) > 1:
        target = f"{target}?{urlencode({'page': page_param})}"
    return redirect(target)


@login_required
@require_GET
def notifications_page(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    listing = services.get_notifications_for_user(viewer, request.GET.get("page"))
    template = (
        NOTIFICATION_LIST_RESPONSE_TEMPLATE
        if _is_htmx(request)
        else NOTIFICATIONS_PAGE_TEMPLATE
    )
    return render(request, template, _listing_context(listing))


@login_required
@require_GET
def notification_unread_status(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    return render(
        request,
        NOTIFICATION_DOT_TEMPLATE,
        {"has_unread": services.has_unread_notifications(viewer)},
    )


@login_required
@require_GET
def notification_item(request: HttpRequest, pk: int) -> HttpResponse:
    viewer = cast(User, request.user)
    item = services.get_notification_item(viewer, pk)
    if item is None:
        logger.warning(
            "dashboard.notification.item_not_found",
            extra={"user_id": viewer.pk, "notification_id": pk},
        )
        raise Http404("Notification not found")
    return render(request, NOTIFICATION_ROW_TEMPLATE, {"item": item})


@login_required
@require_GET
def open_notification(request: HttpRequest, pk: int) -> HttpResponse:
    viewer = cast(User, request.user)
    notification = notification_service.mark_read(viewer, pk)
    if notification is None:
        raise Http404("Notification not found")
    item = services.get_notification_item(viewer, pk)
    if item is None or not item.url:
        logger.info(
            "dashboard.notification.open_target_unavailable",
            extra={"user_id": viewer.pk, "notification_id": pk},
        )
        return redirect("notifications")
    return redirect(item.url)


@login_required
@require_POST
@csrf_protect
def mark_notification_read(request: HttpRequest, pk: int) -> HttpResponse:
    viewer = cast(User, request.user)
    notification = notification_service.mark_read(viewer, pk)
    if notification is None:
        raise Http404("Notification not found")
    if not _is_htmx(request):
        return redirect("notifications")
    item = services.get_notification_item(viewer, pk)
    if item is None:
        raise Http404("Notification not found")
    return render(
        request,
        NOTIFICATION_ROW_RESPONSE_TEMPLATE,
        {
            "item": item,
            "has_unread": services.has_unread_notifications(viewer),
        },
    )


@login_required
@require_POST
@csrf_protect
def mark_all_notifications_read(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    notification_service.mark_all_read(viewer)
    page_param = request.POST.get("page") or request.GET.get("page")
    if not _is_htmx(request):
        return _notifications_redirect(page_param)
    listing = services.get_notifications_for_user(viewer, page_param)
    return render(
        request,
        NOTIFICATION_LIST_RESPONSE_TEMPLATE,
        _listing_context(listing),
    )
