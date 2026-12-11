from django.contrib import admin

# Register your models here.

from .models import PincodeOffice


@admin.register(PincodeOffice)
class PincodeOfficeAdmin(admin.ModelAdmin):
    list_display = ("pincode", "office_name", "office_type", "taluka", "district", "state")
    search_fields = ("pincode", "office_name", "taluka", "district")
    list_filter = ("office_type", "state")
