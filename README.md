# concept-mapper

A small CLI that builds standard OHDSI/OMOP concept sets from ICD 9/10/O-3
(and other source) code strings.

Given a list of source codes such as `C01.9` or `E11.9`, it:

1. Resolves each code to a source concept (with dot-normalisation and
   hierarchy roll-up, e.g. `C01.9` -> `C01` when the sub-code is absent).
2. Follows `Maps to` relationships to the standard target vocabulary
   (SNOMED by default), chasing multi-hop mappings until standard concepts
   are reached.
3. Emits an OHDSI Circe `ConceptSetExpression` JSON for the standard concepts.
4. Validates the set against the input list and writes an Excel workbook that
   highlights:
   - **missed** source codes (not found / no standard mapping), and
   - **added** standard concepts that map back to source codes *not* in the
     original input (overbroad), with suggested exclusions.

The vocabulary is read from a **Databricks SQL** database (primary) or from
local ATHENA CSV files via **DuckDB** (used for tests / local runs).

## Install

```bash
uv sync
```

## Usage

Databricks (primary):

```bash
uv run concept-mapper map \
  --codes C01.9,E11.9,I21.0 \
  --connection mydb --cdm mycdm \
  --source-vocabularies ICD10CM \
  --name "Example conditions" \
  --output-dir ./out
```

Alternatively, provide Databricks credentials directly via env vars
(`DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH`, `DATABRICKS_TOKEN`,
`DATABRICKS_CATALOG`, `DATABRICKS_SCHEMA`) or `--catalog`/`--schema` flags.

Local DuckDB (CSV files from an ATHENA download):

```bash
uv run concept-mapper map \
  --codes-file codes.txt \
  --source-vocabularies ICD10CM \
  --backend duckdb \
  --csv-dir ./vocabulary_download \
  --output-dir ./out
```

`--codes-file` accepts one code per line, or a CSV with a `code` column
(optionally a `vocabulary_id` column to force a specific source vocabulary).

## Wildcard and regex codes

Any entry in `--codes`, `--codes-file`, `--exclude-codes` or
`--exclude-codes-file` can be a pattern. It is expanded to the concrete codes
that exist in the selected source vocabularies, and each expanded code is then
mapped like a normal input code (the workbook notes `from pattern: ...`).

| Entry | Matches |
|---|---|
| `C01.*` | `C01.0`, `C01.2`, ... (codes starting with `C01.`) |
| `C0*` | every code starting with `C0` (including `C01`) |
| `E1*.9` | `*` matches any run of characters, anywhere in the code |
| `re:^C0[1-2]\.\d$` | a regular expression, matched anywhere in the code (anchor with `^`/`$`) |

Matching is case-insensitive and runs against the vocabulary's dotted
`concept_code`. A pattern that matches nothing is reported as `not_found`. Use
`--codes-file` for regexes containing commas (e.g. `{1,2}`), since `--codes`
splits on commas. Single quotes are not allowed in patterns. Regex syntax is
evaluated by the database (RE2 for DuckDB, Java for Databricks), so stick to
common constructs.

## Connection configuration

Named connections are read from `.config/ohdsi/<name>_connection.yml` (under
your home directory, or a directory given via `--config-dir`). Example:

```yaml
databricks:
  driver: databricks
  connection:
    server_hostname: <host>.url
    http_path: /sql/1.0/warehouse/<id>
    personal_access_token: <token>
cdms:
  mycdm:
    cdm_schema: catalog.schema
    vocabulary_schema: catalog.schema_vocab   # optional, defaults to cdm_schema
    results_schema: catalog.schema_results
```

Use `--connection mydb --cdm mycdm` to select a connection and CDM. The
`vocabulary_schema` (falling back to `cdm_schema`) determines where the
`CONCEPT` / `CONCEPT_RELATIONSHIP` tables live. If multiple `cdms` are defined,
`--cdm` is required.

## Options

