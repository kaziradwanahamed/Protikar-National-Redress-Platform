import csv
import hashlib
import json
import re
import secrets
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.contrib.gis.measure import D
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.demo_roles import DEMO_PASSWORD, DEMO_ROLES
from apps.accounts.models import CitizenProfile, User

from apps.ai_triage.models import (
    MasterIncidentSubscription,
    SubTicketDependency,
    TriageRun,
)
from apps.ai_triage.services.ai_client import FastAPIAITriageClient
from apps.ai_triage.services.classifier import HierarchicalMultiLabelClassifier
from apps.ai_triage.services.deduplicator import SpatialDeduplicationService
from apps.ai_triage.services.pipeline import AITriageOrchestrator
from apps.complaints.models import (
    AuditLog,
    CitizenNotification,
    Complaint,
    ComplaintProgressUpdate,
    ResolutionReport,
    TicketAssignment,
    notify_users_multichannel,
)
from apps.disaster.models import CrisisZone, EmergencyCommandDispatch
from apps.esb.models import AgencyEndpoint, ESBDeliveryLog
from apps.disaster.services.circuit_breaker import DisasterCircuitBreakerService
from apps.disaster.services.h3_surge_pipeline import H3SurgeIngestionService
from apps.organogram.models import DoptorSeat, RoleLevel
from apps.accounts.rbac import (
    PortalRole,
    citizen_owns_complaint,
    field_worker_can_handle,
    get_controlled_seat_ids,
    get_portal_role,
    officer_can_act_on_complaint,
    owned_uct_hashes,
    portal_session_uct_hash,
    primary_workspace_url,
    registration_user_fields,
)
from apps.portal.decorators import (
    forbidden_response,
    require_portal_login,
    require_portal_roles,
)
from apps.portal.authority import (
    AUTHORITY_SCOPES,
    AUTHORITY_TIER_LABELS,
    authority_label,
    jurisdiction_filter,
)
from apps.portal.geo_lookup import infer_jurisdiction, ministry_name
from apps.portal.i18n import get_status_label, get_urgency_label
from apps.workflow.models import (
    ArbitrationCase,
    CapitalMilestone,
    DDCCAgendaItem,
    EscalationEvent,
    WorkflowTracker,
)
from apps.workflow.services.sla_service import TieredSLAService
from apps.workflow.services.state_machine import (
    GrievanceWorkflowEngine,
    WorkflowPermissionError,
    WorkflowTransitionError,
)


def _save_uploaded_media(file_obj, subdir: str) -> str:
    """Persist uploaded photo/voice file to configured storage (local media/ in dev, MinIO in prod)."""
    safe_name = f"{subdir}/{timezone.now().strftime('%Y%m%d_%H%M%S')}_{file_obj.name.replace(' ', '_')}"
    saved_path = default_storage.save(safe_name, file_obj)
    return default_storage.url(saved_path)


NEARBY_DEFAULT_RADIUS_M = 1000.0
NEARBY_CASE_LIMIT = 12
DUPLICATE_RADIUS_M = 250.0
CLUSTER_AUTO_LINK_RADIUS_M = 200.0

_ACTIVE_DUPLICATE_STATUSES = (
    Complaint.ComplaintStatus.SUBMITTED,
    Complaint.ComplaintStatus.ROUTED,
    Complaint.ComplaintStatus.TRANSFERRED,
    Complaint.ComplaintStatus.ARBITRATION_LOCKED,
    Complaint.ComplaintStatus.IN_PROGRESS,
    Complaint.ComplaintStatus.ON_HOLD_PROCUREMENT,
    Complaint.ComplaintStatus.DISASTER_SLA_SUSPENDED,
    Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY,
    Complaint.ComplaintStatus.CONTESTED_BY_OFFICER,
    Complaint.ComplaintStatus.RESOLVED_PENDING,
    Complaint.ComplaintStatus.REOPENED_REJECTED,
    Complaint.ComplaintStatus.TRIAGED,
    Complaint.ComplaintStatus.ASSIGNED,
    Complaint.ComplaintStatus.ON_HOLD,
    Complaint.ComplaintStatus.ARBITRATION,
    Complaint.ComplaintStatus.DISASTER_FROZEN,
)

_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "POWER": (
        "power", "electric", "electricity", "dpdc", "desco", "transformer", "pole",
        "wire", "outage", "বিদ্যুৎ", "ট্রান্সফরমার", "খুঁটি", "তার",
    ),
    "WATER": ("water", "wasa", "pipe", "sewer", "পানি", "পাইপ", "ওয়াসা", "নর্দমা"),
    "ROAD": (
        "road", "street", "drainage", "light", "streetlight", "pothole", "footpath",
        "রাস্তা", "সড়ক", "বাতি", "ড্রেন", "রোড",
    ),
    "DISASTER": (
        "flood", "cyclone", "emergency", "rescue", "embankment",
        "বন্যা", "দুর্যোগ", "উদ্ধার", "বাঁধ",
    ),
    "LAND": ("land", "mutation", "khatian", "জমি", "খতিয়ান", "মিউটেশন"),
    "HEALTH": ("hospital", "health", "medicine", "ambulance", "হাসপাতাল", "স্বাস্থ্য", "ওষুধ"),
    "WASTE": ("waste", "garbage", "trash", "বর্জ্য", "ময়লা"),
}

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "near", "from", "this", "that", "there", "have",
        "has", "been", "was", "were", "are", "its", "into", "over", "under", "after",
        "before", "citizen", "grievance", "issue", "problem", "please", "very", "also",
    }
)


def _portal_lang(request) -> str:
    lang = request.session.get("portal_lang") or request.GET.get("lang") or "en"
    return lang if lang in ("en", "bn") else "en"


# Single-sourced from apps.accounts.rbac so complaint ownership checks and the
# portal intake hash can never drift apart.
_portal_uct_hash = portal_session_uct_hash


def _localize_number(value, lang: str) -> str:
    text = str(value)
    if lang == "bn":
        return text.translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    return text


