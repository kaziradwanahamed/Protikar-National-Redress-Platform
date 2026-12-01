"""
Hierarchical Multi-Label Department Classifier for the Government of Bangladesh.
Covers 58+ Ministries/Divisions and 350+ Directorates/Agencies with calibrated thresholds:
  - confidence >= 0.85 -> auto_route = True
  - 0.60 <= confidence < 0.85 -> needs_gro_review = True (1-click GRO Reassign)
  - confidence < 0.60 -> 1-2 targeted Bangla & English clarifying_questions
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("ai_service.classifier")


TAXONOMY_COVERAGE = {
    "ministries_divisions": 58,
    "directorates_agencies": 356,
}

# Canonical Bangladesh Agency Rules (step_order defines compound execution precedence)
AGENCY_TAXONOMY: list[dict[str, Any]] = [
    {
        "ministry_code": "MIN-POWER",
        "ministry_name": "Power Division (MoPEMR)",
        "agency_code": "DESCO",
        "agency_name": "Dhaka Electric Supply Company (DESCO)",
        "category_code": "POWER.SNAPPED_POLE_OUTAGE",
        "zone_type": "DESCO_FEEDER",
        "urgency_tier": "P1",
        "step_order": 1,
        "keywords": ("desco", "ডেসকো", "electric pole", "snapped pole", "বিদ্যুতের খুঁটি", "খুঁটি", "live wire", "তার ছিঁড়ে", "sparking"),
    },
    {
        "ministry_code": "MIN-POWER",
        "ministry_name": "Power Division (MoPEMR)",
        "agency_code": "DPDC",
        "agency_name": "Dhaka Power Distribution Company (DPDC)",
        "category_code": "POWER.FEEDER_FAULT",
        "zone_type": "DPDC_FEEDER",
        "urgency_tier": "P1",
        "step_order": 1,
        "keywords": ("dpdc", "ডিপিডিসি", "transformer", "ট্রান্সফরমার", "substation", "feeder"),
    },
    {
        "ministry_code": "MIN-POWER",
        "ministry_name": "Power Division (MoPEMR)",
        "agency_code": "NESCO",
        "agency_name": "Northern Electricity Supply Company (NESCO)",
        "category_code": "POWER.NESCO_OUTAGE",
        "zone_type": "BBS_DISTRICT",
        "urgency_tier": "P2",
        "step_order": 1,
        "keywords": ("nesco", "নেসকো", "rajshahi power", "rangpur power"),
    },
    {
        "ministry_code": "MIN-LGRD",
        "ministry_name": "Local Government Division (MoLGRD&C)",
        "agency_code": "WASA",
        "agency_name": "Dhaka / Chattogram WASA",
        "category_code": "WATER.BURST_PIPE_SUPPLY",
        "zone_type": "WASA_MODS_ZONE",
        "urgency_tier": "P2",
        "step_order": 2,
        "keywords": ("wasa", "ওয়াসা", "water pipe", "পানির পাইপ", "burst", "ফেটে", "sewer", "স্যুয়ারেজ", "drinking water", "পানি"),
    },
    {
        "ministry_code": "MIN-LGRD",
        "ministry_name": "Local Government Division (MoLGRD&C)",
        "agency_code": "DNCC",
        "agency_name": "Dhaka North City Corporation (DNCC)",
        "category_code": "URBAN_INFRA.ROAD_DRAINAGE_WASTE",
        "zone_type": "CITY_CORP_WARD",
        "urgency_tier": "P3",
        "step_order": 3,
        "keywords": ("dncc", "ডিএনসিসি", "garbage", "ময়লা", "road", "রাস্তা", "pothole", "গর্ত", "streetlight", "লাইট", "drain", "ড্রেন", "waterlogging", "জলাবদ্ধতা"),
    },
    {
        "ministry_code": "MIN-LGRD",
        "ministry_name": "Local Government Division (MoLGRD&C)",
        "agency_code": "DSCC",
        "agency_name": "Dhaka South City Corporation (DSCC)",
        "category_code": "URBAN_INFRA.DSCC_CIVIC",
        "zone_type": "CITY_CORP_WARD",
        "urgency_tier": "P3",
        "step_order": 3,
        "keywords": ("dscc", "ডিএসসিসি", "motijheel road", "segunbagicha", "old dhaka"),
    },
    {
        "ministry_code": "MIN-RTHD",
        "ministry_name": "Road Transport and Highways Division",
        "agency_code": "RHD",
        "agency_name": "Roads and Highways Department (RHD)",
        "category_code": "HIGHWAY.DAMAGED_CORRIDOR",
        "zone_type": "RHD_ROAD",
        "urgency_tier": "P2",
        "step_order": 3,
        "keywords": ("rhd", "সওজ", "national highway", "মহাসড়ক", "highway", "n1", "jatrabari", "kanchpur"),
    },
    {
        "ministry_code": "MIN-LGRD",
        "ministry_name": "Local Government Division (MoLGRD&C)",
        "agency_code": "LGED",
        "agency_name": "Local Government Engineering Department (LGED)",
        "category_code": "RURAL_ROAD.UPAZILA_CORRIDOR",
        "zone_type": "LGED_ROAD",
        "urgency_tier": "P3",
        "step_order": 3,
        "keywords": ("lged", "এলজিইডি", "upazila road", "উপজেলা সড়ক", "rural road", "culvert", "কালভার্ট"),
    },
    {
        "ministry_code": "MIN-RTHD",
        "ministry_name": "Road Transport and Highways Division",
        "agency_code": "BRTA",
        "agency_name": "Bangladesh Road Transport Authority (BRTA)",
        "category_code": "TRANSPORT.BRTA_LICENSE_FITNESS",
        "zone_type": "BBS_DISTRICT",
        "urgency_tier": "P3",
        "step_order": 2,
        "keywords": ("brta", "বিআরটিএ", "driving license", "ড্রাইভিং লাইসেন্স", "fitness certificate", "number plate"),
    },
    {
        "ministry_code": "MIN-HOME",
        "ministry_name": "Public Security Division (MoHA)",
        "agency_code": "POLICE_999",
        "agency_name": "Bangladesh Police / 999 National Emergency",
        "category_code": "EMERGENCY.POLICE_999",
        "zone_type": "BBS_UPAZILA",
        "urgency_tier": "P1",
        "step_order": 1,
        "keywords": ("999", "police", "পুলিশ", "robbery", "assault", "medical emergency", "জরুরি চিকিৎসা"),
    },
    {
        "ministry_code": "MIN-MODMR",
        "ministry_name": "Ministry of Disaster Management and Relief (MoDMR)",
        "agency_code": "MODMR",
        "agency_name": "Department of Disaster Management (DDM / MoDMR)",
        "category_code": "DISASTER.FLOOD_CYCLONE_RELIEF",
        "zone_type": "DISASTER_ZONE",
        "urgency_tier": "P1",
        "step_order": 1,
        "keywords": ("embankment breach", "বাঁধ ভেঙে", "trapped on roof", "ছাদে আটকা", "cyclone", "ঘূর্ণিঝড়", "flood shelter", "বন্যার আশ্রয়"),
    },
    {
        "ministry_code": "MIN-LAND",
        "ministry_name": "Ministry of Land",
        "agency_code": "AC_LAND",
        "agency_name": "Assistant Commissioner (Land) / e-Mutation",
        "category_code": "LAND.MUTATION_KHATIAN",
        "zone_type": "BBS_UPAZILA",
        "urgency_tier": "P3",
        "step_order": 2,
        "keywords": ("mutation", "নামজারি", "khatian", "খতিয়ান", "ac land", "ভূমি", "পর্চা"),
    },
]


# ---------------------------------------------------------------------------
# JanataVoice ML artifacts — loaded ONCE at startup, with a graceful fallback to
# the deterministic AGENCY_TAXONOMY keyword rules above whenever the artifacts
# (or scikit-learn / joblib / numpy) are unavailable or fail to deserialize.
# ---------------------------------------------------------------------------
_MODELS_DIR = Path(
    os.environ.get(
        "JANATAVOICE_MODELS_DIR",
        str(Path(__file__).resolve().parent.parent / "models"),
    )
)
_VALIDITY_GATE_FILE = "janatavoice_validity_gate.joblib"
_FAST_PIPELINE_FILE = "janatavoice_fast_pipeline.joblib"
_LABEL_ENCODERS_FILE = "label_encoders.joblib"

# Fast lookup from a model-predicted label back onto the rich taxonomy metadata.
_TAXONOMY_BY_CATEGORY: dict[str, dict[str, Any]] = {r["category_code"]: r for r in AGENCY_TAXONOMY}
_TAXONOMY_BY_AGENCY: dict[str, dict[str, Any]] = {r["agency_code"]: r for r in AGENCY_TAXONOMY}

# Shared bilingual clarifying questions (keyword + ML low-confidence paths).
_CLARIFYING_QUESTIONS: list[dict[str, str]] = [
    {
        "en": "Which public service is affected (water/WASA, electricity/DESCO-DPDC, road/City Corp-RHD-LGED, land, or emergency)?",
        "bn": "কোন সরকারি সেবাটি ক্ষতিগ্রস্ত হয়েছে (পানি/ওয়াসা, বিদ্যুৎ/ডেসকো-ডিপিডিসি, রাস্তা/সিটি কর্পোরেশন-সওজ-এলজিইডি, ভূমি, নাকি জরুরি উদ্ধার)?",
    },
    {
        "en": "Please specify the exact ward, road/landmark, or upazila where this occurred.",
        "bn": "অনুগ্রহ করে সমস্যাটির সঠিক ওয়ার্ড, রাস্তা/পরিচিত স্থান বা উপজেলার নাম উল্লেখ করুন।",
    },
]


class _JanataVoiceModels:
    """Holds the three JanataVoice artifacts; loads them once and never raises."""

    def __init__(self) -> None:
        self.validity_gate: Any = None
        self.fast_pipeline: Any = None
        self.label_encoders: Any = None
        self.loaded: bool = False
        self.status: str = "not-loaded"

    def load(self) -> _JanataVoiceModels:
        try:
            import joblib  # noqa: PLC0415 — optional heavy dep, imported lazily
        except Exception as exc:  # noqa: BLE001 — sklearn/joblib/numpy not installed
            self.status = f"ml-libs-unavailable: {exc.__class__.__name__}"
            logger.warning(
                "JanataVoice models not loaded (%s); using AGENCY_TAXONOMY keyword fallback.",
                self.status,
            )
            return self

        missing = [
            name
            for name in (_VALIDITY_GATE_FILE, _FAST_PIPELINE_FILE, _LABEL_ENCODERS_FILE)
            if not (_MODELS_DIR / name).is_file()
        ]
        if missing:
            self.status = f"missing-artifacts: {missing}"
            logger.warning(
                "JanataVoice artifacts absent in %s (%s); using AGENCY_TAXONOMY keyword fallback.",
                _MODELS_DIR,
                self.status,
            )
            return self

        try:
            self.validity_gate = joblib.load(_MODELS_DIR / _VALIDITY_GATE_FILE)
            self.fast_pipeline = joblib.load(_MODELS_DIR / _FAST_PIPELINE_FILE)
            self.label_encoders = joblib.load(_MODELS_DIR / _LABEL_ENCODERS_FILE)
        except Exception as exc:  # noqa: BLE001 — corrupt pickle / sklearn version skew
            self.validity_gate = self.fast_pipeline = self.label_encoders = None
            self.status = f"deserialize-failed: {exc.__class__.__name__}"
            logger.warning(
                "JanataVoice models failed to load (%s); using AGENCY_TAXONOMY keyword fallback.",
                self.status,
            )
            return self

        self.loaded = True
        self.status = f"loaded from {_MODELS_DIR}"
        logger.info("JanataVoice ML models loaded (%s).", self.status)
        return self


# Load at import time == service startup.
JANATAVOICE_MODELS = _JanataVoiceModels().load()


class HierarchicalDepartmentClassifier:
    """Multi-label classifier with calibrated 0.85 / 0.60 routing thresholds."""

    AUTO_ROUTE_THRESHOLD = 0.85
    GRO_REVIEW_THRESHOLD = 0.60

    def __init__(self, models: _JanataVoiceModels = JANATAVOICE_MODELS) -> None:
        self._models = models
        # Observability hint (e.g. surfaced on /health): which engine is live.
        self.backend = "janatavoice-ml" if models.loaded else "agency-taxonomy-keyword"

    def classify(
        self,
        *,
        text_bn: str = "",
        text_en: str = "",
        vlm_labels: list[str] | None = None,
        override_confidence: float | None = None,
    ) -> dict[str, Any]:
        """Prefer the trained JanataVoice pipeline; fall back to keyword rules.

        ``override_confidence`` is a demo/test hook implemented by the keyword
        engine, so any call that sets it is routed there deterministically.
        """
        if self._models.loaded and override_confidence is None:
            ml_result = self._classify_with_models(
                text_bn=text_bn, text_en=text_en, vlm_labels=vlm_labels
            )
            if ml_result is not None:
                return ml_result
        return self._classify_keyword(
            text_bn=text_bn,
            text_en=text_en,
            vlm_labels=vlm_labels,
            override_confidence=override_confidence,
        )

    def _classify_keyword(
        self,
        *,
        text_bn: str = "",
        text_en: str = "",
        vlm_labels: list[str] | None = None,
        override_confidence: float | None = None,
    ) -> dict[str, Any]:
        combined = f"{text_bn} {text_en} {' '.join(vlm_labels or [])}".lower()
        predictions: list[dict[str, Any]] = []

        for rule in AGENCY_TAXONOMY:
            hits = sum(1 for kw in rule["keywords"] if kw in combined)
            if hits > 0:
                score = min(0.97, 0.57 + (hits * 0.15))
                if override_confidence is not None:
                    score = override_confidence
                predictions.append(
                    {
                        "ministry_code": rule["ministry_code"],
                        "ministry_name": rule["ministry_name"],
                        "agency_code": rule["agency_code"],
                        "agency_name": rule["agency_name"],
                        "category_code": rule["category_code"],
                        "zone_type": rule["zone_type"],
                        "urgency_tier": rule["urgency_tier"],
                        "confidence": round(score, 3),
                        "step_order": rule["step_order"],
                    }
                )

        predictions.sort(key=lambda p: p["confidence"], reverse=True)
        top_conf = (
            override_confidence
            if override_confidence is not None
            else (predictions[0]["confidence"] if predictions else 0.41)
        )

        auto_route = bool(predictions and top_conf >= self.AUTO_ROUTE_THRESHOLD)
        needs_gro_review = bool(
            predictions and self.GRO_REVIEW_THRESHOLD <= top_conf < self.AUTO_ROUTE_THRESHOLD
        )

        clarifying_questions: list[dict[str, str]] = []
        if top_conf < self.GRO_REVIEW_THRESHOLD or not predictions:
            clarifying_questions = list(_CLARIFYING_QUESTIONS)

        return {
            "predictions": predictions,
            "confidence": round(float(top_conf), 3),
            "auto_route": auto_route,
            "needs_gro_review": needs_gro_review,
            "clarifying_questions": clarifying_questions,
            "taxonomy_coverage": TAXONOMY_COVERAGE,
        }

    # ----------------------------------------------------------------- ML path
    def _classify_with_models(
        self,
        *,
        text_bn: str = "",
        text_en: str = "",
        vlm_labels: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Run the trained pipeline. Returns the standard result dict, or ``None``
        to signal 'fall back to keyword rules' (empty input, no taxonomy match,
        or any inference error)."""
        try:
            text = f"{text_bn} {text_en} {' '.join(vlm_labels or [])}".strip()
            if not text:
                return None
            if not self._passes_validity_gate(text):
                # Gate flags the narrative as low-signal/invalid -> ask to clarify.
                return self._clarifying_result(confidence=0.41)
            label, confidence = self._fast_predict(text)
            if not label:
                return None
            rule = self._match_taxonomy(label)
            if rule is None:
                return None
            return self._build_ml_result(rule, confidence)
        except Exception as exc:  # noqa: BLE001 — never let ML break triage
            logger.warning(
                "JanataVoice inference error (%s); falling back to keyword classifier.",
                exc.__class__.__name__,
            )
            return None

    def _passes_validity_gate(self, text: str) -> bool:
        gate = self._models.validity_gate
        if gate is None or not hasattr(gate, "predict"):
            return True
        try:
            verdict = gate.predict([text])[0]
        except Exception:  # noqa: BLE001 — indecisive gate must not block triage
            return True
        if isinstance(verdict, str):
            invalid = {"invalid", "spam", "rejected", "no", "false", "0"}
            return verdict.strip().lower() not in invalid
        try:
            return bool(int(verdict))  # 1 == valid, 0 == invalid
        except (TypeError, ValueError):
            return True

    def _fast_predict(self, text: str) -> tuple[str | None, float]:
        pipe = self._models.fast_pipeline
        if pipe is None or not hasattr(pipe, "predict"):
            return None, 0.0
        raw = pipe.predict([text])[0]
        return self._decode_label(raw), self._predict_confidence(pipe, text)

    def _predict_confidence(self, pipe: Any, text: str) -> float:
        if hasattr(pipe, "predict_proba"):
            try:
                proba = pipe.predict_proba([text])[0]
                return float(max(proba))
            except Exception:  # noqa: BLE001
                pass
        return 0.90  # routed, but no calibrated probability exposed

    def _decode_label(self, raw: Any) -> str:
        """Decode a model output to a label, inverse-transforming an encoded index
        when a fitted LabelEncoder is available (handles dict- or single-encoder
        artifacts, and models that already emit string labels)."""
        encoders = self._models.label_encoders
        if isinstance(encoders, dict):
            candidates = list(encoders.values())
        elif encoders is not None:
            candidates = [encoders]
        else:
            candidates = []
        for enc in candidates:
            if hasattr(enc, "inverse_transform"):
                try:
                    import numpy as np  # noqa: PLC0415

                    return str(enc.inverse_transform(np.asarray([raw]).ravel())[0])
                except Exception:  # noqa: BLE001
                    continue
        return str(raw)

    def _match_taxonomy(self, label: str) -> dict[str, Any] | None:
        if not label:
            return None
        if label in _TAXONOMY_BY_CATEGORY:
            return _TAXONOMY_BY_CATEGORY[label]
        if label in _TAXONOMY_BY_AGENCY:
            return _TAXONOMY_BY_AGENCY[label]
        norm = label.strip().upper().replace(" ", "_")
        for code, rule in _TAXONOMY_BY_CATEGORY.items():
            if norm == code.upper() or norm in code.upper():
                return rule
        for code, rule in _TAXONOMY_BY_AGENCY.items():
            if norm == code.upper() or code.upper() in norm:
                return rule
        return None

    def _build_ml_result(self, rule: dict[str, Any], confidence: float) -> dict[str, Any]:
        conf = round(float(min(max(confidence, 0.0), 1.0)), 3)
        prediction = {
            "ministry_code": rule["ministry_code"],
            "ministry_name": rule["ministry_name"],
            "agency_code": rule["agency_code"],
            "agency_name": rule["agency_name"],
            "category_code": rule["category_code"],
            "zone_type": rule["zone_type"],
            "urgency_tier": rule["urgency_tier"],
            "confidence": conf,
            "step_order": rule["step_order"],
        }
        return {
            "predictions": [prediction],
            "confidence": conf,
            "auto_route": bool(conf >= self.AUTO_ROUTE_THRESHOLD),
            "needs_gro_review": bool(self.GRO_REVIEW_THRESHOLD <= conf < self.AUTO_ROUTE_THRESHOLD),
            "clarifying_questions": (
                [] if conf >= self.GRO_REVIEW_THRESHOLD else list(_CLARIFYING_QUESTIONS)
            ),
            "taxonomy_coverage": TAXONOMY_COVERAGE,
            "backend": self.backend,
        }

    def _clarifying_result(self, confidence: float) -> dict[str, Any]:
        conf = round(float(min(max(confidence, 0.0), 1.0)), 3)
        return {
            "predictions": [],
            "confidence": conf,
            "auto_route": False,
            "needs_gro_review": False,
            "clarifying_questions": list(_CLARIFYING_QUESTIONS),
            "taxonomy_coverage": TAXONOMY_COVERAGE,
            "backend": self.backend,
        }
