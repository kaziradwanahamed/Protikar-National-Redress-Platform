"""
Automated RBAC access-control suite for the citizen portal & Doptor workspaces.

Verifies the canonical role matrix enforced by ``apps.accounts.rbac`` +
``apps.portal.decorators`` across every workspace, HTMX action, and navbar tab:

    1. Unauthenticated guests are blocked (403) from /udc/, /officer/,
       /officer/field/, /command/.
    2. Citizens / whistleblowers are blocked (403) from the officer, field,
       command and UDC workspaces and from toggling crisis mode.
    3. GRO (gro_dncc) reaches /officer/ but is Seat-Isolated to its own seat's
       tickets, and is blocked from /command/ and from mutating another seat's
       ticket.
    4. Field worker reaches /officer/field/ but is blocked from /officer/ and
       /command/, and is Assignment-Isolated on resolution submission.
    5. Command Admin & DC Arbitrator reach /command/, toggle crisis mode and run
       ESB Test Sync.
    6. The navbar renders only the tabs each role is authorised to open.

Runs against the real PostGIS test database with all providers in mock mode
(config.settings.dev). Demo users are created with the exact
account_type / role_level / seat / superuser attributes produced by
``manage.py seed_demo_scenarios``.
"""

from __future__ import annotations

import pytest
from django.contrib.gis.geos import Point
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CitizenProfile, User
from apps.complaints.models import (
    Complaint,
    ComplaintProgressUpdate,
    ResolutionReport,
    TicketAssignment,
)
from apps.esb.models import AgencyEndpoint
from apps.organogram.models import DoptorOffice, DoptorSeat, RoleLevel
from apps.workflow.models import WorkflowTracker

pytestmark = pytest.mark.django_db

MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"

# Canonical workspace URLs (resolved lazily inside tests via these helpers).
UDC_URL = "/udc/"
OFFICER_URL = "/officer/"
FIELD_URL = "/officer/field/"
COMMAND_URL = "/command/"


def _client(user=None) -> Client:
    client = Client()
    if user is not None:
        client.force_login(user, backend=MODEL_BACKEND)
    return client


