"""
Canonical Role-Based Access Control (RBAC) for the portal — strict, role-first,
zero cross-role visibility.

Single source of truth mapping a Django ``User`` onto one effective portal role,
and the predicates every decorator / context processor / template reads.

Strict access matrix
---------------------
==================  =========================================================
PortalRole          May enter (besides the always-public Analytics / SRS)
==================  =========================================================
GUEST               nothing — redirected to /login/?next=...
CITIZEN             /  (Citizen Portal)                    [citizen, whistleblower]
UDC_OPERATOR        /udc/
OFFICER             /officer/   + /htmx/officer/*          [GRO, Supervisor]
FIELD_WORKER        /officer/field/  + /htmx/field/*
COMMAND             /command/   + /htmx/command/* + /command/export/*
SUPER_ADMIN         EVERYTHING (/, /udc/, /officer/, /officer/field/,
                    /command/, /analytics/, /admin/)       [is_superuser]
==================  =========================================================

No role may enter another role's workspace — only SUPER_ADMIN crosses roles.
``/analytics/`` and ``/srs-matrix/`` stay public for everyone (incl. guests).

Role resolution order (first match wins):
    is_superuser                      -> SUPER_ADMIN
    account_type == ARBITRATOR        -> COMMAND   (command_admin, dc_dhaka_arbitrator)
    doptor_role_level == APPELLATE    -> COMMAND
    account_type == CITIZEN           -> CITIZEN
    account_type == OFFICER, GRO/SUP  -> OFFICER
    account_type == OFFICER, FIELD    -> UDC_OPERATOR (on a UDC seat) else FIELD_WORKER
    anything else (authenticated)     -> GUEST-role (no workspace; 403, never a redirect)
"""

from __future__ import annotations

import enum
import hashlib

from django.conf import settings

from apps.accounts.models import User
from apps.organogram.models import DoptorSeat, RoleLevel


class PortalRole(enum.StrEnum):
    """The closed set of effective portal roles (string-valued for templates)."""

    GUEST = "GUEST"
    CITIZEN = "CITIZEN"
    WHISTLEBLOWER = "WHISTLEBLOWER"  # protected, anonymous Vault-sealed filer
    UDC_OPERATOR = "UDC_OPERATOR"
    OFFICER = "OFFICER"  # GRO & Unit Supervisor
    FIELD_WORKER = "FIELD_WORKER"
    COMMAND = "COMMAND"  # Command Admin & DC Arbitrator
    AUTHORITY_OFFICER = "AUTHORITY_OFFICER"  # multi-tier jurisdiction oversight (/authority/)
    SUPER_ADMIN = "SUPER_ADMIN"  # is_superuser — full access everywhere


# Bilingual labels surfaced on the 403 page / permission-denied toasts / login.
ROLE_LABELS: dict[PortalRole, dict[str, str]] = {
    PortalRole.GUEST: {"en": "Guest / Public", "bn": "অতিথি / পাবলিক"},
    PortalRole.CITIZEN: {"en": "Citizen", "bn": "নাগরিক"},
    PortalRole.WHISTLEBLOWER: {"en": "Whistleblower", "bn": "গোপন তথ্যদাতা"},
    PortalRole.UDC_OPERATOR: {"en": "UDC Operator", "bn": "ইউডিসি উদ্যোক্তা"},
    PortalRole.OFFICER: {"en": "GRO / Unit Supervisor", "bn": "অনিক / ইউনিট সুপারভাইজার"},
    PortalRole.FIELD_WORKER: {"en": "Field Worker", "bn": "মাঠকর্মী"},
    PortalRole.COMMAND: {"en": "Command / DC Arbitrator", "bn": "কমান্ড / জেলা সালিসকারী"},
    PortalRole.AUTHORITY_OFFICER: {"en": "Authority Officer", "bn": "কর্তৃপক্ষ কর্মকর্তা"},
    PortalRole.SUPER_ADMIN: {"en": "Super Admin", "bn": "সুপার অ্যাডমিন"},
}

