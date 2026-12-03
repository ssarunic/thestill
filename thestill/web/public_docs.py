# Copyright 2025-2026 Thestill
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Public help pages written in Markdown (specs #108, #121).

``/claude`` and ``/how-this-is-made`` are Markdown files in the frontend's
``public/help/`` folder, shipped in the build next to ``index.html``. The
app renders them in the browser (``Help.tsx``); the server renders the same
file into the page for crawlers (spec #121 A2), so both read it from the
build directory and fill its ``{{key}}`` placeholders the same way.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, Optional

from structlog import get_logger

logger = get_logger(__name__)

#: URL path (no slash) -> file stem in ``help/``.
PUBLIC_DOCS: Dict[str, str] = {"claude": "claude", "how-this-is-made": "how-this-is-made"}

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


def static_dir() -> Path:
    """The built frontend: ``THESTILL_STATIC_DIR`` (tests, unusual
    deployments) or the package's ``static`` folder."""
    return Path(os.getenv("THESTILL_STATIC_DIR") or Path(__file__).parent / "static")


def fill_placeholders(markdown: str, values: Dict[str, object]) -> str:
    """The twin of ``fillLegalPlaceholders`` (``utils/legalPlaceholders.ts``):
    a ``{{key}}`` with a string value is replaced, any other stays visible."""

    def replace(match: re.Match) -> str:
        value = values.get(match.group(1))
        return value if isinstance(value, str) else match.group(0)

    return _PLACEHOLDER_RE.sub(replace, markdown)


def _operator(root: Optional[Path] = None) -> Dict[str, object]:
    try:
        return json.loads(((root or static_dir()) / "legal" / "operator.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def operator_value(key: str, root: Optional[Path] = None) -> Optional[str]:
    """One string from ``legal/operator.json`` (the operator's name, for
    an edition's author), or None."""
    value = _operator(root).get(key)
    return value if isinstance(value, str) and value else None


def load_doc(doc: str, public_base_url: str, root: Optional[Path] = None) -> Optional[str]:
    """The filled Markdown of a public doc, or None when the build has none.

    Values come from ``legal/operator.json`` plus ``connector_address``,
    this install's own MCP address, as ``Help.tsx`` fills them."""
    stem = PUBLIC_DOCS.get(doc)
    if stem is None:
        return None
    base = root or static_dir()
    try:
        markdown = (base / "help" / f"{stem}.md").read_text(encoding="utf-8")
    except OSError:
        logger.warning("public_doc_missing", doc=doc)
        return None
    values = _operator(base)
    values["connector_address"] = f"{public_base_url.rstrip('/')}/mcp"
    return fill_placeholders(markdown, values)