| Option | Description |
|---|---|
| `--codes` | Comma-separated list of source codes. |
| `--codes-file` | File of codes (one per line, or CSV with `code` column). |
| `--exclude-codes` | Comma-separated source codes to exclude (written with `isExcluded: true`). |
| `--exclude-codes-file` | File of codes to exclude (same format as `--codes-file`). |
| `--source-vocabularies` | Source vocabularies to search (default `ICD10CM ICD9CM ICDO3 ICD10PCS ICD9Proc`). |
| `--target-vocabulary` | Target standard vocabulary (default `SNOMED`). |
| `--domain` | Comma-separated target domains to keep, e.g. `Condition` (default: all). Case-insensitive; applies to included and excluded codes. |
| `--backend` | `databricks` (default) or `duckdb`. |
| `--connection` | Named connection from `.config/ohdsi/<name>_connection.yml`. |
| `--cdm` | CDM to use from the connection config. |
| `--config-dir` | Directory holding `<name>_connection.yml` files. |
| `--catalog` / `--schema` | Databricks catalog/schema (fall back to env vars). |
| `--csv-dir` | Directory of ATHENA CSVs for the DuckDB backend. |
| `--output-dir` | Where to write `concept_set.json` and `concept_set.xlsx`. |
| `--name` | Concept set name. |
| `--count` | Count record frequency of standard/source concepts in the CDM (requires `--connection` with a `cdm` block). |

## Exclusion code lists

Codes given via `--exclude-codes` / `--exclude-codes-file` are mapped to standard
concepts with the same source vocabularies and target vocabulary as the main
list. They are written to the concept set with `"isExcluded": true`; if a
concept is in both lists, the exclusion wins and the include item is dropped.

```bash
uv run concept-mapper map \
  --codes-file stroke.txt --exclude-codes G45.4 \
  --connection mydb --cdm mycdm --output-dir ./out
```

The workbook gains two sheets when exclusions are given:

- `Excluded Source Codes` — each excluded input code, its match type and the
  standard concepts it mapped to (unmapped codes highlighted red).
- `Excluded Concepts` — the resulting standard concepts and the excluded codes
  that led to them; concepts also in the included set are highlighted yellow.

Excluded concepts only remove concepts from the set. Cohort-level rules (for
example a time window around a pregnancy record) cannot be expressed here and
should be built as a separate concept set. All codes are searched in every
source vocabulary, so codes that mean different things in ICD-9-CM and ICD-10-CM
(e.g. `V27`) can match the wrong one; check the `Excluded Source Codes` sheet.

## Frequency counting (`--count`)

With `--count`, each standard concept's `domain_id` is used to select the CDM
domain table (e.g. `Condition` -> `condition_occurrence`), and the record count
per standard concept is computed from that table. Source-concept frequencies are
computed from the matching `*_source_concept_id` column. Counts are added to the
Excel workbook: `record_count` on `Standard Concepts` and `source_record_count`
on `Source Codes`.

The `Standard vs Source` sheet lists, for every standard concept, *all* source
concepts in the selected source vocabularies that map to it (not only the ones
in your input), with the standard record count beside each source concept's own
record count. Source concepts that were not in your input are highlighted
yellow; a large count there shows how much a vocabulary mismatch matters.

Supported domains: Condition, Drug, Procedure, Measurement, Observation, Device,
Visit, Specimen.

## Outputs

- `concept_set.json` — OHDSI Circe `ConceptSetExpression` (`{"items": [...]}`),
  importable into ATLAS. Excluded concepts have `isExcluded: true`.
- `concept_set.xlsx` — workbook with `Source Codes`, `Standard Concepts`,
  `Overbroad Source Codes` and `Summary` sheets. Missed source codes are
  highlighted red; added/overbroad standard concepts are highlighted yellow.
  With `--count`, the `Standard vs Source` sheet compares each standard
  concept's count with the count of every source concept that maps to it.

