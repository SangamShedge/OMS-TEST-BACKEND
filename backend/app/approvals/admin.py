from django.contrib import admin

from .models import ApprovalAction, ApprovalRequest, ApprovalWorkflow

admin.site.register(ApprovalWorkflow)
admin.site.register(ApprovalRequest)
admin.site.register(ApprovalAction)
