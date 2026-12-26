"""
Batch 52: what every company gets.

ensure_company_settings(org)      every per-company settings record, with its normal defaults. Never changes an
                                  existing record. Without the attendance record a company had no auto-absent and
                                  no punch reminders (those jobs only loop over companies that have one).
add_starter_data(org, user)       starter lists, each ONLY when that list is still empty:
                                  shift "General" 09:00-18:00 + Sunday weekly off; leave types Casual 12 / Sick 6 /
                                  Earned 15; helpdesk, asset and work log categories; salary structures "Standard"
                                  (Basic 50% of gross / HRA 40% of Basic / Special = balance) and "Consolidated"
                                  (one part = gross, no PF).
apply_company_defaults(org, user, starter_data, apply)
                                  both together; apply=False = preview (done inside a rolled-back savepoint, so the
                                  preview lists exactly what would be added).
New companies get settings + starter data automatically (organization/create/).
"""
import logging
from datetime import date
from decimal import Decimal

from django.db import transaction

logger = logging.getLogger(__name__)
D = Decimal
WEEKLY_OFF_FROM = date(2020, 1, 1)


# ---------------------------------------------------------------- settings records
def _settings_makers():
    """[(label, model, maker(org))] — the same helpers the settings screens use when first opened."""
    from app.approvals.models import ReportingManagerSettings
    from app.attendance.models import AttendanceSettings
    from app.attendance.services import get_attendance_settings
    from app.disbursements.models import DirectPaySettings
    from app.disbursements.services import ensure_direct_pay_settings
    from app.engagement.models import EngagementSettings
    from app.engagement.services import get_settings as engagement_settings
    from app.exits.models import ExitSettings
    from app.exits.services import get_settings as exit_settings
    from app.gatepass.models import GatePassSettings
    from app.gatepass.services import get_settings as gatepass_settings
    from app.payroll.models import CompanyStatutorySettings, PayrollAccountingSettings, PayrollSettings
    from app.payroll.services.accounting import get_settings as accounting_settings
    from app.performance.models import PerformanceSettings
    from app.performance.services import get_settings as performance_settings
    from app.recruitment.models import ReferralSettings
    from app.recruitment.referrals import get_settings as referral_settings
    from app.tax.engine import get_settings as tax_settings
    from app.tax.models import TaxSettings
    from app.worklog.models import WorkLogSettings
    from app.worklog.services import get_settings as worklog_settings
    from common.permissions import reporting_manager_settings
    from app.payments.models import PaymentReminderSettings
    from app.payments.plans import reminder_settings as payment_reminder_settings

    return [
        ("Attendance settings", AttendanceSettings, get_attendance_settings),
        ("Payroll settings", PayrollSettings, lambda o: PayrollSettings.objects.get_or_create(organization=o)),
        ("Statutory settings (PF / ESI / PT / LWF off)", CompanyStatutorySettings,
         lambda o: CompanyStatutorySettings.objects.get_or_create(organization=o)),
        ("Payroll accounting settings", PayrollAccountingSettings, accounting_settings),
        ("Tax settings", TaxSettings, tax_settings),
        ("Gate pass settings", GatePassSettings, gatepass_settings),
        ("Exit settings", ExitSettings, exit_settings),
        ("Work log settings", WorkLogSettings, worklog_settings),
        ("Reporting manager settings", ReportingManagerSettings, reporting_manager_settings),
        ("Performance settings", PerformanceSettings, performance_settings),
        ("Engagement settings", EngagementSettings, engagement_settings),
        ("Referral settings", ReferralSettings, referral_settings),
        ("Direct pay settings", DirectPaySettings, ensure_direct_pay_settings),
        ("Payment reminder settings", PaymentReminderSettings, payment_reminder_settings),   # batch 64
    ]


def ensure_company_settings(organization):
    """Create the missing settings records. Returns the labels created."""
    added = []
    for label, model, maker in _settings_makers():
        if not model.objects.filter(organization=organization).exists():
            maker(organization)
            added.append(label)
    return added


# ---------------------------------------------------------------- starter data
LEAVE_TYPES = [
    {"name": "Casual Leave", "code": "CL", "annual_allocation": D("12"), "prorate_for_joiners": True},
    {"name": "Sick Leave", "code": "SL", "annual_allocation": D("6"), "prorate_for_joiners": True},
    {"name": "Earned Leave", "code": "EL", "annual_allocation": D("15"), "prorate_for_joiners": True,
     "carry_forward_enabled": True, "max_carry_forward_days": D("30")},
]
TICKET_CATEGORIES = ["IT", "HR", "Payroll", "Admin"]
ASSET_CATEGORIES = ["Laptop", "Mobile", "ID card", "Other"]
WORK_CATEGORIES = [("DEV", "Development"), ("MEET", "Meeting"), ("SUP", "Support"), ("OTHER", "Other")]


def _starter_shift(org, user):
    from app.attendance.models import Shift
    from app.calendar_app.models import WeeklyOffRule
    if Shift.objects.filter(organization=org).exists():
        return None
    from datetime import time
    shift = Shift.objects.create(organization=org, name="General", start_time=time(9, 0), end_time=time(18, 0),
                                 created_by=user)
    WeeklyOffRule.objects.create(shift=shift, day_of_week=6, week_of_month=None, effective_from=WEEKLY_OFF_FROM,
                                 created_by=user)
    return "Shift General 09:00-18:00, Sunday off"