### Overbroad Source Codes sheet

One row per source code you did **not** list that is pulled into the set,
paired with the standard concept that brings it in (`via_standard_concept_*`)
and the input code(s) that introduced that standard concept. Record counts are
filled with `--count` (blank otherwise); rows are sorted by source count.

One-to-many `Maps to` relationships decide how easy a removal is
(`removal_impact`):

| removal_impact | colour | meaning |
|---|---|---|
| `trivial` | green | Every introducing input code also maps to another standard concept (`input_one_to_many = yes`), so dropping this standard concept removes the overbroad code without losing coverage of any input code. |
| `needs review` | yellow | At least one introducing input code maps *only* to this standard concept (`input_alternative_standards` shows `none (sole mapping)`); removing it loses that input code. |
| `not removable alone` | orange | The overbroad code also maps to other standard concepts in the set (`also_mapped_via_in_set_standards`), so removing just this one does not remove it. |

When a suggested exclusion would leave some of its extra codes reachable via
other in-set concepts, the `Standard Concepts` recommendation reads
`exclude (partial: <code> still via <ids>)`.

## Web explorer and agent API

Two faces over one engine (`concept_mapper.service.ConceptMapService`):
a Streamlit app for people and a FastAPI JSON API for agents.

The explorer is deliberately one screen: **Map codes**. Paste an ICD codelist,
review what each code maps to, what came along with it, and which standard
concepts are broader than the list; then download `concept_set.xlsx` and
`concept_set.json`, the same files `concept-mapper map` writes. It exists to
shorten the step from a codelist to a concept set that counts the right
patients.

```bash
pip install -e ".[web]"          # streamlit, fastapi, uvicorn, psycopg, ohdsi-atlas-client

# Point at a vocabulary + pre-computed counts
export DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/postgres
export CONCEPT_MAPPER_VOCAB_SCHEMA=vocab

# Pre-compute the source-code index and per-concept counts (once, ~2 min)
concept-mapper extract --cdm-schema cdm --vocab-schema vocab \
    --output source_counts.duckdb --label SYNTHEA10K
export CONCEPT_MAPPER_SOURCE_CACHE=source_counts.duckdb

concept-mapper explore           # Streamlit, http://127.0.0.1:8765
concept-mapper serve             # JSON API, http://127.0.0.1:8766/docs
```

### WebAPI only (no database)

The explorer and the API can run against an ATLAS/WebAPI instance alone — no
PostgreSQL, no DuckDB, no Athena download:

```bash
export OHDSI_ATLAS_URL=https://atlas.example.org        # or .../WebAPI
export OHDSI_ATLAS_CLIENT_API_KEY=<key from ATLAS -> API keys>
export CONCEPT_MAPPER_ATLAS_SOURCE_KEY=SYNTHEA10K       # optional; first source if unset
concept-mapper explore
```

In this mode everything goes through the API: codes resolve via
`lookup/sourcecodes` (fast, exact match), standard targets via
`concept/{id}/related` (the `Non-standard to Standard map` relationships),
sibling codes via `lookup/mapped`, hierarchy via `concept/{id}/descendants`,
and counts from the Achilles results cache (`conceptRecordCount`). The sidebar
reports which is in use.

Two things to know about WebAPI-only mode:

- **Counts may be zero.** They come from Achilles. If Achilles has not run for
  the source, every count is 0 and the service says so rather than implying
  there is no data. Use `concept-mapper extract` with a database for exact
  per-code counts.
- **Name search is slower.** WebAPI's `/search` is a full-text query and can
  take seconds; exact code lookups take well under a second.

The pre-computed file matters: reverse-mapping scans over Athena's
`concept_relationship` take seconds each on a normal PostgreSQL CDM, so an
interactive app cannot afford them per request. `extract` streams the CDM and
the `Maps to` index into DuckDB once (95 s on a 10K-patient Synthea CDM), after
which every lookup is a millisecond.

