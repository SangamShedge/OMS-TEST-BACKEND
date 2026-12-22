from django.apps import AppConfig


class SubscriptionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "app.subscriptions"
    verbose_name = "Plans and subscriptions"

    def ready(self):
        # Batch 54: one check for every API: module in the plan + read-only when expired.
        from .enforce import install
        install()
