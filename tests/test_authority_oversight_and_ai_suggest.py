"""Multi-tier Authority oversight (/authority/) + live AI routing suggestion (/htmx/ai-suggest/)."""

from __future__ import annotations

import pytest
from django.test import Client, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.complaints.models import Complaint

pytestmark = pytest.mark.django_db

MB = "django.contrib.auth.backends.ModelBackend"
PW = "Demo@2026-AUTH"


def _client(user=None) -> Client:
    c = Client()
    if user is not None:
        c.force_login(user, backend=MB)
    return c


def _auth_user(username, tier, scope):
    return User.objects.create_user(
        username=username, password=PW, phone_number=f"+8801990{username[:5]}",
        email=f"{username}@gov.test", account_type=User.AccountType.OFFICER,
        authority_tier=tier, authority_scope_code=scope, is_active=True,
    )


def _complaint(tag, admin_geo_code="", category=""):
    return Complaint.objects.create(
        citizen_uct_hash=(tag * 64)[:64],
        raw_text_en=f"authority scope test complaint {tag}",
        admin_geo_code=admin_geo_code,
        ai_category_code=category,
        urgency_tier=Complaint.UrgencyTier.P2,
        status=Complaint.ComplaintStatus.ROUTED,
    )


@pytest.fixture
def authorities(db):
    return {
        "ministry": _auth_user("auth_ministry_power", "MINISTRY", "MIN-POWER"),
        "dc": _auth_user("auth_dc_dhaka", "DISTRICT_DC", "DC-DHAKA"),
        "upazila": _auth_user("auth_upazila_savar", "UPAZILA", "UPZ-SAVAR"),
        "union": _auth_user("auth_union_ashulia", "UNION", "UP-ASHULIA"),
        "citycorp": _auth_user("auth_cc_dncc", "CITY_CORP", "CC-DNCC"),
        "super": User.objects.create_superuser(username="auth_super", email="s@gov.test", password=PW),
    }


@pytest.fixture
def scoped_complaints(db):
    return {
        "power": _complaint("p", category="POWER.FEEDER_FAULT"),
        "dhaka": _complaint("d", admin_geo_code="30260000", category="LAND.MUTATION"),
        "savar": _complaint("s", admin_geo_code="30267200", category="LAND.MUTATION"),
        "ashulia": _complaint("a", admin_geo_code="30267213", category="LAND.MUTATION"),
        "dncc": _complaint("n", admin_geo_code="302648", category="URBAN_INFRA.ROAD_DRAINAGE_WASTE"),
        "ctg": _complaint("c", admin_geo_code="20150000", category="LAND.MUTATION"),
    }


# ---------------------------------------------------------------------------
# 1. Live AI routing suggestion: Ministry + Local Authority
# ---------------------------------------------------------------------------
@override_settings(USE_REMOTE_AI_SERVICE=False)
def test_ai_suggest_returns_ministry_and_local_authority(db):
    citizen = User.objects.create_user(
        username="c_ai_suggest", password=PW, account_type=User.AccountType.CITIZEN, is_active=True
    )
    resp = _client(citizen).post(
        reverse("portal:htmx-ai-suggest"),
        {
            "raw_text_en": "DESCO 11kV transformer fault with sparking live wire near Mirpur-10 circle",
            "raw_text_bn": "",
            "admin_geo_code": "302672",  # Savar Upazila (BBS)
            "lat": "23.80", "lon": "90.37",
        },
    )
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Power Division" in html, "AI suggestion must name the related Ministry"
    assert ("Savar" in html or "Upazila" in html or "Dhaka" in html), "must name the related Local Authority"


@override_settings(USE_REMOTE_AI_SERVICE=False)
def test_ai_suggest_handles_varied_text_without_500(db):
    citizen = User.objects.create_user(
        username="c_varied", password=PW, account_type=User.AccountType.CITIZEN, is_active=True
    )
    c = _client(citizen)
    samples = [
        "amar elakar school e upobritti pacche na education office",  # banglish education
        "স্কুলে উপবৃত্তি পাচ্ছে না শিক্ষা অফিস",                        # bangla education
        "local clinic health service problem no doctor available",     # health
        "WASA water pipe burst flooding the road",                     # water
        "DPDC transformer sparking and power outage",                  # power
        "broken road and large pothole near the market",               # road
        "x",                                                           # too short -> empty 200
    ]
    for text in samples:
        resp = c.post(
            reverse("portal:htmx-ai-suggest"),
            {"raw_text_en": text, "admin_geo_code": "3026"},
        )
        assert resp.status_code == 200, f"ai-suggest must not 500 on: {text!r}"


def test_citizen_portal_get_renders_ai_box_and_map(db):
    su = User.objects.create_superuser(username="c_portal_su", email="p@x.test", password=PW)
    html = _client(su).get("/").content.decode("utf-8")
    assert 'id="ai-suggestion-box"' in html, "visible AI suggestion box must be present"
    assert 'id="citizen-pin-map"' in html, "map container must be present"
    assert "checkAiRouting" in html and "Check AI Routing" in html, "manual Check AI Routing button must be present"
    assert "initFallbackLeaflet" in html, "Esri Leaflet fallback must be wired"


