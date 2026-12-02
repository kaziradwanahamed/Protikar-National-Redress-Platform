"""Multi-tier Bangladesh oversight authority.

Defines the 5 administrative tiers (Ministry, DC/District, Upazila, Union Parishad,
City Corporation) and each jurisdiction scope's STRICT complaint filter — the only
complaints an AUTHORITY_OFFICER with that scope may ever see.
"""

from __future__ import annotations

from django.db.models import Q

AUTHORITY_TIER_LABELS: dict[str, dict[str, str]] = {
    "MINISTRY": {"en": "Ministry / Division", "bn": "মন্ত্রণালয় / বিভাগ"},
    "DISTRICT_DC": {"en": "Deputy Commissioner (District)", "bn": "জেলা প্রশাসক"},
    "UPAZILA": {"en": "Upazila Administration", "bn": "উপজেলা প্রশাসন"},
    "UNION": {"en": "Union Parishad", "bn": "ইউনিয়ন পরিষদ"},
    "CITY_CORP": {"en": "City Corporation", "bn": "সিটি কর্পোরেশন"},
}

# scope_code -> jurisdiction definition. ``q`` strictly bounds the complaints an
# officer with this scope sees (Complaint fields: ai_category_code, admin_geo_code).
AUTHORITY_SCOPES: dict[str, dict] = {
    "MIN-POWER": {
        "tier": "MINISTRY",
        "en": "Power Division (MoPEMR)", "bn": "বিদ্যুৎ বিভাগ",
        "dash_en": "Power Division Dashboard", "dash_bn": "বিদ্যুৎ বিভাগ ড্যাশবোর্ড",
        "q": Q(ai_category_code__istartswith="POWER"),
    },
    "MIN-LGRD": {
        "tier": "MINISTRY",
        "en": "Local Government Division (MoLGRD&C)", "bn": "স্থানীয় সরকার বিভাগ",
        "dash_en": "LGRD Division Dashboard", "dash_bn": "স্থানীয় সরকার বিভাগ ড্যাশবোর্ড",
        "q": (
            Q(ai_category_code__istartswith="WATER")
            | Q(ai_category_code__istartswith="URBAN_INFRA")
            | Q(ai_category_code__istartswith="RURAL_ROAD")
        ),
    },
    "DC-DHAKA": {
        "tier": "DISTRICT_DC",
        "en": "Deputy Commissioner, Dhaka", "bn": "জেলা প্রশাসক, ঢাকা",
        "dash_en": "DC Dhaka Dashboard", "dash_bn": "জেলা প্রশাসক ঢাকা ড্যাশবোর্ড",
        "q": Q(admin_geo_code__startswith="3026"),
    },
    "UPZ-SAVAR": {
        "tier": "UPAZILA",
        "en": "Savar Upazila (UNO)", "bn": "সাভার উপজেলা",
        "dash_en": "Savar Upazila Dashboard", "dash_bn": "সাভার উপজেলা ড্যাশবোর্ড",
        "q": Q(admin_geo_code__startswith="302672"),
    },
    "UP-ASHULIA": {
        "tier": "UNION",
        "en": "Ashulia Union Parishad", "bn": "আশুলিয়া ইউনিয়ন পরিষদ",
        "dash_en": "Ashulia Union Dashboard", "dash_bn": "আশুলিয়া ইউনিয়ন ড্যাশবোর্ড",
        "q": Q(admin_geo_code__startswith="30267213"),
    },
    "CC-DNCC": {
        "tier": "CITY_CORP",
        "en": "Dhaka North City Corporation (DNCC)", "bn": "ঢাকা উত্তর সিটি কর্পোরেশন",
        "dash_en": "DNCC Dashboard", "dash_bn": "ডিএনসিসি ড্যাশবোর্ড",
        "q": (Q(ai_category_code__istartswith="URBAN_INFRA.ROAD") | Q(admin_geo_code__startswith="302648")),
    },
    "CC-DSCC": {
        "tier": "CITY_CORP",
        "en": "Dhaka South City Corporation (DSCC)", "bn": "ঢাকা দক্ষিণ সিটি কর্পোরেশন",
        "dash_en": "DSCC Dashboard", "dash_bn": "ডিএসসিসি ড্যাশবোর্ড",
        "q": (Q(ai_category_code__istartswith="URBAN_INFRA.DSCC") | Q(admin_geo_code__startswith="302654")),
    },
}

# Scopes offered in the /login/ Tier + Jurisdiction pickers.
REGISTRABLE_AUTHORITY_SCOPES: list[str] = [
    "MIN-POWER", "MIN-LGRD", "DC-DHAKA", "UPZ-SAVAR", "UP-ASHULIA", "CC-DNCC", "CC-DSCC",
]


def scope_for(code: str) -> dict | None:
    return AUTHORITY_SCOPES.get((code or "").strip())


def authority_label(user, lang: str = "en") -> str:
    sc = scope_for(getattr(user, "authority_scope_code", ""))
    if sc:
        return sc["bn"] if lang == "bn" else sc["en"]
    tier = AUTHORITY_TIER_LABELS.get(getattr(user, "authority_tier", ""))
    return (tier["bn"] if lang == "bn" else tier["en"]) if tier else "Authority Officer"


def authority_dashboard_label(user, lang: str = "en") -> str:
    sc = scope_for(getattr(user, "authority_scope_code", ""))
    if sc:
        return sc["dash_bn"] if lang == "bn" else sc["dash_en"]
    return "কর্তৃপক্ষ ড্যাশবোর্ড" if lang == "bn" else "Authority Dashboard"


def jurisdiction_filter(user) -> Q | None:
    """Q bounding complaints to this officer's jurisdiction (None => no scope set)."""
    sc = scope_for(getattr(user, "authority_scope_code", ""))
    return sc["q"] if sc else None
