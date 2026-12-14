"""
Engagement (batch 49).

  EngagementSettings   per company: recognition on/off, monthly limit per giver.
  Survey               a poll (one question) or a survey (several), for everyone / departments / branches.
                       DRAFT -> ACTIVE (published) -> CLOSED (by HR or at closes_at). Anonymous: answers are
                       never shown with names (the employee is stored only to allow one answer each).
  SurveyQuestion       SINGLE | MULTI | YES_NO (options) | RATING (1-5) | TEXT.
  SurveyResponse/Answer one response per employee.
  Recognition          kudos from one employee to another with a badge and a message; public (feed) or
                       private; HR can hide one. RecognitionLike: one like per employee.
"""
from django.conf import settings
from django.db import models


class EngagementSettings(models.Model):
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="engagement_settings")
    recognition_enabled = models.BooleanField(default=True)
    recognition_monthly_limit = models.PositiveIntegerField(default=0)       # 0 = no limit
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "engagement_settings"


class Survey(models.Model):
    KIND_CHOICES = [("POLL", "Poll"), ("SURVEY", "Survey")]
    STATUS_CHOICES = [("DRAFT", "Draft"), ("ACTIVE", "Active"), ("CLOSED", "Closed")]
    AUDIENCE_CHOICES = [("ALL", "Everyone"), ("DEPARTMENTS", "Departments"), ("BRANCHES", "Branches")]
    RESULTS_CHOICES = [("NEVER", "Only HR"), ("AFTER_SUBMIT", "After answering"), ("AFTER_CLOSE", "After closing")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="surveys")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default="SURVEY", db_index=True)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="DRAFT", db_index=True)
    is_anonymous = models.BooleanField(default=False)
    audience_type = models.CharField(max_length=15, choices=AUDIENCE_CHOICES, default="ALL")
    audience_ids = models.JSONField(default=list, blank=True)
    results_visibility = models.CharField(max_length=15, choices=RESULTS_CHOICES, default="NEVER")
    closes_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "engagement_surveys"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["organization", "status"])]

    def __str__(self):
        return f"{self.kind} {self.title}"


class SurveyQuestion(models.Model):
    TYPE_CHOICES = [("SINGLE", "One choice"), ("MULTI", "Several choices"), ("YES_NO", "Yes / No"),
                    ("RATING", "Rating 1-5"), ("TEXT", "Text")]

    survey = models.ForeignKey(Survey, on_delete=models.CASCADE, related_name="questions")
    order = models.PositiveIntegerField(default=0)
    text = models.CharField(max_length=500)
    qtype = models.CharField(max_length=10, choices=TYPE_CHOICES)
    options = models.JSONField(default=list, blank=True)
    required = models.BooleanField(default=True)

    class Meta:
        db_table = "engagement_survey_questions"
        ordering = ["order", "id"]


class SurveyResponse(models.Model):
    survey = models.ForeignKey(Survey, on_delete=models.CASCADE, related_name="responses")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="+")
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "engagement_survey_responses"
        constraints = [models.UniqueConstraint(fields=["survey", "employee"], name="one_response_per_survey")]


class SurveyAnswer(models.Model):
    response = models.ForeignKey(SurveyResponse, on_delete=models.CASCADE, related_name="answers")
    question = models.ForeignKey(SurveyQuestion, on_delete=models.CASCADE, related_name="answers")
    choices = models.JSONField(default=list, blank=True)        # option indexes
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    text = models.TextField(blank=True)

    class Meta:
        db_table = "engagement_survey_answers"


class Recognition(models.Model):
    BADGE_CHOICES = [
        ("THANK_YOU", "Thank you"), ("TEAM_PLAYER", "Team player"), ("PROBLEM_SOLVER", "Problem solver"),
        ("GO_GETTER", "Above and beyond"), ("CUSTOMER_HERO", "Customer hero"), ("INNOVATOR", "Innovator"),
        ("LEADERSHIP", "Leadership"), ("MENTOR", "Mentor"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="recognitions")
    giver = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="recognitions_given")
    receiver = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="recognitions_received")
    badge = models.CharField(max_length=20, choices=BADGE_CHOICES)
    message = models.CharField(max_length=500)
    is_public = models.BooleanField(default=True)
    is_hidden = models.BooleanField(default=False)
    hidden_reason = models.CharField(max_length=255, blank=True)
    hidden_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "engagement_recognitions"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["organization", "created_at"]),
                   models.Index(fields=["receiver", "created_at"])]


class RecognitionLike(models.Model):
    recognition = models.ForeignKey(Recognition, on_delete=models.CASCADE, related_name="likes")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "engagement_recognition_likes"
        constraints = [models.UniqueConstraint(fields=["recognition", "employee"], name="one_like_per_recognition")]
