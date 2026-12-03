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
"""Report a mistake (spec #121 A3): ``POST /api/reports``.

Signed in only (router-level ``require_session`` in app.py), so a report
can be followed up and a flood traced to an account. Signed-out readers
reach it through ``/login#intent=report``.
"""

from typing import Literal, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...models.user import User
from ...services.report_service import CATEGORIES, SURFACES, QuoteReport, ReportRejected
from ..dependencies import AppState, get_app_state, require_auth
from ..responses import api_response

router = APIRouter()

Category = Literal[CATEGORIES]  # type: ignore[valid-type]
Surface = Literal[SURFACES]  # type: ignore[valid-type]


class QuoteReportRequest(BaseModel):
    category: Category
    podcast_slug: str = Field(min_length=1, max_length=200)
    episode_slug: str = Field(min_length=1, max_length=300)
    start_seconds: int = Field(ge=0, le=60 * 60 * 24)
    text: str = Field(min_length=1, max_length=1200)
    surface: Surface
    speaker_name: Optional[str] = Field(None, max_length=200)
    speaker_slug: Optional[str] = Field(None, max_length=200)
    share_id: Optional[str] = Field(None, max_length=40)
    comment: Optional[str] = Field(None, max_length=2000)


@router.post("")
def post_report(
    body: QuoteReportRequest,
    state: AppState = Depends(get_app_state),
    user: User = Depends(require_auth),
):
    """Flag one public quote. Idempotent per reader, quote and category."""
    service = getattr(state, "report_service", None)
    if service is None:
        return JSONResponse({"status": "error", "error": "Reports are not available."}, status_code=503)
    try:
        result = service.submit(str(user.id), QuoteReport(**body.model_dump()))
    except ReportRejected as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse({"status": "error", "error": exc.message}, status_code=exc.status, headers=headers)
    return api_response(result)
