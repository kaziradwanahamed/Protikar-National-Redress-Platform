"""End-to-End Local Portal Tests: Real Media/Voice Upload, Field Resolution, Two-Key & Crisis Toggle.

Exercises the full citizen -> field worker -> Two-Key -> command flow under strict,
role-first RBAC: the citizen intake/verdict run as the logged-in Citizen (owner via
its session UCT hash), the field resolution runs as the assigned Field Worker, and
the crisis toggle runs as a Super Admin.
"""

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse

from apps.complaints.models import AuditLog, Complaint, ResolutionReport, TicketAssignment
from apps.organogram.models import RoleLevel

User = get_user_model()
MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"


@pytest.mark.django_db
@override_settings(
    USE_REMOTE_AI_SERVICE=False,
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
def test_local_end_to_end_citizen_field_twokey_and_crisis_flow(client, ndc_org_fixture):
    env = ndc_org_fixture

    # 1. Citizen signs in (role-first) and submits a multipart complaint + photo/voice.
    client.force_login(env["citizen"], backend=MODEL_BACKEND)
    photo = SimpleUploadedFile("pothole.jpg", b"fake-jpeg-bytes", content_type="image/jpeg")
    voice = SimpleUploadedFile("note.webm", b"fake-audio-bytes", content_type="audio/webm")
    resp_sub = client.post(
        reverse("portal:htmx-submit"),
        {
            "raw_text_en": "Burst WASA pipe and broken DNCC road in Gulshan-2.",
            "lat": "23.7925",
            "lon": "90.4143",
            "photo_file": photo,
            "voice_audio_file": voice,
        },
    )
    assert resp_sub.status_code == 200
    complaint = Complaint.objects.order_by("-created_at").first()
    assert complaint is not None
    assert "/media/voice/" in complaint.voice_audio_url

    # The ticket is assigned down to the Field Worker's seat (Assignment Isolation).
    TicketAssignment.objects.create(
        complaint=complaint,
        doptor_office_id=env["dncc"].doptor_office_id,
        doptor_seat_id=env["fw"].doptor_seat_id,
        role_level=RoleLevel.FIELD_WORKER,
        is_active=True,
    )
    field_worker = User.objects.create_user(
        username="e2e_field_worker",
        password="Demo@2026-TEST",
        account_type=User.AccountType.OFFICER,
        doptor_seat_id=env["fw"].doptor_seat_id,
        doptor_role_level=RoleLevel.FIELD_WORKER,
    )

    # 2. Field Worker submits a geo-tagged After photo within 100m -> PENDING_CITIZEN_VERIFY.
    fw_client = Client()
    fw_client.force_login(field_worker, backend=MODEL_BACKEND)
    after_photo = SimpleUploadedFile("after.jpg", b"fixed-jpeg-bytes", content_type="image/jpeg")
    resp_fw = fw_client.post(
        reverse("portal:htmx-field-submit"),
        {
            "complaint_id": str(complaint.complaint_id),
            "submitted_by_seat": env["fw"].doptor_seat_id,
            "supervisor_signoff_seat": env["sup"].doptor_seat_id,
            "work_summary": "Replaced broken pipe and resurfaced Gulshan-2 carriageway.",
            "after_lat": "23.7926",
            "after_lon": "90.4144",
            "after_photo_file": after_photo,
        },
    )
    assert resp_fw.status_code == 200
    complaint.refresh_from_db()
    # New workflow: field completion holds at RESOLVED_PENDING awaiting admin approval.
    assert complaint.status == Complaint.ComplaintStatus.RESOLVED_PENDING

    # 2b. Command/Authority approves the completion report -> PENDING_CITIZEN_VERIFY.
    report = ResolutionReport.objects.filter(complaint=complaint).latest("submitted_at")
    approver = Client()
    approver.force_login(
        User.objects.create_superuser(
            username="e2e_approver", email="approver@cabinet.gov.bd", password="Demo@2026-TEST"
        ),
        backend=MODEL_BACKEND,
    )
    resp_approve = approver.post(
        reverse("portal:htmx-resolution-review", args=[report.report_id]), {"decision": "approve"}
    )
    assert resp_approve.status_code == 200
    complaint.refresh_from_db()
    assert complaint.status == Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY

    # 3. The SAME citizen accepts via Two-Key Verification (owns the complaint) -> CLOSED.
    resp_vk = client.post(
        reverse("portal:htmx-two-key-verdict", args=[complaint.complaint_id]),
        {"verdict": "ACCEPTED", "feedback": "Verified fixed on site."},
    )
    assert resp_vk.status_code == 200
    complaint.refresh_from_db()
    assert complaint.status == Complaint.ComplaintStatus.CLOSED

    # 4. Command Center Crisis Mode Toggle works (Super Admin) with HTTP 200.
    admin = Client()
    admin.force_login(
        User.objects.create_superuser(
            username="e2e_super_admin", email="super@cabinet.gov.bd", password="Demo@2026-TEST"
        ),
        backend=MODEL_BACKEND,
    )
    resp_crisis = admin.post(reverse("portal:htmx-toggle-crisis"))
    assert resp_crisis.status_code == 200
    assert AuditLog.verify_chain()[0] is True
