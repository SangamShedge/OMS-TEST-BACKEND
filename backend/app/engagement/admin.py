from django.contrib import admin

from .models import EngagementSettings, Recognition, Survey, SurveyQuestion


class QuestionInline(admin.TabularInline):
    model = SurveyQuestion
    extra = 0


@admin.register(Survey)
class SurveyAdmin(admin.ModelAdmin):
    list_display = ("id", "organization", "kind", "title", "status", "is_anonymous", "closes_at")
    list_filter = ("kind", "status")
    inlines = [QuestionInline]


@admin.register(Recognition)
class RecognitionAdmin(admin.ModelAdmin):
    list_display = ("id", "organization", "giver", "receiver", "badge", "is_public", "is_hidden", "created_at")
    list_filter = ("badge", "is_public", "is_hidden")


admin.site.register(EngagementSettings)
