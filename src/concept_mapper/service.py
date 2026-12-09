"""One service object that does everything an explorer or agent needs.

The CLI, the FastAPI endpoints and the Streamlit explorer all call this class so
that "map these codes", "build a concept set", "export to ATLAS" and "extract
codes from a document" behave identically everywhere.

Agent flow::

    from concept_mapper.service import ConceptMapService

    svc = ConceptMapService.from_env()
    found = svc.extract(text)                                  # codes + evidence
    page = svc.map_codes(found.code_strings, ...)              # mapping + counts
    doc = svc.build_concept_set(page.result, name="T2DM")       # Circe concept set
    svc.export_to_atlas(doc, source_key="EUNOMIA", create=True)

Every method returns plain JSON-serialisable data, so an LLM agent can read the
responses without a second schema; :meth:`ConceptMapService.capabilities` and
:meth:`ConceptMapService.tool_schema` describe the HTTP surface for prompt use.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from concept_mapper.codes import (
    candidate_compact_codes,
    compact_code,
    is_pattern,
    pattern_to_regex,
    validate_vocabulary,
)
from concept_mapper.config import DEFAULT_SOURCE_VOCABULARIES
from concept_mapper.counts import (
    AthenaCountProvider,
    AtlasCountProvider,
    CachedTablesCountProvider,
    CdmCountProvider,
    CountBatch,
    CountRequest,
)
from concept_mapper.extraction import ExtractionResult, extract_codes
from concept_mapper.mapping import map_codes
from concept_mapper.models import (
    MappingResult,
    SourceConceptCount,
    StandardConcept,
    ValidationReport,
)
from concept_mapper.output.concept_set import build_concept_set
from concept_mapper.repository.base import VocabularyRepository

logger = logging.getLogger("concept_mapper.service")

_STANDARD_CAPTION = {"S": "Standard", "C": "Classification"}
_INVALID_CAPTION = {"D": "Deprecated", "U": "Updated"}

DEFAULT_PAGE_SIZE = 50


class ServiceError(RuntimeError):
    """A request that cannot be served (bad input, missing configuration)."""


@dataclass
class MapOptions:
    """Parameters shared by the map / concept-set / extract operations."""

    vocabularies: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCE_VOCABULARIES))
    target_vocabulary: str | None = "SNOMED"
    domains: list[str] = field(default_factory=list)
    include_descendants: bool = False
    exclude_codes: list[str] = field(default_factory=list)
    overbroad_policy: str = "flag"  # flag | exclude | keep
    count_mode: str = "auto"  # auto | cdm | atlas | none


@dataclass
class MapPage:
    """A page of standard concepts plus the whole-match facts an agent needs."""

    result: MappingResult
    standard_rows: list[dict]
    total: int
    offset: int
    limit: int
    counts: dict

    def as_dict(self) -> dict:
        return {
            "summary": self.counts["summary"],
            "source_matches": self.counts["source_matches"],
            "standard_concepts": self.standard_rows,
            "standard_concept_total": self.total,
            "offset": self.offset,
            "limit": self.limit,
            "count_provenance": self.counts["count_provenance"],
            "value_concepts": self.counts["value_concepts"],
        }


@dataclass
class ConceptDocument:
    """A concept set plus the evidence that produced it."""

    name: str
    expression: dict
    mapping: dict
    validation: dict
    counts: dict
    notes: list[str] = field(default_factory=list)
    concept_ids: list[int] = field(default_factory=list)
    excluded_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "concept_set": self.expression,
            "concept_ids": self.concept_ids,
            "excluded_concept_ids": self.excluded_ids,
            "mapping": self.mapping,
            "validation": self.validation,
            "counts": self.counts,
            "notes": self.notes,
        }


class ConceptMapService:
    """Mapping, validation, counting, concept-set building and ATLAS export.

    Args:
        repo: Vocabulary repository (DuckDB, Postgres or Athena CSVs).
        cdm_provider: Counts from an OMOP CDM, or ``None``.
        source_cache: A :class:`CachedTablesCountProvider` with pre-computed
            per-concept and per-source-code counts, or ``None``.
        atlas_provider: Counts from ATLAS' Achilles cache, or ``None``.
        athena_provider: Athena vocabulary-wide counts, or ``None``.
        source_label: Label for the count provenance, e.g. ``"SYNTHEA10K"``.
        atlas: Connected ``ohdsi_atlas_client.Atlas`` for concept-set export.
        default_source_key: ATLAS source key for counts and concept sets.
        cache_ttl: Seconds to cache identical mapping requests (0 disables).
    """

    def __init__(
        self,
        repo: VocabularyRepository,
        *,
        cdm_provider: Any | None = None,
        source_cache: CachedTablesCountProvider | None = None,
        atlas_provider: AtlasCountProvider | None = None,
        athena_provider: AthenaCountProvider | None = None,
        source_label: str = "cdm",
        atlas: Any | None = None,
        default_source_key: str | None = None,
        cache_ttl: int = 300,
    ):
        self.repo = repo
        self.cdm_provider = cdm_provider
        self.source_cache = source_cache
        self.atlas_provider = atlas_provider
        self.athena_provider = athena_provider
        self.source_label = source_label
        self.atlas = atlas
        self.default_source_key = default_source_key or (
            os.environ.get("CONCEPT_MAPPER_ATLAS_SOURCE_KEY") or None
        )
        self.cache_ttl = cache_ttl
        self._cache: dict[str, tuple[float, MappingResult]] = {}

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    def from_env(cls, **overrides: Any) -> ConceptMapService:
        """Build a service from ``CONCEPT_MAPPER_*`` environment variables.

        ============================  ==================================================
        ``CONCEPT_MAPPER_BACKEND``    ``athena_csv`` (default), ``postgres``, ``duckdb``
        ``CONCEPT_MAPPER_VOCAB_SCHEMA``  vocabulary schema (``vocab``)
        ``DATABASE_URL``              PostgreSQL DSN (``postgres`` backend)
        ``CONCEPT_MAPPER_CDM_SCHEMA`` CDM schema for live counts (empty disables)
        ``CONCEPT_MAPPER_SOURCE_CACHE`` DuckDB file from ``concept-mapper extract``
        ``CONCEPT_MAPPER_ATHENA_DIR`` Athena CSV directory (``athena_csv``)
        ``CONCEPT_MAPPER_ATHENA_DB``  DuckDB cache file for the Athena bundle
        ``CONCEPT_MAPPER_CSV_DIR``    small local CSV dir (``duckdb`` backend)
        ``OHDSI_ATLAS_URL``           ATLAS or WebAPI URL
        ``OHDSI_ATLAS_CLIENT_API_KEY`` API key for ohdsi-atlas-client
        ``CONCEPT_MAPPER_ATLAS_SOURCE_KEY`` source for counts + concept sets
        ``CONCEPT_MAPPER_ATLAS_SOURCE_KEY`` ATLAS source key (default: first source)
        ``CONCEPT_MAPPER_COUNTS``     ``auto`` | ``cache`` | ``cdm`` | ``atlas`` | ``none``

        With only ``OHDSI_ATLAS_URL`` and ``OHDSI_ATLAS_CLIENT_API_KEY`` set, the
        service runs in WebAPI-only mode: no database and no pre-computed cache.
        ============================  ==================================================
        """
        env = os.environ
        backend = (overrides.get("backend") or env.get("CONCEPT_MAPPER_BACKEND", "")).lower()
        vocab_schema = overrides.get(
            "vocab_schema", env.get("CONCEPT_MAPPER_VOCAB_SCHEMA", "vocab")
        )
        cdm_schema = overrides.get("cdm_schema", env.get("CONCEPT_MAPPER_CDM_SCHEMA", ""))
        cache_path = overrides.get("source_cache", env.get("CONCEPT_MAPPER_SOURCE_CACHE", ""))
        mode = (overrides.get("counts") or env.get("CONCEPT_MAPPER_COUNTS", "auto")).lower()
        dsn = overrides.get("dsn") or env.get("DATABASE_URL")

        # WebAPI-only mode: one ATLAS URL and API key is a complete configuration.
        # This is checked first because it is what a hosted deployment has.
        atlas_url = (overrides.get("atlas_url") or env.get("OHDSI_ATLAS_URL") or "").strip()
        if not backend:
            if dsn:
                backend = "postgres"
            elif atlas_url:
                backend = "webapi"
            elif env.get("CONCEPT_MAPPER_CSV_DIR"):
                backend = "duckdb"
            else:
                backend = "athena_csv"

        if backend == "postgres":
            from concept_mapper.repository import PostgresRepository

            if not dsn:
                raise ServiceError(
                    "The postgres backend needs DATABASE_URL "
                    "(postgresql://user:pass@host:5432/db)."
                )
            repo: VocabularyRepository = PostgresRepository(dsn, vocab_schema or None)
        elif backend == "athena_csv":
            from concept_mapper.repository import AthenaCsvRepository

            athena_dir = overrides.get("athena_dir") or env.get("CONCEPT_MAPPER_ATHENA_DIR")
            athena_db = overrides.get("athena_db") or env.get(
                "CONCEPT_MAPPER_ATHENA_DB", "athena.duckdb"
            )
            if not athena_dir and not os.path.exists(athena_db):
                raise ServiceError(
                    "No vocabulary configured. The simplest setup is WebAPI only: "
                    "export OHDSI_ATLAS_URL=https://atlas.example.org and "
                    "OHDSI_ATLAS_CLIENT_API_KEY=... (plus optional "
                    "CONCEPT_MAPPER_ATLAS_SOURCE_KEY). Alternatively set DATABASE_URL for "
                    "an OMOP database, CONCEPT_MAPPER_ATHENA_DIR for an Athena download, "
                    "or CONCEPT_MAPPER_CSV_DIR for a small CSV directory."
                )
            repo = AthenaCsvRepository(athena_db, athena_dir)
        elif backend == "duckdb":
            from concept_mapper.repository import DuckDBRepository

            repo = DuckDBRepository(
                csv_dir=overrides.get("csv_dir") or env.get("CONCEPT_MAPPER_CSV_DIR"),
                db_path=overrides.get("db_path"),
            )
        elif backend == "webapi":
            from concept_mapper.atlas import AtlasGateway
            from concept_mapper.repository import WebApiRepository

            gateway = AtlasGateway(url=atlas_url)
            if gateway.client is None:
                raise ServiceError(
                    "OHDSI_ATLAS_URL is set but ohdsi-atlas-client is not installed "
                    "(pip install concept-mapper[webapi])."
                )
            source_key = (
                overrides.get("source_key")
                or env.get("CONCEPT_MAPPER_ATLAS_SOURCE_KEY")
                or ""
            )
            if not source_key:
                try:
                    keys = [s.source_key for s in gateway.client.sources.list()]
                except Exception as exc:
                    raise ServiceError(
                        "Could not list ATLAS sources; set CONCEPT_MAPPER_ATLAS_SOURCE_KEY "
                        f"and check OHDSI_ATLAS_CLIENT_API_KEY. ({exc})"
                    ) from exc
                source_key = next(
                    (k for k in keys if k and k.upper().startswith("SYNTHEA")),
                    keys[0] if keys else "",
                )
            repo = WebApiRepository(gateway.client, source_key)
        else:
            raise ServiceError(f"Unknown backend {backend!r}")

        service = cls(repo)
        if backend == "webapi":
            service.atlas = gateway.client
            service.default_source_key = repo.source_key
            # Counts come from the Achilles cache through WebAPI; they are zero
            # when Achilles has not run for the source, and the provider says so.
            service.atlas_provider = AtlasCountProvider(gateway.client, repo.source_key)
        if cache_path:
            service.use_source_cache(cache_path)
        if mode in {"auto", "cdm"} and cdm_schema and backend == "postgres":
            service.cdm_provider = CdmCountProvider(repo, cdm_schema)
            if not cache_path:
                service.source_label = f"CDM {cdm_schema}"
        if getattr(repo, "has_athena_counts", False):
            service.athena_provider = AthenaCountProvider(repo)
        if mode in {"auto", "atlas"}:
            try:
                service.configure_atlas()
            except Exception as exc:  # pragma: no cover - deployment dependent
                logger.info("ATLAS not configured: %s", exc)
        if not source_label_available(service):
            logger.warning("concept-mapper started with no count source configured")
        return service

    def use_source_cache(self, path: str) -> None:
        """Attach the pre-computed counts file built by ``concept-mapper extract``."""
        if not os.path.exists(path):
            raise ServiceError(f"Source cache not found: {path}")
        self.source_cache = CachedTablesCountProvider(path, source_label=_cache_label(path))
        self.source_label = self.source_cache.source_label
        logger.info("Using pre-computed source counts from %s (%s)", path, self.source_label)

    def configure_atlas(
        self,
        url: str | None = None,
        api_key: str | None = None,
        source_key: str | None = None,
    ) -> bool:
        """Connect ohdsi-atlas-client; returns True when ATLAS is reachable."""
        from concept_mapper.atlas import AtlasGateway

        gateway = AtlasGateway(url=url, api_key=api_key)
        if gateway.client is None:
            return False
        if source_key:
            self.default_source_key = source_key
        self.atlas = gateway.client
        if self.default_source_key:
            self.atlas_provider = AtlasCountProvider(self.atlas, self.default_source_key)
        return True

    def status(self) -> dict:
        """What the service is connected to (safe to show in a UI or log)."""
        atlas = None
        if self.atlas is not None:
            try:
                from concept_mapper.atlas import atlas_ui_url

                atlas = {
                    "url": getattr(self.atlas, "api_url", None),
                    "atlas_url": atlas_ui_url(self.atlas),
                    "version": getattr(self.atlas, "version", None),
                    "authenticated": bool(getattr(self.atlas, "api_key", None)),
                    "default_source": self.default_source_key,
                    "sources": [s.source_key for s in self.atlas.sources.list()]
                    if getattr(self.atlas, "api_key", None)
                    else [],
                }
            except Exception as exc:
                atlas = {"error": str(exc)[:300]}
        return {
            "backend": type(self.repo).__name__,
            "vocabulary_schema": getattr(self.repo, "schema", None),
            "counts": {
                "source_cache": self.source_cache.source_label if self.source_cache else None,
                "live_cdm": self.cdm_provider.name if self.cdm_provider else None,
                "atlas": self.atlas_provider.name if self.atlas_provider else None,
                "athena": self.athena_provider.name if self.athena_provider else None,
            },
            "atlas": atlas,
        }

    def close(self) -> None:
        for obj in (self.repo, self.source_cache):
            close = getattr(obj, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # pragma: no cover
                    pass

    def __enter__(self) -> ConceptMapService:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------

    def _cache_key(self, codes: list[str], options: MapOptions) -> str:
        payload = "|".join(
            [
                ",".join(sorted(codes)),
                ",".join(options.vocabularies),
                str(options.target_vocabulary),
                ",".join(options.domains),
            ]
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def map_codes(
        self,
        codes: Iterable[str],
        options: MapOptions | None = None,
        *,
        with_counts: bool = True,
        use_cache: bool = True,
    ) -> MappingResult:
        """Map source codes to standard concepts (counts attached by default)."""
        options = self._options(options)
        clean = [c.strip() for c in codes if c and c.strip()]
        if not clean:
            raise ServiceError("No codes supplied.")
        # Only fully-enriched results are cached: a with_counts=False request must
        # never be served (or stored) as if it had counts and over-breadth.
        key = self._cache_key(clean, options) if with_counts else ""
        if key and use_cache and self.cache_ttl:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < self.cache_ttl:
                return hit[1]
        try:
            result = map_codes(
                self.repo,
                clean,
                options.vocabularies,
                options.target_vocabulary,
                options.domains or None,
            )
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        if with_counts:
            self.attach_counts(result)
        if key and self.cache_ttl:
            if len(self._cache) > 512:
                self._cache.clear()
            self._cache[key] = (time.time(), result)
        return result

    def _options(self, options: MapOptions | None) -> MapOptions:
        options = options or MapOptions()
        try:
            options.vocabularies = [validate_vocabulary(v) for v in options.vocabularies]
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        return options

    def attach_counts(self, result: MappingResult) -> MappingResult:
        """Attach record/person counts and reverse-mapped source counts."""
        if not result.standard_ids:
            result.count_source = None
            return result
        standard_domain = {
            cid: sc.concept.domain_id for cid, sc in result.standard_concepts.items()
        }
        source_domain: dict[int, str] = {}
        resolve_ids: dict[int, list[int]] = {}
        for match in result.source_matches:
            if match.source_concept is None:
                continue
            for sid in match.source_concept_ids or [match.source_concept.concept_id]:
                source_domain[sid] = match.source_concept.domain_id
                resolve_ids.setdefault(sid, []).extend(match.standard_concept_ids)

        request = CountRequest(
            standard_ids=result.standard_ids,
            standard_domain=standard_domain,
            source_domain=source_domain,
            resolve_ids=resolve_ids,
        )
        notes: list[str] = []
        standard_batch, source_batch = CountBatch(), CountBatch()
        if self.source_cache is not None:
            standard_batch = self.source_cache.counts(request)
            source_batch = self.source_cache.source_counts(request)
            count_source = f"pre-computed: {self.source_label}"
        elif self.cdm_provider is not None:
            standard_batch = self.cdm_provider.counts(request)
            persons = getattr(self.cdm_provider, "persons", None)
            if callable(persons):
                standard_batch = standard_batch.merge(persons(request))
            source_batch = self.cdm_provider.source_counts(request)
            count_source = self.source_label
        elif self.atlas_provider is not None:
            standard_batch = self.atlas_provider.counts(request)
            count_source = f"ATLAS Achilles cache ({self.default_source_key})"
        elif self.athena_provider is not None:
            standard_batch = self.athena_provider.counts(request)
            count_source = "Athena vocabulary-wide counts (not this CDM)"
        else:
            count_source = None
            notes.append(
                "No count source configured. Set CONCEPT_MAPPER_SOURCE_CACHE to the file "
                "built by 'concept-mapper extract', or DATABASE_URL + CONCEPT_MAPPER_CDM_SCHEMA "
                "for live CDM counts."
            )

        for concept_id, standard in result.standard_concepts.items():
            metrics = standard_batch.get(concept_id)
            standard.record_count = metrics.records
            standard.person_count = metrics.persons
            standard.descendant_record_count = metrics.descendant_records

        for match in result.source_matches:
            if match.source_concept is None:
                continue
            ids = match.source_concept_ids or [match.source_concept.concept_id]
            values = [source_batch.get(cid).records for cid in ids]
            match.source_record_count = (
                None if all(v is None for v in values) else sum(v or 0 for v in values)
            )

        self._attach_source_counts_bulk(result)
        result.count_notes.extend(notes + standard_batch.notes + source_batch.notes)
        result.count_source = count_source
        return result

    def _attach_source_counts_bulk(self, result: MappingResult) -> None:
        """List every source code mapping to each standard concept.

        Uses the pre-computed index when present (milliseconds) and falls back to
        one reverse-mapping query over the vocabulary otherwise.
        """
        if not result.standard_ids:
            return
        for standard in result.standard_concepts.values():
            standard.source_counts = []
            standard.extra_source_codes = []
        rows_by_standard: dict[int, list[dict]] = {}
        if self.source_cache is not None:
            rows_by_standard = self.source_cache.source_rows(result.standard_ids)
        else:
            vocabularies = result.source_vocabularies or list(DEFAULT_SOURCE_VOCABULARIES)
            reverse = self.repo.reverse_maps_to(
                result.standard_ids, vocabularies, result.target_vocabulary
            )
            for row in reverse:
                rows_by_standard.setdefault(row.standard_concept_id, []).append(
                    {
                        "concept_id": row.source_concept_id,
                        "concept_code": row.source_concept_code,
                        "concept_name": row.source_concept_name,
                        "vocabulary_id": row.source_vocabulary_id,
                        "records": None,
                        "persons": None,
                    }
                )
        input_ids = {cid for m in result.source_matches for cid in m.source_concept_ids}
        logger.debug(
            "source index: %s rows for %s standards; input ids %s",
            {k: len(v) for k, v in rows_by_standard.items()},
            len(result.standard_ids),
            sorted(input_ids)[:5],
        )
        input_codes = {
            compact_code(m.matched_code) for m in result.source_matches if m.matched_code
        }
        for concept_id, rows in rows_by_standard.items():
            standard = result.standard_concepts.get(concept_id)
            if standard is None:
                continue
            standard.source_counts = [
                SourceConceptCount(
                    concept_id=int(row["concept_id"]),
                    concept_code=str(row["concept_code"] or ""),
                    concept_name=str(row["concept_name"] or ""),
                    vocabulary_id=str(row["vocabulary_id"] or ""),
                    record_count=row.get("records"),
                    in_input=int(row["concept_id"]) in input_ids,
                )
                for row in rows
            ]
            standard.extra_source_codes = sorted(
                {
                    str(row["concept_code"])
                    for row in rows
                    if compact_code(str(row["concept_code"])) not in input_codes
                }
            )
        for standard in result.standard_concepts.values():
            standard.source_counts.sort(
                key=lambda s: (-(s.record_count or 0), s.concept_code)
            )

    def map_codes_parallel(
        self,
        codes: Iterable[str],
        options: MapOptions | None = None,
        *,
        with_counts: bool = True,
        chunk_size: int = 40,
    ) -> MappingResult:
        """Map a large code list in chunks and merge the results.

        Only useful for the uncached path (a live CDM): the reverse ``Maps to``
        scan then runs on four connections at once instead of four times in a
        row. With the pre-computed cache the chunked path is no faster, so the
        plain call is used.
        """
        from concurrent.futures import ThreadPoolExecutor

        clean = [c.strip() for c in codes if c and c.strip()]
        if not clean:
            raise ServiceError("No codes supplied.")
        if (
            self.source_cache is not None
            or type(self.repo).__name__ != "PostgresRepository"
            or len(clean) <= chunk_size * 2
        ):
            return self.map_codes(clean, options, with_counts=with_counts)
        chunks = [clean[i : i + chunk_size] for i in range(0, len(clean), chunk_size)]
        with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
            results = list(
                pool.map(lambda c: self.map_codes(c, options, with_counts=with_counts), chunks)
            )
        return merge_results(results)

    def validate(
        self, result: MappingResult, options: MapOptions | None = None
    ) -> ValidationReport:
        """Coverage and over-breadth report for a mapping.

        ``extra_source_codes`` are already on each standard concept (from the
        pre-computed reverse index), so only the descendant suggestions need the
        vocabulary; that is one indexed ``concept_ancestor`` query per standard
        concept rather than another full reverse scan.
        """
        from concept_mapper.models import ValidationReport

        options = self._options(options)
        missed = result.missed
        added = list(result.overbroad)
        code_standard_ids: dict[str, set[int]] = defaultdict(set)
        for match in result.source_matches:
            code_standard_ids[match.input_code].update(match.standard_concept_ids)
        needs_review = [
            standard
            for standard in added
            if any(len(code_standard_ids[code]) <= 1 for code in standard.source_codes)
        ]
        review_ids = {s.concept.concept_id for s in needs_review}
        exclusions = [s for s in added if s.concept.concept_id not in review_ids]
        descendant_suggestions: dict[int, list] = {}
        if needs_review and getattr(self.repo, "supports_ancestors", False):
            desc_map = self.repo.get_descendants([s.concept.concept_id for s in needs_review])
            all_desc = sorted({d for ds in desc_map.values() for d in ds})
            desc_concepts = self.repo.get_concepts(all_desc)
            for standard in needs_review:
                descendant_suggestions[standard.concept.concept_id] = [
                    desc_concepts[d]
                    for d in desc_map.get(standard.concept.concept_id, [])
                    if d in desc_concepts
                    and desc_concepts[d].standard_concept == "S"
                    and (
                        not options.target_vocabulary
                        or desc_concepts[d].vocabulary_id == options.target_vocabulary
                    )
                ]
        return ValidationReport(
            result=result,
            missed=missed,
            added=added,
            exclusions=exclusions,
            needs_review=needs_review,
            descendant_suggestions=descendant_suggestions,
            overbroad_sources=_overbroad_sources(result),
        )

    # ------------------------------------------------------------------
    # Concept sets
    # ------------------------------------------------------------------

    def build_concept_set(
        self,
        result: MappingResult,
        *,
        name: str = "Concept set",
        description: str | None = None,
        options: MapOptions | None = None,
        report: ValidationReport | None = None,
        excluded_result: MappingResult | None = None,
        exclude_concepts: Iterable[int] = (),
        include_concepts: Iterable[int] = (),
    ) -> ConceptDocument:
        """Turn a mapping into an ATLAS-importable Circe ConceptSetExpression.

        ``options.overbroad_policy`` decides what happens to standard concepts
        that are broader than the input (they also map from codes you did not
        list):

        ``flag``
            keep them, and list them in the response for review (default);
        ``exclude``
            write them with ``isExcluded: true``;
        ``keep``
            keep them silently (they are still counted, just not flagged).
        """
        options = self._options(options)
        report = report or self.validate(result, options)
        if options.overbroad_policy == "exclude":
            # Only an explicit request removes concepts; otherwise an over-broad
            # concept is reported, never dropped, because dropping it silently
            # changes what the cohort counts.
            review = list(report.added)
        else:
            review = []
        expression = build_concept_set(result, review, excluded_result)
        items = {int(item["concept"]["CONCEPT_ID"]): item for item in expression["items"]}
        if options.include_descendants:
            for item in items.values():
                item["includeDescendants"] = True
        for concept_id in include_concepts:
            standard = result.standard_concepts.get(int(concept_id))
            if standard is not None:
                items[int(concept_id)] = {
                    "concept": _webapi_concept(standard.concept),
                    "isExcluded": False,
                    "includeDescendants": options.include_descendants,
                    "includeMapped": False,
                }
        for concept_id in exclude_concepts:
            item = items.get(int(concept_id))
            if item is not None:
                item["isExcluded"] = True
                continue
            standard = result.standard_concepts.get(int(concept_id))
            if standard is not None:
                items[int(concept_id)] = {
                    "concept": _webapi_concept(standard.concept),
                    "isExcluded": True,
                    "includeDescendants": options.include_descendants,
                    "includeMapped": False,
                }
        ordered = sorted(
            items.values(), key=lambda i: (i["isExcluded"], i["concept"]["CONCEPT_ID"])
        )
        expression = {"items": ordered}
        if description is None:
            description = (
                f"Built with concept-mapper from {len(result.source_matches)} source codes "
                f"({', '.join(options.vocabularies)} -> "
                f"{options.target_vocabulary or 'any vocabulary'})."
            )
        payload = self.map_payload(result)
        notes: list[str] = []
        if report.added and options.overbroad_policy != "exclude":
            notes.append(
                f"{len(report.added)} standard concept(s) are broader than the input codes: "
                "they also map from codes that were not listed, so they will count patients "
                "beyond what the codes describe. They are kept and listed with the other "
                "codes under 'validation.over_broad'; set overbroad_policy='exclude' to write "
                "them as excluded, or pass exclude_concepts to exclude chosen ids."
            )
        if not any(not item["isExcluded"] for item in ordered):
            notes.append(
                "Every concept in this set is excluded, so the set matches nothing. Remove "
                "exclusions or lower overbroad_policy before using it."
            )
        if report.missed:
            notes.append(f"{len(report.missed)} input code(s) did not map to a standard concept.")
        if result.count_notes:
            notes.extend(result.count_notes)
        return ConceptDocument(
            name=name,
            expression={"name": name, "description": description, **expression},
            mapping=payload,
            validation=self.validation_payload(report),
            counts=self.counts_payload(result),
            notes=notes,
            concept_ids=[i["concept"]["CONCEPT_ID"] for i in ordered if not i["isExcluded"]],
            excluded_ids=[i["concept"]["CONCEPT_ID"] for i in ordered if i["isExcluded"]],
        )

    def export_to_atlas(
        self,
        document: ConceptDocument | dict,
        *,
        source_key: str | None = None,
        create: bool = False,
        concept_set_id: int | None = None,
    ) -> dict:
        """Create (or update) the concept set in ATLAS through ohdsi-atlas-client.

        ``create=False`` is a dry run: it returns the payload plus pre-flight
        checks, which is what an agent should inspect before writing.
        """
        from concept_mapper.atlas import push_concept_set

        payload = document.as_dict() if isinstance(document, ConceptDocument) else document
        expression = payload.get("concept_set") or payload.get("expression") or payload
        name = payload.get("name") or expression.get("name") or "Concept set"
        return push_concept_set(
            self.atlas,
            name=name,
            description=expression.get("description"),
            expression=expression,
            source_key=source_key or self.default_source_key,
            create=create,
            concept_set_id=concept_set_id,
        )

    # ------------------------------------------------------------------
    # Extraction
    # ------------------------------------------------------------------

    def extract(
        self,
        text: str,
        *,
        vocabularies: Sequence[str] | None = None,
        require_cue: bool = False,
    ) -> ExtractionResult:
        """Extract source codes from free text, verified against the vocabulary."""
        return extract_codes(
            text,
            vocabularies or DEFAULT_SOURCE_VOCABULARIES,
            verify=self.verify_codes,
            require_cue=require_cue,
        )

    def verify_codes(self, pairs: Sequence[tuple[str, str]]) -> dict[str, set[str]]:
        """Which of these ``(code, vocabulary)`` pairs exist in the vocabulary?

        Codes match on the compact form so ``250.0`` and ``250.00`` both resolve
        to the same source concept.
        """
        compacts: dict[str, set[str]] = defaultdict(set)
        for code, _vocab in pairs:
            try:
                for candidate in candidate_compact_codes(code):
                    compacts[candidate].add(code.strip().upper())
            except ValueError:
                continue
        if not compacts:
            return {}
        rows = self.repo.find_concepts(sorted(compacts), list(DEFAULT_SOURCE_VOCABULARIES))
        found: dict[str, set[str]] = {}
        for row in rows:
            key = compact_code(row.concept_code)
            for original in compacts.get(key, ()):
                found.setdefault(original, set()).add(row.vocabulary_id)
        return found

    def extract_and_map(
        self,
        text: str,
        options: MapOptions | None = None,
        *,
        name: str = "Concept set from text",
        exclude_codes: Sequence[str] = (),
    ) -> dict:
        """Extract codes from text and turn them straight into a concept set."""
        options = self._options(options)
        extraction = self.extract(text, vocabularies=options.vocabularies)
        if not extraction.codes:
            return {
                "extraction": extraction.as_dict(),
                "concept_set": None,
                "notes": extraction.notes or ["No codes were extracted from the text."],
            }
        codes = [c.code for c in extraction.codes if c.code not in set(exclude_codes)]
        excluded = [c for c in exclude_codes if c]
        result = self.map_codes(codes, options)
        excluded_result = self.map_codes(excluded, options) if excluded else None
        doc = self.build_concept_set(
            result, name=name, options=options, excluded_result=excluded_result
        )
        if excluded_result is not None and excluded_result.standard_ids:
            doc.excluded_ids = sorted(
                set(doc.excluded_ids) | set(excluded_result.standard_ids)
            )
        return {
            "extraction": extraction.as_dict(),
            "concept_set": doc.as_dict(),
            "notes": doc.notes,
        }

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def standard_rows(self, result: MappingResult) -> list[dict]:
        rows = []
        for standard in result.standard_concepts.values():
            row = _concept_dict(standard.concept)
            row.update(
                {
                    "source_codes": standard.source_codes,
                    "extra_source_codes": standard.extra_source_codes[:100],
                    "extra_source_code_total": len(standard.extra_source_codes),
                    "overbroad": standard.is_overbroad,
                    "record_count": standard.record_count,
                    "person_count": standard.person_count,
                    "top_source_codes": [
                        {
                            "concept_code": s.concept_code,
                            "concept_name": s.concept_name,
                            "vocabulary_id": s.vocabulary_id,
                            "record_count": s.record_count,
                            "in_input": s.in_input,
                        }
                        for s in sorted(
                            standard.source_counts, key=lambda s: -(s.record_count or 0)
                        )[:10]
                    ],
                    "source_record_counts": [
                        {
                            "concept_code": s.concept_code,
                            "vocabulary_id": s.vocabulary_id,
                            "record_count": s.record_count,
                            "in_input": s.in_input,
                        }
                        for s in standard.source_counts[:200]
                    ],
                }
            )
            rows.append(row)
        return rows

    def _filtered_standard_rows(
        self, result: MappingResult, query: str, overbroad_only: bool, sort: str
    ) -> list[dict]:
        rows = self.standard_rows(result)
        if query:
            needle = query.lower()
            rows = [
                r
                for r in rows
                if needle in r["concept_name"].lower()
                or needle in (r["concept_code"] or "").lower()
                or needle == str(r["concept_id"])
            ]
        if overbroad_only:
            rows = [r for r in rows if r["overbroad"]]
        if sort == "count":
            rows.sort(key=lambda r: (-(r["record_count"] or 0), r["concept_name"]))
        elif sort == "overbroad":
            rows.sort(key=lambda r: (-r["extra_source_code_total"], r["concept_name"]))
        elif sort == "code":
            rows.sort(key=lambda r: (r["vocabulary_id"], r["concept_code"] or ""))
        else:
            rows.sort(key=lambda r: r["concept_name"].lower())
        return rows

    def map_payload(
        self,
        result: MappingResult,
        *,
        query: str = "",
        overbroad_only: bool = False,
        sort: str = "name",
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        """Summary, source matches and all standard concepts (optionally paged)."""
        rows = self._filtered_standard_rows(result, query, overbroad_only, sort)
        page = rows[offset : offset + limit] if limit else rows[offset:]
        return {
            "summary": self.summary(result),
            "source_matches": [
                {
                    "input_code": m.input_code,
                    "matched_code": m.matched_code,
                    "match_type": m.match_type,
                    "status": m.status,
                    "source_concept_id": m.source_concept.concept_id if m.source_concept else None,
                    "source_concept_name": m.source_concept.concept_name
                    if m.source_concept
                    else None,
                    "source_vocabulary_id": m.source_concept.vocabulary_id
                    if m.source_concept
                    else None,
                    "standard_concept_ids": m.standard_concept_ids,
                    "record_count": m.source_record_count,
                    "notes": m.notes,
                }
                for m in result.source_matches
            ],
            "standard_concepts": page,
            "standard_concept_total": len(rows),
            "offset": offset,
            "count_provenance": {
                "source": result.count_source,
                "provider": _provider_name(self),
                "notes": result.count_notes,
            },
            "value_concepts": [_concept_dict(c) for c in result.maps_to_value_concepts.values()],
        }

    def summary(self, result: MappingResult) -> dict:
        statuses: dict[str, int] = defaultdict(int)
        for match in result.source_matches:
            statuses[match.status] += 1
        return {
            "input_codes": len(result.source_matches),
            "mapped": statuses["mapped"],
            "unmapped": statuses["unmapped"],
            "not_found": statuses["not_found"],
            "standard_concepts": len(result.standard_concepts),
            "overbroad": len(result.overbroad),
            "record_total": sum(sc.record_count or 0 for sc in result.standard_concepts.values()),
            "count_source": result.count_source,
        }

    def validation_payload(self, report: ValidationReport) -> dict:
        return {
            "missed": [
                {"input_code": m.input_code, "status": m.status, "notes": m.notes}
                for m in report.missed
            ],
            "over_broad": [
                {
                    "concept_id": s.concept.concept_id,
                    "concept_name": s.concept.concept_name,
                    "concept_code": s.concept.concept_code,
                    "source_codes": s.source_codes,
                    "extra_source_codes": s.extra_source_codes[:25],
                }
                for s in report.added
            ],
            "needs_review": [s.concept.concept_id for s in report.needs_review],
            "suggested_exclusions": [s.concept.concept_id for s in report.exclusions],
            "descendant_suggestions": {
                str(cid): [_concept_dict(c) for c in concepts]
                for cid, concepts in report.descendant_suggestions.items()
            },
        }

    def counts_payload(self, result: MappingResult) -> dict:
        """Count provenance and the largest contributors per standard concept."""
        return {
            "source": result.count_source,
            "provider": _provider_name(self),
            "notes": result.count_notes,
            "standards": {
                str(cid): {
                    "record_count": sc.record_count,
                    "person_count": sc.person_count,
                    "top_sources": [
                        {
                            "code": s.concept_code,
                            "vocabulary_id": s.vocabulary_id,
                            "record_count": s.record_count,
                        }
                        for s in sorted(sc.source_counts, key=lambda s: -(s.record_count or 0))[:10]
                    ],
                }
                for cid, sc in result.standard_concepts.items()
            },
        }

    # ------------------------------------------------------------------
    # Vocabulary browsing (explorer UI)
    # ------------------------------------------------------------------

    def search_concepts(
        self,
        query: str,
        *,
        vocabularies: Sequence[str] | None = None,
        standard_only: bool = False,
        include_synonyms: bool = True,
        limit: int = 50,
    ) -> list[dict]:
        """Search concepts.

        ``*`` and ``re:`` patterns match source concept codes; anything else is
        tried as a code first and, failing that, as words in the concept name or
        synonym, so "E11.9" and "type 2 diabetes" both work from one box.
        """
        vocab_list = [
            validate_vocabulary(v) for v in (vocabularies or DEFAULT_SOURCE_VOCABULARIES)
        ]
        if is_pattern(query):
            try:
                pattern = pattern_to_regex(query)
            except ValueError as exc:
                raise ServiceError(str(exc)) from exc
            rows = self.repo.find_concepts_by_regex(pattern, vocab_list)
            return [_concept_dict(r) for r in _filter_standard(rows, standard_only)[:limit]]
        rows = self.repo.find_concepts([compact_code(query)], vocab_list)
        rows = _filter_standard(rows, standard_only)
        if rows:
            return [_concept_dict(r) for r in rows[:limit]]
        # Free text: a name search must also see the standard vocabularies, or
        # "type 2 diabetes" finds nothing because SNOMED is the concept being
        # described. Backends with a native text search do the filtering
        # themselves; otherwise fall back to the SQL keyword search.
        text_rows = self._text_search(query, limit=limit)
        if text_rows is not None:
            return [_concept_dict(r) for r in _filter_standard(text_rows, standard_only)]
        words = [re.sub(r"[^A-Za-z0-9 ]", " ", word) for word in query.split()]
        pattern = "^" + ".*".join(re.escape(w) for w in words if w) + "$"
        try:
            if include_synonyms:
                rows = self.repo.find_concepts_by_keyword(pattern, vocab_list, limit=limit)
            else:
                rows = self.repo.find_concepts_by_name(pattern, vocab_list, limit=limit)
        except Exception:  # pragma: no cover - defensive
            logger.exception("Keyword search failed")
            return []
        return [_concept_dict(r) for r in _filter_standard(rows, standard_only)]

    def _text_search(self, query: str, limit: int):
        """Backend-specific name search; ``None`` when the backend has none."""
        search = getattr(self.repo, "search_by_text", None)
        if not callable(search):
            return None
        try:
            return search(query, limit=limit)
        except Exception:  # pragma: no cover - defensive
            logger.exception("Text search failed")
            return None

    def get_concept(self, concept_id: int) -> dict | None:
        row = self.repo.get_concepts([int(concept_id)]).get(int(concept_id))
        return _concept_dict(row) if row is not None else None

    def browse(self, code: str, vocabularies: Sequence[str] | None = None) -> dict:
        """Source code -> standard concepts, with counts and sibling codes.

        Answers the explorer's core question for one code: which concept did it
        match, what are its standard targets, how often is each used, and which
        other source codes map to the same standard concepts (the usual source of
        over-breadth).
        """
        vocab_list = [
            validate_vocabulary(v) for v in (vocabularies or DEFAULT_SOURCE_VOCABULARIES)
        ]
        matches = self.search_concepts(code, vocabularies=vocab_list, limit=25)
        if not matches:
            return {
                "query": code,
                "found": False,
                "suggestions": self.search_concepts(
                    code if is_pattern(code) else f"{code}*", vocabularies=vocab_list, limit=25
                ),
            }
        source_ids = [int(m["concept_id"]) for m in matches]
        standards = self.standard_rows_for_source(source_ids)
        counts = self._source_concept_counts(source_ids)
        for row in matches:
            cid = int(row["concept_id"])
            metrics = counts.get(cid)
            row["record_count"] = metrics.records if metrics else None
            row["person_count"] = metrics.persons if metrics else None
            row["standard_concepts"] = [
                {
                    "concept_id": s["concept_id"],
                    "concept_name": s["concept_name"],
                    "concept_code": s["concept_code"],
                    "vocabulary_id": s["vocabulary_id"],
                    "record_count": s.get("record_count"),
                    "person_count": s.get("person_count"),
                    "overbroad": any(
                        code != row["concept_code"]
                        for code in s.get("source_codes_of_siblings", [])
                    ),
                }
                for s in standards
                if cid in s.get("from_source_concept_ids", [])
            ]
        return {
            "query": code,
            "found": True,
            "source_concepts": matches,
            "standard_concepts": standards,
            "count_source": self._count_source_label(),
            "notes": [],
        }

    def _source_concept_counts(self, concept_ids: list[int]) -> dict:
        if self.source_cache is not None:
            return self.source_cache.concept_counts(concept_ids)
        if self.cdm_provider is not None:
            from concept_mapper.counts import CountMetrics

            request = CountRequest(list(concept_ids), {}, dict.fromkeys(concept_ids, "Condition"))
            batch = self.cdm_provider.source_counts(request)
            return {cid: CountMetrics(cid, records=batch.get(cid).records) for cid in concept_ids}
        return {}

    def _count_source_label(self) -> str | None:
        if self.source_cache is not None:
            return f"pre-computed: {self.source_label}"
        if self.cdm_provider is not None:
            return self.source_label
        if self.atlas_provider is not None:
            return f"ATLAS Achilles cache ({self.default_source_key})"
        if self.athena_provider is not None:
            return "Athena vocabulary-wide counts (not this CDM)"
        return None

    def _source_record_count(self, source_concept_id: int) -> int | None:
        if self.source_cache is not None:
            rows = self.source_cache.concept_counts([source_concept_id])
            return rows.get(source_concept_id).records if rows.get(source_concept_id) else None
        return None

    def standard_rows_for_source(self, source_ids: list[int]) -> list[dict]:
        """Standard concepts reached from these source concepts, with counts.

        When the pre-computed index is available, each row also carries every
        sibling source code that maps to the same standard concept, which is
        what makes over-breadth visible during browsing.
        """
        from concept_mapper.mapping import _chase_standard

        standard_map, _ = _chase_standard(self.repo, source_ids)
        targets = sorted({sid for ids in standard_map.values() for sid in ids})
        concepts = self.repo.get_concepts(targets)
        rows = []
        for sid in targets:
            concept = concepts.get(sid)
            if concept is None or concept.standard_concept != "S":
                continue
            row = _concept_dict(concept)
            row["from_source_concept_ids"] = [
                cid for cid, sids in standard_map.items() if sid in sids
            ]
            rows.append(row)
        if rows:
            self._attach_browse_counts(rows, source_ids)
            self._attach_siblings(rows)
        return rows

    def _attach_siblings(self, rows: list[dict]) -> None:
        """Every source code that maps to each standard concept.

        Uses the pre-computed index when present (milliseconds). Otherwise asks
        the repository, which works for every backend including WebAPI-only mode
        (``lookup/mapped``), just with more round trips.
        """
        ids = [int(r["concept_id"]) for r in rows]
        grouped: dict[int, list[dict]] = {}
        if self.source_cache is not None:
            grouped = self.source_cache.source_rows(ids)
        elif ids:
            vocabularies = list(DEFAULT_SOURCE_VOCABULARIES)
            reverse = self.repo.reverse_maps_to(ids, vocabularies)
            for r in reverse:
                grouped.setdefault(r.standard_concept_id, []).append(
                    {
                        "concept_code": r.source_concept_code,
                        "concept_name": r.source_concept_name,
                        "vocabulary_id": r.source_vocabulary_id,
                        "records": None,
                    }
                )
        for row in rows:
            entries = grouped.get(int(row["concept_id"]), [])
            row["sibling_count"] = len(entries)
            row["source_codes_of_siblings"] = [e["concept_code"] for e in entries[:100]]
            row["top_sibling_sources"] = entries[:10]

    def _attach_browse_counts(self, rows: list[dict], source_ids: list[int]) -> None:
        standard_ids = [int(r["concept_id"]) for r in rows]
        source_domain = {}
        for cid in source_ids:
            row = self.repo.get_concepts([cid]).get(cid)
            if row is not None:
                source_domain[cid] = row.domain_id
        request = CountRequest(
            standard_ids,
            {int(r["concept_id"]): r["domain_id"] for r in rows},
            source_domain,
            {cid: standard_ids for cid in source_ids},
        )
        standard_batch = CountBatch()
        if self.source_cache is not None:
            standard_batch = self.source_cache.counts(request)
        elif self.cdm_provider is not None:
            standard_batch = self.cdm_provider.counts(request)
            persons = getattr(self.cdm_provider, "persons", None)
            if callable(persons):
                standard_batch = standard_batch.merge(persons(request))
        elif self.atlas_provider is not None:
            standard_batch = self.atlas_provider.counts(request)
        for row in rows:
            metrics = standard_batch.get(int(row["concept_id"]))
            row["record_count"] = metrics.records
            row["person_count"] = metrics.persons
        if self.athena_provider is not None:
            athena = self.athena_provider.counts(request)
            for row in rows:
                row["athena_concept_count"] = athena.get(int(row["concept_id"])).records

    def suggest_codes(self, query: str, limit: int = 20) -> list[str]:
        """Codes matching a prefix, for autocomplete."""
        pattern = query if is_pattern(query) else f"{query.upper()}*"
        return [
            row["concept_code"]
            for row in self.search_concepts(pattern, limit=limit)
            if row.get("concept_code")
        ]

    # ------------------------------------------------------------------
    # Agent-facing help
    # ------------------------------------------------------------------

    def capabilities(self) -> dict:
        """A compact description of the HTTP API for an agent's system prompt."""
        return {
            "tool": "concept-mapper",
            "purpose": "Turn source codes in published phenotype algorithms, papers or a "
            "folder of documents into OHDSI standard concepts and Circe concept sets, with "
            "pre-computed source counts, and push them to ATLAS 3.",
            "endpoints": [
                {
                    "method": "POST",
                    "path": "/api/v1/extract",
                    "body": {"text": "phenotype algorithm text"},
                    "returns": "codes with evidence snippets, confidence, alternatives",
                },
                {
                    "method": "POST",
                    "path": "/api/v1/concept-set/from-text",
                    "body": {
                        "text": "...",
                        "name": "Diabetic ketoacidosis",
                        "create_in_atlas": False,
                    },
                    "returns": "extraction + mapping + Circe concept set + counts",
                },
                {
                    "method": "POST",
                    "path": "/api/v1/map",
                    "body": {"codes": ["E11.9", "250.00"], "limit": 50, "offset": 0},
                    "returns": "summary, source matches, paged standard concepts with counts",
                },
                {
                    "method": "POST",
                    "path": "/api/v1/concept-set",
                    "body": {"codes": ["E11.9"], "name": "T2DM", "create_in_atlas": True},
                    "returns": "Circe concept set, created in ATLAS when asked",
                },
                {
                    "method": "GET",
                    "path": "/api/v1/browse?code=E11.9",
                    "returns": "source concept, standard targets and sibling codes",
                },
                {"method": "GET", "path": "/api/v1/status", "returns": "connected backends"},
                {"method": "GET", "path": "/api/v1/agent/tools.json", "returns": "tool schema"},
            ],
            "workflow": [
                "1. POST the algorithm text to /api/v1/extract (or /concept-set/from-text).",
                "2. Accept codes; double-check any with confidence 'unverified' or alternatives.",
                "3. Review standard_concepts with overbroad=true (they count beyond your codes).",
                "4. POST accepted codes to /api/v1/concept-set with create_in_atlas=true.",
                "5. Use concept_set.items or concept_ids in a cohort definition.",
            ],
            "conventions": {
                "codes": "dotted codes (E11.9, 250.00); undotted forms also match",
                "patterns": "'*' wildcard and 're:' regex wherever a code is accepted",
                "defaults": {
                    "vocabularies": list(DEFAULT_SOURCE_VOCABULARIES),
                    "target_vocabulary": "SNOMED",
                },
                "overbroad": "a standard concept that also maps from source codes not in the "
                "input, so it counts more than the input describes",
            },
        }

    @staticmethod
    def tool_schema() -> dict:
        """JSON schema for agent tool-calling (one tool per endpoint)."""
        return _TOOL_SCHEMA


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def source_label_available(service: ConceptMapService) -> bool:
    return any(
        provider is not None
        for provider in (
            service.source_cache,
            service.cdm_provider,
            service.atlas_provider,
            service.athena_provider,
        )
    )


