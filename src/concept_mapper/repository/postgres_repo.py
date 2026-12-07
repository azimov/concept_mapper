"""PostgreSQL-backed vocabulary repository (an OMOP CDM/vocabulary schema).

This is the backend used by the OHDSI lab (``vocab`` schema) and by any
PostgreSQL CDM. Only the optional ``psycopg`` dependency is required, so the
package still imports cleanly on Databricks/DuckDB-only installs.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from concept_mapper.repository.base import VocabularyRepository, quote


def _qualify(name: str, schema: str | None) -> str:
    """Return ``schema.name`` with each part double-quoted safely."""
    parts = [p.strip() for p in (schema or "").split(".") if p.strip()]
    if not parts:
        return name
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts) + f".{name}"


class PostgresRepository(VocabularyRepository):
    """Vocabulary access against ``<schema>.concept`` and friends.

    Query JIT is disabled for the connection. The Athena vocabulary tables are
    large enough that PostgreSQL's JIT compiler adds several seconds of
    compilation to the mapping scans while the queries themselves run in well
    under a second; this is the difference between an app that feels instant and
    one that feels broken.

    Args:
        dsn: libpq connection string or ``postgresql://`` URL.
        schema: Schema holding ``concept``, ``concept_relationship`` and
            ``concept_ancestor`` (e.g. ``vocab``). Empty means search_path.
        connect_timeout: Seconds to wait for a connection.
        statement_timeout_ms: Per-statement timeout; protects a web app from
            runaway regex scans over the full vocabulary. Athena's
            ``concept_relationship`` is large and only indexable on one side,
            so reverse lookups take seconds; the default allows for that.
    """

    def __init__(
        self,
        dsn: str,
        schema: str | None = None,
        *,
        connect_timeout: int = 10,
        statement_timeout_ms: int = 120_000,
    ):
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise ImportError(
                "The postgres backend needs psycopg. Install it with "
                "'pip install concept-mapper[postgres]'."
            ) from exc
        self._schema = schema
        self.supports_ancestors = True
        self._conn = psycopg.connect(dsn, connect_timeout=connect_timeout, autocommit=True)
        self._conn.execute(f"SET statement_timeout = {int(statement_timeout_ms)}")
        self._conn.execute("SET jit = off")
        # The app runs a handful of statements per request; a custom plan is faster.
        self._conn.execute("SET plan_cache_mode = force_custom_plan")

    @property
    def schema(self) -> str | None:
        return self._schema

    def _table(self, name: str, catalog: str | None = None, schema: str | None = None) -> str:
        return _qualify(name, schema or self._schema)

    @property
    def _keyword_synonyms(self) -> str | None:  # type: ignore[override]
        return (
            f"SELECT concept_id, concept_synonym_name AS name "
            f"FROM {self._table('concept_synonym')}"
        )

    def _regex_predicate(self, column: str, pattern: str) -> str:
        # PostgreSQL regexps are case-sensitive; the (?i) inline flag is used.
        return f"{column} ~* {quote(pattern)}"

    def _fetch(self, sql: str) -> list[dict]:
        with self._conn.cursor() as cur:
            cur.execute(sql)
            columns = [d.name for d in cur.description or []]
            return [
                dict(zip(columns, row, strict=False)) for row in cur.fetchall()
            ]

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> list[dict]:
        """Run an arbitrary read-only query (used by count backends and diagnostics)."""
        with self._conn.cursor() as cur:
            cur.execute(sql, tuple(params) if params is not None else None)
            if cur.description is None:
                return []
            columns = [d.name for d in cur.description]
            return [dict(zip(columns, row, strict=False)) for row in cur.fetchall()]

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            try:
                self._conn.close()
            except Exception:  # pragma: no cover - best effort
                pass
            self._conn = None

    def __enter__(self) -> PostgresRepository:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
