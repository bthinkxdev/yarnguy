"""Dashboard home (overview) view."""

from __future__ import annotations

from datetime import date, timedelta

from django.db.models import Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from core.models import Currency
from dashboard import selectors
from dashboard.access import dashboard_required
from reports.models import DailySalesReport, SiteVisitor
from reports.selectors import get_admin_dashboard_summary


def _pct_delta(current, previous) -> float | None:
    """Percentage change of ``current`` vs ``previous`` (None when incomparable)."""
    current = float(current or 0)
    previous = float(previous or 0)
    if previous == 0:
        return 100.0 if current > 0 else None
    return round((current - previous) / previous * 100, 1)


@dashboard_required
@require_GET
def home_view(request: HttpRequest) -> HttpResponse:
    """Render the dashboard overview with live KPIs, charts and lists."""
    summary = get_admin_dashboard_summary()
    sales_series = selectors.get_sales_series(days=14)
    customer_period = selectors.resolve_customer_period(request.GET.get("period"))
    customer_split = selectors.get_customer_split(customer_period)
    counts = selectors.get_dashboard_counts(customer_period)

    from django.utils import timezone
    from reports.selectors import get_live_today_sales_report

    today = timezone.localdate()
    totals = DailySalesReport.objects.exclude(report_date=today).aggregate(
        revenue=Sum("revenue"),
        orders=Sum("order_count"),
    )
    live_today = get_live_today_sales_report()
    
    total_revenue = (totals["revenue"] or 0) + (live_today.revenue or 0)
    total_orders = (totals["orders"] or 0) + (live_today.order_count or 0)
    avg_order_value = (float(total_revenue) / total_orders) if total_orders else 0

    visitor_from_raw = (request.GET.get("visitor_from") or "").strip()
    visitor_to_raw = (request.GET.get("visitor_to") or "").strip()
    try:
        visitor_from = date.fromisoformat(visitor_from_raw) if visitor_from_raw else (today - timedelta(days=29))
    except ValueError:
        visitor_from = today - timedelta(days=29)
    try:
        visitor_to = date.fromisoformat(visitor_to_raw) if visitor_to_raw else today
    except ValueError:
        visitor_to = today
    if visitor_from > visitor_to:
        visitor_from, visitor_to = visitor_to, visitor_from

    site_visitors_count = (
        SiteVisitor.objects.filter(visit_date__range=(visitor_from, visitor_to))
        .values("visitor_hash")
        .distinct()
        .count()
    )

    if visitor_from == visitor_to:
        visitor_range_label = visitor_from.strftime("%d %b %Y")
    elif visitor_from.year == visitor_to.year:
        visitor_range_label = f"{visitor_from.strftime('%d %b')} – {visitor_to.strftime('%d %b %Y')}"
    else:
        visitor_range_label = f"{visitor_from.strftime('%d %b %Y')} – {visitor_to.strftime('%d %b %Y')}"

    visitor_presets = [
        {
            "label": "Today",
            "from": today.isoformat(),
            "to": today.isoformat(),
            "active": visitor_from == today and visitor_to == today,
        },
        {
            "label": "7d",
            "from": (today - timedelta(days=6)).isoformat(),
            "to": today.isoformat(),
            "active": visitor_from == (today - timedelta(days=6)) and visitor_to == today,
        },
        {
            "label": "30d",
            "from": (today - timedelta(days=29)).isoformat(),
            "to": today.isoformat(),
            "active": visitor_from == (today - timedelta(days=29)) and visitor_to == today,
        },
    ]

    default_currency = Currency.objects.filter(is_default=True).first()

    context = {
        "nav_section": "home",
        "page_title": "Dashboard",
        "currency_symbol": default_currency.symbol if default_currency else "",
        "summary": summary,
        "counts": counts,
        "revenue_delta": _pct_delta(summary["today_revenue"], summary["yesterday_revenue"]),
        "order_delta": _pct_delta(summary["today_order_count"], summary["yesterday_order_count"]),
        "total_revenue": total_revenue,
        "total_orders": total_orders,
        "avg_order_value": avg_order_value,
        "site_visitors_count": site_visitors_count,
        "visitor_from": visitor_from.isoformat(),
        "visitor_to": visitor_to.isoformat(),
        "visitor_range_label": visitor_range_label,
        "visitor_presets": visitor_presets,
        "top_products": selectors.get_top_products(limit=5),
        "low_stock": selectors.get_low_stock_products(limit=5),
        "recent_orders": selectors.get_recent_orders(limit=6),
        "sales_series": sales_series,
        "customer_split": customer_split,
        "customer_period": customer_period,
        "customer_period_label": selectors.CUSTOMER_PERIOD_LABELS[customer_period],
        "customer_periods": [
            {"key": key, "label": label, "active": key == customer_period}
            for key, label in selectors.CUSTOMER_PERIOD_LABELS.items()
        ],
    }
    return render(request, "dashboard/home.html", context)
