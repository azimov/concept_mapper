"""Pre-computed source counts for source -> standard concept mappings.

A count backend answers one question for as many concepts as possible at once:

    how often does this concept occur in the data?

Two backends exist:

``cdm``
    Count the records in an OMOP CDM itself (``cdm`` schema in the OHDSI lab).
    Standard concepts are counted in ``<domain>_concept_id``; source concepts in
    ``<domain>_source_concept_id``. When a CDM was built without source concept
    ids (they are all ``0``, as in the lab's Synthea load) the count falls back
    to the *standard* concepts that those source codes resolve to, using
    ``<domain>_concept_id``. In that case the standard concept's own record
    count is the honest "source-side" figure and the CDM provider says so
    (``fallback`` in the payload) rather than reporting a flat zero.

``atlas``
    Use ATLAS' CDM results cache (Achilles). One call,
    ``POST /cdmresults/{source}/conceptRecordCount``, returns record count,
    descendant record count, person count and descendant person count for a
    batch of concept IDs. It is fast and works from an ATLAS deployment alone,
    so it is the backend to use on Posit Connect when only a WebAPI URL and API
    key are configured. If Achilles has not run for the source, every value is
    zero (the lab's SYNTHEA10K is in that state).

Counts are *pre-computed* in the sense that both backends read existing
result tables; neither runs a lineage query per request.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from concept_mapper.frequency import DOMAIN_TABLES
from concept_mapper.models import ConceptRow


@dataclass
class CountMetrics:
    """One row of counts for one concept id."""

    concept_id: int
    records: int | None = None
    persons: int | None = None
    descendant_records: int | None = None
    descendant_persons: int | None = None

    def as_dict(self) -> dict[str, int | None]:
        return {
            "records": self.records,
            "persons": self.persons,
            "descendant_records": self.descendant_records,
            "descendant_persons": self.descendant_persons,
        }


@dataclass
class CountBatch:
    """Counts for a set of concepts, keyed by concept id."""

    metrics: dict[int, CountMetrics] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def get(self, concept_id: int) -> CountMetrics:
        return self.metrics.get(concept_id) or CountMetrics(concept_id)

    def records(self, concept_id: int) -> int | None:
        return self.get(concept_id).records

    def merge(self, other: CountBatch) -> CountBatch:
        """Field-wise merge: non-``None`` values from ``other`` win."""
        merged = CountBatch(metrics=dict(self.metrics), notes=[*self.notes, *other.notes])
        for concept_id, incoming in other.metrics.items():
            existing = merged.metrics.get(concept_id)
            if existing is None:
                merged.metrics[concept_id] = incoming
                continue
            for field_name in (
                "records",
                "persons",
                "descendant_records",
                "descendant_persons",
            ):
                value = getattr(incoming, field_name)
                if value is not None:
                    setattr(existing, field_name, value)
        return merged


@dataclass
class CountRequest:
    """What to count.

    ``resolve_ids`` maps a source concept id to the standard concept ids it
    resolves to. It is only used by the CDM fallback.
    """

    standard_ids: list[int] = field(default_factory=list)
    standard_domain: dict[int, str] = field(default_factory=dict)
    source_domain: dict[int, str] = field(default_factory=dict)
    resolve_ids: dict[int, list[int]] = field(default_factory=dict)


class CountProvider(Protocol):
    name: str

    def counts(self, request: CountRequest) -> CountBatch: ...


class CdmCountProvider:
    """Count records and persons directly from an OMOP CDM.

    Args:
        repo: A repository connected to a database holding the CDM.
        schema: CDM schema (``cdm`` in the lab).
    """

    name = "cdm"

    def __init__(self, repo: Any, schema: str = "cdm"):
        self._repo = repo
        self._schema = schema
        self._source_columns: dict[str, bool] = {}

    # -- helpers -----------------------------------------------------------

    def _table(self, name: str) -> str:
        return self._repo._table(name, None, self._schema)

    def _has_column(self, table: str, column: str) -> bool:
        """True when the table and column exist (JDBC-style metadata on the host)."""
        key = f"{table}.{column}"
        if key not in self._source_columns:
            rows = self._repo.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE lower(table_schema) = lower(%s) AND lower(table_name) = lower(%s) "
                "AND lower(column_name) = lower(%s)",
                (self._schema.split(".")[-1], table, column),
            )
            if rows:
                self._source_columns[key] = True
            else:
                # The pooler/host may be case-folding identifiers; fall back to a
                # probe so a reported "0" is never caused by metadata failure.
                try:
                    self._repo.execute(
                        f"SELECT {column} FROM {self._table(table)} WHERE 1 = 0"
                    )
                    self._source_columns[key] = True
                except Exception:
                    self._source_columns[key] = False
        return self._source_columns[key]

    def _count(self, table: str, column: str, ids: list[int]) -> dict[int, int]:
        if not ids or not self._has_column(table, column):
            return {}
        rows = self._repo.execute(
            f"SELECT {column} AS concept_id, COUNT(*) AS records FROM {self._table(table)} "
            f"WHERE {column} IN ({', '.join(str(int(i)) for i in ids)}) "
            f"GROUP BY {column}",
        )
        return {int(r["concept_id"]): int(r["records"]) for r in rows}

    # -- provider protocol -------------------------------------------------

    def counts(self, request: CountRequest) -> CountBatch:
        per_table: dict[str, list[int]] = defaultdict(list)
        for concept_id in request.standard_ids:
            domain = request.standard_domain.get(concept_id)
            mapping = DOMAIN_TABLES.get(domain or "")
            if mapping is not None:
                per_table[mapping[0]].append(concept_id)

        batch = CountBatch()
        for table, ids in per_table.items():
            column = DOMAIN_TABLES[_domains_for(table)[0]][1]
            counts = self._count(table, column, ids)
            for concept_id in ids:
                batch.metrics[concept_id] = CountMetrics(
                    concept_id=concept_id, records=counts.get(concept_id, 0)
                )
        return batch

    def source_counts(self, request: CountRequest) -> CountBatch:
        """Count source concepts; falls back to their standard targets."""
        per_table: dict[str, list[int]] = defaultdict(list)
        for concept_id, domain in request.source_domain.items():
            mapping = DOMAIN_TABLES.get(domain or "")
            if mapping is not None:
                per_table[mapping[0]].append(concept_id)

        batch = CountBatch()
        for table, ids in per_table.items():
            _domain, standard_col, source_col = DOMAIN_TABLES[_domains_for(table)[0]]
            counts = self._count(table, source_col, ids)
            direct = {cid: counts[cid] for cid in ids if counts.get(cid, 0) > 0}
            missing = [cid for cid in ids if cid not in direct]
            fallback: dict[int, int] = {}
            if missing:
                targets = sorted(
                    {sid for cid in missing for sid in request.resolve_ids.get(cid, [])}
                )
                std_counts = self._count(table, standard_col, targets)
                for cid in missing:
                    fallback[cid] = sum(
                        std_counts.get(sid, 0) for sid in request.resolve_ids.get(cid, [])
                    )
                if any(fallback.values()):
                    batch.notes.append(
                        f"{table}.{source_col} has no counts for {len(missing)} of {len(ids)} "
                        f"source concepts; used {table}.{standard_col} of the mapped standard "
                        "concept instead (CDM built without source concept ids)."
                    )
            for cid in ids:
                records = direct.get(cid, fallback.get(cid))
                batch.metrics[cid] = CountMetrics(concept_id=cid, records=records)
        return batch

    def persons(self, request: CountRequest) -> CountBatch:
        """Person counts for standard concepts (distinct ``person_id``).

        Counts records per person here rather than using ``COUNT(DISTINCT)``:
        the lab's CDM was converted from Synthea and ``condition_occurrence``
        drops the standard ``subject_id`` column, while every schema maps
        ``person_id`` to ``cdm.person``. ``records`` stays available, so a caller
        can compute distinct persons for a set of concepts when needed.
        """
        from concept_mapper.frequency import DOMAIN_TABLES as _tables

        per_table: dict[str, list[int]] = defaultdict(list)
        for concept_id in request.standard_ids:
            domain = request.standard_domain.get(concept_id)
            mapping = _tables.get(domain or "")
            if mapping is not None:
                per_table[mapping[0]].append(concept_id)
        batch = CountBatch()
        for table, ids in per_table.items():
            column = _tables[_domains_for(table)[0]][1]
            if not self._has_column(table, column):
                continue
            id_column = None
            for candidate in ("person_id", "subject_id"):
                if self._has_column(table, candidate):
                    id_column = candidate
                    break
            if id_column is None:
                continue
            rows = self._repo.execute(
                f"SELECT {column} AS concept_id, COUNT(DISTINCT {id_column}) AS persons "
                f"FROM {self._table(table)} "
                f"WHERE {column} IN ({', '.join(str(int(i)) for i in ids)}) GROUP BY {column}"
            )
            found = {int(r["concept_id"]): int(r["persons"]) for r in rows}
            for concept_id in ids:
                metrics = batch.metrics.get(concept_id) or CountMetrics(concept_id=concept_id)
                metrics.persons = found.get(concept_id, 0)
                batch.metrics[concept_id] = metrics
        return batch


def _domains_for(table: str) -> list[str]:
    return [d for d, (t, _s, _c) in DOMAIN_TABLES.items() if t == table]


class AtlasCountProvider:
    """Counts from ATLAS' Achilles results cache via ohdsi-atlas-client.

    Args:
        atlas: A connected ``ohdsi_atlas_client.Atlas`` client.
        source_key: ATLAS source key, e.g. ``EUNOMIA``.
    """

    name = "atlas"

    def __init__(self, atlas: Any, source_key: str):
        self._atlas = atlas
        self._source_key = source_key

    def counts(self, request: CountRequest) -> CountBatch:
        ids = sorted(set(request.standard_ids))
        if not ids:
            return CountBatch()
        results = self._atlas.cdm_results.concept_counts(self._source_key, ids)
        batch = CountBatch()
        for item in results:
            values = list(item.values)
            padded = values + [None] * (4 - len(values))
            batch.metrics[item.concept_id] = CountMetrics(
                concept_id=item.concept_id,
                records=padded[0],
                descendant_records=padded[1],
                persons=padded[2],
                descendant_persons=padded[3],
            )
        for concept_id in ids:
            batch.metrics.setdefault(concept_id, CountMetrics(concept_id))
        if ids and all(
            not (batch.get(i).records or 0) and not (batch.get(i).descendant_records or 0)
            for i in ids
        ):
            batch.notes.append(
                f"ATLAS source {self._source_key!r} returned zero counts for every concept. "
                "This usually means Achilles has not been run for the source, so the results "
                "cache is empty."
            )
        return batch


class CachedTablesCountProvider:
    """Counts from an extract of a CDM into a fast local database.

    Some CDMs live where every aggregate query costs a full scan (a scan was
    ~7 s on the OHDSI lab's PostgreSQL). :func:`concept_mapper.extract_cdm`
    copies only the columns needed into a DuckDB file with per-concept summary
    tables; this provider reads them, and the same file also holds the
    pre-computed source code index used by the explorer.

    Args:
        duckdb_path: Database produced by ``concept_mapper.extract_cdm``.
        source_label: Label for the CDM (e.g. ``SYNTHEA10K``).
    """

    name = "cache"

    def __init__(self, duckdb_path: str, source_label: str = "CDM"):
        import duckdb

        self._conn = duckdb.connect(duckdb_path, read_only=True)
        self.source_label = source_label

    def _tables(self) -> set[str]:
        return {
            r[0]
            for r in self._conn.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        }

    def counts(self, request: CountRequest) -> CountBatch:
        ids = sorted(set(request.standard_ids))
        batch = CountBatch()
        if not ids or "standard_counts" not in self._tables():
            return batch
        marks = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT concept_id, records, persons, source_records, source_persons "
            f"FROM standard_counts WHERE concept_id IN ({marks})",
            ids,
        ).fetchall()
        for concept_id, records, persons, source_records, source_persons in rows:
            batch.metrics[concept_id] = CountMetrics(
                concept_id=int(concept_id),
                records=records,
                persons=persons,
                descendant_records=source_records,
                descendant_persons=source_persons,
            )
        for concept_id in ids:
            batch.metrics.setdefault(concept_id, CountMetrics(concept_id))
        return batch

    def source_counts(self, request: CountRequest) -> CountBatch:
        """Counts per *source code* (keyed by the standard concept it maps to)."""
        ids = sorted(set(request.standard_ids))
        batch = CountBatch()
        if not ids or "source_code_counts" not in self._tables():
            return batch
        marks = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT standard_concept_id, SUM(records), SUM(persons) FROM source_code_counts "
            f"WHERE standard_concept_id IN ({marks}) GROUP BY standard_concept_id",
            ids,
        ).fetchall()
        for standard_id, records, persons in rows:
            batch.metrics[int(standard_id)] = CountMetrics(
                concept_id=int(standard_id), records=records, persons=persons
            )
        return batch

    def concept_counts(self, concept_ids: list[int]) -> dict[int, CountMetrics]:
        """Counts for source concepts actually present in the CDM."""
        if not concept_ids or "source_concept_counts" not in self._tables():
            return {}
        marks = ",".join("?" for _ in concept_ids)
        rows = self._conn.execute(
            "SELECT concept_id, records, persons FROM source_concept_counts "
            f"WHERE concept_id IN ({marks})",
            [int(i) for i in concept_ids],
        ).fetchall()
        return {
            int(concept_id): CountMetrics(
                concept_id=int(concept_id), records=records, persons=persons
            )
            for concept_id, records, persons in rows
        }

    def source_rows(self, standard_ids: list[int]) -> dict[int, list[dict]]:
        """Every source code mapping to each standard concept, with its counts."""
        if not standard_ids or "source_code_counts" not in self._tables():
            return {}
        marks = ",".join("?" for _ in standard_ids)
        rows = self._conn.execute(
            "SELECT standard_concept_id, concept_id, concept_code, concept_name, "
            "vocabulary_id, records, persons FROM source_code_counts "
            f"WHERE standard_concept_id IN ({marks}) "
            "ORDER BY records DESC, concept_code",
            [int(i) for i in standard_ids],
        ).fetchall()
        grouped: dict[int, list[dict]] = defaultdict(list)
        for standard_id, concept_id, code, name, vocab, records, persons in rows:
            grouped[int(standard_id)].append(
                {
                    "concept_id": int(concept_id),
                    "concept_code": code,
                    "concept_name": name,
                    "vocabulary_id": vocab,
                    "records": records,
                    "persons": persons,
                }
            )
        return grouped

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # pragma: no cover - best effort
            pass


class AthenaCountProvider:
    """Athena's vocabulary-level ``CONCEPT_COUNT`` / ``SOURCE_COUNT`` columns.

    These are counts across every database that contributed to Athena. They are
    a *population prior*, not a count in any particular OMOP CDM, and
    ``source_count`` includes descendant source codes, so it cannot be used to
    judge over-breadth. Only ``concept_count`` is exposed, as ``records``.
    """

    name = "athena"

    def __init__(self, repo: Any):
        self._repo = repo

    def counts(self, request: CountRequest) -> CountBatch:
        ids = sorted(set(request.standard_ids) | set(request.source_domain))
        if not ids:
            return CountBatch()
        rows = self._repo.execute(
            "SELECT concept_id, concept_count FROM concept "
            f"WHERE concept_id IN ({', '.join(str(int(i)) for i in ids)})"
        )
        batch = CountBatch()
        for row in rows:
            batch.metrics[int(row["concept_id"])] = CountMetrics(
                concept_id=int(row["concept_id"]), records=row.get("concept_count")
            )
        return batch


def domain_of(concepts: Iterable[ConceptRow]) -> dict[int, str]:
    return {c.concept_id: c.domain_id for c in concepts}
