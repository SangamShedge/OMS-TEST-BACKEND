from django.db import models

class StateMaster(models.Model):
    state_code = models.CharField(max_length=5, blank=True, null=True)
    state_name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    flag = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'state_master'
        ordering = ['state_name']

    def __str__(self):
        return self.state_name


class DistrictMaster(models.Model):
    state = models.ForeignKey(
        StateMaster,
        on_delete=models.CASCADE,
        db_column='state_id'
    )
    district_name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    flag = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'district_master'
        ordering = ['district_name']

    def __str__(self):
        return self.district_name


class TalukaMaster(models.Model):
    district = models.ForeignKey(
        DistrictMaster,
        on_delete=models.CASCADE,
        db_column='district_id'
    )
    state = models.ForeignKey(
        StateMaster,
        on_delete=models.CASCADE,
        db_column='state_id'
    )
    taluka_name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    flag = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'taluka_master'
        ordering = ['taluka_name']

    def __str__(self):
        return self.taluka_name


# =========================================================
# PINCODE DIRECTORY (batch 35) — one row per post office (India Post / data.gov.in).
# Loaded with: python manage.py import_pincodes --offices <file> [--talukas <old file>]
# State / district / taluka point to the masters; the import matches or creates them (no duplicates).
# Global, read-only for users; drives the pincode lookup that auto-fills addresses.
# =========================================================
class PincodeOffice(models.Model):
    class OfficeType(models.TextChoices):
        HEAD = "HO", "Head office"
        SUB = "PO", "Sub office"
        BRANCH = "BO", "Branch office"

    pincode = models.CharField(max_length=6, db_index=True)
    office_name = models.CharField(max_length=120)
    locality = models.CharField(max_length=120, blank=True, default="")   # office name without B.O / S.O / H.O
    office_type = models.CharField(max_length=2, choices=OfficeType.choices, default=OfficeType.BRANCH)
    is_delivery = models.BooleanField(default=True)
    # batch 36: linked to the masters (one row per real state / district / taluka, official names)
    state = models.ForeignKey(StateMaster, on_delete=models.SET_NULL, null=True, blank=True, related_name="pincode_offices")
    district = models.ForeignKey(DistrictMaster, on_delete=models.SET_NULL, null=True, blank=True, related_name="pincode_offices")
    taluka = models.ForeignKey(TalukaMaster, on_delete=models.SET_NULL, null=True, blank=True, related_name="pincode_offices")
    head_office = models.CharField(max_length=120, blank=True, default="")  # town of the related head post office
    division = models.CharField(max_length=80, blank=True, default="")
    region = models.CharField(max_length=80, blank=True, default="")
    circle = models.CharField(max_length=80, blank=True, default="")
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pincode_office"
        ordering = ["pincode", "office_name"]
        indexes = [
            models.Index(fields=["state", "district"], name="pin_state_district_idx"),
            models.Index(fields=["locality"], name="pin_locality_idx"),
        ]

    def __str__(self):
        return f"{self.pincode} {self.office_name}"
