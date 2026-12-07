#!/usr/bin/env bash
# Build and deploy concept-mapper to Posit Connect.
#
#   explorer/  Streamlit app  (source code -> standard concept exploration)
#   api/       FastAPI app    (agent-facing JSON API)
#
# Each bundle is assembled under build/ with the concept_mapper package vendored
# in, so nothing has to be pip-installed from a private index at deploy time.
#
# Quick start
#   export CONNECT_SERVER=https://connect.example.com
#   export CONNECT_API_KEY=<key from Connect -> Profile -> API Keys>
#   ./scripts/deploy_connect.sh both
#
# Targets
#   both        build + deploy the explorer and the API   (default)
#   explorer    build + deploy the Streamlit app
#   api         build + deploy the FastAPI app
#   root        deploy the repository root as-is (app.py + src/), no build step
#   manifest    build both and write manifest.json files (git-based deployment)
#   build       build both bundles, deploy nothing
#
# Options after the target are passed straight through to `rsconnect deploy`,
# e.g. `--draft` or `--no-verify`.
#
# Environment
#   CONNECT_SERVER / CONNECT_API_KEY   required to deploy (not needed for build/manifest)
#   CONNECT_EXPLORER_GUID              GUID of existing content to update (else creates new)
#   CONNECT_API_GUID                   same, for the API
#   CONNECT_VAULT_SECRETS              comma-separated var names to bind from Connect's
#                                      Vars panel, e.g. DATABASE_URL,OHDSI_ATLAS_CLIENT_API_KEY
#   CONCEPT_MAPPER_SOURCE_CACHE        pre-computed counts file to pass to the explorer
#   PYTHON_BIN                         interpreter for build + deploy (default: python3)
#   SKIP_TESTS=1                       do not run pytest before deploying
#   SKIP_BUNDLE=1                      deploy the existing build/ tree unchanged
#   CONNECT_ALLOW_GIT_DEPS=1           include git-sourced requirements (default: omit them;
#                                      see --no-vcs in scripts/connect_requirements.py)
#   DRY_RUN=1                          print the deploy command instead of running it
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"
TARGET="${1:-both}"
[[ $# -gt 0 ]] && shift
EXTRA_ARGS=(${@+"$@"})
ARGS=()

BUILD="$ROOT/build"
PKG="$ROOT/src/concept_mapper"

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m  ok\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m  !!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

case "$TARGET" in
  both|explorer|api|root|manifest|build) ;;
  -h|--help|help) sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) die "unknown target '$TARGET' (both, explorer, api, root, manifest or build)" ;;
esac

command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "python not found: $PYTHON_BIN"
"$PYTHON_BIN" -c "import rsconnect" 2>/dev/null \
  || die "rsconnect-python is not installed for $PYTHON_BIN (pip install rsconnect-python)"

# rsconnect-python has no __main__, so it must be invoked through its console
# script. Pick the one that belongs to PYTHON_BIN so the CLI and the build use
# the same interpreter and the same site-packages.
RS_BIN="$(dirname "$(command -v "$PYTHON_BIN")")/rsconnect"
if [[ ! -x "$RS_BIN" ]]; then
  RS_BIN="$(command -v rsconnect || true)"
fi
[[ -n "$RS_BIN" && -x "$RS_BIN" ]] \
  || die "rsconnect CLI not found next to $PYTHON_BIN (pip install rsconnect-python)"

rsconnect() { "$RS_BIN" "$@"; }

# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
if [[ "${SKIP_TESTS:-0}" != "1" && "$TARGET" != "build" ]]; then
  log "Running tests"
  if "$PYTHON_BIN" -m pytest -q "$ROOT/tests" >"${TMPDIR:-/tmp}/cm-deploy-tests.log" 2>&1; then
    ok "$(tail -1 "${TMPDIR:-/tmp}/cm-deploy-tests.log")"
  else
    tail -25 "${TMPDIR:-/tmp}/cm-deploy-tests.log" >&2
    die "tests failed; set SKIP_TESTS=1 to deploy anyway"
  fi
fi

# ---------------------------------------------------------------------------
# Bundle assembly
# ---------------------------------------------------------------------------
# Requirements are generated from pyproject.toml (see connect_requirements.py)
# rather than hand-maintained, so a dependency added to the project cannot
# silently go missing from a bundle. The vendored concept_mapper is excluded.
# A Connect server usually cannot install a requirement that lives only in a git
# repository (no outbound git access, private repo, SSH-only URL), and the
# build then fails on that package. The explorer and API run without the ATLAS
# client, so it is omitted unless CONNECT_ALLOW_GIT_DEPS=1.
req_flags() {
  if [[ "${CONNECT_ALLOW_GIT_DEPS:-0}" == "1" ]]; then :; else printf '%s' "--no-vcs"; fi
}