@pytest.fixture
def world(db):
    """Build the 8-role demo world: offices, seat hierarchy, users, tickets."""
    cabinet = DoptorOffice.objects.create(
        doptor_office_id="RBAC-OFF-CAB", office_code="RBAC-CAB",
        name_en="Cabinet Division National Command Cell",
        office_layer=DoptorOffice.OfficeLayer.MINISTRY, bbs_geo_code="30",
    )
    dncc = DoptorOffice.objects.create(
        doptor_office_id="RBAC-OFF-DNCC", office_code="RBAC-DNCC",
        name_en="DNCC Zone-2 (Mirpur)",
        office_layer=DoptorOffice.OfficeLayer.CITY_CORP, bbs_geo_code="302648",
    )
    dpdc = DoptorOffice.objects.create(
        doptor_office_id="RBAC-OFF-DPDC", office_code="RBAC-DPDC",
        name_en="DPDC Mirpur NOCS Division",
        office_layer=DoptorOffice.OfficeLayer.UTILITY, bbs_geo_code="302648",
    )
    udc_office = DoptorOffice.objects.create(
        doptor_office_id="RBAC-OFF-UDC-SAV", office_code="RBAC-UDC-SAVAR",
        name_en="Savar Union Digital Center (UDC)",
        office_layer=DoptorOffice.OfficeLayer.UPAZILA, bbs_geo_code="302672",
    )

    cab_seat = DoptorSeat.objects.create(
        doptor_seat_id="SEAT-CABINET-CMD-01", office=cabinet,
        designation_en="Secretary, Cabinet Command Cell",
        role_level=RoleLevel.APPELLATE, incumbent_officer_id="EMP-CAB-001",
    )
    dc_seat = DoptorSeat.objects.create(
        doptor_seat_id="SEAT-DC-DHAKA-ARB", office=cabinet,
        designation_en="Deputy Commissioner, Dhaka (Arbitrator)",
        role_level=RoleLevel.APPELLATE, parent_seat=cab_seat, incumbent_officer_id="EMP-DC-DHK",
    )
    DoptorSeat.objects.create(
        doptor_seat_id="SEAT-DNCC-Z2-GRO", office=dncc,
        designation_en="Zonal Executive Officer — DNCC Zone-2 (GRO)",
        role_level=RoleLevel.GRO, parent_seat=dc_seat, incumbent_officer_id="EMP-DNCC-Z2",
    )
    sup_seat = DoptorSeat.objects.create(
        doptor_seat_id="SEAT-DPDC-MIRPUR-SUP", office=dpdc,
        designation_en="Executive Engineer — DPDC Mirpur (Supervisor)",
        role_level=RoleLevel.SUPERVISOR, parent_seat=dc_seat, incumbent_officer_id="EMP-DPDC-SUP",
    )
    DoptorSeat.objects.create(
        doptor_seat_id="SEAT-DPDC-MIRPUR-FW", office=dpdc,
        designation_en="Sub-Assistant Engineer — Mirpur Sub-Division",
        role_level=RoleLevel.FIELD_WORKER, parent_seat=sup_seat,
        incumbent_officer_id="EMP-DPDC-FW1",
    )
    DoptorSeat.objects.create(
        doptor_seat_id="SEAT-UDC-SAVAR-01", office=udc_office,
        designation_en="UDC Entrepreneur — Savar",
        role_level=RoleLevel.FIELD_WORKER, parent_seat=dc_seat, incumbent_officer_id="EMP-UDC-SAV",
    )

    def mk(username, atype, seat="", level="", oversight=False, staff=False, superu=False):
        return User.objects.create_user(
            username=username, password="Demo@2026-RBAC", account_type=atype,
            doptor_seat_id=seat, doptor_role_level=level, doptor_officer_id=f"EMP-{username}",
            is_oversight_cell=oversight, is_staff=staff, is_superuser=superu, is_active=True,
        )

    OFF = User.AccountType.OFFICER
    citizen = mk("citizen_demo", User.AccountType.CITIZEN)
    whistle = mk("whistleblower_demo", User.AccountType.CITIZEN)
    udc = mk("udc_operator", OFF, "SEAT-UDC-SAVAR-01", RoleLevel.FIELD_WORKER)
    gro = mk("gro_dncc", OFF, "SEAT-DNCC-Z2-GRO", RoleLevel.GRO)
    sup = mk("supervisor_dpdc", OFF, "SEAT-DPDC-MIRPUR-SUP", RoleLevel.SUPERVISOR)
    fw = mk("field_worker_1", OFF, "SEAT-DPDC-MIRPUR-FW", RoleLevel.FIELD_WORKER)
    dc = mk("dc_dhaka_arbitrator", User.AccountType.ARBITRATOR, "SEAT-DC-DHAKA-ARB",
            RoleLevel.APPELLATE, oversight=True, staff=True, superu=False)
    cmd = mk("command_admin", User.AccountType.ARBITRATOR, "SEAT-CABINET-CMD-01",
             RoleLevel.APPELLATE, oversight=True, staff=True, superu=True)

    # Verified CitizenProfile for citizen_demo -> Two-Key ownership via pseudonymous hash.
    citizen_hash = "c" * 64
    CitizenProfile.objects.create(
        user=citizen,
        unified_citizen_token="UCT-RBAC-CITIZEN-DEMO-0001",
        pseudonymous_public_hash=citizen_hash,
        identity_verified=True,
    )

    # Tickets, one actively assigned to each operational seat (for isolation tests).
    def ticket(hash_seed, office_id, seat_id, role_level, geo=None):
        c = Complaint.objects.create(
            citizen_uct_hash=hash_seed,
            raw_text_en=f"Ticket actively assigned to {seat_id}",
            status=Complaint.ComplaintStatus.IN_PROGRESS,
            geo_point=geo,
        )
        TicketAssignment.objects.create(
            complaint=c, doptor_office_id=office_id, doptor_seat_id=seat_id,
            role_level=role_level, is_active=True,
        )
        return c

    gro_ticket = ticket("g" * 64, "RBAC-OFF-DNCC", "SEAT-DNCC-Z2-GRO", RoleLevel.GRO)
    sup_ticket = ticket("s" * 64, "RBAC-OFF-DPDC", "SEAT-DPDC-MIRPUR-SUP", RoleLevel.SUPERVISOR)
    fw_ticket = ticket(
        "f" * 64, "RBAC-OFF-DPDC", "SEAT-DPDC-MIRPUR-FW", RoleLevel.FIELD_WORKER,
        geo=Point(90.3688, 23.8070, srid=4326),
    )
    WorkflowTracker.objects.get_or_create(
        complaint=fw_ticket,
        defaults={"sla_started_at": timezone.now(), "sla_total_seconds": 48 * 3600},
    )

    AgencyEndpoint.objects.create(
        agency_code="GRS", agency_name="Cabinet Division GRS",
        tier=AgencyEndpoint.IntegrationTier.TIER_1_REST_WEBHOOK, is_active=True,
    )

    return {
        "citizen": citizen, "whistle": whistle, "udc": udc, "gro": gro,
        "sup": sup, "fw": fw, "dc": dc, "cmd": cmd,
        "citizen_hash": citizen_hash,
        "gro_ticket": gro_ticket, "sup_ticket": sup_ticket, "fw_ticket": fw_ticket,
    }


