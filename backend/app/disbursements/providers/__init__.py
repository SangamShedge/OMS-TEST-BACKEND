import json

from cryptography.fernet import Fernet
from django.conf import settings

from .cashfree import Cashfree
from .razorpayx import RazorpayX


PROVIDERS = {"RAZORPAYX": RazorpayX, "CASHFREE": Cashfree}


def encrypt(data):
    return Fernet(settings.DISBURSEMENTS_ENCRYPTION_KEY).encrypt(json.dumps(data).encode()).decode()


def decrypt(ciphertext):
    return json.loads(Fernet(settings.DISBURSEMENTS_ENCRYPTION_KEY).decrypt(ciphertext.encode()))


def get_provider(configuration):
    return PROVIDERS[configuration.provider](decrypt(configuration.encrypted_credentials))
