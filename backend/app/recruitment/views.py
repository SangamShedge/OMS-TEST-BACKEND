"""
Recruitment API (all POST, envelope {status, message, data, errors?}).

  applicant/create/          applicant.create
  applicant/list/            applicant.view   (+ summary counts for the dashboard)
  applicant/detail/          applicant.view   (everything for the 3 tabs in one call)
  applicant/update/          applicant.update (interviewers with applicant.view:
                                               feedback on their own interviews only)
  applicant/status-update/   applicant.status_update
  applicant/verification/    verification.update (checks + offer + complete)
  applicant/onboarding/      onboarding.complete (joining details + checks)
  applicant/convert/         onboarding.complete (employee + salary + user + leave)

Who sees which applicants: users with any recruitment write code (or the
owner) see all; users with only applicant.view see applicants assigned to
them or where they are an interviewer.
"""
from common.pagination import page_or_cap

from common.links import public_base, public_url  # batch 64
import json

from django.db.models import Count, Q

from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from app.audit.services import log_activity
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee, has_any_perm, has_perm
from common.s3_utils import upload_to_s3
from common.services import get_user_organization

from .models import Applicant, ApplicantDocument
from .serializers import (
    ApplicantCheckSerializer,
    ApplicantDetailSerializer,
    ApplicantDocumentSerializer,
    ApplicantHistorySerializer,
    ApplicantInterviewSerializer,
    ApplicantListSerializer,
    ApplicantOfferSerializer,
    ApplicantWriteSerializer,
    CheckInputSerializer,
    InterviewInputSerializer,
    OfferInputSerializer,
)
from . import interviews as _iv  # batch 62
from .services import (
    RecruitmentError,
    allowed_actions,
    change_status,
    convert_applicant,
    create_applicant,
    current_offer,
    resolve_position,
    update_applicant,
    update_onboarding,
    update_verification,
)

FULL_ACCESS_CODES = (
    "applicant.create", "applicant.update", "applicant.status_update",
    "verification.update", "onboarding.complete",
)
POSITION_KEYS = ("branch_id", "department_id", "designation_id")


