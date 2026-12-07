"""Streamlit explorer for source vocabulary -> standard concept mappings.

Run locally::

    concept-mapper explore            # or: streamlit run app.py --server.port 8765

On Posit Connect deploy this file as the entry point of a Python + Streamlit
content item; ``rsconnect-python`` detects the framework from ``app.py``.

The app talks to the same :class:`concept_mapper.service.ConceptMapService` as
the API and CLI, so its numbers and provenance labels are identical. Heavy work
is kept behind buttons so the page stays responsive: building a concept set
re-renders the right pane only, and the vocabulary-wide SYNOMED name search is
explicitly opt-in.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import pandas as pd
import streamlit as st

# The app must import from wherever the bundle is assembled: an installed
# package, a vendored copy beside this file (Posit Connect), or the checkout's
# src/ tree. Try each in turn rather than assuming one layout.
_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (
    None,  # whatever is already on sys.path (installed package / Connect bundle)
    os.path.dirname(_HERE),  # a vendored concept_mapper/ next to this package
    os.path.join(_HERE, os.pardir, os.pardir, os.pardir),  # checkout: src/
):
    if _candidate and _candidate not in sys.path:
        sys.path.insert(0, os.path.abspath(_candidate))
    try:
        from concept_mapper.service import (  # noqa: F401
            ConceptDocument,
            ConceptMapService,
            MapOptions,
            ServiceError,
        )

        break
    except ImportError:
        continue
else:  # pragma: no cover - only when deployment is broken
    raise SystemExit(
        "concept_mapper is not importable. Install it (pip install -e .) or run the app "
        "from a bundle that includes the package."
    )

st.set_page_config(
    page_title="OHDSI source → standard concept explorer",
    page_icon="🩺",
    layout="wide",
)

SOURCE_VOCABULARIES = ["ICD10CM", "ICD9CM", "ICDO3", "ICD10PCS", "ICD9Proc", "NDC", "CPT4"]
DOMAINS = ["Condition", "Drug", "Procedure", "Measurement", "Observation", "Device", "Visit"]


# ----------------------------------------------------------------------
# Service and state
# ----------------------------------------------------------------------


@st.cache_resource(show_spinner="Connecting to the vocabulary…")
def get_service() -> ConceptMapService:
    return ConceptMapService.from_env()


def init_state() -> None:
    defaults: dict[str, Any] = {
        "working_codes": "E11.9\n250.00",
        "partial": None,  # (result, report) waiting for "Build concept set"
        "document": None,  # ConceptDocument
        "browse": None,
        "url_text": None,
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


def parse_codes(text: str) -> list[str]:
    parts: list[str] = []
    for line in (text or "").splitlines():
        for piece in line.replace(";", ",").split(","):
            piece = piece.strip()
            if piece:
                parts.append(piece)
    return list(dict.fromkeys(parts))


def options_from_sidebar(service: ConceptMapService) -> MapOptions:
    status = service.status()
    with st.sidebar:
        st.header("Mapping settings")
        vocabularies = st.multiselect(
            "Source vocabularies",
            SOURCE_VOCABULARIES,
            default=[v for v in SOURCE_VOCABULARIES[:5]],
            help="Codes are looked up in these vocabularies, in this order of preference.",
        )
        target = st.selectbox("Target (standard) vocabulary", ["SNOMED", "RxNorm", "LOINC", "None"])
        domains = st.multiselect("Restrict to domains", DOMAINS)
        include_descendants = st.checkbox(
            "Include descendants for every concept",
            help="Set includeDescendants on all items. Leave off while reviewing; "
            "descendants widen the set a lot.",
        )
        overbroad = st.radio(
            "Over-broad standard concepts",
            ["flag", "keep", "exclude"],
            captions=[
                "Keep them (recommended) and list them for review",
                "Keep them and do not flag them",
                "Write them as excluded",
            ],
            horizontal=False,
        )
        counts = status.get("counts", {})
        st.divider()
        st.caption("**Counts**")
        label = counts.get("source_cache") or counts.get("live_cdm")
        if label:
            kind = "pre-computed" if counts.get("source_cache") else "live CDM"
            st.success(f"{label} ({kind})")
        elif counts.get("atlas"):
            st.info("ATLAS Achilles results cache")
        else:
            st.warning("No count source configured")
        atlas = status.get("atlas") or {}
        st.caption("**ATLAS**")
        if atlas.get("available", atlas.get("version")):
            if atlas.get("authenticated"):
                st.success(f"Connected ({atlas.get('version')})")
            else:
                st.info("Reachable; read-only (no API key)")
        elif atlas.get("error") or atlas.get("reason"):
            st.warning(atlas.get("error") or atlas.get("reason"))
        else:
            st.warning("Not configured")
        st.caption(f"Vocabulary backend: {status.get('backend')}")
    return MapOptions(
        vocabularies=vocabularies or SOURCE_VOCABULARIES[:5],
        target_vocabulary=None if target == "None" else target,
        domains=domains,
        include_descendants=include_descendants,
        overbroad_policy=overbroad,
    )


# ----------------------------------------------------------------------
# Shared rendering
# ----------------------------------------------------------------------


def fmt_count(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{value:,}"


def render_summary(payload: dict) -> None:
    summary = payload.get("summary", {})
    cols = st.columns(6)
    cols[0].metric("Input codes", fmt_count(summary.get("input_codes")))
    cols[1].metric("Mapped", fmt_count(summary.get("mapped")))
    cols[2].metric("Unmapped", fmt_count(summary.get("unmapped")))
    cols[3].metric("Standard concepts", fmt_count(summary.get("standard_concepts")))
    cols[4].metric("Over-broad", fmt_count(summary.get("overbroad")))
    cols[5].metric("Records", fmt_count(summary.get("record_total")))
    provenance = payload.get("count_provenance") or {}
    if provenance.get("source"):
        st.caption(f"Counts: {provenance['source']}")
    for note in provenance.get("notes") or []:
        st.info(note)


def standard_frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Concept ID": r["concept_id"],
                "Concept": r["concept_name"],
                "Code": r["concept_code"],
                "Vocabulary": r["vocabulary_id"],
                "Domain": r["domain_id"],
                "Records": r.get("record_count"),
                "Persons": r.get("person_count"),
                "Over-broad": "⚠️" if r.get("overbroad") else "",
                "From your codes": ", ".join(r.get("source_codes") or []),
                "Other codes": r.get("extra_source_code_total", 0),
            }
            for r in rows
        ]
    )


def source_frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Code": r["input_code"],
                "Status": r["status"],
                "Match": r["match_type"],
                "Source concept": r.get("source_concept_name") or "",
                "Vocabulary": r.get("source_vocabulary_id") or "",
                "Standard concepts": ", ".join(str(i) for i in r.get("standard_concept_ids") or []),
                "Records (code)": r.get("record_count"),
                "Notes": "; ".join(r.get("notes") or []),
            }
            for r in rows
        ]
    )


def render_result(payload: dict) -> None:
    render_summary(payload)
    tab_matches, tab_standard, tab_review = st.tabs(
        ["Source codes", "Standard concepts", "Review & over-breadth"]
    )
    with tab_matches:
        st.dataframe(
            source_frame(payload.get("source_matches", [])),
            width="stretch",
            height=320,
            hide_index=True,
        )
    with tab_standard:
        rows = payload.get("standard_concepts", [])
        if rows:
            st.dataframe(
                standard_frame(rows), width="stretch", height=380, hide_index=True,
                column_config={
                    "Records": st.column_config.NumberColumn(format="%d"),
                    "Persons": st.column_config.NumberColumn(format="%d"),
                },
            )
            selected = st.selectbox(
                "Inspect a standard concept",
                [f"{r['concept_id']} — {r['concept_name']}" for r in rows],
                index=None,
            )
            if selected:
                concept_id = int(selected.split(" ")[0])
                row = next(r for r in rows if r["concept_id"] == concept_id)
                render_concept_detail(row)
        else:
            st.info("No standard concepts.")
    with tab_review:
        if payload.get("standard_concepts"):
            overbroad = [r for r in payload["standard_concepts"] if r.get("overbroad")]
            if overbroad:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Concept": r["concept_name"],
                                "Your codes": ", ".join(r.get("source_codes") or []),
                                "Other codes (sample)": ", ".join(
                                    (r.get("extra_source_codes") or [])[:8]
                                ),
                                "Other codes (count)": r.get("extra_source_code_total", 0),
                            }
                            for r in overbroad
                        ]
                    ),
                    width="stretch",
                    hide_index=True,
                )
        else:
            missed = [
                m for m in payload.get("source_matches", []) if m.get("status") != "mapped"
            ]
            if missed:
                st.warning("These input codes did not map:")
                st.dataframe(source_frame(missed), width="stretch", hide_index=True)
            else:
                st.success("Every input code mapped.")


def render_concept_detail(row: dict) -> None:
    left, right = st.columns([1, 1])
    with left:
        st.markdown(f"**{row['concept_name']}** ({row['vocabulary_id']} {row['concept_code']})")
        st.write(
            f"Records **{fmt_count(row.get('record_count'))}** · "
            f"Persons **{fmt_count(row.get('person_count'))}** · "
            f"Code from {row['source_codes'] and ', '.join(row['source_codes'])}"
        )
        if row.get("overbroad"):
            st.warning(
                f"{row.get('extra_source_code_total', len(row.get('extra_source_codes', [])))} "
                "other source codes also map to this standard concept."
            )
    with right:
        sources = row.get("source_record_counts") or row.get("top_source_codes") or []
        if sources:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Source code": s.get("concept_code"),
                            "Vocabulary": s.get("vocabulary_id"),
                            "Records": s.get("record_count"),
                            "In your list": "yes" if s.get("in_input") else "",
                        }
                        for s in sources[:60]
                    ]
                ),
                width="stretch",
                hide_rows=False,
                height=260,
            )


def render_document(document: ConceptDocument | dict, service: ConceptMapService,
                    atlas_status: dict) -> None:
    payload = document.as_dict() if isinstance(document, ConceptDocument) else document
    st.subheader(f"Concept set: {payload['name']}")
    st.caption(payload["concept_set"].get("description") or "")
    items = payload["concept_set"]["items"]
    included = [i for i in items if not i.get("isExcluded")]
    excluded = [i for i in items if i.get("isExcluded")]
    cols = st.columns(4)
    cols[0].metric("Included", len(included))
    cols[1].metric("Excluded", len(excluded))
    descendants = any(i.get("includeDescendants") for i in items)
    cols[2].metric("Descendants", "on" if descendants else "off")
    cols[3].metric("Codes mapped", payload["mapping"]["summary"]["mapped"])
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Concept ID": i["concept"]["CONCEPT_ID"],
                    "Concept": i["concept"]["CONCEPT_NAME"],
                    "Code": i["concept"]["CONCEPT_CODE"],
                    "Excluded": "yes" if i.get("isExcluded") else "",
                    "Descendants": "yes" if i.get("includeDescendants") else "",
                }
                for i in items
            ]
        ),
        width="stretch",
        hide_index=True,
    )
    for note in payload.get("notes") or []:
        st.info(note)
    with st.expander("Circe ConceptSetExpression (paste into ATLAS or a cohort definition)"):
        st.json(payload["concept_set"], expanded=False)
    st.download_button(
        "Download concept_set.json",
        data=json.dumps(payload["concept_set"], indent=2),
        file_name=f"{payload['name'].replace(' ', '_').lower()}.json",
        mime="application/json",
    )
    render_atlas_export(payload, service, atlas_status)


def render_atlas_export(payload: dict, service: ConceptMapService, atlas_status: dict) -> None:
    st.divider()
    st.markdown("**Send to ATLAS**")
    if not atlas_status.get("authenticated"):
        st.info(
            "ATLAS export needs OHDSI_ATLAS_URL and OHDSI_ATLAS_CLIENT_API_KEY "
            "(create a key in ATLAS → user menu → API keys). The concept set JSON above "
            "can still be imported manually."
        )
        return
    sources = atlas_status.get("sources") or []
    source_key = st.selectbox(
        "Source", sources, index=0 if sources else None, key="atlas_source"
    ) if sources else None
    col_a, col_b = st.columns([1, 1])
    with col_a:
        if st.button("Create in ATLAS", type="primary", key="atlas_create"):
            report = service.export_to_atlas(
                payload, source_key=source_key, create=True
            )
            if report.get("created"):
                st.success(f"Created concept set {report['concept_set_id']} in ATLAS")
                if report.get("atlas_url"):
                    st.markdown(f"[Open in ATLAS]({report['atlas_url']})")
                if "count_included" in report:
                    st.caption(f"ATLAS resolves {report['count_included']} concepts.")
            else:
                st.error(report.get("error") or report.get("reason") or "Not created")
    with col_b:
        if st.button("Dry run (pre-flight check)", key="atlas_dry"):
            report = service.export_to_atlas(payload, source_key=source_key, create=False)
            st.json({k: v for k, v in report.items() if k != "payload"})


# ----------------------------------------------------------------------
# Pages
# ----------------------------------------------------------------------


def page_explore(service: ConceptMapService, options: MapOptions) -> None:
    st.header("Explore a code")
    st.caption(
        "Look up a source code, see the standard concepts it maps to, how often they are "
        "used, and which neighbouring codes share the same standard concept."
    )
    with st.form("browse_form"):
        col_code, col_pattern = st.columns([1, 2])
        code = col_code.text_input("Code or pattern", value=st.session_state.get("browse_code", ""),
                                   placeholder="E11.9, 250.00, E11*, re:^I50\\.")
        col_pattern.caption("Wildcards (`E11*`) and regexes (`re:^I50\\.`) list several codes.")
        submitted = st.form_submit_button("Look up")
    if submitted and code.strip():
        st.session_state["browse_code"] = code.strip()
        st.session_state["browse"] = None
    lookup = st.session_state.get("browse_code")
    if not lookup:
        return
    result = st.session_state.get("browse")
    if result is None:
        with st.spinner("Looking up…"):
            try:
                result = service.browse(lookup, vocabularies=options.vocabularies)
            except ServiceError as exc:
                st.error(str(exc))
                return
        st.session_state["browse"] = result
    if not result.get("found"):
        st.warning(f"No concept has code {lookup!r} in {', '.join(options.vocabularies)}.")
        if result.get("suggestions"):
            st.dataframe(pd.DataFrame(result["suggestions"]), width="stretch", hide_index=True)
        return
    st.caption(f"Counts: {result.get('count_source')}")
    for source in result["source_concepts"]:
        with st.container(border=True):
            st.markdown(
                f"### {source['concept_name']}  \n"
                f"`{source['vocabulary_id']} {source['concept_code']}` · "
                f"concept {source['concept_id']} · "
                f"records in data: **{fmt_count(source.get('record_count'))}**"
                + (" · persons: **" + fmt_count(source.get("person_count")) + "**"
                   if source.get("person_count") is not None else "")
            )
            targets = source.get("standard_concepts") or []
            if not targets:
                st.warning("This code has no standard concept (unmapped in this vocabulary).")
            for target in targets:
                cols = st.columns([3, 1, 1])
                cols[0].markdown(
                    f"→ **{target['concept_name']}** ({target['vocabulary_id']} "
                    f"{target['concept_code']}, {target['concept_id']})"
                )
                cols[1].metric("Records", fmt_count(target.get("record_count")))
                cols[2].metric("Persons", fmt_count(target.get("person_count")))
    standards = result.get("standard_concepts") or []
    if standards:
        st.subheader("Standard concepts reached")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Concept ID": s["concept_id"],
                        "Concept": s["concept_name"],
                        "Code": s["concept_code"],
                        "Records": s.get("record_count"),
                        "Persons": s.get("person_count"),
                        "Source codes mapping here": ", ".join(
                            (s.get("source_codes_of_siblings") or [])[:15]
                        ),
                        "All codes (count)": s.get("sibling_count"),
                    }
                    for s in standards
                ]
            ),
            width="stretch",
            hide_index=True,
        )
        st.caption(
            "The last two columns show every ICD code that maps to the same standard "
            "concept: if a code you did not intend appears there, the standard concept is "
            "broader than your code."
        )
    if st.button("Add this code to the mapping pane"):
        current = parse_codes(st.session_state["working_codes"])
        for source in result["source_concepts"]:
            if source["concept_code"] not in current:
                current.append(source["concept_code"])
        st.session_state["working_codes"] = "\n".join(current)
        st.session_state["partial"] = None
        st.rerun()


def page_map(service: ConceptMapService, options: MapOptions) -> None:
    st.header("Map codes → concept set")
    st.caption(
        "Paste the codes from a phenotype algorithm, one per line or comma-separated. "
        "Wildcards (`E11*`) and regexes (`re:^I50\\.`) are expanded first."
    )
    text = st.text_area(
        "Source codes",
        value=st.session_state["working_codes"],
        height=180,
        key="codes_area",
    )
    st.session_state["working_codes"] = text
    col_a, col_b, col_c = st.columns([1, 1, 2])
    build = col_a.button("Map & build concept set", type="primary")
    remap = col_b.button("Map only (quick)")
    if remap:
        with st.spinner("Mapping…"):
            try:
                result = service.map_codes(parse_codes(text), options)
            except ServiceError as exc:
                st.error(str(exc))
                return
        st.session_state["partial"] = (result, service.map_payload(result))
        st.session_state["document"] = None
    if build:
        codes = parse_codes(text)
        if not codes:
            st.error("Enter at least one code.")
        else:
            with st.spinner("Mapping and validating…"):
                try:
                    result = service.map_codes(codes, options)
                    document = service.build_concept_set(
                        result, name="Concept set from codes", options=options
                    )
                except ServiceError as exc:
                    st.error(str(exc))
                    return
            st.session_state["document"] = document
            st.session_state["partial"] = (result, service.map_payload(result))
    partial = st.session_state.get("partial")
    if partial is None:
        st.info("Enter codes and choose an action.")
        return
    if build and st.session_state.get("document") is not None:
        left, right = st.columns([3, 2])
        with left:
            render_result(partial[1])
        with right:
            render_document(
                st.session_state["document"], service, service.status().get("atlas") or {}
            )
        return
    render_result(partial[1])
    if st.button("Build concept set from these codes"):
        document = service.build_concept_set(
            partial[0], name="Concept set from codes", options=options
        )
        st.session_state["document"] = document
        st.rerun()


def page_from_text(service: ConceptMapService, options: MapOptions) -> None:
    st.header("From a published algorithm")
    st.caption(
        "Paste a phenotype algorithm (Sentinel-style tables, a paper's methods section, "
        "markdown or HTML). Codes are found with the vocabulary labels around them; every "
        "hit keeps a snippet so you can check it."
    )
    with st.expander("Fetch a document by URL (optional)"):
        url = st.text_input("URL (PDF or HTML)", key="fetch_url")
        if st.button("Fetch", disabled=not url):
            try:
                import httpx

                response = httpx.get(url, timeout=30, follow_redirects=True)
                response.raise_for_status()
                st.session_state["url_text"] = response.text
                st.success(f"Fetched {len(response.text):,} characters")
            except Exception as exc:  # noqa: BLE001 - show any failure to the user
                st.error(f"Could not fetch: {exc}")
    text = st.text_area(
        "Algorithm text",
        value=st.session_state.get("url_text") or "",
        height=240,
        key="algorithm_text_area",
    )
    name = st.text_input("Concept set name", value="Concept set from algorithm")
    exclude_codes = st.text_input(
        "Codes to exclude (comma-separated)", help="e.g. codes that define an exclusion branch"
    )
    if st.button("Extract & build", type="primary"):
        if not text.strip():
            st.error("Paste some text first.")
            return
        with st.spinner("Extracting codes and mapping…"):
            outcome = service.extract_and_map(
                text,
                options,
                name=name,
                exclude_codes=parse_codes(exclude_codes),
            )
        extraction = outcome["extraction"]
        st.subheader("Codes found")
        if not extraction["codes"]:
            st.warning("No codes found.")
            for note in outcome.get("notes") or []:
                st.info(note)
            return
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Code": c["code"],
                        "Vocabulary": c["matched_vocabulary"] or c["vocabulary_id"],
                        "Confidence": c["confidence"],
                        "Verified": "yes" if c["verified"] else "no",
                        "Label seen": c["vocabulary_cue"] or "",
                        "Also known": ", ".join(c["alternatives"]),
                        "Context": c["snippet"],
                    }
                    for c in extraction["codes"]
                ]
            ),
            width="stretch",
            hide_index=True,
        )
        if outcome.get("concept_set"):
            document = outcome["concept_set"]
            st.session_state["document"] = document
            render_result(document["mapping"])
            render_document(document, service, service.status().get("atlas") or {})


def page_export(service: ConceptMapService) -> None:
    st.header("Concept sets in ATLAS")
    atlas = service.status().get("atlas") or {}
    if not atlas.get("authenticated"):
        st.info(
            "Connect ATLAS to list and publish concept sets: set OHDSI_ATLAS_URL and "
            "OHDSI_ATLAS_CLIENT_API_KEY (and OHDSI_ATLAS_UI_URL if ATLAS is not served "
            "under /atlas)."
        )
        return
    try:
        items = service.atlas.concept_sets.list()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Could not list concept sets: {exc}")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "ID": c.id,
                    "Name": c.name,
                    "Description": c.description or "",
                    "Modified": c.modified_date,
                }
                for c in items
            ]
        ),
        width="stretch",
        hide_index=True,
    )
    ids = [c.id for c in items]
    picked = st.selectbox("Load a concept set", ids)
    if picked and st.button("View expression"):
        expression = service.atlas.concept_sets.expression(picked)
        st.json(expression, expanded=False)


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------


def main() -> None:
    init_state()
    st.title("OHDSI source → standard concept explorer")
    st.caption(
        "Map ICD-9/10 and other source codes to standard concepts, see pre-computed "
        "source counts, and publish concept sets to ATLAS 3."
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
            "concept-mapper explore\n"
            "```\n"
            "No database is needed in this mode.\n\n"
            "**With a local vocabulary** (faster, and gives per-code over-breadth):\n"
            "- `CONCEPT_MAPPER_SOURCE_CACHE` — pre-computed counts from `concept-mapper extract`\n"
            "- `DATABASE_URL` (+ `CONCEPT_MAPPER_VOCAB_SCHEMA`) — OMOP PostgreSQL\n"
            "- `CONCEPT_MAPPER_ATHENA_DIR` — an Athena CSV download"
        )
        return
    options = options_from_sidebar(service)
    page = st.sidebar.radio(
        "View", ["Explore a code", "Map codes", "From a published algorithm", "ATLAS"]
    )
    st.sidebar.divider()
    st.sidebar.caption(
        "The same engine powers the JSON API an agent can call: see `concept-mapper serve`."
    )
    if page == "Explore a code":
        page_explore(service, options)
    elif page == "Map codes":
        page_map(service, options)
    elif page == "From a published algorithm":
        page_from_text(service, options)
    else:
        page_export(service)


if __name__ == "__main__":
    main()
