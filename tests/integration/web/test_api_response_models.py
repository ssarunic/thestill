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

"""Pydantic at the HTTP boundary: every JSON route declares a response model.

A route annotated ``-> dict`` (or ``Dict[str, Any]``) sends whatever the
handler builds: a renamed key or a ``None`` where the frontend expects a
string reaches the browser unchecked, and the OpenAPI schema says nothing
the frontend's types could be generated from. A Pydantic ``response_model``
(or a return annotation naming a model) is validated on the way out and
documented in ``/openapi.json``.

Routes that predate this rule are listed in ``untyped_api_routes.json``.
The test fails when a route not on that list has no model, and when a
listed route has gained one, so the list only shrinks. Regenerate it with::

    UPDATE_UNTYPED_API_ROUTES=1 pytest tests/integration/web/test_api_response_models.py

Only the JSON surface (``/api/``, ``/webhook/``, ``/health``) is checked,
and within it routes whose return annotation is a ``Response`` subclass
(files, streams, redirects) are skipped.
"""

import json
import os
import types
import typing
from pathlib import Path

from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.responses import Response

BASELINE = Path(__file__).with_name("untyped_api_routes.json")

# The JSON surface. Pages, sitemaps and the SPA fallback (registered only
# when the frontend is built) serve HTML or XML and are out of scope.
JSON_PREFIXES = ("/api/", "/webhook/", "/health")


def _names_a_model(annotation: object) -> bool:
    """True when ``annotation`` is, or contains, a Pydantic model:
    ``Model``, ``list[Model]``, ``Optional[Model]``, ``Union[A, B]``."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return True
    return any(_names_a_model(arg) for arg in typing.get_args(annotation))


def _is_response_class(annotation: object) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, Response):
        return True
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        return all(_is_response_class(a) for a in typing.get_args(annotation) if a is not type(None))
    return False


def _untyped_routes(app) -> set[str]:
    untyped = set()
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith(JSON_PREFIXES):
            continue
        returns = typing.get_type_hints(route.endpoint).get("return")
        if _is_response_class(returns):
            continue
        if _names_a_model(route.response_model):
            continue
        for method in sorted(route.methods):
            untyped.add(f"{method} {route.path}")
    return untyped


def test_json_routes_declare_a_response_model(client):
    current = _untyped_routes(client.app)

    if os.environ.get("UPDATE_UNTYPED_API_ROUTES"):
        BASELINE.write_text(json.dumps(sorted(current), indent=1) + "\n")

    baseline = set(json.loads(BASELINE.read_text()))
    new = sorted(current - baseline)
    fixed = sorted(baseline - current)
    assert not new, (
        "These routes return untyped JSON. Declare a Pydantic response model "
        "(return annotation or response_model=):\n  " + "\n  ".join(new)
    )
    assert not fixed, (
        "These routes now have a response model (or are gone). Remove them from "
        f"{BASELINE.name} (UPDATE_UNTYPED_API_ROUTES=1):\n  " + "\n  ".join(fixed)
    )
