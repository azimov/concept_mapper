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
    lines, _skipped = module.requirements(PYPROJECT)
    names = {module._name(line).lower() for line in lines}
    assert "concept-mapper" not in names
    assert "concept_mapper" not in names
    # The app needs these at runtime in both bundles.
    for required in ("streamlit", "fastapi", "psycopg", "duckdb", "ohdsi-circepy"):
        assert required in names, f"{required} missing from generated requirements"


def test_no_requirement_is_an_editable_local_path():
    module = _load_module()
    for include_vcs in (True, False):
        lines, _ = module.requirements(PYPROJECT, include_vcs=include_vcs)
        for line in lines:
            lowered = line.lower()
            assert "-e " not in lowered and not lowered.startswith("-e"), line
            assert not lowered.startswith("file:"), line
            assert "../" not in lowered, f"local path in requirement: {line}"


def test_connect_bundles_omit_vcs_requirements_by_default():
    """A Connect server generally cannot pip-install from a git repository.

    ohdsi-atlas-client is only published as a git repository, so requiring it
    fails the content build. The explorer and API run without it (ATLAS export
    reports itself as unconfigured), so it is omitted unless explicitly allowed.
    """
    module = _load_module()
    lines, skipped = module.requirements(PYPROJECT, include_vcs=False)
    installable = [line for line in lines if not line.startswith("#")]
    assert not any("git+" in line for line in installable), installable
    assert "ohdsi-atlas-client" not in {module._name(line).lower() for line in lines}
    assert skipped == ["ohdsi-atlas-client"]

    # With VCS allowed it comes back, pinned to a full commit for reproducibility.
    with_vcs, _ = module.requirements(PYPROJECT, include_vcs=True)
    git_lines = [line for line in with_vcs if "git+" in line]
    assert len(git_lines) == 1
    spec = git_lines[0].split(" @ ", 1)[1].split("#", 1)[0]
    ref = spec.rsplit("@", 1)[1]
    assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), ref


def test_committed_root_requirements_have_no_vcs():
    """What `rsconnect deploy streamlit .` will install must be PyPI-resolvable."""
    installable = [
        line.strip()
        for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert installable
    for line in installable:
        assert "git+" not in line, f"VCS requirement would fail the Connect build: {line}"
        assert not line.startswith("-e"), line


def test_deploy_script_generates_requirements_from_pyproject():
    script = (ROOT / "scripts" / "deploy_connect.sh").read_text()
    assert "connect_requirements.py" in script
    assert "vendor_package" in script
    # A hand-maintained list is what drifted before.
    assert "ohdsi-atlas-client>=0.1" not in script
    # VCS requirements are opt-in: default must pass --no-vcs.
    assert "CONNECT_ALLOW_GIT_DEPS" in script
    assert "--no-vcs" in script


def test_connect_requirements_file_format():
    """What the generator writes must be directly usable by pip."""
    module = _load_module()
    lines, _ = module.requirements(PYPROJECT)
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
    expected, _skipped = module.requirements(PYPROJECT, include_vcs=False)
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
