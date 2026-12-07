"""WebAPI-only mode: no database, no DuckDB cache, just an ATLAS URL and key.

These tests use a stub client that answers the handful of WebAPI endpoints the
repository calls, so they run anywhere. ``tests/test_service.py`` covers the
same paths against a live stack when one is available.
"""

from __future__ import annotations

import os

import pytest

from concept_mapper.models import ConceptRow
from concept_mapper.repository.webapi_repo import WebApiRepository


def concept(cid, code, vocab, standard="N", name=None, domain="Condition"):
    return {
        "CONCEPT_ID": cid,
        "CONCEPT_NAME": name or f"Concept {code}",
        "CONCEPT_CODE": code,
        "VOCABULARY_ID": vocab,
        "DOMAIN_ID": domain,
        "CONCEPT_CLASS_ID": "4-char billing code",
        "STANDARD_CONCEPT": standard,
        "INVALID_REASON": "V",
    }


RELATED = {
    # E11.9 -> Type 2 diabetes mellitus, plus its ICD parent
    35206882: [
        {**concept(201826, "44054006", "SNOMED", "S", "Type 2 diabetes mellitus"),
         "RELATIONSHIPS": [{"RELATIONSHIP_NAME": "Non-standard to Standard map (OMOP)"}]},
        {**concept(1567956, "E11", "ICD10CM"), "RELATIONSHIPS": [{"RELATIONSHIP_NAME": "Is a"}]},
    ],
}
MAPPED = {
    201826: [
        concept(35206882, "E11.9", "ICD10CM"),
        concept(44836914, "250.00", "ICD9CM"),
        concept(201826, "44054006", "SNOMED", "S"),
    ]
}