def _cache_label(path: str) -> str:
    try:
        import duckdb

        conn = duckdb.connect(path, read_only=True)
        try:
            rows = conn.execute("SELECT v FROM meta WHERE k = 'label'").fetchall()
            return str(rows[0][0]) if rows else "CDM"
        finally:
            conn.close()
    except Exception:  # pragma: no cover - label is cosmetic
        return "CDM"


def _provider_name(service: ConceptMapService) -> str | None:
    if service.source_cache is not None:
        return "source_cache"
    if service.cdm_provider is not None:
        return "cdm"
    if service.atlas_provider is not None:
        return "atlas"
    if service.athena_provider is not None:
        return "athena"
    return None


def _filter_standard(rows, standard_only: bool):
    if not standard_only:
        return rows
    return [r for r in rows if r.standard_concept == "S"]


def _concept_dict(concept) -> dict:
    return {
        "concept_id": concept.concept_id,
        "concept_name": concept.concept_name,
        "concept_code": concept.concept_code,
        "vocabulary_id": concept.vocabulary_id,
        "domain_id": concept.domain_id,
        "concept_class_id": concept.concept_class_id,
        "standard_concept": concept.standard_concept,
        "standard_concept_caption": _STANDARD_CAPTION.get(concept.standard_concept or "", ""),
        "invalid_reason": concept.invalid_reason,
        "invalid_reason_caption": _INVALID_CAPTION.get(concept.invalid_reason or "", ""),
    }


