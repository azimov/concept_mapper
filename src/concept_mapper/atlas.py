"""Integration with OHDSI ATLAS 3 through ``ohdsi-atlas-client``.

Two jobs live here:

* :class:`AtlasGateway` -- one place to build and hold an ATLAS client from
  configuration, so the API and explorer share discovery and key handling.
* :func:`push_concept_set` -- create or update a concept set in ATLAS from the
  Circe expression the mapper built.

The client is optional. Everything degrades gracefully when it is absent or
unauthenticated: exploration still works against the vocabulary, and export
returns a dry-run payload with ``"created": false`` and a reason.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger("concept_mapper.atlas")

_MISSING_CLIENT = (
    "ohdsi-atlas-client is not installed. Install it with "
    "'pip install concept-mapper[api]' (or [explorer])."
)


def atlas_available() -> bool:
    try:
        import ohdsi_atlas_client  # noqa: F401
    except ImportError:
        return False
    return True


class AtlasGateway:
    """Builds an ``atlas3-clients`` client from arguments or environment.

    Environment:
        ``OHDSI_ATLAS_URL`` -- ATLAS UI URL or the WebAPI root
        (e.g. ``http://127.0.0.1:8082/WebAPI``).
        ``OHDSI_ATLAS_CLIENT_API_KEY`` -- personal API key (X-API-KEY).
        ``CONCEPT_MAPPER_ATLAS_SOURCE_KEY`` -- default source key.

    The client never stores the key on startup (``use_keyring=False``) because a
    hosted app should read it from the platform's secret store on each start.
    """

    def __init__(
        self,
        url: str | None = None,
        api_key: str | None = None,
        *,
        timeout: float = 30.0,
        verify: bool = True,
    ):
        self.url = (url or os.environ.get("OHDSI_ATLAS_URL") or "").strip() or None
        self.api_key = (api_key or os.environ.get("OHDSI_ATLAS_CLIENT_API_KEY") or "").strip()
        self.timeout = timeout
        self.verify = verify
        self.client: Any | None = None
        if self.url and atlas_available():
            from ohdsi_atlas_client import Atlas

            self.client = Atlas(
                self.url,
                api_key=self.api_key or None,
                timeout=timeout,
                verify=verify,
                use_keyring=False,
            )

    @property
    def configured(self) -> bool:
        return self.client is not None

    @property
    def can_write(self) -> bool:
        return self.client is not None and bool(self.api_key)

    def sources(self) -> list[dict]:
        if self.client is None:
            return []
        return [
            {"source_key": s.source_key, "source_name": s.source_name}
            for s in self.client.sources.list()
        ]

    def health(self) -> dict:
        if not atlas_available():
            return {"available": False, "reason": _MISSING_CLIENT}
        if self.client is None:
            return {
                "available": False,
                "reason": "OHDSI_ATLAS_URL is not set",
            }
        try:
            return {
                "available": True,
                "api_url": self.client.api_url,
                "atlas_url": self.client.atlas_url,
                "version": self.client.version,
                "authenticated": bool(self.api_key),
                "sources": self.sources() if self.api_key else [],
            }
        except Exception as exc:
            return {"available": False, "reason": str(exc)[:500]}


def atlas_ui_url(client: Any) -> str:
    """The ATLAS UI root, e.g. ``http://127.0.0.1:8081/atlas``.

    ``ohdsi-atlas-client`` derives ``atlas_url`` from the URL it was given. When
    that is the WebAPI root (``http://host:8082/WebAPI``), the derived value is
    ``http://host:8082`` -- the WebAPI, not the UI. Allow an explicit
    ``OHDSI_ATLAS_UI_URL`` to win, and otherwise keep the derived value only
    when it does not point at a ``/WebAPI`` root.
    """
    override = (os.environ.get("OHDSI_ATLAS_UI_URL") or "").strip().rstrip("/")
    if override:
        return override
    derived = str(getattr(client, "atlas_url", "") or "").rstrip("/")
    api = str(getattr(client, "api_url", "") or "").rstrip("/")
    if derived and derived.lower().endswith("/webapi"):
        return derived[: -len("/WebAPI")]
    if derived == api and api.lower().endswith("/webapi"):
        return api[: -len("/WebAPI")]
    return derived


def concept_set_url(client: Any, concept_set_id: int) -> str:
    """Deep link into the ATLAS concept set view."""
    return f"{atlas_ui_url(client)}/#/conceptset/{int(concept_set_id)}/detail"


def _concept_payload(concept: dict) -> dict:
    """Normalise a concept to the WebAPI Circe shape (uppercase field names)."""
    if "CONCEPT_ID" in concept:
        return {
            "CONCEPT_ID": int(concept["CONCEPT_ID"]),
            "CONCEPT_NAME": concept.get("CONCEPT_NAME") or "",
            "STANDARD_CONCEPT": concept.get("STANDARD_CONCEPT") or "",
            "STANDARD_CONCEPT_CAPTION": concept.get("STANDARD_CONCEPT_CAPTION") or "",
            "INVALID_REASON": concept.get("INVALID_REASON") or "",
            "INVALID_REASON_CAPTION": concept.get("INVALID_REASON_CAPTION") or "",
            "CONCEPT_CODE": concept.get("CONCEPT_CODE") or "",
            "DOMAIN_ID": concept.get("DOMAIN_ID") or "",
            "VOCABULARY_ID": concept.get("VOCABULARY_ID") or "",
            "CONCEPT_CLASS_ID": concept.get("CONCEPT_CLASS_ID") or "",
        }
    caption = {"S": "Standard", "C": "Classification"}.get(concept.get("standard_concept") or "")
    invalid = {"D": "Deprecated", "U": "Updated"}.get(concept.get("invalid_reason") or "")
    return {
        "CONCEPT_ID": int(concept["concept_id"]),
        "CONCEPT_NAME": concept.get("concept_name") or "",
        "STANDARD_CONCEPT": concept.get("standard_concept") or "",
        "STANDARD_CONCEPT_CAPTION": caption,
        "INVALID_REASON": concept.get("invalid_reason") or "",
        "INVALID_REASON_CAPTION": invalid,
        "CONCEPT_CODE": concept.get("concept_code") or "",
        "DOMAIN_ID": concept.get("domain_id") or "",
        "VOCABULARY_ID": concept.get("vocabulary_id") or "",
        "CONCEPT_CLASS_ID": concept.get("concept_class_id") or "",
    }


def to_webapi_expression(expression: dict) -> dict:
    """Convert a mapper expression to the payload ``ohdsi-atlas-client`` expects.

    The mapper writes ``{"items": [{"concept": {...UPPERCASE...}, ...}]}``; the
    client accepts either the Circe shape or concept ids, but normalising here
    keeps ids as ints and drops a leading ``name``/``description`` wrapper.
    """
    items = expression.get("items")
    if items is None and isinstance(expression.get("concept_set"), dict):
        expression = expression["concept_set"]
        items = expression.get("items")
    result = []
    for item in items or []:
        concept = item.get("concept") or {}
        concept_id = concept.get("CONCEPT_ID", concept.get("concept_id", item.get("conceptId")))
        if concept_id is None:
            continue
        result.append(
            {
                "concept": (
                    _concept_payload(concept)
                    if concept
                    else {"CONCEPT_ID": int(concept_id)}
                ),
                "isExcluded": bool(item.get("isExcluded", False)),
                "includeDescendants": bool(item.get("includeDescendants", False)),
                "includeMapped": bool(item.get("includeMapped", False)),
            }
        )
    return {"items": result}


def push_concept_set(
    client: Any,
    *,
    name: str,
    expression: dict,
    description: str | None = None,
    source_key: str | None = None,
    create: bool = False,
    concept_set_id: int | None = None,
) -> dict:
    """Create or update a concept set in ATLAS.

    Returns a JSON-able report. When ``create`` is false (the default) nothing
    is written: the report is a dry run with the exact payload and the checks
    an agent should look at first.
    """
    payload = to_webapi_expression(expression)
    included = sum(1 for i in payload["items"] if not i["isExcluded"])
    excluded = len(payload["items"]) - included
    report: dict[str, Any] = {
        "created": False,
        "updated": False,
        "name": name,
        "description": description,
        "items": len(payload["items"]),
        "included": included,
        "excluded": excluded,
        "source_key": source_key,
        "concept_set_id": concept_set_id,
        "payload": payload,
    }
    if not atlas_available():
        report["reason"] = _MISSING_CLIENT
        return report
    if client is None:
        report["reason"] = "ATLAS is not configured (set OHDSI_ATLAS_URL)."
        return report
    if not create:
        report["reason"] = "dry run (pass create=true to write to ATLAS)"
        try:
            if source_key:
                report["count_included"] = client.concepts.count_included(source_key, payload)
                report["resolved_concept_ids"] = client.concepts.resolve(source_key, payload)[:200]
        except Exception as exc:
            report["preflight_error"] = str(exc)[:500]
        return report

    try:
        if concept_set_id is not None:
            concept_set = client.concept_sets.update(
                int(concept_set_id), name=name, description=description, expression=payload
            )
            report["updated"] = True
        else:
            concept_set = client.concept_sets.create(name, payload, description=description)
            report["created"] = True
        report["concept_set_id"] = concept_set.id
        report["atlas_url"] = concept_set_url(client, concept_set.id)
        if source_key:
            report["count_included"] = client.concepts.count_included(source_key, payload)
    except Exception as exc:
        logger.warning("ATLAS concept set write failed: %s", exc)
        report["error"] = str(exc)[:1000]
        report["created"] = False
    return report
