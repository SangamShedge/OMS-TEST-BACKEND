from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'app.accounts'

    def ready(self):
        # Batch 51: field__codecontains (code search without hyphens)
        from common.lookups import register
        register()