def _webapi_concept(concept) -> dict:
    row = _concept_dict(concept)
    return {
        "CONCEPT_ID": row["concept_id"],
        "CONCEPT_NAME": row["concept_name"],
        "STANDARD_CONCEPT": row["standard_concept"] or "",
        "STANDARD_CONCEPT_CAPTION": row["standard_concept_caption"],
        "INVALID_REASON": row["invalid_reason"] or "",
        "INVALID_REASON_CAPTION": row["invalid_reason_caption"],
        "CONCEPT_CODE": row["concept_code"],
        "DOMAIN_ID": row["domain_id"],
        "VOCABULARY_ID": row["vocabulary_id"],
        "CONCEPT_CLASS_ID": row["concept_class_id"],
    }


def _overbroad_sources(result: MappingResult) -> list:
    """One row per (source code outside the input, in-set standard concept it feeds).

    Built from the reverse index already attached to each standard concept
    (``source_counts``), so it costs nothing extra. The CLI's workbook has an
    "Overbroad Source Codes" sheet that reads exactly this.
    """
    from concept_mapper.models import OverbroadSource

    code_standard_ids: dict[str, set[int]] = defaultdict(set)
    for match in result.source_matches:
        code_standard_ids[match.input_code].update(match.standard_concept_ids)

    # Which in-set standard concepts a source concept also maps to.
    in_set_by_source: dict[int, set[int]] = defaultdict(set)
    for cid, standard in result.standard_concepts.items():
        for source in standard.source_counts:
            in_set_by_source[source.concept_id].add(cid)

    rows: list = []
    seen: set[tuple[int, int]] = set()
    for cid, standard in result.standard_concepts.items():
        input_codes = list(dict.fromkeys(standard.source_codes))
        for source in standard.source_counts:
            if source.in_input:
                continue
            key = (source.concept_id, cid)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                OverbroadSource(
                    source_concept_id=source.concept_id,
                    source_concept_code=source.concept_code,
                    source_concept_name=source.concept_name,
                    source_vocabulary_id=source.vocabulary_id,
                    standard_concept_id=cid,
                    introducing_input_codes=input_codes,
                    alternative_standards={
                        code: sorted(code_standard_ids.get(code, set()) - {cid})
                        for code in input_codes
                    },
                    other_in_set_standard_ids=sorted(in_set_by_source[source.concept_id] - {cid}),
                )
            )
    rows.sort(key=lambda o: (o.source_concept_code, o.standard_concept_id))
    return rows


