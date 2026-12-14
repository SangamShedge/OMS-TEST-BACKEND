"""
Batch 45 checks: one-time own photo (+ HR reset), profile correction requests (fields, validation, proof,
pending conflict, approve 1 and 2 levels -> applied to employee + login, reject, cancel, scope / own,
team inbox), employee self-edit of name / email / mobile locked, document types / expiry / acknowledgement /
expiring list / reminders, applicant document type copied on conversion. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch45.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def img(name="me.jpg"):
    return SimpleUploadedFile(name, b"\xff\xd8\xff fake", content_type="image/jpeg")


def run():
    from app.approvals.models import ApprovalWorkflow
    from app.communications.models import Notification
    from app.employees.documents import send_expiry_reminders
    from app.employees.models import EmployeeDocument, ProfileChangeRequest
    from app.attendance.face_recognition_service import FaceVerificationError

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b45_{name}_{tag}", email=f"b45_{name}_{tag}@x.test",
                                   mobile=f"45{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(),
                                   last_name="T")

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B45 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B45-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1), mobile=u.mobile)

    hr = employee("hr", roles["HR Manager"])
    hr2 = employee("hrtwo", roles["HR Manager"])
    mgr = employee("mgr", roles["Department Manager"])
    a = employee("a")
    b = employee("b")

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CH2, CM, CA, CB = (client(x) for x in (owner, hr.user, hr2.user, mgr.user, a.user, b.user))
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    s3 = [mock.patch("app.employees.views.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}")]
    for p in s3:
        p.start()
    try:
        # ================= one-time photo
        s, body = post(CA, "employees/my-profile/")
        check("my-profile: can_set_own_photo true when no photo", s == 200 and body["data"].get("can_set_own_photo")
              is True, body.get("data", {}).get("can_set_own_photo"))
        with mock.patch("app.attendance.face_recognition_service.validate_profile_photo",
                        side_effect=FaceVerificationError("Please submit an image containing exactly one visible face.")):
            s, body = post(CA, "employees/my-photo/set/", {"photo": img()}, fmt="multipart")
        check("photo: two faces refused", s == 400 and "exactly one" in body.get("message", ""), body)
        with mock.patch("app.attendance.face_recognition_service.validate_profile_photo", return_value=True):
            s, body = post(CA, "employees/my-photo/set/", {"photo": img()}, fmt="multipart")
            check("photo: saved once", s == 200 and body["data"]["profile_photo"] == "employees/profile/me.jpg", body)
            check("photo: HR told", Notification.objects.filter(recipient=hr.user, event_code="EMPLOYEE_PHOTO_SET").exists())
            s, body = post(CA, "employees/my-photo/set/", {"photo": img()}, fmt="multipart")
            check("photo: second time refused", s == 400 and "already" in body.get("message", ""), body)
            s, body = post(CA, "employees/photo/reset/", {"employee_id": a.id})
            check("photo reset: employee cannot", s == 403, s)
            s, body = post(CH, "employees/photo/reset/", {"employee_id": a.id})
            a.refresh_from_db()
            check("photo reset by HR: cleared, employee told", s == 200 and not a.profile_photo
                  and a.photo_self_set_at is None and Notification.objects.filter(
                      recipient=a.user, event_code="EMPLOYEE_PHOTO_RESET").exists(), body)
            s, body = post(CA, "employees/my-photo/set/", {"photo": img("again.jpg")}, fmt="multipart")
            check("photo: allowed once again after reset", s == 200, body)
            Employee.objects.filter(id=b.id).update(photo_self_set_at=timezone.now())
            s, body = post(CB, "employees/my-photo/set/", {"photo": img()}, fmt="multipart")
            check("photo: one-time use already spent -> refused", s == 400 and "one-time" in body.get("message", ""),
                  body)
            Employee.objects.filter(id=b.id).update(photo_self_set_at=None)

        # ================= self-edit lock
        s, body = post(CA, "accounts/my-profile/update/", {"first_name": "Changed"})
        check("employee cannot change own name directly", s == 400 and "first_name" in body.get("errors", {}), body)
        s, body = post(CA, "accounts/my-profile/update/", {"first_name": a.user.first_name, "email": a.user.email.upper()})
        check("same values still accepted", s == 200, body)
        s, body = post(CO, "accounts/my-profile/update/", {"first_name": "Boss"})
        check("owner (no employee profile) still edits directly", s == 200, body)

        # ================= correction requests
        s, body = post(CA, "employees/change-requests/fields/")
        f = {x["field"]: x for x in body.get("data", [])}
        check("fields: list with current values + needs_proof", s == 200 and f["first_name"]["current"] == "A"
              and f["pan_number"]["needs_proof"] is True and f["address"]["needs_proof"] is False, body)
        s, body = post(CA, "employees/change-requests/create/",
                       {"changes": {"pan_number": "bad", "salary": "1"}, "reason": "typo"})
        check("create: per-field errors", s == 400 and {"pan_number", "salary"} <= set(body.get("errors", {})), body)
        s, body = post(CA, "employees/change-requests/create/", {"changes": {"pan_number": "ABCDE1234F"}, "reason": "x"})
        check("create: proof required for PAN", s == 400 and "proof" in body.get("errors", {}), body)
        s, body = post(CA, "employees/change-requests/create/", {"changes": {"address": "x"}})
        check("create: reason required", s == 400 and "reason" in body.get("errors", {}), body)
        s, body = post(CA, "employees/change-requests/create/", {"changes": {"last_name": "T"}, "reason": "x"})
        check("create: nothing differs -> 400", s == 400, body)
        s, body = post(CA, "employees/change-requests/create/",
                       {"changes": '{"pan_number": "abcde1234f", "bank_ifsc": "sbin0001234", "address": "12 MG Road"}',
                        "reason": "Wrong at joining", "proof": img("pan.jpg")}, fmt="multipart")
        r1 = body.get("data") or {}
        ch = {c["field"]: c for c in r1.get("changes", [])}
        check("create (multipart): normalised values, proof stored", s == 201 and ch.get("pan_number", {}).get("new")
              == "ABCDE1234F" and ch.get("bank_ifsc", {}).get("new") == "SBIN0001234"
              and r1.get("proof") == "employees/change_proofs/pan.jpg", body)
        check("create: HR told", Notification.objects.filter(recipient=hr.user,
                                                            event_code="PROFILE_CHANGE_REQUESTED").exists())
        s, body = post(CA, "employees/change-requests/create/", {"changes": {"address": "Other"}, "reason": "x"})
        check("create: field already in an open request refused", s == 400 and "address" in body.get("errors", {}), body)
        s, body = post(CA, "employees/change-requests/fields/")
        check("fields: pending flag", {x["field"]: x["pending"] for x in body["data"]}["address"] is True)
        s, body = post(CM, "employees/change-requests/review/", {"request_id": r1["id"], "approve": True})
        check("review: department manager (no right) refused", s == 403, (s, body))
        s, body = post(CH, "employees/change-requests/list/", {"status": "PENDING"})
        check("list for HR", s == 200 and r1["id"] in [x["id"] for x in body["data"]], body)
        s, body = post(CH, "approvals/team/pending/")
        data = body.get("data")
        items = data.get("items", []) if isinstance(data, dict) else (data or [])
        check("team inbox shows the request", s == 200 and any(
            isinstance(x, dict) and x.get("module") == "PROFILE_CHANGE" for x in items), body)
        s, body = post(CH, "employees/change-requests/review/", {"request_id": r1["id"], "approve": True})
        a.refresh_from_db()
        check("approve (1 level): applied to the employee", s == 200 and body["data"]["status"] == "APPROVED"
              and a.pan_number == "ABCDE1234F" and a.bank_ifsc == "SBIN0001234" and a.address == "12 MG Road"
              and body["data"]["applied_at"], body)
        check("approve: employee told", Notification.objects.filter(recipient=a.user,
                                                                   event_code="PROFILE_CHANGE_APPROVED").exists())

        # login fields + 2 levels
        ApprovalWorkflow.objects.update_or_create(organization=org, module="PROFILE_CHANGE",
                                                  defaults={"levels": 2, "owner_override": False})
        new_mail = f"new_{tag}@x.test"
        s, body = post(CA, "employees/change-requests/create/",
                       {"changes": '{"email": "%s", "first_name": "Asha", "mobile": "9876501234"}' % new_mail,
                        "reason": "Name spelling", "proof": img("id.jpg")}, fmt="multipart")
        r2 = body.get("data") or {}
        check("create: login email / name / mobile", s == 201 and len(r2.get("changes", [])) == 3, body)
        s, body = post(CH, "employees/change-requests/review/", {"request_id": r2["id"], "approve": True})
        check("2 levels: stage 1 by HR, waiting", s == 200 and "stage 1" in body.get("message", "")
              and body["data"]["status"] == "PENDING", body)
        s, body = post(CH, "employees/change-requests/review/", {"request_id": r2["id"], "approve": True})
        check("2 levels: same person cannot give final", s == 403, body)
        User.objects.filter(id=b.user_id).update(email=new_mail)
        s, body = post(CH2, "employees/change-requests/review/", {"request_id": r2["id"], "approve": True})
        check("final: email taken meanwhile -> refused, nothing applied", s == 400 and "email" in body.get("errors", {})
              and ProfileChangeRequest.objects.get(id=r2["id"]).status == "PENDING", body)
        User.objects.filter(id=b.user_id).update(email=f"b_{tag}@x.test")
        s, body = post(CH2, "employees/change-requests/review/", {"request_id": r2["id"], "approve": True})
        a.refresh_from_db()
        a.user.refresh_from_db()
        check("final approval applies to employee + login", s == 200 and a.first_name == "Asha"
              and a.user.first_name == "Asha" and a.user.email == new_mail and a.user.mobile == "9876501234"
              and a.mobile == "9876501234", (s, body))

        # reject / cancel / own
        ApprovalWorkflow.objects.filter(organization=org, module="PROFILE_CHANGE").update(levels=1)
        s, body = post(CB, "employees/change-requests/create/", {"changes": {"gender": "female"}, "reason": "x"})
        r3 = body.get("data") or {}
        s, body = post(CH, "employees/change-requests/review/", {"request_id": r3["id"], "approve": False,
                                                                 "review_note": "Bring proof"})
        b.refresh_from_db()
        check("reject: nothing applied", s == 200 and body["data"]["status"] == "REJECTED" and b.gender != "FEMALE", body)
        s, body = post(CB, "employees/change-requests/create/", {"changes": {"gender": "female"}, "reason": "x"})
        r4 = body.get("data") or {}
        s, body = post(CB, "employees/change-requests/cancel/", {"request_id": r4["id"]})
        check("cancel pending", s == 200 and body["data"]["status"] == "CANCELLED", body)
        s, body = post(CH, "employees/change-requests/create/", {"changes": {"address": "HR home"}, "reason": "x"})
        r5 = body.get("data") or {}
        s, body = post(CH, "employees/change-requests/review/", {"request_id": r5["id"], "approve": True})
        check("HR cannot review own request", s == 403, body)
        s, body = post(CA, "employees/change-requests/my/")
        check("my list", s == 200 and {r1["id"], r2["id"]} <= {x["id"] for x in body["data"]}, body)

        # ================= documents
        s, body = post(CA, "employees/document/types/")
        check("document types shared with applicants", s == 200 and "ID_PROOF" in [x["code"] for x in body["data"]])
        with mock.patch("app.employees.views.upload_to_s3", return_value="employees/documents/p.pdf"):
            s, body = post(CH, "employees/document/upload/", {"employee_id": a.id, "file": img("p.pdf"),
                                                             "document_type": "BAD"}, fmt="multipart")
            check("upload: bad type refused", s == 400 and "document_type" in body.get("errors", {}), body)
            exp = timezone.localdate() + timedelta(days=10)
            s, body = post(CH, "employees/document/upload/", {"employee_id": a.id, "file": img("passport.pdf"),
                                                             "document_type": "ID_PROOF", "expiry_date": str(exp),
                                                             "requires_acknowledgement": "false"}, fmt="multipart")
        d1 = body.get("data") or {}
        check("upload: type + expiry saved", s == 201 and d1.get("document_type") == "ID_PROOF"
              and str(d1.get("expiry_date")) == str(exp), body)
        s, body = post(CH, "employees/document/update/", {"document_id": d1["id"], "requires_acknowledgement": True,
                                                         "title": "Passport"})
        check("update: needs acknowledgement, employee told", s == 200 and body["data"]["requires_acknowledgement"]
              and Notification.objects.filter(recipient=a.user, event_code="DOCUMENT_ACK_REQUIRED").exists(), body)
        s, body = post(CA, "employees/my-documents/")
        check("my documents: 1 to acknowledge", s == 200 and body["data"]["to_acknowledge"] == 1, body)
        s, body = post(CB, "employees/my-documents/acknowledge/", {"document_id": d1["id"]})
        check("other employee cannot acknowledge", s == 404, s)
        s, body = post(CA, "employees/my-documents/acknowledge/", {"document_id": d1["id"]})
        check("acknowledge", s == 200 and body["data"]["acknowledged_at"], body)
        s, body = post(CH, "employees/document/expiring/", {"within_days": 30})
        check("expiring list (days_left 10)", s == 200 and any(x["id"] == d1["id"] and x["days_left"] == 10
                                                              for x in body["data"]), body)
        s, body = post(CA, "employees/document/expiring/", {})
        check("expiring list: employee refused", s == 403, s)
        n1 = send_expiry_reminders(days=30)
        n2 = send_expiry_reminders(days=30)
        check("reminders sent once per expiry date", n1 >= 1 and n2 == 0 and Notification.objects.filter(
            recipient=a.user, event_code="DOCUMENT_EXPIRING").exists(), (n1, n2))
        s, body = post(CH, "employees/document/update/", {"document_id": d1["id"], "expiry_date": str(exp + timedelta(days=5))})
        check("new expiry date -> reminded again", s == 200 and send_expiry_reminders(days=30) == 1)
        s, body = post(CH, "employees/my-profile/")
        docs = (body.get("data") or {}).get("documents")
        check("my-profile documents carry the new keys", isinstance(docs, list))

        # ================= conversion keeps the type
        from app.recruitment.models import ApplicantDocument
        check("applicant + employee share one type list",
              ApplicantDocument.TYPE_CHOICES is EmployeeDocument._meta.get_field("document_type").choices
              or list(ApplicantDocument.TYPE_CHOICES) == list(EmployeeDocument._meta.get_field("document_type").choices))
        import inspect
        from app.recruitment import services as rs
        check("conversion copies document_type", "document_type=doc.document_type" in inspect.getsource(rs))
    finally:
        for p in s3:
            p.stop()
        oc.stop()


try:
    with transaction.atomic():
        run()
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 45: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
