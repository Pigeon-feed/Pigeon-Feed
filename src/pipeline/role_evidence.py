"""Deterministic, role-neutral evidence extraction for open-vocabulary matching.

The extractor sees a job once, never a user or target role. It keeps genuine duties and
rejects employer, compensation, qualification, and compliance prose so hosted matching is
both reproducible and cheap to cache by content hash.
"""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from bs4 import BeautifulSoup


ROLE_EVIDENCE_VERSION = "role-evidence/v3"
ROLE_EVIDENCE_MAX_CHARS = 1600
ROLE_EVIDENCE_MAX_INPUT_CHARS = 8000

_SPACE = re.compile(r"[ \t\r\f\v]+")
_STRUCTURAL_TAGS = {
    "address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "li", "main", "ol", "p",
    "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}

_DUTY_HEADER = re.compile(
    r"(?i)^(?:key\s+)?(?:job\s+)?(?:roles?\s*(?:and|&)\s*)?responsibilit(?:y|ies|es)\b"
    r"|^duties(?:\s*(?:and|&)\s*responsibilities)?\b"
    r"|^what\s+you(?:'|’)ll\s+do\b|^what\s+you\s+will\s+do\b"
    r"|^your\s+(?:role|impact)\b|^day[- ]to[- ]day\b|^the\s+role\b"
)
_STOP_HEADER = re.compile(
    r"(?i)^(?:minimum\s+|preferred\s+|desired\s+)?(?:requirements?|qualifications?|skills?)\b"
    r"|^what\s+we(?:'|’)re\s+looking\s+for\b|^who\s+you\s+are\b"
    r"|^(?:education|experience|benefits?|perks?|compensation|salary|rewards?)\b"
    r"|^(?:about|why)\s+(?:us|you|the\s+company|join)\b|^company\s+(?:overview|description)\b"
    r"|^(?:equal\s+opportunity|eeo|diversity|inclusion|accommodation)\b"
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
    r"(?i)(?:[$€£₹]\s?\d|\b(?:usd|eur|gbp|inr)\s?\d|"
    r"\b\d[\d,.]*\s*(?:lpa|lakhs?|per\s+(?:year|hour)))"
)
_IMPERATIVE = re.compile(
    r"(?i)^(?:analy[sz]e|architect|audit|build|collaborate|coordinate|counsel|create|"
    r"deliver|design|develop|execute|implement|lead|maintain|manage|monitor|operate|"
    r"optimi[sz]e|own|partner|prepare|recruit|research|review|sell|source|support|teach|test|"
    r"troubleshoot|write)\b"
)
_CANDIDATE_DIRECTED = re.compile(
    r"(?i)^(?:you\s+(?:will|would|are\s+responsible\s+for)|you(?:'|’)ll|"
    r"responsible\s+for|the\s+(?:successful\s+)?(?:candidate|role|position|incumbent)\s+will)\b"
)


@dataclass(frozen=True)
class RoleEvidence:
    text: Optional[str]
    units: tuple[str, ...]
    status: str
    extraction_route: Optional[str]
    content_hash: Optional[str]
    version: str = ROLE_EVIDENCE_VERSION


def _stable_unescape(value: str) -> str:
    for _ in range(3):
        decoded = html.unescape(value)
        if decoded == value:
            break
        value = decoded
    return value


def _clean_lines(value: object) -> list[str]:
    raw = str(value or "")[:ROLE_EVIDENCE_MAX_INPUT_CHARS]
    if not raw.strip():
        return []
    raw = _stable_unescape(raw)
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.find_all(["script", "style", "noscript", "template"]):
        node.decompose()
    for node in soup.find_all(_STRUCTURAL_TAGS):
        node.insert_before("\n")
        node.insert_after("\n")
    plain = _stable_unescape(soup.get_text(" "))
    lines, seen = [], set()
    for line in plain.splitlines():
        line = unicodedata.normalize("NFKC", line).replace("\xa0", " ")
        line = _SPACE.sub(" ", line).strip(" \t-*•·|:")
        if line and line not in seen:
            seen.add(line)
            lines.append(line)
    return lines


def _bounded(lines: list[str]) -> Optional[str]:
    text = "\n".join(dict.fromkeys(lines)).strip()
    return text[:ROLE_EVIDENCE_MAX_CHARS].rstrip() if text else None


def _safe_duty_line(line: str) -> bool:
    return not (_STOP_HEADER.search(line) or _NON_DUTY.search(line) or _MONEY.search(line))


def _responsibility_section(lines: list[str]) -> Optional[str]:
    for index, line in enumerate(lines):
        if not _DUTY_HEADER.search(line):
            continue
        inline = line.split(":", 1)[1].strip() if ":" in line else ""
        selected = [inline] if inline and _safe_duty_line(inline) else []
        for candidate in lines[index + 1:]:
            if _STOP_HEADER.search(candidate) or _DUTY_HEADER.search(candidate):
                break
            if _safe_duty_line(candidate):
                selected.append(candidate)
        text = _bounded(selected)
        if text and len(text) >= 12:
            return text
    return None


def _action_fallback(lines: list[str]) -> Optional[str]:
    sentences = [
        sentence.strip()
        for line in lines
        for sentence in re.split(r"(?<=[.!?])\s+", line)
        if sentence.strip()
    ]
    selected = [
        sentence for sentence in sentences
        if (_CANDIDATE_DIRECTED.search(sentence) or _IMPERATIVE.search(sentence))
        and _safe_duty_line(sentence)
    ]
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
            text = _action_fallback(lines)
            route = "action_fallback" if text else None

    if not text:
        return RoleEvidence(
            text=None,
            units=(),
            status="pending" if pending else "unavailable",
            extraction_route=None,
            content_hash=None,
        )
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    prefix = (source or "source").strip().lower().replace(" ", "_")
    return RoleEvidence(
        text=text,
        units=tuple(line for line in text.splitlines() if line.strip()),
        status="available",
        extraction_route=f"{prefix}:{route}",
        content_hash=digest,
    )
