"""
Fixed permission catalog and default access roles.

Pure Python (no model imports) so data migrations can use it.
Adding a code here + running `sync_permissions` (or a new data migration)
is the only way to introduce a permission.
"""

# (code, group, label)
PERMISSIONS = [
    ("dashboard.view", "Dashboard", "View dashboard"),

    ("applicant.view", "Recruitment", "View applicants"),
    ("applicant.create", "Recruitment", "Create applicant"),
    ("applicant.update", "Recruitment", "Update applicant"),
    ("applicant.status_update", "Recruitment", "Change applicant status"),
    ("verification.update", "Recruitment", "Update verification checklist and offers"),
    ("onboarding.complete", "Recruitment", "Complete onboarding / convert to employee"),

    ("employee.view_all", "Employees", "View all employees"),
    ("employee.view_team", "Employees", "View own team"),
    ("employee.update", "Employees", "Create / update / deactivate employee"),
    ("employee.create_user", "Employees", "Create user account"),
    # Batch 45
    ("employee.approve_change", "Employees", "Approve employees' profile correction requests (stage 1)"),
    ("employee.approve_change_final", "Employees",
     "Final approval of profile correction requests (2-level workflow)"),
    # Batch 47
    ("performance.manage", "Performance", "Review cycles, calibration / final ratings, performance settings"),
    ("performance.view_all", "Performance", "See everyone's goals, reviews and performance reports"),
    ("performance.review_team", "Performance", "Review own team (goals, manager review)"),
    # Batch 49
    ("engagement.manage", "Engagement", "Polls and surveys (create, publish, results), recognition settings and moderation"),

    ("attendance.view_self", "Attendance", "View own attendance"),
    ("attendance.view_team", "Attendance", "View team attendance"),
    ("attendance.view_all", "Attendance", "View all attendance"),
    ("attendance.correct", "Attendance", "Edit / correct attendance"),
    ("attendance.approve_correction", "Attendance", "Approve correction requests"),
    ("attendance.device_manage", "Attendance", "Manage attendance kiosk devices"),

    ("leave.apply", "Leave", "Apply for leave"),
    ("leave.view_team", "Leave", "View team leave"),
    ("leave.view_all", "Leave", "View all leave"),
    ("leave.approve", "Leave", "Approve / reject leave"),

    ("payroll.view_self", "Payroll", "View own payslips"),
    ("payroll.view_all", "Payroll", "View all payroll"),
    ("payroll.generate", "Payroll", "Generate payroll"),
    ("payroll.finalize", "Payroll", "Finalize payroll"),
    ("salary.assign", "Payroll", "Assign / revise salary"),

    ("reimbursement.review", "Expenses", "Approve / reject reimbursements"),
    ("reimbursement.pay", "Expenses", "Mark reimbursements paid"),
    ("expense.manage", "Expenses", "Manage company and recurring expenses"),

    ("client.manage", "Business", "Manage clients"),
    ("vendor.manage", "Business", "Manage vendors"),
    ("project.manage", "Business", "Manage projects, teams, project heads and tasks"),
    ("payment.manage", "Business", "Manage project payments and invoices"),

    ("disbursement.configure", "Disbursements", "Configure payout provider"),
    ("disbursement.initiate", "Disbursements", "Initiate direct payouts"),

    ("ticket.manage", "Office", "Manage all helpdesk tickets and categories"),
    ("ticket.handle", "Office", "Handle helpdesk tickets of own department"),
    ("asset.view", "Office", "View company assets"),
    ("asset.manage", "Office", "Manage and assign company assets"),
    ("visitor.manage", "Office", "Manage the visitor log (front desk)"),
    # Batch 58b (module "social_media", switched off for the platform by default)
    ("social.manage", "Social media", "Connect Facebook / Instagram, create, schedule and publish posts"),

    ("worklog.view_team", "Work diary", "View team work entries"),
    ("worklog.view_all", "Work diary", "View all work entries"),
    ("worklog.approve", "Work diary", "Verify / return work entries"),
    ("worklog.manage", "Work diary", "Manage work categories and settings"),

    ("gatepass.view_team", "Gate pass", "View team gate passes"),
    ("gatepass.view_all", "Gate pass", "View all gate passes"),
    ("gatepass.approve", "Gate pass", "Approve gate passes (stage 1, reporting manager)"),
    ("gatepass.approve_final", "Gate pass", "Approve gate passes (stage 2, HR)"),
    ("gatepass.issue", "Gate pass", "Issue gate passes directly to employees"),
    ("gatepass.desk", "Gate pass", "Gate desk: mark exit / return"),
    ("gatepass.manage", "Gate pass", "Manage gate pass settings"),

    ("support.raise", "Platform support", "Raise tickets to the product team and see your own"),
    ("support.view_all", "Platform support", "See and follow all of the organization's platform support tickets"),

    ("exit.approve", "Exits", "Approve resignations / exits (stage 1, team)"),
    ("exit.approve_final", "Exits", "Final approval of resignations / exits (2-level workflow)"),
    ("exit.manage", "Exits", "Start exits, last working day, checklist, complete exits, exit settings"),
    ("fnf.manage", "Exits", "Calculate full & final settlements and add lines"),
    ("fnf.approve", "Exits", "Approve full & final settlements and mark them paid"),

    ("loan.view_all", "Loans & advances", "See all loan and salary advance requests"),
    ("loan.approve", "Loans & advances", "Approve loan / advance requests (stage 1)"),
    ("loan.approve_final", "Loans & advances", "Final approval of loan / advance requests (2-level workflow)"),
    ("loan.manage", "Loans & advances", "Policies, requests on behalf, payout, skip / prepay / waive"),

    ("bonus.view_all", "Bonus", "See bonus plans, balances and payouts"),
    ("bonus.approve", "Bonus", "Approve bonus payouts (stage 1)"),
    ("bonus.approve_final", "Bonus", "Final approval of bonus payouts (2-level workflow)"),
    ("bonus.manage", "Bonus", "Bonus plans, members, balance adjustments and payouts"),

    ("audit.view", "Audit", "See the audit log, record history and sign-in history"),
    ("audit.export", "Audit", "Download the audit log as CSV"),

    ("tax.manage", "Income tax", "Tax settings, regimes, worksheets, annual statements and Form 138 export"),
    ("tax.review_proofs", "Income tax", "Review investment declarations and proofs"),

    ("leave.approve_final", "Approvals", "Final approval of leave (2-level workflow)"),
    ("attendance.approve_final", "Approvals", "Final approval of attendance requests and shift swaps (2-level workflow)"),
    ("reimbursement.approve_final", "Approvals", "Final approval of reimbursements (2-level workflow)"),
    ("worklog.approve_final", "Approvals", "Final approval of work diary entries (2-level workflow)"),
    ("disbursement.approve", "Approvals", "Confirm payouts requested by someone else (maker-checker)"),

    ("org.manage", "Administration", "Manage branches, departments, designations"),
    ("access.manage", "Administration", "Manage access roles and assign them"),
    ("settings.manage", "Administration", "Manage settings"),
    ("calendar.manage", "Administration", "Manage holidays and weekly offs"),
    ("announcement.manage", "Administration", "Create and manage announcements"),
]

