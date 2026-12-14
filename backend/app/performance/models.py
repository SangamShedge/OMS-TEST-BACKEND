"""
Performance management (batch 47).

ReviewCycle (DRAFT -> ACTIVE -> CLOSED) holds one PerformanceReview per employee:
  PENDING_SELF -> (employee self review) PENDING_MANAGER -> (manager review) PENDING_HR
  -> (HR calibration / final rating) FINAL.
Goals belong to an employee in a cycle (weight %, target, progress, manager achievement %).
The suggested score (0-5) is advisory: goals, task ratings, punctuality and work-diary coverage, weighted
per cycle. The final rating is the human decision.
"""
from decimal import Decimal

from django.conf import settings
from django.db import models

DEFAULT_WEIGHTS = {"goals": 50, "tasks": 20, "punctuality": 15, "worklog": 15}


def default_weights():
    return dict(DEFAULT_WEIGHTS)


class PerformanceSettings(models.Model):
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="performance_settings")
    task_rating_enabled = models.BooleanField(default=False)
    default_weights = models.JSONField(default=default_weights)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "performance_settings"


class ReviewCycle(models.Model):
    STATUS_CHOICES = [("DRAFT", "Draft"), ("ACTIVE", "Active"), ("CLOSED", "Closed")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="review_cycles")
    name = models.CharField(max_length=120)
    period_start = models.DateField()
    period_end = models.DateField()
    self_review_due = models.DateField(null=True, blank=True)
    manager_review_due = models.DateField(null=True, blank=True)
    weights = models.JSONField(default=default_weights)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="DRAFT", db_index=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "performance_review_cycles"
        ordering = ["-period_start", "-id"]

    def __str__(self):
        return self.name


class PerformanceReview(models.Model):
    STATUS_CHOICES = [("PENDING_SELF", "Waiting for self review"), ("PENDING_MANAGER", "Waiting for manager"),
                      ("PENDING_HR", "Waiting for HR"), ("FINAL", "Final")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="performance_reviews")
    cycle = models.ForeignKey(ReviewCycle, on_delete=models.CASCADE, related_name="reviews")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="performance_reviews")
    manager = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="PENDING_SELF", db_index=True)
    self_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    self_comments = models.TextField(blank=True, default="")
    self_submitted_at = models.DateTimeField(null=True, blank=True)
    manager_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    manager_comments = models.TextField(blank=True, default="")
    manager_submitted_at = models.DateTimeField(null=True, blank=True)
    manager_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    suggested_score = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    score_breakdown = models.JSONField(default=dict, blank=True)
    final_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    hr_comments = models.TextField(blank=True, default="")
    finalized_at = models.DateTimeField(null=True, blank=True)
    finalized_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "performance_reviews"
        ordering = ["employee_id"]
        constraints = [models.UniqueConstraint(fields=["cycle", "employee"], name="uniq_review_cycle_employee")]
        indexes = [models.Index(fields=["organization", "status"], name="perfreview_org_status_idx")]


class Goal(models.Model):
    STATUS_CHOICES = [("ACTIVE", "Active"), ("ACHIEVED", "Achieved"), ("DROPPED", "Dropped")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="goals")
    cycle = models.ForeignKey(ReviewCycle, on_delete=models.CASCADE, related_name="goals")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="goals")
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    target = models.CharField(max_length=255, blank=True, default="")
    weight = models.PositiveSmallIntegerField(default=0)                 # % of the goals part; sum 100 per review
    progress = models.PositiveSmallIntegerField(default=0)               # 0-100, employee updates
    achievement = models.PositiveSmallIntegerField(null=True, blank=True)  # 0-100, manager sets in the review
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="ACTIVE")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "performance_goals"
        ordering = ["id"]
        indexes = [models.Index(fields=["cycle", "employee"], name="goal_cycle_emp_idx")]
