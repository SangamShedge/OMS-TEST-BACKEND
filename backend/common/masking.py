"""
Batch 21: mask sensitive values in API responses without changing the keys.

  bank account  50100234567890 -> XXXXXXXXXX7890
  UPI ID        ravi@okhdfc    -> ra**@okhdfc
  PAN           ABCDE1234F     -> XXXXXX234F

Who sees the full value is decided by the serializer (full_access); the
default without a request is masked. On update, a value that equals the
masked form of the stored value is dropped, so an edit form that was filled
from a masked response never overwrites the real value.
"""


def mask_account(value):
    value = (value or "").strip()
    if not value:
        return value
    return "X" * max(len(value) - 4, 0) + value[-4:]


def mask_upi(value):
    value = (value or "").strip()
    if not value or "@" not in value:
        return mask_account(value)
    handle, domain = value.split("@", 1)
    return f"{handle[:2]}{'*' * max(len(handle) - 2, 2)}@{domain}"


def mask_pan(value):
    value = (value or "").strip()
    if not value:
        return value
    return "X" * max(len(value) - 4, 0) + value[-4:]


MASKERS = {
    "bank_account_number": mask_account,
    "upi_id": mask_upi,
    "pan_number": mask_pan,
}


def mask_value(field, value):
    if value in (None, ""):
        return value
    return MASKERS.get(field, mask_account)(value)


def looks_masked(value):
    return isinstance(value, str) and ("X" * 2 in value.upper() or "**" in value)


class MaskSensitiveFieldsMixin:
    """
    For ModelSerializers. Set `masked_fields` and implement
    full_access(instance, request) -> bool.
    """
    masked_fields = ()

    def full_access(self, instance, request):
        return False

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request") if hasattr(self, "context") else None
        allowed = False
        if request is not None and getattr(request, "user", None) and request.user.is_authenticated:
            try:
                allowed = self.full_access(instance, request)
            except Exception:
                allowed = False
        if not allowed:
            for field in self.masked_fields:
                if field in data:
                    data[field] = mask_value(field, data[field])
        return data


class IgnoreMaskedInputMixin:
    """
    For update serializers. A sensitive field sent back exactly as its masked
    form (unchanged in an edit form) is removed from the input; any other
    value is validated and saved normally.
    """
    masked_fields = ()

    def to_internal_value(self, data):
        instance = getattr(self, "instance", None)
        if instance is not None and hasattr(data, "keys"):
            drop = []
            for field in self.masked_fields:
                if field in data:
                    sent = data.get(field)
                    current = getattr(instance, field, None)
                    if current and looks_masked(sent) and sent == mask_value(field, current):
                        drop.append(field)
            if drop:
                data = data.copy() if hasattr(data, "copy") else dict(data)
                for field in drop:
                    try:
                        data.pop(field)
                    except KeyError:
                        pass
        return super().to_internal_value(data)
