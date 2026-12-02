"""Field Worker -> Command/Authority approval -> Citizen completion notification workflow."""

from __future__ import annotations

import hashlib

import pytest
from django.contrib.gis.geos import Point
from django.core import mail
from django.test import Client
from django.urls import reverse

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
PW = "Demo@2026-FA"


def _client(u=None) -> Client:
    c = Client()
    if u is not None:
        c.force_login(u, backend=MB)
    return c


def _notif(user, event_type=None):
    qs = CitizenNotification.objects.filter(user=user)
    return qs.filter(event_type=event_type).count() if event_type else qs.count()


@pytest.fixture
def world(db):
    citizen = User.objects.create_user(
        username="c_fa", password=PW, email="citizen_fa@x.test", phone_number="+8801900000001",
        account_type=User.AccountType.CITIZEN, is_active=True,
    )
    field = User.objects.create_user(
        username="fw_fa", password=PW, email="fw_fa@x.test", phone_number="+8801900000002",
        account_type=User.AccountType.OFFICER, doptor_seat_id="SEAT-DNCC-FW-01",
        doptor_role_level=RoleLevel.FIELD_WORKER, is_active=True,
    )
    command = User.objects.create_user(
        username="cmd_fa", password=PW, email="cmd_fa@x.test", phone_number="+8801900000003",
        account_type=User.AccountType.ARBITRATOR, doptor_role_level=RoleLevel.APPELLATE, is_active=True,
    )
    authority = User.objects.create_user(
        username="auth_fa", password=PW, email="auth_fa@x.test", phone_number="+8801900000004",
        account_type=User.AccountType.OFFICER, authority_tier="CITY_CORP",
        authority_scope_code="CC-DNCC", is_active=True,
    )
    uct = hashlib.sha256(f"portal:{citizen.id}".encode()).hexdigest()
    complaint = Complaint.objects.create(
        citizen_uct_hash=uct, raw_text_en="DNCC road fully broken near the market",
        admin_geo_code="302648", ai_category_code="URBAN_INFRA.ROAD_DRAINAGE_WASTE",
        urgency_tier=Complaint.UrgencyTier.P2, status=Complaint.ComplaintStatus.IN_PROGRESS,
        geo_point=Point(90.368, 23.805, srid=4326),
    )
    TicketAssignment.objects.create(
        complaint=complaint, doptor_office_id="OFF-DNCC", doptor_seat_id="SEAT-DNCC-FW-01",
        role_level=RoleLevel.FIELD_WORKER, is_active=True,
    )
    return {"citizen": citizen, "field": field, "command": command, "authority": authority, "complaint": complaint}


def _submit_completion(world):
    return _client(world["field"]).post(
        reverse("portal:htmx-field-submit"),
        {
            "complaint_id": str(world["complaint"].complaint_id),
            "work_summary": "Repaired the DNCC road and resurfaced the carriageway fully after inspection.",
            "after_lat": "23.805", "after_lon": "90.368",
        },
    )


# 1. Completion notifies Field Worker + Command + Authority, NOT the Citizen.
def test_completion_notifies_worker_command_authority_not_citizen(world):
    mail.outbox.clear()
    assert _submit_completion(world).status_code == 200

    world["complaint"].refresh_from_db()
    assert world["complaint"].status == Complaint.ComplaintStatus.RESOLVED_PENDING
    report = ResolutionReport.objects.get(complaint=world["complaint"])
    assert report.admin_approval_status == ResolutionReport.AdminApprovalStatus.PENDING

    assert _notif(world["field"]) >= 1
    assert _notif(world["command"]) >= 1
    assert _notif(world["authority"]) >= 1
    assert _notif(world["citizen"]) == 0, "citizen must NOT be notified of completion yet"

    recipients = {addr for m in mail.outbox for addr in m.to}
    assert "citizen_fa@x.test" not in recipients
    assert "cmd_fa@x.test" in recipients and "auth_fa@x.test" in recipients and "fw_fa@x.test" in recipients


