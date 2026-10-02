"""Feed twin of the permanent occupation-card identity contract.

Keep this dependency-free and byte-for-byte behavior compatible with the bot-side twin. Contract
changes require golden fixtures in both repositories.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import html
import json
import re
import unicodedata
from typing import Mapping, Sequence


LIBRARY_NAMESPACE = "occupation-card-library/2026-09-21-v1"
CANONICALIZER_VERSION = "occupation-card-canonicalizer/v1"
KEY_CONTRACT_VERSION = "occupation-card-library-key/v1"
CARD_SCHEMA_VERSION = "role-neutral-occupation-card/v2"
CARD_VALIDATION_VERSION = "role-neutral-occupation-card-validation/2026-09-08-v1"
CARD_POLICY_SHA256 = "2e0e98dd45966598cc76a14124c307477cce9d4dd3e084ab477061184da869b1"
MAX_ENVELOPE_BYTES = 16_384
EVIDENCE_QUALITIES = {"sufficient", "partial", "insufficient", "conflicting"}
TITLE_SPECIFICITIES = {"explicit", "generic", "misleading"}
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\ufeff]")
_SPACE = re.compile(r"\s+")
_KNOWN_TAG = re.compile(
    r"</?(?:p|br|li|ul|ol|div|section|article|h[1-6]|strong|em|b|i|span)(?:\s[^>]*)?>",
    re.IGNORECASE,
)


def _digest(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def canonical_text(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    for _ in range(3):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    text = _KNOWN_TAG.sub(" ", text)
    text = _ZERO_WIDTH.sub("", text)
    text = text.translate(str.maketrans({"–": "-", "—": "-", "−": "-"}))
    return _SPACE.sub(" ", text).strip().casefold()


def canonical_units(values: Sequence[object] | None, fallback_text: object = "") -> list[str]:
    units = [canonical_text(value) for value in (values or ())]
    units = [value for value in units if value]
    if not units and canonical_text(fallback_text):
        units = [canonical_text(line) for line in str(fallback_text).splitlines()]
        units = [value for value in units if value]
    return units


def contract_versions(row: Mapping) -> dict:
    return {
        "library_namespace": LIBRARY_NAMESPACE,
        "key_contract_version": KEY_CONTRACT_VERSION,
        "canonicalizer_version": CANONICALIZER_VERSION,
        "card_schema_version": CARD_SCHEMA_VERSION,
        "card_validation_version": CARD_VALIDATION_VERSION,
        "card_policy_sha256": CARD_POLICY_SHA256,
        "role_evidence_version": canonical_text(row.get("role_evidence_version")),
    }


def library_keys(row: Mapping) -> dict:
    versions = contract_versions(row)
    title = canonical_text(row.get("title") or row.get("job_title"))
    evidence = canonical_text(row.get("role_evidence_text") or row.get("role_evidence"))
    units = canonical_units(row.get("role_evidence_units"), evidence)
    multiset = sorted(Counter(units).items())
    return {
        **versions,
        "library_key": _digest({**versions, "title": title, "evidence": evidence}),
        "structural_key": _digest({**versions, "title": title,
                                   "evidence_unit_multiset": multiset}),
        "canonical_title_hash": _digest(title),
        "canonical_evidence_hash": _digest(evidence),
        "evidence_units_multiset_hash": _digest(multiset),
    }


def validate_card(value: Mapping) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("occupation card must be an object")
    primary = " ".join(str(value.get("primary_occupation") or "").split())
    rationale = " ".join(str(value.get("rationale") or "").split())
    quality = str(value.get("evidence_quality") or "")
    specificity = str(value.get("title_specificity") or "")
    if not primary or len(primary) > 120 or not rationale or len(rationale) > 500:
        raise ValueError("invalid occupation-card scalar fields")
    if quality not in EVIDENCE_QUALITIES or specificity not in TITLE_SPECIFICITIES:
        raise ValueError("invalid occupation-card enum")
    result = {"schema_version": CARD_SCHEMA_VERSION, "primary_occupation": primary}
    for key, limit in (("substantial_components", 4), ("supporting_functions", 6),
                       ("specializations", 8)):
        raw = value.get(key)
        if not isinstance(raw, list) or len(raw) > limit:
            raise ValueError("invalid occupation-card list")
        cleaned = []
        seen = set()
        for item in raw:
            text = " ".join(str(item or "").split())
            if text and text.casefold() not in seen:
                seen.add(text.casefold())
                cleaned.append(text)
        result[key] = cleaned
    result.update({"evidence_quality": quality, "title_specificity": specificity,
                   "rationale": rationale})
    if quality == "insufficient" and primary.casefold() != "unknown":
        raise ValueError("insufficient card must be unknown")
    if primary.casefold() == "unknown" and any(result[key] for key in
            ("substantial_components", "supporting_functions", "specializations")):
        raise ValueError("unknown card cannot assert scope")
    return result


def card_hash(card: Mapping) -> str:
    """The card fingerprint, byte-identical to the bot's ``common.job_occupation_card.card_hash``.

    The bot writes this value into ``matcher_occupation_cards`` and checks it on every envelope,
    so the JSON formatting must match the bot's (default separators), not ``_digest``'s compact
    ones. The compact form made the library reject every bot card as "invalid" and the bot
    would have rejected every feed envelope (production, 2026-09-29: 1,880 of 1,880 cards).
    """
    raw = json.dumps(validate_card(card), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_envelope(row: Mapping, card: Mapping, *, card_id: str, library_id: str,
                   resolution: str) -> dict:
    frozen = validate_card(card)
    envelope = {**library_keys(row), "card": frozen, "card_hash": card_hash(frozen),
                "card_id": str(card_id), "library_id": str(library_id),
                "resolution": str(resolution)}
    if len(json.dumps(envelope, ensure_ascii=False).encode("utf-8")) > MAX_ENVELOPE_BYTES:
        raise ValueError("occupation-card envelope exceeds its bounded contract")
    return envelope
