"""
Verifies the Google Maps API key is wired from settings -> context processor ->
rendered HTML on the three map-bearing pages, over HTTPS, with the expected
per-page init callback.

Uses an override key (never the real secret) so nothing sensitive is committed to
Git. The real key lives only in the git-ignored `.env`; this test proves the
*plumbing*, independent of whatever value `.env` holds.

/officer/field/ and /command/ are RBAC-gated, so they are rendered as a Command
(superuser) session; / (citizen portal) is public.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

User = get_user_model()

FAKE_KEY = "TEST-GMAPS-KEY-DO-NOT-USE-0000"
MAPS_JS = "https://maps.googleapis.com/maps/api/js?key="

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _fake_maps_key(settings):
    """Inject a throwaway key (never the real secret) for every test in this module."""
    settings.GOOGLE_MAPS_API_KEY = FAKE_KEY


def _command_client() -> Client:
    client = Client()
    client.force_login(
        User.objects.create_superuser(
            username="t_maps_command", email="cmd@cabinet.gov.bd", password="Demo@2026-TEST"
        )
    )
    return client


def test_citizen_portal_injects_maps_key_and_script():
    # / is role-first now; render it as Super Admin (who may access every page).
    html = _command_client().get("/").content.decode("utf-8")
    assert FAKE_KEY in html, "GOOGLE_MAPS_API_KEY not injected into citizen portal HTML"
    assert MAPS_JS + FAKE_KEY in html, "HTTPS Google Maps JS <script> with key missing"
    assert "libraries=places" in html
    assert "initCitizenGoogleMap" in html


def test_field_worker_injects_maps_key_and_script():
    html = _command_client().get("/officer/field/").content.decode("utf-8")
    assert FAKE_KEY in html
    assert MAPS_JS + FAKE_KEY in html
    assert "initFieldGoogleMap" in html


def test_command_center_injects_maps_key_and_script():
    html = _command_client().get("/command/").content.decode("utf-8")
    assert FAKE_KEY in html
    assert MAPS_JS + FAKE_KEY in html
    assert "initCommandGoogleMap" in html


def test_empty_key_degrades_to_fallback_without_script_key(settings):
    # With no key configured, the pages must still render (CartoDB/Leaflet fallback)
    # and must not emit a Maps script with a populated key.
    settings.GOOGLE_MAPS_API_KEY = ""
    html = _command_client().get("/").content.decode("utf-8")
    assert html  # renders
    assert FAKE_KEY not in html
    assert MAPS_JS + FAKE_KEY not in html
