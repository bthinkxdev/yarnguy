"""Lightweight storefront unique-visitor tracking middleware."""

from __future__ import annotations

import hashlib

from django.conf import settings
from django.utils import timezone

EXCLUDED_PREFIXES = (
    "/admin/",
    "/dashboard/",
    "/accounts/",
    "/static/",
    "/media/",
    "/payments/",
    "/api/",
    "/favicon.ico",
    "/robots.txt",
)


def _visitor_hash(request) -> str:
    """Return a salted SHA-256 hash identifying the current user or session."""
    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        identity = f"user:{user.pk}"
    else:
        if not request.session.session_key:
            request.session.save()
        identity = f"session:{request.session.session_key}"
    pepper = getattr(settings, "SECRET_KEY", "")
    return hashlib.sha256(f"{pepper}:{identity}".encode("utf-8")).hexdigest()


class SiteVisitorMiddleware:
    """Record at most one row per unique storefront visitor per day."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            if request.method != "GET" or response.status_code >= 400:
                return response
            if request.headers.get("HX-Request"):
                return response
            path = request.path or "/"
            if any(path.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
                return response

            today = timezone.localdate()
            today_str = today.isoformat()
            if request.session.get("_visited_date") == today_str:
                return response

            from reports.models import SiteVisitor

            SiteVisitor.objects.get_or_create(
                visit_date=today,
                visitor_hash=_visitor_hash(request),
            )
            request.session["_visited_date"] = today_str
        except Exception:
            pass
        return response
