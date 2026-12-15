"""
Code generators. Batch 51: short codes without hyphens, numbered per company and year (see common/numbering.py).

  company      QS261023      generate_organization_code(name, letters?)   -> (code, letters)
  client       CLT260001     project PR260001   vendor VEN260001   expense EXP260001   reimbursement RMB260001
  applicant    APL260001     ticket TKT260001   asset AST260001    visit VIS260001
Older records keep their old codes (ORG-261023-48213, CLT-..., REIMB-...).
"""
from django.utils import timezone

from common.numbering import document_number, letters_problem, suggest_letters, clean_letters, company_code


# Used for organization_code generation
def generate_organization_code(name=None, letters=None, created=None):
    """Batch 51: (company code, letters). letters given -> checked; else suggested from the name."""
    if letters:
        letters = clean_letters(letters)
        problem = letters_problem(letters)
        if problem:
            from common.numbering import CodeError
            raise CodeError(problem)
    else:
        letters = suggest_letters(name or "")
    return company_code(letters, created or timezone.now()), letters


def _doc(organization, key, model_label, field):
    from django.apps import apps
    return document_number(organization, key, apps.get_model(model_label), field)


# Used for client_code generation
def generate_client_code(organization):
    return _doc(organization, "CLT", "clients.Client", "client_code")


# Used for project_code generation
def generate_project_code(organization):
    return _doc(organization, "PR", "projects.Project", "project_code")


# Used for vendor_code generation
def generate_vendor_code(organization):
    return _doc(organization, "VEN", "vendors.Vendor", "vendor_code")


# Used for expense_number generation
def generate_expense_code(organization):
    return _doc(organization, "EXP", "expenses.Expense", "expense_number")


# Used for reimbursement_number generation
def generate_reimbursement_code(organization):
    return _doc(organization, "RMB", "expenses.EmployeeReimbursement", "reimbursement_number")


# Used for applicant_code generation
def generate_applicant_code(organization):
    return _doc(organization, "APL", "recruitment.Applicant", "applicant_code")


# Used for ticket_code generation (helpdesk)
def generate_ticket_code(organization):
    return _doc(organization, "TKT", "helpdesk.Ticket", "ticket_code")


# Used for asset_code generation
def generate_asset_code(organization):
    return _doc(organization, "AST", "assets.Asset", "asset_code")


# Used for visit_code generation
def generate_visit_code(organization):
    return _doc(organization, "VIS", "visitors.Visit", "visit_code")
