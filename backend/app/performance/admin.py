from django.contrib import admin

from .models import Goal, PerformanceReview, PerformanceSettings, ReviewCycle

admin.site.register(PerformanceSettings)
admin.site.register(ReviewCycle)
admin.site.register(PerformanceReview)
admin.site.register(Goal)