# Where each role lands after login / "back to your workspace".
ROLE_HOME_URL: dict[PortalRole, str] = {
    PortalRole.GUEST: "/login/",
    PortalRole.CITIZEN: "/",
    PortalRole.WHISTLEBLOWER: "/whistleblower/",
    PortalRole.UDC_OPERATOR: "/udc/",
    PortalRole.OFFICER: "/officer/",
    PortalRole.FIELD_WORKER: "/officer/field/",
    PortalRole.COMMAND: "/command/",
    PortalRole.AUTHORITY_OFFICER: "/authority/",
    PortalRole.SUPER_ADMIN: "/command/",
}

_OFFICER_ROLE_LEVELS: frozenset[str] = frozenset({RoleLevel.GRO, RoleLevel.SUPERVISOR})


# ---------------------------------------------------------------------------
# Role resolution
# ---------------------------------------------------------------------------
def _is_udc_seat(user) -> bool:
    """True when a government OFFICER occupies a Union Digital Center seat."""
    seat_id = getattr(user, "doptor_seat_id", "") or ""
    if not seat_id:
        return False
    if "UDC" in seat_id.upper():
        return True
    seat = (
        DoptorSeat.objects.select_related("office")
        .filter(doptor_seat_id=seat_id)
        .first()
    )
    if seat is not None and seat.office is not None:
        haystack = (
            f"{seat.office.doptor_office_id} {seat.office.office_code} {seat.office.name_en}"
        ).upper()
        return "UDC" in haystack or "UNION DIGITAL" in haystack
    return False


def get_portal_role(user) -> PortalRole:
    """Resolve the single effective :class:`PortalRole` for ``user`` (never raises)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return PortalRole.GUEST

    # Super Admin trumps everything.
    if getattr(user, "is_superuser", False):
        return PortalRole.SUPER_ADMIN

    # Multi-tier oversight authority (Ministry / DC / Upazila / Union / City Corp).
    if getattr(user, "authority_tier", ""):
        return PortalRole.AUTHORITY_OFFICER

    # Command tier (NOT superuser): Cabinet arbitrators & appellate officers.
    if (
        user.account_type == User.AccountType.ARBITRATOR
        or getattr(user, "doptor_role_level", "") == RoleLevel.APPELLATE
    ):
        return PortalRole.COMMAND

    if user.account_type == User.AccountType.CITIZEN:
        if getattr(user, "is_whistleblower", False):
            return PortalRole.WHISTLEBLOWER
        return PortalRole.CITIZEN

    if user.account_type == User.AccountType.OFFICER:
        level = getattr(user, "doptor_role_level", "") or ""
        if level in _OFFICER_ROLE_LEVELS:
            return PortalRole.OFFICER
        if level == RoleLevel.FIELD_WORKER:
            return PortalRole.UDC_OPERATOR if _is_udc_seat(user) else PortalRole.FIELD_WORKER

    # Authenticated but no recognised portal workspace (e.g. SYSTEM / ESB service
    # account). Grants no workspace: decorators 403 (they never redirect an
    # already-authenticated user, which keys off is_authenticated, not this value).
    return PortalRole.GUEST


# ---------------------------------------------------------------------------
# Strict workspace permissions (no cross-role access; SUPER_ADMIN crosses all)
# ---------------------------------------------------------------------------
def can_access_citizen(role: PortalRole) -> bool:
    return role in (PortalRole.CITIZEN, PortalRole.SUPER_ADMIN)


def can_access_whistleblower(role: PortalRole) -> bool:
    return role in (PortalRole.WHISTLEBLOWER, PortalRole.SUPER_ADMIN)


def can_access_udc(role: PortalRole) -> bool:
    return role in (PortalRole.UDC_OPERATOR, PortalRole.SUPER_ADMIN)


def can_access_officer(role: PortalRole) -> bool:
    return role in (PortalRole.OFFICER, PortalRole.SUPER_ADMIN)


def can_access_field(role: PortalRole) -> bool:
    return role in (PortalRole.FIELD_WORKER, PortalRole.SUPER_ADMIN)


def can_access_command(role: PortalRole) -> bool:
    return role in (PortalRole.COMMAND, PortalRole.SUPER_ADMIN)


def can_access_authority(role: PortalRole) -> bool:
    return role in (PortalRole.AUTHORITY_OFFICER, PortalRole.SUPER_ADMIN)


def nav_permissions_for(user) -> dict:
    """
    Per-role navbar permissions for ``base.html``: each role sees ONLY its own
    workspace tab plus the always-public Analytics / SRS. Super Admin sees all.
    """
    role = get_portal_role(user)
    labels = ROLE_LABELS[role]
    return {
        "role": role.value,
        "role_label_en": labels["en"],
        "role_label_bn": labels["bn"],
        "home_url": ROLE_HOME_URL[role],
        "is_authenticated": bool(user is not None and getattr(user, "is_authenticated", False)),
        "is_super_admin": role == PortalRole.SUPER_ADMIN,
        # Always-public workspaces.
        "can_access_analytics": True,
        "can_access_srs": True,
        # Strictly role-gated workspaces.
        "can_access_citizen": can_access_citizen(role),
        "can_access_whistleblower": can_access_whistleblower(role),
        "can_access_udc": can_access_udc(role),
        "can_access_officer": can_access_officer(role),
        "can_access_field": can_access_field(role),
        "can_access_command": can_access_command(role),
        "can_access_authority": can_access_authority(role),
    }


def primary_workspace_url(user) -> str:
    """The landing URL for ``user``'s role (used as the post-login default)."""
    return ROLE_HOME_URL[get_portal_role(user)]