def _starter_leave(org, user):
    from app.leave.comp_off import COMP_OFF_CODE
    from app.leave.models import LeaveType
    if LeaveType.objects.filter(organization=org).exclude(code=COMP_OFF_CODE).exists():
        return None
    fields = {f.name for f in LeaveType._meta.get_fields()}
    for spec in LEAVE_TYPES:
        LeaveType.objects.create(organization=org, **{k: v for k, v in spec.items() if k in fields})
    return "Leave types Casual 12, Sick 6, Earned 15"


def _starter_named(model, names, label, org, user):
    if model.objects.filter(organization=org).exists():
        return None
    for n in names:
        model.objects.create(organization=org, name=n, created_by=user)
    return f"{label}: {', '.join(names)}"


def _starter_work(org, user):
    from app.worklog.models import WorkCategory
    if WorkCategory.objects.filter(organization=org).exists():
        return None
    for code, name in WORK_CATEGORIES:
        WorkCategory.objects.create(organization=org, code=code, name=name, created_by=user)
    return "Work log categories: " + ", ".join(n for _c, n in WORK_CATEGORIES)


def _component(org, user, code, **values):
    from app.payroll.models import SalaryComponent
    comp = SalaryComponent.objects.filter(organization=org, code=code).first()
    if comp is None:
        comp = SalaryComponent.objects.create(organization=org, code=code, created_by=user, updated_by=user, **values)
    return comp


def _starter_structures(org, user):
    from app.payroll.models import SalaryStructure, SalaryStructureComponent
    if SalaryStructure.objects.filter(organization=org).exists():
        return None
    basic = _component(org, user, "BASIC", name="Basic", component_type="EARNING", calculation_type="PERCENTAGE",
                       component_role="BASIC", is_pf_eligible=True, is_esi_eligible=True, display_order=1)
    hra = _component(org, user, "HRA", name="House Rent Allowance", component_type="EARNING",
                     calculation_type="PERCENTAGE", component_role="HRA", percentage_of_component=basic,
                     is_esi_eligible=True, display_order=2)
    special = _component(org, user, "SPECIAL", name="Special Allowance", component_type="EARNING",
                         calculation_type="FIXED", component_role="ALLOWANCE", is_esi_eligible=True,
                         display_order=3)
    consol = _component(org, user, "CONSOL", name="Consolidated Pay", component_type="EARNING",
                        calculation_type="FIXED", component_role="ALLOWANCE", is_esi_eligible=True,
                        display_order=4)
    std = SalaryStructure.objects.create(organization=org, name="Standard", code="STD", created_by=user,
                                         updated_by=user,
                                         description="Basic 50% of gross, HRA 40% of Basic, Special allowance = "
                                                     "balance. Enter the monthly gross or annual CTC per employee.")
    SalaryStructureComponent.objects.create(salary_structure=std, salary_component=basic, percentage=D("50"))
    SalaryStructureComponent.objects.create(salary_structure=std, salary_component=hra, percentage=D("40"))
    SalaryStructureComponent.objects.create(salary_structure=std, salary_component=special, amount=D("0"),
                                            is_balancing=True)
    con = SalaryStructure.objects.create(organization=org, name="Consolidated", code="CONSOL", created_by=user,
                                         updated_by=user, apply_pf=False,
                                         description="One part = the whole gross, no PF (interns, trainees, "
                                                     "consultants, contract staff).")
    SalaryStructureComponent.objects.create(salary_structure=con, salary_component=consol, amount=D("0"),
                                            is_balancing=True)
    return "Salary structures Standard (Basic 50% / HRA 40% of Basic / Special) and Consolidated"


def add_starter_data(organization, user=None):
    from app.assets.models import AssetCategory
    from app.helpdesk.models import TicketCategory
    steps = [
        lambda: _starter_shift(organization, user),
        lambda: _starter_leave(organization, user),
        lambda: _starter_named(TicketCategory, TICKET_CATEGORIES, "Helpdesk categories", organization, user),
        lambda: _starter_named(AssetCategory, ASSET_CATEGORIES, "Asset categories", organization, user),
        lambda: _starter_work(organization, user),
        lambda: _starter_structures(organization, user),
    ]
    return [r for r in (s() for s in steps) if r]


# ---------------------------------------------------------------- together
def apply_company_defaults(organization, user=None, starter_data=False, apply=True):
    """{"settings": [...], "starter_data": [...] | None, "applied": bool}. apply=False changes nothing."""
    with transaction.atomic():
        settings_added = ensure_company_settings(organization)
        from app.clients.services import ensure_self_client      # batch 64
        if ensure_self_client(organization, user)[1]:
            settings_added.append("Self client")
        starter = add_starter_data(organization, user) if starter_data else None
        if not apply:
            transaction.set_rollback(True)
    return {"settings": settings_added, "starter_data": starter, "applied": bool(apply)}


def defaults_for_new_company(organization, user=None, start_trial=True):
    """Called by organization/create/. A failure here never stops the company from being created."""
    result = None
    try:
        with transaction.atomic():
            result = apply_company_defaults(organization, user, starter_data=True, apply=True)
    except Exception:
        logger.exception("Company defaults failed for organization %s", organization.pk)
    # Batch 54: a trial of the default plan (when plans are set up and trials are on)
    try:
        from django.apps import apps as _apps
        if start_trial and _apps.is_installed("app.subscriptions"):
            from app.subscriptions.services import start_trial_for_new_company
            with transaction.atomic():
                start_trial_for_new_company(organization, user)
    except Exception:
        logger.exception("Trial start failed for organization %s", organization.pk)
    return result
