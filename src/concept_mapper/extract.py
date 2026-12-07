"""Build a small, fast DuckDB extract of an OMOP CDM (pre-computed counts).

The explorer is fast or slow depending on this command. Athena's
``concept_relationship`` is enormous and the lab's PostgreSQL answers every
reverse-mapping scan in several seconds; an OMOP CDM of any size behaves the
same way. Copying the columns that matter into DuckDB, once, turns each request
into a millisecond lookup.

Artifacts written to one DuckDB file
------------------------------------
``standard_counts``
    One row per standard concept: records, persons, and the records of any
    source code mapping to it.
``source_code_counts``
    One row per (standard concept, source code) pair: every source code that
    ``Maps to`` the standard concept, with its record and person counts. This is
    what lets the explorer say "E11.9 contributes 18,412 records to *Type 2
    diabetes mellitus*; 74 other codes also map here that you did not list."
``source_concept_counts``
    One row per source concept actually used in the CDM (``*_source_concept_id``).
``descendant_persons``
    Distinct persons for any descendant of a concept (via ``concept_ancestor``).

It works by streaming query results straight from PostgreSQL into DuckDB with
the DuckDB ``postgres`` extension (``postgres_query``), so no intermediate
files are written.

Usage::

    concept-mapper extract \\
        --dsn postgresql://postgres:mypass@127.0.0.1:5432/postgres \\
        --vocab-schema vocab --cdm-schema cdm \\
        --output source_counts.duckdb --label SYNTHEA10K

Then point the app at it with ``CONCEPT_MAPPER_SOURCE_CACHE=source_counts.duckdb``.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from concept_mapper.frequency import DOMAIN_TABLES

logger = logging.getLogger("concept_mapper.extract")

DEFAULT_SOURCE_VOCABULARIES = ("ICD10CM", "ICD9CM", "ICDO3", "ICD10PCS", "ICD9Proc")


@dataclass
class ExtractReport:
    output: str
    label: str
    rows: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "output": self.output,
            "label": self.label,
            "rows": self.rows,
            "seconds": round(self.seconds, 1),
            "notes": self.notes,
        }


def _table(schema: str, name: str) -> str:
    """Reference a PostgreSQL table through the attached ``pg`` database."""
    return f'pg."{schema}".{name}'


def _maps_to_sql(vocab_schema: str, vocabularies: Sequence[str]) -> str:
    """(source_id, standard_id) pairs for the given source vocabularies.

    ``Maps to`` usually targets one standard concept; a few relationships carry
    several space-separated ids, so the target is expanded. The target must be a
    standard concept, which keeps the scan to the relationships that matter.
    """
    from concept_mapper.repository.base import in_literals

    in_list = in_literals(list(vocabularies))
    inner = (
        "SELECT cr.concept_id_1 AS source_id, cr.concept_id_2 AS standard_id "
        f"FROM {_table(vocab_schema, 'concept_relationship')} cr "
        f"JOIN {_table(vocab_schema, 'concept')} s ON s.concept_id = cr.concept_id_1 "
        f"JOIN {_table(vocab_schema, 'concept')} t ON t.concept_id = cr.concept_id_2 "
        "AND t.standard_concept = 'S' "
        "WHERE cr.relationship_id = 'Maps to' "
        "AND (cr.invalid_reason IS NULL OR cr.invalid_reason = '') "
        f"AND s.vocabulary_id IN {in_list}"
    )
    # A handful of relationships carry several space-separated targets.
    multi = (
        "SELECT cr.concept_id_1 AS source_id, "
        "unnest(string_to_array(cr.concept_id_2::text, ' '))::int AS standard_id "
        f"FROM {_table(vocab_schema, 'concept_relationship')} cr "
        f"JOIN {_table(vocab_schema, 'concept')} s ON s.concept_id = cr.concept_id_1 "
        "WHERE cr.relationship_id = 'Maps to' "
        "AND cr.concept_id_2::text LIKE '% %%' "
        f"AND s.vocabulary_id IN {in_list}"
    )
    return f"{inner} UNION ALL {multi}"


def prepare_extension_directory(directory: str | Path | None = None) -> Path | None:
    """Point DuckDB at a writable extension directory (used when HOME is read-only).

    DuckDB installs extensions into ``$HOME/.duckdb``. On Posit Connect and
    similar hosts ``HOME`` is not writable, so callers can set
    ``DUCKDB_EXTENSION_DIRECTORY`` to a writable path and the PostgreSQL scanner
    is fetched there once.
    """
    directory = directory or os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    if not directory:
        return None
    path = Path(directory).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def extract_cdm(
    dsn: str,
    *,
    output: str | Path,
    cdm_schema: str = "cdm",
    vocab_schema: str = "vocab",
    vocabularies: Sequence[str] | None = None,
    domains: Sequence[str] | None = None,
    label: str = "CDM",
    replace: bool = True,
    progress: Callable[[str], None] | None = None,
) -> ExtractReport:
    """Extract per-concept counts and the source-code index from a CDM.

    Args:
        dsn: libpq DSN or ``postgresql://`` URL for the database holding the CDM.
        output: Destination DuckDB file.
        cdm_schema: Schema with the clinical tables (``cdm``).
        vocab_schema: Schema with ``concept``/``concept_relationship`` (``vocab``).
        vocabularies: Source vocabularies to index (default: the ICD family).
        domains: Domains to extract (default: all supported domains).
        label: Human label recorded in the file, e.g. ``SYNTHEA10K``.
        replace: Rebuild the file if it exists.
        progress: Optional callback for progress lines (the CLI prints them).
    """
    import duckdb

    say = progress or (lambda message: logger.info(message))
    started = time.time()
    vocabularies = list(vocabularies or DEFAULT_SOURCE_VOCABULARIES)
    domains = list(domains or DOMAIN_TABLES)
    report = ExtractReport(output=str(output), label=label)
    out_path = Path(output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.stem + ".building.duckdb")
    if tmp.exists():
        tmp.unlink()
    if out_path.exists() and not replace:
        raise FileExistsError(f"{out_path} exists (use replace=True)")

    # The scanner needs the connection string without the psycopg-only options.
    conn_string = _scanner_dsn(dsn)
    conn = duckdb.connect(str(tmp))
    used_extension = False
    try:
        try:
            try:
                conn.execute("LOAD postgres")
            except Exception:
                # Fetch once per machine; honour DUCKDB_EXTENSION_DIRECTORY when the
                # home directory is read-only (most hosted platforms).
                ext_dir = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
                install = "INSTALL postgres"
                if ext_dir:
                    install += f" FROM '{ext_dir}'"
                conn.execute(f"{install}; LOAD postgres;")
            used_extension = True
        except Exception as exc:  # pragma: no cover - needs network at build time
            raise RuntimeError(
                "The DuckDB postgres extension is required to read the CDM. Install it with "
                "'python -c \"import duckdb; duckdb.connect().execute('INSTALL postgres')\"' "
                f"while online. Original error: {exc}"
            ) from exc
        conn.execute(f"ATTACH '{conn_string}' AS pg (TYPE postgres, READ_ONLY)")

        conn.execute(
            "CREATE TABLE meta AS SELECT * FROM (VALUES "
            f"('label', ?), ('cdm_schema', ?), ('vocab_schema', ?), ('domains', ?), "
            f"('vocabularies', ?), ('built_at', '{time.strftime('%Y-%m-%dT%H:%M:%S')}')) t(k, v)",
            [label, cdm_schema, vocab_schema, ",".join(domains), ",".join(vocabularies)],
        )
        conn.execute(
            "CREATE TABLE standard_counts (concept_id INTEGER, records BIGINT, persons BIGINT, "
            "source_records BIGINT, source_persons BIGINT)"
        )
        conn.execute(
            "CREATE TABLE source_code_counts (standard_concept_id INTEGER, concept_id INTEGER, "
            "concept_code VARCHAR, concept_name VARCHAR, vocabulary_id VARCHAR, "
            "records BIGINT, persons BIGINT)"
        )
        conn.execute(
            "CREATE TABLE source_concept_counts (concept_id INTEGER, code VARCHAR, "
            "vocabulary_id VARCHAR, records BIGINT, persons BIGINT)"
        )
        conn.execute("CREATE TABLE descendant_persons (concept_id INTEGER, persons BIGINT)")

        def has_column(table: str, column: str, schema: str) -> bool:
            try:
                conn.execute(
                    f"SELECT {column} FROM {_table(schema, table)} WHERE 1 = 0"
                ).fetchall()
                return True
            except Exception:
                return False

        id_columns = ("person_id", "subject_id")
        has_ancestors = has_column("concept_ancestor", "ancestor_concept_id", vocab_schema)

        for domain in domains:
            mapping = DOMAIN_TABLES.get(domain)
            if mapping is None:
                continue
            tbl, std_col, src_col = mapping
            if not has_column(tbl, std_col, cdm_schema):
                report.notes.append(f"{cdm_schema}.{tbl} missing; {domain} skipped")
                continue
            id_col = next(
                (c for c in id_columns if has_column(tbl, c, cdm_schema)), None
            )
            if id_col is None:
                report.notes.append(f"{cdm_schema}.{tbl} has no person id; {domain} skipped")
                continue
            say(f"{domain}: standard concept counts from {_table(cdm_schema, tbl)}")
            conn.execute(
                "INSERT INTO standard_counts "
                f"SELECT {std_col} AS concept_id, COUNT(*) AS records, "
                f"COUNT(DISTINCT {id_col}) AS persons, NULL, NULL "
                f"FROM {_table(cdm_schema, tbl)} WHERE {std_col} <> 0 GROUP BY 1"
            )

            if domain == "Condition" and has_ancestors:
                say("Condition: materialising person-concept pairs for descendant counts")
                conn.execute(
                    "CREATE TABLE condition_persons AS SELECT DISTINCT "
                    f"{std_col} AS concept_id, {id_col} AS person_id "
                    f"FROM {_table(cdm_schema, tbl)} WHERE {std_col} <> 0"
                )

            if not has_column(tbl, src_col, cdm_schema):
                continue
            conn.execute(
                "CREATE TABLE src AS SELECT "
                f"{src_col} AS concept_id, COUNT(*) AS records, "
                f"COUNT(DISTINCT {id_col}) AS persons "
                f"FROM {_table(cdm_schema, tbl)} WHERE {src_col} <> 0 GROUP BY 1"
            )
            nonzero = conn.execute("SELECT COUNT(*) FROM src").fetchone()[0]
            if not nonzero:
                report.notes.append(
                    f"{cdm_schema}.{tbl}.{src_col} is populated but every row is 0; source "
                    "codes cannot be counted from it (the CDM has no source concept ids). "
                    "Standard concept counts are still exact."
                )
            conn.execute(
                "INSERT INTO source_concept_counts "
                "SELECT s.concept_id, c.concept_code, c.vocabulary_id, s.records, s.persons "
                f"FROM src s JOIN {_table(vocab_schema, 'concept')} c "
                "ON c.concept_id = s.concept_id"
            )
            report.rows[f"source_concept_counts.{domain}"] = nonzero
            conn.execute("DROP TABLE src")

        announce = _progress_printer(say)
        say(f"indexing Maps to relationships for {', '.join(vocabularies)}")
        try:
            conn.execute("SET preserve_insertion_order = false; SET threads = 4;")
        except Exception:  # pragma: no cover - older DuckDB
            pass
        announce("indexing source codes")
        conn.execute(
            "CREATE TABLE source_concepts AS "
            f"SELECT concept_id, concept_code, concept_name, vocabulary_id "
            f"FROM {_table(vocab_schema, 'concept')} "
            f"WHERE vocabulary_id IN {_sql_list(vocabularies)}"
        )
        conn.execute(
            "CREATE TABLE maps_to AS "
            "SELECT cr.source_id, cr.standard_id "
            f"FROM ({_maps_to_sql(vocab_schema, vocabularies)}) cr "
            "WHERE cr.standard_id <> cr.source_id AND cr.source_id IN "
            "(SELECT concept_id FROM source_concepts)"
        )
        # One scan of concept_relationship, then a local join: the two-concept
        # join above reads relationship rows one by one through the scanner.
        announce("writing source_code_counts")
        conn.execute(
            "INSERT INTO source_code_counts "
            "SELECT DISTINCT m.standard_id, m.source_id, c.concept_code, c.concept_name, "
            "c.vocabulary_id, COALESCE(sc.records, 0), COALESCE(sc.persons, 0) "
            "FROM maps_to m "
            "JOIN source_concepts c ON c.concept_id = m.source_id "
            "LEFT JOIN source_concept_counts sc ON sc.concept_id = m.source_id"
        )
        report.rows["source_code_counts"] = conn.execute(
            "SELECT COUNT(*) FROM source_code_counts"
        ).fetchone()[0]
        conn.execute("DROP TABLE maps_to; DROP TABLE source_concepts;")

        if has_ancestors:
            say("computing descendant person counts")
            conn.execute(
                "INSERT INTO descendant_persons "
                "SELECT ca.ancestor_concept_id AS concept_id, "
                "COUNT(DISTINCT cp.person_id) AS persons "
                f"FROM {_table(vocab_schema, 'concept_ancestor')} ca "
                "JOIN condition_persons cp ON cp.concept_id = ca.descendant_concept_id "
                "WHERE ca.ancestor_concept_id <> ca.descendant_concept_id GROUP BY 1"
            )
            report.rows["descendant_persons"] = conn.execute(
                "SELECT COUNT(*) FROM descendant_persons"
            ).fetchone()[0]
        report.rows["standard_counts"] = conn.execute(
            "SELECT COUNT(*) FROM standard_counts"
        ).fetchone()[0]
        conn.execute("CHECKPOINT")
        if used_extension:
            try:
                conn.execute("DETACH pg")
            except Exception:  # pragma: no cover
                pass
    finally:
        conn.close()

    if out_path.exists():
        out_path.unlink()
    tmp.replace(out_path)
    report.seconds = time.time() - started
    say(f"wrote {out_path} in {report.seconds:.1f}s")
    return report


def _sql_list(values: Sequence[str]) -> str:
    from concept_mapper.repository.base import quote

    return "(" + ", ".join(quote(v) for v in values) + ")"


def _progress_printer(say: Callable[[str], None]) -> Callable[[str], None]:
    """Wrap progress: long queries show DuckDB's own progress bar on a TTY."""
    import sys

    def announce(sql_head: str) -> None:
        say(f"running: {sql_head.strip().splitlines()[0][:90]}")

    if sys.stderr.isatty():
        try:
            import duckdb

            duckdb.default_connection().execute("SET enable_progress_bar = true")
        except Exception:  # pragma: no cover
            pass
    return announce


def _scanner_dsn(dsn: str) -> str:
    """Strip psycopg-only options that the DuckDB scanner cannot parse."""
    if "://" in dsn:
        return dsn
    keep = []
    for part in dsn.split():
        if part.lower().startswith(("connect_timeout=", "options=")):
            continue
        keep.append(part)
    return " ".join(keep)


__all__ = ["DEFAULT_SOURCE_VOCABULARIES", "ExtractReport", "extract_cdm"]