@override_settings(USE_REMOTE_AI_SERVICE=False)
def test_ai_suggest_requires_citizen_role(authorities):
    # A UDC operator (wrong role) is 403 on the citizen AI-suggest endpoint.
    udc = _auth_user("x_udc_not", "", "")  # not an authority (blank tier)
    udc.authority_tier = ""
    udc.account_type = User.AccountType.OFFICER
    udc.doptor_role_level = "FIELD_WORKER"
    udc.doptor_seat_id = "SEAT-UDC-X"
    udc.save()
    resp = _client(udc).post(reverse("portal:htmx-ai-suggest"), {"raw_text_en": "something broken here"})
    assert resp.status_code == 403


@override_settings(USE_REMOTE_AI_SERVICE=False)
def test_ai_suggest_bangla_hospital_bribe_returns_nonempty_card(db):
    """The exact Bangla grievance must return HTTP 200 and a NON-EMPTY routing card.

    The card renders even when the classifier/geo cannot firmly pin the text
    (generic defaults + a source badge) — it must never come back blank.
    """
    citizen = User.objects.create_user(
        username="c_ai_hospital", password=PW, account_type=User.AccountType.CITIZEN, is_active=True
    )
    bangla = (
        "সরকারি হাসপাতালে বিনামূল্যের ওষুধ বাইরে বিক্রি করা হচ্ছে এবং "
        "বেড পেতে কর্মচারীরা 7000 টাকা ঘুষ নিচ্ছেন"
    )
    resp = _client(citizen).post(
        reverse("portal:htmx-ai-suggest"),
        {"raw_text_bn": bangla, "raw_text_en": ""},
    )
    assert resp.status_code == 200
    html = resp.content.decode("utf-8").strip()
    assert html, "AI routing suggestion HTML must be non-empty"
    assert "AI routing suggestion" in html or "এআই রাউটিং পরামর্শ" in html
    assert ("Local Fallback" in html or "Modal AI" in html), "must show a source badge"
    assert ("Confidence" in html or "আস্থা" in html), "must show a confidence %"
    assert ("Priority" in html or "অগ্রাধিকার" in html), "must show priority/urgency"


# ---------------------------------------------------------------------------
# 2. The 5 authority roles reach /authority/ and see ONLY their scope
# ---------------------------------------------------------------------------
def test_all_five_authorities_and_super_reach_dashboard(authorities):
    for key in ("ministry", "dc", "upazila", "union", "citycorp", "super"):
        assert _client(authorities[key]).get("/authority/").status_code == 200, key


def test_each_authority_sees_only_its_own_scope(authorities, scoped_complaints):
    sc = scoped_complaints
    # (role, in-scope complaint it MUST see, out-of-scope complaint it must NOT see)
    cases = [
        ("ministry", sc["power"], sc["dncc"]),
        ("dc", sc["dhaka"], sc["ctg"]),
        ("upazila", sc["savar"], sc["dhaka"]),
        ("union", sc["ashulia"], sc["savar"]),
        ("citycorp", sc["dncc"], sc["power"]),
    ]
    for key, in_scope, out_scope in cases:
        html = _client(authorities[key]).get("/authority/").content.decode("utf-8")
        assert in_scope.tracking_code in html, f"{key} should see {in_scope.tracking_code}"
        assert out_scope.tracking_code not in html, f"{key} must NOT see {out_scope.tracking_code}"


def test_super_admin_sees_every_scope(authorities, scoped_complaints):
    html = _client(authorities["super"]).get("/authority/").content.decode("utf-8")
    for c in scoped_complaints.values():
        assert c.tracking_code in html, f"super admin should see {c.tracking_code}"


# ---------------------------------------------------------------------------
# 3. Strict cross-role isolation (both directions) + public analytics
# ---------------------------------------------------------------------------
OTHER_WORKSPACES = ["/", "/whistleblower/", "/udc/", "/officer/", "/officer/field/", "/command/"]


def test_authority_officer_403_on_all_other_workspaces(authorities):
    c = _client(authorities["citycorp"])
    for url in OTHER_WORKSPACES:
        assert c.get(url).status_code == 403, f"authority officer must be 403 on {url}"
    assert c.get("/analytics/").status_code == 200


def test_non_authority_roles_403_on_authority_but_analytics_ok(db):
    citizen = User.objects.create_user(
        username="x_citizen", password=PW, account_type=User.AccountType.CITIZEN, is_active=True
    )
    gro = User.objects.create_user(
        username="x_gro", password=PW, account_type=User.AccountType.OFFICER,
        doptor_seat_id="SEAT-X-GRO", doptor_role_level="GRO", is_active=True,
    )
    command = User.objects.create_user(
        username="x_cmd", password=PW, account_type=User.AccountType.ARBITRATOR,
        doptor_role_level="APPELLATE", is_active=True,
    )
    for u in (citizen, gro, command):
        c = _client(u)
        assert c.get("/authority/").status_code == 403, u.username
        assert c.get("/analytics/").status_code == 200, u.username


def test_guest_redirected_from_authority(db):
    resp = _client().get("/authority/")
    assert resp.status_code == 302 and resp["Location"].startswith("/login/")
