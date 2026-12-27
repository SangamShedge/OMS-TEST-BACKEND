"""
Batch 54: module catalogue. A module is a group of URL prefixes (first path parts).
Core (company, employees, roles, calendar, approvals, announcements, notifications, reports of core data,
help & support, imports, audit, plan page) is never switched off.
"""

# (code, label, url prefixes)
MODULES = [
    ("attendance", "Attendance & shifts", ["attendance", "reports/attendance"]),
    ("leave", "Leave", ["leave", "reports/leave"]),
    ("payroll", "Payroll (pay runs, payslips, PF / ESI / PT)", ["payroll", "reports/payroll"]),
    ("payroll_extras", "Payroll extras (income tax declarations, loans, bonus, arrears, one-time pay, "
                       "accounting export, direct pay)",
     ["tax", "loans", "bonus", "disbursements", "payroll/arrears", "payroll/adjustments", "payroll/accounting"]),
    ("expenses", "Expenses & reimbursements", ["expenses", "reports/expenses"]),
    ("assets", "Assets", ["assets", "reports/assets"]),
    ("helpdesk", "Helpdesk", ["helpdesk", "reports/helpdesk"]),
    ("gatepass", "Gate pass", ["gatepass", "reports/gatepass"]),
    ("visitors", "Visitors", ["visitors", "reports/visitors"]),
    ("worklog", "Work diary", ["worklog", "reports/worklog"]),
    ("recruitment", "Recruitment & onboarding", ["recruitment", "reports/recruitment"]),
    ("performance", "Performance", ["performance"]),
    ("engagement", "Engagement (surveys, recognition)", ["engagement"]),
    ("exits", "Exits & settlement", ["exits"]),
    ("projects", "Projects, clients, vendors & payments",
     ["projects", "clients", "vendors", "payments", "communications/project-chat", "reports/projects",
      "reports/receivables"]),
    ("social_media", "Social media", ["social_media"]),
]
MODULE_CODES = [m[0] for m in MODULES]
LABELS = {m[0]: m[1] for m in MODULES}
_PREFIXES = sorted(((p, m[0]) for m in MODULES for p in m[2]), key=lambda x: -len(x[0]))

CORE_AREAS = ("Company, branches, departments, designations, employees, roles and access, holidays and "
              "calendar, approvals, announcements and notifications, imports, audit, help & support")

# Default plans (seeded by platform setup; the super admin can change everything).
DEFAULT_PLANS = [
    {"code": "BASIC", "name": "Basic", "sort_order": 1, "employee_limit": 25, "storage_quota_mb": 2048,
     "description": "Attendance, leave and payroll with PF / ESI / PT.",
     "modules": ["attendance", "leave", "payroll"]},
    {"code": "STANDARD", "name": "Standard", "sort_order": 2, "employee_limit": 100, "storage_quota_mb": 10240,
     "description": "Basic + payroll extras, expenses, assets, helpdesk, gate pass and visitors.",
     "modules": ["attendance", "leave", "payroll", "payroll_extras", "expenses", "assets", "helpdesk",
                 "gatepass", "visitors"]},
    {"code": "PRO", "name": "Pro", "sort_order": 3, "employee_limit": None, "storage_quota_mb": 51200,
     "description": "Everything.", "modules": list(MODULE_CODES)},
]
DEFAULT_TRIAL_PLAN = "PRO"

# Always usable, also when the company is read-only (expired).
ALWAYS_OPEN = ("accounts", "subscriptions", "support", "location_master", "storage", "audit",
               "communications/notifications", "communications/device-token", "attendance/punch",
               "attendance/kiosk", "api", "admin")
# Last path part words that only read (allowed when read-only).
READ_WORDS = {
    "list", "detail", "details", "my", "overview", "summary", "download", "pdf", "export", "report", "reports",
    "history", "worksheet", "statement", "results", "dashboard", "calendar", "balance", "balances", "count",
    "unread", "search", "colleagues", "options", "types", "template", "effective", "status", "preview",
    "journal", "variance", "profile", "usage", "inbox", "pending", "expiring", "ending", "payslips", "salary",
    "team", "today", "timeline", "stats", "analytics", "view", "documents", "messages", "certificate",
    "explain", "compare", "lookup", "my-access", "tree", "register", "chart",
}


def module_for_route(route):
    """Module code for a URL route like 'payroll/arrears/list/', or None (core)."""
    r = (route or "").strip("/")
    if r.startswith("api/"):
        r = r[4:]
    for prefix, code in _PREFIXES:
        if r == prefix or r.startswith(prefix + "/"):
            return code
    return None


def read_allowed(route):
    """True when the endpoint only reads (or must stay open) — used when the company is read-only."""
    r = (route or "").strip("/")
    for p in ALWAYS_OPEN:
        if r == p or r.startswith(p + "/"):
            return True
    parts = [p for p in r.split("/") if p and not p.startswith("<")]
    if not parts:
        return True
    words = set()
    for part in parts[1:] or parts:
        words.update(part.replace("_", "-").split("-"))
        words.add(part)
    last = parts[-1]
    if last in READ_WORDS or last.replace("_", "-") in READ_WORDS:
        return True
    # e.g. my/payslips/download, payslips/download, statutory/reports/pf-ecr
    return bool(words & {"download", "pdf", "export", "list", "detail", "reports", "my"}) and not (
        words & {"create", "update", "delete", "save", "run", "apply", "approve", "reject", "send", "cancel",
                 "deactivate", "reactivate", "generate", "finalize", "reopen", "record", "void", "bulk",
                 "upload", "assign", "review", "set", "add", "remove", "mark", "submit", "close", "pay"})


# Batch 65: which module each permission code belongs to (by the part before the dot). Codes of a module switched
# off for the whole platform are hidden from permission lists, my-permissions and role editing (kept on roles, so
# switching the module back on brings them back). Core codes (employee, org, access, settings, ...) are never hidden.
PERM_PREFIX_MODULE = {
    "attendance": "attendance", "leave": "leave", "payroll": "payroll", "salary": "payroll",
    "tax": "payroll_extras", "loan": "payroll_extras", "bonus": "payroll_extras", "disbursement": "payroll_extras",
    "reimbursement": "expenses", "expense": "expenses", "asset": "assets", "ticket": "helpdesk",
    "gatepass": "gatepass", "visitor": "visitors", "worklog": "worklog",
    "applicant": "recruitment", "verification": "recruitment", "onboarding": "recruitment",
    "performance": "performance", "engagement": "engagement", "exit": "exits", "fnf": "exits",
    "client": "projects", "vendor": "projects", "project": "projects", "payment": "projects",
    "social": "social_media",
}


def module_of_code(code):
    return PERM_PREFIX_MODULE.get(str(code).split(".", 1)[0])
