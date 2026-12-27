"""
Batch 65: make sample payslip PDFs from real payroll runs (all changes rolled back). Not for live.

    python manage.py shell -c "exec(open('scripts/payslip_samples.py', encoding='utf-8').read())"

Writes <system temp>/payslip_samples/<case>.pdf (outside the project; the path is printed). Also used by test_batch65 (SAMPLES_ONLY
unset there: it imports make_cases).
"""
import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

P_START, P_END = date(2026, 11, 1), date(2026, 11, 30)
PNG_LOGO = "iVBORw0KGgoAAAANSUhEUgAAAKAAAACgCAIAAAAErfB6AAADQUlEQVR4Xu3czW0bQRAF4aXhPBSGAcXgHHR2RE7ESTgrwyBACBJA6K+7X9dWnXXgzDc9XNGmLg+PT4dx+8Zdmv1PYHgCwxMYnsDwBIYnMDyB4QkMT2B4AsMTGJ7A8ASGJzA8geEJDE9geALDExiewPAEhicwPIHhCQxPYHgCwxMYnsDwvoPX9/fP77ev7sfPX2//4UVdSF8ffZfo/TDeBOAvdH3ddunFwKWuGOmVwM20z1s30MuAB2mXMq8BDqFdx7wAOJB2EXP6Bx3huseR/gpzJzif9kWZz1+hE7xON3aUE4E36l4LfOVZV3TgBn2snOs6aIIxulGjnAJM0o26riOAebo5xvPAVN0Q42Fgtm6C8TCwVTcJfIbxHR/iMeDz6M4azwCfTXfQeAbY2hoAPuf4Tg1xN/CZdUeMgf/x/ZMf9MOOYOsEw/buw3XuQyuw9dcH3Hls82vbjT5gG6kJuO3ALqpnT5qAbaoO4J6jurGGnekAtsEEhlcO3HALra56f8qBbTaB4dUCV98/jEp3qRbYxhMYnsDwBIZXCFz67ACrbq8KgS0hgeEJDE9geALDExiewPAEhicwPIHhCQxPYHgCwxMYXiHwJ7+Ifarq9qoQ2BISGJ7A8ASGVwtc9+xAqnSXaoFtPIHhlQOX3j+AqvenHNhmExheB3D1LbS3hp3pALbBmoAbjuq6evakCdim6gPuObBbatuNPmAbqRW47diG17kPwD/pX/dl6o21TvBxtB7ezDrH9zjagU9u3Kw7A2yddV/R1/oPckIjq54BPqHxiO7wFT215v4GVzo2wdbTMPDg0W5rdo3DwPg341nd4ffgW+O7UFTCuuYnmPqLU4JuygTzjEN0j+O4PDw+FV1QH271vxbk0F5LuaKfl7ZHby/wlScCL320DtQNvaKft+K6zqTNvaJ3XdfJugsm+FbgKIfTXkt8ir5TCPMK2pXA1waZF9EuBh5hXke7Hrjn7Xmp661l78H3+8Kre7srE/hF7/LGiL4INcH2utCPKu2rEhiewPAEhicwPIHhCQxPYHgCwxMYnsDwBIYnMDyB4QkMT2B4AsMTGJ7A8ASGJzA8geEJDE9geALDExiewPAEhvcPgGjFp2m7PdQAAAAASUVORK5CYII="


class _Rollback(Exception):
    pass