write_common() {
  local dest="$1"
  # shellcheck disable=SC2046
  "$PYTHON_BIN" "$ROOT/scripts/connect_requirements.py" "$ROOT/pyproject.toml" \
    "$dest/requirements.txt" $(req_flags) >/dev/null
  vendor_package "$dest"
}


vendor_package() {
  # A clean copy of the package: no caches, no compiled bytecode.
  local dest="$1/concept_mapper"
  rm -rf "$dest"
  mkdir -p "$dest"
  tar -C "$PKG" \
      --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
      -cf - . | tar -C "$dest" -xf -
}


build_explorer() {
  local dest="$BUILD/explorer"
  log "Building explorer bundle"
  rm -rf "$dest"
  mkdir -p "$dest/.streamlit"
  cp "$PKG/explorer/app.py" "$dest/app.py"
  write_common "$dest"
  cat >"$dest/.streamlit/config.toml" <<'TOML'
[server]
headless = true
enableXsrfProtection = true
enableCORS = true
TOML
  cat >"$dest/README.md" <<'MD'
# OHDSI Concept Mapper Explorer

Explore source vocabulary -> standard concept mappings with pre-computed source
counts, and build concept sets for ATLAS 3.

Set these in Posit Connect -> Vars:
- `CONCEPT_MAPPER_SOURCE_CACHE` pre-computed counts (see `concept-mapper extract`)
- `DATABASE_URL` + `CONCEPT_MAPPER_VOCAB_SCHEMA` for an OMOP PostgreSQL vocabulary
  (or `CONCEPT_MAPPER_ATHENA_DIR` for an Athena CSV bundle)
- `OHDSI_ATLAS_URL`, `OHDSI_ATLAS_CLIENT_API_KEY` to enable ATLAS export
MD
  ok "$dest ($(du -sh "$dest" | cut -f1), $(find "$dest" -type f | wc -l | tr -d ' ') files)"
}

build_api() {
  local dest="$BUILD/api"
  log "Building API bundle"
  rm -rf "$dest"
  mkdir -p "$dest"
  cp "$PKG/api/app.py" "$dest/app.py"
  write_common "$dest"
  cat >"$dest/README.md" <<'MD'
# OHDSI Concept Mapper API

Agent-facing JSON API: extract codes from published phenotype algorithms, map to
standard concepts with counts, return Circe concept sets, create them in ATLAS 3.

- `GET /docs` interactive OpenAPI documentation
- `GET /api/v1/agent/guide` workflow for an LLM agent

Environment variables: as for the explorer.
MD
  ok "$dest ($(du -sh "$dest" | cut -f1), $(find "$dest" -type f | wc -l | tr -d ' ') files)"
}

# ---------------------------------------------------------------------------
# Deploy
# ---------------------------------------------------------------------------
need_server() {
  [[ -n "${CONNECT_SERVER:-}" && -n "${CONNECT_API_KEY:-}" ]] \
    || die "set CONNECT_SERVER and CONNECT_API_KEY (Connect -> Profile -> API Keys)"
}

# Append "--environment NAME" for each Var bound from Connect's own Vars panel.
# Values are never inlined on the command line, so secrets stay out of shell
# history and process listings. Portable bash (macOS ships bash 3.2, which has
# no `mapfile`), so ARGS is filled element by element.
add_vault_args() {
  local name
  for name in $(printf '%s' "${CONNECT_VAULT_SECRETS:-}" | tr ',' ' '); do
    ARGS+=(--environment "$name")
  done
}

add_guid_args() {
  if [[ -n "${1:-}" ]]; then
    ARGS+=(--guid "$1")
  fi
}

# Echo the command instead of running it when DRY_RUN=1.
run_deploy() {
  if [[ "${DRY_RUN:-0}" == "1" ]]; then
    log "dry run: rsconnect $(printf '%s ' "$@" | sed 's/--api-key [^ ]*/--api-key ***/')"
    return 0
  fi
  rsconnect "$@"
}

