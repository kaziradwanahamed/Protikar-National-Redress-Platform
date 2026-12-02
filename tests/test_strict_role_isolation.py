"""
Strict role-first login + zero-cross-role workspace isolation.

Covers:
  1. Guests are REDIRECTED to /login/?next=... from every protected workspace;
     /analytics/ and /login/ stay public.
  2. The full role x workspace access matrix: each role reaches ONLY its own
     workspace (200) and is 403 on every other role's workspace.
  3. Super Admin (is_superuser) reaches every workspace.
  4. Navbar renders only the links permitted for the logged-in role.
  5. The /login/ POST authenticates by phone/email and redirects to the role
     home; /logout/ ends the session.
"""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from apps.accounts.models import CitizenProfile, User
from apps.accounts.rbac import get_portal_role
from apps.organogram.models import DoptorOffice, DoptorSeat, RoleLevel

pytestmark = pytest.mark.django_db

MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"
PASSWORD = "Demo@2026-STRICT"

# Workspace key -> URL
WORKSPACES = {
    "citizen": "/",
    "whistleblower": "/whistleblower/",
    "udc": "/udc/",
    "officer": "/officer/",
    "field": "/officer/field/",
    "command": "/command/",
}

# Which single workspace each role may enter (super = all).
ROLE_ALLOWED = {
    "citizen": {"citizen"},
    "whistleblower": {"whistleblower"},
    "udc": {"udc"},
    "gro": {"officer"},
    "field": {"field"},
    "command": {"command"},
    "super": set(WORKSPACES),
}


@pytest.fixture
def roles(db):
    """Create one user per role with the exact attributes strict RBAC resolves on."""
    cab = DoptorOffice.objects.create(
        doptor_office_id="STR-OFF-CAB", office_code="STR-CAB", name_en="Cabinet Cell",
        office_layer=DoptorOffice.OfficeLayer.MINISTRY, bbs_geo_code="30",
    )
    dncc = DoptorOffice.objects.create(
        doptor_office_id="STR-OFF-DNCC", office_code="STR-DNCC", name_en="DNCC Z2",
        office_layer=DoptorOffice.OfficeLayer.CITY_CORP, bbs_geo_code="302648",
    )
    dpdc = DoptorOffice.objects.create(
        doptor_office_id="STR-OFF-DPDC", office_code="STR-DPDC", name_en="DPDC Mirpur",
        office_layer=DoptorOffice.OfficeLayer.UTILITY, bbs_geo_code="302648",
    )
    udc_office = DoptorOffice.objects.create(
        doptor_office_id="STR-OFF-UDC", office_code="STR-UDC-SAVAR", name_en="Savar UDC",
        office_layer=DoptorOffice.OfficeLayer.UPAZILA, bbs_geo_code="302672",
    )
    for sid, office, role in [
        ("SEAT-DNCC-Z2-GRO", dncc, RoleLevel.GRO),
        ("SEAT-DPDC-MIRPUR-SUP", dpdc, RoleLevel.SUPERVISOR),
        ("SEAT-DPDC-MIRPUR-FW", dpdc, RoleLevel.FIELD_WORKER),
        ("SEAT-UDC-SAVAR-01", udc_office, RoleLevel.FIELD_WORKER),
        ("SEAT-CABINET-CMD-01", cab, RoleLevel.APPELLATE),
    ]:
        DoptorSeat.objects.create(
            doptor_seat_id=sid, office=office, designation_en=sid,
            role_level=role, incumbent_officer_id=f"EMP-{sid}",
        )

    def mk(username, atype, seat="", level="", superu=False, whistle=False):
        return User.objects.create_user(
            username=username, password=PASSWORD, phone_number=f"+88017110{username[:5]}",
            email=f"{username}@protikar.test", account_type=atype,
            doptor_seat_id=seat, doptor_role_level=level, is_superuser=superu, is_staff=superu,
            is_whistleblower=whistle, is_active=True,
        )

    OFF = User.AccountType.OFFICER
    return {
        "citizen": mk("citizen", User.AccountType.CITIZEN),
        # Whistleblower: a CITIZEN-type account flagged is_whistleblower -> WHISTLEBLOWER role.
        "whistleblower": mk("whistle", User.AccountType.CITIZEN, whistle=True),
        "udc": mk("udc", OFF, "SEAT-UDC-SAVAR-01", RoleLevel.FIELD_WORKER),
        "gro": mk("gro", OFF, "SEAT-DNCC-Z2-GRO", RoleLevel.GRO),
        "field": mk("field", OFF, "SEAT-DPDC-MIRPUR-FW", RoleLevel.FIELD_WORKER),
        "command": mk("command", User.AccountType.ARBITRATOR, "SEAT-CABINET-CMD-01", RoleLevel.APPELLATE),
        "super": mk("superadmin", User.AccountType.SYSTEM, superu=True),
    }


