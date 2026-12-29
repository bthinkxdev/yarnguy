"""Lightweight storefront unique-visitor tracking middleware."""

from __future__ import annotations

import hashlib
import re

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


HUMAN_USER_AGENT_PREFIXES = ("Mozilla/", "Instagram ")

#bots that dress up as a browser. The Instagram / Facebook in-app browsers are real customers and are
#deliberately not matched ("Instagram", "FBAN"); only Facebook's "facebookexternalhit" fetcher is.
BOT_USER_AGENT = re.compile(
    r"bot|crawl|spider|slurp|facebookexternalhit|meta-external|whatsapp|google-|"
    r"lighthouse|headless|preview|scanner|scans|monitor|uptime|pingdom|research|measurement|ia_archiver",
    re.IGNORECASE,
)


def _is_bot(request) -> bool:
    """
    True for crawlers, scripts and requests with no User-Agent, none of which are customers.

    Every real browser (and the Facebook in-app browser) sends a "Mozilla/" agent, as does most of
    the Instagram app, whose own network stack sends "Instagram <version> Android". Anything else
    (curl, python, okhttp, a custom fetcher) is not a customer; the pattern catches the bots that
    do pretend to be a browser.
    """
    user_agent = request.headers.get("User-Agent", "")
    if not user_agent.startswith(HUMAN_USER_AGENT_PREFIXES):
        return True
    return BOT_USER_AGENT.search(user_agent) is not None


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
            if _is_bot(request):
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
