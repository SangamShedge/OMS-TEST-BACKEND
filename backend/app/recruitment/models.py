"""
Recruitment: Applicant -> Verification -> Onboarding -> Employee.

The three stages are one workflow on one Applicant row:
  stage   APPLICANT | VERIFICATION | ONBOARDING | COMPLETED | CLOSED
  status  PENDING | SHORTLISTED | SELECTED | REJECTED | WITHDRAWN  (recruitment decision)
Checklists for VERIFICATION and ONBOARDING are ApplicantCheck rows.
Offers are immutable ApplicantOffer rows (a revision is a new version).
Rejected / withdrawn applicants stay applicants (stage CLOSED) and can never
be converted.
"""
from django.conf import settings
from django.db import models

from common.document_types import DOCUMENT_TYPE_CHOICES


class Applicant(models.Model):

    STAGE_CHOICES = [
        ("APPLICANT", "Applicant"),
        ("VERIFICATION", "Verification"),
        ("ONBOARDING", "Onboarding"),
        ("COMPLETED", "Completed"),
        ("CLOSED", "Closed"),
    ]
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("SHORTLISTED", "Shortlisted"),
        ("SELECTED", "Selected"),
        ("REJECTED", "Rejected"),
        ("WITHDRAWN", "Withdrawn"),
    ]
    SOURCE_CHOICES = [
        ("JOB_PORTAL", "Job portal"),
        ("REFERRAL", "Employee referral"),
        ("WEBSITE", "Company website"),
        ("WALK_IN", "Walk-in"),
        ("CAMPUS", "Campus"),
        ("AGENCY", "Agency"),
        ("SOCIAL", "Social media"),
        ("OTHER", "Other"),
    ]
    GENDER_CHOICES = [("MALE", "Male"), ("FEMALE", "Female"), ("OTHER", "Other")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="applicants")
    applicant_code = models.CharField(max_length=30, db_index=True)  # batch 51: unique per company

    # ---- Personal ----
    first_name = models.CharField(max_length=100)
    middle_name = models.CharField(max_length=100, blank=True, null=True)
    last_name = models.CharField(max_length=100)
    email = models.EmailField()
    mobile = models.CharField(max_length=20)
    alternate_mobile = models.CharField(max_length=20, blank=True, null=True)
    date_of_birth = models.DateField(blank=True, null=True)
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    city = models.CharField(max_length=100, blank=True, null=True)
    district = models.CharField(max_length=100, blank=True, null=True)   # batch 38: same as Employee
    taluka = models.CharField(max_length=100, blank=True, null=True)     # batch 38: same as Employee
    state = models.ForeignKey("location_master.StateMaster", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    pincode = models.CharField(max_length=10, blank=True, null=True)

    # ---- Applied position ----
    designation = models.ForeignKey("employees.Designation", on_delete=models.SET_NULL, null=True, blank=True, related_name="applicants")
    position_title = models.CharField(max_length=150, blank=True, null=True)   # free text when no designation fits
    department = models.ForeignKey("employees.Department", on_delete=models.SET_NULL, null=True, blank=True, related_name="applicants")
    branch = models.ForeignKey("accounts.Branch", on_delete=models.SET_NULL, null=True, blank=True, related_name="applicants")
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default="OTHER")
    referred_by = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True, related_name="referred_applicants")
    applied_on = models.DateField()

    # ---- Profile ----
    total_experience_years = models.DecimalField(max_digits=4, decimal_places=1, default=0)
    current_company = models.CharField(max_length=150, blank=True, null=True)
    current_designation = models.CharField(max_length=150, blank=True, null=True)
    current_ctc = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    expected_ctc = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    notice_period_days = models.PositiveIntegerField(null=True, blank=True)
    skills = models.TextField(blank=True, null=True)
    linkedin_url = models.URLField(max_length=300, blank=True, null=True)      # batch 66: LinkedIn / portfolio
    consent_at = models.DateTimeField(null=True, blank=True)                   # batch 66: public form consent
    # [{"degree", "institution", "year", "score"}]
    education = models.JSONField(default=list, blank=True)
    # [{"company", "designation", "from", "to", "ctc", "reason_for_leaving"}]
    experience = models.JSONField(default=list, blank=True)
    remarks = models.TextField(blank=True, null=True)

    # ---- Workflow ----
    stage = models.CharField(max_length=20, choices=STAGE_CHOICES, default="APPLICANT", db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    # HR person who owns this applicant (an Employee, so the employee list can be used to pick one).
    assigned_to = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_applicants")

    # ---- Onboarding details (become Employee fields on convert) ----
    joining_date = models.DateField(null=True, blank=True)
    reports_to = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    access_role = models.ForeignKey("accounts.AccessRole", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Extra employee fields: work_state_id, pan_number, pf_uan, esi_ip_number,
    # tax_regime, bank_*, upi_id, emergency_contact_* ...
    onboarding_data = models.JSONField(default=dict, blank=True)

    # Batch 60: applied through a job opening link / careers page; answers to the opening's questions
    job_opening = models.ForeignKey("recruitment.JobOpening", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="applicants")
    applied_via_link = models.BooleanField(default=False)
    answers = models.JSONField(default=dict, blank=True)
    employee = models.OneToOneField("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True, related_name="source_applicant")
    converted_at = models.DateTimeField(null=True, blank=True)
    # Batch 46: pre-joining link (candidate fills details and uploads documents before joining).
    preboarding_token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    preboarding_sent_at = models.DateTimeField(null=True, blank=True)
    preboarding_submitted_at = models.DateTimeField(null=True, blank=True)

    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="applicants_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="applicants_updated")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "applicants"
        ordering = ["-applied_on", "-created_at"]
        indexes = [
            models.Index(fields=["organization", "stage", "status"]),
            models.Index(fields=["organization", "email"]),
        ]
        constraints = [models.UniqueConstraint(fields=["organization", "applicant_code"], name="uniq_applicant_applicant_co_org")]

    def __str__(self):
        return f"{self.applicant_code} - {self.first_name} {self.last_name}"

    @property
    def full_name(self):
        return " ".join(p for p in [self.first_name, self.middle_name, self.last_name] if p)


class ApplicantDocument(models.Model):
    # Batch 45: shared with EmployeeDocument (common/document_types.py).
    TYPE_CHOICES = DOCUMENT_TYPE_CHOICES

    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name="documents")
    document_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="OTHER")
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to="recruitment/documents/", null=True, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "applicant_documents"
        ordering = ["-created_at"]


class ApplicantInterview(models.Model):
    MODE_CHOICES = [("IN_PERSON", "In person"), ("PHONE", "Phone"), ("VIDEO", "Video")]
    RESULT_CHOICES = [
        ("SCHEDULED", "Scheduled"),
        ("PASSED", "Passed"),
        ("FAILED", "Failed"),
        ("ON_HOLD", "On hold"),
        ("NO_SHOW", "No show"),
        ("CANCELLED", "Cancelled"),
    ]

    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name="interviews")
    round_name = models.CharField(max_length=100)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default="IN_PERSON")
    interviewer = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True, related_name="applicant_interviews")
    result = models.CharField(max_length=20, choices=RESULT_CHOICES, default="SCHEDULED")
    rating = models.PositiveSmallIntegerField(null=True, blank=True)   # 1-5
    feedback = models.TextField(blank=True, null=True)
    # Batch 46: scorecard — [{"criterion", "rating" 1-5, "comment"}], overall recommendation.
    RECOMMENDATION_CHOICES = [("STRONG_YES", "Strong yes"), ("YES", "Yes"), ("MAYBE", "Maybe"), ("NO", "No"),
                              ("STRONG_NO", "Strong no")]
    scores = models.JSONField(default=list, blank=True)
    recommendation = models.CharField(max_length=12, choices=RECOMMENDATION_CHOICES, blank=True, default="")
    scorecard_submitted_at = models.DateTimeField(null=True, blank=True)
    # Batch 62: where / how, and reminders
    meeting_link = models.URLField(max_length=500, blank=True, default="")
    location = models.CharField(max_length=255, blank=True, default="")
    instructions = models.TextField(blank=True, default="")
    duration_minutes = models.PositiveSmallIntegerField(default=60)
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "applicant_interviews"
        ordering = ["scheduled_at", "id"]


