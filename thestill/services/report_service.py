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
"""Report a mistake (spec #121 A3, capture side of spec #86).

A signed-in reader flags a public quote: the wrong speaker, the wrong
words, the wrong time, someone else's words, or something else, with an
optional comment. The service checks the quote is on a public page, builds
what the reader saw from the server's own records (never the client's
word alone), stores the report, and alerts the operator. Fixing is done
with the existing tools (``transcript rename-speaker``, ``quote-share
revoke``, ``entity …``); ``resolve`` records the outcome, audited.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from structlog import get_logger

from ..repositories.report_repository import RESOLUTIONS, ReportRepository

if TYPE_CHECKING:
    from ..models.podcast import Episode, Podcast
    from .abuse.actor import Actor
    from .quote_share_service import QuoteShareService

logger = get_logger(__name__)

TARGET_PUBLIC_QUOTE = "public_quote"
#: What a reader can say is wrong with a quote.
CATEGORIES = ("wrong_speaker", "wrong_words", "wrong_timestamp", "relayed", "other")
#: Where the quote was seen.
SURFACES = ("episode", "person", "entity", "edition", "share", "landing")
MAX_TEXT_CHARS = 1200
MAX_COMMENT_CHARS = 2000


class ReportRejected(Exception):
    """The report cannot be taken; ``status`` is the HTTP answer."""

    def __init__(self, status: int, message: str, retry_after: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class QuoteReport:
    """What the reader sent: which quote, where, and what is wrong."""

    category: str
    podcast_slug: str
    episode_slug: str
    start_seconds: int
    text: str
    surface: str
    speaker_name: Optional[str] = None
    speaker_slug: Optional[str] = None
    share_id: Optional[str] = None
    comment: Optional[str] = None


def text_sha256(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


class ReportService:
    def __init__(
        self,
        repo: ReportRepository,
        *,
        repository: Any,
        episode_is_public: Callable[["Podcast", "Episode"], bool],
        quote_share_service: Optional["QuoteShareService"] = None,
        per_day: int = 20,
        audit: Any = None,
        alerts: Any = None,
        public_base_url: str = "",
        alert_in_background: bool = True,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._repo = repo
        self._repository = repository
        self._episode_is_public = episode_is_public
        self._shares = quote_share_service
        self._per_day = per_day
        self._audit = audit
        self._alerts = alerts
        self._base = public_base_url.rstrip("/")
        self._alert_in_background = alert_in_background
        self._clock = clock

    def submit(self, user_id: str, report: QuoteReport) -> Dict[str, Any]:
        """Store ``report``; returns ``{"id", "duplicate"}``. The same reader
        reporting the same quote for the same reason again gets the open
        report back, not a second one. Raises :class:`ReportRejected`."""
        if report.category not in CATEGORIES:
            raise ReportRejected(422, "Unknown category.")
        if report.surface not in SURFACES:
            raise ReportRejected(422, "Unknown page.")
        text = " ".join((report.text or "").split())
        if not text or len(text) > MAX_TEXT_CHARS:
            raise ReportRejected(422, "The quote is missing or too long.")
        comment = (report.comment or "").strip()[:MAX_COMMENT_CHARS] or None
        found = self._repository.get_episode_by_slug(report.podcast_slug, report.episode_slug)
        if not found or not self._episode_is_public(*found):
            raise ReportRejected(404, "That quote is not on a public page.")
        podcast, episode = found
        start_ms = max(0, int(report.start_seconds)) * 1000
        context: Dict[str, Any] = {
            "text": text,
            "speaker_name": report.speaker_name,
            "speaker_slug": report.speaker_slug,
            "podcast_title": podcast.title,
            "episode_title": episode.title,
            "episode_path": f"/podcasts/{podcast.slug}/episodes/{episode.slug}",
        }
        share = self._share(report.share_id)
        if share is not None:
            # The link's own record beats what the page sent.
            if share.episode_slug != episode.slug or share.podcast_slug != podcast.slug:
                raise ReportRejected(422, "The quote link is for another episode.")
            text, start_ms = share.text, share.start_ms
            context.update(text=text, speaker_name=share.speaker_name, speaker_id=share.speaker_id)
        anchor = {
            "episode_id": str(episode.id),
            "start_ms": start_ms,
            "text_sha256": text_sha256(text),
            "share_id": share.id if share is not None else None,
            "surface": report.surface,
        }
        fingerprint = hashlib.sha256(
            f"{TARGET_PUBLIC_QUOTE}|{anchor['episode_id']}|{start_ms}|{anchor['text_sha256']}|{report.category}".encode()
        ).hexdigest()
        existing = self._repo.find_open(user_id, fingerprint)
        if existing is not None:
            return {"id": existing["id"], "duplicate": True}
        now = self._clock()
        if self._per_day > 0 and self._repo.count_by_user_since(user_id, now - timedelta(hours=24)) >= self._per_day:
            raise ReportRejected(
                429, f"You've sent {self._per_day} reports today. Thank you; you can send more tomorrow.", 3600
            )
        report_id = str(uuid.uuid4())
        # The per-day count above can be passed by a few overlapping sends
        # (user_rate_limit bounds those); a duplicate cannot: the database
        # keeps one open report per reader and fingerprint.
        stored = self._repo.insert(
            {
                "id": report_id,
                "user_id": user_id,
                "episode_id": str(episode.id),
                "target_kind": TARGET_PUBLIC_QUOTE,
                "category": report.category,
                "anchor": anchor,
                "context": context,
                "comment": comment,
                "fingerprint": fingerprint,
                "created_at": now,
            }
        )
        if not stored:
            raced = self._repo.find_open(user_id, fingerprint)
            return {"id": raced["id"] if raced else None, "duplicate": True}
        logger.info(
            "quote_reported",
            report_id=report_id,
            category=report.category,
            episode_id=str(episode.id),
            surface=report.surface,
        )
        self._alert(report_id, report.category, context, start_ms)
        return {"id": report_id, "duplicate": False}

    def _share(self, share_id: Optional[str]):
        if not share_id or self._shares is None:
            return None
        from .quote_share_service import ShareGone

        try:
            return self._shares.resolve(share_id)
        except ShareGone:
            return None

    def _alert(self, report_id: str, category: str, context: Dict[str, Any], start_ms: int) -> None:
        if self._alerts is None:
            return
        from .abuse.alert_channels import AlertMessage

        seconds = start_ms // 1000
        where = f"{self._base}{context['episode_path']}#t={seconds}"
        words = context["text"] if len(context["text"]) <= 160 else context["text"][:159] + "…"
        title = f"Quote reported: {category.replace('_', ' ')}"
        text = (
            f"{title}.\n\n“{words}” — {context.get('speaker_name') or 'unnamed speaker'}, "
            f"{context['podcast_title']}\n{where}\n\nReview: thestill reports list --status open"
        )
        message = AlertMessage("quote_report", title, text, {"report_id": report_id, "category": category})

        def send() -> None:
            try:
                self._alerts.send(message)
            except Exception:  # noqa: BLE001 - the report is stored; the alert is a courtesy
                logger.warning("quote_report_alert_failed", report_id=report_id, exc_info=True)

        if self._alert_in_background:
            # An email channel waits on SES; the reader should not.
            threading.Thread(target=send, name="quote-report-alert", daemon=True).start()
        else:
            send()

    # -- operator side ------------------------------------------------------

    def list(self, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        return self._repo.list(status, limit)

    def resolve(self, report_id: str, status: str, *, actor: "Actor", note: Optional[str] = None) -> bool:
        if status not in RESOLUTIONS:
            raise ValueError(f"status is one of {', '.join(RESOLUTIONS)}")
        done = self._repo.resolve(report_id, status, note=note, resolved_by=actor.user_id or actor.name or actor.kind)
        if done and self._audit is not None:
            self._audit.record(actor, "report.resolve", report_id=report_id, status=status, note=note)
        return done
