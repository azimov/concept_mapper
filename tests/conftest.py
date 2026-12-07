"""Shared fixtures: paths, a live-lab opt-in, and a service over real Postgres."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from concept_mapper.repository import DuckDBRepository

FIXTURES = Path(__file__).parent / "fixtures"
DOCUMENTS = FIXTURES / "documents"

LAB_DSN = os.environ.get(
    "CONCEPT_TEST_DSN", "postgresql://postgres:mypass@127.0.0.1:5432/postgres"
)


def _postgres_available() -> bool:
    try:
        import psycopg
    except ImportError:
        return False
    try:
        with psycopg.connect(LAB_DSN, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM vocab.concept WHERE concept_id = 201826")
                return cur.fetchone() is not None
    except Exception:
        return False


requires_lab = pytest.mark.skipif(
    os.environ.get("CONCEPT_TEST_LIVE", "1") == "0" or not _postgres_available(),
    reason="needs the OHDSI lab PostgreSQL (set CONCEPT_TEST_DSN or start the lab)",
)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def documents_dir() -> Path:
    return DOCUMENTS


@pytest.fixture
def repo() -> DuckDBRepository:
    r = DuckDBRepository(csv_dir=str(FIXTURES))
    yield r
    r.close()


@pytest.fixture(scope="session")
def lab_service():
    """A service over the live lab vocabulary (no count cache)."""
    if not _postgres_available():
        pytest.skip("live lab database not available")
    from concept_mapper.repository import PostgresRepository
    from concept_mapper.service import ConceptMapService

    repo = PostgresRepository(LAB_DSN, "vocab", statement_timeout_ms=180_000)
    service = ConceptMapService(repo, cache_ttl=0)
    yield service
    service.close()


@pytest.fixture(scope="session")
def lab_cdm_provider(lab_service):
    from concept_mapper.counts import CdmCountProvider

    return CdmCountProvider(lab_service.repo, "cdm")
