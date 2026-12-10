from django.apps import AppConfig


class TaxConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "app.tax"
    verbose_name = "Income tax (TDS on salary)"
