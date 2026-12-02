"""Server-side Bangladesh geo + ministry lookups for the live AI routing suggestion.

Loads the cascading dataset (static/portal/data/bd_locations.json) and infers the
related Ministry and Local Authority (DC / Upazila / Union / City Corporation) from
a complaint's admin BBS code + AI-predicted agency/category.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path

from django.conf import settings


@functools.lru_cache(maxsize=1)
def _bd_geo() -> dict:
    path = Path(settings.BASE_DIR) / "static" / "portal" / "data" / "bd_locations.json"
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def district_by_code(code4: str):
    for div in _bd_geo()["divisions"]:
        for d in div["districts"]:
            if d["code"] == code4:
                return d
    return None


def upazila_by_code(code6: str):
    for div in _bd_geo()["divisions"]:
        for d in div["districts"]:
            for u in d["upazilas"]:
                if u["code"] == code6:
                    return u
    return None


def city_corps_for_district(code4: str) -> list[dict]:
    return [cc for cc in _bd_geo()["city_corporations"] if cc["district"] == code4]


_CC_AGENCY_MAP = {
    "DNCC": "CC-DNCC", "DSCC": "CC-DSCC", "CCC": "CC-CCC", "KCC": "CC-KCC",
    "RCC": "CC-RCC", "BCC": "CC-BCC", "SCC": "CC-SCC", "GCC": "CC-GCC",
    "NCC": "CC-NCC", "CUCC": "CC-CuCC", "MCC": "CC-MCC", "RANGCC": "CC-RangCC",
}


def city_corp_by_agency(agency_code: str):
    cc_code = _CC_AGENCY_MAP.get((agency_code or "").upper())
    if not cc_code:
        return None
    for cc in _bd_geo()["city_corporations"]:
        if cc["code"] == cc_code:
            return cc
    return None


MINISTRY_NAMES = {
    "MIN-POWER": ("Power Division (MoPEMR)", "বিদ্যুৎ বিভাগ"),
    "MIN-LGRD": ("Local Government Division (MoLGRD&C)", "স্থানীয় সরকার বিভাগ"),
    "MIN-RTHD": ("Road Transport & Highways Division", "সড়ক পরিবহন ও মহাসড়ক বিভাগ"),
    "MIN-HEALTH": ("Health Services Division (MoHFW)", "স্বাস্থ্য সেবা বিভাগ"),
    "MIN-LAND": ("Ministry of Land", "ভূমি মন্ত্রণালয়"),
    "MIN-HOME": ("Public Security Division (MoHA)", "জননিরাপত্তা বিভাগ"),
    "MIN-MODMR": ("Ministry of Disaster Management & Relief", "দুর্যোগ ব্যবস্থাপনা ও ত্রাণ মন্ত্রণালয়"),
    "MIN-WR": ("Ministry of Water Resources", "পানি সম্পদ মন্ত্রণালয়"),
}


def ministry_name(code: str, lang: str = "en") -> str:
    pair = MINISTRY_NAMES.get(code or "")
    if pair:
        return pair[1] if lang == "bn" else pair[0]
    return "মন্ত্রণালয় নির্ধারণাধীন" if lang == "bn" else "Ministry (to be determined)"


def _zone_city_corp(admin_geo_code: str, ccs: list[dict]):
    """Heuristic DNCC/DSCC split for Dhaka by BBS zone prefix; else first CC."""
    code = admin_geo_code or ""
    south = {"302654"}  # DPDC Motijheel / south zone
    for cc in ccs:
        if cc["code"] == "CC-DSCC" and any(code.startswith(z) for z in south):
            return cc
    for cc in ccs:
        if cc["code"] != "CC-DSCC":
            return cc
    return ccs[0]


def infer_jurisdiction(admin_geo_code: str = "", agency_code: str = "", category_code: str = "") -> dict:
    """Infer the related Local Authority. Returns {tier, en, bn}."""
    # 1. A specific City-Corporation agency (from the Modal service).
    cc = city_corp_by_agency(agency_code)
    if cc:
        return {"tier": "CITY_CORP", "en": cc["en"], "bn": cc["bn"]}

    code = (admin_geo_code or "").strip()
    cat = (category_code or "").upper()
    is_urban = cat.startswith("URBAN_INFRA") or (agency_code or "").upper() == "CITY_CORP"

    # 2. Generic city-corporation issue -> pick the CC of the admin district.
    if is_urban and len(code) >= 4:
        ccs = city_corps_for_district(code[:4])
        if ccs:
            pick = _zone_city_corp(code, ccs)
            return {"tier": "CITY_CORP", "en": pick["en"], "bn": pick["bn"]}

    # 3. Upazila (6-digit BBS).
    if len(code) >= 6:
        u = upazila_by_code(code[:6])
        if u:
            return {"tier": "UPAZILA", "en": f"{u['en']} (Upazila)", "bn": f"{u['bn']} উপজেলা"}

    # 4. District -> Deputy Commissioner.
    if len(code) >= 4:
        d = district_by_code(code[:4])
        if d:
            return {"tier": "DISTRICT_DC", "en": f"Deputy Commissioner, {d['en']}", "bn": f"জেলা প্রশাসক, {d['bn']}"}

    return {"tier": "", "en": "Local authority (confirm exact location)", "bn": "স্থানীয় কর্তৃপক্ষ (অবস্থান নিশ্চিত করুন)"}
