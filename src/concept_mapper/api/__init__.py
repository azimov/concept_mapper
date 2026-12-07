"""FastAPI application for concept-mapper (agent API)."""

from concept_mapper.api.app import app, get_service, set_service

__all__ = ["app", "get_service", "set_service"]
