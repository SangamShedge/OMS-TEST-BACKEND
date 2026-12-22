"""
Batch 58: optional error tracking with Sentry.

In config/settings.py (at the end):

    from common.sentry import init_sentry
    init_sentry()

.env (all optional; no SENTRY_DSN = Sentry stays off and nothing changes):
    SENTRY_DSN=https://<key>@o<org>.ingest.sentry.io/<project>
    SENTRY_ENVIRONMENT=production
    SENTRY_TRACES_SAMPLE_RATE=0.0      # performance tracing share, 0.0 - 1.0

requirements.txt: sentry-sdk==2.78.0 (only needed when SENTRY_DSN is set; 3.x changed its options and is
refused here, the app keeps running with Sentry off).

Privacy: send_default_pii=False (no IP addresses, cookies or user details) and request bodies, passwords,
tokens, PAN and bank numbers are scrubbed before an event leaves the server.
"""
import os

_STATE = {"enabled": False, "detail": "SENTRY_DSN is not set: error tracking is off"}

SCRUB_KEYS = ("password", "pwd", "token", "secret", "authorization", "otp", "code", "pan", "bank", "account",
              "aadhaar", "key", "signature", "cookie")


def _scrub(value, depth=0):
    if depth > 6:
        return value
    if isinstance(value, dict):
        return {k: ("[removed]" if any(s in str(k).lower() for s in SCRUB_KEYS) else _scrub(v, depth + 1))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, depth + 1) for v in value]
    return value


def before_send(event, hint):
    request = event.get("request") or {}
    request.pop("data", None)            # never send request bodies
    request.pop("cookies", None)
    if "headers" in request:
        request["headers"] = _scrub(request["headers"])
    event["request"] = request
    if "extra" in event:
        event["extra"] = _scrub(event["extra"])
    for exc in (event.get("exception") or {}).get("values", []) or []:
        for frame in (exc.get("stacktrace") or {}).get("frames", []) or []:
            if "vars" in frame:
                frame["vars"] = _scrub(frame["vars"])
    return event


def _env(name, default=""):
    try:
        from decouple import config
        return config(name, default=default)
    except Exception:                                          # noqa: BLE001
        return os.environ.get(name, default)


def init_sentry():
    dsn = (_env("SENTRY_DSN", "") or "").strip()
    if not dsn:
        _STATE.update(enabled=False, detail="SENTRY_DSN is not set: error tracking is off")
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.celery import CeleryIntegration
        from sentry_sdk.integrations.django import DjangoIntegration
    except ImportError:
        _STATE.update(enabled=False, detail="SENTRY_DSN is set but sentry-sdk is not installed (pip install sentry-sdk)")
        return False
    try:
        rate = float(_env("SENTRY_TRACES_SAMPLE_RATE", "0") or 0)
    except ValueError:
        rate = 0.0
    if not str(getattr(sentry_sdk, "VERSION", "2")).startswith("2."):
        _STATE.update(enabled=False, detail=f"sentry-sdk {getattr(sentry_sdk, 'VERSION', '?')} is not supported: "
                                            "install sentry-sdk==2.78.0")
        return False
    try:
        sentry_sdk.init(dsn=dsn, environment=_env("SENTRY_ENVIRONMENT", "production") or "production",
                        release=_env("APP_VERSION", "") or None, traces_sample_rate=max(0.0, min(rate, 1.0)),
                        send_default_pii=False, before_send=before_send,
                        integrations=[DjangoIntegration(), CeleryIntegration()])
    except Exception as exc:                                   # noqa: BLE001 - Sentry must never stop the app
        _STATE.update(enabled=False, detail=f"Sentry could not start: {exc}")
        return False
    _STATE.update(enabled=True, detail="Sentry is on (" + (_env("SENTRY_ENVIRONMENT", "production") or "production") + ")")
    return True


def sentry_status():
    return _STATE["enabled"], _STATE["detail"]
