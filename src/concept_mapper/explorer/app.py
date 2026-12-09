"""Streamlit view over the concept-mapper CLI.

A single screen: paste the codes from an ICD codelist, map them to OHDSI
standard concepts, review what moved, and download the same files the CLI
writes (`concept_set.xlsx` and `concept_set.json`).

The point is to make the step from "a list of ICD codes" to "a concept set that
counts the right patients" fast and visible: which code did not map, which
standard concept is broader than the codes you gave it, and which other codes
feed the same concept.

Everything here calls :class:`concept_mapper.service.ConceptMapService` and
:func:`concept_mapper.output.excel.write_workbook`, the same code paths as
``concept-mapper map``, so the browser and the CLI cannot disagree.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

# Import from wherever the bundle is assembled: an installed package, a vendored
# copy beside this file (Posit Connect), or the checkout's src/ tree.
_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (
    None,  # whatever is already on sys.path (installed package / Connect bundle)
    os.path.dirname(_HERE),  # a vendored concept_mapper/ next to this package
    os.path.join(_HERE, os.pardir, os.pardir, os.pardir),  # checkout: src/
):
    if _candidate and _candidate not in sys.path:
        sys.path.insert(0, os.path.abspath(_candidate))
    try:
        from concept_mapper.config import DEFAULT_SOURCE_VOCABULARIES
        from concept_mapper.output.concept_set import build_concept_set
        from concept_mapper.output.excel import write_workbook
        from concept_mapper.service import ConceptMapService, MapOptions, ServiceError

        break
    except ImportError:
        continue
else:  # pragma: no cover - only when deployment is broken
    raise SystemExit(
        "concept_mapper is not importable. Install it (pip install -e .) or run the app "
        "from a bundle that includes the package."
    )

st.set_page_config(
    page_title="OHDSI concept mapper",
    page_icon="🩺",
    layout="wide",
)

SOURCE_VOCABULARIES = list(DEFAULT_SOURCE_VOCABULARIES)
DOMAINS = ["Condition", "Drug", "Procedure", "Measurement", "Observation", "Device", "Visit"]

EXAMPLE = """E11.9
250.00
C01.9"""


# ----------------------------------------------------------------------
# Service and helpers
# ----------------------------------------------------------------------


@st.cache_resource(show_spinner="Connecting to the vocabulary…")
def get_service() -> ConceptMapService:
    return ConceptMapService.from_env()


def parse_codes(text: str) -> list[str]:
    """One code per line, or comma/semicolon separated, as `--codes` does."""
    codes: list[str] = []
    for line in (text or "").splitlines():
        for piece in line.replace(";", ",").split(","):
            piece = piece.strip()
            if piece:
                codes.append(piece)
    return list(dict.fromkeys(codes))


def fmt(value: int | None) -> str:
    return "—" if value is None else f"{value:,}"


def workbook_bytes(report, excluded_result) -> bytes:
    """The CLI's workbook, written to memory for download."""
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    handle.close()
    try:
        write_workbook(handle.name, report, excluded_result)
        return Path(handle.name).read_bytes()
    finally:
        Path(handle.name).unlink(missing_ok=True)


def concept_set_json(result, report, name: str, excluded_result) -> str:
    """The CLI's concept_set.json, including any suggested exclusions."""
    data = build_concept_set(result, report.exclusions, excluded_result)
    return json.dumps({"name": name, **data}, indent=2)


# ----------------------------------------------------------------------
# Rendering
# ----------------------------------------------------------------------


def render_summary(report, result) -> None:
    missed = len(report.missed)
    cols = st.columns(5)
    cols[0].metric("Codes given", len(result.source_matches))
    cols[1].metric("Mapped", len(result.source_matches) - missed)
    cols[2].metric("Not mapped", missed)
    cols[3].metric("Standard concepts", len(result.standard_ids))
    cols[4].metric("Broader than your codes", len(report.added))
    if result.count_source:
        st.caption(f"Counts: {result.count_source}")
    for note in result.count_notes:
        st.info(note)


