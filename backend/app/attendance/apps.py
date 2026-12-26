from django.apps import AppConfig


class AttendanceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'app.attendance'

    def ready(self):
        from . import signals  # noqa: F401  batch 63: face signatures follow the employee's photo
