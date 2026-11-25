"""Ship Next: push confirmed orders to the Ship Next platform, which books the courier itself."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from indiapost.services import (
    INDIA_POST_TO_ORDER_STATUS,
    IndiaPostBookingError,
    box_dimensions,
    is_cod_order,
    line_weight_grams,
    normalize_event_name,
    resolve_recipient,
)
from orders.models import Order, OrderStatus
from orders.services import ORDER_STATUS_RANK, transition_order_status
from shipnext.models import SendStatus, ShipNextShipment

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 20
#same default India Post uses when no product on the order has a weight
DEFAULT_WEIGHT_GRAMS = 500
#a Sending claim older than this is assumed to belong to a crashed worker
CLAIM_STALE_AFTER = timedelta(minutes=10)
#sent as-is in Ship Next's financial_status: COD is "pending" (cash still to collect), prepaid is "Paid"
FINANCIAL_STATUS_COD = "pending"
FINANCIAL_STATUS_PREPAID = "Paid"
#pkg_shape values Ship Next accepts: "nrol" is a box, "rol" a cylinder
PACKAGE_SHAPE_BOX = "nrol"

#status words Ship Next calls back with -> order status, matched after normalize_event_name ("Out for delivery"
#and "out_for_delivery" are the same). India Post's own event names are accepted as well, since Ship Next books
#India Post and may forward them. "Fulfilled" means the booking exists and the tracking number is ready.
#Anything else (e.g. "delivery attempted") is recorded on the shipment but moves no order.
SHIPNEXT_TO_ORDER_STATUS = {
    **INDIA_POST_TO_ORDER_STATUS,
    "FULFILLED": OrderStatus.READY_TO_SHIP,
    "READY_TO_SHIP": OrderStatus.READY_TO_SHIP,
    "PICKUP_DROP_OFF_WAITING": OrderStatus.READY_TO_SHIP,
    "PICKED_UP": OrderStatus.PICKED_UP,
    "PICKUP_DONE": OrderStatus.PICKED_UP,
    "IN_TRANSIT": OrderStatus.IN_TRANSIT,
    "OUT_FOR_DELIVERY": OrderStatus.OUT_FOR_DELIVERY,
    "DELIVERED": OrderStatus.DELIVERED,
    "CANCELLED": OrderStatus.CANCELLED,
    "RETURN_TO_ORIGIN": OrderStatus.CANCELLED,
    "RTS": OrderStatus.CANCELLED,
}
#orders in these states take no further courier updates
CLOSED_ORDER_STATUSES = (OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.REFUNDED)
#names a callback may carry the tracking number under; Ship Next's own sender uses "tracking_no"
TRACKING_KEYS = ("tracking_number", "tracking_no", "tracking_id", "awb")


class ShipNextError(Exception):
    """An order could not be sent. ``retryable`` says whether trying again later can help."""

    def __init__(self, message: str, *, retryable: bool = False, response: Any = None):
        super().__init__(message)
        self.retryable = retryable
        self.response = response  # Ship Next's response body, when it sent one


#orders in these states are not ready to be handed to a courier yet, or never will be
NOT_DISPATCHABLE_STATUSES = (
    OrderStatus.CHECKOUT_PENDING, OrderStatus.PLACED_COD, OrderStatus.CANCELLED, OrderStatus.REFUNDED,
)


def webhook_url() -> str:
    return str(settings.SHIPNEXT_WEBHOOK_URL or "").strip()


def needs_initiation(order: Order) -> bool:
    """True for a confirmed Ship Next order whose delivery has not been initiated successfully."""
    if order.delivery_partner != "shipnext" or order.order_status in NOT_DISPATCHABLE_STATUSES:
        return False
    shipment = getattr(order, "shipnext_shipment", None)
    return shipment is None or not shipment.is_sent


def _reason(body: Any) -> str:
    """What Ship Next said went wrong, in plain words (its message and any field errors)."""
    if isinstance(body, dict):
        parts = [str(body[key]) for key in ("message", "error", "errors") if body.get(key)]
        if parts:
            return "; ".join(parts)
    return str(body)


def order_weight_grams(order: Order) -> int:
    """Total weight in grams: product weight x quantity over all lines, 500 g when none is known."""
    total = sum(line_weight_grams(item.product, item.quantity) for item in order.items.select_related("product"))
    return total or DEFAULT_WEIGHT_GRAMS


def _line_sku(item: Any) -> str:
    """
    The code Ship Next shows for a line: the variant's SKU, or the product's SKU when the line has
    no variant or the variant has none. ``sku_suffix`` already holds the variant's complete code
    (it is not appended to the product SKU), and "0" is the catalog's placeholder for "not set".
    """
    variant_sku = (item.variant.sku_suffix or "").strip() if item.variant else ""
    return variant_sku if variant_sku and variant_sku != "0" else item.product.sku


def build_payload(order: Order) -> dict[str, Any]:
    """
    The JSON body Ship Next expects (Shopify-style: ``name`` is the order number and the
    delivery details are nested in ``shipping_address``).

    Raises:
        ShipNextError: the delivery details are missing or malformed (not retryable).
    """
    try:
        recipient = resolve_recipient(order)
    except IndiaPostBookingError as exc:
        raise ShipNextError(str(exc)) from exc
    length, breadth, height = box_dimensions(item.product for item in order.items.select_related("product"))

    return {
        "name": order.order_number,
        "total_price": float(order.total_amount),
        "total_weight": order_weight_grams(order),
        "pkg_length": length,
        "pkg_breadth": breadth,
        "pkg_height": height,
        #everything we sell ships in a box; "rol" (a cylinder: length + diameter) is never used
        "pkg_shape": PACKAGE_SHAPE_BOX,
        "financial_status": FINANCIAL_STATUS_COD if is_cod_order(order) else FINANCIAL_STATUS_PREPAID,
        "shipping_address": {
            "name": recipient.name,
            "phone": recipient.mobile,
            "address1": recipient.line1,
            "address2": recipient.line2,
            "city": recipient.city,
            "province": recipient.state,
            "zip": recipient.pincode,
            "country": "India",
        },
        "line_items": [
            {
                "order_id": order.order_number,
                "name": _line_sku(item),
                "price": float(item.unit_price),
                "fulfillable_quantity": item.quantity,
            }
            for item in order.items.select_related("product", "variant")
        ],
    }


def _claim_shipment(order: Order) -> tuple[ShipNextShipment, bool]:
    """
    Take the send claim for ``order``; returns ``(shipment, already_sent)``.

    The order row is locked while the claim is written, so a Celery retry, a dashboard
    click and a duplicate task can never all send the same order. The slow HTTP call happens
    after the lock is released.
    """
    try:
        with transaction.atomic():
            Order.objects.select_for_update().get(pk=order.pk)
            shipment, _created = ShipNextShipment.objects.select_for_update().get_or_create(order=order)
            if shipment.is_sent:
                return shipment, True
            if shipment.send_status == SendStatus.SENDING and timezone.now() - shipment.updated_at < CLAIM_STALE_AFTER:
                raise ShipNextError("This order is already being sent to Ship Next.", retryable=True)
            shipment.send_status = SendStatus.SENDING
            shipment.attempts += 1
            shipment.error_message = ""
            shipment.save(update_fields=["send_status", "attempts", "error_message", "updated_at"])
            return shipment, False
    except IntegrityError as exc:
        raise ShipNextError("This order is already being sent to Ship Next.", retryable=True) from exc


def _record_failure(shipment: ShipNextShipment, message: str, response: Any = None) -> None:
    shipment.send_status = SendStatus.FAILED
    shipment.error_message = message
    update_fields = ["send_status", "error_message", "updated_at"]
    if response is not None:
        shipment.raw_response = response
        update_fields.append("raw_response")
    shipment.save(update_fields=update_fields)


def _post(url: str, payload: dict[str, Any]) -> tuple[int, Any]:
    """POST ``payload``; returns ``(status_code, parsed_body)``. Network trouble is a retryable ShipNextError."""
    try:
        response = requests.post(
            url, json=payload, headers={"Accept": "application/json"}, timeout=REQUEST_TIMEOUT_SECONDS
        )
    except requests.RequestException as exc:
        raise ShipNextError(f"Could not reach Ship Next: {exc}", retryable=True) from exc
    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:500]}
    return response.status_code, body


def send_order(order: Order) -> ShipNextShipment:
    """
    Send ``order`` to Ship Next. Idempotent: an order Ship Next already accepted is not re-sent.

    Raises:
        ShipNextError: not sent. The failure is recorded on the shipment (except for problems
            that stop us before a shipment exists) and ``retryable`` says if a retry can help.
    """
    url = webhook_url()
    if not url:
        raise ShipNextError("SHIPNEXT_WEBHOOK_URL is not set.")
    if order.order_status in (OrderStatus.CANCELLED, OrderStatus.REFUNDED):
        raise ShipNextError(f"Order {order.order_number} is {order.order_status}; it is not sent to a courier.")
    #never book one order with two couriers
    if getattr(getattr(order, "indiapost_shipment", None), "barcode_number", None) or getattr(
        getattr(order, "delhivery_shipment", None), "waybill_number", None
    ):
        raise ShipNextError(f"Order {order.order_number} is already booked with another courier.")

    shipment, already_sent = _claim_shipment(order)
    if already_sent:
        return shipment

    try:
        status_code, body = _post(url, build_payload(order))
        print("Payload:", build_payload(order))
        print("Request Body:", body)
        accepted = status_code in (200, 201) and isinstance(body, dict) and body.get("success") is True
        if not accepted:
            #5xx / 429: Ship Next is struggling, try again later. Other 4xx or success=false: our data is rejected
            raise ShipNextError(
                f"Ship Next rejected the order (HTTP {status_code}): {_reason(body)}",
                retryable=status_code >= 500 or status_code == 429,
                response=body,
            )
    except ShipNextError as exc:
        _record_failure(shipment, str(exc), exc.response)
        raise
    except Exception as exc:
        #a bug must never leave the claim dangling for the stale-claim window
        _record_failure(shipment, f"Unexpected error: {exc}")
        raise

    shipment.send_status = SendStatus.SENT
    shipment.external_order_id = str(body.get("order_id", ""))
    shipment.sent_at = timezone.now()
    shipment.raw_response = body
    shipment.error_message = ""
    update_fields = ["send_status", "external_order_id", "sent_at", "raw_response", "error_message", "updated_at"]
    #the booking answer carries the tracking number; never blank out one entered by hand or by a callback
    tracking = str(body.get("tracking_number") or "").strip()[:50]
    if tracking:
        shipment.tracking_number = tracking
        update_fields.append("tracking_number")
    shipping_status = str(body.get("shipping_status") or "").strip()[:100]
    if shipping_status:
        shipment.shipping_status = shipping_status
        shipment.last_status_at = timezone.now()
        update_fields += ["shipping_status", "last_status_at"]
    shipment.save(update_fields=update_fields)
    if order.delivery_partner != "shipnext":
        order.delivery_partner = "shipnext"
        order.save(update_fields=["delivery_partner", "updated_at"])
    logger.info("Order %s sent to Ship Next (order_id %s).", order.order_number, shipment.external_order_id)
    return shipment


# --------------------------------------------------------------------------- callback from Ship Next

class CallbackError(Exception):
    """A Ship Next callback that cannot be applied; ``status_code`` is the HTTP answer."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def _first(data: dict[str, Any], *keys: str) -> str:
    """The first non-empty value among ``keys``, as stripped text."""
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _event_time(data: dict[str, Any]):
    """When the update happened, if Ship Next says so; a time without a zone is India time."""
    raw = _first(data, "status_time", "event_time", "timestamp", "updated_at")
    if not raw:
        return None
    try:
        parsed = parse_datetime(raw)
    except ValueError:
        parsed = None
    if parsed is None:
        raise CallbackError(f"'{raw}' is not a valid time. Use ISO 8601, e.g. 2026-11-10T14:30:00+05:30.", 400)
    return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed


