"""The Connect bundle must be installable from PyPI alone.

Posit Connect builds content by running ``pip install -r requirements.txt``. A
requirement that only resolves on the author's machine (an editable install, a
private index, a package that is not published) fails at that step, which is
exactly what happened with ``ohdsi-atlas-client`` before it was pinned to its
git source.
"""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
SCRIPT = ROOT / "scripts" / "connect_requirements.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("connect_requirements", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_generator_script_exists():
    assert SCRIPT.exists(), "the deploy script depends on scripts/connect_requirements.py"


def test_requirements_exclude_the_vendored_project():
    module = _load_module()
    lines = module.requirements(PYPROJECT)
    names = {module._name(line).lower() for line in lines}
    assert "concept-mapper" not in names
    assert "concept_mapper" not in names
    # The app needs these at runtime in both bundles.
    for required in ("streamlit", "fastapi", "psycopg", "duckdb", "ohdsi-circepy"):
        assert required in names, f"{required} missing from generated requirements"


def test_no_requirement_is_an_editable_local_path():
    module = _load_module()
    for line in module.requirements(PYPROJECT):
        lowered = line.lower()
        assert "-e " not in lowered and lowered.startswith("-e") is False, line
        assert not lowered.startswith("file:"), line
        assert "../" not in lowered, f"local path in requirement: {line}"


def test_unpublished_packages_are_pinned_to_a_git_source():
    """ohdsi-atlas-client is not on PyPI, so it must carry a full git URL."""
    module = _load_module()
    for line in module.requirements(PYPROJECT):
        if module._name(line).lower() != "ohdsi-atlas-client":
            continue
        assert " @ git+" in line, f"ohdsi-atlas-client must be a direct git URL: {line}"
        assert "#subdirectory=" in line, "the package lives in a subdirectory of its repo"
        # Pinned to a commit, not a moving branch, so deploys are reproducible.
        url = line.split(" @ ", 1)[1]
        spec = url.split("#", 1)[0]
        assert "@" in spec, f"git URL must pin a ref: {line}"
        ref = spec.rsplit("@", 1)[1]
        assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), (
            f"pin to a full commit sha, got {ref!r}"
        )
        return
    pytest.fail("ohdsi-atlas-client is not declared anywhere the bundles pick up")


def test_deploy_script_generates_requirements_from_pyproject():
    script = (ROOT / "scripts" / "deploy_connect.sh").read_text()
    assert "connect_requirements.py" in script
    assert "vendor_package" in script
    # A hand-maintained list is what drifted before.
    assert "ohdsi-atlas-client>=0.1" not in script


def test_connect_requirements_file_format():
    """What the generator writes must be directly usable by pip."""
    module = _load_module()
    lines = module.requirements(PYPROJECT)
    assert lines, "no requirements generated"
    with PYPROJECT.open("rb") as fh:
        declared = tomllib.load(fh)["project"]["dependencies"]
    assert len(lines) >= len(declared)


def test_root_deploy_files_exist():
    """`rsconnect deploy streamlit .` needs these at the repository root."""
    assert (ROOT / "requirements.txt").exists(), "no requirements.txt at the root"
    assert (ROOT / ".rsconnect-ignore").exists(), "no exclude list for a root deploy"
    # The bundle needs a Python version to target; guessing from the local
    # environment sent Connect after a stale interpreter.
    assert (ROOT / ".python-version").exists()


def test_root_requirements_match_pyproject():
    module = _load_module()
    expected = module.requirements(PYPROJECT)
    committed = [
        line.strip()
        for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert committed == expected, (
        "requirements.txt at the repo root is out of date; regenerate it with "
        "scripts/connect_requirements.py"
    )


def test_rsconnect_ignore_covers_local_artefacts():
    patterns = {
        line.split("#")[0].strip()
        for line in (ROOT / ".rsconnect-ignore").read_text().splitlines()
        if line.split("#")[0].strip()
    }
    for required in (".venv", ".venv-explorer", ".git", "tests", "__pycache__", "manifest.json"):
        assert required in patterns, f"{required} would be uploaded by a root deploy"
