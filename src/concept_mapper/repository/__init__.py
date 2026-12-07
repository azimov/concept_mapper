"""Repository implementations.

The optional backends (Postgres, Athena CSVs) are imported lazily so that a
minimal install only needs DuckDB.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from concept_mapper.repository.base import VocabularyRepository
from concept_mapper.repository.duckdb_repo import DuckDBRepository

if TYPE_CHECKING:  # pragma: no cover - typing only
    from concept_mapper.repository.athena_csv_repo import AthenaCsvRepository
    from concept_mapper.repository.databricks_repo import DatabricksRepository
    from concept_mapper.repository.postgres_repo import PostgresRepository
    from concept_mapper.repository.webapi_repo import WebApiRepository

__all__ = [
    "VocabularyRepository",
    "DuckDBRepository",
    "AthenaCsvRepository",
    "DatabricksRepository",
    "PostgresRepository",
    "WebApiRepository",
]


def __getattr__(name: str) -> Any:
    if name == "AthenaCsvRepository":
        from concept_mapper.repository.athena_csv_repo import AthenaCsvRepository

        return AthenaCsvRepository
    if name == "DatabricksRepository":
        from concept_mapper.repository.databricks_repo import DatabricksRepository

        return DatabricksRepository
    if name == "PostgresRepository":
        from concept_mapper.repository.postgres_repo import PostgresRepository

        return PostgresRepository
    if name == "WebApiRepository":
        from concept_mapper.repository.webapi_repo import WebApiRepository

        return WebApiRepository
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
