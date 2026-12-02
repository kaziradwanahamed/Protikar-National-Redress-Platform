"""Universal /track/ tracker (all roles) + dual resolution notifications + per-user bell scoping."""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
from django.contrib.gis.geos import Point
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.complaints.models import (
    CitizenNotification,
    Complaint,
    ComplaintProgressUpdate,
    ResolutionReport,
    TicketAssignment,
)
from apps.organogram.models import RoleLevel

pytestmark = pytest.mark.django_db

MB = "django.contrib.auth.backends.ModelBackend"
PW = "Demo@2026-TRK"


def _client(u=None) -> Client:
    c = Client()
    if u is not None:
        c.force_login(u, backend=MB)
    return c


def _unread(user) -> int:
    return CitizenNotification.objects.filter(user=user, is_read=False).count()


@pytest.fixture
def world(db):
    citizen = User.objects.create_user(
        username="trk_citizen", password=PW, email="trkc@x.test",
        account_type=User.AccountType.CITIZEN, is_active=True,
    )
    field = User.objects.create_user(
        username="trk_fw", password=PW, email="trkfw@x.test",
        account_type=User.AccountType.OFFICER, doptor_seat_id="SEAT-TRK-FW",
        doptor_role_level=RoleLevel.FIELD_WORKER, is_active=True,
    )
    gro = User.objects.create_user(
        username="trk_gro", password=PW, email="trkgro@x.test",
        account_type=User.AccountType.OFFICER, doptor_seat_id="SEAT-TRK-GRO",
        doptor_role_level=RoleLevel.GRO, is_active=True,
    )
    authority = User.objects.create_user(
        username="trk_auth", password=PW, email="trka@x.test",
        account_type=User.AccountType.OFFICER, authority_tier="CITY_CORP",
        authority_scope_code="CC-DNCC", is_active=True,
    )
    command = User.objects.create_user(
        username="trk_cmd", password=PW, email="trkcmd@x.test",
        account_type=User.AccountType.ARBITRATOR, doptor_role_level=RoleLevel.APPELLATE, is_active=True,
    )
    whistle = User.objects.create_user(
        username="trk_wb", password=PW, email="trkwb@x.test",
        account_type=User.AccountType.CITIZEN, is_whistleblower=True, is_active=True,
    )
    superu = User.objects.create_superuser(username="trk_su", email="trksu@x.test", password=PW)

    uct = hashlib.sha256(f"portal:{citizen.id}".encode()).hexdigest()
    complaint = Complaint.objects.create(
        citizen_uct_hash=uct, raw_text_en="DNCC road broken near market, needs repair",
        admin_geo_code="302648", ai_category_code="URBAN_INFRA.ROAD_DRAINAGE_WASTE",
        urgency_tier=Complaint.UrgencyTier.P2, status=Complaint.ComplaintStatus.IN_PROGRESS,
        geo_point=Point(90.368, 23.805, srid=4326),
        sla_deadline_at=timezone.now() + timedelta(hours=48),
    )
    TicketAssignment.objects.create(
        complaint=complaint, doptor_office_id="OFF-DNCC", doptor_seat_id="SEAT-TRK-GRO",
        role_level=RoleLevel.GRO, is_active=True,
    )
    TicketAssignment.objects.create(
        complaint=complaint, doptor_office_id="OFF-DNCC", doptor_seat_id="SEAT-TRK-FW",
        role_level=RoleLevel.FIELD_WORKER, is_active=True,
    )
    ComplaintProgressUpdate.objects.create(
        complaint=complaint, officer_seat_id="SEAT-TRK-GRO", officer_name="Duty GRO",
        message="Work order issued to field team.",
    )
    report = ResolutionReport.objects.create(
        complaint=complaint, submitted_by_seat="SEAT-TRK-FW",
        work_summary="Road resurfaced and drainage cleared.", gps_verified_dist_m=12.4,
        admin_approval_status=ResolutionReport.AdminApprovalStatus.PENDING,
    )
    return {
        "citizen": citizen, "field": field, "gro": gro, "authority": authority,
        "command": command, "whistle": whistle, "super": superu,
        "complaint": complaint, "report": report,
    }


# 1. ALL roles can reach /track/ and view a complaint's visual tracker (stepper + timeline).
def test_all_roles_access_track_and_detail(world):
    code = world["complaint"].tracking_code
    for key in ("citizen", "field", "gro", "authority", "command", "whistle", "super"):
        c = _client(world[key])
        assert c.get(reverse("portal:track")).status_code == 200, f"{key} /track/"
        r = c.get(reverse("portal:track-detail", args=[code]))
        assert r.status_code == 200, f"{key} /track/<code>/"
        html = r.content.decode("utf-8")
        assert code in html, f"{key}: tracking code missing"
        assert "Submitted" in html and "Timeline" in html, f"{key}: stepper/timeline missing"


def test_track_requires_login(world):
    resp = _client().get(reverse("portal:track"))
    assert resp.status_code == 302 and resp["Location"].startswith("/login/")


# 2. Dual notifications on approval: BOTH complainant AND responsible officer/worker.
def test_approval_notifies_complainant_and_responsible(world):
    resp = _client(world["command"]).post(
        reverse("portal:htmx-resolution-review", args=[world["report"].report_id]),
        {"decision": "approve"},
    )
    assert resp.status_code == 200
    assert _unread(world["citizen"]) >= 1, "complainant must receive an unread notification"
    assert _unread(world["field"]) >= 1, "assigned field worker must receive an unread notification"
    assert _unread(world["gro"]) >= 1, "responsible GRO/seat holder must receive an unread notification"
    world["complaint"].refresh_from_db()
    assert world["complaint"].status == Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY


# 3. "Mark all read" only affects the signed-in user's own notifications.
def test_mark_read_is_scoped_to_own_user(world):
    CitizenNotification.objects.create(user=world["citizen"], title="A", message="m")
    CitizenNotification.objects.create(user=world["field"], title="B", message="m")
    assert _unread(world["citizen"]) == 1 and _unread(world["field"]) == 1
    assert _client(world["citizen"]).post(reverse("portal:htmx-notif-mark-read")).status_code == 200
    assert _unread(world["citizen"]) == 0, "own notifications marked read"
    assert _unread(world["field"]) == 1, "another user's notifications must stay untouched"


# 4. The notification bell never leaks another user's alerts into a different user's navbar.
def test_notification_bell_no_cross_user_leak(world):
    CitizenNotification.objects.create(
        user=world["citizen"], title="SECRET-CITIZEN-ALERT", message="private detail"
    )
    html = _client(world["gro"]).get(reverse("portal:track")).content.decode("utf-8")
    assert "SECRET-CITIZEN-ALERT" not in html, "a user's notification must not leak into another's bell"
