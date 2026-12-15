"""
Loans and salary advances (batch 39). All POST, envelope {status, message, data, errors?}.

  #E  my/options/  my/preview/  my/apply/  my/list/  my/detail/  my/cancel/
  #A  policies/list/  policies/create/  policies/update/
      list/  detail/  summary/  create/  review/ (engine LOAN)  cancel/
      disburse/ (manual pay; direct pay through disbursements, source LOAN)  skip/  prepay/  waive/
"""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee, has_any_perm
from common.services import get_user_organization

from . import services as svc
from .models import EmployeeLoan, LoanPolicy

VIEW_CODES = ("loan.view_all", "loan.manage", "loan.approve", "loan.approve_final")
POLICY_FIELDS = ("name", "loan_type", "description", "max_amount", "max_salary_multiple", "max_installments",
                 "interest_rate", "min_service_months", "max_active", "allow_employee_request", "is_active")


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def policy_row(p, employee=None):
    row = {"id": p.id, "name": p.name, "loan_type": p.loan_type, "loan_type_label": p.get_loan_type_display(),
           "description": p.description, "max_amount": str(p.max_amount) if p.max_amount is not None else None,
           "max_salary_multiple": str(p.max_salary_multiple) if p.max_salary_multiple is not None else None,
           "max_installments": p.max_installments, "interest_rate": str(p.interest_rate),
           "min_service_months": p.min_service_months, "max_active": p.max_active,
           "allow_employee_request": p.allow_employee_request, "is_active": p.is_active}
    if employee is not None:
        row["limits"] = svc.limits(p, employee)
    return row


def inst_row(i):
    return {"id": i.id, "sequence": i.sequence, "due_on": i.due_on, "principal": str(i.principal),
            "interest": str(i.interest), "amount": str(i.amount), "status": i.status, "paid_via": i.paid_via or None,
            "paid_on": i.paid_on, "note": i.note, "adjustment_id": i.adjustment_id}


