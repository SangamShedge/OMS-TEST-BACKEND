"""
Optional pagination (batch 29). Lists keep returning everything unless the
caller sends "page"; then they return one page plus a "pagination" key:

    {"page": 2, "page_size": 50, "total": 431, "total_pages": 9}

    rows, pagination = paginate(request, queryset)
    ... serialize rows ...
    if pagination: response["pagination"] = pagination
"""
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


class PaginationError(ValueError):
    pass


def paginate(request, queryset, default_size=DEFAULT_PAGE_SIZE, max_size=MAX_PAGE_SIZE):
    data = getattr(request, "data", None) or {}
    if data.get("page") in (None, ""):
        return queryset, None
    try:
        page = max(int(data.get("page")), 1)
        size = min(max(int(data.get("page_size") or default_size), 1), max_size)
    except (TypeError, ValueError):
        raise PaginationError("page and page_size must be numbers.")
    total = queryset.count() if hasattr(queryset, "count") and not isinstance(queryset, list) else len(queryset)
    start = (page - 1) * size
    rows = queryset[start:start + size]
    return rows, {"page": page, "page_size": size, "total": total,
                  "total_pages": (total + size - 1) // size if total else 0}


def page_or_cap(request, queryset, default_size=DEFAULT_PAGE_SIZE, max_size=MAX_PAGE_SIZE):
    """
    Batch 52: "page" sent -> one page (as paginate). No "page" -> everything as before, but never more than
    settings.LIST_SAFETY_CAP rows (default 500); when the cap is hit the second value is
    {"page": 1, "page_size": cap, "total": N, "total_pages": ..., "truncated": True}, otherwise None.
    """
    rows, pagination = paginate(request, queryset, default_size, max_size)
    if pagination is not None:
        return rows, pagination
    from django.conf import settings
    cap = int(getattr(settings, "LIST_SAFETY_CAP", 500) or 500)
    head = list(queryset[:cap + 1])
    if len(head) <= cap:
        return head, None
    total = len(queryset) if isinstance(queryset, list) else queryset.count()
    return head[:cap], {"page": 1, "page_size": cap, "total": total,
                        "total_pages": (total + cap - 1) // cap, "truncated": True}
