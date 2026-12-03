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

"""The weekly *Who said what* editions (spec #121 A4): check, publish, withdraw.

An edition is written by a person, but its quotes name real people, so none
is published on trust. Every ``:::quote`` goes through spec #120's checker
against the episode's transcript, with the editor's ``at=`` time as the
citation: the words must be there, said by the person the editor names, in
their own voice. One failed quote publishes nothing.

What is stored is what was checked: the episode, the speaker's entity and
the start time the transcript gave, not the editor's approximate ones.
Names and titles are read again when the page is built, so a speaker fix
(spec #110) or a show going private reaches a published edition too.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from structlog import get_logger

from ..core.editions import EditionSource, MarkdownBlock, QuoteRef, edition_path
from ..core.summary_quotes import BestQuote, SpeakerRef, VerifiedQuote, normalize_words, verify_quotes
from ..repositories.edition_repository import EditionRepository

if TYPE_CHECKING:
    from ..models.podcast import Episode, Podcast
    from ..repositories.entity_repository import EntityRepository
    from .abuse.actor import Actor
    from .indexnow import IndexNow
    from .podcast_service import PodcastService
    from .quote_share_service import QuoteShareService

logger = get_logger(__name__)

#: Found further than this from the editor's ``at=``, the quote passes but
#: the CLI says where it really is.
FAR_FROM_HINT_SECONDS = 90

#: Why a quote cannot be published, in the editor's words.
REASONS = {
    "episode_not_found": "no episode at that path",
    "episode_not_public": "the episode is not on the public pages",
    "no_transcript": "the episode has no cleaned transcript",
    "not_in_transcript": "these words are not in the transcript",
    "no_citation": "these words are not in the transcript",
    "speaker_mismatch": "someone else says these words",
    "speakers_differ": "the words run across two speakers",
    "speaker_unresolved": "the speaker at that moment has no name yet",
    "not_content": "the words are in an ad or the intro, not the conversation",
    "relayed": "the speaker is retelling someone else's words",
    "too_long": "the quote is too long for a quote card",
    "not_verbatim": "not word for word: copy the words from the transcript (only um/uh may be left out)",
}

#: Fillers an editor may leave out of a quote; any other skipped or added
#: word fails it (a dropped "not" turns a sentence around).
_FILLERS = frozenset({"um", "uh", "er", "erm", "ah", "hmm", "mm", "mhm"})
#: Spoken words an editor's ``[...]`` may stand in for.
_MAX_REPLACED_WORDS = 4
#: Segments after the quote's first one that its words may run into.
_VERBATIM_SEGMENTS = 4
_BRACKETS = re.compile(r"\[[^\]]*\]")


@dataclass(frozen=True)
class QuoteCheck:
    ref: QuoteRef
    quote: Optional[VerifiedQuote] = None
    reason: Optional[str] = None
    podcast: Optional["Podcast"] = None
    episode: Optional["Episode"] = None

    @property
    def ok(self) -> bool:
        return self.quote is not None

    @property
    def far_from_hint(self) -> bool:
        return self.quote is not None and abs(self.quote.start_ms // 1000 - self.ref.at_seconds) > FAR_FROM_HINT_SECONDS


@dataclass
class EditionCheck:
    source: EditionSource
    quotes: List[QuoteCheck] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.quotes) and all(check.ok for check in self.quotes)


def _run_at(words: List[str], part: List[str], start: int) -> Optional[int]:
    """Where ``part`` ends if it is said from ``words[start]`` on, word for
    word with only fillers skipped; None otherwise."""
    i = start
    for word in part:
        while i < len(words) and words[i] != word and words[i] in _FILLERS:
            i += 1
        if i >= len(words) or words[i] != word:
            return None
        i += 1
    return i


def _verbatim(text: str, segments: List[Any], first_segment_id: int) -> bool:
    """Spec #121: an edition quote is the speaker's words exactly. Its runs
    of words outside ``[...]`` must be said one after another from the
    quote's first segment on; a ``[...]`` may stand in for a few spoken
    words. Stricter than the summary check, which tolerates a model's
    tidying; a person copying from the transcript needs none."""
    parts = [words for words in (normalize_words(p) for p in _BRACKETS.split(text)) if words]
    if not parts:
        return False
    index = next((i for i, s in enumerate(segments) if s.id == first_segment_id), None)
    if index is None:
        return False
    words: List[str] = []
    for segment in segments[max(0, index - 1) : index + _VERBATIM_SEGMENTS + 1]:
        words.extend(normalize_words(segment.text))
    # Runs only split where a [...] stood, so that is the only gap allowed.
    gap = _MAX_REPLACED_WORDS
    for start in range(len(words)):
        end = _run_at(words, parts[0], start)
        if end is None:
            continue
        for part in parts[1:]:
            end = next((e for skip in range(gap + 1) if (e := _run_at(words, part, end + skip)) is not None), None)
            if end is None:
                break
        if end is not None:
            return True
    return False


class EditionService:
    def __init__(
        self,
        repo: EditionRepository,
        *,
        podcast_service: "PodcastService",
        repository: Any,
        entity_repository: "EntityRepository",
        episode_is_public: Callable[["Podcast", "Episode"], bool],
        quote_share_service: Optional["QuoteShareService"] = None,
        audit: Any = None,
        indexnow: Optional["IndexNow"] = None,
    ) -> None:
        self._repo = repo
        self._podcasts = podcast_service
        self._repository = repository
        self._entities = entity_repository
        self._episode_is_public = episode_is_public
        self._shares = quote_share_service
        self._audit = audit
        self._indexnow = indexnow

    # -- check --------------------------------------------------------------

    def check(self, source: EditionSource) -> EditionCheck:
        result = EditionCheck(source)
        for ref in source.quotes:
            try:
                result.quotes.append(self._check_quote(ref))
            except Exception:  # pylint: disable=broad-except
                logger.exception("edition_quote_check_failed", episode=ref.episode_path, line=ref.line)
                result.quotes.append(QuoteCheck(ref, reason="no_transcript"))
        return result

    def _check_quote(self, ref: QuoteRef) -> QuoteCheck:
        found = self._repository.get_episode_by_slug(ref.podcast_slug, ref.episode_slug)
        if not found:
            return QuoteCheck(ref, reason="episode_not_found")
        podcast, episode = found
        if not self._episode_is_public(podcast, episode):
            return QuoteCheck(ref, reason="episode_not_public", podcast=podcast, episode=episode)
        segmented = self._podcasts.get_segmented_transcript_for_episode(episode)
        if segmented is None or not segmented.annotated.segments:
            return QuoteCheck(ref, reason="no_transcript", podcast=podcast, episode=episode)
        segments = segmented.annotated.segments
        offset = segmented.annotated.playback_time_offset_seconds or 0.0
        # The editor's time is where to look first, as a summary citation is.
        at = ref.at_seconds - offset
        hint = min(segments, key=lambda s: 0 if s.start <= at < s.end else min(abs(s.start - at), abs(s.end - at)))
        speakers = {
            int(row["segment_id"]): SpeakerRef(str(row["speaker_id"]), row["speaker_name"])
            for row in self._entities.public_quote_queries().segment_speakers(str(episode.id))
        }
        kept, dropped = verify_quotes(
            [BestQuote(ref.text, ref.speaker, "edition", float(ref.at_seconds))],
            citations={"edition": {"segment_id_hint": hint.id}},
            segments=segments,
            speakers=speakers,
            playback_offset_s=offset,
        )
        if kept and not _verbatim(ref.text, segments, kept[0].segment_id):
            return QuoteCheck(ref, reason="not_verbatim", podcast=podcast, episode=episode)
        if kept:
            return QuoteCheck(ref, quote=kept[0], podcast=podcast, episode=episode)
        reason = dropped[0].reason if dropped else "not_in_transcript"
        return QuoteCheck(ref, reason=reason, podcast=podcast, episode=episode)

    # -- publish ------------------------------------------------------------

    def publish(self, source: EditionSource, *, actor: "Actor") -> EditionCheck:
        """Check ``source`` and, only if every quote passes, publish it
        (replacing that series' edition of the same date)."""
        result = self.check(source)
        if not result.ok:
            return result
        checks = {check.ref.index: check for check in result.quotes}
        share_ids = self._mint(result.quotes)
        blocks: List[Dict[str, Any]] = []
        for block in source.blocks:
            if isinstance(block, MarkdownBlock):
                blocks.append({"kind": "markdown", "text": block.text})
                continue
            check = checks[block.index]
            assert check.quote is not None and check.podcast is not None and check.episode is not None
            blocks.append(
                {
                    "kind": "quote",
                    "text": check.quote.text,
                    "speaker_entity_id": check.quote.speaker.entity_id,
                    "speaker_name": check.quote.speaker.name,
                    "podcast_id": str(check.podcast.id),
                    "episode_id": str(check.episode.id),
                    "podcast_slug": check.podcast.slug,
                    "episode_slug": check.episode.slug,
                    "segment_id": check.quote.segment_id,
                    "start_ms": check.quote.start_ms,
                    "end_ms": check.quote.end_ms,
                    "share_id": share_ids.get(block.index),
                }
            )
        self._repo.upsert(
            {
                "id": str(uuid.uuid4()),
                "series": source.series,
                "edition_date": source.edition_date.isoformat(),
                "topic_entity_id": source.topic_entity_id,
                "title": source.title,
                "standfirst": source.standfirst,
                "body_md": source.body_md,
                "blocks": blocks,
                "published_by": actor.user_id or actor.name or actor.kind,
            }
        )
        if self._audit is not None:
            self._audit.record(
                actor,
                "edition.publish",
                series=source.series,
                edition_date=source.edition_date.isoformat(),
                quotes=len(result.quotes),
            )
        logger.info("edition_published", series=source.series, edition_date=source.edition_date.isoformat())
        if self._indexnow is not None:
            # Synchronous: the CLI exits as soon as this returns, which would
            # kill a background ping mid-flight. It times out and never raises.
            self._indexnow.submit([source.path, f"/who-said-what/{source.series}", "/who-said-what"])
        return result

    def _mint(self, checks: List[QuoteCheck]) -> Dict[int, str]:
        """Short links for the edition's quotes (spec #114). The id is the
        episode, start and words, so a quote that is also on the episode
        page has one link."""
        if self._shares is None:
            return {}
        rows = [
            {
                "mention_id": check.ref.index,
                "quote": check.quote.text,
                "episode_id": str(check.episode.id),
                "podcast_id": str(check.podcast.id),
                "segment_id": check.quote.segment_id,
                "start_ms": check.quote.start_ms,
                "turn_end_ms": check.quote.end_ms,
                "speaker_id": check.quote.speaker.entity_id,
                "source": "summary",
            }
            for check in checks
            if check.quote is not None and check.episode is not None and check.podcast is not None
        ]
        return self._shares.mint(rows) if rows else {}

    def withdraw(self, series: str, edition_date: str, *, actor: "Actor", reason: str) -> bool:
        done = self._repo.withdraw(series, edition_date, reason)
        if done:
            if self._audit is not None:
                self._audit.record(actor, "edition.withdraw", series=series, edition_date=edition_date, reason=reason)
            logger.info("edition_withdrawn", series=series, edition_date=edition_date)
            if self._indexnow is not None:
                self._indexnow.submit([edition_path(series, edition_date)])
        return done

    # -- reads --------------------------------------------------------------

    def get(self, series: str, edition_date: str) -> Optional[Dict[str, Any]]:
        return self._repo.get(series, edition_date)

    def list_published(self, series: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        return self._repo.list_published(series, limit)

    def list_all(self) -> List[Dict[str, Any]]:
        return self._repo.list_all()

    def latest_for_topic(self, topic_entity_id: str) -> Optional[Dict[str, Any]]:
        return self._repo.latest_for_topic(topic_entity_id)