def loan_row(loan, detail=False, admin=False):
    from app.approvals.engine import describe_for
    e = loan.employee
    row = {"id": loan.id, "number": loan.number, "loan_type": loan.loan_type,
           "loan_type_label": loan.get_loan_type_display(),
           "employee": {"id": e.id, "employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip()},
           "policy": {"id": loan.policy_id, "name": loan.policy.name},
           "amount_requested": str(loan.amount_requested), "installments_requested": loan.installments_requested,
           "amount": str(loan.amount), "installments": loan.installments, "interest_rate": str(loan.interest_rate),
           "emi": str(loan.emi), "outstanding": str(loan.outstanding), "status": loan.status,
           "status_label": loan.get_status_display(), "first_due_on": loan.first_due_on,
           "disbursed_on": loan.disbursed_on, "closed_on": loan.closed_on, "closed_reason": loan.closed_reason or None,
           "approval": describe_for(loan.organization, "LOAN", loan.id, pending=loan.status == "PENDING"),
           "created_at": loan.created_at}
    if detail:
        sched = list(loan.schedule.all())
        row.update({
            "reason": loan.reason, "review_note": loan.review_note, "reviewed_by_name": _name(loan.reviewed_by),
            "reviewed_at": loan.reviewed_at, "disbursement_mode": loan.disbursement_mode or None,
            "disbursement_reference": loan.disbursement_reference or None, "disbursed_by_name": _name(loan.disbursed_by),
            "schedule": [inst_row(i) for i in sched],
            "recovered": str(svc.q2(sum((i.amount for i in sched if i.status == "PAID"), svc.ZERO))),
            "pending_installments": sum(1 for i in sched if i.status == "PENDING"),
            "repayments": [{"id": r.id, "kind": r.kind, "amount": str(r.amount), "paid_on": r.paid_on, "mode": r.mode,
                            "reference": r.reference, "note": r.note, "is_reversed": r.is_reversed}
                           for r in loan.repayments.all()],
            "preview": svc.preview(loan.amount, loan.installments, loan.interest_rate)
            if loan.status in ("PENDING", "APPROVED") else None,
            "perquisite_note": ("An interest-free or low-interest loan above ₹20,000 can be a taxable perquisite; "
                                "it is not added to TDS automatically.")
            if loan.loan_type == "LOAN" and loan.amount > 20000 else None,
            "can_cancel": loan.status == "PENDING" if not admin else loan.status in ("PENDING", "APPROVED"),
        })
        if admin:
            row.update({"can_review": loan.status == "PENDING", "can_disburse": loan.status == "APPROVED",
                        "can_change": loan.status == "ACTIVE", "can_direct_pay": _can_direct_pay(loan)})
    return row


def _can_direct_pay(loan):
    try:
        from app.disbursements.services import OPEN, active_configuration, attempts_for, direct_pay_flags
        return bool(loan.status == "APPROVED" and direct_pay_flags(loan.organization).get("LOAN")
                    and active_configuration(loan.organization) is not None
                    and not attempts_for(loan.organization_id, "LOAN", loan.id).filter(status__in=OPEN).exists())
    except Exception:
        return False


class LoanBase(RequiredPermsMixin, OrgAPIView):

    def org(self, request):
        return get_user_organization(request)

    def me(self, request, organization):
        from app.attendance.services import get_employee_for_user
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return None, self.fail("No active employee profile is linked to this user.",
                                   http_status=status.HTTP_404_NOT_FOUND)
        return employee, None

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def get_loan(self, request, organization, employee=None):
        qs = EmployeeLoan.objects.filter(id=request.data.get("loan_id") or 0, organization=organization)
        if employee is not None:
            qs = qs.filter(employee=employee)
        loan = qs.select_related("employee", "policy", "organization", "reviewed_by", "disbursed_by").first()
        if loan is None:
            return None, self.fail("Loan / advance not found.", http_status=status.HTTP_404_NOT_FOUND)
        return loan, None

    def not_own(self, request, organization, loan):
        me = get_user_employee(request.user, organization)
        if me is not None and me.id == loan.employee_id:
            return self.fail("You cannot act on your own loan / advance here.", http_status=status.HTTP_403_FORBIDDEN)
        return None

    def audit(self, request, action, loan, description):
        try:
            log_activity(request=request, action=action, module="LOANS", object_type="EmployeeLoan",
                         object_id=loan.id if loan else None, description=description)
        except Exception:
            pass

    @staticmethod
    def tell(users, event, title, body, loan):
        users = [u for u in (users or []) if u]
        if users:
            transaction.on_commit(lambda: notify(users=users, event_code=event, title=title, body=body,
                                                 reference_type="loan", reference_id=loan.id))

    def tell_employee(self, loan, event, title, body):
        self.tell([loan.employee.user] if loan.employee.user_id else [], event, title, body, loan)

    def tell_approvers(self, organization, loan):
        from app.approvals.engine import _users_with_code
        users = [u for u in _users_with_code(organization, "loan.approve") if u.id != getattr(loan.employee, "user_id", None)]
        e = loan.employee
        self.tell(users, "LOAN_REQUESTED", f"{svc.label(loan.loan_type)} request",
                  f"{e.first_name} {e.last_name or ''} ({e.employee_code}) asked for ₹{loan.amount} "
                  f"in {loan.installments} installment(s).", loan)


def _date(value, field):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise svc.LoanError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


# =========================================================
# EMPLOYEE
# =========================================================

class MyOptionsAPIView(LoanBase):
    """#E Policies I can apply for, with my limits."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        policies = LoanPolicy.objects.filter(organization=organization, is_active=True, allow_employee_request=True)
        open_count = EmployeeLoan.objects.filter(employee=employee, status__in=svc.OPEN_STATUSES).count()
        return self.ok("Loan options fetched successfully.",
                       {"policies": [policy_row(p, employee) for p in policies], "open_count": open_count})


class MyPreviewAPIView(LoanBase):
    """#E {policy_id, amount, installments} -> EMI, schedule and any rule problems (does not save)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        policy = LoanPolicy.objects.filter(id=request.data.get("policy_id") or 0, organization=organization).first()
        if policy is None:
            return self.fail("Validation failed.", {"policy_id": ["Choose a policy."]})
        try:
            amount = svc._amount(request.data.get("amount"))
            installments = svc._int(request.data.get("installments"), "installments", default=1)
        except svc.LoanError as exc:
            return self.error(exc)
        problems = svc.check_rules(policy, employee, amount, installments)
        data = svc.preview(amount, installments, policy.interest_rate)
        data.update({"eligible": not problems, "problems": problems, "limits": svc.limits(policy, employee)})
        return self.ok("Preview.", data)


class MyApplyAPIView(LoanBase):
    """#E {policy_id, amount, installments, reason}"""

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            loan = svc.create_request(organization, employee, request.data, request.user)
        except svc.LoanError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", loan, f"{loan.number} requested ₹{loan.amount}")
        self.tell_approvers(organization, loan)
        return self.ok("Request submitted.", loan_row(loan, True), status.HTTP_201_CREATED)


class MyListAPIView(LoanBase):
    """#E My loans / advances. {status}"""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        qs = EmployeeLoan.objects.filter(organization=organization, employee=employee).select_related("employee", "policy", "organization")
        if request.data.get("status"):
            qs = qs.filter(status=str(request.data.get("status")).upper())
        loans = list(qs)
        active = [l for l in loans if l.status == "ACTIVE"]
        return self.ok("Loans fetched successfully.", {
            "loans": [loan_row(l) for l in loans],
            "summary": {"active": len(active), "outstanding": str(svc.q2(sum((l.outstanding for l in active), svc.ZERO))),
                        "monthly_deduction": str(svc.q2(sum((l.emi for l in active), svc.ZERO)))}})


class MyDetailAPIView(LoanBase):
    """#E {loan_id} with schedule and repayments."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        loan, err = self.get_loan(request, organization, employee)
        if err:
            return err
        return self.ok("Loan fetched successfully.", loan_row(loan, True))


class MyCancelAPIView(LoanBase):
    """#E Cancel my pending request."""

    @transaction.atomic
    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        loan, err = self.get_loan(request, organization, employee)
        if err:
            return err
        if loan.status != "PENDING":
            return self.fail("Only a pending request can be cancelled; ask HR for an approved one.")
        loan = svc.cancel(loan, request.user, "Cancelled by the employee.")
        cancel_open(organization, "LOAN", loan.id, request.user, "Cancelled by the employee.")
        self.audit(request, "UPDATE", loan, "cancelled by the employee")
        return self.ok("Request cancelled.", loan_row(loan, True))


# =========================================================
# ADMIN — POLICIES
# =========================================================

def _policy_data(data, policy=None):
    errors, out = {}, {}
    for f in POLICY_FIELDS:
        if f not in data:
            continue
        v = data.get(f)
        if f in ("name", "description"):
            v = " ".join(str(v or "").split()) if f == "name" else str(v or "")
            if f == "name" and not v:
                errors[f] = ["Required."]
        elif f == "loan_type":
            v = str(v or "").upper()
            if v not in ("ADVANCE", "LOAN"):
                errors[f] = ["Use ADVANCE or LOAN."]
            elif policy is not None and policy.loans.exists() and v != policy.loan_type:
                errors[f] = ["The type cannot change once requests exist."]
        elif f in ("max_amount", "max_salary_multiple", "interest_rate"):
            if v in (None, "") and f != "interest_rate":
                v = None
            else:
                try:
                    v = Decimal(str(v if v not in (None, "") else 0))
                    if v < 0 or (f == "interest_rate" and v > 50):
                        raise ValueError
                except Exception:
                    errors[f] = ["Enter a valid number." if f != "interest_rate" else "Use 0 to 50 (% a year)."]
        elif f in ("max_installments", "min_service_months", "max_active"):
            try:
                v = int(v)
                if v < (0 if f == "min_service_months" else 1) or v > 360:
                    raise ValueError
            except (TypeError, ValueError):
                errors[f] = ["Enter a whole number (1 to 360)." if f != "min_service_months" else "Enter 0 or more."]
        elif f in ("allow_employee_request", "is_active"):
            if not isinstance(v, bool):
                errors[f] = ["Send true or false."]
        out[f] = v
    return out, errors


class PolicyListAPIView(LoanBase):
    """#A Loan / advance policies."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = LoanPolicy.objects.filter(organization=organization).annotate(
            open_count=Count("loans", filter=Q(loans__status__in=svc.OPEN_STATUSES)))
        if request.data.get("loan_type"):
            qs = qs.filter(loan_type=str(request.data.get("loan_type")).upper())
        return self.ok("Policies fetched successfully.", [{**policy_row(p), "open_count": p.open_count} for p in qs])


class PolicyCreateAPIView(LoanBase):
    """#A {name, loan_type, max_amount, max_salary_multiple, max_installments, interest_rate, ...}"""
    required_perms = ("loan.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        data, errors = _policy_data(request.data)
        for f in ("name", "loan_type"):
            if f not in data:
                errors.setdefault(f, ["Required."])
        if not errors and data.get("loan_type") == "ADVANCE" and Decimal(str(data.get("interest_rate") or 0)) > 0:
            errors["interest_rate"] = ["A salary advance carries no interest."]
        if errors:
            return self.fail("Validation failed.", errors)
        if data.get("interest_rate") is None:
            data.pop("interest_rate", None)
        p = LoanPolicy.objects.create(organization=organization, created_by=request.user, **data)
        p.refresh_from_db()
        try:
            log_activity(request=request, action="CREATE", module="LOANS", object_type="LoanPolicy", object_id=p.id,
                         description=f"Policy {p.name}")
        except Exception:
            pass
        return self.ok("Policy created.", policy_row(p), status.HTTP_201_CREATED)


class PolicyUpdateAPIView(LoanBase):
    """#A {policy_id, ...fields}. Changes apply to new requests only."""
    required_perms = ("loan.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        p = LoanPolicy.objects.filter(id=request.data.get("policy_id") or 0, organization=organization).first()
        if p is None:
            return self.fail("Policy not found.", http_status=status.HTTP_404_NOT_FOUND)
        data, errors = _policy_data(request.data, p)
        t = data.get("loan_type", p.loan_type)
        rate = data.get("interest_rate", p.interest_rate)
        if not errors and t == "ADVANCE" and Decimal(str(rate or 0)) > 0:
            errors["interest_rate"] = ["A salary advance carries no interest."]
        if errors:
            return self.fail("Validation failed.", errors)
        for k, v in data.items():
            if k == "interest_rate" and v is None:
                continue
            setattr(p, k, v)
        p.save()
        p.refresh_from_db()
        return self.ok("Policy updated.", policy_row(p))


# =========================================================
# ADMIN — REQUESTS AND LOANS
# =========================================================

class LoanListAPIView(LoanBase):
    """#A {status, loan_type, employee_id, policy_id, search, page, page_size}"""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = EmployeeLoan.objects.filter(organization=organization).select_related("employee", "policy", "organization")
        d = request.data
        if d.get("status"):
            qs = qs.filter(status=str(d.get("status")).upper())
        if d.get("loan_type"):
            qs = qs.filter(loan_type=str(d.get("loan_type")).upper())
        for key in ("employee_id", "policy_id"):
            if d.get(key):
                qs = qs.filter(**{key: d.get(key)})
        if d.get("search"):
            t = str(d.get("search")).strip()
            qs = qs.filter(Q(number__codecontains=t) | Q(employee__employee_code__codecontains=t)
                           | Q(employee__first_name__icontains=t) | Q(employee__last_name__icontains=t))
        try:
            rows, pagination = paginate(request, qs.order_by("-created_at"))
        except PaginationError as exc:
            return self.fail(str(exc))
        resp = self.ok("Loans fetched successfully.", [loan_row(l) for l in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class LoanDetailAPIView(LoanBase):
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        return self.ok("Loan fetched successfully.", loan_row(loan, True, admin=True))


class LoanSummaryAPIView(LoanBase):
    """#A Counts and money: pending requests, approved to pay out, active, outstanding, due this month."""
    required_perms = VIEW_CODES

    def post(self, request):
        from .models import LoanInstallment
        organization, err = self.org(request)
        if err:
            return err
        qs = EmployeeLoan.objects.filter(organization=organization)
        by_status = {r["status"]: r["n"] for r in qs.values("status").annotate(n=Count("id"))}
        active = qs.filter(status="ACTIVE")
        today = timezone.localdate()
        start = today.replace(day=1)
        end = svc.add_months(start, 1)
        due = LoanInstallment.objects.filter(loan__organization=organization, loan__status="ACTIVE", status="PENDING",
                                             due_on__gte=start, due_on__lt=end)
        by_type = {}
        for t in ("ADVANCE", "LOAN"):
            a = active.filter(loan_type=t)
            by_type[t] = {"active": a.count(), "outstanding": str(svc.q2(a.aggregate(s=Sum("outstanding"))["s"] or 0))}
        return self.ok("Loan summary.", {
            "by_status": by_status, "pending_requests": by_status.get("PENDING", 0),
            "to_pay_out": by_status.get("APPROVED", 0), "active": by_status.get("ACTIVE", 0),
            "outstanding": str(svc.q2(active.aggregate(s=Sum("outstanding"))["s"] or 0)),
            "paid_out": str(svc.q2(qs.filter(status__in=("ACTIVE", "CLOSED")).aggregate(s=Sum("amount"))["s"] or 0)),
            "due_this_month": {"count": due.count(), "amount": str(svc.q2(due.aggregate(s=Sum("amount"))["s"] or 0))},
            "by_type": by_type})


class LoanCreateAPIView(LoanBase):
    """#A Request on behalf of an employee: {employee_id, policy_id, amount, installments, reason}."""
    required_perms = ("loan.manage",)

    @transaction.atomic
    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.org(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            loan = svc.create_request(organization, employee, request.data, request.user, by_admin=True)
        except svc.LoanError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", loan, f"{loan.number} created by HR for ₹{loan.amount}")
        self.tell_approvers(organization, loan)
        return self.ok("Request created.", loan_row(loan, True, admin=True), status.HTTP_201_CREATED)


class LoanReviewAPIView(LoanBase):
    """#A {loan_id, approve, review_note, amount?, installments?} (engine LOAN, 1 or 2 levels)."""
    required_perms = ("loan.approve", "loan.approve_final")

    @transaction.atomic
    def post(self, request):
        from app.approvals import engine as approvals
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, loan)):
            return err
        if loan.status != "PENDING":
            return self.fail(f"This request is {loan.get_status_display().lower()}.")
        note = (request.data.get("review_note") or "").strip()
        try:
            gate = approvals.review_gate(request, organization, "LOAN", loan.id, employee=loan.employee,
                                         approve=approve, note=note,
                                         summary=f"{loan.employee.employee_code}: {loan.number} ₹{loan.amount}")
        except approvals.ApprovalError as exc:
            return self.fail(str(exc), http_status=exc.http_status)
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request, loan.employee)
            return self.ok(gate.message, loan_row(loan, True, admin=True))
        try:
            loan = svc.decide(loan, request.user, approve, note, request.data)
        except svc.LoanError as exc:
            transaction.set_rollback(True)
            return self.error(exc)
        gate.close()
        self.audit(request, "UPDATE", loan, "approved" if approve else "rejected")
        what = svc.label(loan.loan_type).lower()
        self.tell_employee(loan, "LOAN_APPROVED" if approve else "LOAN_REJECTED",
                           f"Your {what} is approved" if approve else f"Your {what} was not approved",
                           f"₹{loan.amount} in {loan.installments} installment(s); it will be paid out soon."
                           if approve else (note or "Please speak to HR."))
        return self.ok("Request approved." if approve else "Request rejected.", loan_row(loan, True, admin=True))


class LoanCancelAPIView(LoanBase):
    """#A Cancel a pending or approved (not paid out) request."""
    required_perms = ("loan.manage",)

    @transaction.atomic
    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, err = self.org(request)
        if err:
            return err
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        try:
            from app.disbursements.services import OPEN, attempts_for
            if attempts_for(organization.id, "LOAN", loan.id).filter(status__in=OPEN).exists():
                return self.fail("A direct payout is in progress for this request.", http_status=status.HTTP_409_CONFLICT)
        except ImportError:
            pass
        try:
            loan = svc.cancel(loan, request.user, (request.data.get("note") or "Cancelled by HR.").strip())
        except svc.LoanError as exc:
            return self.error(exc)
        cancel_open(organization, "LOAN", loan.id, request.user, "Cancelled by HR.")
        self.audit(request, "UPDATE", loan, "cancelled by HR")
        self.tell_employee(loan, "LOAN_CANCELLED", f"{svc.label(loan.loan_type)} request cancelled", loan.number)
        return self.ok("Request cancelled.", loan_row(loan, True, admin=True))


class LoanDisburseAPIView(LoanBase):
    """#A Manual pay: {loan_id, paid_on, mode (BANK_TRANSFER|UPI|CASH|CHEQUE), reference, first_due_on}."""
    required_perms = ("loan.manage",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, loan)):
            return err
        mode = str(request.data.get("mode") or "BANK_TRANSFER").upper()
        if mode not in svc.MODES:
            return self.fail("Validation failed.", {"mode": [f"Use {', '.join(svc.MODES)}."]})
        try:
            from app.disbursements.services import OPEN, attempts_for
            if attempts_for(organization.id, "LOAN", loan.id).filter(status__in=OPEN).exists():
                return self.fail("A direct payout is in progress for this request.", http_status=status.HTTP_409_CONFLICT)
        except ImportError:
            pass
        try:
            loan = svc.disburse(loan, request.user, _date(request.data.get("paid_on"), "paid_on"), mode,
                                str(request.data.get("reference") or ""),
                                _date(request.data.get("first_due_on"), "first_due_on"))
        except svc.LoanError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", loan, f"paid out ₹{loan.amount} ({mode})")
        self.tell_employee(loan, "LOAN_DISBURSED", f"{svc.label(loan.loan_type)} paid out",
                           f"₹{loan.amount} paid. ₹{loan.emi} a month is recovered from salary from "
                           f"{loan.first_due_on:%b %Y}.")
        return self.ok("Paid out; recovery starts in payroll.", loan_row(loan, True, admin=True))


class LoanSkipAPIView(LoanBase):
    """#A {loan_id, installment_id, note} — skip a month; one installment is added at the end."""
    required_perms = ("loan.manage",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        try:
            loan = svc.skip_installment(loan, request.data.get("installment_id"), request.user,
                                        str(request.data.get("note") or ""))
        except svc.LoanError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", loan, f"installment {request.data.get('installment_id')} skipped")
        return self.ok("Installment skipped; one more added at the end.", loan_row(loan, True, admin=True))


class LoanPrepayAPIView(LoanBase):
    """#A {loan_id, amount, paid_on, mode, reference, note} — repaid outside payroll."""
    required_perms = ("loan.manage",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        try:
            loan = svc.prepay(loan, request.user, request.data.get("amount"), _date(request.data.get("paid_on"), "paid_on"),
                              str(request.data.get("mode") or ""), str(request.data.get("reference") or ""),
                              str(request.data.get("note") or ""))
        except svc.LoanError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", loan, f"prepayment ₹{request.data.get('amount')}")
        msg = "Repayment recorded; the loan is closed." if loan.status == "CLOSED" else \
            f"Repayment recorded; ₹{loan.outstanding} left, new EMI ₹{loan.emi}."
        return self.ok(msg, loan_row(loan, True, admin=True))


class LoanWaiveAPIView(LoanBase):
    """#A {loan_id, note} — write off what is left and stop the deductions."""
    required_perms = ("loan.manage",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        loan, err = self.get_loan(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, loan)):
            return err
        note = str(request.data.get("note") or "").strip()
        if not note:
            return self.fail("Validation failed.", {"note": ["Say why the balance is waived."]})
        try:
            loan = svc.waive(loan, request.user, note)
        except svc.LoanError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", loan, f"waived: {note}")
        return self.ok("Balance waived; the loan is closed.", loan_row(loan, True, admin=True))