# ---------------------------------------------------------------------------
# Self-service registration (public /login/ "Create account" tab)
# ---------------------------------------------------------------------------
# Roles a member of the public may self-register as on /login/. SUPER_ADMIN is
# deliberately excluded — superusers are provisioned out-of-band, never through
# a public form.
SELF_REGISTRABLE_ROLE_VALUES: frozenset[str] = frozenset(
    {
        PortalRole.CITIZEN.value,
        PortalRole.UDC_OPERATOR.value,
        PortalRole.OFFICER.value,
        PortalRole.FIELD_WORKER.value,
        PortalRole.COMMAND.value,
    }
)


def registration_user_fields(role_value: str, unique_suffix: str) -> dict | None:
    """
    Map a self-registration role choice onto the concrete ``User`` attributes that
    make :func:`get_portal_role` resolve the new account back to that same role.

    Returns ``None`` for any value that is not self-registrable (e.g. SUPER_ADMIN),
    so the view rejects it. ``unique_suffix`` is a short token used to build a
    per-account placeholder seat id, keeping self-registered officers from sharing
    seat-isolation scope. UDC vs. plain Field Worker is decided purely by whether
    the seat id contains "UDC" (see :func:`_is_udc_seat`).
    """
    if role_value not in SELF_REGISTRABLE_ROLE_VALUES:
        return None
    if role_value == PortalRole.CITIZEN.value:
        return {"account_type": User.AccountType.CITIZEN}
    if role_value == PortalRole.UDC_OPERATOR.value:
        # OFFICER + FIELD_WORKER level occupying a UDC seat -> UDC_OPERATOR.
        return {
            "account_type": User.AccountType.OFFICER,
            "doptor_role_level": RoleLevel.FIELD_WORKER,
            "doptor_seat_id": f"SEAT-UDC-SELF-{unique_suffix}",
        }
    if role_value == PortalRole.OFFICER.value:
        return {
            "account_type": User.AccountType.OFFICER,
            "doptor_role_level": RoleLevel.GRO,
            "doptor_seat_id": f"SEAT-GRO-SELF-{unique_suffix}",
        }
    if role_value == PortalRole.FIELD_WORKER.value:
        # A non-UDC seat keeps this a FIELD_WORKER (not a UDC_OPERATOR).
        return {
            "account_type": User.AccountType.OFFICER,
            "doptor_role_level": RoleLevel.FIELD_WORKER,
            "doptor_seat_id": f"SEAT-FIELD-SELF-{unique_suffix}",
        }
    if role_value == PortalRole.COMMAND.value:
        return {
            "account_type": User.AccountType.ARBITRATOR,
            "doptor_role_level": RoleLevel.APPELLATE,
            "doptor_seat_id": f"SEAT-CMD-SELF-{unique_suffix}",
        }
    return None  # pragma: no cover - defensive; all branches covered above


