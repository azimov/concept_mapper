"""Athena CSV vocabulary repository.

Athena's downloadable vocabulary bundle is a directory of tab-separated
``CONCEPT.csv``, ``CONCEPT_RELATIONSHIP.csv`` and friends. For interactive
exploration the files are far too large to load into memory on every request,
so this backend loads them **once** into a persistent DuckDB database and reads
from that. The first call converts the bundle (a few minutes for the full
Athena download); later calls open the database in milliseconds.

This is how the explorer serves a vocabulary when the user has no database but
does have an Athena download, and it is the source of Athena's own
``CONCEPT.CONCEPT_COUNT`` / ``CONCEPT.SOURCE_COUNT`` columns when the bundle
contains them.
"""

from __future__ import annotations

from pathlib import Path

from concept_mapper.repository.duckdb_repo import DuckDBRepository

_REQUIRED = ("CONCEPT.csv", "CONCEPT_RELATIONSHIP.csv")
_OPTIONAL = ("CONCEPT_ANCESTOR.csv", "CONCEPT_SYNONYM.csv")


def _read_csv_sql(path: Path) -> str:
    tsv = path.read_bytes()[:4096].count(b"\t") > path.read_bytes()[:4096].count(b",")
    delim = "\t" if tsv else ","
    return f"read_csv_auto('{path.as_posix()}', header=true, delim='{delim}', quote='', escape='')"


def build_athena_duckdb(csv_dir: str | Path, db_path: str | Path, force: bool = False) -> Path:
    """Convert an Athena CSV directory into a DuckDB file (idempotent).

    The database is rebuilt when ``force`` is set or when a required CSV is
    newer than the database file.
    """
    import duckdb

    csv_dir = Path(csv_dir)
    db_path = Path(db_path)
    for name in _REQUIRED:
        if not (csv_dir / name).exists():
            raise FileNotFoundError(f"Missing {name} in {csv_dir}")
    if db_path.exists() and not force:
        newest = max(
            (csv_dir / name).stat().st_mtime
            for name in _REQUIRED + _OPTIONAL
            if (csv_dir / name).exists()
        )
        if db_path.stat().st_mtime >= newest:
            return db_path

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".building.duckdb")
    if tmp.exists():
        tmp.unlink()
    conn = duckdb.connect(str(tmp))
    try:
        for name in _REQUIRED + _OPTIONAL:
            path = csv_dir / name
            if not path.exists():
                continue
            table = name[: -len(".csv")].lower()
            conn.execute(f"CREATE TABLE {table} AS SELECT * FROM {_read_csv_sql(path)}")
        conn.execute("CHECKPOINT")
    finally:
        conn.close()
    tmp.replace(db_path)
    return db_path


class AthenaCsvRepository(DuckDBRepository):
    """DuckDB repository over a converted Athena bundle.

    Args:
        duckdb_path: Database produced by :func:`build_athena_duckdb`.
        csv_dir: Bundle directory; when given, the database is built on demand.
    """

    def __init__(self, duckdb_path: str | Path, csv_dir: str | Path | None = None):
        path = Path(duckdb_path)
        if not path.exists():
            if csv_dir is None:
                raise FileNotFoundError(f"Athena database not found: {path}")
            build_athena_duckdb(csv_dir, path)
        super().__init__(db_path=str(path))
        self.supports_ancestors = True
        tables = {
            row[0]
            for row in self._conn.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        }
        self.has_athena_counts = "concept_count" in {
            c[0].lower() for c in self._conn.execute("DESCRIBE concept").fetchall()
        }
        self.has_synonyms = "concept_synonym" in tables
        self._has_synonyms = self.has_synonyms

    @property
    def _keyword_synonyms(self) -> str | None:  # type: ignore[override]
        if not getattr(self, "_has_synonyms", False):
            return None
        return (
            "SELECT concept_id, .lower(concept_synonym_name) AS name FROM concept_synonym"
        )