# ---------------------------------------------------------------------------
# 1. Unauthenticated guests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("url", ["/", UDC_URL, OFFICER_URL, FIELD_URL, COMMAND_URL])
def test_guest_redirected_to_login(world, url):
    # Role-first: unauthenticated users are redirected to /login/, not 403.
    resp = _client().get(url)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/")


def test_guest_can_reach_public_analytics(world):
    assert _client().get(reverse("portal:analytics")).status_code == 200


def test_guest_command_htmx_actions_redirect_to_login(world):
    guest = _client()
    # Non-HTMX POST by a guest -> redirect to login (302).
    assert guest.post(reverse("portal:htmx-toggle-crisis")).status_code == 302
    assert guest.post(reverse("portal:htmx-esb-sync", args=["GRS"])).status_code == 302


# ---------------------------------------------------------------------------
# 2. Citizen / Whistleblower
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("who", ["citizen", "whistle"])
@pytest.mark.parametrize("url", [UDC_URL, OFFICER_URL, FIELD_URL, COMMAND_URL])
def test_citizen_forbidden_on_staff_workspaces(world, who, url):
    resp = _client(world[who]).get(url)
    assert resp.status_code == 403, f"{who} should get 403 on {url}, got {resp.status_code}"


@pytest.mark.parametrize("who", ["citizen", "whistle"])
def test_citizen_forbidden_on_toggle_crisis(world, who):
    resp = _client(world[who]).post(reverse("portal:htmx-toggle-crisis"))
    assert resp.status_code == 403


def test_citizen_can_use_citizen_portal(world):
    resp = _client(world["citizen"]).get("/")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 3. GRO & Unit Supervisor — Seat Isolation
# ---------------------------------------------------------------------------
def test_gro_can_open_officer_workspace_but_is_seat_isolated(world):
    resp = _client(world["gro"]).get(OFFICER_URL)
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    # Only its own seat's ticket is visible; another seat's ticket is not.
    assert world["gro_ticket"].tracking_code in html
    assert world["sup_ticket"].tracking_code not in html


def test_gro_is_forbidden_from_command(world):
    assert _client(world["gro"]).get(COMMAND_URL).status_code == 403


