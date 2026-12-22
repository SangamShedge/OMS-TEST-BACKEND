"""
Income tax on salary (batch 30). All POST, envelope {status, message, data, errors?}.

  #E   my/overview/  my/regime/  my/declaration/save/  my/proof/upload/ (multipart)
       my/worksheet/  my/statement/ (PDF)
  #A   settings/  declarations/list/  declarations/detail/  proofs/review/  regime/set/
       worksheet/  statement/ (PDF)  form138/ (json | xlsx)
       batch 58: challans/list|save|delete/  form138/return/ (json | xlsx)  statements/bulk/ (ZIP)
                 statements/email/
  #SU  rules/list/  rules/save/
"""
from decimal import Decimal

from django.db.models.functions import Length  # batch 51: QS999 before QS1000
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone

from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, RequiredPermsMixin, get_approver_users, get_user_employee
from common.services import get_user_organization

from . import services as svc
from .engine import TaxError, compare_regimes, get_settings, year_label
from .models import TaxDeclaration, TaxRule

SETTINGS_FIELDS = ("regime_window_start", "regime_window_end", "declaration_window_start",
                   "declaration_window_end", "proof_window_start", "proof_window_end")
RULE_FIELDS = ("standard_deduction", "rebate_income_limit", "rebate_max", "rebate_marginal_relief", "cess_percentage",
               "surcharge_slabs", "senior_exemption_limit", "super_senior_exemption_limit", "deduction_limits",
               "allow_chapter_deductions", "allow_hra_exemption", "allow_home_loan_interest",
               "allow_professional_tax", "notes")


class TaxBase(RequiredPermsMixin, OrgAPIView):

    def org(self, request):
        return get_user_organization(request)

    def me(self, request, organization):
        from app.attendance.services import get_employee_for_user
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return None, self.fail("No active employee profile is linked to this user.",
                                   http_status=status.HTTP_404_NOT_FOUND)
        return employee, None

    def employee(self, request, organization):
        from app.employees.models import Employee
        e = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization).first()
        if e is None:
            return None, self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        return e, None

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def year(self, request):
        return svc.parse_year(request.data.get("tax_year"))

    def audit(self, request, action, obj_id, description):
        try:
            log_activity(request=request, action=action, module="TAX", object_type="TaxDeclaration",
                         object_id=obj_id, description=description)
        except Exception:
            pass

    @staticmethod
    def pdf(content, name):
        resp = HttpResponse(content, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{name}"'
        resp["Content-Length"] = len(content)
        return resp


def _overview(request, organization, employee, tax_year):
    st = get_settings(organization)
    decl = svc.declaration_for_view(employee, tax_year)
    row = svc.declaration_row(decl, employee, tax_year, st, request)
    from app.payroll.models import PayrollSettings
    ps = PayrollSettings.objects.filter(organization=organization).first()
    row["tds_mode"] = ps.tds_mode if ps else "MANUAL"
    row["sections"] = [{"code": k, "label": v} for k, v in svc.SECTIONS.items()]
    return row


# =========================================================
# EMPLOYEE
# =========================================================

class MyOverviewAPIView(TaxBase):
    """#E Declaration, regime, windows and sections for a tax year (default: current)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
        except TaxError as exc:
            return self.error(exc)
        return self.ok("Tax declaration fetched successfully.", _overview(request, organization, employee, year))


class MyRegimeAPIView(TaxBase):
    """#E Choose OLD / NEW for the year (while the regime window is open)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
            decl = svc.set_regime(organization, employee, year, request.data.get("regime"))
        except TaxError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", decl.id, f"regime {decl.regime} for {year_label(year)}")
        return self.ok(f"{decl.get_regime_display()} selected for {year_label(year)}.",
                       _overview(request, organization, employee, year))


class MyDeclarationSaveAPIView(TaxBase):
    """#E Save declaration lines, rent and previous-employer details. submit=true marks it submitted."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
            decl = svc.save_declaration(organization, employee, year, request.data)
        except TaxError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", decl.id, f"declaration saved ({decl.status}) for {year_label(year)}")
        return self.ok("Declaration saved." if decl.status == "DRAFT" else "Declaration submitted.",
                       _overview(request, organization, employee, year))


class MyProofUploadAPIView(TaxBase):
    """#E Multipart: item_id, file, proof_amount (optional, default the declared amount)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            item = svc.upload_proof(organization, employee, request.data.get("item_id"),
                                    request.FILES.get("file"), request.data.get("proof_amount"))
        except TaxError as exc:
            return self.error(exc)
        users = get_approver_users(organization, employee, "tax.review_proofs")
        if users:
            transaction.on_commit(lambda: notify(
                users=users, event_code="TAX_PROOF_SUBMITTED", title="Tax proof submitted",
                body=f"{employee.employee_code} uploaded a proof for {svc.SECTIONS.get(item.section)}.",
                reference_type="tax_proof", reference_id=item.id))
        self.audit(request, "UPDATE", item.declaration_id, f"proof uploaded for item {item.id}")
        return self.ok("Proof uploaded; it will be reviewed.", svc.item_row(item, request))