class ApplicantStatusHistory(models.Model):
    """Append-only log of every workflow change."""

    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name="history")
    action = models.CharField(max_length=40)        # CREATED, STATUS_CHANGED, OFFER_CREATED, ...
    from_stage = models.CharField(max_length=20, blank=True, null=True)
    to_stage = models.CharField(max_length=20, blank=True, null=True)
    from_status = models.CharField(max_length=20, blank=True, null=True)
    to_status = models.CharField(max_length=20, blank=True, null=True)
    note = models.TextField(blank=True, null=True)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "applicant_status_history"
        ordering = ["created_at", "id"]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError("Applicant history rows cannot be changed.")
        super().save(*args, **kwargs)


class ApplicantOffer(models.Model):
    """
    Offer terms never change after creation. Only the status moves:
    DRAFT -> SENT -> ACCEPTED | DECLINED ; DRAFT/SENT -> REVOKED ;
    any open offer -> SUPERSEDED when a new version is created.
    """

    STATUS_CHOICES = [
        ("DRAFT", "Draft"),
        ("SENT", "Sent"),
        ("ACCEPTED", "Accepted"),
        ("DECLINED", "Declined"),
        ("REVOKED", "Revoked"),
        ("SUPERSEDED", "Superseded"),
    ]
    TERM_FIELDS = (
        "designation_id", "department_id", "branch_id", "joining_date",
        "salary_structure_id", "annual_ctc", "monthly_gross", "breakup", "notes",
        "probation_months", "notice_period_days", "valid_until",
    )
    RESPONDED_VIA_CHOICES = [("HR", "Recorded by HR"), ("CANDIDATE", "Candidate (email link)")]

    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name="offers")
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="DRAFT", db_index=True)

    designation = models.ForeignKey("employees.Designation", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    department = models.ForeignKey("employees.Department", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    branch = models.ForeignKey("accounts.Branch", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    joining_date = models.DateField()
    salary_structure = models.ForeignKey("payroll.SalaryStructure", on_delete=models.PROTECT, related_name="+")
    annual_ctc = models.DecimalField(max_digits=14, decimal_places=2)
    monthly_gross = models.DecimalField(max_digits=12, decimal_places=2)
    breakup = models.JSONField(default=dict, blank=True)    # snapshot from the payroll calculator
    notes = models.TextField(blank=True, null=True)
    probation_months = models.PositiveSmallIntegerField(null=True, blank=True)
    notice_period_days = models.PositiveIntegerField(null=True, blank=True)    # after confirmation
    valid_until = models.DateField(null=True, blank=True)                     # last day to respond

    # Candidate response through the emailed link (not part of the terms).
    response_token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    responded_via = models.CharField(max_length=10, choices=RESPONDED_VIA_CHOICES, null=True, blank=True)
    response_note = models.TextField(blank=True, null=True)
    email_count = models.PositiveIntegerField(default=0)
    last_emailed_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    status_changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        db_table = "applicant_offers"
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["applicant", "version"], name="unique_applicant_offer_version"),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            old = type(self).objects.filter(pk=self.pk).values(*self.TERM_FIELDS).first()
            if old:
                for field in self.TERM_FIELDS:
                    if old[field] != getattr(self, field):
                        raise ValueError("Offer terms cannot be changed. Create a revised offer instead.")
        super().save(*args, **kwargs)


class ApplicantCheck(models.Model):
    """One checklist line of the VERIFICATION or ONBOARDING stage."""

    STAGE_CHOICES = [("VERIFICATION", "Verification"), ("ONBOARDING", "Onboarding")]
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("DONE", "Done"),
        ("REJECTED", "Rejected"),
        ("WAIVED", "Waived"),
    ]

    applicant = models.ForeignKey(Applicant, on_delete=models.CASCADE, related_name="checks")
    stage = models.CharField(max_length=20, choices=STAGE_CHOICES)
    key = models.CharField(max_length=40)
    label = models.CharField(max_length=150)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    is_system = models.BooleanField(default=False)      # set by the workflow, not by hand
    note = models.TextField(blank=True, null=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "applicant_checks"
        ordering = ["stage", "sort_order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["applicant", "stage", "key"], name="unique_applicant_check"),
        ]


class InterviewCriterion(models.Model):
    """Batch 46: what interviewers rate (1-5) on a scorecard, per organization (e.g. Communication)."""
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="interview_criteria")
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, default="")
    sort = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "recruitment_interview_criteria"
        ordering = ["sort", "id"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uniq_interview_criterion")]

    def __str__(self):
        return self.name


class ReferralSettings(models.Model):
    """Batch 46: employee referral reward, per organization."""
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="referral_settings")
    enabled = models.BooleanField(default=False)
    reward_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # The referred person must still be working this many days after joining.
    eligible_after_days = models.PositiveIntegerField(default=90)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recruitment_referral_settings"