def test_gro_can_mutate_own_seat_ticket(world):
    resp = _client(world["gro"]).post(
        reverse("portal:htmx-officer-action", args=[world["gro_ticket"].complaint_id]),
        {"action": "progress_update", "progress_message": "GRO on-site inspection completed."},
    )
    assert resp.status_code == 200
    assert ComplaintProgressUpdate.objects.filter(complaint=world["gro_ticket"]).exists()


def test_gro_is_forbidden_from_other_seat_ticket_action(world):
    resp = _client(world["gro"]).post(
        reverse("portal:htmx-officer-action", args=[world["sup_ticket"].complaint_id]),
        {"action": "progress_update", "progress_message": "Attempting cross-seat mutation."},
    )
    assert resp.status_code == 403
    assert not ComplaintProgressUpdate.objects.filter(complaint=world["sup_ticket"]).exists()


def test_supervisor_controls_subordinate_field_seat_but_not_peer_gro(world):
    sup_client = _client(world["sup"])
    # Supervisor may act on a subordinate field-worker seat's ticket...
    ok = sup_client.post(
        reverse("portal:htmx-officer-action", args=[world["fw_ticket"].complaint_id]),
        {"action": "progress_update", "progress_message": "Supervisor reviewing field ticket."},
    )
    assert ok.status_code == 200
    # ...but not a peer GRO seat's ticket (not in its subtree).
    denied = sup_client.post(
        reverse("portal:htmx-officer-action", args=[world["gro_ticket"].complaint_id]),
        {"action": "progress_update", "progress_message": "Cross-branch attempt."},
    )
    assert denied.status_code == 403


# ---------------------------------------------------------------------------
# 4. Field Worker — Assignment Isolation
# ---------------------------------------------------------------------------
def test_field_worker_can_open_field_app(world):
    resp = _client(world["fw"]).get(FIELD_URL)
    assert resp.status_code == 200
    # Only sees a ticket assigned to its own seat.
    assert world["fw_ticket"].tracking_code in resp.content.decode("utf-8")


def test_field_worker_forbidden_from_officer_and_command(world):
    fw_client = _client(world["fw"])
    assert fw_client.get(OFFICER_URL).status_code == 403
    assert fw_client.get(COMMAND_URL).status_code == 403


def test_udc_operator_forbidden_from_field_app(world):
    # A UDC Operator is a FIELD_WORKER-level officer on a UDC seat -> not the Field app.
    assert _client(world["udc"]).get(FIELD_URL).status_code == 403
    assert _client(world["udc"]).get(UDC_URL).status_code == 200


def test_field_worker_resolution_assignment_isolation(world):
    fw_client = _client(world["fw"])
    # Cannot submit a resolution for a ticket NOT assigned to its seat.
    denied = fw_client.post(
        reverse("portal:htmx-field-submit"),
        {
            "complaint_id": str(world["gro_ticket"].complaint_id),
            "work_summary": "Attempting resolution on an unassigned ticket.",
            "after_lat": "23.8070", "after_lon": "90.3688",
        },
    )
    assert denied.status_code == 403
    # Can submit for its own actively-assigned ticket.
    ok = fw_client.post(
        reverse("portal:htmx-field-submit"),
        {
            "complaint_id": str(world["fw_ticket"].complaint_id),
            "work_summary": "Replaced snapped pole and restored supply at the site.",
            "after_lat": "23.8070", "after_lon": "90.3688",
        },
    )
    assert ok.status_code == 200
    world["fw_ticket"].refresh_from_db()
    # New workflow: field completion holds at RESOLVED_PENDING awaiting admin/authority approval.
    assert world["fw_ticket"].status == Complaint.ComplaintStatus.RESOLVED_PENDING
    # The submitting seat is forced to the worker's own seat (client value ignored).
    report = ResolutionReport.objects.filter(complaint=world["fw_ticket"]).first()
    assert report is not None and report.submitted_by_seat == "SEAT-DPDC-MIRPUR-FW"


