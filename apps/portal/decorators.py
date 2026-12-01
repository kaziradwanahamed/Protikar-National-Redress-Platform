"""
Portal RBAC view decorators (strict, role-first).

Behaviour:
  * Unauthenticated request  -> redirect to ``/login/?next=<path>`` (302).
    For HTMX requests an ``HX-Redirect`` header is used instead so htmx navigates.
  * Authenticated wrong role  -> HTTP 403 (HTMX -> ``action_toast.html``;
    otherwise the full ``portal/403_forbidden.html`` page).
  * ``is_superuser`` (Super Admin) -> always allowed (full cross-role access).
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from urllib.parse import urlencode

from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from apps.accounts.rbac import (
    ROLE_HOME_URL,
    ROLE_LABELS,
    PortalRole,
    get_portal_role,
)

LOGIN_PATH = "/login/"


def _is_htmx(request) -> bool:
    return (
        request.headers.get("HX-Request") == "true"
        or bool(getattr(request, "htmx", False))
    )


def _lang(request) -> str:
    lang = request.session.get("portal_lang") or request.GET.get("lang") or "en"
    return lang if lang in ("en", "bn") else "en"


def _default_denied_message(lang: str) -> str:
    if lang == "bn":
        return "অনুমতি নেই — এই কাজটি আপনার বর্তমান রোলের জন্য অনুমোদিত নয়।"
    return "Permission denied — this action is not authorised for your current role."


def _safe_next(request) -> str:
    """A safe same-origin path to return to after login."""
    candidate = request.get_full_path()
    if _is_htmx(request):
        # htmx endpoints aren't landing pages — prefer the page the user was on.
        referer = request.META.get("HTTP_REFERER", "")
        from urllib.parse import urlsplit

        path = urlsplit(referer).path if referer else ""
        candidate = (path + ("?" + urlsplit(referer).query if urlsplit(referer).query else "")) if path else "/"
    if candidate and url_has_allowed_host_and_scheme(candidate, allowed_hosts=None):
        return candidate
    return "/"


def login_redirect(request):
    """Redirect an unauthenticated request to the login page (HTMX-aware)."""
    login_url = f"{LOGIN_PATH}?{urlencode({'next': _safe_next(request)})}"
    if _is_htmx(request):
        resp = HttpResponse(status=200)
        resp["HX-Redirect"] = login_url
        return resp
    return redirect(login_url)


def forbidden_response(request, allowed_roles: tuple[PortalRole, ...] = (), message: str | None = None):
    """Build the correct 403 for an authenticated-but-unauthorised request."""
    role = get_portal_role(request.user)
    lang = _lang(request)
    if _is_htmx(request):
        return render(
            request,
            "portal/partials/action_toast.html",
            {"ok": False, "message": message or _default_denied_message(lang)},
            status=403,
        )
    label_key = "bn" if lang == "bn" else "en"
    context = {
        "active_nav": "",
        "current_role_label": ROLE_LABELS[role][label_key],
        "current_role_value": role.value,
        "required_role_labels": [ROLE_LABELS[r][label_key] for r in allowed_roles],
        "denied_message": message or _default_denied_message(lang),
        "home_url": ROLE_HOME_URL[role],
        "is_guest": role == PortalRole.GUEST,
    }
    return render(request, "portal/403_forbidden.html", context, status=403)


def require_portal_roles(*allowed_roles: PortalRole) -> Callable:
    """
    Gate a view to the given roles. Unauthenticated -> login redirect;
    superuser -> always allowed; authenticated wrong role -> 403.
    """
    allowed = tuple(allowed_roles)

    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def _wrapped(request, *args, **kwargs):
            user = getattr(request, "user", None)
            if user is None or not getattr(user, "is_authenticated", False):
                return login_redirect(request)
            if getattr(user, "is_superuser", False):
                return view(request, *args, **kwargs)
            if get_portal_role(user) in allowed:
                return view(request, *args, **kwargs)
            return forbidden_response(request, allowed)

        _wrapped.allowed_portal_roles = allowed
        return _wrapped

    return decorator


def require_portal_login(view: Callable) -> Callable:
    """Gate a view to any authenticated portal user (else login redirect)."""

    @wraps(view)
    def _wrapped(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            return view(request, *args, **kwargs)
        return login_redirect(request)

    return _wrapped
