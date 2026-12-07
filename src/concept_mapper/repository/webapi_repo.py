"""Vocabulary repository implemented entirely over ATLAS WebAPI.

This is the "WebAPI only" mode: no PostgreSQL, no DuckDB, no Athena download.
It needs one WebAPI URL and an API key, which is what a hosted deployment
(and a user pointing the tool at any ATLAS instance) actually has.

Endpoints used
--------------
``GET  /vocabulary/{source}/search?query=``
    Concept search. Returns concept codes and names.
``POST /vocabulary/{source}/lookup/sourcecodes``
    Codes to concepts, used to resolve input codes.
``GET  /vocabulary/{source}/concept/{id}/related``
    Relationship neighbourhood of a concept. ``Non-standard to Standard map``
    entries are the "Maps to" step, which is how a source code reaches its
    standard concept; ``Is a`` gives the hierarchy parents.
``POST /vocabulary/{source}/lookup/mapped``
    Reverse mapping: every source concept that maps to a standard concept. This
    is what surfaces sibling codes and over-breadth.
``GET  /vocabulary/{source}/concept/{id}/descendants``
    Hierarchy below a standard concept.
``POST /vocabulary/{source}/conceptRecordCount`` (via ohdsi-atlas-client)
    Achilles counts, when the source has run Achilles.

Known limit: WebAPI has no general regex search, so wildcard code entries are
expanded by paging ``/search`` instead of a regex query. That is slower for
broad patterns and is capped to stay responsive.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from concept_mapper.models import ConceptRow, RelationshipRow, ReverseMapRow
from concept_mapper.repository.base import VocabularyRepository

_MAPS_TO = "Non-standard to Standard map"
_MAPS_TO_REVERSE = "Standard to Non-standard map"
_IS_A = "Is a"

_CONCEPT_KEYS = (
    "CONCEPT_ID",
    "CONCEPT_NAME",
    "STANDARD_CONCEPT",
    "INVALID_REASON",
    "CONCEPT_CODE",
    "DOMAIN_ID",
    "VOCABULARY_ID",
    "CONCEPT_CLASS_ID",
)


def _relationship_names(item: dict) -> list[str]:
    return [r.get("RELATIONSHIP_NAME", "") for r in item.get("RELATIONSHIPS", []) or []]


def _row(item: dict) -> ConceptRow:
    return ConceptRow(
        concept_id=int(item["CONCEPT_ID"]),
        concept_name=str(item.get("CONCEPT_NAME") or ""),
        concept_code=str(item.get("CONCEPT_CODE") or ""),
        vocabulary_id=str(item.get("VOCABULARY_ID") or ""),
        domain_id=str(item.get("DOMAIN_ID") or ""),
        concept_class_id=str(item.get("CONCEPT_CLASS_ID") or ""),
        standard_concept=item.get("STANDARD_CONCEPT") or None,
        invalid_reason=item.get("INVALID_REASON") or None,
    )


def _is_maps_to(item: dict) -> bool:
    """A relationship from a non-standard concept to a standard one."""
    return item.get("STANDARD_CONCEPT") == "S" and any(
        name.startswith(_MAPS_TO) for name in _relationship_names(item)
    )


class WebApiRepository(VocabularyRepository):
    """Vocabulary access through one ATLAS WebAPI source.

    Args:
        client: A connected ``ohdsi_atlas_client.Atlas``.
        source_key: ATLAS source key whose vocabulary daimon is used.
        page_size: Concepts requested per search page.
        max_search_pages: Cap for wildcard expansion (``page_size * pages``
            concepts at most), so a broad pattern cannot hang the app.
        request_budget: Maximum WebAPI calls a single bulk operation may make.
            Mapping one code needs a handful of calls; this stops pathological
            inputs from making thousands of requests.
    """

    supports_ancestors = True

    def __init__(
        self,
        client: Any,
        source_key: str,
        *,
        page_size: int = 200,
        max_search_pages: int = 10,
        request_budget: int = 400,
    ):
        self._client = client
        self.source_key = source_key
        self.page_size = page_size
        self.max_search_pages = max_search_pages
        self.request_budget = request_budget
        self._related_cache: dict[int, list[dict]] = {}
        self._mapped_cache: dict[int, list[dict]] = {}
        self._concept_cache: dict[int, ConceptRow] = {}
        self.calls = 0

    # -- transport ---------------------------------------------------------

    def _get(self, path: str, **params: Any) -> Any:
        self.calls += 1
        return self._client.request("GET", path, params=params or None)

    def _post(self, path: str, body: Any) -> Any:
        self.calls += 1
        return self._client.request("POST", path, json=body)

    def _related(self, concept_id: int) -> list[dict]:
        if concept_id not in self._related_cache:
            payload = self._get(f"/vocabulary/{self.source_key}/concept/{concept_id}/related")
            self._related_cache[concept_id] = list(payload or [])
        return self._related_cache[concept_id]

    def _mapped(self, concept_id: int) -> list[dict]:
        """Source concepts that map to this standard concept (reverse Maps to)."""
        if concept_id not in self._mapped_cache:
            payload = self._post(
                f"/vocabulary/{self.source_key}/lookup/mapped", [int(concept_id)]
            )
            self._mapped_cache[concept_id] = [
                item for item in (payload or []) if item.get("CONCEPT_ID") != concept_id
            ]
        return self._mapped_cache[concept_id]

    def _search(self, query: str, rows: int | None = None) -> list[dict]:
        return list(
            self._get(
                f"/vocabulary/{self.source_key}/search",
                query=query,
                rows=rows or self.page_size,
            )
            or []
        )

    # -- VocabularyRepository protocol -------------------------------------

    def _table(self, name: str, catalog: str | None = None, schema: str | None = None) -> str:
        return name

    def _fetch(self, sql: str) -> list[dict]:  # pragma: no cover - not used
        raise NotImplementedError("WebApiRepository does not execute SQL")

    def close(self) -> None:
        self._related_cache.clear()
        self._mapped_cache.clear()
        self._concept_cache.clear()

    #: Concept-level search is text based on WebAPI; there is no regex endpoint.
    _keyword_columns: tuple[str, ...] = ()

    def find_concepts(
        self, compact_codes: list[str], vocabularies: list[str]
    ) -> list[ConceptRow]:
        """Resolve codes to concepts.

        ``/lookup/sourcecodes`` matches on the stored ``concept_code``, so both
        the dotted and undotted spellings are tried. Codes are matched loosely
        on the compact form afterwards, which mirrors the SQL backends.
        """
        if not compact_codes or not vocabularies:
            return []
        wanted = {v for v in vocabularies}
        spelling: dict[str, set[str]] = defaultdict(set)
        for compact in compact_codes:
            spelling[compact].add(compact)
            # E11.9 / 250.00 style: underscore marker for "insert a dot after
            # this position" is not knowable, so try the common 3- and 4-digit
            # splits (250.00, E11.9, C01.9) as well as the raw code.
            if len(compact) > 3 and compact[:3].isdigit():
                spelling[compact].add(f"{compact[:3]}.{compact[3:]}")
            if len(compact) > 3 and compact[0].isalpha() and compact[1:3].isdigit():
                spelling[compact].add(f"{compact[:3]}.{compact[3:]}")
        queries: list[str] = []
        seen: set[str] = set()
        for variants in spelling.values():
            for variant in variants:
                if variant not in seen:
                    seen.add(variant)
                    queries.append(variant)
        payload = self._post(
            f"/vocabulary/{self.source_key}/lookup/sourcecodes", queries
        )
        rows: list[ConceptRow] = []
        for item in payload or []:
            if item.get("VOCABULARY_ID") not in wanted:
                continue
            rows.append(_row(item))
        return rows

    def find_concepts_by_regex(
        self, pattern: str, vocabularies: list[str]
    ) -> list[ConceptRow]:
        """Expand a wildcard/regex entry by paging the text search.

        WebAPI has no regex search, so the literal prefix of the pattern is used
        as the query and results are filtered locally. Only a bounded number of
        pages is fetched.
        """
        literal = re.split(r"[.^$*+?\[\]{}()|\\]", pattern)
        prefix = next((part for part in literal if part), "")
        if len(prefix) < 2:
            return []
        wanted = set(vocabularies)
        # /search has no offset, so repeat calls return the same head of the
        # list: one call per page size is the best available and halves the cost.
        hits = self._search(prefix, rows=self.page_size)
        rows = [
            _row(item)
            for item in hits
            if item.get("VOCABULARY_ID") in wanted
            and re.search(pattern, str(item.get("CONCEPT_CODE") or ""), re.IGNORECASE)
        ]
        deduped: dict[int, ConceptRow] = {r.concept_id: r for r in rows}
        return sorted(deduped.values(), key=lambda r: r.concept_code)

    def search_by_text(self, text: str, limit: int = 50) -> list[ConceptRow]:
        """Free-text concept search (names), for the explorer's search box."""
        if not text.strip():
            return []
        return [_row(h) for h in self._search(text.strip(), rows=limit)][:limit]

    def find_concepts_by_keyword(
        self, pattern: str, vocabularies: list[str], limit: int = 50
    ) -> list[ConceptRow]:
        """Name search: the words of an anchored regex become a query.

        The callers build an anchored regex such as ``^type.*2.*diabetes$``;
        WebAPI needs the plain words, so unescape and drop the anchors first.
        """
        # The caller anchors the regex ("^type.*2.*diabetes$") and escapes it;
        # WebAPI wants the plain words, so strip escapes and split on punctuation.
        cleaned = pattern.replace("\\", "")
        words = [w for w in re.split(r"[^A-Za-z0-9]+", cleaned) if len(w) > 2]
        if not words:
            return []
        wanted = set(vocabularies)
        hits = self._search(" ".join(words[:6]), rows=limit)
        return [_row(h) for h in hits if h.get("VOCABULARY_ID") in wanted][:limit]

    def find_concepts_by_name(
        self, pattern: str, vocabularies: list[str], limit: int = 50
    ) -> list[ConceptRow]:
        return self.find_concepts_by_keyword(pattern, vocabularies, limit)

    def get_concepts(self, concept_ids: list[int]) -> dict[int, ConceptRow]:
        if not concept_ids:
            return {}
        ids = sorted({int(i) for i in concept_ids})
        missing = [i for i in ids if i not in self._concept_cache]
        for start in range(0, len(missing), 100):
            batch = missing[start : start + 100]
            payload = self._post(
                f"/vocabulary/{self.source_key}/lookup/identifiers", batch
            )
            for item in payload or []:
                row = _row(item)
                self._concept_cache[row.concept_id] = row
        return {i: self._concept_cache[i] for i in ids if i in self._concept_cache}

    def get_relationships(
        self, concept_ids: list[int], relationship_ids: list[str]
    ) -> list[RelationshipRow]:
        """Relationships for these concepts, as ``concept_id_1 -> concept_id_2``.

        ``/related`` reports a concept's neighbours with a direction caption;
        only ``Maps to`` (non-standard -> standard) is modelled here because that
        is what the mapping engine chases.
        """
        if not concept_ids:
            return []
        wanted_maps_to = any(r.lower().startswith("maps to") for r in relationship_ids)
        rows: list[RelationshipRow] = []
        for concept_id in {int(i) for i in concept_ids}:
            for item in self._related(concept_id):
                names = _relationship_names(item)
                if wanted_maps_to and _is_maps_to(item):
                    rows.append(
                        RelationshipRow(
                            concept_id_1=concept_id,
                            concept_id_2=int(item["CONCEPT_ID"]),
                            relationship_id="Maps to",
                        )
                    )
                    continue
                if _IS_A in names:
                    rows.append(
                        RelationshipRow(
                            concept_id_1=concept_id,
                            concept_id_2=int(item["CONCEPT_ID"]),
                            relationship_id="Is a",
                        )
                    )
        return rows

    def reverse_maps_to(
        self,
        standard_ids: list[int],
        vocabularies: list[str],
        target_vocabulary: str | None = None,
    ) -> list[ReverseMapRow]:
        """Every source concept that maps to these standard concepts."""
        if not standard_ids or not vocabularies:
            return []
        wanted = set(vocabularies)
        rows: list[ReverseMapRow] = []
        for standard_id in {int(i) for i in standard_ids}:
            if self.calls > self.request_budget:
                break
            for item in self._mapped(standard_id):
                if item.get("VOCABULARY_ID") not in wanted:
                    continue
                rows.append(
                    ReverseMapRow(
                        standard_concept_id=standard_id,
                        source_concept_id=int(item["CONCEPT_ID"]),
                        source_concept_code=str(item.get("CONCEPT_CODE") or ""),
                        source_concept_name=str(item.get("CONCEPT_NAME") or ""),
                        source_vocabulary_id=str(item.get("VOCABULARY_ID") or ""),
                    )
                )
        return rows

    def get_descendants(self, concept_ids: list[int]) -> dict[int, list[int]]:
        if not concept_ids:
            return {}
        result: dict[int, list[int]] = {}
        for concept_id in {int(i) for i in concept_ids}:
            if self.calls > self.request_budget:
                break
            payload = self._get(
                f"/vocabulary/{self.source_key}/concept/{concept_id}/descendants"
            )
            result[concept_id] = [
                int(item["CONCEPT_ID"])
                for item in (payload or [])
                if int(item.get("CONCEPT_ID") or 0) != concept_id
            ]
        return result

    def count_in_table(
        self,
        table: str,
        concept_column: str,
        concept_ids: list[int],
        catalog: str | None = None,
        schema: str | None = None,
    ) -> dict[int, int]:
        """Record counts from the Achilles results cache.

        WebAPI exposes ``conceptRecordCount``; all four values are record count,
        descendant record count, person count and descendant person count. Only
        the record count is returned here (the CDM table is implied by WebAPI).
        """
        if not concept_ids:
            return {}
        counts: dict[int, int] = {}
        ids = sorted({int(i) for i in concept_ids})
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            payload = self._post(
                f"/cdmresults/{self.source_key}/conceptRecordCount", batch
            )
            for entry in payload or []:
                for key, values in entry.items():
                    try:
                        concept_id = int(key)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(values, list) and values:
                        counts[concept_id] = int(values[0] or 0)
        return counts

    def with_atlas_counts(self) -> WebApiRepository:
        """Self-reference so the service can attach Achilles counts."""
        return self