# ---------------------------------------------------------------------------
# 5. Command Admin & DC Arbitrator
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("who", ["cmd", "dc"])
def test_command_tier_can_open_command_center(world, who):
    assert _client(world[who]).get(COMMAND_URL).status_code == 200


@pytest.mark.parametrize("who", ["cmd", "dc"])
def test_command_tier_can_toggle_crisis_and_run_esb_sync(world, who):
    client = _client(world[who])
    toggle = client.post(reverse("portal:htmx-toggle-crisis"))
    assert toggle.status_code == 200
    esb = client.post(reverse("portal:htmx-esb-sync", args=["GRS"]))
    assert esb.status_code == 200


def test_command_tier_has_officer_oversight(world):
    # Command (superuser) can open the officer workspace for oversight.
    assert _client(world["cmd"]).get(OFFICER_URL).status_code == 200


# ---------------------------------------------------------------------------
# 6. Navbar renders only permitted tabs
# ---------------------------------------------------------------------------
def test_navbar_hides_staff_tabs_from_citizen(world):
    resp = _client(world["citizen"]).get("/")
    html = resp.content.decode("utf-8")
    assert 'href="/udc/"' not in html
    assert 'href="/officer/"' not in html
    assert 'href="/command/"' not in html
    # Public tabs stay visible.
    assert 'href="/analytics/"' in html
    nav = resp.context["nav_permissions"]
    assert nav["can_access_command"] is False
    assert nav["can_access_officer"] is False
    assert nav["can_access_udc"] is False


def test_navbar_shows_only_officer_tab_for_gro(world):
    resp = _client(world["gro"]).get(OFFICER_URL)
    html = resp.content.decode("utf-8")
    assert 'href="/officer/"' in html
    assert 'href="/command/"' not in html
    assert 'href="/udc/"' not in html
    nav = resp.context["nav_permissions"]
    assert nav["can_access_officer"] is True
    assert nav["can_access_command"] is False


def test_navbar_shows_all_tabs_for_command(world):
    resp = _client(world["cmd"]).get(COMMAND_URL)
    html = resp.content.decode("utf-8")
    assert 'href="/udc/"' in html
    assert 'href="/officer/"' in html
    assert 'href="/command/"' in html
    assert 'href="/analytics/"' in html
    nav = resp.context["nav_permissions"]
    assert nav["can_access_command"] is True
    assert nav["can_access_udc"] is True
    assert nav["can_access_field"] is True


# ---------------------------------------------------------------------------
# Two-Key citizen ownership (section 3 of the brief)
# ---------------------------------------------------------------------------
def test_two_key_verdict_requires_complaint_ownership(world):
    # A complaint owned by citizen_demo (via their pseudonymous hash), pending verify.
    complaint = Complaint.objects.create(
        citizen_uct_hash=world["citizen_hash"],
        raw_text_en="Streetlight restored; awaiting citizen Two-Key verdict.",
        status=Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY,
    )
    ResolutionReport.objects.create(
        complaint=complaint, submitted_by_seat="SEAT-DPDC-MIRPUR-FW",
        work_summary="Streetlight and drainage restored on site.",
        citizen_verdict=ResolutionReport.CitizenVerdict.PENDING,
    )

    # A different citizen must not be able to verify it.
    intruder = _client(world["whistle"])
    denied = intruder.post(
        reverse("portal:htmx-two-key-verdict", args=[complaint.complaint_id]),
        {"verdict": "ACCEPTED", "feedback": "Not my complaint."},
    )
    assert denied.status_code == 403
    complaint.refresh_from_db()
    assert complaint.status == Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY

    # The owning citizen can.
    owner = _client(world["citizen"])
    ok = owner.post(
        reverse("portal:htmx-two-key-verdict", args=[complaint.complaint_id]),
        {"verdict": "ACCEPTED", "feedback": "Verified fixed on site."},
    )
    assert ok.status_code == 200
    complaint.refresh_from_db()
    assert complaint.status == Complaint.ComplaintStatus.CLOSED