class StubClient:
    """Answers the WebAPI endpoints WebApiRepository uses."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | list | None]] = []

    def request(self, method, path, params=None, json=None, **_kwargs):
        self.calls.append((method, path, json if json is not None else params))
        if "/lookup/sourcecodes" in path:
            codes = {str(c).upper() for c in (json or [])}
            data = []
            if "E11.9" in codes:
                data.append(concept(35206882, "E11.9", "ICD10CM"))
            if "250.00" in codes:
                data.append(concept(44836914, "250.00", "ICD9CM"))
            return data
        if "/lookup/identifiers" in path:
            return [concept(201826, "44054006", "SNOMED", "S", "Type 2 diabetes mellitus")
                    for i in (json or []) if i == 201826]
        if path.endswith("/related"):
            cid = int(path.split("/concept/")[1].split("/")[0])
            return RELATED.get(cid, [])
        if "/lookup/mapped" in path:
            return [concept(c["CONCEPT_ID"], c["CONCEPT_CODE"], c["VOCABULARY_ID"])
                    for cid in (json or []) for c in MAPPED.get(cid, [])]
        if path.endswith("/descendants"):
            # WebAPI includes the concept itself in its own descendant list.
            return [concept(201826, "44054006", "SNOMED", "S"),
                    concept(766253, "OMOP5181808", "SNOMED", "S")]
        if "/search" in path:
            if method == "GET":
                query = (params or {}).get("query", "")
            else:
                query = (json or {}).get("QUERY", "")
            if "E11" in str(query):
                return [concept(35206882, "E11.9", "ICD10CM"),
                        concept(35206884, "E11.65", "ICD10CM")]
            if "diabetes" in str(query).lower():
                return [concept(201826, "44054006", "SNOMED", "S", "Type 2 diabetes mellitus")]
            return []
        if "/conceptRecordCount" in path:
            return [{str(cid): [0, 0, 0, 0]} for cid in (json or [])]
        return []


@pytest.fixture
def repo():
    stub = StubClient()
    r = WebApiRepository(stub, "TEST")
    r._stub = stub
    yield r
    r.close()


def test_source_code_resolves_to_standard_concept(repo):
    rows = repo.find_concepts(["E119"], ["ICD10CM", "ICD9CM"])
    assert [r.concept_id for r in rows] == [35206882]

    rels = repo.get_relationships([35206882], ["Maps to", "Maps to value"])
    mapped_to = [r for r in rels if r.relationship_id == "Maps to"]
    assert [(r.concept_id_1, r.concept_id_2) for r in mapped_to] == [(35206882, 201826)]
    # Hierarchy parents are reported too, tagged "Is a"; the mapping engine
    # only chases "Maps to".
    assert any(r.relationship_id == "Is a" for r in rels)


def test_dotted_spelling_is_tried(repo):
    # "250.00" compacts to "25000"; the lookup must also try "250.00".
    rows = repo.find_concepts(["25000"], ["ICD9CM"])
    assert [r.concept_code for r in rows] == ["250.00"]


def test_vocabulary_filter_is_applied_locally(repo):
    rows = repo.find_concepts(["25000"], ["ICD10CM"])
    assert rows == []


def test_reverse_mapping_lists_sibling_codes(repo):
    rows = repo.reverse_maps_to([201826], ["ICD10CM", "ICD9CM"])
    codes = sorted(r.source_concept_code for r in rows)
    assert codes == ["250.00", "E11.9"]           # SNOMED self-mapping excluded
    assert {r.standard_concept_id for r in rows} == {201826}


def test_reverse_mapping_is_cached(repo):
    repo.reverse_maps_to([201826], ["ICD10CM"])
    before = len(repo._stub.calls)
    repo.reverse_maps_to([201826], ["ICD10CM"])
    assert len(repo._stub.calls) == before


def test_concepts_are_batched_and_cached(repo):
    rows = repo.get_concepts([201826, 999999])
    assert set(rows) == {201826}
    before = len(repo._stub.calls)
    repo.get_concepts([201826])
    assert len(repo._stub.calls) == before, "cached concepts must not re-request"


def test_descendants_exclude_the_concept_itself(repo):
    assert repo.get_descendants([201826]) == {201826: [766253]}


def test_record_counts_from_results_cache(repo):
    counts = repo.count_in_table("condition_occurrence", "condition_concept_id", [201826])
    assert counts == {201826: 0}


def test_text_search_filters_by_vocabulary_locally(repo):
    rows = repo.search_by_text("diabetes")
    assert [r.concept_id for r in rows] == [201826]


def test_wildcard_expansion_uses_search(repo):
    import re

    pattern = "^" + re.escape("E11") + ".*$"
    rows = repo.find_concepts_by_regex(pattern, ["ICD10CM"])
    assert {r.concept_code for r in rows} == {"E11.9", "E11.65"}


def test_close_clears_caches(repo):
    repo.get_concepts([201826])
    repo.reverse_maps_to([201826], ["ICD10CM"])
    repo.close()
    assert repo._concept_cache == {}
    assert repo._mapped_cache == {}


def test_concept_row_shape():
    row = ConceptRow.from_row(
        {
            "concept_id": 1,
            "concept_name": "X",
            "concept_code": "X",
            "vocabulary_id": "SNOMED",
            "domain_id": "Condition",
            "concept_class_id": "Disorder",
        }
    )
    assert row.concept_id == 1
    assert row.standard_concept is None


def test_webapi_is_selected_automatically_from_environment(monkeypatch):
    """`OHDSI_ATLAS_URL` alone must select WebAPI-only mode, not the CSV default."""
    from concept_mapper import service as service_module

    captured = {}

    class FakeGateway:
        def __init__(self, url=None, api_key=None):
            captured["url"] = url
            self.client = FakeClient()

    class FakeSourceList:
        def list(self):
            return [type("S", (), {"source_key": "SYNTHEA10K"})()]

    class FakeClient:
        def __init__(self):
            self.sources = FakeSourceList()

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CONCEPT_MAPPER_CSV_DIR", raising=False)
    monkeypatch.setenv("OHDSI_ATLAS_URL", "http://example.test/WebAPI")
    monkeypatch.setenv("CONCEPT_MAPPER_COUNTS", "none")
    import concept_mapper.atlas as atlas_module

    monkeypatch.setattr(atlas_module, "AtlasGateway", FakeGateway, raising=False)
    svc = service_module.ConceptMapService.from_env()
    assert type(svc.repo).__name__ == "WebApiRepository"
    assert svc.repo.source_key == "SYNTHEA10K"
    assert captured["url"] == "http://example.test/WebAPI"
    svc.close()


def test_no_configuration_gives_actionable_error(monkeypatch):
    from concept_mapper.service import ConceptMapService, ServiceError

    for name in ("DATABASE_URL", "OHDSI_ATLAS_URL", "CONCEPT_MAPPER_CSV_DIR",
                 "CONCEPT_MAPPER_ATHENA_DIR", "CONCEPT_MAPPER_SOURCE_CACHE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(os.path.dirname(__file__))
    with pytest.raises(ServiceError) as excinfo:
        ConceptMapService.from_env(athena_db="/nonexistent/athena.duckdb")
    assert "OHDSI_ATLAS_URL" in str(excinfo.value) or "Athena" in str(excinfo.value)