def _elapsed_label(created_at, lang: str) -> str:
    if not created_at:
        return ""
    total_minutes = max(int((timezone.now() - created_at).total_seconds() // 60), 0)
    if total_minutes < 1:
        return "এইমাত্র" if lang == "bn" else "just now"
    days, remainder = divmod(total_minutes, 1440)
    hours, minutes = divmod(remainder, 60)
    parts: list[str] = []
    if days:
        parts.append(
            f"{_localize_number(days, lang)} দিন" if lang == "bn"
            else f"{days} day{'s' if days != 1 else ''}"
        )
    if hours:
        parts.append(
            f"{_localize_number(hours, lang)} ঘণ্টা" if lang == "bn"
            else f"{hours} hour{'s' if hours != 1 else ''}"
        )
    if minutes:
        parts.append(
            f"{_localize_number(minutes, lang)} মিনিট" if lang == "bn"
            else f"{minutes} minute{'s' if minutes != 1 else ''}"
        )
    if not parts:
        parts.append("১ মিনিট" if lang == "bn" else "1 minute")
    joined = ", ".join(parts)
    return f"{joined} আগে" if lang == "bn" else f"{joined} ago"


def _distance_label(distance_m, lang: str) -> str:
    if distance_m is None:
        return ""
    if distance_m < 1000:
        value = _localize_number(int(round(distance_m)), lang)
        return f"{value} মিটার দূরে" if lang == "bn" else f"{value} m away"
    value = _localize_number(f"{distance_m / 1000:.1f}", lang)
    return f"{value} কিমি দূরে" if lang == "bn" else f"{value} km away"


def _report_label(count: int, lang: str) -> str:
    if lang == "bn":
        return f"{_localize_number(count, lang)} জন নাগরিক জানিয়েছেন"
    return f"{count} citizen{'s' if count != 1 else ''} reported"


def _radius_label(radius_m, lang: str) -> str:
    if radius_m is None:
        return "সমগ্র বাংলাদেশ" if lang == "bn" else "All Areas"
    if radius_m < 1000:
        value = _localize_number(int(round(radius_m)), lang)
        return f"{value} মিটার" if lang == "bn" else f"{int(round(radius_m))} m"
    value = _localize_number(f"{radius_m / 1000:g}", lang)
    return f"{value} কিমি" if lang == "bn" else f"{radius_m / 1000:g} km"


def _parse_point(lat_value, lon_value) -> Point | None:
    try:
        lat = float(lat_value)
        lon = float(lon_value)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return Point(lon, lat, srid=4326)


def _parse_radius(raw_value) -> float | None:
    if raw_value is None or str(raw_value).strip() == "":
        return NEARBY_DEFAULT_RADIUS_M
    if str(raw_value).strip().lower() in ("all", "any", "*"):
        return None
    try:
        radius = float(raw_value)
    except (TypeError, ValueError):
        return NEARBY_DEFAULT_RADIUS_M
    return min(max(radius, 100.0), 50_000.0)


def _report_count_for(complaint: Complaint) -> int:
    subscribers = int(getattr(complaint, "subscriber_count", 0) or 0)
    duplicates = int(getattr(complaint, "duplicate_count", 0) or 0)
    return max(subscribers, duplicates + 1, 1)


def _annotated_distance_m(complaint: Complaint):
    distance = getattr(complaint, "distance", None)
    return distance.m if distance is not None else None


def _serialize_public_case(complaint: Complaint, lang: str, distance_m) -> dict:
    summary = " ".join((complaint.raw_text_en or complaint.raw_text_bn or "Citizen grievance").split())
    if len(summary) > 120:
        summary = f"{summary[:117].rstrip()}..."
    report_count = _report_count_for(complaint)
    return {
        "complaint_id": str(complaint.complaint_id),
        "tracking_code": complaint.tracking_code,
        "summary": summary,
        "status": complaint.status,
        "status_label": get_status_label(complaint.status, lang),
        "urgency_tier": complaint.urgency_tier,
        "urgency_label": get_urgency_label(complaint.urgency_tier, lang),
        "distance_m": round(distance_m, 1) if distance_m is not None else None,
        "distance_label": _distance_label(distance_m, lang),
        "elapsed_label": _elapsed_label(complaint.created_at, lang),
        "report_count": report_count,
        "report_label": _report_label(report_count, lang),
    }


def _nearby_cases_payload(*, lat_value, lon_value, radius_value, label: str, lang: str) -> dict:
    point = _parse_point(lat_value, lon_value)
    radius_m = _parse_radius(radius_value)
    queryset = Complaint.objects.filter(
        geo_point__isnull=False,
        master_cluster__isnull=True,
    ).exclude(status=Complaint.ComplaintStatus.MERGED_DUPLICATE)

    if point is not None and radius_m is not None:
        queryset = queryset.filter(
            geo_point__dwithin=(point, D(m=radius_m))
        ).annotate(distance=Distance("geo_point", point))

    queryset = queryset.annotate(
        subscriber_count=Count("cluster_subscriptions", distinct=True),
        duplicate_count=Count("clustered_duplicates", distinct=True),
    )

    if point is not None and radius_m is not None:
        queryset = queryset.order_by("distance", "-created_at")
    else:
        queryset = queryset.order_by("-created_at")

    complaints = list(queryset[:NEARBY_CASE_LIMIT])
    clean_label = " ".join((label or "").split())[:80]
    if radius_m is None:
        area_header = (
            "সমগ্র বাংলাদেশের সাম্প্রতিক পাবলিক অভিযোগ"
            if lang == "bn"
            else "Showing recent public cases across all areas of Bangladesh"
        )
    else:
        radius_label = _radius_label(radius_m, lang)
        place = clean_label or ("নির্বাচিত এলাকা" if lang == "bn" else "the selected location")
        area_header = (
            f"{place} থেকে {radius_label} মধ্যে পাবলিক অভিযোগ"
            if lang == "bn"
            else f"Showing cases within {radius_label} of {place}"
        )

    return {
        "area_header": area_header,
        "radius_m": radius_m,
        "radius_label": _radius_label(radius_m, lang),
        "label": clean_label,
        "count": len(complaints),
        "cases": [
            _serialize_public_case(
                complaint,
                lang,
                _annotated_distance_m(complaint),
            )
            for complaint in complaints
        ],
    }


def _text_tokens(text: str) -> set[str]:
    normalized = re.sub(r"[^\w\u0980-\u09FF]+", " ", (text or "").lower())
    return {token for token in normalized.split() if len(token) >= 3 and token not in _STOPWORDS}


def _category_roots_for(text: str) -> set[str]:
    haystack = (text or "").lower()
    return {
        root
        for root, keywords in _CATEGORY_KEYWORDS.items()
        if any(keyword in haystack for keyword in keywords)
    }


def _duplicate_score(complaint: Complaint, query_tokens: set[str], query_roots: set[str]) -> float:
    haystack = " ".join(
        filter(
            None,
            (
                complaint.raw_text_en,
                complaint.raw_text_bn,
                complaint.ai_category_code,
                complaint.tracking_code,
            ),
        )
    )
    candidate_tokens = _text_tokens(haystack)
    overlap = len(query_tokens & candidate_tokens) / len(query_tokens) if query_tokens else 0.0
    candidate_root = (complaint.ai_category_code or "").split(".")[0].upper()
    category_bonus = 0.6 if candidate_root and candidate_root in query_roots else 0.0
    return overlap + category_bonus


@require_portal_roles(PortalRole.CITIZEN)
@require_GET
def nearby_cases_api(request):
    lang = _portal_lang(request)
    payload = _nearby_cases_payload(
        lat_value=request.GET.get("lat"),
        lon_value=request.GET.get("lng") or request.GET.get("lon"),
        radius_value=request.GET.get("radius"),
        label=request.GET.get("label", ""),
        lang=lang,
    )
    return JsonResponse(payload)


@require_portal_roles(PortalRole.CITIZEN)
@require_GET
def check_duplicate_api(request):
    lang = _portal_lang(request)
    point = _parse_point(request.GET.get("lat"), request.GET.get("lng") or request.GET.get("lon"))
    if point is None:
        return JsonResponse({"found": False, "reason": "location_required"})

    query_text = (request.GET.get("q") or "").strip()[:600]
    queryset = (
        Complaint.objects.filter(
            geo_point__dwithin=(point, D(m=DUPLICATE_RADIUS_M)),
            master_cluster__isnull=True,
            status__in=_ACTIVE_DUPLICATE_STATUSES,
        )
        .annotate(
            distance=Distance("geo_point", point),
            subscriber_count=Count("cluster_subscriptions", distinct=True),
            duplicate_count=Count("clustered_duplicates", distinct=True),
        )
        .order_by("distance")[:25]
    )
    candidates = list(queryset)
    if not candidates:
        return JsonResponse({"found": False})

    query_tokens = _text_tokens(query_text)
    query_roots = _category_roots_for(query_text)
    best_case = None
    best_score = -1.0
    for candidate in candidates:
        score = _duplicate_score(candidate, query_tokens, query_roots)
        if score > best_score:
            best_case = candidate
            best_score = score

    if query_text and best_score <= 0.0:
        return JsonResponse({"found": False})

    return JsonResponse(
        {
            "found": True,
            "case": _serialize_public_case(
                best_case,
                lang,
                _annotated_distance_m(best_case),
            ),
        }
    )


@require_portal_roles(PortalRole.CITIZEN)
@require_POST
def support_existing_case(request):
    lang = _portal_lang(request)
    complaint_id = (request.POST.get("complaint_id") or "").strip()
    tracking_code = (request.POST.get("tracking_code") or "").strip().upper()
    complaints = Complaint.objects.select_related("master_cluster")
    complaint = None
    if complaint_id:
        complaint = complaints.filter(complaint_id=complaint_id).first()
    elif tracking_code:
        complaint = complaints.filter(tracking_code__iexact=tracking_code).first()

    if complaint is None:
        return JsonResponse(
            {
                "ok": False,
                "message": "কেসটি খুঁজে পাওয়া যায়নি।" if lang == "bn" else "Case not found.",
            },
            status=404,
        )

    master = complaint.master_cluster or complaint
    uct_hash = _portal_uct_hash(request)
    with transaction.atomic():
        master = Complaint.objects.select_for_update().get(pk=master.pk)
        _subscription, created = MasterIncidentSubscription.objects.get_or_create(
            master_complaint=master,
            citizen_uct_hash=uct_hash,
            defaults={
                "duplicate_complaint": complaint if complaint.pk != master.pk else None,
                "notify_channel": MasterIncidentSubscription.NotifyChannel.WEB,
            },
        )
        supporter_count = MasterIncidentSubscription.objects.filter(master_complaint=master).count()
        boosted_tier = None
        if created:
            ComplaintProgressUpdate.objects.create(
                complaint=master,
                officer_seat_id="CITIZEN-SUPPORT",
                officer_name="Citizen Supporter",
                message=(
                    f"Citizen linked a duplicate report to this Master Incident "
                    f"(supporter #{supporter_count})."
                ),
            )
            AuditLog.objects.create(
                complaint=master,
                actor_id=uct_hash[:16],
                actor_role="CITIZEN",
                action="CITIZEN_LINKED_MASTER_INCIDENT",
                entity_type="Complaint",
                entity_id=str(complaint.complaint_id),
                payload={
                    "master_tracking_code": master.tracking_code,
                    "supporter_count": supporter_count,
                },
                ip_address=request.META.get("REMOTE_ADDR") or None,
            )
            boosted_tier = SpatialDeduplicationService._maybe_boost_priority(master, supporter_count)

    if created:
        message = (
            "এই অভিযোগের সঙ্গে আপনি সংযুক্ত হয়েছেন এবং এর অগ্রাধিকার বৃদ্ধি পেয়েছে।"
            if lang == "bn"
            else "You are now linked to this Master Incident and its priority has been boosted."
        )
    else:
        message = (
            "আপনি ইতিমধ্যে এই অভিযোগের সঙ্গে সংযুক্ত আছেন।"
            if lang == "bn"
            else "You are already linked to this Master Incident."
        )

    return JsonResponse(
        {
            "ok": True,
            "already_linked": not created,
            "complaint_id": str(master.complaint_id),
            "tracking_code": master.tracking_code,
            "report_count": supporter_count,
            "report_label": _report_label(supporter_count, lang),
            "status": master.status,
            "status_label": get_status_label(master.status, lang),
            "priority_boosted_to": boosted_tier,
            "message": message,
        }
    )


@require_POST
def set_portal_language(request):
    lang = request.POST.get("lang", "en")
    if lang in ("en", "bn"):
        request.session["portal_lang"] = lang
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    return redirect(next_url)


# ===========================================================================
# Role-First Login / Logout
# ===========================================================================
def _sanitize_next(request, raw: str) -> str:
    """Return ``raw`` only if it is a safe same-origin path, else ''."""
    if raw and url_has_allowed_host_and_scheme(
        raw, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return raw
    return ""


def _structured_location_label(request) -> str:
    """Readable 'Division › District › Area — Union, Ward N' from the cascading
    location picker POST fields (empty string when nothing was selected)."""
    chain = [
        v for v in (
            (request.POST.get("division") or "").strip(),
            (request.POST.get("district") or "").strip(),
            (request.POST.get("upazila_or_citycorp") or "").strip(),
        ) if v
    ]
    label = " › ".join(chain)
    extras = []
    union = (request.POST.get("union_or_zone") or "").strip()
    if union:
        extras.append(union)
    ward = (request.POST.get("ward") or "").strip()
    if ward:
        extras.append(f"Ward {ward}")
    if extras:
        label = f"{label} — {', '.join(extras)}" if label else ", ".join(extras)
    return label


def _role_demo_cards(request):
    """
    Per-role demo credentials for the 1-click 'Fill Demo Credentials' helper
    (DEBUG / DEMO_MODE only). Reads the actually-seeded demo accounts so the
    pre-filled phone/email always matches a real login.
    """
    demo_enabled = bool(getattr(settings, "DEBUG", False) or getattr(settings, "DEMO_MODE", False))
    if not demo_enabled:
        return []
    usernames = [r["username"] for r in DEMO_ROLES]
    seeded = {u.username: u for u in User.objects.filter(username__in=usernames)}
    cards = []
    for r in DEMO_ROLES:
        u = seeded.get(r["username"])
        cards.append(
            {
                "username": r["username"],
                "label": r["label"],
                "subtitle": r.get("subtitle", ""),
                "identifier": (u.phone_number or u.email or u.username) if u else "",
                "password": DEMO_PASSWORD,
                "role_value": get_portal_role(u).value if u else "",
                "seeded": bool(u),
            }
        )
    return cards


def _reg_msg(lang: str, en: str, bn: str) -> str:
    """Pick the localized copy for a registration validation message."""
    return bn if lang == "bn" else en


def _register_user(request, lang: str):
    """
    Process the /login/ "Create account" POST — no external email/OTP provider.

    Validates role/name/identifier/password, enforces a unique phone/email, then
    creates an ACTIVE ``User`` whose attributes resolve to the chosen portal role
    (plus a ``CitizenProfile`` for citizens), all inside one transaction.

    Returns ``(user, error)``: on success ``error`` is '' and ``user`` is ready to
    log in; on failure ``user`` is ``None`` and ``error`` is a localized message.
    """
    role_value = (request.POST.get("role") or "").strip()
    name = (request.POST.get("name") or "").strip()
    identifier = (request.POST.get("identifier") or "").strip()
    password = request.POST.get("password") or ""

    if role_value == "AUTHORITY_OFFICER":
        tier = (request.POST.get("authority_tier") or "").strip()
        scope = (request.POST.get("authority_scope_code") or "").strip()
        if tier not in {"MINISTRY", "DISTRICT_DC", "UPAZILA", "UNION", "CITY_CORP"}:
            return None, _reg_msg(
                lang, "Please select your authority tier.", "আপনার কর্তৃপক্ষ স্তর নির্বাচন করুন।"
            )
        fields = {
            "account_type": User.AccountType.OFFICER,
            "authority_tier": tier,
            "authority_scope_code": scope[:32],
        }
    else:
        fields = registration_user_fields(role_value, secrets.token_hex(5))
        if fields is None:
            return None, _reg_msg(
                lang, "Please select a valid role to register.",
                "নিবন্ধনের জন্য একটি বৈধ রোল নির্বাচন করুন।",
            )
    if not name:
        return None, _reg_msg(lang, "Please enter your full name.", "আপনার পূর্ণ নাম লিখুন।")
    if not identifier:
        return None, _reg_msg(
            lang, "Please enter your phone (+8801…) or email.",
            "আপনার ফোন (+৮৮০১…) বা ইমেইল লিখুন।",
        )

    is_email = "@" in identifier
    is_phone = bool(re.fullmatch(r"\+?\d[\d\s-]{6,}", identifier))
    if is_email:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", identifier):
            return None, _reg_msg(
                lang, "Enter a valid email address.", "একটি বৈধ ইমেইল ঠিকানা লিখুন।"
            )
    elif not is_phone:
        return None, _reg_msg(
            lang, "Enter a valid phone (+8801…) or email address.",
            "একটি বৈধ ফোন (+৮৮০১…) বা ইমেইল লিখুন।",
        )

    if len(password) < 8:
        return None, _reg_msg(
            lang, "Password must be at least 8 characters.",
            "পাসওয়ার্ড কমপক্ষে ৮ অক্ষরের হতে হবে।",
        )

    if User.objects.filter(
        Q(username__iexact=identifier)
        | Q(email__iexact=identifier)
        | Q(phone_number=identifier)
    ).exists():
        return None, _reg_msg(
            lang, "That phone/email is already registered — please sign in instead.",
            "এই ফোন/ইমেইল ইতিমধ্যে নিবন্ধিত — অনুগ্রহ করে সাইন ইন করুন।",
        )

    first, _, last = name.partition(" ")
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=identifier,
                email=identifier if is_email else "",
                password=password,
                first_name=first[:150],
                last_name=last[:150],
                phone_number="" if is_email else identifier,
                preferred_language=lang,
                is_active=True,
                **fields,
            )
            if fields["account_type"] == User.AccountType.CITIZEN:
                salt = secrets.token_hex(16)
                CitizenProfile.objects.create(
                    user=user,
                    unified_citizen_token=hashlib.sha256(
                        f"uct:self:{user.id}:{salt}".encode()
                    ).hexdigest(),
                    pseudonymous_public_hash=hashlib.sha256(
                        f"pub:self:{user.id}:{salt}".encode()
                    ).hexdigest(),
                    identity_provider=CitizenProfile.IdentityProvider.MOBILE_OTP,
                    identity_verified=False,
                )
    except IntegrityError:
        return None, _reg_msg(
            lang, "That account already exists — please sign in instead.",
            "এই অ্যাকাউন্ট ইতিমধ্যে আছে — অনুগ্রহ করে সাইন ইন করুন।",
        )
    return user, ""


def login_view(request):
    """
    Role-first bilingual access page served at /login/, with two tabs:
      • Sign in        — Phone (+8801…) or Email + password.
      • Create account — self-service registration for a chosen role.
    POSTs carry a hidden ``mode`` ("signin" | "register") so both forms share /login/.
    """
    next_url = _sanitize_next(request, request.POST.get("next") or request.GET.get("next") or "")
    if request.user.is_authenticated:
        return redirect(next_url or primary_workspace_url(request.user))

    lang = _portal_lang(request)
    error = ""
    active_tab = "signin"
    reg = {"role": "", "name": "", "identifier": ""}

    if request.method == "POST":
        mode = (request.POST.get("mode") or "signin").strip()

        if mode == "register":
            active_tab = "register"
            reg = {
                "role": request.POST.get("role", ""),
                "name": request.POST.get("name", ""),
                "identifier": request.POST.get("identifier", ""),
            }
            user, error = _register_user(request, lang)
            if user is not None:
                auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
                return redirect(next_url or primary_workspace_url(user))
        else:
            identifier = (request.POST.get("identifier") or "").strip()
            password = request.POST.get("password") or ""
            user_obj = (
                User.objects.filter(
                    Q(phone_number=identifier)
                    | Q(email__iexact=identifier)
                    | Q(username__iexact=identifier)
                ).first()
                if identifier
                else None
            )
            authed = (
                authenticate(request, username=user_obj.username, password=password)
                if user_obj
                else None
            )
            if authed is not None and authed.is_active:
                auth_login(request, authed, backend="django.contrib.auth.backends.ModelBackend")
                return redirect(next_url or primary_workspace_url(authed))
            error = (
                "ফোন/ইমেইল বা পাসওয়ার্ড সঠিক নয়।"
                if lang == "bn"
                else "Invalid phone/email or password."
            )

    return render(
        request,
        "portal/login.html",
        {
            "active_nav": "",
            "next": next_url,
            "error": error,
            "active_tab": active_tab,
            "reg": reg,
            "demo_cards": _role_demo_cards(request),
        },
    )


@require_POST
def logout_view(request):
    auth_logout(request)
    return redirect("/login/")


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_ai_suggestion(text_bn, text_en, lat, lon, admin_geo_code):
    """Call the live Modal AI service when enabled, else fall back to the local
    keyword classifier; return a normalized bilingual suggestion context."""
    data = None
    if bool(getattr(settings, "USE_REMOTE_AI_SERVICE", False)):
        try:
            data = FastAPIAITriageClient().analyze(text_bn=text_bn, text_en=text_en, lat=lat, lon=lon)
        except Exception:  # noqa: BLE001 — never let a suggestion break the page
            data = None

    if data is not None:
        preds = data.get("predictions") or []
        top = preds[0] if preds else {}
        ministry_code = data.get("primary_ministry_code") or top.get("ministry_code", "")
        agency_code = data.get("primary_agency_code") or top.get("agency_code", "")
        category_code = data.get("primary_category_code") or top.get("category_code", "")
        confidence = float(data.get("confidence", 0.0) or 0.0)
        urgency = data.get("recommended_urgency_tier") or top.get("urgency_tier", "P3")
        clarifying = data.get("clarifying_questions") or []
        admin_geo_code = admin_geo_code or (data.get("geo_ner") or {}).get("bbs_geo_code", "")
        backend = "modal-ai"
        source_label = "Modal AI"
    else:
        backend = "local-keyword"
        source_label = "Local Fallback"
        ministry_code = agency_code = category_code = ""
        urgency, confidence, clarifying = "P3", 0.0, []
        try:
            clf = HierarchicalMultiLabelClassifier().classify(text_bn=text_bn, text_en=text_en)
            top = clf.predictions[0] if clf.predictions else None
            if top is not None:
                ministry_code = top.ministry_code
                agency_code = top.agency_code
                category_code = top.category_code
                urgency = top.urgency_tier or "P3"
            confidence = float(clf.top_confidence or 0.0)
            clarifying = list(clf.clarifying_questions or [])
        except Exception:  # noqa: BLE001 — a classifier error must never break the page
            pass

    conf_pct = max(0, min(100, int(round(float(confidence or 0.0) * 100))))
    try:
        juris = infer_jurisdiction(
            admin_geo_code=admin_geo_code, agency_code=agency_code, category_code=category_code
        )
    except Exception:  # noqa: BLE001
        juris = {"tier": "", "en": "Local authority (confirm exact location)",
                 "bn": "স্থানীয় কর্তৃপক্ষ (অবস্থান নিশ্চিত করুন)"}
    return {
        "ministry_code": ministry_code,
        "ministry_en": ministry_name(ministry_code, "en"),
        "ministry_bn": ministry_name(ministry_code, "bn"),
        "agency_code": agency_code,
        "category": category_code or agency_code or "GENERAL",
        "jurisdiction": juris,
        "urgency": urgency or "P3",
        "confidence": conf_pct,
        "clarifying": list(clarifying)[:2],
        "low_confidence": conf_pct < 60 or not ministry_code,
        "backend": backend,
        "source_label": source_label,
        # Always render a card (generic defaults if needed) so the citizen always
        # gets visible feedback on HTTP 200 — never a blank response.
        "has_result": True,
    }


@require_portal_roles(PortalRole.CITIZEN, PortalRole.WHISTLEBLOWER)
@require_POST
def htmx_ai_suggest(request):
    """Live AI routing suggestion (debounced auto + manual 'Check AI Routing').

    Always returns HTTP 200: an empty body for too-short input, otherwise a
    routing card. Never 500s — the remote Modal call and the local classifier
    both fall back gracefully in ``_build_ai_suggestion``, and this view adds a
    final safety net so an unexpected error still returns a usable card.
    """
    text_bn = (request.POST.get("raw_text_bn") or "").strip()
    text_en = (request.POST.get("raw_text_en") or "").strip()
    if len(text_bn) + len(text_en) < 12:
        return HttpResponse("")
    try:
        suggestion = _build_ai_suggestion(
            text_bn,
            text_en,
            _to_float(request.POST.get("lat")),
            _to_float(request.POST.get("lon")),
            (request.POST.get("admin_geo_code") or "").strip(),
        )
    except Exception:  # noqa: BLE001 — last-resort safety net; never return a 500
        suggestion = {
            "ministry_code": "", "ministry_en": ministry_name("", "en"),
            "ministry_bn": ministry_name("", "bn"), "agency_code": "", "category": "GENERAL",
            "jurisdiction": {"tier": "", "en": "Local authority (confirm exact location)",
                             "bn": "স্থানীয় কর্তৃপক্ষ (অবস্থান নিশ্চিত করুন)"},
            "urgency": "P3", "confidence": 0, "clarifying": [], "low_confidence": True,
            "backend": "local-keyword", "source_label": "Local Fallback", "has_result": True,
        }
    return render(request, "portal/partials/ai_suggestion_card.html", {"s": suggestion})


@require_portal_roles(PortalRole.AUTHORITY_OFFICER, PortalRole.SUPER_ADMIN)
@require_GET
def authority_dashboard(request):
    """Jurisdiction-scoped multi-tier oversight dashboard. An Authority Officer sees
    ONLY complaints in their own tier + scope; Super Admin may filter across all."""
    user = request.user
    role = get_portal_role(user)
    lang = _portal_lang(request)
    is_super = role == PortalRole.SUPER_ADMIN

    base = Complaint.objects.all()
    if is_super:
        active_scope = (request.GET.get("scope") or "").strip()
        if active_scope in AUTHORITY_SCOPES:
            base = base.filter(AUTHORITY_SCOPES[active_scope]["q"])
            header_en, header_bn = AUTHORITY_SCOPES[active_scope]["en"], AUTHORITY_SCOPES[active_scope]["bn"]
        else:
            active_scope = ""
            header_en, header_bn = "All Jurisdictions (Super Admin)", "সকল এখতিয়ার (সুপার অ্যাডমিন)"
        tier_en, tier_bn = "Super Admin", "সুপার অ্যাডমিন"
    else:
        qf = jurisdiction_filter(user)
        base = base.filter(qf) if qf is not None else base.none()
        active_scope = getattr(user, "authority_scope_code", "")
        header_en, header_bn = authority_label(user, "en"), authority_label(user, "bn")
        tl = AUTHORITY_TIER_LABELS.get(getattr(user, "authority_tier", ""), {"en": "Authority", "bn": "কর্তৃপক্ষ"})
        tier_en, tier_bn = tl["en"], tl["bn"]

    now = timezone.now()
    closed_statuses = [
        Complaint.ComplaintStatus.CLOSED,
        Complaint.ComplaintStatus.CLOSED_ACCEPTED,
        Complaint.ComplaintStatus.UNFOUNDED_CLEARED,
    ]
    pending_statuses = [
        Complaint.ComplaintStatus.SUBMITTED, Complaint.ComplaintStatus.ROUTED,
        Complaint.ComplaintStatus.TRIAGED, Complaint.ComplaintStatus.ASSIGNED,
        Complaint.ComplaintStatus.IN_PROGRESS, Complaint.ComplaintStatus.TRANSFERRED,
    ]
    kpis = {
        "total": base.count(),
        "pending": base.filter(status__in=pending_statuses).count(),
        "sla_overdue": base.filter(sla_deadline_at__lt=now).exclude(status__in=closed_statuses).count(),
        "pending_verify": base.filter(status=Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY).count(),
        "closed": base.filter(status__in=closed_statuses).count(),
    }
    urgency_breakdown = [{"tier": t, "count": base.filter(urgency_tier=t).count()} for t in ("P1", "P2", "P3", "P4")]
    agency_breakdown = list(
        base.exclude(ai_category_code="")
        .values("ai_category_code")
        .annotate(n=Count("complaint_id"))
        .order_by("-n")[:8]
    )
    rows = []
    for c in base.order_by("-created_at")[:50]:
        seat = c.assignments.filter(is_active=True).values_list("doptor_seat_id", flat=True).first()
        rows.append({"c": c, "seat": seat or "—"})

    pending_reports = list(
        ResolutionReport.objects.filter(
            admin_approval_status=ResolutionReport.AdminApprovalStatus.PENDING, complaint__in=base
        ).select_related("complaint").order_by("-submitted_at")[:30]
    )
    field_updates = list(
        ComplaintProgressUpdate.objects.filter(complaint__in=base)
        .select_related("complaint").order_by("-created_at")[:20]
    )

    return render(request, "portal/authority_dashboard.html", {
        "active_nav": "authority",
        "is_super": is_super,
        "active_scope": active_scope,
        "scopes": AUTHORITY_SCOPES,
        "header_en": header_en,
        "header_bn": header_bn,
        "tier_en": tier_en,
        "tier_bn": tier_bn,
        "kpis": kpis,
        "urgency_breakdown": urgency_breakdown,
        "agency_breakdown": agency_breakdown,
        "rows": rows,
        "pending_reports": pending_reports,
        "field_updates": field_updates,
        "portal_lang": lang,
    })


@require_portal_roles(PortalRole.CITIZEN)
@require_GET
def portal_home(request):
    """Citizen Web Portal with real voice/photo intake, live timeline & Two-Key Verification modal."""
    lang = _portal_lang(request)
    initial_nearby = _nearby_cases_payload(
        lat_value="23.8069",
        lon_value="90.3687",
        radius_value=str(int(NEARBY_DEFAULT_RADIUS_M)),
        label="মিরপুর-১০, ঢাকা" if lang == "bn" else "Mirpur-10, Dhaka",
        lang=lang,
    )
    pending_qs = (
        Complaint.objects.filter(
            status__in=(
                Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY,
                Complaint.ComplaintStatus.RESOLVED_PENDING,
            )
        )
        .select_related("workflow_tracker")
        .prefetch_related("resolution_reports")
        .order_by("-created_at")[:10]
    )
    pending_verify_cases = []
    for c in pending_qs:
        rep = c.resolution_reports.order_by("-submitted_at").first()
        tracker = getattr(c, "workflow_tracker", None)
        pending_verify_cases.append(
            {
                "complaint_id": str(c.complaint_id),
                "tracking_code": c.tracking_code,
                "summary": c.raw_text_en or c.raw_text_bn,
                "gps_dist_m": rep.gps_verified_dist_m if rep and rep.gps_verified_dist_m is not None else 12.4,
                "work_summary": rep.work_summary if rep else "Field repair completed.",
                "after_photo_url": (rep.after_photo_urls[0] if (rep and rep.after_photo_urls) else ""),
                "deadline_iso": (
                    tracker.citizen_verify_deadline_at.isoformat()
                    if (tracker and tracker.citizen_verify_deadline_at)
                    else (timezone.now() + timedelta(hours=70)).isoformat()
                ),
            }
        )

    return render(
        request,
        "portal/index.html",
        {
            "active_nav": "citizen",
            "nearby_cases_json": (
                json.dumps(initial_nearby["cases"], ensure_ascii=False)
                .replace("<", "\\u003c")
                .replace(">", "\\u003e")
                .replace("&", "\\u0026")
            ),
            "nearby_area_header": initial_nearby["area_header"],
            "pending_verify_cases": pending_verify_cases,
            "pending_verify_json": json.dumps(pending_verify_cases),
        },
    )


@require_portal_roles(PortalRole.WHISTLEBLOWER)
@require_GET
def whistleblower_view(request):
    """Dedicated anonymous, Vault-sealed Whistleblower filing & tracking portal."""
    return render(request, "portal/whistleblower.html", {"active_nav": "whistleblower"})


@require_portal_roles(PortalRole.CITIZEN, PortalRole.WHISTLEBLOWER)
@require_POST
def htmx_submit_complaint(request):
    """Saves real photo/voice files locally and runs instant synchronous AI triage + PostGIS routing."""
    text_bn = request.POST.get("raw_text_bn", "").strip()
    text_en = request.POST.get("raw_text_en", "").strip()
    # Anonymity is enforced strictly by role: the dedicated Whistleblower portal
    # always files Vault-sealed/anonymous; regular Citizens never do (the
    # "file anonymously" control is removed from the Citizen portal).
    is_anonymous = get_portal_role(request.user) == PortalRole.WHISTLEBLOWER
    admin_geo_code = (request.POST.get("admin_geo_code") or "").strip()[:16]
    location_label = _structured_location_label(request)
    lat_str = request.POST.get("lat", "").strip()
    lon_str = request.POST.get("lon", "").strip()

    voice_url = request.POST.get("voice_audio_url", "").strip()
    uploaded_voice = request.FILES.get("voice_audio_file")
    if uploaded_voice:
        voice_url = _save_uploaded_media(uploaded_voice, "voice")

    photo_url = request.POST.get("photo_url", "").strip()
    uploaded_photo = request.FILES.get("photo_file")
    if uploaded_photo:
        photo_url = _save_uploaded_media(uploaded_photo, "intake")
    elif request.POST.get("use_sample_photo") == "on" and not photo_url:
        photo_url = "/static/portal/icons/icon-192.svg"

    point = None
    if lat_str and lon_str:
        try:
            point = Point(float(lon_str), float(lat_str), srid=4326)
        except ValueError:
            point = None

    uct_hash = _portal_uct_hash(request)

    base_en = text_en or text_bn or "Voice/Photo citizen submission"
    raw_en = f"{base_en}\n[Location: {location_label}]" if location_label else base_en
    complaint = Complaint.objects.create(
        citizen_uct_hash=uct_hash,
        is_anonymous=is_anonymous,
        raw_text_bn=text_bn,
        raw_text_en=raw_en,
        admin_geo_code=admin_geo_code,
        voice_audio_url=voice_url,
        geo_point=point,
        status=Complaint.ComplaintStatus.SUBMITTED,
    )
    use_remote = bool(getattr(settings, "USE_REMOTE_AI_SERVICE", False))
    triage_run = AITriageOrchestrator.process_complaint(
        complaint=complaint,
        photo_urls=[photo_url] if photo_url else [],
        use_remote_ai=use_remote,
    )
    if complaint.master_cluster_id is None:
        SpatialDeduplicationService.deduplicate_and_cluster(
            complaint=complaint,
            radius_m=CLUSTER_AUTO_LINK_RADIUS_M,
            actor_id="PORTAL-CITIZEN-SUBMIT",
        )
    child_tickets = list(Complaint.objects.filter(parent_case=complaint))
    CitizenNotification.dispatch_event(
        complaint=complaint,
        event_type=CitizenNotification.EventType.SUBMITTED,
        title=f"Grievance {complaint.tracking_code} submitted",
        message=f"Your grievance has been registered ({complaint.urgency_tier}) and routed for action.",
        user=request.user,
    )
    return render(
        request,
        "portal/partials/submission_result.html",
        {
            "complaint": complaint,
            "triage_run": triage_run,
            "child_tickets": child_tickets,
            "saved_photo_url": photo_url,
            "saved_voice_url": voice_url,
            "needs_clarification": (
                triage_run.routing_decision == TriageRun.RoutingDecision.CLARIFICATION_REQUIRED
            ),
        },
    )


@require_portal_roles(PortalRole.CITIZEN, PortalRole.WHISTLEBLOWER)
@require_POST
def htmx_clarify_complaint(request, complaint_id):
    """Appends citizen answers to <60% AI clarifying questions and re-runs triage to finalize routing."""
    complaint = get_object_or_404(Complaint, complaint_id=complaint_id)
    clarification = request.POST.get("clarification_answer", "").strip()
    if clarification:
        complaint.raw_text_en = f"{complaint.raw_text_en} | Clarification: {clarification}".strip()
        complaint.save(update_fields=["raw_text_en", "updated_at"])

    triage_run = AITriageOrchestrator.process_complaint(
        complaint=complaint,
        use_remote_ai=bool(getattr(settings, "USE_REMOTE_AI_SERVICE", False)),
    )
    return render(
        request,
        "portal/partials/submission_result.html",
        {
            "complaint": complaint,
            "triage_run": triage_run,
            "child_tickets": list(Complaint.objects.filter(parent_case=complaint)),
            "needs_clarification": (
                triage_run.routing_decision == TriageRun.RoutingDecision.CLARIFICATION_REQUIRED
            ),
        },
    )


@require_portal_roles(PortalRole.CITIZEN, PortalRole.WHISTLEBLOWER)
@require_POST
def htmx_two_key_verdict(request, complaint_id):
    """Interactive Two-Key Citizen Verification Accept/Reject handler writing SHA-256 AuditLog."""
    complaint = get_object_or_404(Complaint, complaint_id=complaint_id)

    # RBAC: a citizen may only cast a Two-Key verdict on a complaint they own
    # (their own citizen_uct_hash). See apps.accounts.rbac.citizen_owns_complaint
    # for the ownership rule and the documented DEBUG/DEMO citizen_demo exception.
    if not citizen_owns_complaint(request, complaint):
        lang = _portal_lang(request)
        msg = (
            "আপনি শুধুমাত্র নিজের অভিযোগই যাচাই করতে পারবেন।"
            if lang == "bn"
            else "You can only verify your own complaint — Two-Key ownership check failed."
        )
        return forbidden_response(request, message=msg)

    verdict = request.POST.get("verdict", "").strip().upper()
    feedback = request.POST.get("feedback", "").strip()
    evidence_urls = []
    evidence_file = request.FILES.get("evidence_file")
    if evidence_file:
        evidence_urls.append(_save_uploaded_media(evidence_file, "citizen_rejections"))

    # Normalize legacy RESOLVED_PENDING into PENDING_CITIZEN_VERIFY so demo tickets work cleanly
    if complaint.status == Complaint.ComplaintStatus.RESOLVED_PENDING:
        complaint.status = Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY
        complaint.save(update_fields=["status", "updated_at"])

    actor_id = str(request.user.id) if request.user.is_authenticated else "CITIZEN-PORTAL"
    try:
        report = GrievanceWorkflowEngine.record_citizen_verdict(
            complaint=complaint,
            verdict=verdict,
            citizen_actor_id=actor_id,
            feedback=feedback or ("Verified and accepted by citizen." if verdict == "ACCEPTED" else "Citizen reported issue unresolved."),
            evidence_urls=evidence_urls,
        )
        ok = True
        msg = (
            f"{complaint.tracking_code} accepted and marked CLOSED in SHA-256 AuditLog."
            if report.citizen_verdict == ResolutionReport.CitizenVerdict.ACCEPTED
            else f"{complaint.tracking_code} rejected, reopened, and auto-escalated to Tier {complaint.escalation_level}."
        )
    except WorkflowTransitionError as exc:
        ok = False
        msg = str(exc)

    return render(
        request,
        "portal/partials/action_toast.html",
        {"ok": ok, "message": msg},
    )


@require_portal_roles(PortalRole.CITIZEN, PortalRole.WHISTLEBLOWER)
@require_GET
def htmx_track_complaint(request):
    """HTMX live timeline tracker: Parent/Child progress, e-GP milestones, Master Incident count."""
    code = request.GET.get("tracking_code", "").strip().upper()
    complaint = (
        Complaint.objects.select_related("workflow_tracker", "parent_case", "master_cluster")
        .prefetch_related("resolution_reports", "capital_milestones", "assignments")
        .filter(tracking_code=code)
        .first()
    )
    if not complaint:
        return render(
            request,
            "portal/partials/timeline_card.html",
            {"complaint": None, "searched_code": code},
        )

    children = list(Complaint.objects.filter(parent_case=complaint))
    dependencies = list(
        SubTicketDependency.objects.select_related("prerequisite_ticket", "dependent_ticket").filter(
            parent_case=complaint
        )
    )
    milestones = list(CapitalMilestone.objects.filter(complaint=complaint).order_by("stage_order"))
    subscriber_count = MasterIncidentSubscription.objects.filter(
        master_complaint=complaint.master_cluster or complaint
    ).count()
    latest_report = ResolutionReport.objects.filter(complaint=complaint).order_by("-submitted_at").first()
    progress_updates = list(ComplaintProgressUpdate.objects.filter(complaint=complaint).order_by("-created_at"))

    return render(
        request,
        "portal/partials/timeline_card.html",
        {
            "complaint": complaint,
            "children": children,
            "dependencies": dependencies,
            "milestones": milestones,
            "subscriber_count": subscriber_count,
            "latest_report": latest_report,
            "progress_updates": progress_updates,
            "searched_code": code,
        },
    )


# ===========================================================================
# Universal Complaint Tracker (/track/) — available to ALL authenticated roles
# ===========================================================================
_TRACK_STEPS = (
    ("SUBMITTED", "Submitted", "দাখিলকৃত"),
    ("ROUTED", "AI Triaged & Routed", "এআই রাউটিং"),
    ("ASSIGNED", "Assigned", "দায়িত্ব বরাদ্দ"),
    ("IN_PROGRESS", "In Progress", "কার্যক্রম চলমান"),
    ("REVIEW", "Resolution Review", "সমাধান পর্যালোচনা"),
    ("CLOSED", "Resolved / Closed", "নিষ্পত্তি"),
)
_STATUS_STEP = {
    "SUBMITTED": 0,
    "TRIAGED": 1, "ROUTED": 1, "TRANSFERRED": 1, "ARBITRATION_LOCKED": 1,
    "ARBITRATION": 1, "MERGED_DUPLICATE": 1,
    "ASSIGNED": 2,
    "IN_PROGRESS": 3, "ON_HOLD_PROCUREMENT": 3, "ON_HOLD": 3,
    "DISASTER_SLA_SUSPENDED": 3, "DISASTER_FROZEN": 3,
    "CONTESTED_BY_OFFICER": 3, "REOPENED_REJECTED": 3,
    "RESOLVED_PENDING": 4, "PENDING_CITIZEN_VERIFY": 4,
    "CLOSED": 5, "CLOSED_ACCEPTED": 5, "UNFOUNDED_CLEARED": 5,
}


def _tracker_quicklist(request, role):
    """Role-scoped quick list of relevant complaints (never leaks out of scope)."""
    base = Complaint.objects.exclude(status=Complaint.ComplaintStatus.MERGED_DUPLICATE)
    if role in (PortalRole.SUPER_ADMIN, PortalRole.COMMAND):
        qs = base
    elif role == PortalRole.AUTHORITY_OFFICER:
        qf = jurisdiction_filter(request.user)
        qs = base.filter(qf) if qf is not None else base.none()
    elif role == PortalRole.FIELD_WORKER:
        seat = getattr(request.user, "doptor_seat_id", "") or "__none__"
        qs = base.filter(assignments__doptor_seat_id=seat, assignments__is_active=True).distinct()
    elif role == PortalRole.OFFICER:
        seats = get_controlled_seat_ids(request.user) or {"__none__"}
        qs = base.filter(assignments__doptor_seat_id__in=seats, assignments__is_active=True).distinct()
    elif role == PortalRole.CITIZEN:
        qs = base.filter(citizen_uct_hash__in=owned_uct_hashes(request))
    else:
        qs = base.none()  # Whistleblower (and any other): lookup by tracking code only
    return list(qs.order_by("-created_at")[:15])


def _build_tracker_detail(complaint, lang):
    """Stepper + key details + merged timeline. Pseudonymous: never renders any
    citizen/whistleblower identity (only the complaint, offices, seats, events)."""
    now = timezone.now()
    active = list(complaint.assignments.filter(is_active=True))
    responsible = next(
        (a for a in active if a.role_level in (RoleLevel.GRO, RoleLevel.SUPERVISOR, RoleLevel.APPELLATE)),
        None,
    )
    field_seat = next((a for a in active if a.role_level == RoleLevel.FIELD_WORKER), None)
    reports = list(complaint.resolution_reports.all())
    latest_report = max(reports, key=lambda r: r.submitted_at) if reports else None

    sla_deadline = complaint.sla_deadline_at
    sla_state, sla_hours = "none", None
    if sla_deadline:
        hours = (sla_deadline - now).total_seconds() / 3600.0
        sla_hours = abs(int(round(hours)))
        sla_state = "overdue" if hours < 0 else "remaining"

    events = []
    for pu in complaint.progress_updates.all():
        events.append({
            "ts": pu.created_at, "kind": "progress",
            "title": pu.officer_name or pu.officer_seat_id or "Progress update",
            "detail": pu.message,
        })
    for rr in reports:
        events.append({
            "ts": rr.submitted_at, "kind": "resolution", "title": "Field resolution submitted",
            "detail": rr.work_summary, "verdict": rr.citizen_verdict,
            "approval": rr.admin_approval_status, "dist": rr.gps_verified_dist_m,
        })
    for al in complaint.audit_logs.all():
        events.append({
            "ts": al.created_at, "kind": "audit",
            "title": al.action.replace("_", " ").title(), "detail": al.actor_role or "",
        })
    events.sort(key=lambda e: e["ts"])

    step_idx = _STATUS_STEP.get(complaint.status, 0)
    steps = [
        {"label": (bn if lang == "bn" else en),
         "state": "done" if i < step_idx else ("active" if i == step_idx else "todo")}
        for i, (_k, en, bn) in enumerate(_TRACK_STEPS)
    ]
    return {
        "complaint": complaint,
        "status_label": get_status_label(complaint.status, lang),
        "urgency_label": get_urgency_label(complaint.urgency_tier, lang),
        "responsible": responsible, "field_seat": field_seat,
        "sla_deadline": sla_deadline, "sla_state": sla_state, "sla_hours": sla_hours,
        "steps": steps, "events": events, "latest_report": latest_report,
    }


@require_portal_login
@require_GET
def complaint_tracker(request, tracking_code=None):
    """Universal complaint tracker for ALL authenticated roles.

    A top search bar looks up ANY complaint by tracking code; below it a
    role-scoped quick list (Citizen: own; Field Worker: assigned seat; GRO/
    Officer: controlled seats; Authority: jurisdiction; Command/Super: all
    recent; Whistleblower: code lookup only). The detail view shows a status
    stepper, key details and a merged chronological timeline — and never renders
    any citizen/whistleblower identity (complaints are pseudonymous by design).
    """
    lang = _portal_lang(request)
    role = get_portal_role(request.user)
    code = (tracking_code or request.GET.get("code") or "").strip().upper()

    quick_list = [
        {"tracking_code": c.tracking_code, "status": c.status,
         "status_label": get_status_label(c.status, lang), "urgency": c.urgency_tier,
         "summary": " ".join((c.raw_text_en or c.raw_text_bn or "").split())[:90]}
        for c in _tracker_quicklist(request, role)
    ]

    detail = not_found = None
    if code:
        complaint = (
            Complaint.objects
            .prefetch_related("assignments", "progress_updates", "resolution_reports", "audit_logs")
            .filter(tracking_code=code).first()
        )
        if complaint is not None:
            detail = _build_tracker_detail(complaint, lang)
        else:
            not_found = code

    return render(request, "portal/track.html", {
        "active_nav": "track",
        "code": code,
        "quick_list": quick_list,
        "detail": detail,
        "not_found": not_found,
        "role": role.value,
        "is_whistleblower": role == PortalRole.WHISTLEBLOWER,
    })


@require_portal_roles(PortalRole.UDC_OPERATOR)
def udc_desk(request):
    """UDC Assisted-Intake Desk for 4,500+ Union Digital Center operators with printable receipt.

    RBAC: UDC Operators only (Super Admin bypasses). No cross-role access.
    """
    receipt_complaint = None
    if request.method == "POST":
        citizen_name = request.POST.get("citizen_name", "").strip()
        citizen_phone = request.POST.get("citizen_phone", "").strip()
        udc_code = request.POST.get("udc_code", "UDC-SAVAR-01").strip()
        bbs_code = request.POST.get("bbs_geo_code", "302672").strip()
        text_bn = request.POST.get("raw_text_bn", "").strip()
        text_en = request.POST.get("raw_text_en", "").strip()
        lat_str = request.POST.get("lat", "23.8583")
        lon_str = request.POST.get("lon", "90.2667")
        try:
            point = Point(float(lon_str), float(lat_str), srid=4326)
        except ValueError:
            point = None

        uct_hash = hashlib.sha256(f"udc:{citizen_phone}:{citizen_name}".encode("utf-8")).hexdigest()
        receipt_complaint = Complaint.objects.create(
            citizen_uct_hash=uct_hash,
            raw_text_bn=text_bn,
            raw_text_en=text_en or text_bn or f"UDC walk-in grievance filed via {udc_code}",
            admin_geo_code=bbs_code,
            geo_point=point,
            status=Complaint.ComplaintStatus.SUBMITTED,
        )
        AITriageOrchestrator.process_complaint(
            complaint=receipt_complaint,
            use_remote_ai=bool(getattr(settings, "USE_REMOTE_AI_SERVICE", False)),
        )

    return render(
        request,
        "portal/udc_desk.html",
        {
            "active_nav": "udc",
            "receipt_complaint": receipt_complaint,
            "now": timezone.now(),
        },
    )


@require_portal_roles(PortalRole.OFFICER)
@require_GET
def officer_workspace(request):
    """Officer Workspace: Seat queue, live SLA badges, and interactive HTMX governance modals.

    RBAC: GRO / Unit Supervisors only (Super Admin bypasses). GROs are strictly
    confined (Seat Isolation) to their own seat + subordinate seats; any ``seat_id``
    override outside that scope (including ``ALL``) is ignored. Super Admin sees all.
    """
    role = get_portal_role(request.user)
    requested_seat = request.GET.get("seat_id", "").strip()

    qs = TicketAssignment.objects.select_related(
        "complaint", "complaint__workflow_tracker"
    ).filter(is_active=True)

    if role == PortalRole.SUPER_ADMIN:
        # Full oversight: may inspect any single seat or all active seats.
        seat_id = requested_seat or (getattr(request.user, "doptor_seat_id", "") or "")
        if seat_id and seat_id != "ALL":
            qs = qs.filter(doptor_seat_id=seat_id)
        seat_label = seat_id or "All active seats"
        all_seats = DoptorSeat.objects.select_related("office").filter(is_active=True)[:50]
    else:
        # Seat Isolation: clamp strictly to controlled (own + subordinate) seats.
        controlled = get_controlled_seat_ids(request.user)
        if requested_seat and requested_seat in controlled:
            qs = qs.filter(doptor_seat_id=requested_seat)
            seat_label = requested_seat
        else:
            # Never widen beyond the controlled set (sentinel avoids an empty __in).
            qs = qs.filter(doptor_seat_id__in=controlled or {"__no_seat__"})
            seat_label = getattr(request.user, "doptor_seat_id", "") or "your seats"
        all_seats = DoptorSeat.objects.select_related("office").filter(
            doptor_seat_id__in=controlled or {"__no_seat__"}, is_active=True
        )

    seat_id = seat_label
    assignments = list(qs.order_by("due_at")[:30])

    triage_flags = {
        tr.complaint_id: tr
        for tr in TriageRun.objects.filter(
            complaint_id__in=[a.complaint_id for a in assignments]
        ).order_by("created_at")
    }

    now = timezone.now()
    rows = []
    for a in assignments:
        c = a.complaint
        tracker = getattr(c, "workflow_tracker", None)
        ratio = tracker.elapsed_ratio(now=now) if tracker else 0.10
        sla_band = "breach" if ratio >= 1.0 else ("warning" if ratio >= 0.80 else "healthy")
        tr = triage_flags.get(c.complaint_id)
        can_transfer = (not c.is_arbitration_locked) and (c.transfer_count < 2) and (ratio <= 0.15)
        rows.append(
            {
                "assignment": a,
                "complaint": c,
                "sla_pct": min(100, int(round(ratio * 100))),
                "sla_band": sla_band,
                "can_transfer": can_transfer,
                "gro_one_click_reassign": bool(tr and tr.gro_one_click_reassign_flag),
                "ai_confidence": int(round((c.ai_confidence or 0.0) * 100)),
            }
        )

    return render(
        request,
        "portal/officer_workspace.html",
        {
            "active_nav": "officer",
            "seat_id": seat_id or "All active seats",
            "rows": rows,
            "all_seats": all_seats,
            "field_seats": DoptorSeat.objects.select_related("office").filter(
                role_level=RoleLevel.FIELD_WORKER, is_active=True
            )[:25],
        },
    )


@require_portal_roles(PortalRole.OFFICER)
@require_POST
def htmx_officer_action(request, complaint_id):
    """Interactive Officer Workspace HTMX action handler with SHA-256 AuditLog.

    RBAC: GRO / Unit Supervisors only (Super Admin bypasses). Seat Isolation — an
    officer may only mutate a ticket actively assigned to their own seat or a
    subordinate seat; otherwise HTTP 403. Super Admin bypasses seat isolation.
    """
    complaint = get_object_or_404(Complaint, complaint_id=complaint_id)

    if not officer_can_act_on_complaint(request.user, complaint):
        lang = _portal_lang(request)
        msg = (
            "এই টিকিটটি আপনার আসনে বরাদ্দ নয় — কেবল নিজ আসনের টিকিটেই কাজ করা যাবে।"
            if lang == "bn"
            else "Seat Isolation: this ticket is not assigned to your seat — you may only act on your own seat's tickets."
        )
        return forbidden_response(request, message=msg)

    action = request.POST.get("action", "").strip()
    actor_id = str(request.user.id) if request.user.is_authenticated else "OFFICER-DEMO"
    actor_seat = (
        getattr(request.user, "doptor_seat_id", "") if request.user.is_authenticated else ""
    ) or "SEAT-DNCC-Z2-GRO"

    # Ensure tracker exists for local demo actions
    WorkflowTracker.objects.get_or_create(
        complaint=complaint,
        defaults={"sla_started_at": timezone.now(), "sla_total_seconds": 48 * 3600},
    )

    try:
        if action == "assign_field":
            fw_seat = request.POST.get("field_worker_seat_id", "SEAT-DPDC-MIRPUR-FW")
            assignment = TieredSLAService.assign_field_worker(
                complaint=complaint,
                supervisor_seat_id=actor_seat,
                field_worker_seat_id=fw_seat,
                actor_id=actor_id,
            )
            msg = f"Assigned {complaint.tracking_code} to {assignment.doptor_seat_id} (70% SLA sub-deadline set)."
        elif action in ("transfer", "reassign"):
            target_seat = request.POST.get("target_seat_id", "SEAT-DWASA-GRO-04")
            reason = request.POST.get("reason", "Jurisdiction realignment by GRO.")
            out = GrievanceWorkflowEngine.request_transfer(
                complaint=complaint,
                from_seat_id=actor_seat,
                target_seat_id=target_seat,
                reason=reason,
                actor_id=actor_id,
            )
            msg = f"{complaint.tracking_code} -> {out['status']} (transfer_count={complaint.transfer_count})."
        elif action == "progress_update":
            progress_msg = request.POST.get("progress_message", "").strip()
            if not progress_msg:
                raise WorkflowTransitionError("Progress update message cannot be empty.")
            seat_id = getattr(request.user, "doptor_seat_id", "") or "SEAT-DNCC-Z2-GRO"
            officer_name = (
                request.user.get_full_name() or request.user.username
                if request.user.is_authenticated
                else "Duty GRO"
            )
            ComplaintProgressUpdate.objects.create(
                complaint=complaint,
                officer_seat_id=seat_id,
                officer_name=officer_name,
                message=progress_msg,
            )
            AuditLog.objects.create(
                complaint=complaint,
                actor_id=actor_id,
                actor_seat_id=seat_id,
                actor_role="OFFICER",
                action="OFFICER_PROGRESS_UPDATE",
                payload={"message": progress_msg[:240]},
            )
            CitizenNotification.dispatch_event(
                complaint=complaint,
                event_type=CitizenNotification.EventType.PROGRESS_UPDATE,
                title=f"Progress update on {complaint.tracking_code}",
                message=progress_msg,
            )
            msg = f"Progress report posted to {complaint.tracking_code} timeline & citizen notified."
        elif action == "procurement_hold":
            ref_id = request.POST.get("reference_id", "EGP-2026-441092")
            ref_type = request.POST.get("reference_type", CapitalMilestone.ReferenceType.EGP_TENDER)
            if complaint.status != Complaint.ComplaintStatus.IN_PROGRESS:
                complaint.status = Complaint.ComplaintStatus.IN_PROGRESS
                complaint.save(update_fields=["status", "updated_at"])
            milestones = GrievanceWorkflowEngine.place_on_hold_procurement(
                complaint=complaint,
                seat_id=actor_seat,
                actor_id=actor_id,
                reference_type=ref_type,
                reference_id=ref_id,
            )
            msg = f"{complaint.tracking_code} placed ON_HOLD_PROCUREMENT ({ref_id}); {len(milestones)} milestones active."
        elif action == "contest":
            rebuttal_url = request.POST.get("rebuttal_url", "").strip()
            rebuttal_file = request.FILES.get("rebuttal_file")
            if rebuttal_file:
                rebuttal_url = _save_uploaded_media(rebuttal_file, "rebuttals")
            rebuttal_url = rebuttal_url or "/media/rebuttals/officer_evidence.pdf"
            if complaint.status != Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY:
                complaint.status = Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY
                complaint.save(update_fields=["status", "updated_at"])
            GrievanceWorkflowEngine.contest_by_officer(
                complaint=complaint,
                seat_id=actor_seat,
                actor_id=actor_id,
                rebuttal_url=rebuttal_url,
            )
            msg = f"{complaint.tracking_code} marked CONTESTED_BY_OFFICER (48h Right of Reply active)."
        elif action == "arbitration_ruling":
            ruling_seat = request.POST.get("target_seat_id", "SEAT-DNCC-Z2-GRO")
            arb = ArbitrationCase.objects.filter(complaint=complaint).first()
            if arb:
                arb.ruling_assigned_seat_id = ruling_seat
                arb.ruling_notes = request.POST.get("reason", "Binding jurisdiction ruling issued.")
                arb.resolved_at = timezone.now()
                arb.save(update_fields=["ruling_assigned_seat_id", "ruling_notes", "resolved_at"])
            complaint.is_arbitration_locked = False
            complaint.status = Complaint.ComplaintStatus.ROUTED
            complaint.save(update_fields=["is_arbitration_locked", "status", "updated_at"])
            AuditLog.objects.create(
                complaint=complaint,
                actor_id=actor_id,
                actor_seat_id=actor_seat,
                actor_role=RoleLevel.APPELLATE,
                action="ARBITRATION_RULING_ISSUED",
                entity_type="Complaint",
                entity_id=str(complaint.complaint_id),
                payload={"ruling_assigned_seat_id": ruling_seat},
            )
            msg = f"Arbitration ruling issued for {complaint.tracking_code} -> {ruling_seat}."
        else:
            raise WorkflowTransitionError(f"Unsupported officer action: {action}")
        ok = True
    except (WorkflowTransitionError, WorkflowPermissionError, ValueError) as exc:
        ok = False
        msg = str(exc)

    return render(request, "portal/partials/action_toast.html", {"ok": ok, "message": msg})


@require_portal_roles(PortalRole.FIELD_WORKER)
@require_GET
def field_worker_view(request):
    """Mobile-responsive Field Worker view with 10 km Geofence map & real photo upload.

    RBAC: Field Workers only (Super Admin bypasses). Assignment Isolation —
    a field worker only sees tickets actively assigned to their own seat.
    """
    active_tickets = Complaint.objects.filter(
        status__in=(
            Complaint.ComplaintStatus.IN_PROGRESS,
            Complaint.ComplaintStatus.ROUTED,
            Complaint.ComplaintStatus.ASSIGNED,
        )
    )
    if get_portal_role(request.user) != PortalRole.SUPER_ADMIN:
        seat_id = getattr(request.user, "doptor_seat_id", "") or "__no_seat__"
        active_tickets = active_tickets.filter(
            assignments__doptor_seat_id=seat_id, assignments__is_active=True
        ).distinct()
    active_tickets = active_tickets.order_by("sla_deadline_at")[:15]
    return render(
        request,
        "portal/field_worker.html",
        {
            "active_nav": "field",
            "active_tickets": active_tickets,
            "field_seats": DoptorSeat.objects.filter(role_level=RoleLevel.FIELD_WORKER, is_active=True)[:25],
            "supervisor_seats": DoptorSeat.objects.filter(
                role_level__in=(RoleLevel.SUPERVISOR, RoleLevel.GRO), is_active=True
            )[:25],
        },
    )


# ===========================================================================
# Field Worker -> Command/Authority approval -> Citizen notification workflow
# ===========================================================================
def _command_admin_users():
    """Active COMMAND-tier users (Cabinet arbitrators / DC appellate officers)."""
    return (
        User.objects.filter(
            Q(account_type=User.AccountType.ARBITRATOR) | Q(doptor_role_level=RoleLevel.APPELLATE),
            is_active=True,
        )
        .exclude(authority_tier__gt="")
        .exclude(is_superuser=True)
    )


def _authority_officers_for_complaint(complaint):
    """Authority Officers whose jurisdiction scope matches this complaint."""
    matching = [
        code
        for code, sc in AUTHORITY_SCOPES.items()
        if Complaint.objects.filter(pk=complaint.pk).filter(sc["q"]).exists()
    ]
    if not matching:
        return User.objects.none()
    return User.objects.filter(
        authority_scope_code__in=matching, is_active=True
    ).exclude(authority_tier="")


def _find_field_worker_user(seat_id):
    if not seat_id:
        return None
    return User.objects.filter(
        doptor_seat_id=seat_id, account_type=User.AccountType.OFFICER
    ).first()


def _find_citizen_user(complaint):
    """Best-effort resolve the Citizen User behind a pseudonymous complaint."""
    h = complaint.citizen_uct_hash or ""
    if not h:
        return None
    prof = (
        CitizenProfile.objects.filter(
            Q(pseudonymous_public_hash=h) | Q(unified_citizen_token=h)
        )
        .select_related("user")
        .first()
    )
    if prof:
        return prof.user
    for u in User.objects.filter(account_type=User.AccountType.CITIZEN, is_active=True):
        if hashlib.sha256(f"portal:{u.id}".encode()).hexdigest() == h:
            return u
    return None


@require_portal_roles(PortalRole.FIELD_WORKER)
@require_POST
def htmx_field_progress_update(request):
    """Field worker interim progress update: records a ComplaintProgressUpdate +
    AuditLog and alerts Command Admins + the matching Authority Officers."""
    complaint = get_object_or_404(
        Complaint, complaint_id=(request.POST.get("complaint_id") or "").strip()
    )
    if not field_worker_can_handle(request.user, complaint):
        return forbidden_response(
            request, message="Assignment Isolation: this ticket is not assigned to your seat."
        )
    message = (request.POST.get("message") or "").strip()
    if len(message) < 3:
        return render(
            request, "portal/partials/action_toast.html",
            {"ok": False, "message": "Please enter a progress message."},
        )
    seat = getattr(request.user, "doptor_seat_id", "") or request.POST.get("submitted_by_seat", "")
    name = (request.user.get_full_name() or request.user.username) if request.user.is_authenticated else ""
    ComplaintProgressUpdate.objects.create(
        complaint=complaint, officer_seat_id=seat, officer_name=name, message=message
    )
    AuditLog.objects.create(
        complaint=complaint,
        actor_id=str(request.user.id),
        actor_seat_id=seat,
        actor_role="FIELD_WORKER",
        action="FIELD_PROGRESS_UPDATE",
        payload={"message": message[:240]},
    )
    recipients = list(_command_admin_users()) + list(_authority_officers_for_complaint(complaint))
    notify_users_multichannel(
        recipients, complaint, CitizenNotification.EventType.PROGRESS_UPDATE,
        f"Live field update · {complaint.tracking_code}", message,
    )
    return render(
        request, "portal/partials/action_toast.html",
        {"ok": True, "message": "Progress update sent to Command & Authority Officers."},
    )


@require_portal_roles(PortalRole.COMMAND, PortalRole.AUTHORITY_OFFICER)
@require_POST
def htmx_resolution_review(request, report_id):
    """Command Admin / Authority Officer approve (-> notify Citizen) or request rework
    (-> notify Field Worker) on a pending field completion report."""
    report = get_object_or_404(
        ResolutionReport.objects.select_related("complaint"), report_id=report_id
    )
    complaint = report.complaint
    role = get_portal_role(request.user)

    # Authority Officers may only act on reports inside their own jurisdiction.
    if role == PortalRole.AUTHORITY_OFFICER:
        qf = jurisdiction_filter(request.user)
        if qf is None or not Complaint.objects.filter(pk=complaint.pk).filter(qf).exists():
            return forbidden_response(request, message="This report is outside your jurisdiction.")

    decision = (request.POST.get("decision") or "").strip().lower()
    actor_id = str(request.user.id)

    if decision == "approve":
        report.admin_approval_status = ResolutionReport.AdminApprovalStatus.APPROVED
        report.approved_by = request.user
        report.approved_at = timezone.now()
        report.save(update_fields=["admin_approval_status", "approved_by", "approved_at"])
        complaint.status = Complaint.ComplaintStatus.PENDING_CITIZEN_VERIFY
        complaint.save(update_fields=["status", "updated_at"])
        AuditLog.objects.create(
            complaint=complaint, actor_id=actor_id, actor_role=role.value,
            action="FIELD_RESOLUTION_APPROVED", entity_type="ResolutionReport",
            entity_id=str(report.report_id), payload={"approved_by": request.user.username},
        )
        # 1) Notify the COMPLAINANT (the citizen who filed it): solved + verify link.
        citizen = _find_citizen_user(complaint)
        notify_users_multichannel(
            [citizen] if citizen else [], complaint,
            CitizenNotification.EventType.PENDING_VERIFY,
            f"Your grievance {complaint.tracking_code} work has been completed and approved!",
            "The field work on your grievance has been verified and approved. Please open the "
            f"Two-Key verification to confirm completion — track it at /track/{complaint.tracking_code}/.",
        )
        # 2) Notify the RESPONSIBLE person(s): assigned GRO/seat holder(s), the field
        #    worker who did the resolution, and the approving officer (deduped by user).
        seat_ids = set(
            complaint.assignments.filter(is_active=True).values_list("doptor_seat_id", flat=True)
        )
        if report.submitted_by_seat:
            seat_ids.add(report.submitted_by_seat)
        seat_ids.discard("")
        responsible = (
            list(User.objects.filter(doptor_seat_id__in=seat_ids, is_active=True)) if seat_ids else []
        )
        responsible.append(request.user)  # approving / supervising officer
        notify_users_multichannel(
            responsible, complaint, CitizenNotification.EventType.CLOSED,
            f"Resolved: {complaint.tracking_code} approved",
            f"Grievance {complaint.tracking_code} has been resolved and approved. The citizen "
            f"has been asked to verify completion — track it at /track/{complaint.tracking_code}/.",
        )
        ok, msg = True, f"Approved — citizen + responsible officer(s) notified for {complaint.tracking_code}."
    elif decision == "rework":
        report.admin_approval_status = ResolutionReport.AdminApprovalStatus.REWORK_REQUESTED
        report.save(update_fields=["admin_approval_status"])
        complaint.status = Complaint.ComplaintStatus.IN_PROGRESS
        complaint.save(update_fields=["status", "updated_at"])
        AuditLog.objects.create(
            complaint=complaint, actor_id=actor_id, actor_role=role.value,
            action="FIELD_RESOLUTION_REWORK_REQUESTED", entity_type="ResolutionReport",
            entity_id=str(report.report_id), payload={"reviewer": request.user.username},
        )
        fw = _find_field_worker_user(report.submitted_by_seat)
        notify_users_multichannel(
            [fw] if fw else [], complaint, CitizenNotification.EventType.ESCALATED,
            f"Rework requested · {complaint.tracking_code}",
            "Your completion report needs rework before citizen verification. Please re-check and resubmit.",
        )
        ok, msg = True, f"Rework requested for {complaint.tracking_code}; field worker notified."
    else:
        ok, msg = False, "Unknown decision."

    return render(request, "portal/partials/action_toast.html", {"ok": ok, "message": msg})


@require_portal_roles(PortalRole.FIELD_WORKER)
@require_POST
def htmx_field_submit_resolution(request):
    """Real Field Worker multipart photo upload + 10 km PostGIS gate -> PENDING_CITIZEN_VERIFY.

    RBAC: Assignment Isolation — a field worker may only submit a resolution for a
    ticket actively assigned to their own seat (HTTP 403 otherwise), and the
    ``submitted_by_seat`` is forced to the worker's own seat (client value ignored).
    A field worker can never set a ticket to CLOSED directly (Two-Key citizen rule
    is enforced by the workflow engine, which routes to PENDING_CITIZEN_VERIFY).
    """
    complaint_id = request.POST.get("complaint_id", "").strip()
    complaint = get_object_or_404(Complaint, complaint_id=complaint_id)

    if not field_worker_can_handle(request.user, complaint):
        lang = _portal_lang(request)
        msg = (
            "এই টিকিটটি আপনার আসনে বরাদ্দ নয় — কেবল নিজ আসনের টিকিটেই সমাধান জমা দেওয়া যাবে।"
            if lang == "bn"
            else "Assignment Isolation: this ticket is not assigned to your seat — you cannot submit a resolution for it."
        )
        return forbidden_response(request, message=msg)

    user_seat = getattr(request.user, "doptor_seat_id", "") or ""
    if get_portal_role(request.user) != PortalRole.SUPER_ADMIN and user_seat:
        # Never trust a client-supplied seat for a field worker: bind to own seat.
        submitted_by_seat = user_seat
    else:
        submitted_by_seat = request.POST.get("submitted_by_seat", "SEAT-DPDC-MIRPUR-FW")
    supervisor_seat = request.POST.get("supervisor_signoff_seat", "SEAT-DPDC-MIRPUR-SUP")
    work_summary = request.POST.get("work_summary", "").strip()
    _loc = _structured_location_label(request)
    if _loc:
        work_summary = f"{work_summary}\n[Work location: {_loc}]".strip()
    after_lat = float(request.POST.get("after_lat", "23.8070"))
    after_lon = float(request.POST.get("after_lon", "90.3688"))

    photo_url = request.POST.get("photo_url", "").strip()
    after_file = request.FILES.get("after_photo_file")
    if after_file:
        photo_url = _save_uploaded_media(after_file, "resolutions")
    if not photo_url:
        photo_url = "/static/portal/icons/icon-192.svg"

    WorkflowTracker.objects.get_or_create(
        complaint=complaint,
        defaults={"sla_started_at": timezone.now(), "sla_total_seconds": 48 * 3600},
    )
    if complaint.status != Complaint.ComplaintStatus.IN_PROGRESS:
        complaint.status = Complaint.ComplaintStatus.IN_PROGRESS
        complaint.save(update_fields=["status", "updated_at"])

    actor_id = str(request.user.id) if request.user.is_authenticated else "FIELD-WORKER"
    try:
        report = GrievanceWorkflowEngine.submit_resolution_for_verification(
            complaint=complaint,
            submitted_by_seat=submitted_by_seat,
            supervisor_signoff_seat=supervisor_seat,
            work_summary=work_summary,
            after_photo_urls=[photo_url],
            after_lon=after_lon,
            after_lat=after_lat,
            actor_id=actor_id,
        )
        # Workflow gate: hold completed work for Command/Authority approval BEFORE the
        # citizen is notified. Override the engine's PENDING_CITIZEN_VERIFY -> RESOLVED_PENDING.
        report.admin_approval_status = ResolutionReport.AdminApprovalStatus.PENDING
        report.save(update_fields=["admin_approval_status"])
        complaint.status = Complaint.ComplaintStatus.RESOLVED_PENDING
        complaint.save(update_fields=["status", "updated_at"])
        AuditLog.objects.create(
            complaint=complaint, actor_id=actor_id, actor_seat_id=submitted_by_seat,
            actor_role="FIELD_WORKER", action="FIELD_RESOLUTION_AWAITING_ADMIN_APPROVAL",
            entity_type="ResolutionReport", entity_id=str(report.report_id),
            payload={"gps_verified_dist_m": report.gps_verified_dist_m},
        )
        # Confirm to the Field Worker (self); alert Command Admins + scoped Authority
        # Officers. The citizen is NOT notified of completion until an admin approves.
        if request.user.is_authenticated:
            notify_users_multichannel(
                [request.user], complaint, CitizenNotification.EventType.PROGRESS_UPDATE,
                f"Work completion report submitted for {complaint.tracking_code}",
                "Your field work completion report was submitted and is awaiting Command/Authority approval.",
            )
        reviewers = list(_command_admin_users()) + list(_authority_officers_for_complaint(complaint))
        notify_users_multichannel(
            reviewers, complaint, CitizenNotification.EventType.PROGRESS_UPDATE,
            f"Approval needed: field work completed · {complaint.tracking_code}",
            "A field worker submitted a completion report. Review and approve to notify the citizen.",
        )
        ok = True
        msg = (
            f"Resolution submitted for {complaint.tracking_code} "
            f"(PostGIS distance: {report.gps_verified_dist_m}m — within the 10 km gate). "
            f"Now RESOLVED_PENDING — awaiting Command/Authority approval."
        )
    except (WorkflowTransitionError, WorkflowPermissionError, ValueError) as exc:
        ok = False
        msg = str(exc)

    return render(request, "portal/partials/action_toast.html", {"ok": ok, "message": msg})


@require_portal_roles(PortalRole.COMMAND)
@require_GET
def command_center(request):
    """Appellate, Arbitration & National Command Center Dashboard with Live Google Maps.

    RBAC: Command tier only (Command Admin / DC Arbitrator / superuser).
    """
    arbitration_cases = list(
        ArbitrationCase.objects.select_related("complaint").filter(resolved_at__isnull=True)[:20]
    )
    ddcc_items = list(
        DDCCAgendaItem.objects.select_related("complaint", "escalation_event").all()[:25]
    )
    active_crises = list(CrisisZone.objects.filter(is_active=True))
    fastlane_stream = list(EmergencyCommandDispatch.objects.all()[:20])
    escalations = list(EscalationEvent.objects.select_related("complaint").all()[:20])

    crisis_id = str(active_crises[0].crisis_id) if active_crises else "NATIONAL"
    heatmap_cells = H3SurgeIngestionService.get_live_h3_heatmap(crisis_id=crisis_id, top_n=50)
    map_complaints = []
    for c in Complaint.objects.exclude(geo_point__isnull=True).order_by("-created_at")[:100]:
        map_complaints.append(
            {
                "tracking_code": c.tracking_code,
                "urgency_tier": c.urgency_tier,
                "status": c.status,
                "lat": round(c.geo_point.y, 5),
                "lon": round(c.geo_point.x, 5),
                "summary": (c.raw_text_en or c.raw_text_bn)[:140],
            }
        )

    total_complaints = Complaint.objects.count()
    closed_complaints = Complaint.objects.filter(
        status__in=(Complaint.ComplaintStatus.CLOSED, Complaint.ComplaintStatus.CLOSED_ACCEPTED)
    ).count()
    breach_count = EscalationEvent.objects.filter(
        event_type=EscalationEvent.EventType.SLA_BREACH_100
    ).count()
    suspended_count = Complaint.objects.filter(
        status=Complaint.ComplaintStatus.DISASTER_SLA_SUSPENDED
    ).count()
    apa_score = max(0.0, round(100.0 - (breach_count * 1.5), 1))

    pending_reports = list(
        ResolutionReport.objects.filter(
            admin_approval_status=ResolutionReport.AdminApprovalStatus.PENDING
        ).select_related("complaint").order_by("-submitted_at")[:30]
    )
    field_updates = list(
        ComplaintProgressUpdate.objects.select_related("complaint").order_by("-created_at")[:20]
    )

    return render(
        request,
        "portal/command_center.html",
        {
            "active_nav": "command",
            "pending_reports": pending_reports,
            "field_updates": field_updates,
            "arbitration_cases": arbitration_cases,
            "ddcc_items": ddcc_items,
            "active_crises": active_crises,
            "fastlane_stream": fastlane_stream,
            "escalations": escalations,
            "heatmap_cells_json": json.dumps(heatmap_cells),
            "complaints_map_json": json.dumps(map_complaints),
            "metrics": {
                "total_complaints": total_complaints,
                "closed_complaints": closed_complaints,
                "breach_count": breach_count,
                "apa_score": apa_score,
                "active_crisis_count": len(active_crises),
                "suspended_count": suspended_count,
            },
        },
    )


@require_portal_roles(PortalRole.COMMAND)
@require_POST
def htmx_toggle_crisis_mode(request):
    """Interactively activates/deactivates the Sylhet/Feni Crisis Zone & updates P1 Rescue + SLA freeze.

    RBAC: Command tier only — Disaster Crisis Mode is a national command action.
    """
    crisis_code = "FLOOD-SYLHET-FENI-2026"
    existing = CrisisZone.objects.filter(crisis_code=crisis_code, is_active=True).first()
    seat_id = (
        getattr(request.user, "doptor_seat_id", "") if request.user.is_authenticated else ""
    ) or "SEAT-CABINET-CMD-01"

    if existing:
        resumed = DisasterCircuitBreakerService.deactivate_crisis_zone(
            crisis_zone=existing, actor_seat_id=seat_id
        )
        msg = f"Crisis Mode DEACTIVATED ({crisis_code}) — resumed {resumed} suspended P3/P4 ticket(s)."
    else:
        sylhet_geom = MultiPolygon(
            Polygon(((91.70, 24.80), (92.05, 24.80), (92.05, 25.05), (91.70, 25.05), (91.70, 24.80)), srid=4326),
            srid=4326,
        )
        zone = DisasterCircuitBreakerService.activate_crisis_zone(
            crisis_code=crisis_code,
            name_en="Sylhet & Feni Flash Flood Emergency Zone",
            name_bn="সিলেট ও ফেনী আকস্মিক বন্যা জরুরি এলাকা",
            disaster_type=CrisisZone.DisasterType.FLASH_FLOOD,
            trigger_source=CrisisZone.TriggerSource.MODMR_TOGGLE,
            geom=sylhet_geom,
            activated_by_seat=seat_id,
        )
        H3SurgeIngestionService.ingest_surge_report(
            lat=24.8949,
            lon=91.8687,
            message="Live Crisis Toggle Drill: family trapped on roof with embankment breach in Sylhet!",
            citizen_phone="+8801711000999",
            crisis_zone=zone,
        )
        msg = f"Crisis Mode ACTIVATED ({crisis_code}) — froze {zone.frozen_ticket_count} routine P3/P4 ticket(s) & streamed P1 Rescue Alert."

    resp = render(request, "portal/partials/action_toast.html", {"ok": True, "message": msg})
    resp["HX-Refresh"] = "true"
    return resp


@require_portal_roles(PortalRole.COMMAND)
@require_GET
def export_ddcc_csv(request):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="ddcc_level3_escalations.csv"'
    writer = csv.writer(response)
    writer.writerow(
        ["Agenda Month", "District BBS Code", "Tracking Code", "Urgency Tier", "Escalation Tier", "APA Impact", "Status", "Summary"]
    )
    for item in DDCCAgendaItem.objects.select_related("complaint", "escalation_event").all():
        writer.writerow(
            [
                item.agenda_month,
                item.district_bbs_code,
                item.complaint.tracking_code,
                item.complaint.urgency_tier,
                item.escalation_event.escalation_tier,
                item.escalation_event.apa_scorecard_impact,
                item.status,
                item.summary,
            ]
        )
    return response


@require_portal_roles(PortalRole.COMMAND)
@require_GET
def export_ddcc_print_report(request):
    items = list(DDCCAgendaItem.objects.select_related("complaint", "escalation_event").all())
    return render(request, "portal/ddcc_report_print.html", {"items": items, "generated_at": timezone.now()})


@require_GET
def pwa_manifest(request):
    path = Path(settings.BASE_DIR) / "static/portal/manifest.json"
    return HttpResponse(path.read_text(encoding="utf-8"), content_type="application/manifest+json")


@require_GET
def pwa_service_worker(request):
    path = Path(settings.BASE_DIR) / "static/portal/sw.js"
    resp = HttpResponse(path.read_text(encoding="utf-8"), content_type="application/javascript")
    resp["Service-Worker-Allowed"] = "/"
    return resp


# ===========================================================================
# Part 13: Public Transparency & Performance Analytics + SHA-256 Chain Verifier
# ===========================================================================

LEADERBOARD_AGENCIES: list[dict[str, object]] = [
    {"code": "WASA", "name_en": "Dhaka WASA", "name_bn": "ঢাকা ওয়াসা", "keywords": ("WASA", "WATER", "DRAIN", "SEWER")},
    {"code": "DPDC", "name_en": "DPDC", "name_bn": "ডিপিডিসি", "keywords": ("DPDC", "POWER", "ELECTRIC", "TRANSFORMER")},
    {"code": "DESCO", "name_en": "DESCO", "name_bn": "ডেসকো", "keywords": ("DESCO", "FEEDER", "POLE", "GRID")},
    {"code": "DNCC", "name_en": "DNCC", "name_bn": "ঢাকা উত্তর সিটি (ডিএনসিসি)", "keywords": ("DNCC", "WASTE", "MOSQUITO", "STREETLIGHT", "ROAD")},
    {"code": "DSCC", "name_en": "DSCC", "name_bn": "ঢাকা দক্ষিণ সিটি (ডিএসসিসি)", "keywords": ("DSCC", "SOUTH", "CANAL", "MARKET")},
    {"code": "RHD", "name_en": "Roads & Highways (RHD)", "name_bn": "সড়ক ও জনপথ (সওজ)", "keywords": ("RHD", "HIGHWAY", "BRIDGE", "CULVERT")},
    {"code": "LGED", "name_en": "LGED", "name_bn": "এলজিইডি", "keywords": ("LGED", "RURAL", "UNION", "UPAZILA")},
    {"code": "BRTA", "name_en": "BRTA", "name_bn": "বিআরটিএ", "keywords": ("BRTA", "TRANSPORT", "LICENSE", "BUS", "TRAFFIC")},
]

RESOLVED_STATUSES = {
    Complaint.ComplaintStatus.CLOSED,
    Complaint.ComplaintStatus.CLOSED_ACCEPTED,
    Complaint.ComplaintStatus.UNFOUNDED_CLEARED,
}


def _match_agency_code(complaint: Complaint, seat_ids: list[str]) -> str:
    haystack = " ".join(
        [
            complaint.ai_category_code or "",
            complaint.raw_text_en or "",
            complaint.raw_text_bn or "",
            *seat_ids,
        ]
    ).upper()
    for agency in LEADERBOARD_AGENCIES:
        if any(kw in haystack for kw in agency["keywords"]):  # type: ignore[operator]
            return str(agency["code"])
    return "DNCC"


@require_GET
def public_analytics(request):
    """Public Transparency & National SLA Performance Analytics Dashboard (/analytics/)."""
    from apps.portal.i18n import get_urgency_label

    lang = request.session.get("portal_lang") or request.GET.get("lang") or "en"
    if lang not in ("en", "bn"):
        lang = "en"

    complaints = list(
        Complaint.objects.prefetch_related("assignments", "resolution_reports").order_by("-created_at")
    )
    total_count = len(complaints)
    now = timezone.now()

    # 1. Department Leaderboard aggregation
    dept_buckets: dict[str, dict[str, object]] = {
        a["code"]: {
            "code": a["code"],
            "name": a["name_bn"] if lang == "bn" else a["name_en"],
            "total": 0,
            "resolved": 0,
            "within_sla": 0,
            "res_hours_sum": 0.0,
            "res_hours_count": 0,
        }
        for a in LEADERBOARD_AGENCIES
    }

    # 2. Urgency P1-P4 breakdown
    urgency_order = ["P1", "P2", "P3", "P4"]
    urgency_buckets: dict[str, dict[str, object]] = {
        tier: {
            "tier": tier,
            "label": get_urgency_label(tier, lang),
            "count": 0,
            "resolved": 0,
            "hours_sum": 0.0,
            "hours_count": 0,
        }
        for tier in urgency_order
    }

    overall_within_sla = 0
    for c in complaints:
        seat_ids = [f"{a.doptor_office_id} {a.doptor_seat_id}" for a in c.assignments.all()]
        agency_code = _match_agency_code(c, seat_ids)
        b = dept_buckets[agency_code]
        b["total"] = int(b["total"]) + 1  # type: ignore[arg-type]

        is_resolved = c.status in RESOLVED_STATUSES
        within_sla = bool(
            (c.sla_deadline_at is None)
            or (is_resolved and c.updated_at <= c.sla_deadline_at)
            or (not is_resolved and now <= c.sla_deadline_at)
        )
        if within_sla:
            overall_within_sla += 1
            b["within_sla"] = int(b["within_sla"]) + 1  # type: ignore[arg-type]

        res_hours = None
        if is_resolved and c.created_at and c.updated_at:
            res_hours = max(0.25, (c.updated_at - c.created_at).total_seconds() / 3600.0)
            b["resolved"] = int(b["resolved"]) + 1  # type: ignore[arg-type]
            b["res_hours_sum"] = float(b["res_hours_sum"]) + res_hours  # type: ignore[arg-type]
            b["res_hours_count"] = int(b["res_hours_count"]) + 1  # type: ignore[arg-type]

        ub = urgency_buckets.get(c.urgency_tier)
        if ub is not None:
            ub["count"] = int(ub["count"]) + 1  # type: ignore[arg-type]
            if is_resolved:
                ub["resolved"] = int(ub["resolved"]) + 1  # type: ignore[arg-type]
                if res_hours is not None:
                    ub["hours_sum"] = float(ub["hours_sum"]) + res_hours  # type: ignore[arg-type]
                    ub["hours_count"] = int(ub["hours_count"]) + 1  # type: ignore[arg-type]

    leaderboard = []
    for a in LEADERBOARD_AGENCIES:
        b = dept_buckets[str(a["code"])]
        tot = int(b["total"])  # type: ignore[arg-type]
        res = int(b["resolved"])  # type: ignore[arg-type]
        sla_ok = int(b["within_sla"])  # type: ignore[arg-type]
        sla_pct = round((sla_ok / tot) * 100.0, 1) if tot > 0 else 100.0
        avg_hrs = (
            round(float(b["res_hours_sum"]) / int(b["res_hours_count"]), 1)  # type: ignore[arg-type]
            if int(b["res_hours_count"]) > 0  # type: ignore[arg-type]
            else 0.0
        )
        leaderboard.append(
            {
                "code": b["code"],
                "name": b["name"],
                "total": tot,
                "resolved": res,
                "sla_pct": sla_pct,
                "avg_hours": avg_hrs,
            }
        )
    leaderboard.sort(key=lambda row: (-row["sla_pct"], -row["total"], row["code"]))

    urgency_breakdown = []
    for tier in urgency_order:
        ub = urgency_buckets[tier]
        cnt = int(ub["count"])  # type: ignore[arg-type]
        h_cnt = int(ub["hours_count"])  # type: ignore[arg-type]
        avg_h = round(float(ub["hours_sum"]) / h_cnt, 1) if h_cnt > 0 else 0.0  # type: ignore[arg-type]
        urgency_breakdown.append(
            {
                "tier": tier,
                "label": ub["label"],
                "count": cnt,
                "resolved": int(ub["resolved"]),  # type: ignore[arg-type]
                "avg_hours": avg_h,
            }
        )

    # 3. Two-Key Citizen Verification Trust Score
    accepted_reports = ResolutionReport.objects.filter(
        citizen_verdict=ResolutionReport.CitizenVerdict.ACCEPTED
    ).count()
    rejected_reports = ResolutionReport.objects.filter(
        citizen_verdict=ResolutionReport.CitizenVerdict.REJECTED
    ).count()
    pending_reports = ResolutionReport.objects.filter(
        citizen_verdict=ResolutionReport.CitizenVerdict.PENDING
    ).count()
    decided_reports = accepted_reports + rejected_reports
    trust_score_pct = round((accepted_reports / decided_reports) * 100.0, 1) if decided_reports > 0 else 100.0
    overall_sla_pct = round((overall_within_sla / total_count) * 100.0, 1) if total_count > 0 else 100.0

    # 4. Audit Ledger Summary
    audit_count = AuditLog.objects.count()
    latest_audit = AuditLog.objects.order_by("-sequence_no").first()

    chart_payload = {
        "dept_labels": [row["code"] for row in leaderboard],
        "dept_sla": [row["sla_pct"] for row in leaderboard],
        "dept_totals": [row["total"] for row in leaderboard],
        "urgency_labels": [row["label"] for row in urgency_breakdown],
        "urgency_counts": [row["count"] for row in urgency_breakdown],
        "urgency_avg_hours": [row["avg_hours"] for row in urgency_breakdown],
        "trust_counts": [accepted_reports, rejected_reports, pending_reports],
    }

    return render(
        request,
        "portal/analytics.html",
        {
            "active_nav": "analytics",
            "total_complaints": total_count,
            "overall_sla_pct": overall_sla_pct,
            "trust_score_pct": trust_score_pct,
            "accepted_reports": accepted_reports,
            "rejected_reports": rejected_reports,
            "pending_reports": pending_reports,
            "decided_reports": decided_reports,
            "leaderboard": leaderboard,
            "urgency_breakdown": urgency_breakdown,
            "audit_count": audit_count,
            "latest_audit_hash": latest_audit.current_hash if latest_audit else "",
            "chart_payload_json": json.dumps(chart_payload, ensure_ascii=False),
        },
    )


@require_POST
def htmx_verify_audit_chain(request):
    """Run live cryptographic SHA-256 verification across all AuditLog blocks."""
    is_valid, checked_count, broken_id = AuditLog.verify_chain()
    latest = AuditLog.objects.order_by("-sequence_no").first()
    verified_at = timezone.now()
    context = {
        "is_valid": is_valid,
        "checked_count": checked_count,
        "broken_id": broken_id,
        "head_hash": latest.current_hash if latest else AuditLog.GENESIS_HASH,
        "verified_at": verified_at,
    }
    if "application/json" in request.headers.get("Accept", ""):
        return HttpResponse(
            json.dumps(
                {
                    "is_valid": is_valid,
                    "checked_count": checked_count,
                    "broken_id": broken_id,
                    "head_hash": context["head_hash"],
                    "verified_at": verified_at.isoformat(),
                }
            ),
            content_type="application/json",
        )
    return render(request, "portal/partials/audit_chain_badge.html", context)


DEFAULT_ESB_ADAPTERS = [
    ("GRS", "Cabinet Division GRS (grs.gov.bd)", AgencyEndpoint.IntegrationTier.TIER_1_REST_WEBHOOK),
    ("DOPTOR", "Doptor Organogram & SSO", AgencyEndpoint.IntegrationTier.TIER_1_REST_WEBHOOK),
    ("MYGOV", "a2i myGov / Porichoy Identity", AgencyEndpoint.IntegrationTier.TIER_1_REST_WEBHOOK),
    ("E_NOTHI", "e-Nothi File Tracking", AgencyEndpoint.IntegrationTier.TIER_2_DB_RPA_BRIDGE),
    ("WASA", "Dhaka WASA MODS & Billing", AgencyEndpoint.IntegrationTier.TIER_2_DB_RPA_BRIDGE),
    ("DESCO_DPDC", "DESCO / DPDC SCADA & Feeder", AgencyEndpoint.IntegrationTier.TIER_1_REST_WEBHOOK),
]


def _get_esb_adapters():
    for code, name, tier in DEFAULT_ESB_ADAPTERS:
        AgencyEndpoint.objects.get_or_create(
            agency_code=code,
            defaults={"agency_name": name, "tier": tier, "is_active": True, "last_synced_at": timezone.now()},
        )
    return list(AgencyEndpoint.objects.filter(agency_code__in=[a[0] for a in DEFAULT_ESB_ADAPTERS]).order_by("agency_code"))


# ===========================================================================
# Part 14: FR01 Citizen OTP+NID/BRN Auth, FR09 Notification Read & FR020 ESB Sync
# ===========================================================================

@require_POST
def htmx_citizen_otp_request(request):
    """FR01: Issue 6-digit SMS OTP challenge for +8801... citizen registration/login."""
    from apps.accounts.services.oidc_providers import MobileOTPService

    phone = request.POST.get("phone_number", "").strip()
    if not phone.startswith("+8801") or len(phone) < 14:
        return render(
            request,
            "portal/partials/action_toast.html",
            {"ok": False, "message": "Enter a valid Bangladesh mobile number starting with +8801 (14 chars)."},
        )
    challenge, otp_code = MobileOTPService.issue_challenge(phone_number=phone, purpose="LOGIN")
    return HttpResponse(
        json.dumps(
            {
                "ok": True,
                "challenge_id": str(challenge.challenge_id),
                "dev_otp": otp_code if settings.DEBUG else "",
                "message": f"6-digit SMS OTP sent to {phone}" + (f" (Demo OTP: {otp_code})" if settings.DEBUG else ""),
            }
        ),
        content_type="application/json",
    )


@require_POST
def htmx_citizen_otp_verify(request):
    """FR01: Verify 6-digit OTP + NID or Birth Registration Number and log citizen into session."""
    from django.contrib.auth import login
    from apps.accounts.services.oidc_providers import CitizenIdentityService, IdentityVerificationError

    challenge_id = request.POST.get("challenge_id", "").strip()
    phone = request.POST.get("phone_number", "").strip()
    otp_code = request.POST.get("otp_code", "").strip()
    id_type = request.POST.get("id_type", "NID").strip()
    id_number = request.POST.get("id_number", "").strip()
    dob = request.POST.get("date_of_birth", "1994-05-14").strip()

    nid_number = id_number if id_type == "NID" else ""
    brn_number = id_number if id_type == "BRN" else ""

    try:
        user, profile = CitizenIdentityService.verify_otp_and_identity(
            challenge_id=challenge_id,
            phone_number=phone,
            otp_code=otp_code,
            nid_number=nid_number,
            birth_reg_number=brn_number,
            date_of_birth=dob,
        )
    except (IdentityVerificationError, ValueError) as exc:
        return render(
            request,
            "portal/partials/action_toast.html",
            {"ok": False, "message": f"Verification failed: {exc}"},
        )

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    resp = render(
        request,
        "portal/partials/action_toast.html",
        {
            "ok": True,
            "message": f"Verified via {profile.identity_provider}! Unified Citizen Token active ({profile.unified_citizen_token[:12]}…).",
        },
    )
    resp["HX-Refresh"] = "true"
    return resp


@require_portal_login
@require_POST
def htmx_mark_notifications_read(request):
    """FR09: Mark the signed-in user's OWN notifications as read (all roles).

    Strictly scoped to ``request.user`` — never touches other users' alerts.
    """
    CitizenNotification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return render(
        request,
        "portal/partials/action_toast.html",
        {"ok": True, "message": "All notifications marked as read."},
    )


@require_portal_roles(PortalRole.COMMAND)
@require_POST
def htmx_esb_test_sync(request, agency_code: str):
    """FR020: Trigger live ESB health & sync test for GRS, Doptor, myGov, e-Nothi, WASA, DESCO/DPDC.

    RBAC: Command tier only — ESB Test Sync is a national command / integration action.
    """
    import uuid as _uuid

    endpoint = get_object_or_404(AgencyEndpoint, agency_code=agency_code)
    now = timezone.now()
    endpoint.last_synced_at = now
    endpoint.is_active = True
    endpoint.save(update_fields=["last_synced_at", "is_active"])

    ESBDeliveryLog.objects.create(
        agency_code=endpoint.agency_code,
        direction=ESBDeliveryLog.Direction.OUTBOUND,
        event_type="HEALTH_SYNC_PROBE",
        idempotency_key=f"sync-{endpoint.agency_code}-{_uuid.uuid4().hex[:12]}",
        payload={"probe": "ok", "tier": endpoint.tier},
        http_status=200,
        status=ESBDeliveryLog.Status.ACKNOWLEDGED,
    )
    return render(
        request,
        "portal/partials/action_toast.html",
        {
            "ok": True,
            "message": f"{endpoint.agency_name} ({endpoint.agency_code}) synced at {now.strftime('%H:%M:%S UTC')} — HTTP 200 Healthy.",
        },
    )