# ---------------------------------------------------------------------------
# Seat / assignment isolation (finer-grained, within /officer/ and /officer/field/)
# ---------------------------------------------------------------------------
def get_controlled_seat_ids(user) -> set[str]:
    """Own ``doptor_seat_id`` plus every subordinate seat beneath it."""
    seat_id = getattr(user, "doptor_seat_id", "") or ""
    if not seat_id:
        return set()
    controlled: set[str] = {seat_id}
    root = DoptorSeat.objects.filter(doptor_seat_id=seat_id).first()
    if root is None:
        return controlled
    frontier = [root]
    guard = 0
    while frontier and guard < 10_000:
        children = list(DoptorSeat.objects.filter(parent_seat__in=frontier, is_active=True))
        next_frontier = []
        for child in children:
            guard += 1
            if child.doptor_seat_id not in controlled:
                controlled.add(child.doptor_seat_id)
                next_frontier.append(child)
        frontier = next_frontier
    return controlled


def active_assignment_seat_ids(complaint) -> set[str]:
    return set(
        complaint.assignments.filter(is_active=True).values_list("doptor_seat_id", flat=True)
    )


def officer_can_act_on_complaint(user, complaint) -> bool:
    """GRO / Unit-Supervisor seat isolation; SUPER_ADMIN bypasses."""
    if get_portal_role(user) == PortalRole.SUPER_ADMIN:
        return True
    controlled = get_controlled_seat_ids(user)
    if not controlled:
        return False
    return bool(controlled & active_assignment_seat_ids(complaint))


def field_worker_can_handle(user, complaint) -> bool:
    """Field Worker assignment isolation; SUPER_ADMIN bypasses."""
    if get_portal_role(user) == PortalRole.SUPER_ADMIN:
        return True
    seat_id = getattr(user, "doptor_seat_id", "") or ""
    if not seat_id:
        return False
    return seat_id in active_assignment_seat_ids(complaint)


# ---------------------------------------------------------------------------
# Citizen "Two-Key" ownership
# ---------------------------------------------------------------------------
def portal_session_uct_hash(request) -> str:
    """Deterministic portal UCT hash: user.id when authenticated, else client IP."""
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        seed = str(user.id)
    else:
        seed = request.META.get("REMOTE_ADDR", "guest")
    return hashlib.sha256(f"portal:{seed}".encode()).hexdigest()


def owned_uct_hashes(request) -> set[str]:
    """Every citizen_uct_hash the requester owns (session hash + profile hashes)."""
    hashes = {portal_session_uct_hash(request)}
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        profile = getattr(user, "citizen_profile", None)
        if profile is not None:
            if profile.pseudonymous_public_hash:
                hashes.add(profile.pseudonymous_public_hash)
            if profile.unified_citizen_token:
                hashes.add(profile.unified_citizen_token)
    return hashes


def citizen_owns_complaint(request, complaint) -> bool:
    """
    True when the requester owns ``complaint.citizen_uct_hash``. Documented demo
    convenience: under DEBUG/DEMO_MODE the seeded ``citizen_demo`` account may
    verify any seeded demo case.
    """
    if complaint.citizen_uct_hash and complaint.citizen_uct_hash in owned_uct_hashes(request):
        return True
    demo_enabled = bool(
        getattr(settings, "DEBUG", False) or getattr(settings, "DEMO_MODE", False)
    )
    user = getattr(request, "user", None)
    if (
        demo_enabled
        and user is not None
        and getattr(user, "is_authenticated", False)
        and user.username == "citizen_demo"
    ):
        return True
    return False