def _find_order(order_ref: str, data: dict[str, Any]) -> Order:
    """
    The order a callback is about, from the first identifier present: the URL, our order number
    (``name`` / ``order_number``), the tracking number, or Ship Next's own order id (``order_id``).
    """
    number = order_ref or _first(data, "name", "order_number")
    if number:
        number = "#" + number.lstrip("#")
        order = Order.objects.filter(order_number=number).first()
        if order is None:
            raise CallbackError(f"Order {number} was not found.", 404)
        return order

    for label, value, field in (
        ("tracking number", _first(data, *TRACKING_KEYS), "tracking_number"),
        ("Ship Next order id", _first(data, "order_id", "shipnext_order_id"), "external_order_id"),
    ):
        if value:
            shipment = ShipNextShipment.objects.filter(**{field: value}).select_related("order").first()
            if shipment is None:
                raise CallbackError(f"No order with {label} {value} was found.", 404)
            return shipment.order
    raise CallbackError("Say which order: send name (order number), tracking_number or order_id.", 400)


def apply_callback(data: dict[str, Any], order_ref: str = "") -> dict[str, Any]:
    """
    Apply a Ship Next update to one order: its tracking number and/or a new status.

    One entry point for the whole lifecycle: booked (tracking number ready), picked up, in transit,
    out for delivery, delivered, returned. The order is found by ``order_ref`` (the URL) or by what
    the body carries (see ``_find_order``). Only orders locked to Ship Next can be changed, so a
    callback can never move another courier's order. An order never moves backwards, a delivered
    order is never cancelled by a late return, an update older than the last one is ignored and
    repeating an update changes nothing. A status we have no order step for (e.g. "delivery
    attempted") is recorded and answered with success, not an error, so the sender never retries it.

    Raises:
        CallbackError: no order named (400), unknown order (404), not a Ship Next order (409), an
            unreadable time or nothing to update (400), or the order could not be saved (500).
    """
    found = _find_order(order_ref, data)
    tracking = _first(data, *TRACKING_KEYS)[:50]
    raw_status = _first(data, "status", "shipping_status", "event")
    when = _event_time(data)
    if not tracking and not raw_status:
        raise CallbackError("Send a status and/or a tracking_number.", 400)

    with transaction.atomic():
        #lock the row: two callbacks for one order (a retry, a batch) must not interleave
        order = Order.objects.select_for_update().get(pk=found.pk)
        if order.get_delivery_partner() != "shipnext":
            raise CallbackError(f"Order {order.order_number} is not a Ship Next order.", 409)

        #a tracking number with no status means the parcel is booked: that is "fulfilled"
        status_key = normalize_event_name(raw_status) if raw_status else "FULFILLED"
        target = SHIPNEXT_TO_ORDER_STATUS.get(status_key)
        shipment, _created = ShipNextShipment.objects.select_for_update().get_or_create(order=order)
        previous = order.order_status

        if when and shipment.last_status_at and when < shipment.last_status_at:
            return _result(order, shipment, previous, False, f"Ignored: older than the last update ({shipment.shipping_status}).")

        changed = ["updated_at"]
        if tracking and shipment.tracking_number != tracking:
            shipment.tracking_number = tracking
            changed.append("tracking_number")
        if raw_status:
            shipment.shipping_status = raw_status[:100]
            shipment.last_status_at = when or timezone.now()
            changed += ["shipping_status", "last_status_at"]
        if not shipment.is_sent:
            #Ship Next is reporting on this order, so it certainly has it
            shipment.send_status = SendStatus.SENT
            shipment.sent_at = timezone.now()
            shipment.error_message = ""
            changed += ["send_status", "sent_at", "error_message"]
        shipment.save(update_fields=changed)

        if target is None:
            return _result(order, shipment, previous, False, f"Status '{raw_status}' recorded; it does not change the order status.")
        applied, note = _move_order(order, target, status_key, tracking)
        return _result(order, shipment, previous, applied, note)