def merge_results(results: Sequence[MappingResult]) -> MappingResult:
    """Combine per-chunk mapping results into one, preserving order and dedupes."""
    matches = []
    seen_codes: set[str] = set()
    standards: dict[int, StandardConcept] = {}
    values: dict = {}
    vocabularies: list[str] = []
    notes: list[str] = []
    count_source = None
    for result in results:
        vocabularies = vocabularies or result.source_vocabularies
        count_source = count_source or result.count_source
        for note in result.count_notes:
            if note not in notes:
                notes.append(note)
        for match in result.source_matches:
            if match.input_code in seen_codes:
                continue
            seen_codes.add(match.input_code)
            matches.append(match)
        for concept_id, standard in result.standard_concepts.items():
            existing = standards.get(concept_id)
            if existing is None:
                standards[concept_id] = standard
            else:
                for code in standard.source_codes:
                    if code not in existing.source_codes:
                        existing.source_codes.append(code)
        values.update(result.maps_to_value_concepts)
    return MappingResult(
        source_matches=matches,
        standard_concepts=standards,
        maps_to_value_concepts=values,
        source_vocabularies=vocabularies,
        count_source=count_source,
        count_notes=notes,
    )


_TOOL_SCHEMA = {
    "type": "object",
    "title": "concept-mapper tools",
    "description": "HTTP tools for mapping source codes to OHDSI standard concepts.",
    "tools": [
        {
            "name": "extract_codes",
            "endpoint": "POST /api/v1/extract",
            "description": "Find ICD/CPT/LOINC codes in published phenotype algorithm text, "
            "with evidence snippets. No codes need to be known up front.",
            "input_schema": {
                "type": "object",
                "required": ["text"],
                "properties": {
                    "text": {"type": "string", "description": "Full text of the algorithm."},
                    "vocabularies": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "concept_set_from_text",
            "endpoint": "POST /api/v1/concept-set/from-text",
            "description": "Extract codes from text and return a Circe concept set, mapping "
            "evidence and pre-computed counts in one call.",
            "input_schema": {
                "type": "object",
                "required": ["text"],
                "properties": {
                    "text": {"type": "string"},
                    "name": {"type": "string"},
                    "vocabularies": {"type": "array", "items": {"type": "string"}},
                    "create_in_atlas": {"type": "boolean"},
                    "source_key": {"type": "string"},
                },
            },
        },
        {
            "name": "map_codes",
            "endpoint": "POST /api/v1/map",
            "description": "Map an explicit list of source codes to standard concepts.",
            "input_schema": {
                "type": "object",
                "required": ["codes"],
                "properties": {
                    "codes": {"type": "array", "items": {"type": "string"}},
                    "vocabularies": {"type": "array", "items": {"type": "string"}},
                    "target_vocabulary": {"type": "string", "default": "SNOMED"},
                    "domains": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer", "default": 50},
                    "offset": {"type": "integer", "default": 0},
                },
            },
        },
        {
            "name": "build_concept_set",
            "endpoint": "POST /api/v1/concept-set",
            "description": "Map codes and return a Circe concept set ready for ATLAS; "
            "optionally create it in ATLAS.",
            "input_schema": {
                "type": "object",
                "required": ["codes"],
                "properties": {
                    "codes": {"type": "array", "items": {"type": "string"}},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "vocabularies": {"type": "array", "items": {"type": "string"}},
                    "target_vocabulary": {"type": "string"},
                    "include_descendants": {"type": "boolean", "default": False},
                    "overbroad_policy": {"type": "string", "enum": ["flag", "exclude", "keep"]},
                    "exclude_codes": {"type": "array", "items": {"type": "string"}},
                    "exclude_concepts": {"type": "array", "items": {"type": "integer"}},
                    "create_in_atlas": {"type": "boolean", "default": False},
                    "source_key": {"type": "string"},
                },
            },
        },
        {
            "name": "browse_code",
            "endpoint": "GET /api/v1/browse?code=E11.9",
            "description": "Inspect one source code: matched concepts, standard targets, "
            "sibling codes mapping to the same standard concept, counts.",
            "input_schema": {
                "type": "object",
                "required": ["code"],
                "properties": {"code": {"type": "string"}},
            },
        },
        {
            "name": "search_codes",
            "endpoint": "GET /api/v1/search?q=E11*",
            "description": "Search codes by prefix, wildcard, regex or concept name.",
            "input_schema": {
                "type": "object",
                "required": ["q"],
                "properties": {
                    "q": {"type": "string"},
                    "vocabularies": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer", "default": 50},
                },
            },
        },
    ],
}


__all__ = [
    "ConceptDocument",
    "ConceptMapService",
    "MapOptions",
    "MapPage",
    "ServiceError",
    "merge_results",
]
