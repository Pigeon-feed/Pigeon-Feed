"""Deterministic, role-neutral evidence extraction for open-vocabulary matching.

This module never sees a user or target role.  It selects duties from source text once per job,
so every downstream role card is judged against the same evidence.  It is intentionally not an
LLM summarizer: extraction remains cheap, reproducible, and safe to cache by content hash.
"""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from typing import Optional


ROLE_EVIDENCE_VERSION = "role-evidence/v2"
ROLE_EVIDENCE_MAX_CHARS = 1600

_BLOCK_TAGS = re.compile(
    r"(?i)</?(?:p|div|li|ul|ol|h[1-6]|section|article|br|tr|td|table)[^>]*>"
)
_SCRIPT_STYLE = re.compile(r"(?is)<(?:script|style)[^>]*>.*?</(?:script|style)>")
_TAG = re.compile(r"(?s)<[^>]+>")
_SPACE = re.compile(r"[ \t\r\f\v]+")

_DUTY_HEADER = re.compile(
    r"(?i)^(?:key\s+)?(?:job\s+)?(?:roles?\s*(?:and|&)\s*)?responsibilit(?:y|ies)"
    r"|^duties(?:\s*(?:and|&)\s*responsibilities)?"
    r"|^what\s+you(?:'|’)ll\s+do|^what\s+you\s+will\s+do"
    r"|^your\s+(?:role|impact)|^day[- ]to[- ]day|^the\s+role\b"
)
_STOP_HEADER = re.compile(
    r"(?i)^(?:minimum\s+|preferred\s+)?(?:requirements?|qualifications?|skills?)\b"
    r"|^what\s+we(?:'|’)re\s+looking\s+for|^who\s+you\s+are"
    r"|^(?:education|experience|benefits?|perks?|compensation|salary)\b"
    r"|^about\s+(?:us|you|the\s+company)|^equal\s+opportunity"
)
_ACTION = re.compile(
    r"(?i)\b(?:analy[sz](?:e|es|ing)|architect(?:s|ing)?|audit(?:s|ing)?|build(?:s|ing)?|"
    r"collaborat(?:e|es|ing)|coordinat(?:e|es|ing)|counsel(?:s|ing)?|creat(?:e|es|ing)|"
    r"deliver(?:s|ing)?|design(?:s|ing)?|develop(?:s|ing)?|execut(?:e|es|ing)|"
    r"implement(?:s|ing)?|lead(?:s|ing)?|maintain(?:s|ing)?|manag(?:e|es|ing)|"
    r"monitor(?:s|ing)?|operat(?:e|es|ing)|optimi[sz](?:e|es|ing)|prepare(?:s|d|ing)?|"
    r"recruit(?:s|ing)?|research(?:es|ing)?|review(?:s|ing)?|sell(?:s|ing)?|"
    r"sourc(?:e|es|ing)|support(?:s|ing)?|teach(?:es|ing)?|test(?:s|ing)?|"
    r"troubleshoot(?:s|ing)?|write|writes|writing)\b"
)
_NON_DUTY = re.compile(
    r"(?i)\b(?:equal\s+opportunity|affirmative\s+action|reasonable\s+accommodation|"
    r"accommodation\s+(?:request|process)|disabilit(?:y|ies)|protected\s+veteran|"
    r"privacy\s+(?:notice|policy)|background\s+check|drug\s+test|"
    r"compensation|salary|pay\s+range|base\s+pay|hourly\s+rate|annual\s+(?:pay|salary)|"
    r"benefits?|perks?|medical\s+insurance|health\s+insurance|paid\s+time\s+off|"
    r"apply\s+(?:now|today)|submit\s+(?:your\s+)?(?:resume|application)|"
    r"we\s+are\s+an?\s+(?:equal|leading|global)|about\s+(?:us|the\s+company))\b"
)
_MONEY = re.compile(
    r"(?i)(?:[$€£₹]\s?\d|\b(?:usd|eur|gbp|inr)\s?\d|\b\d[\d,.]*\s*(?:lpa|lakhs?|per\s+(?:year|hour)))"
)


@dataclass(frozen=True)
class RoleEvidence:
    text: Optional[str]
    status: str
    extraction_route: Optional[str]
    content_hash: Optional[str]
    version: str = ROLE_EVIDENCE_VERSION


def _clean_lines(value: object) -> list[str]:
    raw = str(value or "")
    if not raw.strip():
        return []
    raw = _SCRIPT_STYLE.sub(" ", raw)
    raw = _BLOCK_TAGS.sub("\n", raw)
    raw = html.unescape(_TAG.sub(" ", raw))
    lines = []
    for line in raw.splitlines():
        line = _SPACE.sub(" ", line).strip(" \t-*•·|:")
        if line:
            lines.append(line)
    return lines


def _bounded(lines: list[str]) -> Optional[str]:
    text = "\n".join(dict.fromkeys(lines)).strip()
    if not text:
        return None
    return text[:ROLE_EVIDENCE_MAX_CHARS].rstrip()


def _responsibility_section(lines: list[str]) -> Optional[str]:
    for index, line in enumerate(lines):
        if not _DUTY_HEADER.search(line):
            continue
        # Preserve useful text following an inline heading (`Responsibilities: Build...`).
        inline = line.split(":", 1)[1].strip() if ":" in line else ""
        selected = [inline] if inline else []
        for candidate in lines[index + 1:]:
            if _STOP_HEADER.search(candidate) or _DUTY_HEADER.search(candidate):
                break
            selected.append(candidate)
        text = _bounded(selected)
        if text and len(text) >= 24:
            return text
    return None


def _action_lines(lines: list[str]) -> Optional[str]:
    # Source APIs often flatten the whole JD into one line.  Split sentence boundaries before
    # filtering so an action sentence does not drag a following benefits/requirements sentence
    # into the role evidence merely because they shared an HTML paragraph.
    sentences = [
        sentence.strip()
        for line in lines
        for sentence in re.split(r"(?<=[.!?])\s+", line)
        if sentence.strip()
    ]
    selected = [sentence for sentence in sentences
                if (_ACTION.search(sentence)
                    and not _STOP_HEADER.search(sentence)
                    and not _NON_DUTY.search(sentence)
                    and not _MONEY.search(sentence))]
    return _bounded(selected)


def extract_role_evidence(raw_text: object, *, source: Optional[str] = None,
                          kind: str = "description", pending: bool = False) -> RoleEvidence:
    """Return bounded evidence plus an explicit available/pending/unavailable state."""
    lines = _clean_lines(raw_text)
    route = None
    text = None
    if lines and kind == "structured_role_signal":
        text = _bounded(lines)
        route = "structured_role_signal"
    elif lines:
        text = _responsibility_section(lines)
        route = "responsibility_section" if text else None
        if not text:
            text = _action_lines(lines)
            route = "action_lines" if text else None

    if not text:
        return RoleEvidence(
            text=None,
            status="pending" if pending else "unavailable",
            extraction_route=None,
            content_hash=None,
        )
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    prefix = (source or "source").strip().lower().replace(" ", "_")
    return RoleEvidence(
        text=text,
        status="available",
        extraction_route=f"{prefix}:{route}",
        content_hash=digest,
    )