Counts are reported with their provenance. If a CDM has no
`*_source_concept_id` values (common for Synthea-based loads) the tool says so
and counts standard concepts instead of silently showing zeros.

### Agent workflow

`GET /api/v1/agent/guide` returns a machine-readable description plus a JSON
tool schema (`/api/v1/agent/tools.json`). The path an agent takes:

```python
import httpx

text = open("t2dm_algorithm.md").read()
cs = httpx.post("http://127.0.0.1:8766/api/v1/concept-set/from-text",
                json={"text": text, "name": "T2DM", "create_in_atlas": False}).json()
cs["extraction"]["codes"][0]     # code, vocabulary, confidence, snippet, alternatives
cs["concept_set"]["concept_ids"]  # Circe concept set, included ids
cs["validation"]["over_broad"]    # concepts that also map from codes you did not list
```

Extraction is deterministic (vocabulary labels, table cells, code shapes) and
verifies every candidate against the vocabulary, so it never invents a code.
Confidence is `explicit`, `inferred` or `unverified`; `unverified` candidates
should be checked before use.

### Deploying to Posit Connect

```bash
export CONNECT_SERVER=https://connect.example.com
export CONNECT_API_KEY=...            # Connect -> Profile -> API Keys
./scripts/deploy_connect.sh both      # explorer + API
./scripts/deploy_connect.sh explorer  # one target
DRY_RUN=1 ./scripts/deploy_connect.sh both   # print the commands, do nothing
```

A plain `rsconnect deploy streamlit .` from the repository root also works
(the root has a committed `requirements.txt`, a `.python-version`, and
`.rsconnect-ignore` holds the exclude list), but `rsconnect` has no
ignore-file support, so pass the excludes yourself to avoid uploading the
virtualenv:

```bash
rsconnect deploy streamlit . \
  $(sed -e 's/#.*//' -e '/^$/d' .rsconnect-ignore | sed 's/^/--exclude /')
```

`uv run` users: `uv run rsconnect deploy streamlit . --python .venv/bin/python`
selects the interpreter that has the dependencies installed. `rsconnect` picks
`$VIRTUAL_ENV`, then conda, then `./.venv`, then the running interpreter --
a stale or empty `./.venv` silently wins over the one you meant.

**Git-based requirements.** `ohdsi-atlas-client` is only published as a git
repository, and a Connect server normally cannot `pip install` from git (no
outbound access, private repo, SSH-only URL), so the content build fails on it.
The generated `requirements.txt` therefore omits it by default: the explorer and
the API run without it and simply report ATLAS export as not configured. Pass
`CONNECT_ALLOW_GIT_DEPS=1` if your Connect server can reach the repository.
To enable ATLAS export on a locked-down server, build the client into a wheel
and serve it from an internal index, or add it to the bundle.

The script assembles self-contained bundles under `build/` (the package is
vendored in, so no package index is contacted at deploy time), runs the tests
first, and passes secrets by *name* from Connect's Vars panel
(`CONNECT_VAULT_SECRETS=DATABASE_URL,OHDSI_ATLAS_CLIENT_API_KEY`) so they are
never inlined on a command line. `./scripts/deploy_connect.sh manifest` writes
`manifest.json` files for git-based deployment.

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
```

## License

Apache-2.0. See [LICENSE](LICENSE).

## Source code impact (cohort-free)

```bash
concept-mapper source-impact --concept-set out/concept_set.json -f codes.txt \
  --connection mydb --cdm mycdm -o out
```

Resolves the concept set with `ohdsi-circepy`, then counts qualifying records
per person (no cohorts, no index dates) and writes `source_impact.xlsx`:
per-source-code persons/records, persons lost if the code were removed (persons
with no other qualifying code), per-standard-concept counts, and a code-pair
overlap sheet. For `--backend duckdb`, CDM tables such as
`CONDITION_OCCURRENCE.csv` in `--csv-dir` are loaded automatically.