# 2. Interim progress update notifies Command + Authority.
def test_progress_update_notifies_command_and_authority(world):
    mail.outbox.clear()
    resp = _client(world["field"]).post(
        reverse("portal:htmx-field-progress-update"),
        {"complaint_id": str(world["complaint"].complaint_id),
         "message": "Excavation started, 40% complete, materials on site."},
    )
    assert resp.status_code == 200
    assert ComplaintProgressUpdate.objects.filter(complaint=world["complaint"]).exists()
    assert _notif(world["command"], "PROGRESS_UPDATE") >= 1
    assert _notif(world["authority"], "PROGRESS_UPDATE") >= 1
    recipients = {addr for m in mail.outbox for addr in m.to}
    assert "cmd_fa@x.test" in recipients and "auth_fa@x.test" in recipients


# 3. Only after approval does the Citizen get In-App + SMS + Email.
def test_approval_notifies_citizen_inapp_sms_email(world):
    assert _submit_completion(world).status_code == 200
    report = ResolutionReport.objects.get(complaint=world["complaint"])
    assert _notif(world["citizen"]) == 0

    mail.outbox.clear()
    resp = _client(world["command"]).post(
        reverse("portal:htmx-resolution-review", args=[report.report_id]), {"decision": "approve"}
    )
    assert resp.status_code == 200

    report.refresh_from_db()
    world["complaint"].refresh_from_db()
    assert report.admin_approval_status == ResolutionReport.AdminApprovalStatus.APPROVED
    assert report.approved_by_id == world["command"].id and report.approved_at is not None
    assert world["complaint"].status == Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY

    channels = set(CitizenNotification.objects.filter(user=world["citizen"]).values_list("channel", flat=True))
    assert "IN_APP" in channels and "SMS" in channels, f"citizen channels: {channels}"
    assert any("citizen_fa@x.test" in m.to for m in mail.outbox), "citizen must receive completion email"


def test_authority_officer_can_also_approve(world):
    assert _submit_completion(world).status_code == 200
    report = ResolutionReport.objects.get(complaint=world["complaint"])
    resp = _client(world["authority"]).post(
        reverse("portal:htmx-resolution-review", args=[report.report_id]), {"decision": "approve"}
    )
    assert resp.status_code == 200
    report.refresh_from_db()
    assert report.admin_approval_status == ResolutionReport.AdminApprovalStatus.APPROVED
    assert CitizenNotification.objects.filter(user=world["citizen"]).exists()


# Rework path: notify Field Worker, reopen to IN_PROGRESS, citizen untouched.
def test_rework_notifies_field_worker_and_reopens(world):
    assert _submit_completion(world).status_code == 200
    report = ResolutionReport.objects.get(complaint=world["complaint"])
    citizen_before = _notif(world["citizen"])

    resp = _client(world["command"]).post(
        reverse("portal:htmx-resolution-review", args=[report.report_id]), {"decision": "rework"}
    )
    assert resp.status_code == 200
    report.refresh_from_db()
    world["complaint"].refresh_from_db()
    assert report.admin_approval_status == ResolutionReport.AdminApprovalStatus.REWORK_REQUESTED
    assert world["complaint"].status == Complaint.ComplaintStatus.IN_PROGRESS
    assert _notif(world["field"]) >= 1
    assert _notif(world["citizen"]) == citizen_before == 0


# 4. Unauthorized roles get 403 on the review endpoint.
def test_unauthorized_roles_403_on_review(world):
    assert _submit_completion(world).status_code == 200
    report = ResolutionReport.objects.get(complaint=world["complaint"])
    url = reverse("portal:htmx-resolution-review", args=[report.report_id])
    for u in (world["citizen"], world["field"]):
        assert _client(u).post(url, {"decision": "approve"}).status_code == 403, u.username
    # Guest is redirected to login (302), not allowed either.
    assert _client().post(url, {"decision": "approve"}).status_code in (302, 403)