def source_table(result) -> pd.DataFrame:
    rows = []
    for match in result.source_matches:
        src = match.source_concept
        rows.append(
            {
                "Your code": match.input_code,
                "Matched": match.matched_code or "",
                "How": match.match_type,
                "Source concept": src.concept_name if src else "",
                "Vocabulary": src.vocabulary_id if src else "",
                "Standard concept(s)": ", ".join(str(i) for i in match.standard_concept_ids),
                "Count": match.source_record_count,
                "Status": match.status,
                "Notes": "; ".join(match.notes),
            }
        )
    return pd.DataFrame(rows)


def standard_table(result) -> pd.DataFrame:
    rows = []
    for concept_id in result.standard_ids:
        standard = result.standard_concepts[concept_id]
        rows.append(
            {
                "Concept ID": concept_id,
                "Standard concept": standard.concept.concept_name,
                "Code": standard.concept.concept_code,
                "Vocabulary": standard.concept.vocabulary_id,
                "Domain": standard.concept.domain_id,
                "Your codes": ", ".join(standard.source_codes),
                "Records": standard.record_count,
                "Persons": standard.person_count,
                "Broader": "⚠️" if standard.is_overbroad else "",
                "Other codes": len(standard.extra_source_codes),
            }
        )
    return pd.DataFrame(rows)


def overbreadth_table(result) -> pd.DataFrame:
    rows = []
    for concept_id in result.standard_ids:
        standard = result.standard_concepts[concept_id]
        if not standard.is_overbroad:
            continue
        rows.append(
            {
                "Standard concept": standard.concept.concept_name,
                "Your codes": ", ".join(standard.source_codes),
                "Other codes that also map here": ", ".join(standard.extra_source_codes[:12])
                + (" …" if len(standard.extra_source_codes) > 12 else ""),
                "How many others": len(standard.extra_source_codes),
            }
        )
    return pd.DataFrame(rows)


def render_mapping(service: ConceptMapService, result, report, excluded_result) -> None:
    render_summary(report, result)

    tabs = st.tabs(["Your codes", "Standard concepts", "Broader than your codes", "Download"])
    with tabs[0]:
        st.dataframe(source_table(result), width="stretch", hide_index=True, height=360)
        if report.missed:
            st.warning(
                f"{len(report.missed)} code(s) did not map to a standard concept. Check the "
                "spelling and the vocabularies selected in the sidebar."
            )
    with tabs[1]:
        st.dataframe(standard_table(result), width="stretch", hide_index=True, height=360)
        choices = [
            f"{row['Concept ID']} — {row['Standard concept']}"
            for row in standard_table(result).to_dict("records")
        ]
        picked = st.selectbox("Inspect a standard concept", ["—"] + choices)
        if picked != "—":
            concept_id = int(picked.split(" ")[0])
            standard = result.standard_concepts[concept_id]
            st.caption(
                "Every source code that maps to this concept. Codes in bold are the ones you "
                "gave; the rest are why the concept is broader than your list."
            )
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Source code": s.concept_code,
                            "Vocabulary": s.vocabulary_id,
                            "Records": s.record_count,
                            "In your list": "yes" if s.in_input else "",
                        }
                        for s in standard.source_counts[:300]
                    ]
                ),
                width="stretch",
                hide_index=True,
                height=300,
            )
    with tabs[2]:
        table = overbreadth_table(result)
        if table.empty:
            st.success("Every standard concept maps back only to the codes you gave.")
        else:
            st.write(
                "These standard concepts also map from codes you did not list, so they count "
                "more patients than your list describes. Review before using the concept set."
            )
            st.dataframe(table, width="stretch", hide_index=True)
    with tabs[3]:
        st.write("The same files `concept-mapper map` writes.")
        name = st.session_state.get("concept_set_name") or "Concept set"
        col_a, col_b = st.columns(2)
        with col_a:
            st.download_button(
                "Download concept_set.xlsx",
                data=workbook_bytes(report, excluded_result),
                file_name="concept_set.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
            )
            st.caption(
                "Sheets: Source Codes, Standard Concepts, Overbroad Source Codes, "
                "Standard vs Source, Summary."
            )
        with col_b:
            st.download_button(
                "Download concept_set.json",
                data=concept_set_json(result, report, name, excluded_result),
                file_name="concept_set.json",
                mime="application/json",
            )
            st.caption("Circe ConceptSetExpression; import into ATLAS or paste into a cohort.")