def _client(user=None) -> Client:
    c = Client()
    if user is not None:
        c.force_login(user, backend=MODEL_BACKEND)
    return c


# ---------------------------------------------------------------------------
# 1. Guest -> login redirect
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("url", list(WORKSPACES.values()))
def test_guest_redirected_to_login(roles, url):
    resp = _client().get(url)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/")
    assert "next=" in resp["Location"]


def test_public_pages_open_to_guests(roles):
    guest = _client()
    assert guest.get(reverse("portal:analytics")).status_code == 200
    assert guest.get(reverse("portal:login")).status_code == 200


# ---------------------------------------------------------------------------
# 2. + 3. Full role x workspace access matrix (super admin crosses all)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_key", list(ROLE_ALLOWED))
@pytest.mark.parametrize("ws_key", list(WORKSPACES))
def test_strict_access_matrix(roles, role_key, ws_key):
    resp = _client(roles[role_key]).get(WORKSPACES[ws_key])
    if ws_key in ROLE_ALLOWED[role_key]:
        assert resp.status_code == 200, f"{role_key} should ACCESS {ws_key}"
    else:
        assert resp.status_code == 403, f"{role_key} must be 403 on {ws_key}"


def test_super_admin_reaches_every_workspace(roles):
    su = _client(roles["super"])
    for url in WORKSPACES.values():
        assert su.get(url).status_code == 200, f"super admin blocked from {url}"
    # ...and Django admin.
    assert su.get("/admin/").status_code in (200, 302)  # 302 -> admin index when logged in


def test_command_admin_is_not_superuser_and_cannot_cross_roles(roles):
    # Regression: command tier must NOT have super-admin cross access.
    cmd = _client(roles["command"])
    assert cmd.get("/command/").status_code == 200
    assert cmd.get("/officer/").status_code == 403
    assert cmd.get("/udc/").status_code == 403
    assert cmd.get("/").status_code == 403


# ---------------------------------------------------------------------------
# 4. Navbar visibility per role
# ---------------------------------------------------------------------------
def test_navbar_citizen_sees_only_citizen_and_analytics(roles):
    resp = _client(roles["citizen"]).get("/")
    html = resp.content.decode("utf-8")
    assert 'href="/udc/"' not in html
    assert 'href="/officer/"' not in html
    assert 'href="/command/"' not in html
    assert 'href="/analytics/"' in html
    nav = resp.context["nav_permissions"]
    assert nav["can_access_citizen"] and nav["can_access_analytics"]
    assert not any(nav[k] for k in ("can_access_udc", "can_access_officer", "can_access_field", "can_access_command"))


def test_navbar_field_worker_sees_only_field_and_analytics(roles):
    resp = _client(roles["field"]).get("/officer/field/")
    html = resp.content.decode("utf-8")
    assert 'href="/officer/field/"' in html
    assert 'href="/udc/"' not in html
    assert 'href="/command/"' not in html
    nav = resp.context["nav_permissions"]
    assert nav["can_access_field"] and not nav["can_access_officer"] and not nav["can_access_command"]


def test_navbar_super_admin_sees_everything(roles):
    resp = _client(roles["super"]).get("/command/")
    html = resp.content.decode("utf-8")
    for href in ('href="/udc/"', 'href="/officer/"', 'href="/officer/field/"', 'href="/command/"', 'href="/analytics/"'):
        assert href in html, f"super admin navbar missing {href}"
    assert resp.context["nav_permissions"]["is_super_admin"] is True


def test_logout_button_present_for_authenticated_and_absent_for_guest(roles):
    assert "logout-btn" in _client(roles["citizen"]).get("/").content.decode("utf-8")
    assert "login-link" in _client().get("/login/").content.decode("utf-8")


