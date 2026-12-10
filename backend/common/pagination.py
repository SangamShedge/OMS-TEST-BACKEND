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