deploy_explorer() {
  need_server
  ARGS=(deploy streamlit "$BUILD/explorer" -t "OHDSI Concept Mapper Explorer")
  ARGS+=(--server "$CONNECT_SERVER" --api-key "$CONNECT_API_KEY")
  add_vault_args
  add_guid_args "${CONNECT_EXPLORER_GUID:-}"
  if [[ -n "${CONCEPT_MAPPER_SOURCE_CACHE:-}" ]]; then
    ARGS+=(--environment "CONCEPT_MAPPER_SOURCE_CACHE=${CONCEPT_MAPPER_SOURCE_CACHE}")
  fi
  ARGS+=(${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
  log "Deploying explorer -> $CONNECT_SERVER"
  run_deploy ${ARGS[@]+"${ARGS[@]}"}
  if [[ "${DRY_RUN:-0}" == "1" ]]; then warn "dry run: explorer not deployed"; else ok "explorer deployed"; fi
}

deploy_api() {
  need_server
  ARGS=(deploy fastapi "$BUILD/api" -e app:app -t "OHDSI Concept Mapper API")
  ARGS+=(--server "$CONNECT_SERVER" --api-key "$CONNECT_API_KEY")
  add_vault_args
  add_guid_args "${CONNECT_API_GUID:-}"
  ARGS+=(${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
  log "Deploying API -> $CONNECT_SERVER"
  run_deploy ${ARGS[@]+"${ARGS[@]}"}
  if [[ "${DRY_RUN:-0}" == "1" ]]; then warn "dry run: API not deployed"; else ok "API deployed"; fi
}

# The rsconnect CLI has no ignore-file support, so read the exclude list and
# pass each pattern as --exclude. This is what keeps a root deploy from
# uploading the virtualenvs (otherwise ~18,000 files / 700 MB).
IGNORE_FILE="$ROOT/.rsconnect-ignore"

add_exclude_args() {
  [[ -f "$IGNORE_FILE" ]] || return 0
  local pattern
  while IFS= read -r pattern; do
    pattern="${pattern%%#*}"                 # strip comments
    pattern="$(printf '%s' "$pattern" | tr -d '[:space:]')"
    [[ -n "$pattern" ]] || continue
    ARGS+=(--exclude "$pattern")
  done <"$IGNORE_FILE"
}

deploy_root() {
  need_server
  [[ -f "$ROOT/requirements.txt" ]] || die "requirements.txt missing at the repo root"
  ARGS=(deploy streamlit "$ROOT" -t "OHDSI Concept Mapper Explorer")
  ARGS+=(--server "$CONNECT_SERVER" --api-key "$CONNECT_API_KEY")
  add_vault_args
  add_guid_args "${CONNECT_EXPLORER_GUID:-}"
  add_exclude_args
  if [[ -n "${CONCEPT_MAPPER_SOURCE_CACHE:-}" ]]; then
    ARGS+=(--environment "CONCEPT_MAPPER_SOURCE_CACHE=${CONCEPT_MAPPER_SOURCE_CACHE}")
  fi
  ARGS+=(${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
  log "Deploying repository root -> $CONNECT_SERVER"
  run_deploy ${ARGS[@]+"${ARGS[@]}"}
  if [[ "${DRY_RUN:-0}" == "1" ]]; then warn "dry run: not deployed"; else ok "deployed"; fi
}

write_manifests() {
  log "Writing manifest.json (for git-based deployment)"
  rsconnect write-manifest streamlit "$BUILD/explorer" \
    --overwrite --python "$PYTHON_BIN" >/dev/null
  ok "$BUILD/explorer/manifest.json"
  rsconnect write-manifest fastapi "$BUILD/api" \
    --entrypoint app:app --overwrite --python "$PYTHON_BIN" >/dev/null
  ok "$BUILD/api/manifest.json"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
# A root deploy reads requirements.txt from the repository root.
if [[ "$TARGET" == "root" ]]; then
  if [[ ! -f "$ROOT/requirements.txt" || "${CONNECT_ALLOW_GIT_DEPS:-0}" != "1" ]]; then
    log "Generating requirements.txt at the repository root"
    # shellcheck disable=SC2046
    "$PYTHON_BIN" "$ROOT/scripts/connect_requirements.py" "$ROOT/pyproject.toml" \
      "$ROOT/requirements.txt" $(req_flags) >/dev/null
  fi
fi

if [[ "${SKIP_BUNDLE:-0}" != "1" ]]; then
  case "$TARGET" in
    explorer)         build_explorer ;;
    api)              build_api ;;
    both|manifest|build) build_explorer; build_api ;;
  esac
fi

case "$TARGET" in
  explorer) deploy_explorer ;;
  api)      deploy_api ;;
  both)     deploy_explorer; deploy_api ;;
  root)     deploy_root ;;
  manifest) write_manifests ;;
  build)    log "Bundles built; nothing deployed (target: build)" ;;
esac
