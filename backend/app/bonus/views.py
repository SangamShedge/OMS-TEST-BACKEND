"""
Bonus (batch 40). All POST, envelope {status, message, data, errors?}.

  #E  my/
  #A  plans/list/  plans/create/  plans/update/  plans/detail/
      members/list/  members/assign/  members/remove/
      balances/  ledger/  ledger/adjust/  statutory/preview/
      payouts/prepare/  payouts/list/  payouts/detail/  payouts/review/ (engine BONUS)  payouts/cancel/
      summary/
"""
from django.db.models.functions import Length  # batch 51: QS999 before QS1000
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee
from common.services import get_user_organization

from . import services as svc
from .models import BonusLedger, BonusPayout, BonusPayoutLine, BonusPlan, BonusPlanMember

VIEW_CODES = ("bonus.view_all", "bonus.manage", "bonus.approve", "bonus.approve_final")
PLAN_FIELDS = ("name", "bonus_type", "description", "accrual_mode", "accrual_value", "prorate", "rate_percent",
               "wage_ceiling", "calculation_ceiling", "min_working_days", "payout_month", "on_exit",
               "min_service_months", "is_active")


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def _emp(e):
    return {"id": e.id, "employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip()}


def plan_row(p):
    return {"id": p.id, "name": p.name, "bonus_type": p.bonus_type, "bonus_type_label": p.get_bonus_type_display(),
            "description": p.description, "accrual_mode": p.accrual_mode, "accrual_value": str(p.accrual_value),
            "prorate": p.prorate, "rate_percent": str(p.rate_percent), "wage_ceiling": str(p.wage_ceiling),
            "calculation_ceiling": str(p.calculation_ceiling), "min_working_days": p.min_working_days,
            "payout_month": p.payout_month, "on_exit": p.on_exit, "min_service_months": p.min_service_months,
            "is_active": p.is_active}


def line_row(l):
    return {"id": l.id, "employee": _emp(l.employee), "amount": str(l.amount), "status": l.status,
            "paid_via": l.paid_via or None, "paid_on": l.paid_on, "details": l.details, "adjustment_id": l.adjustment_id}


def payout_row(p, detail=False):
    from app.approvals.engine import describe_for
    row = {"id": p.id, "number": p.number, "title": p.title, "plan": {"id": p.plan_id, "name": p.plan.name,
                                                                    "bonus_type": p.plan.bonus_type},
           "due_on": p.due_on, "financial_year": p.financial_year, "total": str(p.total), "status": p.status,
           "status_label": p.get_status_display(), "employees": p.lines.exclude(status="CANCELLED").count(),
           "approval": describe_for(p.organization, "BONUS", p.id, pending=p.status == "PENDING"),
           "created_by_name": _name(p.created_by), "created_at": p.created_at}
    if detail:
        lines = list(p.lines.select_related("employee"))
        row.update({"note": p.note, "basis": p.basis, "review_note": p.review_note,
                    "reviewed_by_name": _name(p.reviewed_by), "reviewed_at": p.reviewed_at,
                    "paid": str(svc.q2(sum((l.amount for l in lines if l.status == "PAID"), svc.ZERO))),
                    "lines": [line_row(l) for l in lines],
                    "can_review": p.status == "PENDING", "can_cancel": p.status in ("PENDING", "APPROVED")
                    and not any(l.status == "PAID" for l in lines)})
    return row


def ledger_row(e):
    return {"id": e.id, "entry_type": e.entry_type, "amount": str(e.amount), "entry_date": e.entry_date,
            "period_start": e.period_start, "period_end": e.period_end, "payroll_run_id": e.payroll_run_id,
            "payout_line_id": e.payout_line_id, "fnf_settlement_id": e.fnf_settlement_id, "note": e.note,
            "created_at": e.created_at}


class BonusBase(RequiredPermsMixin, OrgAPIView):

    def org(self, request):
        return get_user_organization(request)

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def get_plan(self, request, organization):
        p = BonusPlan.objects.filter(id=request.data.get("plan_id") or 0, organization=organization).first()
        if p is None:
            return None, self.fail("Bonus plan not found.", http_status=status.HTTP_404_NOT_FOUND)
        return p, None

    def get_employee(self, request, organization, key="employee_id"):
        from app.employees.models import Employee
        e = Employee.objects.filter(id=request.data.get(key) or 0, organization=organization).first()
        if e is None:
            return None, self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        return e, None

    def get_payout(self, request, organization):
        p = (BonusPayout.objects.filter(id=request.data.get("payout_id") or 0, organization=organization)
             .select_related("plan", "organization", "created_by", "reviewed_by").first())
        if p is None:
            return None, self.fail("Payout not found.", http_status=status.HTTP_404_NOT_FOUND)
        return p, None

    def audit(self, request, action, obj, description):
        try:
            log_activity(request=request, action=action, module="BONUS", object_type=type(obj).__name__,
                         object_id=obj.id, description=description)
        except Exception:
            pass


def _plan_data(data, plan=None):
    out, errors = {}, {}
    for f in PLAN_FIELDS:
        if f not in data:
            continue
        v = data.get(f)
        if f == "name":
            v = " ".join(str(v or "").split())
            if not v:
                errors[f] = ["Required."]
        elif f == "description":
            v = str(v or "")
        elif f == "bonus_type":
            v = str(v or "").upper()
            if v not in dict(BonusPlan.TYPE_CHOICES):
                errors[f] = ["Use ACCRUAL, STATUTORY or ONE_TIME."]
            elif plan is not None and v != plan.bonus_type and (plan.payouts.exists() or plan.ledger.exists()):
                errors[f] = ["The type cannot change once the plan is used."]
        elif f == "accrual_mode":
            v = str(v or "").upper()
            if v not in dict(BonusPlan.ACCRUAL_MODES):
                errors[f] = ["Use FIXED or PERCENT_BASIC."]
        elif f == "on_exit":
            v = str(v or "").upper()
            if v not in dict(BonusPlan.EXIT_RULES):
                errors[f] = ["Use PAY or FORFEIT."]
        elif f in ("accrual_value", "rate_percent", "wage_ceiling", "calculation_ceiling"):
            try:
                v = svc.q2(Decimal(str(v)))
                if v < 0:
                    raise ValueError
            except Exception:
                errors[f] = ["Enter a valid number."]
        elif f in ("min_working_days", "min_service_months"):
            try:
                v = int(v)
                if not 0 <= v <= 400:
                    raise ValueError
            except (TypeError, ValueError):
                errors[f] = ["Enter a whole number (0 or more)."]
        elif f == "payout_month":
            if v in (None, ""):
                v = None
            else:
                try:
                    v = int(v)
                    if not 1 <= v <= 12:
                        raise ValueError
                except (TypeError, ValueError):
                    errors[f] = ["Use 1 to 12."]
        elif f in ("prorate", "is_active"):
            if not isinstance(v, bool):
                errors[f] = ["Send true or false."]
        out[f] = v
    t = out.get("bonus_type", plan.bonus_type if plan else None)
    if not errors and t == "STATUTORY":
        rate = out.get("rate_percent", plan.rate_percent if plan else Decimal("8.33"))
        if not svc.STATUTORY_MIN <= Decimal(str(rate)) <= svc.STATUTORY_MAX:
            errors["rate_percent"] = ["The Act allows 8.33% to 20%."]
    if not errors and t == "ACCRUAL":
        val = out.get("accrual_value", plan.accrual_value if plan else Decimal(0))
        mode = out.get("accrual_mode", plan.accrual_mode if plan else "FIXED")
        if Decimal(str(val)) <= 0:
            errors["accrual_value"] = ["Set the monthly amount (or %)."]
        elif mode == "PERCENT_BASIC" and Decimal(str(val)) > 100:
            errors["accrual_value"] = ["At most 100%."]
    return out, errors


# =========================================================
# EMPLOYEE
# =========================================================

class MyBonusAPIView(BonusBase):
    """#E My accrued balances (with recent entries) and bonus payouts."""

    def post(self, request):
        from app.attendance.services import get_employee_for_user
        organization, err = self.org(request)
        if err:
            return err
        me = get_employee_for_user(request.user, organization)
        if not me:
            return self.fail("No active employee profile is linked to this user.", http_status=status.HTTP_404_NOT_FOUND)
        plans = []
        plan_ids = set(BonusPlanMember.objects.filter(employee=me, plan__bonus_type="ACCRUAL").values_list("plan_id", flat=True)) \
            | set(BonusLedger.objects.filter(employee=me).values_list("plan_id", flat=True))
        for p in BonusPlan.objects.filter(id__in=plan_ids):
            bal = svc.balance_rows(p, [me.id]).get(me.id) or {"accrued": "0.00", "paid": "0.00", "balance": "0.00",
                                                              "available": "0.00", "reserved": "0.00"}
            entries = BonusLedger.objects.filter(plan=p, employee=me).order_by("-entry_date", "-id")[:24]
            plans.append({"plan": {"id": p.id, "name": p.name, "payout_month": p.payout_month,
                                   "accrual_value": str(p.accrual_value), "accrual_mode": p.accrual_mode},
                          "balance": bal, "entries": [ledger_row(e) for e in entries]})
        lines = (BonusPayoutLine.objects.filter(employee=me).exclude(status="CANCELLED")
                 .exclude(payout__status__in=("PENDING", "REJECTED")).select_related("payout", "payout__plan")
                 .order_by("-payout__due_on"))
        return self.ok("Bonus fetched successfully.", {
            "accrued": plans,
            "payouts": [{"id": l.id, "title": l.payout.title, "plan": l.payout.plan.name, "amount": str(l.amount),
                         "due_on": l.payout.due_on, "status": l.status, "paid_on": l.paid_on} for l in lines]})


# =========================================================
# PLANS AND MEMBERS
# =========================================================

class PlanListAPIView(BonusBase):
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = BonusPlan.objects.filter(organization=organization).annotate(
            member_count=Count("members", filter=Q(members__is_active=True), distinct=True))
        if request.data.get("bonus_type"):
            qs = qs.filter(bonus_type=str(request.data.get("bonus_type")).upper())
        if "is_active" in request.data:
            qs = qs.filter(is_active=bool(request.data.get("is_active")))
        return self.ok("Bonus plans fetched successfully.", [{**plan_row(p), "member_count": p.member_count} for p in qs])


class PlanCreateAPIView(BonusBase):
    required_perms = ("bonus.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        data, errors = _plan_data(request.data)
        for f in ("name", "bonus_type"):
            if f not in data:
                errors.setdefault(f, ["Required."])
        if errors:
            return self.fail("Validation failed.", errors)
        p = BonusPlan.objects.create(organization=organization, created_by=request.user, **data)
        p.refresh_from_db()
        self.audit(request, "CREATE", p, f"Bonus plan {p.name}")
        return self.ok("Bonus plan created.", plan_row(p), status.HTTP_201_CREATED)


class PlanUpdateAPIView(BonusBase):
    """#A {plan_id, ...fields}; is_active false stops accrual."""
    required_perms = ("bonus.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        data, errors = _plan_data(request.data, p)
        if errors:
            return self.fail("Validation failed.", errors)
        for k, v in data.items():
            setattr(p, k, v)
        p.save()
        p.refresh_from_db()
        self.audit(request, "UPDATE", p, f"Bonus plan {p.name} updated")
        return self.ok("Bonus plan updated.", plan_row(p))


class PlanDetailAPIView(BonusBase):
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        row = plan_row(p)
        row["member_count"] = p.members.filter(is_active=True).count()
        if p.bonus_type == "ACCRUAL":
            bal = svc.balance_rows(p)
            row["totals"] = {k: str(svc.q2(sum((Decimal(r[k]) for r in bal.values()), svc.ZERO)))
                             for k in ("accrued", "paid", "forfeited", "balance", "reserved", "available")}
        row["payouts"] = [payout_row(x) for x in p.payouts.select_related("plan", "organization", "created_by")[:20]]
        return self.ok("Bonus plan fetched successfully.", row)


class MemberListAPIView(BonusBase):
    """#A {plan_id, active_only (default true), page, page_size}"""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        qs = p.members.select_related("employee").order_by(Length("employee__employee_code"), "employee__employee_code")
        if request.data.get("active_only", True) is not False:
            qs = qs.filter(is_active=True)
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        resp = self.ok("Members fetched successfully.", [
            {"id": m.id, "employee": _emp(m.employee), "accrual_value": str(m.accrual_value) if m.accrual_value is not None else None,
             "joined_on": m.joined_on, "left_on": m.left_on, "is_active": m.is_active} for m in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class MemberAssignAPIView(BonusBase):
    """#A {plan_id, employee_ids | department_id | branch_id | all_active, accrual_value?, joined_on?}"""
    required_perms = ("bonus.manage",)

    @transaction.atomic
    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        qs = Employee.objects.filter(organization=organization, is_active=True)
        d = request.data
        if d.get("employee_ids"):
            qs = qs.filter(id__in=d.get("employee_ids"))
        elif d.get("department_id"):
            qs = qs.filter(department_ref_id=d.get("department_id"))
        elif d.get("branch_id"):
            qs = qs.filter(branch_id=d.get("branch_id"))
        elif d.get("all_active") is True:
            qs = qs.filter(employment_status="ACTIVE")
        else:
            return self.fail("Validation failed.", {"employee_ids": ["Choose employees, a department, a branch or all_active."]})
        value = None
        if d.get("accrual_value") not in (None, ""):
            try:
                value = svc.q2(Decimal(str(d.get("accrual_value"))))
                if value < 0:
                    raise ValueError
            except Exception:
                return self.fail("Validation failed.", {"accrual_value": ["Enter a valid amount."]})
        try:
            joined = svc._parse_date(d["joined_on"], "joined_on") if d.get("joined_on") else timezone.localdate().replace(day=1)
        except svc.BonusError as exc:
            return self.error(exc)
        added = updated = 0
        for e in qs:
            m, created = BonusPlanMember.objects.get_or_create(plan=p, employee=e, defaults={
                "accrual_value": value, "joined_on": joined})
            if created:
                added += 1
            else:
                m.is_active, m.left_on = True, None
                if value is not None:
                    m.accrual_value = value
                m.save()
                updated += 1
        self.audit(request, "UPDATE", p, f"{added} added, {updated} updated")
        return self.ok(f"{added} employee(s) added, {updated} updated.", {"added": added, "updated": updated})


class MemberRemoveAPIView(BonusBase):
    """#A {plan_id, employee_ids, left_on?} — stops accrual; the balance stays."""
    required_perms = ("bonus.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        ids = request.data.get("employee_ids") or []
        if not ids:
            return self.fail("Validation failed.", {"employee_ids": ["Required."]})
        try:
            left = svc._parse_date(request.data["left_on"], "left_on") if request.data.get("left_on") else timezone.localdate()
        except svc.BonusError as exc:
            return self.error(exc)
        n = p.members.filter(employee_id__in=ids, is_active=True).update(is_active=False, left_on=left)
        return self.ok(f"{n} employee(s) removed; their balance stays.", {"removed": n})


# =========================================================
# BALANCES AND LEDGER
# =========================================================

class BalanceListAPIView(BonusBase):
    """#A {plan_id, search, page, page_size} accrual plans: accrued, paid, forfeited, adjusted, balance, reserved, available."""
    required_perms = VIEW_CODES

    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        if p.bonus_type != "ACCRUAL":
            return self.fail("Balances exist only for accrual plans.")
        bal = svc.balance_rows(p)
        ids = set(bal) | set(p.members.values_list("employee_id", flat=True))
        qs = Employee.objects.filter(id__in=ids).order_by(Length("employee_code"), "employee_code")
        if request.data.get("search"):
            t = str(request.data.get("search"))
            qs = qs.filter(Q(employee_code__codecontains=t) | Q(first_name__icontains=t) | Q(last_name__icontains=t))
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        empty = {"accrued": "0.00", "paid": "0.00", "forfeited": "0.00", "adjusted": "0.00", "balance": "0.00",
                 "reserved": "0.00", "available": "0.00"}
        resp = self.ok("Balances fetched successfully.", [{"employee": _emp(e), **bal.get(e.id, empty)} for e in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class LedgerAPIView(BonusBase):
    """#A {plan_id, employee_id} entries + balance."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        e, err = self.get_employee(request, organization)
        if err:
            return err
        entries = BonusLedger.objects.filter(plan=p, employee=e).order_by("entry_date", "id")
        return self.ok("Ledger fetched successfully.", {"employee": _emp(e), "balance": svc.balance_rows(p, [e.id]).get(e.id),
                                                        "entries": [ledger_row(x) for x in entries]})


class LedgerAdjustAPIView(BonusBase):
    """#A {plan_id, employee_id, amount (+/-), note} e.g. opening balance from the old system."""
    required_perms = ("bonus.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        e, err = self.get_employee(request, organization)
        if err:
            return err
        try:
            entry = svc.adjust(p, e, request.data.get("amount"), str(request.data.get("note") or ""), request.user)
        except svc.BonusError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", p, f"Adjust {e.employee_code} {entry.amount}: {entry.note}")
        return self.ok("Balance adjusted.", {"entry": ledger_row(entry), "balance": svc.balance_rows(p, [e.id]).get(e.id)})


class StatutoryPreviewAPIView(BonusBase):
    """#A {plan_id, employee_id, financial_year} month-by-month statutory working (nothing saved)."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        if p.bonus_type != "STATUTORY":
            return self.fail("This is not a statutory bonus plan.")
        e, err = self.get_employee(request, organization)
        if err:
            return err
        try:
            year = int(request.data.get("financial_year"))
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"financial_year": ["e.g. 2025 for Apr 2025 - Mar 2026."]})
        return self.ok("Statutory bonus working.", {"employee": _emp(e), "financial_year": year,
                                                    **svc.statutory(p, e, year)})


# =========================================================
# PAYOUTS
# =========================================================

class PayoutPrepareAPIView(BonusBase):
    """#A {plan_id, title, due_on, dry_run, employee_ids?,
           ACCRUAL: percent (of available, default 100) | STATUTORY: financial_year | ONE_TIME: amount or lines[]}"""
    required_perms = ("bonus.manage",)

    @transaction.atomic
    def post(self, request):
        from app.approvals.engine import _users_with_code
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_plan(request, organization)
        if err:
            return err
        dry = bool(request.data.get("dry_run"))
        try:
            payout, preview = svc.prepare(p, request.data, request.user, dry_run=dry)
        except svc.BonusError as exc:
            return self.error(exc)
        if dry:
            return self.ok("Payout preview (nothing saved).", preview)
        self.audit(request, "CREATE", payout, f"{payout.number} ₹{payout.total} for {len(preview['lines'])}")
        users = [u for u in _users_with_code(organization, "bonus.approve") if u.id != request.user.id]
        if users:
            transaction.on_commit(lambda: notify(users=users, event_code="BONUS_PAYOUT_PENDING",
                                                 title="Bonus payout to approve",
                                                 body=f"{payout.title}: ₹{payout.total} for {len(preview['lines'])} employee(s).",
                                                 reference_type="bonus_payout", reference_id=payout.id))
        data = payout_row(payout, True)
        data["skipped"] = preview["skipped"]
        return self.ok("Payout created; waiting for approval.", data, status.HTTP_201_CREATED)


class PayoutListAPIView(BonusBase):
    """#A {plan_id, status, page, page_size}"""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = BonusPayout.objects.filter(organization=organization).select_related("plan", "organization", "created_by")
        if request.data.get("plan_id"):
            qs = qs.filter(plan_id=request.data.get("plan_id"))
        if request.data.get("status"):
            qs = qs.filter(status=str(request.data.get("status")).upper())
        try:
            rows, pagination = paginate(request, qs.order_by("-created_at"))
        except PaginationError as exc:
            return self.fail(str(exc))
        resp = self.ok("Payouts fetched successfully.", [payout_row(x) for x in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class PayoutDetailAPIView(BonusBase):
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_payout(request, organization)
        if err:
            return err
        return self.ok("Payout fetched successfully.", payout_row(p, True))


class PayoutReviewAPIView(BonusBase):
    """#A {payout_id, approve, review_note} (engine BONUS). Approved lines go into the payroll run of due_on."""
    required_perms = ("bonus.approve", "bonus.approve_final")

    @transaction.atomic
    def post(self, request):
        from app.approvals import engine as approvals
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        p, err = self.get_payout(request, organization)
        if err:
            return err
        if p.status != "PENDING":
            return self.fail(f"This payout is {p.get_status_display().lower()}.")
        me = get_user_employee(request.user, organization)
        if me is not None and p.lines.filter(employee=me).exists():
            return self.fail("You are in this payout; someone else must approve it.", http_status=status.HTTP_403_FORBIDDEN)
        note = (request.data.get("review_note") or "").strip()
        try:
            gate = approvals.review_gate(request, organization, "BONUS", p.id, approve=approve, note=note,
                                         summary=f"{p.number}: {p.title} ₹{p.total}")
        except approvals.ApprovalError as exc:
            return self.fail(str(exc), http_status=exc.http_status)
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request)
            return self.ok(gate.message, payout_row(p, True))
        try:
            p = svc.decide(p, request.user, approve, note)
        except svc.BonusError as exc:
            transaction.set_rollback(True)
            return self.error(exc)
        gate.close()
        self.audit(request, "UPDATE", p, "approved" if approve else "rejected")
        if approve:
            users = [l.employee.user for l in p.lines.select_related("employee__user") if l.employee.user_id]
            if users:
                transaction.on_commit(lambda: notify(users=users, event_code="BONUS_APPROVED", title=p.title,
                                                     body=f"Your bonus is paid with the {p.due_on:%B %Y} salary.",
                                                     reference_type="bonus_payout", reference_id=p.id))
        return self.ok("Payout approved; it is paid in payroll." if approve else "Payout rejected.", payout_row(p, True))


class PayoutCancelAPIView(BonusBase):
    """#A {payout_id, note} pending / approved with nothing paid yet."""
    required_perms = ("bonus.manage",)

    @transaction.atomic
    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, err = self.org(request)
        if err:
            return err
        p, err = self.get_payout(request, organization)
        if err:
            return err
        try:
            p = svc.cancel(p, request.user, str(request.data.get("note") or ""))
        except svc.BonusError as exc:
            return self.error(exc)
        cancel_open(organization, "BONUS", p.id, request.user, "Cancelled.")
        self.audit(request, "UPDATE", p, "cancelled")
        return self.ok("Payout cancelled.", payout_row(p, True))


class SummaryAPIView(BonusBase):
    """#A Plans, accrued balance still to pay, payouts by status, paid this financial year."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        today = timezone.localdate()
        fy = today.year if today.month >= 4 else today.year - 1
        start, end = svc.fy_bounds(fy)
        balance = svc.q2(BonusLedger.objects.filter(organization=organization).aggregate(s=Sum("amount"))["s"] or 0)
        by_status = {r["status"]: r["n"] for r in BonusPayout.objects.filter(organization=organization)
                     .values("status").annotate(n=Count("id"))}
        paid = BonusPayoutLine.objects.filter(payout__organization=organization, status="PAID",
                                              paid_on__gte=start, paid_on__lte=end).aggregate(s=Sum("amount"))["s"] or 0
        return self.ok("Bonus summary.", {
            "plans": BonusPlan.objects.filter(organization=organization, is_active=True).count(),
            "accrued_balance": str(balance), "payouts_by_status": by_status,
            "pending_payouts": by_status.get("PENDING", 0), "financial_year": fy, "paid_this_year": str(svc.q2(paid))})