# =========================================================
# SHARED
# =========================================================
class ApplicantBaseAPIView(RequiredPermsMixin, OrgAPIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    # ---- input helpers ----
    @staticmethod
    def json_field(data, key, default=None):
        """Lists / objects may arrive as JSON strings in multipart bodies."""
        value = data.get(key, default)
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return default
            try:
                return json.loads(value)
            except ValueError:
                raise RecruitmentError("Validation failed.", {key: ["Must be valid JSON."]})
        return value

    @staticmethod
    def id_list(data, key):
        if hasattr(data, "getlist"):
            values = data.getlist(key)
            if len(values) == 1 and isinstance(values[0], str) and values[0].startswith("["):
                values = json.loads(values[0])
        else:
            values = data.get(key) or []
        try:
            return [int(v) for v in values]
        except (TypeError, ValueError):
            raise RecruitmentError("Validation failed.", {key: ["Must be a list of ids."]})

    @staticmethod
    def plain(data):
        """QueryDict -> dict of single values (multipart); dict passes through."""
        if hasattr(data, "dict"):
            return data.dict()
        return dict(data)

    def uploaded_documents(self, request):
        """resume (single, RESUME) + documents[] with optional document_types[]."""
        out = []
        valid = dict(ApplicantDocument.TYPE_CHOICES)
        resume = request.FILES.get("resume")
        if resume:
            out.append(("RESUME", resume.name, upload_to_s3(file=resume, folder="recruitment/documents")))
        files = request.FILES.getlist("documents")
        types = request.data.getlist("document_types") if hasattr(request.data, "getlist") else []
        for index, file in enumerate(files):
            doc_type = (types[index] if index < len(types) else "OTHER") or "OTHER"
            doc_type = doc_type.upper() if doc_type.upper() in valid else "OTHER"
            out.append((doc_type, file.name, upload_to_s3(file=file, folder="recruitment/documents")))
        return out

    # ---- visibility ----
    def visible_queryset(self, request, organization):
        qs = Applicant.objects.filter(organization=organization, is_active=True).select_related(
            "designation", "department", "branch", "assigned_to", "state", "referred_by", "job_opening",
            "reports_to", "access_role", "employee",
        )
        if has_any_perm(request, organization, FULL_ACCESS_CODES):
            return qs
        employee = get_user_employee(request.user, organization)
        if employee is None:
            return qs.none()
        return qs.filter(Q(assigned_to=employee) | Q(interviews__interviewer=employee)).distinct()

    def get_applicant(self, request, organization):
        applicant_id = request.data.get("applicant_id")
        if not applicant_id:
            return None, self.fail("applicant_id is required.")
        applicant = self.visible_queryset(request, organization).filter(pk=applicant_id).first()
        if applicant is None:
            return None, self.fail("Applicant not found.", http_status=status.HTTP_404_NOT_FOUND)
        return applicant, None

    def detail_data(self, request, organization, applicant):
        applicant = Applicant.objects.select_related(
            "designation", "department", "branch", "assigned_to", "state", "referred_by",
            "reports_to", "access_role", "employee",
        ).get(pk=applicant.pk)
        primary, actions = allowed_actions(applicant, lambda code: has_perm(request, organization, code))
        offer = current_offer(applicant)
        checks = list(applicant.checks.all())
        return {
            "applicant": ApplicantDetailSerializer(applicant).data,
            "documents": ApplicantDocumentSerializer(applicant.documents.all(), many=True).data,
            "interviews": ApplicantInterviewSerializer(
                applicant.interviews.select_related("interviewer"), many=True).data,
            "current_offer": ApplicantOfferSerializer(offer).data if offer else None,
            "offers": ApplicantOfferSerializer(
                applicant.offers.select_related("designation", "department", "branch", "salary_structure"),
                many=True).data,
            "verification_checks": ApplicantCheckSerializer(
                [c for c in checks if c.stage == "VERIFICATION"], many=True).data,
            "onboarding_checks": ApplicantCheckSerializer(
                [c for c in checks if c.stage == "ONBOARDING"], many=True).data,
            "history": ApplicantHistorySerializer(
                applicant.history.select_related("changed_by"), many=True).data,
            "employee": (
                {"id": applicant.employee.id, "employee_code": applicant.employee.employee_code}
                if applicant.employee_id else None
            ),
            "primary_action": primary,
            "allowed_actions": actions,
            "rounds": _iv.rounds_progress(applicant),                                 # batch 62
            "login_conflict": _login_conflict(applicant),                             # batch 62
        }

    def handle_recruitment_error(self, exc):
        if isinstance(exc, RecruitmentError) and exc.errors:
            resp = self.fail(str(exc), exc.errors)
            if getattr(exc, "data", None):                       # batch 62: e.g. reason INTERVIEWER_CLASH
                resp.data["data"] = exc.data
            return resp
        return self.fail(str(exc))

    def resolve_people(self, data, organization):
        """assigned_to_id and referred_by_id: both are employee ids."""
        from app.employees.models import Employee

        out, errors = {}, {}
        if "assigned_to_id" in data:
            value = data.get("assigned_to_id")
            if value in (None, "", "null"):
                out["assigned_to"] = None
            else:
                emp = Employee.objects.filter(pk=value, organization=organization, is_active=True).first()
                if emp is None:
                    errors["assigned_to_id"] = ["Active employee not found."]
                out["assigned_to"] = emp
        if "referred_by_id" in data:
            value = data.get("referred_by_id")
            if value in (None, "", "null"):
                out["referred_by"] = None
            else:
                emp = Employee.objects.filter(pk=value, organization=organization, is_active=True).first()
                if emp is None:
                    errors["referred_by_id"] = ["Active employee not found."]
                out["referred_by"] = emp
        if errors:
            raise RecruitmentError("Validation failed.", errors)
        return out

    def interview_rows(self, data, organization):
        from app.employees.models import Employee

        rows = self.json_field(data, "interviews")
        if rows is None:
            return None
        serializer = InterviewInputSerializer(data=rows, many=True)
        if not serializer.is_valid():
            raise RecruitmentError("Validation failed.", {"interviews": serializer.errors})
        out = []
        for row in serializer.validated_data:
            row = dict(row)
            if "interviewer_id" in row:
                value = row.pop("interviewer_id")
                interviewer = None
                if value:
                    interviewer = Employee.objects.filter(pk=value, organization=organization, is_active=True).first()
                    if interviewer is None:
                        raise RecruitmentError("Validation failed.", {"interviews": [f"Interviewer {value} not found."]})
                row["interviewer"] = interviewer
            out.append(row)
        return out

    def audit(self, request, applicant, action, description):
        try:
            log_activity(request=request, action=action, module="RECRUITMENT", object_type="Applicant",
                         object_id=applicant.id, description=description)
        except Exception:
            pass


# =========================================================
# CREATE
# =========================================================
class ApplicantCreateAPIView(ApplicantBaseAPIView):
    required_perms = ("applicant.create",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        data = self.plain(request.data)
        try:
            for key in ("education", "experience"):
                if key in data:
                    data[key] = self.json_field(data, key, [])
            serializer = ApplicantWriteSerializer(data=data)
            if not serializer.is_valid():
                return self.fail("Validation failed.", serializer.errors)
            position = resolve_position({k: data[k] for k in POSITION_KEYS if k in data}, organization)
            validated = dict(serializer.validated_data)
            validated.update(self.resolve_people(data, organization))
            applicant = create_applicant(organization, validated, position, request.user,
                                         documents=self.uploaded_documents(request))
        except ValueError as exc:
            return self.handle_recruitment_error(exc)

        self.audit(request, applicant, "CREATE", f"Applicant {applicant.applicant_code} created.")
        return self.ok("Applicant created successfully.", self.detail_data(request, organization, applicant),
                       status.HTTP_201_CREATED)


# =========================================================
# LIST
# =========================================================
class ApplicantListAPIView(ApplicantBaseAPIView):
    required_perms = ("applicant.view",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        qs = self.visible_queryset(request, organization)

        search = (request.data.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(applicant_code__codecontains=search) | Q(first_name__icontains=search)
                | Q(last_name__icontains=search) | Q(email__icontains=search)
                | Q(mobile__icontains=search) | Q(position_title__icontains=search)
                | Q(designation__name__icontains=search) | Q(skills__icontains=search)
            )
        summary_qs = qs

        for key, lookup in (("stage", "stage"), ("status", "status"), ("source", "source")):
            value = request.data.get(key)
            if value:
                qs = qs.filter(**{lookup: str(value).upper()})
        for key, lookup in (("designation_id", "designation_id"), ("department_id", "department_id"),
                            ("branch_id", "branch_id"), ("assigned_to_id", "assigned_to_id"),
                            ("job_opening_id", "job_opening_id"), ("referred_by_id", "referred_by_id")):  # batch 60
            value = request.data.get(key)
            if value not in (None, ""):
                try:
                    qs = qs.filter(**{lookup: int(value)})
                except (TypeError, ValueError):
                    return self.fail(f"{key} must be a number.")
        if request.data.get("applied_via_link") not in (None, ""):                          # batch 60
            qs = qs.filter(applied_via_link=bool(self.parse_bool(request.data.get("applied_via_link"))))
        if self.parse_bool(request.data.get("assigned_to_me")):
            qs = qs.filter(assigned_to__user=request.user)
        for key, lookup in (("applied_from", "applied_on__gte"), ("applied_to", "applied_on__lte")):
            value = request.data.get(key)
            if value:
                qs = qs.filter(**{lookup: value})

        by_stage = dict(summary_qs.order_by().values_list("stage").annotate(n=Count("id", distinct=True)))
        by_status = dict(summary_qs.order_by().values_list("status").annotate(n=Count("id", distinct=True)))
        _rows, _pagination = page_or_cap(request, qs)  # batch 52: page / safety cap
        body = ApplicantListSerializer(_rows, many=True).data
        _cols = _iv.list_columns([r["id"] for r in body])                             # batch 62
        for r in body:
            r.update(_cols.get(r["id"], {}))
        response = self.ok("Applicants fetched successfully.", body)
        response.data["summary"] = {
            "total": sum(by_stage.values()),
            "by_stage": {k: by_stage.get(k, 0) for k, _ in Applicant.STAGE_CHOICES},
            "by_status": {k: by_status.get(k, 0) for k, _ in Applicant.STATUS_CHOICES},
        }
        _resp = response
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


# =========================================================
# DETAIL
# =========================================================
class ApplicantDetailAPIView(ApplicantBaseAPIView):
    required_perms = ("applicant.view",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error
        return self.ok("Applicant fetched successfully.", self.detail_data(request, organization, applicant))


# =========================================================
# UPDATE (only changed fields; interviews upsert; documents add/remove)
# =========================================================
class ApplicantUpdateAPIView(ApplicantBaseAPIView):
    required_perms = ("applicant.update", "applicant.view")

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error

        full_access = has_perm(request, organization, "applicant.update")
        data = self.plain(request.data)
        try:
            interviews = self.interview_rows(data, organization)
            if full_access:
                for key in ("education", "experience"):
                    if key in data:
                        data[key] = self.json_field(data, key, [])
                serializer = ApplicantWriteSerializer(applicant, data=data, partial=True)
                if not serializer.is_valid():
                    return self.fail("Validation failed.", serializer.errors)
                validated = dict(serializer.validated_data)
                validated.update(self.resolve_people(data, organization))
                position = resolve_position({k: data[k] for k in POSITION_KEYS if k in data}, organization)
                documents = self.uploaded_documents(request)
                remove_docs = self.id_list(request.data, "remove_document_ids")
                remove_interviews = self.id_list(request.data, "remove_interview_ids")
            else:
                if not interviews:
                    return self.fail("You can only record feedback on interviews assigned to you.",
                                     http_status=status.HTTP_403_FORBIDDEN)
                validated, position, documents, remove_docs, remove_interviews = {}, {}, (), (), ()

            applicant = update_applicant(
                applicant, validated, position, request.user,
                interviews=interviews, remove_interview_ids=remove_interviews,
                documents=documents, remove_document_ids=remove_docs,
                interviewer_employee=get_user_employee(request.user, organization),
                full_access=full_access,
                allow_clash=bool(self.parse_bool(request.data.get("allow_clash"))),        # batch 62
                send_email=self.parse_bool(request.data.get("send_email")) is not False,
            )
        except ValueError as exc:
            if not full_access and "assigned to you" in str(exc):
                return self.fail(str(exc), http_status=status.HTTP_403_FORBIDDEN)
            return self.handle_recruitment_error(exc)

        self.audit(request, applicant, "UPDATE", f"Applicant {applicant.applicant_code} updated.")
        resp = self.ok("Applicant updated successfully.", self.detail_data(request, organization, applicant))
        if getattr(applicant, "_interview_warnings", None):                          # batch 62
            resp.data["warnings"] = applicant._interview_warnings
        return resp


# =========================================================
# STATUS UPDATE
# =========================================================
class ApplicantStatusUpdateAPIView(ApplicantBaseAPIView):
    required_perms = ("applicant.status_update",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error
        new_status = str(request.data.get("status") or "").strip().upper()
        if new_status not in dict(Applicant.STATUS_CHOICES):
            return self.fail("status must be PENDING, SHORTLISTED, SELECTED, REJECTED or WITHDRAWN.")
        try:
            applicant = change_status(applicant, new_status, request.user, request.data.get("note"))
        except ValueError as exc:
            return self.handle_recruitment_error(exc)
        if new_status == "REJECTED":                                       # batch 62: rejection email
            from . import bulk as _bulk
            se = request.data.get("send_email")
            se = None if se in (None, "") else bool(self.parse_bool(se))
            if _bulk.should_email_rejection(organization, se):
                _tx.on_commit(lambda a=applicant: _bulk.rejection_email(a))

        self.audit(request, applicant, "UPDATE", f"Applicant {applicant.applicant_code} -> {new_status}.")
        return self.ok("Applicant status updated successfully.", self.detail_data(request, organization, applicant))


# =========================================================
# VERIFICATION (checks, offer, complete)
# =========================================================
class ApplicantVerificationAPIView(ApplicantBaseAPIView):
    required_perms = ("verification.update",)

    def post(self, request):
        from app.payroll.models import SalaryStructure

        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error
        data = request.data
        try:
            checks = self.json_field(data, "checks")
            if checks is not None:
                cs = CheckInputSerializer(data=checks, many=True)
                if not cs.is_valid():
                    return self.fail("Validation failed.", {"checks": cs.errors})
                checks = cs.validated_data

            offer_terms = None
            offer = self.json_field(data, "offer")
            if offer:
                os_ = OfferInputSerializer(data=offer)
                if not os_.is_valid():
                    return self.fail("Validation failed.", {"offer": os_.errors})
                v = dict(os_.validated_data)
                structure = SalaryStructure.objects.filter(
                    pk=v.pop("salary_structure_id"), organization=organization, is_active=True).first()
                if structure is None:
                    return self.fail("Validation failed.", {"offer": {"salary_structure_id": ["Active salary structure not found."]}})
                position = resolve_position({k: v.pop(k) for k in POSITION_KEYS if k in v}, organization)
                offer_terms = {**v, **position, "salary_structure": structure}

            applicant = update_verification(
                applicant, request.user,
                checks=checks,
                offer_terms=offer_terms,
                offer_action=data.get("offer_action"),
                offer_note=data.get("offer_note"),
                complete=bool(self.parse_bool(data.get("complete"))),
                # SEND emails the letter + link (again while SENT = resend).
                public_base_url=public_base(request),
                send_email=self.parse_bool(data.get("send_email")) is not False,
                email_message=(data.get("email_message") or "").strip() or None,
            )
        except ValueError as exc:
            return self.handle_recruitment_error(exc)

        self.audit(request, applicant, "UPDATE", f"Applicant {applicant.applicant_code} verification updated.")
        return self.ok("Verification updated successfully.", self.detail_data(request, organization, applicant))


# =========================================================
# ONBOARDING (joining details + checklist)
# =========================================================
class ApplicantOnboardingAPIView(ApplicantBaseAPIView):
    required_perms = ("onboarding.complete",)

    def post(self, request):
        from rest_framework import serializers as drf

        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error
        data = request.data
        try:
            keys = POSITION_KEYS + ("reports_to_id", "access_role_id")
            position = resolve_position(
                {k: data[k] for k in keys if k in data}, organization,
                can_assign_access=has_perm(request, organization, "access.manage"),
            )
            joining_date = None
            if data.get("joining_date"):
                try:
                    joining_date = drf.DateField().to_internal_value(data.get("joining_date"))
                except drf.ValidationError:
                    return self.fail("Validation failed.", {"joining_date": ["Use YYYY-MM-DD."]})
            checks = self.json_field(data, "checks")
            if checks is not None:
                cs = CheckInputSerializer(data=checks, many=True)
                if not cs.is_valid():
                    return self.fail("Validation failed.", {"checks": cs.errors})
                checks = cs.validated_data
            applicant = update_onboarding(
                applicant, request.user, position=position, joining_date=joining_date,
                onboarding_data=self.json_field(data, "onboarding_data"), checks=checks,
            )
        except ValueError as exc:
            return self.handle_recruitment_error(exc)

        self.audit(request, applicant, "UPDATE", f"Applicant {applicant.applicant_code} onboarding updated.")
        return self.ok("Onboarding updated successfully.", self.detail_data(request, organization, applicant))


# =========================================================
# CONVERT
# =========================================================
def _login_conflict(applicant):
    """Batch 62: shown on the applicant detail during onboarding (no company is named)."""
    if applicant.stage not in ("VERIFICATION", "ONBOARDING") or applicant.employee_id:
        return None
    from .services import login_conflict
    return login_conflict(applicant)


class ApplicantConvertAPIView(ApplicantBaseAPIView):
    required_perms = ("onboarding.complete",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error
        # Batch 54: plan employee limit
        from django.apps import apps as _apps
        if _apps.is_installed("app.subscriptions"):
            from app.subscriptions.services import capacity_error
            limit_msg = capacity_error(organization)
            if limit_msg:
                return self.fail(limit_msg, http_status=status.HTTP_403_FORBIDDEN)
        # Default: create the login when the caller may create user accounts.
        create_user = self.parse_bool(request.data.get("create_user"))
        if create_user is None:
            create_user = has_perm(request, organization, "employee.create_user")
        if create_user and not has_perm(request, organization, "employee.create_user"):
            return self.fail("You do not have permission to create user accounts.",
                             http_status=status.HTTP_403_FORBIDDEN)
        # Batch 62: optional work email for the login, sent with convert
        extra = {}
        if request.data.get("work_email"):
            from django.core.validators import validate_email
            from django.core.exceptions import ValidationError as _VE
            try:
                validate_email(str(request.data.get("work_email")).strip())
            except _VE:
                return self.fail("Validation failed.", {"work_email": ["Enter a valid email."]})
            extra["work_email"] = str(request.data.get("work_email")).strip().lower()
        if request.data.get("login_email_source"):
            src = str(request.data.get("login_email_source")).upper()
            if src not in ("PERSONAL", "WORK"):
                return self.fail("Validation failed.", {"login_email_source": ["PERSONAL or WORK."]})
            extra["login_email_source"] = src
        if extra:
            merged = dict(applicant.onboarding_data or {})
            merged.update(extra)
            if merged.get("login_email_source") == "WORK" and not merged.get("work_email"):
                return self.fail("Validation failed.", {"work_email": ["Set the work email to use it for the login."]})
            applicant.onboarding_data = merged
            applicant.save(update_fields=["onboarding_data", "updated_at"])
        try:
            result = convert_applicant(applicant, request.user, create_user=bool(create_user))
        except ValueError as exc:
            return self.handle_recruitment_error(exc)

        employee, assignment, account = result["employee"], result["salary_assignment"], result["user"]
        self.audit(request, applicant, "CREATE",
                   f"Applicant {applicant.applicant_code} converted to {employee.employee_code}.")
        data = self.detail_data(request, organization, result["applicant"])
        data["employee"] = {"id": employee.id, "employee_code": employee.employee_code}
        data["salary_assignment"] = {
            "id": assignment.id, "effective_from": str(assignment.effective_from),
            "annual_ctc": str(assignment.annual_ctc), "monthly_gross": str(assignment.monthly_gross),
            "salary_structure_id": assignment.salary_structure_id,
        }
        data["user_account"] = (
            {"user_id": account.id, "username": account.username, "email": account.email}
            if account else None
        )
        message = "Applicant converted to employee."
        if account:
            message += " Account credentials will be sent by email."
        return self.ok(message, data, status.HTTP_201_CREATED)


# =========================================================
# OFFER LETTER DOWNLOAD (HR)                      batch 5
# =========================================================
class ApplicantOfferLetterDownloadAPIView(ApplicantBaseAPIView):
    """{ applicant_id, offer_id? } -> PDF (current offer when offer_id is omitted)."""

    required_perms = ("verification.update", "onboarding.complete")

    def post(self, request):
        from django.http import HttpResponse

        from .services import offer_letter_filename, render_offer_letter_pdf

        organization, error = get_user_organization(request)
        if error:
            return error
        applicant, error = self.get_applicant(request, organization)
        if error:
            return error
        offer_id = request.data.get("offer_id")
        offer = applicant.offers.filter(pk=offer_id).first() if offer_id else current_offer(applicant)
        if offer is None:
            return self.fail("Offer not found.", http_status=status.HTTP_404_NOT_FOUND)

        response = HttpResponse(render_offer_letter_pdf(offer), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{offer_letter_filename(offer)}"'
        return response


# =========================================================
# PUBLIC OFFER PAGES (candidate, no login)        batch 5
# The token in the emailed link is the only key. Browser pages, so GET + form POST.
# =========================================================
from django.shortcuts import render  # noqa: E402
from django.views import View  # noqa: E402

from .models import ApplicantOffer  # noqa: E402


def _public_offer(token):
    return (
        ApplicantOffer.objects
        .select_related("applicant", "applicant__organization", "designation", "department", "branch")
        .filter(response_token=token)
        .first()
    )


def _public_context(request, offer, **extra):
    from .services import offer_letter_context, offer_link_state

    if offer is None:
        return {"state": "CLOSED", "offer": None, **extra}
    context = offer_letter_context(offer)
    context.update({
        "state": offer_link_state(offer),
        "letter_url": public_url(f"/recruitment/offer/{offer.response_token}/letter/", request),
        **_op.theme(offer.applicant.organization),                # batch 62: brand colour
        **extra,
    })
    return context


class OfferResponsePublicView(View):
    template_name = "offer_response.html"

    def get(self, request, token):
        offer = _public_offer(token)
        return render(request, self.template_name, _public_context(request, offer),
                      status=200 if offer else 404)

    def post(self, request, token):
        from .services import respond_to_offer

        offer = _public_offer(token)
        if offer is None:
            return render(request, self.template_name, _public_context(request, None), status=404)
        try:
            offer = respond_to_offer(token, request.POST.get("action"), request.POST.get("note"))
        except ValueError as exc:
            offer = _public_offer(token)
            return render(request, self.template_name,
                          _public_context(request, offer, error=str(exc)), status=400)
        return render(request, self.template_name, _public_context(request, _public_offer(token), just_done=True))


class OfferLetterPublicPDFView(View):
    def get(self, request, token):
        from django.http import Http404, HttpResponse

        from .services import offer_letter_filename, render_offer_letter_pdf

        offer = _public_offer(token)
        if offer is None or offer.status in ("REVOKED", "SUPERSEDED"):
            raise Http404("Offer not found.")
        response = HttpResponse(render_offer_letter_pdf(offer), content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{offer_letter_filename(offer)}"'
        return response


# =========================================================
# BATCH 46: PRE-JOINING LINK, INTERVIEW SCORECARDS, REFERRAL REWARDS
# =========================================================
from django.db import transaction as _tx  # noqa: E402
from django.utils import timezone as _tz  # noqa: E402

from app.communications.notification_service import notify as _notify  # noqa: E402

from . import preboarding as _pb  # noqa: E402
from . import referrals as _rf  # noqa: E402
from .models import ApplicantInterview, InterviewCriterion, ReferralReward  # noqa: E402
from datetime import timedelta as _dt_timedelta  # noqa: E402  batch 62


def _tell(users, event, title, body, ref_type, ref_id):
    users = [u for u in (users or []) if u]
    if users:
        _tx.on_commit(lambda: _notify(users=users, event_code=event, title=title, body=body,
                                      reference_type=ref_type, reference_id=ref_id))


class PreboardingSendAPIView(ApplicantBaseAPIView):
    """#A {applicant_id}: email the candidate a personal pre-joining link (SELECTED, not converted). Resend = same
    link. perm onboarding.complete | applicant.update."""
    required_perms = ("onboarding.complete", "applicant.update")

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        applicant = Applicant.objects.filter(id=request.data.get("applicant_id") or 0, organization=organization,
                                             is_active=True).select_related("organization").first()
        if applicant is None:
            return self.fail("Applicant not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            url = _pb.send(applicant, public_base(request), request.user)
        except _pb.PreboardingError as exc:
            return self.fail(str(exc), exc.errors or None)
        except Exception as exc:                         # email server problems
            return self.fail(f"The email could not be sent: {exc}")
        log_activity(request=request, action="OTHER", module="RECRUITMENT", object_type="Applicant",
                     object_id=applicant.id, description=f"Pre-joining link sent to {applicant.applicant_code}.")
        return self.ok("Pre-joining link sent.", {"applicant_id": applicant.id, "link": url,
                                                  "sent_at": applicant.preboarding_sent_at,
                                                  "submitted_at": applicant.preboarding_submitted_at})


class PreboardingPublicView(View):
    """#PUB browser page: GET the form, POST (multipart) saves. The token in the emailed link is the key."""
    template_name = "preboarding_form.html"

    @staticmethod
    def _applicant(token):
        return Applicant.objects.select_related("organization").filter(preboarding_token=token).first()

    def get(self, request, token):
        a = self._applicant(token)
        if a is None:
            return render(request, self.template_name, {"state": "CLOSED"}, status=404)
        return render(request, self.template_name, _pb.page_context(a), status=200 if _pb.is_open(a) else 410)

    def post(self, request, token):
        a = self._applicant(token)
        if a is None or not _pb.is_open(a):
            return render(request, self.template_name, _pb.page_context(a) if a else {"state": "CLOSED"}, status=410)
        try:
            with _tx.atomic():
                n = _pb.save(a, request.POST, request.FILES)
        except _pb.PreboardingError as exc:
            return render(request, self.template_name,
                          _pb.page_context(a, error=str(exc), errors=exc.errors, values=request.POST), status=400)
        users = [u for u in ([a.assigned_to.user] if a.assigned_to_id and a.assigned_to.user_id else [])]
        if not users:
            from app.approvals.engine import _users_with_code
            users = list(_users_with_code(a.organization, "onboarding.complete"))
        _notify(users=users, event_code="PREBOARDING_SUBMITTED", title="Joining details received",
                body=f"{a.first_name} {a.last_name} ({a.applicant_code}) sent joining details"
                     + (f" and {n} document(s)." if n else "."),
                reference_type="applicant", reference_id=a.id)
        return render(request, self.template_name, _pb.page_context(Applicant.objects.get(pk=a.pk), just_done=True))


# ---------------------------------------------------------------- interview scorecards
def _criterion_row(c):
    return {"id": c.id, "name": c.name, "description": c.description, "sort": c.sort, "is_active": c.is_active}


class CriteriaListAPIView(ApplicantBaseAPIView):
    """#A #E criteria interviewers rate (active ones; include_inactive for applicant.update)."""

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        qs = InterviewCriterion.objects.filter(organization=organization)
        if not (request.data.get("include_inactive") is True and has_perm(request, organization, "applicant.update")):
            qs = qs.filter(is_active=True)
        return self.ok("Criteria fetched successfully.", [_criterion_row(c) for c in qs])


class CriteriaSaveAPIView(ApplicantBaseAPIView):
    """#A {criterion_id? (update), name, description?, sort?, is_active?} perm applicant.update."""
    required_perms = ("applicant.update",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        d = request.data
        c = None
        if d.get("criterion_id"):
            c = InterviewCriterion.objects.filter(id=d.get("criterion_id"), organization=organization).first()
            if c is None:
                return self.fail("Criterion not found.", http_status=status.HTTP_404_NOT_FOUND)
        name = " ".join(str(d.get("name") or (c.name if c else "")).split())
        if not name or len(name) > 100:
            return self.fail("Validation failed.", {"name": ["1 to 100 characters."]})
        dup = InterviewCriterion.objects.filter(organization=organization, name__iexact=name)
        if c:
            dup = dup.exclude(id=c.id)
        if dup.exists():
            return self.fail("Validation failed.", {"name": ["Already exists."]})
        c = c or InterviewCriterion(organization=organization)
        c.name = name
        if "description" in d:
            c.description = str(d.get("description") or "")[:255]
        if "sort" in d:
            try:
                c.sort = max(0, int(d.get("sort") or 0))
            except (TypeError, ValueError):
                return self.fail("Validation failed.", {"sort": ["A number."]})
        if "is_active" in d:
            if not isinstance(d.get("is_active"), bool):
                return self.fail("Validation failed.", {"is_active": ["true or false."]})
            c.is_active = d.get("is_active")
        created = c.pk is None
        c.save()
        return self.ok("Criterion saved.", _criterion_row(c), http_status=status.HTTP_201_CREATED if created else 200)


class ScorecardSubmitAPIView(ApplicantBaseAPIView):
    """#E #A {interview_id, scores: [{criterion, rating 1-5, comment?}], recommendation, result?, feedback?}.
    The interviewer of that interview, or someone with applicant.update. Overall rating = average (rounded)."""

    @_tx.atomic
    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        iv = ApplicantInterview.objects.select_related("applicant", "interviewer").filter(
            id=request.data.get("interview_id") or 0, applicant__organization=organization).first()
        if iv is None:
            return self.fail("Interview not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        is_interviewer = me is not None and iv.interviewer_id == me.id
        if not (is_interviewer or has_perm(request, organization, "applicant.update")):
            return self.fail("Only the interviewer or HR can fill this scorecard.", http_status=status.HTTP_403_FORBIDDEN)
        if iv.result == "CANCELLED":
            return self.fail("This interview was cancelled.")
        scores = self.json_field(request.data, "scores", []) or []
        rec = str(request.data.get("recommendation") or "").upper()
        errors = {}
        valid_rec = {c for c, _l in ApplicantInterview.RECOMMENDATION_CHOICES}
        if rec not in valid_rec:
            errors["recommendation"] = ["Use " + ", ".join(sorted(valid_rec)) + "."]
        active = {c.name.lower(): c.name for c in InterviewCriterion.objects.filter(organization=organization,
                                                                                    is_active=True)}
        clean, seen = [], set()
        if not isinstance(scores, list) or not scores:
            errors["scores"] = ["Rate at least one criterion."]
        else:
            for i, row in enumerate(scores):
                name = " ".join(str((row or {}).get("criterion") or "").split())
                try:
                    rating = int((row or {}).get("rating"))
                except (TypeError, ValueError):
                    rating = 0
                if not name or not (1 <= rating <= 5):
                    errors[f"scores[{i}]"] = ["criterion and rating 1-5 are needed."]
                    continue
                if active and name.lower() not in active:
                    errors[f"scores[{i}]"] = [f"Unknown criterion '{name}'."]
                    continue
                key = name.lower()
                if key in seen:
                    errors[f"scores[{i}]"] = ["Rated twice."]
                    continue
                seen.add(key)
                clean.append({"criterion": active.get(key, name), "rating": rating,
                              "comment": str((row or {}).get("comment") or "")[:1000]})
        result = request.data.get("result")
        if result not in (None, ""):
            ok_results = {c for c, _l in ApplicantInterview.RESULT_CHOICES} - {"CANCELLED", "SCHEDULED"}
            if result not in ok_results:
                errors["result"] = ["Use " + ", ".join(sorted(ok_results)) + "."]
        if errors:
            return self.fail("Validation failed.", errors)
        iv.scores = clean
        iv.recommendation = rec
        iv.rating = max(1, min(5, round(sum(x["rating"] for x in clean) / len(clean))))
        if result:
            iv.result = result
        if "feedback" in request.data:
            iv.feedback = str(request.data.get("feedback") or "")[:5000]
        iv.scorecard_submitted_at = _tz.now()
        iv.updated_by = request.user
        iv.save()
        log_activity(request=request, action="UPDATE", module="RECRUITMENT", object_type="ApplicantInterview",
                     object_id=iv.id, description=f"Scorecard for {iv.applicant.applicant_code} ({iv.round_name}).")
        if is_interviewer and iv.applicant.assigned_to_id and iv.applicant.assigned_to.user_id \
                and iv.applicant.assigned_to.user_id != request.user.id:
            _tell([iv.applicant.assigned_to.user], "SCORECARD_SUBMITTED", "Interview scorecard",
                  f"{iv.round_name} for {iv.applicant.first_name} {iv.applicant.last_name}: "
                  f"{iv.get_recommendation_display()} ({iv.rating}/5).", "applicant", iv.applicant_id)
        return self.ok("Scorecard saved.", ApplicantInterviewSerializer(iv).data)


class MyInterviewsAPIView(ApplicantBaseAPIView):
    """#E interviews where I am the interviewer {pending_only? (true)}."""

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        me = get_user_employee(request.user, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=404)
        qs = ApplicantInterview.objects.filter(interviewer=me, applicant__organization=organization,
                                               applicant__is_active=True).exclude(result="CANCELLED") \
            .select_related("applicant", "interviewer").order_by("scheduled_at", "id")
        if request.data.get("pending_only", True) is not False:
            qs = qs.filter(scorecard_submitted_at__isnull=True)
        # Batch 62: upcoming first (soonest on top), then past ones still waiting (latest first)
        from datetime import timedelta as _td
        now = _tz.now()
        ivs = list(qs[:300])
        up_ids = {i.id for i in ivs if i.scheduled_at and i.scheduled_at >= now - _td(minutes=60)}
        upcoming = [i for i in ivs if i.id in up_ids]
        past = sorted([i for i in ivs if i.id not in up_ids], key=lambda i: i.scheduled_at or now, reverse=True)
        rows = []
        for iv in (upcoming + past)[:200]:
            row = ApplicantInterviewSerializer(iv).data
            row["applicant"] = {"id": iv.applicant_id, "applicant_code": iv.applicant.applicant_code,
                                "name": f"{iv.applicant.first_name} {iv.applicant.last_name}",
                                "position": iv.applicant.position_title or (
                                    iv.applicant.designation.name if iv.applicant.designation_id else None)}
            row["when"] = ("PAST" if iv.id not in up_ids else
                           "UPCOMING" if iv.scheduled_at >= now else "NOW")              # batch 62
            row["can_mark_result"] = iv.result == "SCHEDULED"
            rows.append(row)
        return self.ok("Your interviews fetched successfully.", rows)


# ---------------------------------------------------------------- referral rewards
class ReferralSettingsAPIView(ApplicantBaseAPIView):
    """#A get: {} ; set: {enabled?, reward_amount?, eligible_after_days?} perm settings.manage (read: applicant.view)."""

    def post(self, request):
        from decimal import Decimal, InvalidOperation
        organization, err = get_user_organization(request)
        if err:
            return err
        st = _rf.get_settings(organization)
        keys = {"enabled", "reward_amount", "eligible_after_days"} & set(request.data.keys())
        if keys:
            if not has_perm(request, organization, "settings.manage"):
                return self.fail("You do not have permission to change referral settings.", http_status=403)
            errors = {}
            if "enabled" in keys:
                if not isinstance(request.data.get("enabled"), bool):
                    errors["enabled"] = ["true or false."]
                else:
                    st.enabled = request.data.get("enabled")
            if "reward_amount" in keys:
                try:
                    amt = Decimal(str(request.data.get("reward_amount"))).quantize(Decimal("0.01"))
                    if amt < 0:
                        raise InvalidOperation
                    st.reward_amount = amt
                except (InvalidOperation, ValueError):
                    errors["reward_amount"] = ["An amount, 0 or more."]
            if "eligible_after_days" in keys:
                try:
                    st.eligible_after_days = max(0, min(int(request.data.get("eligible_after_days")), 730))
                except (TypeError, ValueError):
                    errors["eligible_after_days"] = ["A number of days (0-730)."]
            if errors:
                return self.fail("Validation failed.", errors)
            st.updated_by = request.user
            st.save()
        elif not has_any_perm(request, organization, ("applicant.view", "settings.manage")):
            return self.fail("You do not have permission.", http_status=403)
        return self.ok("Referral settings.", {"enabled": st.enabled, "reward_amount": str(st.reward_amount),
                                              "eligible_after_days": st.eligible_after_days})


class ReferralListAPIView(ApplicantBaseAPIView):
    """#A {status?, referrer_id?, page?} perm applicant.view."""
    required_perms = ("applicant.view",)

    def post(self, request):
        from common.pagination import PaginationError, paginate
        organization, err = get_user_organization(request)
        if err:
            return err
        _rf.check_eligibility(organization)
        qs = ReferralReward.objects.filter(organization=organization).select_related(
            "referrer", "referred_employee", "applicant", "reviewed_by")
        if request.data.get("status"):
            qs = qs.filter(status=request.data.get("status"))
        if request.data.get("referrer_id"):
            qs = qs.filter(referrer_id=request.data.get("referrer_id"))
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        resp = self.ok("Referral rewards fetched successfully.", [_rf.row(r) for r in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class ReferralReviewAPIView(ApplicantBaseAPIView):
    """#A {reward_id, approve, amount?, note?} perm applicant.update; a DUE reward only. Approve -> one-time
    payroll earning for the referrer (paid with the next salary)."""
    required_perms = ("applicant.update",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        r = ReferralReward.objects.filter(id=request.data.get("reward_id") or 0, organization=organization) \
            .select_related("referrer", "referrer__user", "applicant").first()
        if r is None:
            return self.fail("Reward not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        if me is not None and me.id == r.referrer_id:
            return self.fail("You cannot review your own referral reward.", http_status=403)
        try:
            r = _rf.review(r, approve, request.user, request.data.get("note") or "", request.data.get("amount"))
        except _rf.ReferralError as exc:
            return self.fail(str(exc), exc.errors)
        log_activity(request=request, action="UPDATE", module="RECRUITMENT", object_type="ReferralReward",
                     object_id=r.id, description=f"Referral reward {r.id} {'approved' if approve else 'rejected'}.")
        if r.referrer.user_id:
            _tell([r.referrer.user], "REFERRAL_REWARD_APPROVED" if approve else "REFERRAL_REWARD_REJECTED",
                  "Referral reward approved" if approve else "Referral reward not approved",
                  f"Rs. {r.amount} will be paid with your next salary." if approve else (r.note or "Please ask HR."),
                  "referral_reward", r.id)
        return self.ok("Approved; added to the referrer's next payroll." if approve else "Rejected.", _rf.row(r))


class MyReferralsAPIView(ApplicantBaseAPIView):
    """#E people I referred and my rewards."""

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        me = get_user_employee(request.user, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=404)
        st = _rf.get_settings(organization)
        apps = Applicant.objects.filter(organization=organization, referred_by=me).order_by("-applied_on", "-id")[:100]
        rewards = {r.applicant_id: r for r in ReferralReward.objects.filter(referrer=me)}
        rows = [{"applicant_id": a.id, "name": f"{a.first_name} {a.last_name}", "applied_on": a.applied_on,
                 "stage": a.stage, "status": a.status,
                 "reward": _rf.row(rewards[a.id]) if a.id in rewards else None} for a in apps]
        return self.ok("Your referrals fetched successfully.",
                       {"program": {"enabled": st.enabled, "reward_amount": str(st.reward_amount),
                                    "eligible_after_days": st.eligible_after_days}, "referrals": rows})


# =========================================================
# Batch 60: job openings, careers page, public application form, my referral link
# =========================================================
from rest_framework.permissions import AllowAny  # noqa: E402
from rest_framework.throttling import AnonRateThrottle  # noqa: E402
from django.views.decorators.csrf import csrf_exempt  # noqa: E402,F401
from . import openings as _op  # noqa: E402
from .models import CareersPage, JobOpening  # noqa: E402


def _client_ip(request):
    fwd = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
    return fwd or request.META.get("REMOTE_ADDR") or ""


def _counts(org):
    return dict(Applicant.objects.filter(organization=org, job_opening__isnull=False).order_by()
                .values_list("job_opening_id").annotate(n=Count("id")))


class _OpeningBase(ApplicantBaseAPIView):
    def opening(self, request, organization):
        try:
            oid = int(request.data.get("opening_id"))
        except (TypeError, ValueError):
            return None, self.fail("opening_id is required.", {"opening_id": ["Required."]})
        o = JobOpening.objects.select_related("department", "designation", "branch").filter(
            organization=organization, pk=oid).first()
        if o is None:
            return None, self.fail("Job opening not found.", http_status=404)
        return o, None


class JobOpeningListAPIView(_OpeningBase):
    """#A {status?, search?, department_id?, page?} perm applicant.view."""
    required_perms = ("applicant.view",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        qs = JobOpening.objects.filter(organization=organization).select_related("department", "designation", "branch")
        st = str(request.data.get("status") or "").upper()
        if st:
            qs = qs.filter(status=st)
        q = str(request.data.get("search") or "").strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(location__icontains=q))
        if request.data.get("department_id") not in (None, ""):
            try:
                qs = qs.filter(department_id=int(request.data.get("department_id")))
            except (TypeError, ValueError):
                return self.fail("department_id must be a number.")
        all_qs = JobOpening.objects.filter(organization=organization)
        summary = dict(all_qs.order_by().values_list("status").annotate(n=Count("id")))
        rows, pagination = page_or_cap(request, qs)
        counts = _counts(organization)
        resp = self.ok("Job openings fetched.", [_op.opening_row(o, request, counts) for o in rows])
        resp.data["summary"] = {k: summary.get(k, 0) for k, _ in JobOpening.STATUS_CHOICES}
        page = CareersPage.objects.filter(organization=organization).first()
        resp.data["careers_page"] = ({"enabled": page.enabled, "link": _op.careers_url(request, page)} if page
                                     else {"enabled": False, "link": None})
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class JobOpeningDetailAPIView(_OpeningBase):
    """#A {opening_id} perm applicant.view."""
    required_perms = ("applicant.view",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        o, err = self.opening(request, organization)
        if err:
            return err
        data = _op.opening_row(o, request)
        apps = Applicant.objects.filter(job_opening=o)
        data["by_stage"] = dict(apps.order_by().values_list("stage").annotate(n=Count("id")))
        data["by_source"] = dict(apps.order_by().values_list("source").annotate(n=Count("id")))
        return self.ok("Job opening fetched.", data)


class JobOpeningSaveAPIView(_OpeningBase):
    """#A create (no opening_id) / update {opening_id, ...fields} perm applicant.update."""
    required_perms = ("applicant.update",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        data = self.plain(request.data) if hasattr(request.data, "dict") else request.data
        if isinstance(data.get("questions"), str):
            data = dict(data)
            data["questions"] = self.json_field(data, "questions", [])
        existing = None
        if data.get("opening_id") not in (None, ""):
            existing, err = self.opening(request, organization)
            if err:
                return err
        try:
            with _tx.atomic():
                o = _op.save_opening(organization, data, request.user, existing)
        except _op.OpeningError as exc:
            return self.fail(exc.message, exc.errors)
        log_activity(request=request, organization=organization, action="UPDATE" if existing else "CREATE",
                     module="RECRUITMENT", object_type="JobOpening", object_id=o.id,
                     description=f"Job opening {'updated' if existing else 'created'}: {o.title} ({o.status}).")
        return self.ok("Job opening saved." if existing else "Job opening created.", _op.opening_row(o, request),
                       http_status=200 if existing else 201)


class JobOpeningStatusAPIView(_OpeningBase):
    """#A {opening_id, status: DRAFT|OPEN|CLOSED} perm applicant.update."""
    required_perms = ("applicant.update",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        o, err = self.opening(request, organization)
        if err:
            return err
        try:
            o = _op.save_opening(organization, {"status": request.data.get("status")}, request.user, o)
        except _op.OpeningError as exc:
            return self.fail(exc.message, exc.errors)
        log_activity(request=request, organization=organization, action="UPDATE", module="RECRUITMENT",
                     object_type="JobOpening", object_id=o.id, description=f"Job opening {o.title}: {o.status}.")
        return self.ok(f"Job opening is now {o.get_status_display().lower()}.", _op.opening_row(o, request))


class JobOpeningLinkAPIView(_OpeningBase):
    """#A {opening_id, regenerate?: bool, link_enabled?: bool} perm applicant.update.
    regenerate: a new link; the old one stops working."""
    required_perms = ("applicant.update",)

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        o, err = self.opening(request, organization)
        if err:
            return err
        notes = []
        if self.parse_bool(request.data.get("regenerate")):
            o.token = _op.new_token()
            notes.append("new link made (the old link no longer works)")
        if "link_enabled" in request.data:
            o.link_enabled = bool(self.parse_bool(request.data.get("link_enabled")))
            notes.append("link " + ("on" if o.link_enabled else "off"))
        if notes:
            o.updated_by = request.user
            o.save(update_fields=["token", "link_enabled", "updated_by", "updated_at"])
            log_activity(request=request, organization=organization, action="UPDATE", module="RECRUITMENT",
                         object_type="JobOpening", object_id=o.id, description=f"{o.title}: " + ", ".join(notes))
        return self.ok(("Link: " + ", ".join(notes) + ".") if notes else "Link fetched.",
                       {"opening_id": o.id, "link": _op.job_url(request, o), "link_enabled": o.link_enabled,
                        "accepting": _op.accepting(o)[0], "not_accepting_reason": _op.accepting(o)[1]})


class CareersPageSettingsAPIView(ApplicantBaseAPIView):
    """#A get {} (perm applicant.view) / set (perm applicant.update) {enabled?, slug?, intro?, tagline?,
    brand_color?, batch 66: theme_mode? LIGHT | DARK | AUTO, header_style? BRAND | LIGHT, logo_on_badge?, headline?,
    perks? [{title, text}] up to 6, contact_email?, website_url?, linkedin_url?, instagram_url?, show_filters?,
    show_posted_date?, dark_logo? (file: png / jpg / webp / svg, max 1 MB), remove_dark_logo?}"""
    TEXT = {"intro": 5000, "tagline": 150, "headline": 120}
    URLS = ("website_url", "linkedin_url", "instagram_url")
    BOOLS = ("logo_on_badge", "show_filters", "show_posted_date")
    KEYS = {"enabled", "intro", "slug", "brand_color", "tagline", "theme_mode", "header_style", "logo_on_badge",
            "headline", "perks", "contact_email", "website_url", "linkedin_url", "instagram_url", "show_filters",
            "show_posted_date", "remove_dark_logo"}

    def data(self, request, page, organization):
        from common.s3_utils import get_s3_file_url
        return {"enabled": page.enabled, "slug": page.slug, "intro": page.intro, "brand_color": page.brand_color,
                "tagline": page.tagline, "theme_mode": page.theme_mode, "header_style": page.header_style,
                "logo_on_badge": page.logo_on_badge, "headline": page.headline, "perks": page.perks or [],
                "contact_email": page.contact_email, "website_url": page.website_url,
                "linkedin_url": page.linkedin_url, "instagram_url": page.instagram_url,
                "show_filters": page.show_filters, "show_posted_date": page.show_posted_date,
                "dark_logo": get_s3_file_url(page.dark_logo.name) if page.dark_logo else None,
                "link": _op.careers_url(request, page),
                "preview_link": _op.careers_url(request, page) + "?preview=" + _op.preview_token(page),
                "open_jobs": len(_op.open_openings(organization)),
                "choices": {"theme_mode": [{"value": v, "label": l} for v, l in CareersPage.THEME_CHOICES],
                            "header_style": [{"value": v, "label": l} for v, l in CareersPage.HEADER_CHOICES]}}

    def post(self, request):
        import re as _re
        organization, err = get_user_organization(request)
        if err:
            return err
        keys = self.KEYS & set(request.data.keys())
        logo = request.FILES.get("dark_logo")
        if logo:
            keys.add("dark_logo")
        if not has_any_perm(request, organization, ("applicant.update",) if keys else ("applicant.view",
                                                                                       "applicant.update")):
            return self.fail("You do not have permission.", http_status=403)
        page = _op.careers_page(organization)
        if keys:
            errors = {}
            if "enabled" in keys:
                page.enabled = bool(self.parse_bool(request.data.get("enabled")))
            for k, n in self.TEXT.items():
                if k in keys:
                    setattr(page, k, str(request.data.get(k) or "").strip()[:n])
            for k in self.BOOLS:
                if k in keys:
                    setattr(page, k, bool(self.parse_bool(request.data.get(k))))
            if "theme_mode" in keys:
                v = str(request.data.get("theme_mode") or "").upper()
                if v not in dict(CareersPage.THEME_CHOICES):
                    errors["theme_mode"] = ["LIGHT, DARK or AUTO."]
                else:
                    page.theme_mode = v
            if "header_style" in keys:
                v = str(request.data.get("header_style") or "").upper()
                if v not in dict(CareersPage.HEADER_CHOICES):
                    errors["header_style"] = ["BRAND or LIGHT."]
                else:
                    page.header_style = v
            if "brand_color" in keys:
                c = str(request.data.get("brand_color") or "").strip()
                if not _re.match(r"^#[0-9a-fA-F]{6}$", c):
                    errors["brand_color"] = ["A colour like #173b67."]
                else:
                    page.brand_color = c.lower()
            for k in self.URLS:
                if k in keys:
                    raw = str(request.data.get(k) or "").strip()
                    v = _op.clean_url(raw) if raw else ""
                    if raw and not v:
                        errors[k] = ["A web link like https://example.com."]
                    else:
                        setattr(page, k, v)
            if "contact_email" in keys:
                v = str(request.data.get("contact_email") or "").strip().lower()
                if v and not _re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", v):
                    errors["contact_email"] = ["A valid email."]
                else:
                    page.contact_email = v
            if "perks" in keys:
                raw = request.data.get("perks")
                if isinstance(raw, str):
                    import json as _json
                    try:
                        raw = _json.loads(raw or "[]")
                    except ValueError:
                        raw = None
                if not isinstance(raw, list) or len(raw) > 6:
                    errors["perks"] = ["Up to 6 items: [{title, text}]."]
                else:
                    perks = []
                    for i, x in enumerate(raw, start=1):
                        t = str((x or {}).get("title") or "").strip()[:60] if isinstance(x, dict) else ""
                        if not t:
                            errors["perks"] = [f"Item {i}: title is required."]
                            break
                        perks.append({"title": t, "text": str(x.get("text") or "").strip()[:140]})
                    else:
                        page.perks = perks
            if "slug" in keys:
                slug = str(request.data.get("slug") or "").strip().lower()
                if not _re.match(r"^[a-z0-9][a-z0-9-]{2,58}$", slug) or slug in _op.RESERVED_SLUGS:
                    errors["slug"] = ["3-60 lowercase letters, numbers and dashes."]
                elif CareersPage.objects.filter(slug=slug).exclude(pk=page.pk).exists():
                    errors["slug"] = ["This address is taken."]
                else:
                    page.slug = slug
            old_logo = page.dark_logo.name if page.dark_logo else None
            if logo:
                ext = (logo.name or "").lower().rsplit(".", 1)[-1]
                if ext not in ("png", "jpg", "jpeg", "webp", "svg") or logo.size > 1024 * 1024:
                    errors["dark_logo"] = ["PNG, JPG, WEBP or SVG up to 1 MB."]
            if errors:
                return self.fail("Validation failed.", errors)
            if logo:
                from common.s3_utils import upload_to_s3
                page.dark_logo = upload_to_s3(file=logo, folder=f"careers/logos/{organization.id}")
            elif self.parse_bool(request.data.get("remove_dark_logo")):
                page.dark_logo = None
            page.updated_by = request.user
            page.save()
            if old_logo and (logo or not page.dark_logo):
                try:
                    from common.s3_utils import delete_from_s3
                    _tx.on_commit(lambda: delete_from_s3(old_logo))
                except Exception:
                    pass
            log_activity(request=request, organization=organization, action="UPDATE", module="RECRUITMENT",
                         object_type="CareersPage", object_id=page.id,
                         description=f"Careers page settings saved ({', '.join(sorted(keys))}).")
        return self.ok("Careers page saved." if keys else "Careers page fetched.", self.data(request, page, organization))


class MyReferralLinkAPIView(ApplicantBaseAPIView):
    """#E my personal referral code + links (careers page and each open job). Referral program must be on."""

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        me = get_user_employee(request.user, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=404)
        st = _rf.get_settings(organization)
        if not st.enabled:
            return self.ok("The referral program is off.", {"enabled": False, "code": None, "careers_link": None,
                                                             "jobs": []})
        link = _op.referral_link(me)
        page = CareersPage.objects.filter(organization=organization, enabled=True).first()
        return self.ok("Your referral link.", {
            "enabled": True, "code": link.code, "reward_amount": str(st.reward_amount),
            "eligible_after_days": st.eligible_after_days,
            "careers_link": _op.careers_url(request, page, link.code) if page else None,
            "jobs": [{"opening_id": o.id, "title": o.title, "link": _op.job_url(request, o, link.code)}
                     for o in _op.open_openings(organization)],
        })


# ---------------------------------------------------------------- public (no sign-in)
class CareersPublicView(View):
    """#PUB careers page (HTML)."""

    def get(self, request, slug):
        page = CareersPage.objects.select_related("organization").filter(slug=slug).first()
        preview = bool(page) and _op.preview_ok(page, request.GET.get("preview"))       # batch 66: settings preview
        if page is None or not page.organization.is_active or not (page.enabled or preview):
            return render(request, "careers_page.html", {"state": "CLOSED"}, status=404)
        ref = request.GET.get("ref") or None
        jobs = [_op.public_job(o, request, ref) for o in _op.open_openings(page.organization)]
        # Batch 62: filter lists (search / department / location / work mode / job type run in the page)
        def opts(key):
            return sorted({j[key] for j in jobs if j.get(key)}, key=str.lower)
        return render(request, "careers_page.html", _op.page_context(
            page.organization, jobs=jobs, intro=page.intro, departments=opts("department"),
            locations=opts("location"), work_modes=opts("work_mode"), job_types=opts("job_type"),
            page_url=_op.careers_url(request, page, ref), ref=ref, preview=preview and not page.enabled))


class JobApplyPublicView(View):
    """#PUB one job + application form: GET page / POST multipart."""

    @staticmethod
    def _opening(token):
        return JobOpening.objects.select_related("organization", "department", "branch").filter(token=token).first()

    @staticmethod
    def _ctx(o, request, **extra):
        page = CareersPage.objects.filter(organization=o.organization, enabled=True).first()
        ref = request.GET.get("ref") or request.POST.get("ref") or None
        who = _op.referrer(o.organization, ref)
        values = extra.pop("values", {}) or {}
        errs = extra.get("errors") or {}
        qs = [{**q, "value": values.get(f"answer_{q['id']}", ""),
               "error": (errs.get(f"answer_{q['id']}") or [""])[0]} for q in o.questions or []]   # batch 66
        return _op.page_context(o.organization, job=_op.public_job(o, request, ref), questions=qs, values=values,
                                careers_link=_op.careers_url(request, page, ref) if page else None,
                                referrer_name=f"{who.first_name} {who.last_name or ''}".strip() if who else None,
                                jsonld=_op.job_jsonld(o, request), page_url=_op.job_url(request, o),  # batch 62
                                **extra)

    def get(self, request, token):
        o = self._opening(token)
        if o is None:
            return render(request, "job_apply.html", {"state": "CLOSED"}, status=404)
        ok, why = _op.accepting(o)
        if not ok:
            return render(request, "job_apply.html", self._ctx(o, request, state="CLOSED", reason=why), status=410)
        return render(request, "job_apply.html", self._ctx(o, request))

    def post(self, request, token):
        o = self._opening(token)
        if o is None:
            return render(request, "job_apply.html", {"state": "CLOSED"}, status=404)
        try:
            a = _op.apply(o, request.POST, request.FILES, ref_code=request.GET.get("ref") or request.POST.get("ref"),
                          ip=_client_ip(request))
        except _op.OpeningError as exc:
            if exc.http_status == 410:
                return render(request, "job_apply.html", self._ctx(o, request, state="CLOSED", reason=exc.message),
                              status=410)
            return render(request, "job_apply.html", self._ctx(o, request, error=exc.message, errors=exc.errors,
                                                              values=request.POST.dict()), status=exc.http_status)
        return render(request, "job_apply.html", self._ctx(o, request, just_done=True, name=a.first_name,
                                                          code=a.applicant_code))


class ApplyThrottle(AnonRateThrottle):
    scope = "recruitment_apply"
    rate = "60/hour"


class _PublicJobBase(OrgAPIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ApplyThrottle]
    parser_classes = [JSONParser, MultiPartParser, FormParser]


class PublicCareersAPIView(_PublicJobBase):
    """#PUB {slug, ref?} open jobs of a company (for its own website / app)."""

    def post(self, request):
        page = CareersPage.objects.select_related("organization").filter(slug=str(request.data.get("slug") or "")).first()
        if page is None or not page.enabled or not page.organization.is_active:
            return self.fail("Careers page not found.", http_status=404)
        ref = request.data.get("ref") or None
        return self.ok("Open jobs.", {"company": page.organization.organization_name, "intro": page.intro,
                                      "jobs": [_op.public_job(o, request, ref)
                                               for o in _op.open_openings(page.organization)]})


class PublicJobAPIView(_PublicJobBase):
    """#PUB {token} one job (questions included)."""

    def post(self, request):
        o = JobOpening.objects.select_related("organization", "department", "branch").filter(
            token=str(request.data.get("token") or "")).first()
        if o is None:
            return self.fail("Job not found.", http_status=404)
        ok, why = _op.accepting(o)
        data = _op.public_job(o, request, request.data.get("ref") or None)
        data["not_accepting_reason"] = why
        return self.ok("Job fetched." if ok else why, data)


class PublicApplyAPIView(_PublicJobBase):
    """#PUB multipart {token, ref?, first_name, last_name, email, mobile, ..., answer_q1.., resume, website (empty)}."""

    def post(self, request):
        o = JobOpening.objects.select_related("organization").filter(token=str(request.data.get("token") or "")).first()
        if o is None:
            return self.fail("Job not found.", http_status=404)
        try:
            a = _op.apply(o, request.data, request.FILES, ref_code=request.data.get("ref"), ip=_client_ip(request))
        except _op.OpeningError as exc:
            return self.fail(exc.message, exc.errors, http_status=exc.http_status)
        return self.ok("Application received. The company will contact you.",
                       {"reference": a.applicant_code}, http_status=201)


# =========================================================
# Batch 62: quick interview result, bulk actions, export, recruitment settings
# =========================================================
class InterviewResultAPIView(ApplicantBaseAPIView):
    """#E #A {interview_id, result: PASSED|FAILED|ON_HOLD|NO_SHOW, feedback?} — the interviewer or perm
    applicant.update. Returns the interview + next_step (a suggestion only; nothing else changes)."""

    @_tx.atomic
    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        iv = ApplicantInterview.objects.select_for_update().select_related(
            "applicant__job_opening", "applicant__assigned_to__user", "interviewer").filter(
            id=request.data.get("interview_id") or 0, applicant__organization=organization,
            applicant__is_active=True).first()
        if iv is None:
            return self.fail("Interview not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        is_interviewer = me is not None and iv.interviewer_id == me.id
        if not (is_interviewer or has_perm(request, organization, "applicant.update")):
            return self.fail("Only the interviewer or HR can mark the result.", http_status=status.HTTP_403_FORBIDDEN)
        if iv.result == "CANCELLED":
            return self.fail("This interview was cancelled.")
        result = str(request.data.get("result") or "").upper()
        allowed = ("PASSED", "FAILED", "ON_HOLD", "NO_SHOW")
        if result not in allowed:
            return self.fail("Validation failed.", {"result": [" | ".join(allowed)]})
        if result != "NO_SHOW" and iv.scheduled_at and iv.scheduled_at > _tz.now() + _dt_timedelta(minutes=15):
            return self.fail("This interview has not happened yet.", {"result": ["The interview is in the future."]})
        iv.result = result
        if "feedback" in request.data:
            iv.feedback = str(request.data.get("feedback") or "")[:5000]
        iv.updated_by = request.user
        iv.save(update_fields=["result", "feedback", "updated_by", "updated_at"])
        log_activity(request=request, action="UPDATE", module="RECRUITMENT", object_type="ApplicantInterview",
                     object_id=iv.id, description=f"{iv.round_name} for {iv.applicant.applicant_code}: {result}.")
        a = iv.applicant
        if is_interviewer and a.assigned_to_id and a.assigned_to.user_id and a.assigned_to.user_id != request.user.id:
            _tell([a.assigned_to.user], "INTERVIEW_RESULT", "Interview result",
                  f"{iv.round_name} for {a.first_name} {a.last_name}: {iv.get_result_display()}.", "applicant", a.id)
        data = ApplicantInterviewSerializer(iv).data
        data["next_step"] = _iv.next_step(a, iv)
        data["rounds"] = _iv.rounds_progress(a)
        return self.ok("Result saved.", data)


class ApplicantBulkAPIView(ApplicantBaseAPIView):
    """#A {applicant_ids, action: SHORTLIST|REJECT|SCHEDULE|EMAIL, ...}
    REJECT {reason, send_email?}  SCHEDULE {round_name, mode, scheduled_at | start_at + gap_minutes,
    interviewer_id?, meeting_link?, location?, instructions?, duration_minutes?, allow_clash?, send_email?}
    EMAIL {subject, message}. Perm per action (status_update / update). Returns {done, skipped}."""
    required_perms = ("applicant.view",)

    def post(self, request):
        from . import bulk as _bulk
        organization, err = get_user_organization(request)
        if err:
            return err
        ids = self.json_field(request.data, "applicant_ids", [])
        visible = self.visible_queryset(request, organization)
        try:
            out = _bulk.bulk(organization, request.user, ids, request.data.get("action"), request.data,
                             lambda code: has_perm(request, organization, code), visible_qs=visible)
        except _bulk.BulkError as exc:
            return self.fail(exc.message, exc.errors,
                             http_status=status.HTTP_403_FORBIDDEN if "permission" in exc.errors else 400)
        log_activity(request=request, organization=organization, action="UPDATE", module="RECRUITMENT",
                     object_type="Applicant", object_id=None,
                     description=f"Bulk {out['action']}: {len(out['done'])} done, {len(out['skipped'])} skipped.")
        return self.ok(f"{len(out['done'])} done, {len(out['skipped'])} skipped.", out)


class ApplicantExportAPIView(ApplicantListAPIView):
    """#A same filters as applicant/list/ -> .xlsx file (up to 5000 rows) perm applicant.view."""
    required_perms = ("applicant.view",)

    def post(self, request):
        from django.http import HttpResponse
        from . import bulk as _bulk
        organization, err = get_user_organization(request)
        if err:
            return err
        qs = self.visible_queryset(request, organization)
        search = (request.data.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(applicant_code__icontains=search) | Q(first_name__icontains=search)
                           | Q(last_name__icontains=search) | Q(email__icontains=search)
                           | Q(mobile__icontains=search) | Q(position_title__icontains=search))
        for key in ("stage", "status", "source"):
            if request.data.get(key):
                qs = qs.filter(**{key: str(request.data.get(key)).upper()})
        for key in ("designation_id", "department_id", "branch_id", "assigned_to_id", "job_opening_id",
                    "referred_by_id"):
            v = request.data.get(key)
            if v not in (None, ""):
                try:
                    qs = qs.filter(**{key: int(v)})
                except (TypeError, ValueError):
                    return self.fail(f"{key} must be a number.")
        if request.data.get("applied_from"):
            qs = qs.filter(applied_on__gte=request.data.get("applied_from"))
        if request.data.get("applied_to"):
            qs = qs.filter(applied_on__lte=request.data.get("applied_to"))
        content = _bulk.export_xlsx(_bulk.export_rows(qs.order_by("-applied_on", "-id")))
        log_activity(request=request, organization=organization, action="EXPORT", module="RECRUITMENT",
                     object_type="Applicant", object_id=None, description="Applicants exported to Excel.")
        resp = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="applicants_{_tz.localdate():%Y%m%d}.xlsx"'
        return resp


class RecruitmentSettingsAPIView(ApplicantBaseAPIView):
    """#A {} read / {always_email_rejected} save (save needs applicant.update) perm applicant.view."""
    required_perms = ("applicant.view",)

    def post(self, request):
        from .models import RecruitmentSettings
        organization, err = get_user_organization(request)
        if err:
            return err
        st = RecruitmentSettings.for_org(organization)
        if "always_email_rejected" in request.data:
            if not has_perm(request, organization, "applicant.update"):
                return self.fail("You do not have permission.", http_status=status.HTTP_403_FORBIDDEN)
            st.always_email_rejected = bool(self.parse_bool(request.data.get("always_email_rejected")))
            st.updated_by = request.user
            st.save()
            log_activity(request=request, organization=organization, action="UPDATE", module="RECRUITMENT",
                         object_type="RecruitmentSettings", object_id=st.id, description="Recruitment settings saved.")
        return self.ok("Recruitment settings.", {"always_email_rejected": st.always_email_rejected,
                                                 "updated_at": st.updated_at})



class CareersSlugCheckAPIView(ApplicantBaseAPIView):
    """#A batch 66b {slug} -> {slug, available, reason TAKEN | RESERVED | BAD_FORMAT | null, suggestion}.
    perm applicant.view or applicant.update. Changes nothing (save with careers/settings/)."""

    def post(self, request):
        organization, err = get_user_organization(request)
        if err:
            return err
        if not has_any_perm(request, organization, ("applicant.view", "applicant.update")):
            return self.fail("You do not have permission.", http_status=403)
        out = _op.slug_check(organization, request.data.get("slug"))
        msg = {None: "This address is free.", "TAKEN": "This address is used by another company.",
               "RESERVED": "This word can't be used as an address.",
               "BAD_FORMAT": "Use 3 to 60 lowercase letters, numbers and dashes."}[out["reason"]]
        return self.ok(msg, out)
