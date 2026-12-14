from django.apps import AppConfig


class StorageManagerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "app.storage_manager"
    verbose_name = "Storage management (super admin)"
