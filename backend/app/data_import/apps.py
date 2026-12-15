from django.apps import AppConfig


class DataImportConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "app.data_import"
    verbose_name = "Data import (employees, leave balances, salary)"