ALL_CODES = [code for code, _group, _label in PERMISSIONS]

# Self-service codes every employee has, with or without an access role.
SELF_SERVICE_CODES = [
    "dashboard.view",
    "attendance.view_self",
    "leave.apply",
    "payroll.view_self",
]

# Default access roles created for every organization.
DEFAULT_ACCESS_ROLES = {
    "HR Manager": {
        "description": "Recruitment, employees, leave and attendance",
        "codes": [
            "dashboard.view", "applicant.view", "applicant.create", "applicant.update",
            "applicant.status_update", "verification.update", "onboarding.complete",
            "employee.view_all", "employee.update", "employee.create_user",
            "attendance.view_self", "attendance.view_all", "attendance.correct",
            "attendance.approve_correction", "attendance.device_manage", "leave.apply", "leave.view_all",
            "leave.approve",
            "reimbursement.review", "payroll.view_self", "salary.assign",
            "calendar.manage", "announcement.manage",
            "ticket.manage", "asset.manage", "visitor.manage",
            "worklog.view_all", "worklog.approve", "worklog.manage",
            "gatepass.view_all", "gatepass.approve_final", "gatepass.issue", "gatepass.desk",
            "gatepass.manage",
            "leave.approve_final", "attendance.approve_final", "worklog.approve_final", "tax.review_proofs",
            "exit.approve", "exit.approve_final", "exit.manage", "fnf.manage", "support.raise",
            "loan.view_all", "loan.approve",
            "bonus.view_all", "bonus.approve",
            "employee.approve_change", "employee.approve_change_final",
            "performance.manage", "performance.view_all",
            "engagement.manage",
        ],
    },
    "HR Executive": {
        "description": "Applicant updates and onboarding",
        "codes": [
            "dashboard.view", "applicant.view", "applicant.create", "applicant.update",
            "applicant.status_update", "verification.update", "onboarding.complete",
            "employee.view_all", "attendance.view_self", "leave.apply", "payroll.view_self",
            "ticket.handle", "visitor.manage",
            "gatepass.view_all", "gatepass.desk",
        ],
    },
    "Department Manager": {
        "description": "Own team and approvals",
        "codes": [
            "dashboard.view", "applicant.view", "employee.view_team", "attendance.view_self",
            "attendance.view_team", "attendance.approve_correction", "leave.apply",
            "leave.view_team", "leave.approve", "payroll.view_self",
            "worklog.view_team", "worklog.approve",
            "gatepass.view_team", "gatepass.approve", "gatepass.issue",
            "exit.approve",
            "performance.review_team",
        ],
    },
    "Payroll Manager": {
        "description": "Payroll and salary assignment",
        "codes": [
            "dashboard.view", "employee.view_all", "attendance.view_self", "attendance.view_all",
            "leave.apply", "leave.view_all", "reimbursement.pay", "payroll.view_self",
            "payroll.view_all", "payroll.generate", "payroll.finalize", "salary.assign",
            "expense.manage", "vendor.manage",
            "ticket.handle", "asset.view",
            "reimbursement.approve_final",
            "tax.manage", "tax.review_proofs", "fnf.manage", "fnf.approve", "support.raise",
            "loan.view_all", "loan.approve_final", "loan.manage",
            "bonus.view_all", "bonus.approve_final", "bonus.manage",
        ],
    },
}