# ---------------------------------------------------------------------------
# 5. Login / logout flow
# ---------------------------------------------------------------------------
def test_login_by_phone_redirects_to_role_home(roles):
    client = Client()
    resp = client.post(
        reverse("portal:login"),
        {"identifier": roles["gro"].phone_number, "password": PASSWORD},
    )
    assert resp.status_code == 302
    assert resp["Location"] == "/officer/"  # GRO role home
    # Session is now authenticated: officer workspace is reachable.
    assert client.get("/officer/").status_code == 200


def test_login_honours_safe_next(roles):
    client = Client()
    resp = client.post(
        reverse("portal:login"),
        {"identifier": roles["super"].email, "password": PASSWORD, "next": "/command/"},
    )
    assert resp.status_code == 302
    assert resp["Location"] == "/command/"


def test_login_rejects_bad_credentials(roles):
    resp = Client().post(
        reverse("portal:login"),
        {"identifier": roles["citizen"].phone_number, "password": "wrong-password"},
    )
    assert resp.status_code == 200  # re-renders the form
    assert "Invalid" in resp.content.decode("utf-8") or "সঠিক নয়" in resp.content.decode("utf-8")


def test_logout_ends_session(roles):
    client = _client(roles["citizen"])
    assert client.get("/").status_code == 200
    out = client.post(reverse("portal:logout"))
    assert out.status_code == 302 and out["Location"] == "/login/"
    # After logout the citizen portal redirects back to login.
    assert client.get("/").status_code == 302


# ---------------------------------------------------------------------------
# 6. Self-service registration ("Create account" tab on /login/)
# ---------------------------------------------------------------------------
REGISTER_PASSWORD = "Register@2026"


def _register(client, role, name, identifier, password=REGISTER_PASSWORD, next_url=""):
    return client.post(
        reverse("portal:login"),
        {
            "mode": "register",
            "role": role,
            "name": name,
            "identifier": identifier,
            "password": password,
            "next": next_url,
        },
    )


def test_register_citizen_creates_active_user_profile_and_logs_in():
    client = Client()
    resp = _register(client, "CITIZEN", "Rahim Uddin", "+8801799900001")
    assert resp.status_code == 302 and resp["Location"] == "/"

    user = User.objects.get(phone_number="+8801799900001")
    assert user.is_active and not user.is_superuser and not user.is_staff
    assert user.account_type == User.AccountType.CITIZEN
    assert user.first_name == "Rahim" and user.last_name == "Uddin"
    assert CitizenProfile.objects.filter(user=user).exists()
    assert get_portal_role(user).value == "CITIZEN"

    # Logged in immediately: the citizen portal is reachable, every other 403.
    assert client.get("/").status_code == 200
    for other in ("/udc/", "/officer/", "/officer/field/", "/command/"):
        assert client.get(other).status_code == 403, f"citizen must be 403 on {other}"


@pytest.mark.parametrize(
    "role_value, home",
    [
        ("UDC_OPERATOR", "/udc/"),
        ("OFFICER", "/officer/"),
        ("FIELD_WORKER", "/officer/field/"),
        ("COMMAND", "/command/"),
    ],
)
def test_register_role_resolves_and_isolates(role_value, home):
    client = Client()
    identifier = f"reg.{role_value.lower()}@protikar.test"
    resp = _register(client, role_value, f"Test {role_value}", identifier)
    assert resp.status_code == 302 and resp["Location"] == home

    user = User.objects.get(email__iexact=identifier)
    assert user.is_active and not user.is_superuser
    assert get_portal_role(user).value == role_value

    # Strict isolation: only the role's own workspace is reachable (all others 403).
    for url in WORKSPACES.values():
        code = client.get(url).status_code
        assert code == (200 if url == home else 403), f"{role_value} at {url} -> {code}"


