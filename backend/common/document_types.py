"""
Batch 45: one list of document types for applicant documents and employee documents, so a document keeps
its type when an applicant becomes an employee. Add new types at the end; never change a stored code.
"""
DOCUMENT_TYPE_CHOICES = [
    ("RESUME", "Resume"),
    ("ID_PROOF", "Identity proof"),
    ("ADDRESS_PROOF", "Address proof"),
    ("EDUCATION", "Education"),
    ("EXPERIENCE", "Experience / relieving letter"),
    ("PAYSLIP", "Payslip"),
    ("PHOTO", "Photo"),
    ("OFFER_LETTER", "Signed offer letter"),
    ("OTHER", "Other"),
    # Batch 46
    ("CERTIFICATE", "Certificate (internship / experience)"),
    ("LETTER", "Letter (promotion / transfer / confirmation)"),
]
DOCUMENT_TYPE_CODES = {code for code, _label in DOCUMENT_TYPE_CHOICES}
DOCUMENT_TYPE_LABELS = dict(DOCUMENT_TYPE_CHOICES)