# ----------------------------------------------------------------------
# Sidebar
# ----------------------------------------------------------------------


def sidebar_options(service: ConceptMapService) -> MapOptions:
    defaults = MapOptions()
    status = service.status()
    with st.sidebar:
        st.header("Mapping options")
        vocabularies = st.multiselect(
            "Source vocabularies",
            SOURCE_VOCABULARIES,
            default=[v for v in SOURCE_VOCABULARIES if v in defaults.vocabularies],
            help="Codes are looked up in these, in this order.",
        )
        target = st.selectbox("Target vocabulary", ["SNOMED", "RxNorm", "LOINC", "None"])
        domains = st.multiselect("Restrict to domains", DOMAINS)
        overbroad = st.radio(
            "Broader standard concepts",
            ["flag", "keep", "exclude"],
            captions=[
                "Keep them and list them for review (recommended)",
                "Keep them without flagging",
                "Write them as excluded in the concept set",
            ],
        )
        st.divider()
        st.caption("**Vocabulary**")
        counts = status.get("counts") or {}
        label = counts.get("source_cache") or counts.get("live_cdm")
        if label:
            st.success(f"{label} ({'pre-computed' if counts.get('source_cache') else 'live CDM'})")
        elif status.get("backend") == "WebApiRepository":
            st.info("WebAPI (counts from Achilles)")
        else:
            st.warning("No counts configured")
        st.caption(f"Backend: {status.get('backend')}")
    return MapOptions(
        vocabularies=vocabularies or SOURCE_VOCABULARIES,
        target_vocabulary=None if target == "None" else target,
        domains=domains,
        overbroad_policy=overbroad,
    )


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------


def main() -> None:
    st.title("OHDSI concept mapper")
    st.caption(
        "Turn an ICD codelist into an OHDSI concept set. Paste codes, review what they map "
        "to and what they bring with them, then download the workbook and concept set."
    )

    try:
        service = get_service()
    except ServiceError as exc:
        st.error(f"concept-mapper is not configured: {exc}")
        st.markdown(
            "**WebAPI only (simplest):**\n"
            "```\n"
            "export OHDSI_ATLAS_URL=https://atlas.example.org\n"
            "export OHDSI_ATLAS_CLIENT_API_KEY=<key from ATLAS -> API keys>\n"
            "export CONCEPT_MAPPER_ATLAS_SOURCE_KEY=SYNTHEA10K   # optional\n"
            "```\n"
            "or point `DATABASE_URL` / `CONCEPT_MAPPER_SOURCE_CACHE` at a vocabulary."
        )
        return

    options = sidebar_options(service)

    col_name, col_codes = st.columns([1, 2])
    name = col_name.text_input("Concept set name", value="Concept set")
    codes_text = col_codes.text_area(
        "Codes — one per line, or comma separated",
        value=st.session_state.get("codes_text", EXAMPLE),
        height=170,
        key="codes_text",
    )
    exclude_text = st.text_input(
        "Codes to exclude (optional)",
        help="Mapped with the same rule and written as isExcluded in the concept set.",
        key="exclude_text",
    )

    run = st.button("Map codes", type="primary")
    if run:
        codes = parse_codes(codes_text)
        if not codes:
            st.error("Enter at least one code.")
            return
        with st.spinner("Mapping…"):
            try:
                result = service.map_codes(codes, options)
                report = service.validate(result, options)
                exclude_codes = parse_codes(exclude_text)
                excluded_result = (
                    service.map_codes(exclude_codes, options) if exclude_codes else None
                )
            except ServiceError as exc:
                st.error(str(exc))
                return
        st.session_state["mapping"] = (result, report, excluded_result, name)

    stored = st.session_state.get("mapping")
    if not stored:
        st.info("Enter codes and press **Map codes**.")
        return
    result, report, excluded_result, stored_name = stored
    st.session_state["concept_set_name"] = name or stored_name
    render_mapping(service, result, report, excluded_result)


if __name__ == "__main__":
    main()
