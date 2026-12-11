from django.contrib import admin

from .models import PlatformSupportSettings, PlatformTicket, PlatformTicketAttachment, PlatformTicketMessage


class MessageInline(admin.TabularInline):
    model = PlatformTicketMessage
    extra = 0


@admin.register(PlatformTicket)
class PlatformTicketAdmin(admin.ModelAdmin):
    list_display = ("number", "organization", "subject", "priority", "status", "assigned_to", "created_at")
    list_filter = ("status", "priority", "category")
    search_fields = ("number", "subject", "organization__organization_name")
    inlines = [MessageInline]


admin.site.register(PlatformSupportSettings)
admin.site.register(PlatformTicketAttachment)