def _result(order: Order, shipment: ShipNextShipment, previous: str, applied: bool, note: str) -> dict[str, Any]:
    return {
        "order": order.order_number,
        "order_status": order.order_status,
        "previous_status": previous,
        "applied": applied,
        "tracking_number": shipment.tracking_number,
        "shipping_status": shipment.shipping_status,
        "message": note or f"Order {order.order_number} updated: {order.get_order_status_display()}.",
    }


def _move_order(order: Order, target: str, status_key: str, tracking: str) -> tuple[bool, str]:
    """
    Move ``order`` to ``target`` unless that would go backwards or undo a closed order.

    Returns ``(moved, note)``; the note says why nothing changed ("" when it moved or was already there).
    """
    is_return = target == OrderStatus.CANCELLED
    if order.order_status == target:
        return False, ""
    display = order.get_order_status_display()
    if is_return and order.order_status in CLOSED_ORDER_STATUSES:
        logger.warning("Ship Next: ignoring %s for %s order %s", status_key, order.order_status, order.order_number)
        return False, f"Order {order.order_number} is already {display}; status not changed."
    if not is_return and order.order_status in (OrderStatus.CANCELLED, OrderStatus.REFUNDED):
        return False, f"Order {order.order_number} is {display}; status not changed."
    if not is_return and ORDER_STATUS_RANK.get(target, 0) < ORDER_STATUS_RANK.get(order.order_status, 0):
        return False, f"Order {order.order_number} is already {display}; status not changed."
    try:
        transition_order_status(
            order=order,
            new_status=target,
            force=True,
            actor=None,
            note=f"Ship Next: {status_key}" + (f" (tracking {tracking})" if tracking else ""),
        )
    except Exception:
        logger.exception("Could not move order %s to %s from Ship Next update %s", order.order_number, target, status_key)
        raise CallbackError("The order status could not be changed. Please try again.", 500)
    return True, ""