class MyWorksheetAPIView(TaxBase):
    """#E How my TDS is worked out: both regimes side by side."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
        except TaxError as exc:
            return self.error(exc)
        return self.ok("Tax worksheet fetched successfully.", compare_regimes(employee, organization, year))


class MyStatementAPIView(TaxBase):
    """#E Annual salary tax computation statement (PDF)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
            content = svc.annual_statement_pdf(organization, employee, year)
        except TaxError as exc:
            return self.error(exc)
        return self.pdf(content, f"tax_statement_{employee.employee_code}_{year_label(year)}.pdf")


# =========================================================
# ADMIN
# =========================================================

class TaxSettingsAPIView(TaxBase):
    """#A Empty body = get. Windows (dates, null = always open) and tds_mode (payroll setting)."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from datetime import date
        from app.payroll.models import PayrollSettings
        organization, err = self.org(request)
        if err:
            return err
        st = get_settings(organization)
        ps = PayrollSettings.objects.filter(organization=organization).first()
        keys = [k for k in SETTINGS_FIELDS + ("tds_mode",) if k in request.data]
        if keys:
            errors = {}
            for k in SETTINGS_FIELDS:
                if k in request.data:
                    v = request.data.get(k)
                    try:
                        setattr(st, k, date.fromisoformat(str(v)) if v not in (None, "") else None)
                    except ValueError:
                        errors[k] = ["Use YYYY-MM-DD or null."]
            for a, b in (("regime_window_start", "regime_window_end"),
                         ("declaration_window_start", "declaration_window_end"),
                         ("proof_window_start", "proof_window_end")):
                if getattr(st, a) and getattr(st, b) and getattr(st, a) > getattr(st, b):
                    errors[b] = ["Must be on or after the start."]
            mode = request.data.get("tds_mode")
            if "tds_mode" in request.data:
                if str(mode).upper() not in ("MANUAL", "AUTO"):
                    errors["tds_mode"] = ["Use MANUAL or AUTO."]
                elif ps is None:
                    errors["tds_mode"] = ["Set up payroll settings first."]
            if errors:
                return self.fail("Validation failed.", errors)
            st.updated_by = request.user
            st.save()
            if "tds_mode" in request.data:
                ps.tds_mode = str(mode).upper()
                ps.save(update_fields=["tds_mode", "updated_at"])
            self.audit(request, "UPDATE", None, f"tax settings updated: {', '.join(keys)}")
        data = {k: getattr(st, k) for k in SETTINGS_FIELDS}
        data.update({"tds_mode": ps.tds_mode if ps else "MANUAL", "windows": svc.windows(st),
                     "updated_at": st.updated_at})
        return self.ok("Tax settings saved." if keys else "Tax settings fetched successfully.", data)


class DeclarationListAPIView(TaxBase):
    """#A Declarations of a tax year; filters status, regime, proof_status (any item), employee_id, search."""
    required_perms = ("tax.manage", "tax.review_proofs")

    def post(self, request):
        from django.db.models import Count, Q
        organization, err = self.org(request)
        if err:
            return err
        try:
            year = self.year(request)
        except TaxError as exc:
            return self.error(exc)
        qs = TaxDeclaration.objects.filter(organization=organization, tax_year=year).select_related("employee")
        for key in ("status", "regime"):
            if request.data.get(key):
                qs = qs.filter(**{key: str(request.data.get(key)).upper()})
        if request.data.get("proof_status"):
            qs = qs.filter(items__proof_status=str(request.data.get("proof_status")).upper()).distinct()
        if request.data.get("employee_id"):
            qs = qs.filter(employee_id=request.data.get("employee_id"))
        if request.data.get("search"):
            s = str(request.data.get("search")).strip()
            qs = qs.filter(Q(employee__employee_code__codecontains=s) | Q(employee__first_name__icontains=s)
                           | Q(employee__last_name__icontains=s))
        qs = qs.annotate(
            items_total=Count("items", distinct=True),
            pending_proofs=Count("items", filter=Q(items__proof_status="PENDING"), distinct=True),
        ).order_by(Length("employee__employee_code"), "employee__employee_code")
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        data = [{"id": d.id, "employee": {"id": d.employee_id, "employee_code": d.employee.employee_code,
                                          "name": f"{d.employee.first_name} {d.employee.last_name or ''}".strip()},
                 "tax_year": year_label(d.tax_year), "regime": d.regime, "status": d.status,
                 "submitted_at": d.submitted_at, "items": d.items_total, "pending_proofs": d.pending_proofs,
                 "updated_at": d.updated_at} for d in rows]
        body = self.ok("Declarations fetched successfully.", data)
        if pagination:
            body.data["pagination"] = pagination
        return body


