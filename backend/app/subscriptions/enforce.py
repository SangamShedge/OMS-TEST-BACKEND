"""
Batch 54: one check for every API call (hooked into DRF APIView.initial, after sign-in):
  1. the URL's module must be in the company's plan (+ overrides)  -> 403 MODULE_NOT_IN_PLAN
  2. an expired / cancelled company is read-only                   -> 403 READ_ONLY
Super admins, signed-out calls and companies without a plan are never blocked.
"""
import logging

from rest_framework import status
from rest_framework.exceptions import APIException

from .modules import LABELS, module_for_route, read_allowed

logger = logging.getLogger(__name__)


class PlanBlocked(APIException):
    status_code = status.HTTP_403_FORBIDDEN
    default_detail = "Not available on your plan."
    default_code = "plan_blocked"

    def __init__(self, message, data):
        super().__init__()
        # set after init so the response keeps the usual {status, message, data} shape
        self.detail = {"status": False, "message": message, "data": data}


def _route(request):
    match = getattr(getattr(request, "_request", request), "resolver_match", None)
    return getattr(match, "route", "") or ""


def _organization(request):
    from app.accounts.models import OrganizationMembership
    qs = OrganizationMembership.objects.filter(user=request.user, is_active=True, organization__is_active=True) \
        .select_related("organization")
    rows = list(qs[:2])
    if len(rows) < 2:
        return rows[0].organization if rows else None
    # Several companies: organization_id from a JSON body. The body is read through Django (cached), never
    # through request.data, so views that read the raw body (webhooks) still work.
    org_id = None
    raw = getattr(request, "_request", request)
    if "json" in (raw.META.get("CONTENT_TYPE") or ""):
        try:
            import json
            body = json.loads(raw.body or b"{}")
            org_id = body.get("organization_id") if isinstance(body, dict) else None
        except Exception:
            org_id = None
    if not org_id:
        return None
    m = qs.filter(organization_id=org_id).first()
    return m.organization if m else None


def check_request(request):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False) or getattr(user, "is_superuser", False):
        return
    route = _route(request)
    if not route:
        return
    # Batch 57: auto sign-out after the company's idle time; tokens from before a sign-out stop working
    from app.accounts.security import check_activity
    check_activity(request, route)
    module = module_for_route(route)
    # Batch 58b: modules switched off for the whole platform (e.g. social media) -> 403 for everyone but SU
    if module:
        from .services import disabled_modules
        if module in disabled_modules():
            raise PlanBlocked(f"{LABELS.get(module, module)} is not available.",
                              {"reason": "MODULE_NOT_AVAILABLE", "module": module})
    org = _organization(request)
    if org is None:
        return
    from .services import entitlement
    ent = entitlement(org)
    if not ent["has_subscription"]:
        return
    if module and module not in ent["modules"]:
        plan = ent["plan"]["name"]
        raise PlanBlocked(
            f"{LABELS.get(module, module)} is not in your plan ({plan}). Ask the company owner to upgrade.",
            {"reason": "MODULE_NOT_IN_PLAN", "module": module, "plan": plan})
    if ent["read_only"] and not read_allowed(route):
        if ent["effective_status"] == "UNPAID":
            raise PlanBlocked(
                f"Your {ent['plan']['name']} plan starts after the first payment. Pay from Plan & billing to start "
                f"using the app.", {"reason": "READ_ONLY", "status": "UNPAID", "plan": ent["plan"]["name"]})
        word = "trial has ended" if ent["status"] == "TRIAL" else (
            "subscription is cancelled" if ent["effective_status"] == "CANCELLED" else "subscription has expired")
        raise PlanBlocked(
            f"Your {word}, so the company is read-only: you can view and download, but not add or change "
            f"anything. Ask the company owner to renew.",
            {"reason": "READ_ONLY", "status": ent["effective_status"], "plan": ent["plan"]["name"]})


def install():
    from rest_framework.views import APIView
    if getattr(APIView, "_plan_check_installed", False):
        return
    original = APIView.initial

    def initial(self, request, *args, **kwargs):
        original(self, request, *args, **kwargs)
        check_request(request)

    APIView.initial = initial
    APIView._plan_check_installed = True
