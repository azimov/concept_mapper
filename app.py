"""Entry point for the OHDSI concept-mapper Streamlit explorer.

Posit Connect (and ``rsconnect deploy streamlit .``) look for an ``app.py`` in
the content directory. The real application lives in
``src/concept_mapper/explorer/app.py`` so it imports as part of the package;
this file makes the repository root deployable as-is.

Deploy (bundle assembled with the package vendored in):
    ./scripts/deploy_connect.sh explorer

Run locally:
    streamlit run app.py
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _candidate in (_HERE / "src", _HERE):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from concept_mapper.explorer.app import main  # noqa: E402

if __name__ == "__main__":  # pragma: no cover - executed by streamlit
    main()
