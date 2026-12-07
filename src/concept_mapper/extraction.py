"""Extract source codes from unstructured text (phenotype algorithms, papers).

Published phenotype algorithms name their codes in prose and tables::

    "Type 2 diabetes: ICD-9-CM 250.00, 250.02; ICD-10-CM E11.9, E11.65."
    "We identified patients with CHF (ICD-10: I50.20; I50.30) ..."
    "| Condition | Code | Vocabulary |\n| Diabetes | E11.9 | ICD-10-CM |"

This module turns such text into *candidates* with enough evidence for an
agent (or a person) to accept or reject each one. It is deliberately
deterministic and rule-based, because an agent already knows how to read; what
it needs from this tool is a fast, repeatable pass that never invents codes and
says exactly where every code came from.

Design rules
------------
* Nothing is guessed. A code is only reported when it either (a) matches a known
  vocabulary's code shape and sits next to a cue such as ``ICD-10`` or ``ICD9CM``,
  or (b) exists in the target vocabulary (``verify`` callback).
* Every candidate carries its character offsets and a snippet, so the agent can
  quote the evidence back to a human.
* Confidence is explainable: ``explicit`` (vocabulary cue in the same sentence),
  ``inferred`` (unambiguous code shape without a cue), or ``unverified``
  (shape matches but the vocabulary lookup did not confirm it).
* The same code stated twice different ways (``250.0`` and ``250.00``) collapses
  to the most specific spelling, and the alternatives are kept on the candidate.

The extraction is vocabulary-agnostic; :func:`extract_codes` takes the source
vocabularies to look for (default: ICD-10-CM, ICD-9-CM, ICD-O-3, ICD-10-PCS,
ICD-9-Proc) and can be told to also collect plain text phrases for name-based
search.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Vocabulary cue phrases -> vocabulary_id
# ---------------------------------------------------------------------------

# Ordered longest-first so "ICD-10-PCS" wins over "ICD-10".
_CUE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bICD[\s\-–_]?10[\s\-–_]?(?:CM|CLINICAL\s+MODIFICATION)\b", re.I), "ICD10CM"),
    (re.compile(r"\bICD[\s\-–_]?10[\s\-–_]?PCS\b", re.I), "ICD10PCS"),
    (re.compile(r"\b(?:ICD[\s\-–_]?O[\s\-–_]?3|ICD[\s\-–_]?ONCOLOGY[\s\-–_]?3|"
                r"ICD[\s\-–_]?O3)\b", re.I), "ICDO3"),
    (re.compile(r"\b(?:ICD[\s\-–_]?9[\s\-–_]?(?:CM|CLINICAL\s+MODIFICATION)|ICD9CM)\b", re.I),
     "ICD9CM"),
    (re.compile(r"\b(?:ICD[\s\-–_]?9[\s\-–_]?(?:PCS|PROC(?:EDURE)?S?|PROCEDURE)|ICD9(?:PCS|PROC(?:EDURE)?S?))\b",
                re.I), "ICD9Proc"),
    # Bare "ICD-10" / "ICD-9" without a suffix: ambiguous, applied to both shape families.
    (re.compile(r"\bICD[\s\-–_]?10\b", re.I), "ICD10*"),
    (re.compile(r"\bICD[\s\-–_]?9\b", re.I), "ICD9*"),
    (re.compile(r"\b(?:NDC|NATIONAL\s+DRUG\s+CODE)\b", re.I), "NDC"),
    (re.compile(r"\b(?:CPT(?:\s*IV)?|CURRENT\s+PROCEDURAL\s+TERMINOLOGY)\b", re.I), "CPT4"),
    (re.compile(r"\b(?:HCPCS|LEVEL\s+II)\b", re.I), "HCPCS"),
    (re.compile(r"\bLOINC\b", re.I), "LOINC"),
    (re.compile(r"\b(?:Multum|ATC\s+(?:code|class))", re.I), "ATC"),
    (re.compile(r"\b(?:SNOMED(?:\s*CT)?)\b", re.I), "SNOMED"),
]

# ---------------------------------------------------------------------------
# Code shapes
# ---------------------------------------------------------------------------
# Each pattern is anchored at a word boundary and must not be followed/preceded
# by a digit or letter that would make it part of a longer token.

_CODE_SHAPES: list[tuple[str, re.Pattern[str]]] = [
    # ICD-10-CM: letter + two digits, optional ".digits" (E11, E11.9, E11.65, I50.20)
    ("ICD10CM", re.compile(r"(?<![\w.])([A-TV-Z]\d{2}(?:\.\d{1,3}[A-Z]?)?)(?![\w.])")),
    # ICD-10-PCS: 7 alphanumerics, no dot (02H63JZ)
    ("ICD10PCS", re.compile(r"(?<![\w.])([0-9A-HJ-NP-Z]{7})(?![\w.])")),
    # ICD-9-CM: 3 digits + optional ".1-2 digits" (250, 250.0, 250.00, 250.02)
    ("ICD9CM", re.compile(r"(?<![\w.])(\d{3}(?:\.\d{1,2})?)(?![\w.])")),
    # ICD-9 procedure: 2 digits + ".1-2 digits" (36.1, 45.13)
    ("ICD9Proc", re.compile(r"(?<![\w.])(\d{2}\.\d{1,2})(?![\w.])")),
    # ICD-O-3 topography/morphology: C01.9, or 8140/3
    ("ICDO3", re.compile(r"(?<![\w.])((?:C\d{2}(?:\.\d)?|\d{4}/\d))(?![\w./])")),
    # NDC: 5-4-2, 5-3-2, 4-4-2 or 11 contiguous digits
    ("NDC", re.compile(r"(?<![\w.-])(\d{5}-\d{3,4}-\d{1,2}|\d{4}-\d{4}-\d{1,2}|\d{11})(?![\w.-])")),
    # CPT / HCPCS: letter + 4 digits, or 5 digits (CPT)
    ("HCPCS", re.compile(r"(?<![\w.])([A-Z]\d{4})(?![\w.])")),
    # LOINC: 1-7 digits + "-" + 1 digit, e.g. 4548-4
    ("LOINC", re.compile(r"(?<![\w.-])(\d{1,7}-\d)(?![\w./-])")),
]

_SHAPE_FAMILY: dict[str, str] = {
    "ICD10CM": "ICD10*",
    "ICD10PCS": "ICD10*",
    "ICD9CM": "ICD9*",
    "ICD9Proc": "ICD9*",
    "ICDO3": "ICDO3",
    "NDC": "NDC",
    "HCPCS": "HCPCS",
    "LOINC": "LOINC",
}

# Short numeric codes are extremely common in prose ("in 250 patients", "Table
# 3"). A bare 3-digit ICD-9-CM code without a vocabulary cue is only accepted
# when it appears in a code-like context: in a comma/semicolon list, in a
# table cell, or directly after a cue. Patterns for other shapes are specific
# enough (letters, 7 alphanumerics, dashes) to stand alone.
_AMBIGUOUS_NUMERIC = {"ICD9CM"}

# Sentence/row boundaries. Regenerated with ``finditer(text, 0, start)`` so a
# sliced call cannot key off a period outside the window.
_SENTENCE_SPLIT = re.compile(r"(?<=[.;!?])\s+|\n+|\|")
_SENTENCE_SPLIT_SCANNED = re.compile(r"[.;!?]\s|\n|\|")


def _row_bounds(text: str, start: int) -> list[tuple[int, int]]:
    """Boundaries between tokens, deciding sentence vs row on the whole text."""
    bounds = [(m.start(), m.end()) for m in _SENTENCE_SPLIT_SCANNED.finditer(text)]
    return [b for b in bounds if b[1] <= start] or [(0, 0)]

# Priority of vocabulary assignment when a code matches several shapes
# (e.g. "E119" can be read as ICD-10-CM "E11" + digit, which is excluded by the
# look-ahead, or 11-digit NDC). Central vocabularies win when in doubt.
_VOCAB_PRIORITY = {
    "ICD10CM": 0,
    "ICD10PCS": 1,
    "ICD9CM": 2,
    "ICD9Proc": 3,
    "ICDO3": 4,
    "LOINC": 5,
    "NDC": 6,
    "HCPCS": 7,
}

DEFAULT_SOURCE_VOCABULARIES = ("ICD10CM", "ICD9CM", "ICDO3", "ICD10PCS", "ICD9Proc")

logger = logging.getLogger("concept_mapper.extraction")


@dataclass
class CodeCandidate:
    """One source code found in text."""

    code: str
    text: str
    vocabulary_id: str | None
    vocabulary_cue: str | None
    confidence: str  # explicit | inferred | unverified
    start: int
    end: int
    snippet: str
    context: str = ""
    alternatives: list[str] = field(default_factory=list)
    verified: bool | None = None
    matched_vocabulary: str | None = None
    appearances: int = 1

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "text": self.text,
            "vocabulary_id": self.vocabulary_id,
            "vocabulary_cue": self.vocabulary_cue,
            "confidence": self.confidence,
            "start": self.start,
            "end": self.end,
            "snippet": self.snippet,
            "context": self.context,
            "alternatives": self.alternatives,
            "verified": self.verified,
            "matched_vocabulary": self.matched_vocabulary,
            "appearances": self.appearances,
        }


@dataclass
class ExtractionResult:
    codes: list[CodeCandidate]
    text_length: int
    cues: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def code_strings(self) -> list[str]:
        return [c.code for c in self.codes]

    def grouped(self) -> dict[str, list[CodeCandidate]]:
        grouped: dict[str, list[CodeCandidate]] = {}
        for candidate in self.codes:
            key = candidate.matched_vocabulary or candidate.vocabulary_id or "unknown"
            grouped.setdefault(key, []).append(candidate)
        return grouped

    def as_dict(self) -> dict:
        return {
            "codes": [c.as_dict() for c in self.codes],
            "by_vocabulary": {
                vocab: [c.code for c in items] for vocab, items in self.grouped().items()
            },
            "text_length": self.text_length,
            "cues": self.cues,
            "notes": self.notes,
        }


def _snippet(text: str, start: int, end: int, width: int = 60) -> str:
    lo = max(0, start - width)
    hi = min(len(text), end + width)
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(text) else ""
    return prefix + re.sub(r"\s+", " ", text[lo:hi]).strip() + suffix


# Labels that introduce a code list in prose and table cells: "ICD-10-CM:", "Code =",
# "ICD9CM 250.00", "gout | M10.9".
_LABEL_WORDS = re.compile(
    r"(?:ICD[-\s–_]?\d{1,2}(?:[-\s–_]?(?:CM|PCS|O[-\s–_]?3))?|SNOMED(?:\s*CT)?|LOINC|NDC|"
    r"CPT(?:\s*IV)?|HCPCS|code[s]?|concept[s]?)",
    re.I,
)
_LABEL_END = re.compile(r"[\s:=#()\[\]]*$")


def _label_before(text: str, start: int) -> str | None:
    """A vocabulary/code label immediately before ``start`` ("ICD-10-CM:", "Code =").

    A cue this close to the code is the best signal available. It is what
    disambiguates a table row such as ``| Gout | 274.00 | ICD9CM |`` and prose
    such as ``ICD-10: I50.20;`` where the engine cannot tell whether a digit
    run like ``250`` after ``ICD-10:`` is a code or a count.
    """
    window_start = max(0, start - 20)
    window = text[window_start:start]
    stripped = _LABEL_END.sub("", window)
    match = re.search(r"([A-Za-z][A-Za-z\s/\-–_]{0,17})$", stripped)
    if not match:
        return None
    label = match.group(1).strip()
    if label and _LABEL_WORDS.fullmatch(label):
        return label
    # Two-word labels such as "ICD-10 CM" or "ICD 9 CM".
    if re.fullmatch(r"(?:ICD[-\s–_]?\d{1,2})[\s\-–_]?(?:CM|PCS)", label, re.I):
        return label
    return None


def _token_end(text: str, start: int, end: int) -> int:
    """End of the code run that starts at ``start`` ("250.00, 250.02" -> after 250.02).

    A code list is a run of codes and separators. The run stops at the first
    token that is neither. This keeps the cue lookup inside the list, so "585.9"
    after "ICD-9" is not re-attributed to an "ICD-10" later in the sentence.
    """
    position = end
    last_code_end = end
    while position < len(text):
        sep = re.match(r"[\s,;/|&+]*", text[position:])
        position += len(sep.group(0))
        token = re.match(r"[A-Za-z0-9.\-]*\d[A-Za-z0-9.\-]*", text[position:])
        if not token:
            break
        position += len(token.group(0))
        last_code_end = position
    return last_code_end


def _context_window(text: str, start: int, end: int) -> str:
    """The sentence or table row that contains the code, trimmed to its code list."""
    lo = max(end for _start, end in _row_bounds(text, start))
    # Clip the start to the nearest label before the code so "ICD-9-CM 250.00"
    # wins over an earlier "ICD-10-CM" heading in a long sentence.
    for match in _LABEL_WORDS.finditer(text, lo, start):
        if not _LABEL_END.sub("", text[match.end():start]).strip(" =:,;"):
            lo = match.start()
    hi = _token_end(text, start, min(end, len(text)))
    following = [s for s, _e in _row_bounds(text, hi + 1) if s >= hi]
    if following:
        hi = min(hi, following[0])
    return text[lo:hi].strip()


def _visible_text(text: str) -> str:
    """Strip HTML tags and markdown noise while preserving offsets.

    Offsets must stay valid for snippets, so removed markup is replaced by
    spaces of the same length rather than deleted.
    """
    def blank(match: re.Match[str]) -> str:
        return " " * len(match.group(0))

    cleaned = re.sub(r"<script\b.*?</script>", blank, text, flags=re.I | re.S)
    cleaned = re.sub(r"<style\b.*?</style>", blank, cleaned, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]{1,400}>", lambda m: " " + " " * (len(m.group(0)) - 1), cleaned)
    cleaned = re.sub(r"&(?:nbsp|amp|lt|gt|quot|#\d+);", lambda m: " " * len(m.group(0)), cleaned)
    return cleaned


def find_cues(text: str) -> list[dict]:
    """Locate vocabulary cue phrases in the text."""
    cues: list[dict] = []
    for pattern, family in _CUE_PATTERNS:
        for match in pattern.finditer(text):
            cues.append(
                {"text": match.group(0), "family": family, "start": match.start(),
                 "end": match.end()}
            )
    cues.sort(key=lambda c: c["start"])
    # Drop cues fully contained in a longer, earlier cue (e.g. "ICD-10" inside
    # "ICD-10-CM") so the most specific label wins.
    kept: list[dict] = []
    for cue in cues:
        if kept and cue["start"] >= kept[-1]["start"] and cue["end"] <= kept[-1]["end"]:
            continue
        kept.append(cue)
    return kept


def _label_family(label: str) -> str:
    """Map a short label ("Code") or vocabulary label ("ICD9CM") to a cue family."""
    for family in ("ICD10CM", "ICD10PCS", "ICDO3", "ICD9CM", "ICD9Proc", "SNOMED"):
        if re.search(family[:3] + r"[-\s–_]?" + family[3:], label, re.I):
            return family
    text = label.upper().replace(" ", "").replace("-", "").replace("_", "")
    if text.startswith("ICD10"):
        return "ICD10*"
    if text.startswith("ICD9"):
        return "ICD9*"
    return label.upper()


def _cue_for_position(cues: Sequence[dict], start: int, end: int, context: str) -> dict | None:
    """Best cue for a code.

    Preference order: the cue text inside the code's own sentence/row, then the
    nearest cue before the code within the same paragraph (50 characters back
    covers "ICD-10-CM codes 250.00 and ..." list headings).
    """
    for cue in cues:
        if cue["text"] and cue["text"] in context:
            return cue
    best: dict | None = None
    for cue in cues:
        if cue["end"] <= start and start - cue["end"] <= 200:
            best = cue
    return best


def _looks_quoted(text: str, start: int, end: int) -> bool:
    """True for a token in backticks, quotes or brackets: ``"123"``, ``(250.00)``."""
    before = text[max(0, start - 1):start]
    after = text[end:end + 1]
    pairs = {"`": "`", '"': '"', "(": ")", "[": "]", "'": "'"}
    return before in pairs and after == pairs[before]


def _inside_code_list(text: str, start: int, end: int) -> bool:
    """True when the token sits in a comma/semicolon-separated list or a table cell."""
    before = text[max(0, start - 3):start]
    after = text[end:end + 3]
    list_chars = {",", ";", "|", ":", "(", ")", "/", "\t"}
    return (
        (before and before[-1] in list_chars)
        or (after and after.strip()[:1] in {",", ";", "|", "\t"})
        or "|" in _context_window(text, start, end)
    )


def _normalize(code: str, vocabulary_id: str | None) -> str:
    code = code.strip().upper()
    # ICD-9 "250.0" and "250.00" are the same concept; keep the shortest valid
    # spelling (the mapping engine handles both via compact matching) but note it.
    return code


def extract_codes(
    text: str,
    source_vocabularies: Iterable[str] | None = None,
    *,
    verify: Callable[[Sequence[tuple[str, str]]], dict[str, set[str]]] | None = None,
    include_unverified: bool = True,
    require_cue: bool = False,
) -> ExtractionResult:
    """Find source codes in free text.

    Args:
        text: Plain text, markdown, or HTML.
        source_vocabularies: Vocabulary ids to look for. Defaults to the ICD
            family. Each vocabulary is only accepted from code shapes that can
            plausibly belong to it.
        verify: Optional callback that receives ``[(code, vocabulary_id), ...]``
            and returns ``{code: {vocabulary_ids that contain it}}``. When
            supplied, every candidate is checked against the real vocabulary and
            ``confidence``/``verified``/``matched_vocabulary`` are set from the
            answer. Agents should always pass this: it removes false positives.
        include_unverified: Keep shape-valid candidates that the vocabulary does
            not contain (default True; they are marked ``unverified``).
        require_cue: Only keep candidates that had a vocabulary cue nearby.

    Returns:
        :class:`ExtractionResult` with ordered candidates and evidence.
    """
    wanted = {v.upper() for v in (source_vocabularies or DEFAULT_SOURCE_VOCABULARIES)}
    visible = _visible_text(text)
    cues = find_cues(visible)
    notes: list[str] = []

    raw: list[CodeCandidate] = []
    for shape_vocab, pattern in _CODE_SHAPES:
        family = _SHAPE_FAMILY[shape_vocab]
        # A shape is considered when its own vocabulary or the bare family is wanted.
        if shape_vocab not in wanted and family not in wanted and not any(
            v.startswith(family.rstrip("*")) for v in wanted
        ):
            continue
        for match in pattern.finditer(visible):
            code = _normalize(match.group(1), shape_vocab)
            if len(code.replace(".", "")) < 2:
                continue
            context = _context_window(visible, match.start(), match.end())
            cue = _cue_for_position(cues, match.start(), match.end(), context)
            label = _label_before(visible, match.start())
            uses_label = False
            if cue is None and label is not None:
                cue = {"text": label, "family": _label_family(label), "start": match.start(),
                       "end": match.start()}
                uses_label = True
            vocabulary_id = shape_vocab
            cue_family = cue["family"] if cue else None
            if cue_family in {"ICD10*", "ICD9*"}:
                # Bare ICD-10 favours ICD-10-CM for the letter+digits shape;
                # bare ICD-9 favours ICD-9-CM for the numeric shape.
                vocabulary_id = shape_vocab
            elif cue_family and cue_family not in {family, shape_vocab}:
                # The cue points at a different vocabulary than the shape:
                # only accept when the shapes genuinely overlap (ICDO3 C-codes
                # follow the ICD-10-CM shape), otherwise trust the cue.
                if not (cue_family == "ICDO3" and shape_vocab == "ICD10CM"):
                    continue
            if vocabulary_id not in wanted and family not in wanted:
                continue
            quoted = _looks_quoted(visible, match.start(), match.end())
            if (
                shape_vocab in _AMBIGUOUS_NUMERIC
                and cue is None
                and not uses_label
                and verify is None
                and not quoted
            ):
                continue
            confidence = "explicit" if cue is not None else "inferred"
            if uses_label:
                confidence = "inferred"
            if require_cue and cue is None:
                continue
            raw.append(
                CodeCandidate(
                    code=code,
                    text=match.group(1),
                    vocabulary_id=vocabulary_id,
                    vocabulary_cue=None if uses_label else (cue["text"] if cue else None),
                    confidence=confidence,
                    start=match.start(),
                    end=match.end(),
                    snippet=_snippet(visible, match.start(), match.end()),
                    context=_context_window(visible, match.start(), match.end()),
                )
            )

    # A token that is a real code for the vocabulary named by its cue but a
    # less plausible shape (or none) for another vocabulary is a code, not a
    # number: "ICD-10-CM ... 250.5" is an invalid code, but "ICD-9CM 250.5" is a code
    # while "250 patients" in the same paragraph is not. Only the vocabulary
    # lookup can tell those apart, which is why verification runs before the
    # ambiguity filter when it is available.
    verified_cache: dict[str, set[str]] = {}
    if verify is not None and raw:
        pairs = sorted({(c.code, c.vocabulary_id or "") for c in raw})
        verified_cache = verify(pairs)
    for candidate in raw:
        if candidate.vocabulary_id in _AMBIGUOUS_NUMERIC and candidate.confidence == "inferred":
            hit = verified_cache.get(candidate.code) or set()
            if hit and candidate.vocabulary_id in hit:
                candidate.confidence = "explicit"
                candidate.vocabulary_cue = candidate.vocabulary_cue or "vocabulary lookup"

    if verify is not None and raw:
        found = verified_cache
        for candidate in raw:
            vocabularies = found.get(candidate.code) or set()
            # Dotted variants ("250.0" vs "250.00") resolve to the same concept, so
            # one spellings lookup answers for the others.
            if not vocabularies:
                compact = candidate.code.replace(".", "").upper()
                for other in found:
                    if other.replace(".", "").upper() == compact:
                        vocabularies = found[other]
                        break
            candidate.verified = bool(vocabularies)
            if vocabularies:
                preferred = _pick_vocabulary(candidate.vocabulary_id, vocabularies)
                candidate.matched_vocabulary = preferred
                if len(vocabularies) > 1:
                    candidate.alternatives = sorted(vocabularies - {preferred})
            else:
                # Not in the vocabulary: never call it "explicit", even when a
                # label sat next to it. Agents should treat these as suspicions.
                candidate.confidence = "unverified"

    kept = [c for c in raw if include_unverified or c.verified]
    codes = _deduplicate(kept)
    if not codes:
        notes.append("No codes matched. Check that the text contains code list(s) with "
                     "vocabulary labels, or pass raw codes to /map instead.")
    return ExtractionResult(
        codes=codes, text_length=len(text), cues=cues, notes=notes
    )


def _pick_vocabulary(preferred: str | None, vocabularies: set[str]) -> str:
    if preferred in vocabularies:
        return preferred
    return sorted(vocabularies, key=lambda v: (_VOCAB_PRIORITY.get(v, 99), v))[0]


def _deduplicate(candidates: list[CodeCandidate]) -> list[CodeCandidate]:
    """Collapse the same code (and dotted variants) to one candidate.

    The key is the vocabulary the lookup matched (when verified) plus the
    undotted code, so ``250.0`` and ``250.00`` in ICD-9-CM are one concept while
    the same digits in two vocabularies stay separate.
    """
    groups: dict[tuple[str, str], list[CodeCandidate]] = {}
    for candidate in candidates:
        # The key must not depend on whether verification ran: use the vocabulary
        # the lookup confirmed when there is one, else the shape-derived one.
        vocab = (candidate.matched_vocabulary or candidate.vocabulary_id or "").strip().upper()
        compact = candidate.code.replace(".", "").strip().upper()
        groups.setdefault((vocab, compact), []).append(candidate)

    result: list[CodeCandidate] = []
    for group in groups.values():
        # Prefer the spelling the vocabulary confirmed, then the longest spelling
        # (250.00 over 250.0), then the first occurrence.
        group.sort(key=lambda c: (0 if c.verified else 1, -len(c.code), c.start))
        best = group[0]
        spellings = sorted({c.code for c in group}, key=lambda s: (-len(s), s))
        best.alternatives = sorted(
            {a for c in group for a in c.alternatives} | (set(spellings) - {best.code})
        )
        best.appearances = len(group)
        result.append(best)
    result.sort(key=lambda c: c.start)
    return result


def merge_codes(*groups: Iterable[str]) -> list[str]:
    """Merge code lists case-insensitively, preserving first-seen order."""
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for code in group:
            key = code.strip().upper()
            if key and key not in seen:
                seen.add(key)
                merged.append(code.strip())
    return merged