class DeclarationDetailAPIView(TaxBase):
    """#A One employee's declaration for a year (with proofs)."""
    required_perms = ("tax.manage", "tax.review_proofs")

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.employee(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
        except TaxError as exc:
            return self.error(exc)
        return self.ok("Declaration fetched successfully.", _overview(request, organization, employee, year))


class ProofReviewAPIView(TaxBase):
    """#A Approve (optionally a lower approved_amount) or reject (review_note required) a proof."""
    required_perms = ("tax.review_proofs",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        me = get_user_employee(request.user, organization)
        from .models import TaxDeclarationItem
        target = TaxDeclarationItem.objects.filter(id=request.data.get("item_id") or 0,
                                                   declaration__organization=organization).select_related(
            "declaration").first()
        if target is not None and me is not None and target.declaration.employee_id == me.id:
            return self.fail("You cannot review your own proof.", http_status=status.HTTP_403_FORBIDDEN)
        try:
            item = svc.review_proof(organization, request.data.get("item_id"), approve,
                                    request.data.get("approved_amount"), request.data.get("review_note"),
                                    request.user)
        except TaxError as exc:
            return self.error(exc)
        emp = item.declaration.employee
        if emp.user_id:
            transaction.on_commit(lambda: notify(
                users=[emp.user], event_code="TAX_PROOF_APPROVED" if approve else "TAX_PROOF_REJECTED",
                title="Tax proof approved" if approve else "Tax proof rejected",
                body=(f"{svc.SECTIONS.get(item.section)}: ₹{item.approved_amount} approved." if approve
                      else f"{svc.SECTIONS.get(item.section)}: {item.review_note}"),
                reference_type="tax_proof", reference_id=item.id))
        self.audit(request, "UPDATE", item.declaration_id, f"proof {item.id} {'approved' if approve else 'rejected'}")
        return self.ok("Proof approved." if approve else "Proof rejected.", svc.item_row(item, request))


class RegimeSetAPIView(TaxBase):
    """#A Set an employee's regime for a year, any time; locked true / false / null (= follow the window)."""
    required_perms = ("tax.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.employee(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
            decl = svc.set_regime(organization, employee, year, request.data.get("regime"), by_admin=True)
            if "locked" in request.data:
                v = request.data.get("locked")
                decl.regime_locked = None if v is None else bool(v)
                decl.save(update_fields=["regime_locked", "updated_at"])
        except TaxError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", decl.id, f"regime set to {decl.regime} by admin for {year_label(year)}")
        return self.ok("Regime updated.", _overview(request, organization, employee, year))


class WorksheetAPIView(TaxBase):
    """#A An employee's TDS worksheet, both regimes."""
    required_perms = ("tax.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.employee(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
        except TaxError as exc:
            return self.error(exc)
        return self.ok("Tax worksheet fetched successfully.", compare_regimes(employee, organization, year))


class StatementAPIView(TaxBase):
    """#A An employee's annual salary tax computation statement (PDF)."""
    required_perms = ("tax.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.employee(request, organization)
        if err:
            return err
        try:
            year = self.year(request)
            content = svc.annual_statement_pdf(organization, employee, year)
        except TaxError as exc:
            return self.error(exc)
        return self.pdf(content, f"tax_statement_{employee.employee_code}_{year_label(year)}.pdf")


class Form138APIView(TaxBase):
    """#A Quarterly salary TDS data (Form 138, old 24Q) from finalised payroll. format json | xlsx."""
    required_perms = ("tax.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        try:
            year = self.year(request)
            quarter = int(request.data.get("quarter") or 0)
            report = svc.form138_report(organization, year, quarter)
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"quarter": ["Use 1, 2, 3 or 4."]})
        except TaxError as exc:
            return self.error(exc)
        fmt = str(request.data.get("format") or "json").lower()
        if fmt == "xlsx":
            from common.exports import xlsx_response
            return xlsx_response(report, organization)
        if fmt != "json":
            return self.fail("format must be json or xlsx.")
        rows = [{**r, "amount_paid": str(r["amount_paid"]), "tds": str(r["tds"])} for r in report["rows"]]
        from .returns import form_name
        return self.ok("Form 138 data fetched successfully.", {
            "form": form_name(year),
            "title": report["title"], "filters": report["filters"], "rows": rows,
            "totals": {k: str(v) for k, v in report["totals"].items()},
            "annual_salary_details": report["annual_salary_details"],
        })


# =========================================================
# SUPER ADMIN
# =========================================================

class SuperBase(OrgAPIView):
    def guard(self, request):
        if not request.user.is_superuser:
            return self.fail("Only super administrators can access this resource.",
                             http_status=status.HTTP_403_FORBIDDEN)
        return None


def _rule_row(r):
    return {"id": r.id, "tax_year": r.tax_year, "tax_year_label": year_label(r.tax_year), "regime": r.regime,
            **{k: (str(getattr(r, k)) if hasattr(getattr(r, k), "quantize") else getattr(r, k)) for k in RULE_FIELDS},
            "updated_at": r.updated_at}


class RuleListAPIView(SuperBase):
    """#SU Tax rules (all years, or one tax_year). Slab bands: payroll statutory-slabs TDS_OLD_REGIME / TDS_NEW_REGIME."""

    def post(self, request):
        err = self.guard(request)
        if err:
            return err
        qs = TaxRule.objects.all()
        if request.data.get("tax_year"):
            try:
                qs = qs.filter(tax_year=svc.parse_year(request.data.get("tax_year")))
            except TaxError as exc:
                return self.fail(str(exc), exc.errors)
        return self.ok("Tax rules fetched successfully.", [_rule_row(r) for r in qs])


class RuleSaveAPIView(SuperBase):
    """#SU Create / update the rule of one tax_year + regime."""

    @transaction.atomic
    def post(self, request):
        from decimal import Decimal, InvalidOperation
        err = self.guard(request)
        if err:
            return err
        try:
            year = svc.parse_year(request.data.get("tax_year") or "x")
        except TaxError as exc:
            return self.fail(str(exc), exc.errors)
        regime = str(request.data.get("regime") or "").upper()
        if regime not in ("OLD", "NEW"):
            return self.fail("Validation failed.", {"regime": ["Use OLD or NEW."]})
        rule = TaxRule.objects.filter(tax_year=year, regime=regime).first() or TaxRule(tax_year=year, regime=regime)
        errors = {}
        for k in RULE_FIELDS:
            if k not in request.data:
                continue
            v = request.data.get(k)
            if k in ("surcharge_slabs",):
                ok = isinstance(v, list) and all(isinstance(x, dict) and "above" in x and "rate" in x for x in v)
                if not ok:
                    errors[k] = ['List of {"above": amount, "rate": percent}.']
                    continue
            elif k == "deduction_limits":
                if not isinstance(v, dict):
                    errors[k] = ["Object of section code -> limit."]
                    continue
            elif k.startswith("allow_") or k == "rebate_marginal_relief":
                v = bool(v)
            elif k == "notes":
                v = str(v or "")
            else:
                try:
                    v = None if v in (None, "") and k.endswith("exemption_limit") else Decimal(str(v))
                    if v is not None and v < 0:
                        raise InvalidOperation
                except (InvalidOperation, ValueError):
                    errors[k] = ["Must be a positive number."]
                    continue
            setattr(rule, k, v)
        if errors:
            return self.fail("Validation failed.", errors)
        rule.updated_by = request.user
        rule.save()
        return self.ok("Tax rule saved.", _rule_row(rule))


# =========================================================
# BATCH 58: TDS CHALLANS, QUARTERLY RETURN FILE, BULK STATEMENTS
# =========================================================

def _ids(request):
    from common.services import data_list
    try:
        return [int(x) for x in data_list(request.data, "employee_ids")]
    except (TypeError, ValueError):
        raise TaxError("Validation failed.", {"employee_ids": ["Use a list of employee ids."]})


def _challan_audit(request, organization, action, challan_id, description):
    try:
        log_activity(request=request, organization=organization, action=action, module="TAX",
                     object_type="TdsChallan", object_id=challan_id, description=description)
    except Exception:
        pass


class ChallanListAPIView(TaxBase):
    """#A TDS challans of a tax year (optionally one quarter), with totals."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from . import returns
        from .models import TdsChallan
        organization, err = self.org(request)
        if err:
            return err
        try:
            year = self.year(request)
            quarter = int(request.data.get("quarter") or 0)
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"quarter": ["Use 1, 2, 3 or 4."]})
        except TaxError as exc:
            return self.error(exc)
        qs = TdsChallan.objects.filter(organization=organization, tax_year=year)
        if quarter:
            if quarter not in returns.QUARTERS:
                return self.fail("Validation failed.", {"quarter": ["Use 1, 2, 3 or 4."]})
            qs = qs.filter(month__month__in=returns.QUARTERS[quarter])
        rows = [returns.challan_row(c) for c in qs]
        total = sum((Decimal(r["total"]) for r in rows), Decimal("0"))
        return self.ok("Challans fetched successfully.", {
            "tax_year": year, "tax_year_label": year_label(year), "quarter": quarter or None,
            "form": returns.form_name(year), "rows": rows, "count": len(rows), "total": str(total)})


class ChallanSaveAPIView(TaxBase):
    """#A Add (no challan_id) or edit a TDS challan."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from . import returns
        from .models import TdsChallan
        organization, err = self.org(request)
        if err:
            return err
        challan = None
        if request.data.get("challan_id"):
            challan = TdsChallan.objects.filter(organization=organization, id=request.data.get("challan_id")).first()
            if challan is None:
                return self.fail("Challan not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            with transaction.atomic():
                obj = returns.save_challan(organization, request.data, request.user, challan)
        except TaxError as exc:
            return self.error(exc)
        _challan_audit(request, organization, "UPDATE" if challan else "CREATE", obj.id,
                       f"TDS challan {obj} ({obj.month:%b %Y}) {'updated' if challan else 'added'}")
        return self.ok("Challan saved successfully.", returns.challan_row(obj),
                       http_status=status.HTTP_200_OK if challan else status.HTTP_201_CREATED)


class ChallanDeleteAPIView(TaxBase):
    """#A Delete a TDS challan recorded by mistake."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from .models import TdsChallan
        organization, err = self.org(request)
        if err:
            return err
        c = TdsChallan.objects.filter(organization=organization, id=request.data.get("challan_id") or 0).first()
        if c is None:
            return self.fail("Challan not found.", http_status=status.HTTP_404_NOT_FOUND)
        label = f"{c} ({c.month:%b %Y})"
        cid = c.id
        c.delete()
        _challan_audit(request, organization, "DELETE", cid, f"TDS challan {label} deleted")
        return self.ok("Challan deleted successfully.", {"challan_id": cid})


class Form138ReturnAPIView(TaxBase):
    """#A Quarterly return data: deductor, challans, Annexure I (+ II in Q4), warnings. format json | xlsx."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from . import returns
        organization, err = self.org(request)
        if err:
            return err
        try:
            year = self.year(request)
            quarter = int(request.data.get("quarter") or 0)
            data = returns.return_data(organization, year, quarter)
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"quarter": ["Use 1, 2, 3 or 4."]})
        except TaxError as exc:
            return self.error(exc)
        fmt = str(request.data.get("format") or "json").lower()
        if fmt == "xlsx":
            content = returns.return_workbook(organization, data)
            resp = HttpResponse(content,
                                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            name = f"{data['form'].replace(' ', '')}_{year_label(year)}_Q{quarter}.xlsx"
            resp["Content-Disposition"] = f'attachment; filename="{name}"'
            return resp
        if fmt != "json":
            return self.fail("format must be json or xlsx.")
        return self.ok(f"{data['form']} return data fetched successfully.", returns.jsonable(data))


class StatementsBulkAPIView(TaxBase):
    """#A ZIP of salary tax computation statements (PDF), all employees paid in the year or employee_ids."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from . import returns
        organization, err = self.org(request)
        if err:
            return err
        try:
            year = self.year(request)
            content, done, errors = returns.statements_zip(organization, year, _ids(request))
        except TaxError as exc:
            return self.error(exc)
        try:
            log_activity(request=request, organization=organization, action="DOWNLOAD", module="TAX",
                         object_type="TaxStatement", object_id=None,
                         description=f"Bulk tax statements {year_label(year)}: {done} PDF(s)")
        except Exception:
            pass
        resp = HttpResponse(content, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="tax_statements_{year_label(year)}.zip"'
        resp["X-Statements-Count"] = str(done)
        resp["X-Statements-Errors"] = str(len(errors))
        return resp


class StatementsEmailAPIView(TaxBase):
    """#A Email each employee their statement PDF {tax_year, employee_ids?, message?}."""
    required_perms = ("tax.manage",)

    def post(self, request):
        from . import returns
        organization, err = self.org(request)
        if err:
            return err
        try:
            year = self.year(request)
            result = returns.email_statements(organization, year, _ids(request),
                                              str(request.data.get("message") or "")[:1000])
        except TaxError as exc:
            return self.error(exc)
        try:
            log_activity(request=request, organization=organization, action="OTHER", module="TAX",
                         object_type="TaxStatement", object_id=None,
                         description=f"Tax statements {year_label(year)} emailed: {result['counts']}")
        except Exception:
            pass
        c = result["counts"]
        return self.ok(f"Statements emailed: {c['sent']} sent, {c['skipped']} without email, {c['failed']} failed.",
                       result)