class ReferralReward(models.Model):
    """
    Batch 46: created when a referred applicant becomes an employee.
    WAITING -> (still employed on eligible_on) DUE -> HR approves -> APPROVED (one-time payroll earning
    for the referrer) -> PAID when that payroll is finalised. CANCELLED / REJECTED never pay.
    """
    STATUS_CHOICES = [("WAITING", "Waiting for eligibility"), ("DUE", "Due"), ("APPROVED", "Approved"),
                      ("PAID", "Paid"), ("REJECTED", "Rejected"), ("CANCELLED", "Cancelled")]
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="referral_rewards")
    referrer = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="referral_rewards")
    applicant = models.OneToOneField(Applicant, on_delete=models.CASCADE, related_name="referral_reward")
    referred_employee = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name="+")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    eligible_on = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="WAITING", db_index=True)
    adjustment = models.ForeignKey("payroll.PayrollAdjustment", on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    note = models.CharField(max_length=255, blank=True, default="")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recruitment_referral_rewards"
        ordering = ["-created_at", "-id"]


class JobOpening(models.Model):
    """
    Batch 60: a job the company is hiring for. OPEN openings are shown on the careers page and their link
    (token) opens the public application form. Applications become Applicants (job_opening set).
    questions: [{"id": "q1", "label": "...", "type": "TEXT" | "YESNO" | "NUMBER", "required": bool}]
    """
    STATUS_CHOICES = [("DRAFT", "Draft"), ("OPEN", "Open"), ("CLOSED", "Closed")]
    JOB_TYPE_CHOICES = [("FULL_TIME", "Full time"), ("PART_TIME", "Part time"), ("INTERNSHIP", "Internship"),
                        ("CONTRACT", "Contract")]
    WORK_MODE_CHOICES = [("OFFICE", "Office"), ("HYBRID", "Hybrid"), ("REMOTE", "Remote")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="job_openings")
    title = models.CharField(max_length=150)
    department = models.ForeignKey("employees.Department", on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    designation = models.ForeignKey("employees.Designation", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    branch = models.ForeignKey("accounts.Branch", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    location = models.CharField(max_length=150, blank=True, default="")
    job_type = models.CharField(max_length=12, choices=JOB_TYPE_CHOICES, default="FULL_TIME")
    work_mode = models.CharField(max_length=8, choices=WORK_MODE_CHOICES, default="OFFICE")
    experience_min = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    experience_max = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    salary_text = models.CharField(max_length=100, blank=True, default="")     # shown as written, e.g. "4-6 LPA"
    description = models.TextField(blank=True, default="")
    openings = models.PositiveIntegerField(default=1)
    closes_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default="DRAFT", db_index=True)
    questions = models.JSONField(default=list, blank=True)
    rounds = models.JSONField(default=list, blank=True)      # batch 62: ["Screening", "Technical", "HR"] in order
    resume_required = models.BooleanField(default=True)
    token = models.CharField(max_length=40, unique=True)
    link_enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recruitment_job_openings"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["organization", "status"])]

    def __str__(self):
        return f"{self.title} ({self.organization_id})"


class CareersPage(models.Model):
    """Batch 60: the company's public careers page (all OPEN openings). Off until the company switches it on."""
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE, related_name="careers_page")
    enabled = models.BooleanField(default=False)
    slug = models.CharField(max_length=60, unique=True)
    intro = models.TextField(blank=True, default="")
    # Batch 62: look of the public pages (careers, job, offer, joining details)
    brand_color = models.CharField(max_length=7, default="#173b67")
    tagline = models.CharField(max_length=150, blank=True, default="")
    # Batch 66: look and sections of the careers page (kept small on purpose: text only, no galleries)
    THEME_CHOICES = [("LIGHT", "Light"), ("DARK", "Dark"), ("AUTO", "Follow device")]
    HEADER_CHOICES = [("BRAND", "Brand colour"), ("LIGHT", "Light")]
    theme_mode = models.CharField(max_length=5, choices=THEME_CHOICES, default="LIGHT")
    header_style = models.CharField(max_length=5, choices=HEADER_CHOICES, default="BRAND")
    logo_on_badge = models.BooleanField(default=True)          # logo on a white rounded badge (dark logos stay visible)
    dark_logo = models.FileField(upload_to="careers/logos/", max_length=500, blank=True, null=True)
    headline = models.CharField(max_length=120, blank=True, default="")     # empty = "Careers at <company>"
    perks = models.JSONField(default=list, blank=True)        # [{"title": "...", "text": "..."}] up to 6
    contact_email = models.EmailField(blank=True, default="")
    website_url = models.URLField(max_length=300, blank=True, default="")
    linkedin_url = models.URLField(max_length=300, blank=True, default="")
    instagram_url = models.URLField(max_length=300, blank=True, default="")
    show_filters = models.BooleanField(default=True)
    show_posted_date = models.BooleanField(default=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recruitment_careers_pages"


class ReferralLink(models.Model):
    """Batch 60: an employee's personal referral code; applications through ?ref=<code> are their referrals."""
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="+")
    employee = models.OneToOneField("employees.Employee", on_delete=models.CASCADE, related_name="referral_link")
    code = models.CharField(max_length=24, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "recruitment_referral_links"


class RecruitmentSettings(models.Model):
    """Batch 62: company recruitment preferences."""
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="recruitment_settings")
    always_email_rejected = models.BooleanField(default=False)    # every rejection emails the candidate
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recruitment_settings"

    @classmethod
    def for_org(cls, org):
        return cls.objects.get_or_create(organization=org)[0]
