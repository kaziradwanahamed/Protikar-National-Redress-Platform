"""Bangladesh cascading Administrative Location Selector.

Verifies the complete geo dataset (8 divisions, 64 districts with BBS codes, 12
city corporations, valid JSON) and that the cascading picker is embedded in the
Citizen Portal (/) and Field Worker (/officer/field/) pages.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client

User = get_user_model()

DATA_FILE = Path(settings.BASE_DIR) / "static" / "portal" / "data" / "bd_locations.json"


def _load():
    with open(DATA_FILE, encoding="utf-8") as fh:
        return json.load(fh)  # raises on invalid JSON


def test_bd_locations_json_is_valid_and_complete():
    data = _load()
    assert len(data["divisions"]) == 8, "must contain all 8 divisions"
    districts = [d for div in data["divisions"] for d in div["districts"]]
    assert len(districts) == 64, "must contain all 64 districts (zilas)"
    assert len(data["city_corporations"]) == 12, "must contain all 12 city corporations"


def test_district_bbs_codes_are_unique_and_well_formed():
    data = _load()
    codes = [d["code"] for div in data["divisions"] for d in div["districts"]]
    assert len(set(codes)) == 64, "district BBS codes must be unique"
    for div in data["divisions"]:
        for d in div["districts"]:
            assert len(d["code"]) == 4 and d["code"][:2] == div["code"], d["code"]
            # Every centroid falls inside the Bangladesh bounding box.
            assert 20.5 <= d["lat"] <= 26.7 and 88.0 <= d["lon"] <= 92.75, d["en"]


def test_all_eight_divisions_present_by_name():
    names = {div["en"] for div in _load()["divisions"]}
    assert names == {
        "Barishal", "Chattogram", "Dhaka", "Khulna",
        "Mymensingh", "Rajshahi", "Rangpur", "Sylhet",
    }


def test_twelve_named_city_corporations_present_and_linked():
    data = _load()
    district_codes = {d["code"] for div in data["divisions"] for d in div["districts"]}
    cc_codes = {cc["code"] for cc in data["city_corporations"]}
    for expected in ("CC-DNCC", "CC-DSCC", "CC-CCC", "CC-KCC", "CC-RCC", "CC-BCC",
                     "CC-SCC", "CC-GCC", "CC-NCC", "CC-CuCC", "CC-MCC", "CC-RangCC"):
        assert expected in cc_codes, f"missing city corporation {expected}"
    for cc in data["city_corporations"]:
        assert cc["district"] in district_codes, f"{cc['code']} references unknown district"
        assert cc["wards"] >= 1


@pytest.fixture
def admin_client(db):
    client = Client()
    client.force_login(
        User.objects.create_superuser(
            username="t_geo_admin", email="geo@cabinet.gov.bd", password="Demo@2026-GEO"
        )
    )
    return client


def test_citizen_portal_embeds_location_picker(admin_client):
    html = admin_client.get("/").content.decode("utf-8")
    assert "bd_admin_geo.js" in html
    assert 'name="admin_geo_code"' in html
    assert "bdLocationPicker" in html


def test_field_worker_embeds_location_picker(admin_client):
    html = admin_client.get("/officer/field/").content.decode("utf-8")
    assert "bd_admin_geo.js" in html
    assert 'name="admin_geo_code"' in html
    assert "bdLocationPicker" in html
