"""Views for global search, the people directory, and Explore."""

from __future__ import annotations

import logging
from typing import Any, cast

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_GET
from identity.models import User

from .search import (
    SEARCH_TYPE_LABELS,
    SEARCH_TYPES,
    check_search_rate_limit,
    explore_sections,
    normalize_query,
    normalize_search_type,
    people_directory,
    search,
)

logger = logging.getLogger(__name__)

SEARCH_TEMPLATE = "search.html"
SEARCH_RESULTS_TEMPLATE = "forum/partials/search_results.html"
SEARCH_RATE_LIMITED_TEMPLATE = "forum/partials/search_rate_limited.html"
PEOPLE_TEMPLATE = "people.html"
PEOPLE_RESULTS_TEMPLATE = "forum/partials/people_results.html"
EXPLORE_TEMPLATE = "explore.html"


def _parse_page(raw: str | None) -> int:
    """Parse a 1-based page query parameter, defaulting to 1."""
    try:
        value = int(raw or "")
    except (TypeError, ValueError):
        return 1
    return max(value, 1)


def _is_htmx(request: HttpRequest) -> bool:
    return bool(getattr(request, "htmx", False))


def _type_label(key: str) -> str:
    if key == "all":
        return "All"
    return SEARCH_TYPE_LABELS.get(key, key)


def _search_url(query: str, search_type: str, page: int | None = None) -> str:
    params: dict[str, str] = {"q": query, "type": search_type}
    if page is not None:
        params["page"] = str(page)
    return f"{reverse('search')}?{urlencode(params)}"


def _people_url(query: str, page: int) -> str:
    params = {"q": query, "page": str(page)}
    return f"{reverse('people_directory')}?{urlencode(params)}"


def _build_tabs(query: str, active_type: str) -> list[dict[str, Any]]:
    return [
        {
            "key": key,
            "label": _type_label(key),
            "url": _search_url(query, key),
            "active": key == active_type,
        }
        for key in SEARCH_TYPES
    ]


@login_required
@require_GET
def search_view(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    query = normalize_query(request.GET.get("q"))
    search_type = normalize_search_type(request.GET.get("type"))
    page = _parse_page(request.GET.get("page"))
    tabs = _build_tabs(query, search_type)

    allowed, retry_after = check_search_rate_limit(request)
    retry_after = max(1, int(retry_after))
    if not allowed:
        logger.info(
            "search.rate_limited",
            extra={
                "user_id": viewer.pk,
                "query_length": len(query),
                "search_type": search_type,
                "retry_after": retry_after,
            },
        )
        rate_limit_context: dict[str, Any] = {
            "results": None,
            "query": query,
            "search_type": search_type,
            "rate_limited": True,
            "retry_after": retry_after,
            "tabs": tabs,
            "prev_url": None,
            "next_url": None,
            "group_views": [],
        }
        if _is_htmx(request):
            response = render(
                request,
                SEARCH_RATE_LIMITED_TEMPLATE,
                {"retry_after": retry_after, "query": query},
                status=429,
            )
        else:
            response = render(request, SEARCH_TEMPLATE, rate_limit_context, status=429)
        response["Retry-After"] = str(retry_after)
        return response

    results = search(viewer, query=query, search_type=search_type, page=page)
    active_type = results.search_type
    tabs = _build_tabs(results.query, active_type)
    prev_url = (
        _search_url(results.query, active_type, results.previous_page)
        if results.previous_page is not None
        else None
    )
    next_url = (
        _search_url(results.query, active_type, results.next_page)
        if results.next_page is not None
        else None
    )
    group_views = [
        {
            "group": group,
            "more_url": _search_url(results.query, normalize_search_type(group.key)),
        }
        for group in results.groups
    ]
    logger.info(
        "search.query.completed",
        extra={
            "user_id": viewer.pk,
            "query_length": len(results.query),
            "search_type": active_type,
            "result_count": results.total_count,
            "zero_results": bool(results.query) and results.total_count == 0,
        },
    )
    context = {
        "results": results,
        "query": results.query,
        "search_type": active_type,
        "rate_limited": False,
        "retry_after": 0,
        "tabs": tabs,
        "prev_url": prev_url,
        "next_url": next_url,
        "group_views": group_views,
        "htmx_partial": _is_htmx(request),
    }
    template = SEARCH_RESULTS_TEMPLATE if _is_htmx(request) else SEARCH_TEMPLATE
    return render(request, template, context)


@login_required
@require_GET
def people_directory_view(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    query = normalize_query(request.GET.get("q"))
    page = _parse_page(request.GET.get("page"))

    allowed, retry_after = check_search_rate_limit(request, action="people")
    retry_after = max(1, int(retry_after))
    if not allowed:
        logger.info(
            "people.directory.rate_limited",
            extra={
                "user_id": viewer.pk,
                "query_length": len(query),
                "retry_after": retry_after,
            },
        )
        rate_limit_context: dict[str, Any] = {
            "page_data": None,
            "items": [],
            "query": query,
            "prev_url": None,
            "next_url": None,
            "rate_limited": True,
            "retry_after": retry_after,
        }
        template = PEOPLE_RESULTS_TEMPLATE if _is_htmx(request) else PEOPLE_TEMPLATE
        response = render(request, template, rate_limit_context, status=429)
        response["Retry-After"] = str(retry_after)
        return response

    page_data = people_directory(viewer, query=query, page=page)
    prev_url = (
        _people_url(page_data.query, page_data.previous_page)
        if page_data.previous_page is not None
        else None
    )
    next_url = (
        _people_url(page_data.query, page_data.next_page)
        if page_data.next_page is not None
        else None
    )
    logger.info(
        "people.directory.completed",
        extra={
            "user_id": viewer.pk,
            "query_length": len(page_data.query),
            "page": page_data.page,
            "result_count": page_data.total_count,
        },
    )
    context = {
        "page_data": page_data,
        "items": page_data.items,
        "query": page_data.query,
        "prev_url": prev_url,
        "next_url": next_url,
        "rate_limited": False,
        "retry_after": 0,
    }
    template = PEOPLE_RESULTS_TEMPLATE if _is_htmx(request) else PEOPLE_TEMPLATE
    return render(request, template, context)


@login_required
@require_GET
def explore_view(request: HttpRequest) -> HttpResponse:
    viewer = cast(User, request.user)
    allowed, retry_after = check_search_rate_limit(request, action="explore")
    retry_after = max(1, int(retry_after))
    if not allowed:
        logger.info(
            "explore.rate_limited",
            extra={"user_id": viewer.pk, "retry_after": retry_after},
        )
        response = render(
            request,
            EXPLORE_TEMPLATE,
            {
                "sections": [],
                "rate_limited": True,
                "retry_after": retry_after,
                "rate_limit_title": "Explore is on a short break",
                "rate_limit_message": "Too many requests right now",
            },
            status=429,
        )
        response["Retry-After"] = str(retry_after)
        return response

    sections = explore_sections(viewer)
    logger.info(
        "explore.viewed",
        extra={
            "user_id": viewer.pk,
            "section_count": len(sections),
            "item_count": sum(len(section.items) for section in sections),
        },
    )
    return render(
        request,
        EXPLORE_TEMPLATE,
        {"sections": sections, "rate_limited": False, "retry_after": 0},
    )
