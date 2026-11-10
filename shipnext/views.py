import hmac
import json
import logging

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from shipnext.services import CallbackError, apply_callback

logger = logging.getLogger(__name__)

#most updates one request may carry
MAX_BATCH = 100


def _token_ok(request) -> bool:
    """
    The callback is open unless ``SHIPNEXT_CALLBACK_TOKEN`` is set; then the caller must present it
    in ``X-ShipNext-Token`` or as ``Authorization: Bearer`` (never in the URL, where it would be logged).
    """
    expected = (settings.SHIPNEXT_CALLBACK_TOKEN or "").strip()
    if not expected:
        return True
    provided = request.headers.get("X-ShipNext-Token", "").strip()
    if not provided:
        auth = request.headers.get("Authorization", "")
        provided = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return bool(provided) and hmac.compare_digest(provided.encode(), expected.encode())


def _body(request):
    """The update: a JSON object or list of objects, or form fields; None when it is none of these."""
    raw = request.body.decode("utf-8", errors="replace").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return dict(request.POST.items()) or None
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return data
    return None


def _apply(data, order_ref=""):
    """``(http_status, body)`` for one update."""
    try:
        return 200, {"success": True, **apply_callback(data, order_ref)}
    except CallbackError as exc:
        logger.warning("Ship Next callback refused (%s): %s", exc.status_code, exc)
        return exc.status_code, {"success": False, "message": str(exc)}


@csrf_exempt
@require_http_methods(["POST", "PUT", "PATCH"])
def shipnext_callback(request, order_ref=""):
    """
    Ship Next reports on orders: the tracking number once the parcel is booked, then each status
    change up to delivery. One endpoint for the whole lifecycle:

    * ``/shipnext/webhook/3001/``: one order, named in the URL.
    * ``/shipnext/webhook/``: the order is named in the body (order number, tracking number or Ship
      Next order id); the body may also be a list of up to 100 updates.
    """
    if not _token_ok(request):
        return JsonResponse({"success": False, "message": "Unauthorized."}, status=401)
    data = _body(request)
    if data is None:
        return JsonResponse({"success": False, "message": "The body must be a JSON object or a list of objects."}, status=400)

    try:
        if isinstance(data, list):
            if order_ref:
                return JsonResponse({"success": False, "message": "Send one object when the order is in the URL."}, status=400)
            if not data or len(data) > MAX_BATCH:
                return JsonResponse({"success": False, "message": f"Send between 1 and {MAX_BATCH} updates."}, status=400)
            outcomes = [_apply(item) for item in data]
            results = [body for _status, body in outcomes]
            return JsonResponse({
                "success": True,
                "processed": len(results),
                "applied": sum(1 for r in results if r.get("applied")),
                "failed": sum(1 for r in results if not r["success"]),
                "results": results,
            })
        status, body = _apply(data, order_ref)
        return JsonResponse(body, status=status)
    except Exception:
        logger.exception("Ship Next callback crashed")
        return JsonResponse({"success": False, "message": "Internal error. Please retry."}, status=500)