def make_cases(write_dir=None):
    """Builds 6 cases inside the caller's transaction. Returns {case: (record, pdf_bytes)}."""
    import base64

    from django.core.files.base import ContentFile

    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.attendance.models import AttendanceRecord, AttendanceSettings, EmployeeShiftAssignment, Shift
    from app.calendar_app.models import WeeklyOffRule
    from app.employees.models import Employee
    from app.payroll.models import (CompanyStatutorySettings, EmployeeSalaryAssignment, PayrollRun,
                                    PayrollSettings, SalaryComponent, SalaryStructure, SalaryStructureComponent,
                                    StatutoryRateConfig)
    from app.payroll.services.computation import compute_payslip_data
    from app.payroll.services.payslip import generate_payslip_pdf
    from app.payroll.services.processing import _persist_payroll_record

    from unittest import mock
    import app.payroll.services.payslip_view as pv
    LOGO_ORGS = set()
    real_logo = pv.load_organization_logo

    def fake_logo(org, as_base64=False):
        return (PNG_LOGO, "logo.png", "image/png") if org.id in LOGO_ORGS else (None, None, None)

    patcher = mock.patch.object(pv, "load_organization_logo", side_effect=fake_logo)
    patcher.start()
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 10000:04d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    out, n = {}, [0]

    def aware(d, hh, mm=0):
        return timezone.make_aware(datetime.combine(d, time(hh, mm)))

    def company(name, logo, full):
        n[0] += 1
        owner = User.objects.create(username=f"ps_{tag}_{n[0]}", email=f"ps_{tag}_{n[0]}@x.test",
                                    mobile=f"6{dg}{n[0]:05d}"[:10], role=role)
        if Organization.objects.filter(organization_name=name).exists():      # names are unique: real DBs
            name = f"{name} (sample {tag}{n[0]})"
        org = Organization.objects.create(organization_name=name, owner=owner, address_line_1="Office 4, Baner",
                                          city="Pune", pincode="411045", gst_number="27ABCDE1234F1Z5")
        OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
        seed_organization_defaults(org)
        if logo:
            LOGO_ORGS.add(org.id)
        AttendanceSettings.objects.update_or_create(organization=org, defaults={"auto_mark_absent": False})
        ps, _ = PayrollSettings.objects.update_or_create(organization=org, defaults={
            "cycle_start_day": 1, "payslip_mode": "FULL" if full else "SIMPLE", "salary_basis": "CALENDAR_DAYS",
            "overtime_enabled": True, "overtime_rate_multiplier": D("1.00"), "standard_work_hours_per_day": D("8")})
        if full:
            CompanyStatutorySettings.objects.update_or_create(organization=org, defaults={
                "is_pf_applicable": True, "is_esi_applicable": False, "pf_contribution_type": "COMPANY_SPECIFIC"})
            for code, rate in (("PF_EMPLOYEE", "12"), ("PF_EMPLOYER", "12"), ("EPS", "8.33"), ("EDLI", "0.5")):
                StatutoryRateConfig.objects.create(organization=org, component_code=code, rate_percentage=D(rate),
                                                   wage_ceiling=D("15000"), calculation_base="PF_ELIGIBLE",
                                                   effective_from=date(2014, 1, 1))
        shift = Shift.objects.create(organization=org, name=f"Day {tag}{n[0]}", start_time=time(9), end_time=time(18))
        WeeklyOffRule.objects.create(shift=shift, day_of_week=6, effective_from=date(2020, 1, 1))
        return org, ps, shift

    def person(org, shift, first, last, parts, joined=date(2024, 3, 1), **kw):
        n[0] += 1
        e = Employee.objects.create(organization=org, first_name=first, last_name=last, employee_code=f"EMP{n[0]:04d}",
                                    employment_status="ACTIVE", joining_date=joined, designation=kw.pop("des", None),
                                    department=kw.pop("dept", None), mobile=f"7{dg}{n[0]:05d}"[:10], **kw)
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=shift, effective_from=joined)
        st = SalaryStructure.objects.create(organization=org, name=f"S{tag}{n[0]}", code=f"S{tag}{n[0]}")
        for code, amt, prole, pf in parts:
            comp = SalaryComponent.objects.filter(organization=org, code=code).first() or SalaryComponent.objects.create(
                organization=org, name={"BASIC": "Basic", "HRA": "HRA", "SPECIAL": "Special allowance"}.get(code, code),
                code=code, component_type="EARNING", calculation_type="FIXED", component_role=prole,
                is_pf_eligible=pf)
            SalaryStructureComponent.objects.create(salary_structure=st, salary_component=comp, amount=D(amt))
        EmployeeSalaryAssignment.objects.create(organization=org, employee=e, salary_structure=st, effective_from=joined)
        return e

    def month(org, e, late=None, ot=None, absent=(), half=(), start=None):
        work = [P_START + timedelta(days=i) for i in range(30) if (P_START + timedelta(days=i)).weekday() != 6]
        for i, day in enumerate(work):
            if start and day < start:
                continue
            st = "ABSENT" if i in absent else "HALF_DAY" if i in half else "PRESENT"
            AttendanceRecord.objects.create(
                organization=org, employee=e, work_date=day, status=st,
                check_in=None if st == "ABSENT" else aware(day, 9), check_out=None if st == "ABSENT" else aware(day, 18),
                late_minutes=(late or {}).get(i, 0), overtime_minutes=(ot or {}).get(i, 0), entry_source="PUNCH")

    def slip(case, org, e):
        run = PayrollRun.objects.filter(organization=org, period_start=P_START).first() or PayrollRun.objects.create(
            organization=org, period_start=P_START, period_end=P_END, status="FINALIZED")
        rec = _persist_payroll_record(run, e, compute_payslip_data(e, org, P_START, P_END))
        pdf = generate_payslip_pdf(rec)
        out[case] = (rec, pdf)
        if write_dir:
            os.makedirs(write_dir, exist_ok=True)
            with open(os.path.join(write_dir, f"{case}.pdf"), "wb") as f:
                f.write(pdf)

    full3 = [("BASIC", 25000, "BASIC", True), ("HRA", 10000, "HRA", False), ("SPECIAL", 8500, "ALLOWANCE", False)]
    # 1 FULL, PF, logo, overtime paid
    org, ps, sh = company("Quivonex Solutions Pvt. Ltd.", True, True)
    e = person(org, sh, "Ravi", "Tiwari", full3, des="Software Developer", dept="Engineering", pan_number="ABCPT1234K",
               pf_uan="100200300400", bank_name="HDFC Bank", bank_account_number="50100123456789")
    month(org, e, ot={2: 120, 9: 150, 15: 120})
    slip("1_full_pf_logo_overtime", org, e)
    # 2 FULL, per-minute late, overtime offset (whole period)
    ps.late_penalty_mode, ps.overtime_covers_late, ps.late_ot_basis = "PER_MINUTE", True, "PERIOD"
    ps.save()
    e = person(org, sh, "Priya", "Shah", full3, des="HR Executive", dept="HR", pan_number="BCDPS5678L",
               pf_uan="100200300511", bank_name="ICICI", bank_account_number="000401554410")
    month(org, e, late={1: 30, 4: 45, 8: 60}, ot={6: 60, 12: 30})
    slip("2_full_late_per_minute_offset", org, e)
    # 3 FULL, no logo, late-day rule half day, absences
    org3, ps3, sh3 = company("Nova Corporation", False, True)
    ps3.late_penalty_mode, ps3.late_free_count, ps3.late_penalty = "COUNT_RULE", 3, "HALF_DAY"
    ps3.save()
    e = person(org3, sh3, "Amit", "Kale", full3, des="Support Engineer", dept="Support", pan_number="CDEPK9012M",
               pf_uan="100200300622", bank_name="SBI", bank_account_number="30021201203")
    month(org3, e, late={i: 20 for i in (1, 3, 5, 7, 9, 11, 13, 15)}, absent=(17,), half=(19,))
    slip("3_full_no_logo_late_rule_absent", org3, e)
    # 4 SIMPLE, PF off, LOP + late + overtime
    org4, ps4, sh4 = company("ABC Cooperation", True, False)
    ps4.late_penalty_mode = "PER_MINUTE"
    ps4.save()
    e = person(org4, sh4, "Sneha", "Patil", [("BASIC", 30000, "BASIC", False)], des="Designer", dept="Design",
               pan_number="DEFPP3456N", bank_name="Axis", bank_account_number="917010047781")
    month(org4, e, late={2: 25, 6: 40}, ot={10: 180}, absent=(14,))
    slip("4_simple_lop_late_overtime", org4, e)
    # 5 SIMPLE, clean month, no PAN / bank
    ps4.late_penalty_mode = "NONE"
    ps4.save()
    e = person(org4, sh4, "Rahul", "More", [("BASIC", 18000, "BASIC", False)], des="Office Assistant", dept="Admin")
    month(org4, e)
    slip("5_simple_clean_month", org4, e)
    # 6 FULL, joined mid-month
    e = person(org, sh, "Neha", "Joshi", full3, joined=date(2026, 11, 12), des="QA Engineer", dept="Engineering",
               pan_number="EFGPJ7890P", pf_uan="100200300733", bank_name="Kotak", bank_account_number="7712003390")
    month(org, e, start=date(2026, 11, 12))
    slip("6_full_joined_mid_month", org, e)
    if write_dir:                                    # annual statements for two of them (FULL and SIMPLE)
        from app.payroll.services import salary_statement as ss
        for case in ("1_full_pf_logo_overtime", "4_simple_lop_late_overtime"):
            rec = out[case][0]
            data = ss.build(rec.organization, rec.employee, 2026)
            with open(os.path.join(write_dir, f"statement_{case}.pdf"), "wb") as f:
                f.write(ss.pdf(rec.organization, rec.employee, data))
    patcher.stop()
    return out


if os.environ.get("PAYSLIP_SAMPLES", "1") == "1" and __name__ in ("__main__", "builtins", "django.core.management.commands.shell"):
    try:
        with transaction.atomic():
            import tempfile
            folder = os.path.join(tempfile.gettempdir(), "payslip_samples")
            res = make_cases(write_dir=folder)
            for k, (rec, pdf) in res.items():
                print(f"{k}: net {rec.net}  ({len(pdf)} bytes)")
            raise _Rollback
    except _Rollback:
        print(f"Samples written to {folder} (database changes rolled back).")
        