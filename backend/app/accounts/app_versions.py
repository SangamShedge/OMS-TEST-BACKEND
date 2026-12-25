"""Batch 62: app version control (see models.AppVersion)."""
import re

from django.core.cache import cache

CACHE_KEY = "app-versions:v1"


def parse(v):
    """'1.4.2', 'v1.4', '1.4.2+15', '1.4.2 (15)' -> (1, 4, 2). Bad text -> None."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+){0,3})", str(v or ""))
    if not m:
        return None
    parts = [int(x) for x in m.group(1).split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def _rows():
    rows = cache.get(CACHE_KEY)
    if rows is None:
        from .models import AppVersion
        rows = {a.platform: {"latest": a.latest_version, "min": a.min_supported_version, "store_url": a.store_url,
                             "message": a.message, "force_message": a.force_message, "active": a.is_active}
                for a in AppVersion.objects.all()}
        cache.set(CACHE_KEY, rows, 300)
    return rows


def clear():
    cache.delete(CACHE_KEY)


def check(platform, version):
    """{update NONE|OPTIONAL|REQUIRED, latest_version, min_supported_version, store_url, message} or None when the
    platform is not set up / not active / the version cannot be read (never blocks then)."""
    row = _rows().get(str(platform or "").upper())
    have = parse(version)
    if not row or not row["active"] or have is None:
        return None
    mn, latest = parse(row["min"]), parse(row["latest"])
    update = "NONE"
    if mn and have < mn:
        update = "REQUIRED"
    elif latest and have < latest:
        update = "OPTIONAL"
    msg = ""
    if update == "REQUIRED":
        msg = row["force_message"] or "A new version is required. Please update the app to continue."
    elif update == "OPTIONAL":
        msg = row["message"] or "A new version of the app is available."
    return {"update": update, "latest_version": row["latest"] or None, "min_supported_version": row["min"] or None,
            "store_url": row["store_url"] or None, "message": msg}
