"""
Batch 57: encrypted text column (PAN, bank account number).

Stored as "enc1:<Fernet token>" when FIELD_ENCRYPTION_KEY is set (.env; generate once per server, NEVER change it
after data is saved, keep a copy in a safe place):
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
Without the key values are stored as plain text (as before), so local setups keep working.
Old plain values are read as they are; `python manage.py encrypt_sensitive_fields` encrypts them.
The app always sees the plain value (reads decrypt, writes encrypt). These columns cannot be searched in SQL.
"""
import logging

from django.conf import settings
from django.db import models

logger = logging.getLogger(__name__)
PREFIX = "enc1:"
_fernet = None
_loaded = False


def _key():
    value = getattr(settings, "FIELD_ENCRYPTION_KEY", None)
    if value:
        return value
    try:
        from decouple import config
        return config("FIELD_ENCRYPTION_KEY", default="")
    except Exception:
        return ""


def fernet():
    global _fernet, _loaded
    if not _loaded:
        _loaded = True
        k = _key()
        if k:
            from cryptography.fernet import Fernet
            _fernet = Fernet(k.encode() if isinstance(k, str) else k)
    return _fernet


def reset_cache():
    global _fernet, _loaded
    _fernet, _loaded = None, False


def encryption_on():
    return fernet() is not None


def encrypt(value):
    if value in (None, "") or str(value).startswith(PREFIX):
        return value
    f = fernet()
    if f is None:
        return value
    return PREFIX + f.encrypt(str(value).encode()).decode()


def decrypt(value):
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return value
    f = fernet()
    if f is None:
        logger.error("Encrypted value found but FIELD_ENCRYPTION_KEY is not set")
        return value
    try:
        return f.decrypt(value[len(PREFIX):].encode()).decode()
    except Exception:
        logger.error("Could not decrypt a value (wrong FIELD_ENCRYPTION_KEY?)")
        return value


class EncryptedCharField(models.CharField):
    """A CharField whose value is encrypted in the database. max_length checks the plain value (as before, so forms
    and API validation do not change); the column itself is `storage_length` long (room for the token)."""

    def __init__(self, *args, storage_length=255, **kwargs):
        self.storage_length = storage_length
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        kwargs["storage_length"] = self.storage_length
        return name, path, args, kwargs

    def db_type_parameters(self, connection):
        params = dict(super().db_type_parameters(connection))
        params["max_length"] = self.storage_length
        return params

    def from_db_value(self, value, expression, connection):
        return decrypt(value)

    def to_python(self, value):
        return decrypt(super().to_python(value))

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt(value)