def test_register_rejects_super_admin_role():
    # The public form must never be able to mint a superuser / Super Admin.
    resp = Client().post(
        reverse("portal:login"),
        {
            "mode": "register", "role": "SUPER_ADMIN", "name": "Mallory",
            "identifier": "+8801799900009", "password": REGISTER_PASSWORD,
        },
    )
    assert resp.status_code == 200  # re-rendered with an error, no redirect
    assert not User.objects.filter(phone_number="+8801799900009").exists()
    # The form must not have minted a superuser for the attempted identifier.
    # (A separately seeded Super Admin, +8801711100009, may legitimately exist.)
    assert not User.objects.filter(username="+8801799900009", is_superuser=True).exists()
    assert not User.objects.filter(phone_number="+8801799900009", is_superuser=True).exists()


def test_register_rejects_duplicate_identifier():
    assert _register(Client(), "CITIZEN", "First", "+8801799900002").status_code == 302
    # A fresh (anonymous) session re-using the same phone must be rejected.
    resp = _register(Client(), "CITIZEN", "Second", "+8801799900002")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "already registered" in body or "ইতিমধ্যে নিবন্ধিত" in body
    assert User.objects.filter(phone_number="+8801799900002").count() == 1


def test_register_rejects_short_password():
    resp = _register(Client(), "CITIZEN", "Shorty", "+8801799900005", password="short")
    assert resp.status_code == 200
    assert not User.objects.filter(phone_number="+8801799900005").exists()


def test_registered_user_can_sign_in_with_new_credentials():
    assert _register(Client(), "OFFICER", "Karim GRO", "+8801799900004").status_code == 302
    # A brand-new session signs in through the normal Sign-in flow.
    signin = Client()
    resp = signin.post(
        reverse("portal:login"),
        {"mode": "signin", "identifier": "+8801799900004", "password": REGISTER_PASSWORD},
    )
    assert resp.status_code == 302 and resp["Location"] == "/officer/"
    assert signin.get("/officer/").status_code == 200


# ---------------------------------------------------------------------------
# 7. Citizen / Whistleblower separation + Demo-switch lockdown
# ---------------------------------------------------------------------------
def test_guest_redirected_from_whistleblower_portal(roles):
    resp = _client().get("/whistleblower/")
    assert resp.status_code == 302 and resp["Location"].startswith("/login/")


def test_demo_switch_forbidden_for_guest_and_non_superusers(roles):
    url = reverse("accounts:demo-role-switch")
    assert _client().post(url, {"username": "command_admin"}).status_code == 403
    assert _client(roles["citizen"]).post(url, {"username": "command_admin"}).status_code == 403
    assert _client(roles["command"]).post(url, {"username": "citizen_demo"}).status_code == 403
    # A Super Admin is NOT blocked by the 403 gate (passes it; 404 => demo user not seeded here).
    assert _client(roles["super"]).post(url, {"username": "citizen_demo"}).status_code != 403


def test_citizen_portal_has_no_whistleblower_controls(roles):
    html = _client(roles["citizen"]).get("/").content.decode("utf-8")
    assert 'name="is_anonymous"' not in html  # anonymous-filing control removed for citizens
    assert 'href="/whistleblower/"' not in html  # no Whistleblower tab for a Citizen


def test_citizen_forbidden_on_whistleblower_portal(roles):
    assert _client(roles["citizen"]).get("/whistleblower/").status_code == 403


def test_whistleblower_only_reaches_its_portal(roles):
    wb = _client(roles["whistleblower"])
    assert wb.get("/whistleblower/").status_code == 200
    for url in ("/", "/udc/", "/officer/", "/officer/field/", "/command/"):
        assert wb.get(url).status_code == 403, f"whistleblower must be 403 on {url}"
    assert wb.get("/analytics/").status_code == 200


def test_whistleblower_navbar_shows_only_its_tab(roles):
    resp = _client(roles["whistleblower"]).get("/whistleblower/")
    html = resp.content.decode("utf-8")
    assert 'href="/whistleblower/"' in html
    assert 'href="/udc/"' not in html and 'href="/officer/"' not in html and 'href="/command/"' not in html
    nav = resp.context["nav_permissions"]
    assert nav["can_access_whistleblower"] and not nav["can_access_citizen"]
    assert not any(nav[k] for k in ("can_access_udc", "can_access_officer", "can_access_field", "can_access_command"))


def test_every_role_can_reach_analytics(roles):
    for key in ROLE_ALLOWED:
        assert _client(roles[key]).get("/analytics/").status_code == 200, f"{key} blocked from analytics"
