"""Agent-friendly HTTP API for concept-mapper.

Run it with::

    concept-mapper serve --port 8766
    # or
    uvicorn concept_mapper.api.app:app --port 8766

Everything an agent needs is under ``/api/v1``; the interactive OpenAPI docs
are at ``/docs`` and the raw schema at ``/openapi.json``. Responses are plain
JSON with stable field names, pagination, and an explicit ``notes`` list
wherever a decision was made on the caller's behalf.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from concept_mapper import __version__
from concept_mapper.service import ConceptMapService, MapOptions, ServiceError

logger = logging.getLogger("concept_mapper.api")

app = FastAPI(
    title="concept-mapper API",
    version=__version__,
    summary="Source codes -> OHDSI standard concepts -> ATLAS concept sets",
    description=(
        "Extracts source codes from published phenotype algorithms, maps them to "
        "standard concepts with pre-computed source counts, returns Circe concept "
        "sets and can create them in ATLAS 3. See /api/v1/agent/guide for a "
        "step-by-step workflow and /api/v1/agent/tools.json for tool schemas."
    ),
    license_info={"name": "Apache-2.0"},
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

_SERVICE_CACHE: dict[str, Any] = {}


def get_service() -> ConceptMapService:
    """The process-wide service (one vocabulary connection per worker)."""
    service = _SERVICE_CACHE.get("service")
    if service is None:
        service = ConceptMapService.from_env()
        _SERVICE_CACHE["service"] = service
    return service


def set_service(service: ConceptMapService | None) -> None:
    """Replace the service (tests and custom deployments)."""
    _SERVICE_CACHE["service"] = service


@app.exception_handler(ServiceError)
async def _service_error(_request, exc: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


# ----------------------------------------------------------------------
# Request models
# ----------------------------------------------------------------------


class MapRequest(BaseModel):
    codes: list[str] = Field(..., description="Source codes; patterns ('C01.*', 're:^E1') allowed")
    vocabularies: list[str] | None = Field(
        None, description="Source vocabularies (default ICD10CM, ICD9CM, ICDO3, ICD10PCS, ICD9Proc)"
    )
    target_vocabulary: str | None = Field("SNOMED", description="Standard vocabulary to keep")
    domains: list[str] = Field(
        default_factory=list, description="Target domains to keep, e.g. ['Condition']"
    )
    query: str = Field("", description="Filter standard concepts by name/code")
    overbroad_only: bool = Field(False, description="Only standard concepts that are too broad")
    sort: str = Field("name", description="name | count | overbroad | code")
    limit: int = Field(0, ge=0, le=2000, description="Page size (0 = all)")
    offset: int = Field(0, ge=0)


class ConceptSetRequest(MapRequest):
    name: str = Field("Concept set")
    description: str | None = None
    include_descendants: bool = False
    overbroad_policy: str = Field(
        "flag", description="flag (keep + report) | exclude | keep"
    )
    exclude_codes: list[str] = Field(default_factory=list)
    exclude_concepts: list[int] = Field(default_factory=list)
    create_in_atlas: bool = False
    source_key: str | None = Field(None, description="ATLAS source key")
    concept_set_id: int | None = Field(None, description="Update this ATLAS concept set")


class ExtractRequest(BaseModel):
    text: str | None = Field(None, description="Document text (HTML/markdown/plain)")
    vocabularies: list[str] | None = None
    require_cue: bool = Field(
        False, description="Only keep codes with an explicit vocabulary label nearby"
    )


class FromTextRequest(ExtractRequest):
    name: str = "Concept set from text"
    description: str | None = None
    target_vocabulary: str | None = "SNOMED"
    domains: list[str] = Field(default_factory=list)
    include_descendants: bool = False
    overbroad_policy: str = "flag"
    exclude_codes: list[str] = Field(default_factory=list)
    create_in_atlas: bool = False
    source_key: str | None = None


class AtlasExportRequest(BaseModel):
    codes: list[str] | None = Field(None, description="Codes to map first")
    concept_ids: list[int] | None = Field(None, description="Already-decided include ids")
    excluded_concept_ids: list[int] = Field(default_factory=list)
    name: str = "Concept set"
    description: str | None = None
    vocabularies: list[str] | None = None
    overbroad_policy: str = "flag"
    create: bool = Field(False, description="Actually write to ATLAS (default: dry run)")
    source_key: str | None = None
    concept_set_id: int | None = None


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _options(
    vocabularies: list[str] | None,
    target_vocabulary: str | None,
    domains: list[str] | None,
    include_descendants: bool = False,
    overbroad_policy: str = "flag",
) -> MapOptions:
    defaults = MapOptions()
    if overbroad_policy not in {"flag", "exclude", "keep"}:
        raise HTTPException(422, "overbroad_policy must be flag, exclude or keep")
    return MapOptions(
        vocabularies=list(vocabularies or defaults.vocabularies),
        target_vocabulary=target_vocabulary,
        domains=list(domains or []),
        include_descendants=include_descendants,
        overbroad_policy=overbroad_policy,
    )


def _updated_expression(document: dict, excluded: list[int]) -> dict:
    """Apply manual exclusions to a built concept set."""
    expression = dict(document.get("concept_set") or {})
    items = expression.get("items") or []
    seen = set()
    for item in items:
        concept_id = int(item["concept"]["CONCEPT_ID"])
        seen.add(concept_id)
        if concept_id in excluded:
            item["isExcluded"] = True
    document["concept_set"] = expression
    included = [
        int(i["concept"]["CONCEPT_ID"]) for i in items if not i.get("isExcluded")
    ]
    document["concept_ids"] = included
    document["excluded_concept_ids"] = sorted(
        set(excluded) | {int(i["concept"]["CONCEPT_ID"]) for i in items if i.get("isExcluded")}
    )
    return document


# ----------------------------------------------------------------------
# Meta
# ----------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def root() -> dict:
    return {
        "name": "concept-mapper API",
        "version": __version__,
        "docs": "/docs",
        "guide": "/api/v1/agent/guide",
        "status": "ok",
    }


@app.get("/healthz", tags=["meta"])
def healthz() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/api/v1/status", tags=["meta"], summary="Connected backends and count provenance")
def status() -> dict:
    return get_service().status()


@app.get("/api/v1/agent/guide", tags=["agent"], summary="How an agent should use this API")
def agent_guide() -> dict:
    service = get_service()
    return {
        **service.capabilities(),
        "status": service.status(),
        "tool_schema": "/api/v1/agent/tools.json",
    }


@app.get("/api/v1/agent/tools.json", tags=["agent"], summary="JSON tool schemas")
def agent_tools() -> dict:
    return ConceptMapService.tool_schema()


@app.get("/api/v1/vocabularies", tags=["meta"], summary="Source vocabularies available")
def vocabularies() -> dict:
    from concept_mapper.config import DEFAULT_SOURCE_VOCABULARIES

    return {
        "source_vocabularies": list(DEFAULT_SOURCE_VOCABULARIES),
        "default_target_vocabulary": "SNOMED",
        "domains": ["Condition", "Drug", "Procedure", "Measurement", "Observation",
                    "Device", "Visit", "Specimen"],
    }


# ----------------------------------------------------------------------
# Extraction
# ----------------------------------------------------------------------


@app.post("/api/v1/extract", tags=["extract"], summary="Find source codes in text")
def extract(request: ExtractRequest) -> dict:
    if not request.text or not request.text.strip():
        raise HTTPException(422, "text is required")
    service = get_service()
    result = service.extract(
        request.text, vocabularies=request.vocabularies, require_cue=request.require_cue
    )
    payload = result.as_dict()
    payload["next"] = (
        "POST the accepted codes to /api/v1/map, or the whole text to "
        "/api/v1/concept-set/from-text."
    )
    return payload


@app.post(
    "/api/v1/concept-set/from-text",
    tags=["extract"],
    summary="Extract codes from text and return a concept set",
)
def concept_set_from_text(request: FromTextRequest) -> dict:
    if not request.text or not request.text.strip():
        raise HTTPException(422, "text is required")
    service = get_service()
    options = _options(
        request.vocabularies,
        request.target_vocabulary,
        request.domains,
        request.include_descendants,
        request.overbroad_policy,
    )
    result = service.extract_and_map(
        request.text,
        options,
        name=request.name,
        exclude_codes=request.exclude_codes,
    )
    if request.create_in_atlas and result.get("concept_set"):
        result["atlas"] = service.export_to_atlas(
            result["concept_set"], source_key=request.source_key, create=True
        )
    return result


class UrlRequest(BaseModel):
    url: str
    name: str = "Concept set from URL"
    vocabularies: list[str] | None = None
    create_in_atlas: bool = False
    source_key: str | None = None


@app.post(
    "/api/v1/concept-set/from-url",
    tags=["extract"],
    summary="Fetch a document URL, extract codes, return a concept set",
    include_in_schema=False,
)
def concept_set_from_url(request: UrlRequest) -> dict:
    """Disabled unless ``CONCEPT_MAPPER_ALLOW_URL_FETCH=1``.

    Server-side fetching of arbitrary URLs is an SSRF risk on a shared host, so
    it is off by default: an agent should fetch the document itself and POST the
    text. When enabled, only http(s) URLs are accepted.
    """
    import os

    if os.environ.get("CONCEPT_MAPPER_ALLOW_URL_FETCH", "") not in {"1", "true", "yes"}:
        raise HTTPException(
            403,
            "URL fetching is disabled. Fetch the document yourself and POST its text to "
            "/api/v1/extract (or set CONCEPT_MAPPER_ALLOW_URL_FETCH=1).",
        )
    if not request.url.lower().startswith(("http://", "https://")):
        raise HTTPException(422, "Only http(s) URLs are supported")
    import httpx

    with httpx.Client(follow_redirects=True, timeout=30.0) as client:
        response = client.get(request.url)
        response.raise_for_status()
    text = response.text
    return concept_set_from_text(
        FromTextRequest(
            text=text,
            name=request.name,
            vocabularies=request.vocabularies,
            create_in_atlas=request.create_in_atlas,
            source_key=request.source_key,
        )
    )


# ----------------------------------------------------------------------
# Mapping
# ----------------------------------------------------------------------


@app.post("/api/v1/map", tags=["map"], summary="Map codes to standard concepts")
def map_codes_endpoint(request: MapRequest) -> dict:
    if not request.codes:
        raise HTTPException(422, "codes is required")
    service = get_service()
    options = _options(
        request.vocabularies, request.target_vocabulary, request.domains
    )
    result = service.map_codes(request.codes, options)
    return service.map_payload(
        result,
        query=request.query,
        overbroad_only=request.overbroad_only,
        sort=request.sort,
        limit=request.limit,
        offset=request.offset,
    )


@app.post("/api/v1/concept-set", tags=["concept set"], summary="Build a Circe concept set")
def concept_set(request: ConceptSetRequest) -> dict:
    if not request.codes:
        raise HTTPException(422, "codes is required")
    service = get_service()
    options = _options(
        request.vocabularies,
        request.target_vocabulary,
        request.domains,
        request.include_descendants,
        request.overbroad_policy,
    )
    result = service.map_codes(request.codes, options)
    excluded_result = (
        service.map_codes(request.exclude_codes, options) if request.exclude_codes else None
    )
    document = service.build_concept_set(
        result,
        name=request.name,
        description=request.description,
        options=options,
        excluded_result=excluded_result,
        exclude_concepts=request.exclude_concepts,
    )
    payload = document.as_dict()
    if excluded_result is not None and excluded_result.standard_ids:
        payload["excluded_concept_ids"] = sorted(
            set(payload["excluded_concept_ids"]) | set(excluded_result.standard_ids)
        )
    payload["atlas"] = service.export_to_atlas(
        document,
        source_key=request.source_key,
        create=request.create_in_atlas,
        concept_set_id=request.concept_set_id,
    )
    return payload


@app.post("/api/v1/atlas/concept-set", tags=["concept set"], summary="Create/update in ATLAS")
def atlas_concept_set(request: AtlasExportRequest) -> dict:
    service = get_service()
    if request.codes:
        options = _options(request.vocabularies, "SNOMED", [], False, request.overbroad_policy)
        result = service.map_codes(request.codes, options)
        document = service.build_concept_set(
            result, name=request.name, description=request.description, options=options
        )
        payload = document.as_dict()
    elif request.concept_ids:
        all_ids = request.concept_ids + request.excluded_concept_ids
        concepts = [service.get_concept(int(cid)) for cid in all_ids]
        if any(c is None for c in concepts):
            raise HTTPException(422, "One or more concept ids were not found")
        items = []
        excluded = set(request.excluded_concept_ids)
        for concept in concepts:
            items.append(
                {
                    "concept": concept,
                    "isExcluded": concept["concept_id"] in excluded,
                    "includeDescendants": False,
                    "includeMapped": False,
                }
            )
        payload = {
            "name": request.name,
            "concept_set": {"name": request.name, "description": request.description,
                            "items": items},
            "concept_ids": list(request.concept_ids),
            "excluded_concept_ids": list(request.excluded_concept_ids),
        }
        document = payload
    else:
        raise HTTPException(422, "Provide codes or concept_ids")
    payload["atlas"] = service.export_to_atlas(
        document,
        source_key=request.source_key,
        create=request.create,
        concept_set_id=request.concept_set_id,
    )
    return payload


# ----------------------------------------------------------------------
# Vocabulary browsing
# ----------------------------------------------------------------------


@app.get("/api/v1/search", tags=["vocabulary"], summary="Search codes or concept names")
def search(
    q: str = Query(..., description="Code, prefix, wildcard, regex or words"),
    vocabularies: Annotated[list[str] | None, Query()] = None,
    standard_only: bool = False,
    limit: int = Query(50, ge=1, le=500),
) -> dict:
    rows = get_service().search_concepts(
        q, vocabularies=vocabularies, standard_only=standard_only, limit=limit
    )
    return {"query": q, "count": len(rows), "results": rows}


@app.get("/api/v1/browse", tags=["vocabulary"], summary="Inspect one source code")
def browse(
    code: str = Query(..., description="Source code, prefix or pattern"),
    vocabularies: Annotated[list[str] | None, Query()] = None,
) -> dict:
    return get_service().browse(code, vocabularies=vocabularies)


@app.get("/api/v1/suggest", tags=["vocabulary"], summary="Autocomplete codes")
def suggest(q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=100)) -> dict:
    return {"query": q, "codes": get_service().suggest_codes(q, limit=limit)}


@app.get("/api/v1/concepts/{concept_id}", tags=["vocabulary"], summary="Fetch a concept")
def concept(concept_id: int) -> dict:
    row = get_service().get_concept(concept_id)
    if row is None:
        raise HTTPException(404, f"Concept {concept_id} not found")
    return row
