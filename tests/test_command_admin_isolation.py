"""Command Admin (+8801711100008) resolves to COMMAND (not SUPER_ADMIN) and is isolated to /command/."""

from __future__ import annotations

import importlib

import pytest
from django.apps import apps as global_apps
from django.test import Client

from apps.accounts.models import User
from apps.accounts.rbac import PortalRole, get_portal_role, nav_permissions_for

pytestmark = pytest.mark.django_db

MB = "django.contrib.auth.backends.ModelBackend"
PW = "Demo@2026"


def _command_admin() -> User:
    return User.objects.create_user(
        username="command_admin", password=PW, email="command@cabinet.gov.bd",
        phone_number="+8801711100008", account_type=User.AccountType.ARBITRATOR,
        doptor_seat_id="SEAT-CABINET-CMD-01", doptor_role_level="APPELLATE",
        is_staff=True, is_superuser=False, is_active=True,
    )


def _client(u) -> Client:
    c = Client()
    c.force_login(u, backend=MB)
    return c


# 1. Role resolution + navbar permissions.
def test_command_admin_resolves_to_command_not_super(db):
    u = _command_admin()
    assert get_portal_role(u) == PortalRole.COMMAND
    assert get_portal_role(u) != PortalRole.SUPER_ADMIN
    nav = nav_permissions_for(u)
    assert nav["role"] == "COMMAND"
    assert nav["role_label_en"] == "Command Admin"
    assert nav["is_super_admin"] is False
    assert nav["can_access_command"] is True
    for k in ("can_access_citizen", "can_access_whistleblower", "can_access_udc",
              "can_access_officer", "can_access_field", "can_access_authority"):
        assert nav[k] is False, k


# 2. /command/ renders with a clean, Command-only navbar (badge "Command Admin", no Super Admin).
def test_command_admin_command_page_200_and_clean_navbar(db):
    resp = _client(_command_admin()).get("/command/")
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Command Admin" in html, "role badge must read Command Admin"
    assert "Super Admin" not in html, "must NOT show the Super Admin badge"
    for href in ('href="/whistleblower/"', 'href="/udc/"', 'href="/officer/"', 'href="/authority/"'):
        assert href not in html, f"navbar must not link to {href}"
    assert 'href="/command/"' in html, "own Command workspace link must be present"


# 3. Every other workspace is blocked; shared utilities stay open.
def test_command_admin_blocked_from_other_workspaces(db):
    c = _client(_command_admin())
    for url in ("/", "/whistleblower/", "/udc/", "/officer/", "/officer/field/", "/authority/"):
        assert c.get(url).status_code == 403, f"{url} must be forbidden for Command Admin"
    assert c.get("/command/").status_code == 200
    assert c.get("/track/").status_code == 200       # shared utility
    assert c.get("/analytics/").status_code == 200   # public


# 4. The data migration demotes a legacy superuser Command Admin to strict COMMAND.
def test_migration_forwards_demotes_superuser_command_admin(db):
    User.objects.filter(username="command_admin").delete()
    legacy = User.objects.create_user(
        username="command_admin", password=PW, phone_number="+8801711100008",
        account_type=User.AccountType.ARBITRATOR, doptor_role_level="APPELLATE",
        is_superuser=True, is_staff=True, is_active=True,
    )
    assert get_portal_role(legacy) == PortalRole.SUPER_ADMIN  # the pre-fix bug

    mig = importlib.import_module("apps.accounts.migrations.0006_fix_command_admin_superuser")
    mig.forwards(global_apps, None)

    legacy.refresh_from_db()
    assert legacy.is_superuser is False
    assert legacy.account_type == "ARBITRATOR"
    assert get_portal_role(legacy) == PortalRole.COMMAND


# 5. The separate Super Admin (seeded by migration 0006) keeps full cross-portal access.
def test_migration_super_admin_has_full_access(db):
    su = User.objects.get(username="super_admin")  # created by migration 0006
    assert su.is_superuser is True
    assert get_portal_role(su) == PortalRole.SUPER_ADMIN
    c = _client(su)
    for url in ("/", "/udc/", "/officer/", "/officer/field/", "/command/", "/authority/", "/whistleblower/"):
        assert c.get(url).status_code == 200, url
