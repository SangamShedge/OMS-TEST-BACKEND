"""
Batch 62: legal documents (Terms, Privacy, Billing terms, DPA, User terms, Biometric notice).

A kind's *effective* document = the latest published one whose effective_from has passed (blank = at once).
Who must accept (audience): OWNER = the company owner, ADMINS = owner + admin tier (2-step rule's admins),
ALL = every login of the company. Super admins never.
A minor change (major_change False) keeps an earlier acceptance valid: what counts is an acceptance of any version
published on or after the latest MAJOR version up to the effective one.
grace_days: for that many days after it takes effect the document is only shown (not blocking); after that every
API answers 428 LEGAL_ACCEPTANCE_REQUIRED until it is accepted (except reading / accepting the documents, my
profile, sign-in / sign-out, the kiosk and the app version check).
"""
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from .models import LegalAcceptance, LegalDocument

CACHE_SECONDS = 120


def _starts(d):
    return d.effective_from or d.published_at


def effective_documents(now=None):
    """{kind: LegalDocument} in force now."""
    now = now or timezone.now()
    out = {}
    for d in LegalDocument.objects.order_by("kind", "-published_at", "-id"):
        if d.kind in out:
            continue
        if _starts(d) <= now:
            out[d.kind] = d
    return out


def upcoming_documents(now=None):
    now = now or timezone.now()
    return [d for d in LegalDocument.objects.filter(effective_from__gt=now).order_by("effective_from")]


def _anchor(doc):
    """The latest major version at or before `doc` (acceptance of it or anything newer counts)."""
    if doc.major_change:
        return doc
    prev = LegalDocument.objects.filter(kind=doc.kind, published_at__lte=doc.published_at).exclude(pk=doc.pk) \
        .order_by("-published_at", "-id")
    for p in prev:
        if p.major_change:
            return p
    first = prev.last()
    return first or doc


def accepted(user, doc):
    a = _anchor(doc)
    return LegalAcceptance.objects.filter(user=user, document__kind=doc.kind,
                                          document__published_at__gte=a.published_at).exists()


def in_audience(user, org, doc):
    if user is None or org is None or getattr(user, "is_superuser", False):
        return False
    if doc.audience == "OWNER":
        return org.owner_id == user.id
    if doc.audience == "ADMINS":
        from app.accounts.security import is_admin_user
        return is_admin_user(user, org)
    return True


def status_for(user, org, now=None):
    """[{kind, kind_label, version, title, change_summary, effective_from, blocking, required_from, url}]
    documents this user still has to accept."""
    now = now or timezone.now()
    out = []
    enforced = enforcing()
    for kind, d in sorted(effective_documents(now).items()):
        if not d.requires_acceptance or not in_audience(user, org, d) or accepted(user, d):
            continue
        required_from = _starts(d) + timedelta(days=d.grace_days or 0)
        out.append({"kind": kind, "kind_label": d.get_kind_display(), "version": d.version, "title": d.title,
                    "document_id": d.id, "change_summary": d.change_summary or None, "url": d.url or None,
                    "effective_from": _starts(d), "required_from": required_from,
                    "blocking": enforced and now >= required_from})
    return out


def _sig():
    last = LegalDocument.objects.order_by("-published_at").values_list("published_at", flat=True).first()
    return last.timestamp() if last else 0


def enforcing():
    from .models import PlatformSubscriptionSettings
    return bool(PlatformSubscriptionSettings.get().enforce_legal_acceptance)


def blocking_kinds(user, org):
    """Cached 2 minutes per user (cleared on accept). Empty while the platform switch is off."""
    if not enforcing():
        return []
    key = f"legal-block:{user.id}:{org.id if org else 0}:{_sig()}"
    hit = cache.get(key)
    if hit is None:
        hit = [r["kind"] for r in status_for(user, org) if r["blocking"]]
        cache.set(key, hit, CACHE_SECONDS)
    return hit


def clear(user, org):
    cache.delete(f"legal-block:{user.id}:{org.id if org else 0}:{_sig()}")


ALLOWED_PREFIXES = (
    "subscriptions/legal/", "subscriptions/public/", "accounts/login", "accounts/logout", "accounts/refresh-token",
    "accounts/my-profile/", "accounts/app-version/", "attendance/kiosk/", "health",
)


def route_allowed(route):
    return any(route.startswith(p) for p in ALLOWED_PREFIXES)


def accept(user, org, request=None, kinds=None):
    """Accept the effective documents (all of the user's, or `kinds`). Returns [{kind, version}]."""
    from .signup import _client
    ip, ua = _client(request) if request is not None else ("", "")
    done = []
    for kind, d in effective_documents().items():
        if kinds and kind not in kinds:
            continue
        if not LegalAcceptance.objects.filter(document=d, user=user).exists():
            LegalAcceptance.objects.create(document=d, user=user, organization=org, ip=ip, user_agent=ua)
        done.append({"kind": kind, "version": d.version})
    clear(user, org)
    return done


def report(doc):
    """Acceptance of one document: totals + per company (people who must accept / accepted)."""
    from app.accounts.models import Organization, OrganizationMembership
    a = _anchor(doc)
    accepted_ids = set(LegalAcceptance.objects.filter(document__kind=doc.kind,
                                                      document__published_at__gte=a.published_at)
                       .values_list("user_id", flat=True))
    companies, need_total, done_total = [], 0, 0
    for org in Organization.objects.filter(is_active=True).select_related("owner").order_by("organization_name"):
        if doc.audience == "OWNER":
            users = [org.owner] if org.owner_id else []
        else:
            users = [m.user for m in OrganizationMembership.objects.filter(
                organization=org, is_active=True, user__is_active=True).select_related("user")]
            if doc.audience == "ADMINS":
                from app.accounts.security import is_admin_user
                users = [u for u in users if is_admin_user(u, org)]
        users = [u for u in users if u is not None and not u.is_superuser]
        need = len(users)
        done = sum(1 for u in users if u.id in accepted_ids)
        need_total += need
        done_total += done
        companies.append({"organization_id": org.id, "name": org.organization_name, "required": need,
                          "accepted": done, "pending": need - done,
                          "owner_accepted": bool(org.owner_id and org.owner_id in accepted_ids)})
    return {"document": {"id": doc.id, "kind": doc.kind, "version": doc.version, "audience": doc.audience},
            "required": need_total, "accepted": done_total, "pending": need_total - done_total,
            "companies": companies}
