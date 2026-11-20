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

"""Server-side product usage events (spec #95 Layer B, the write side).

Every event the server may send is a model below; nothing else can be
captured, and unknown props are a validation error at the call site
(FM-7). The read side (Layer A, product tables) is ``AnalyticsService``;
the two never mix.

``capture`` is a queue push into the PostHog SDK's background thread: it
never blocks a request, never raises, and drops the event when the user
opted out or sent Global Privacy Control. Anonymous events carry a
daily-rotating visitor key (or nothing) and never create a person.
"""

import uuid
from typing import Literal, Optional, Protocol, Union

from pydantic import BaseModel, ConfigDict, Field
from structlog import get_logger

from ..models.user import User

logger = get_logger(__name__)

# Every event carries this, so a PostHog project shared with another site
# can tell thestill's events apart (server events have no ``$host``).
APP_PROPERTY = {"app": "thestill"}

PublicKind = Literal["landing", "top", "podcast", "episode", "entity", "share", "legal", "claude", "how", "edition"]
PageKindOrNone = Literal[
    "landing", "top", "podcast", "episode", "entity", "share", "legal", "claude", "how", "edition", "none"
]
# Where a follow was made: the episode header's Follow (spec #117), or that
# Follow pressed signed out and finished after sign-in; the show page (or its
# follow carried through sign-in), the Top podcasts chart, the Add podcast
# modal, or the Import episode dialog (a pasted show link it offered to
# follow). ``episode_prompt`` was the retired first-follow panel; it stays so
# past events keep their meaning.
FollowSource = Literal[
    "episode_page",
    "episode_pending_follow",
    "episode_prompt",
    "show_page",
    "pending_follow",
    "top_podcasts",
    "add_podcast",
    "import_dialog",
    "other",
]
_FOLLOW_SOURCES = frozenset(FollowSource.__args__)


def follow_source(value: Optional[str]) -> FollowSource:
    """The client's ``source`` as a ``FollowSource``; anything else is
    ``other``, so an unknown label never fails the follow it describes."""
    return value if value in _FOLLOW_SOURCES else "other"  # type: ignore[return-value]


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def properties(self) -> dict:
        return self.model_dump(exclude={"name"})


class PublicPageView(_Event):
    """A signed-out view of a spec #94 public page (browsers only)."""

    name: Literal["public_page_view"] = "public_page_view"
    kind: PublicKind
    referrer_host: Optional[str] = Field(default=None, max_length=200)


class PublicQuoteShared(_Event):
    """A visitor used the share button on a public quote (spec #114,
    browsers only): how, never which quote or its link."""

    name: Literal["public_quote_shared"] = "public_quote_shared"
    method: Literal["link", "share"]


class LoginStarted(_Event):
    name: Literal["login_started"] = "login_started"
    from_kind: PageKindOrNone


class LoginCompleted(_Event):
    name: Literal["login_completed"] = "login_completed"
    next_kind: PageKindOrNone


# Google's OAuth ``error`` values worth telling apart; anything else is
# ``other`` so a raw query string never reaches PostHog. ``missing_code`` is
# a callback with neither a code nor an error.
GoogleLoginError = Literal[
    "access_denied", "admin_policy_enforced", "server_error", "temporarily_unavailable", "other", "missing_code"
]
LoginFailureReason = Literal["account_disabled", "signups_closed", "error"]


class LoginCancelled(_Event):
    """Google sent the reader back without signing them in.

    ``access_denied`` is the reader pressing Cancel on Google's screen.
    """

    name: Literal["login_cancelled"] = "login_cancelled"
    reason: GoogleLoginError


class LoginFailed(_Event):
    """Google signed the reader in, but thestill did not finish the sign-in."""

    name: Literal["login_failed"] = "login_failed"
    reason: LoginFailureReason


class Search(_Event):
    """A corpus search; never the query text."""

    name: Literal["search"] = "search"
    result_count: int = Field(ge=0)
    mode: Literal["lexical", "semantic", "hybrid"]


class Follow(_Event):
    """A show followed from the web app; never which show."""

    name: Literal["follow"] = "follow"
    source: FollowSource


class Unfollow(_Event):
    name: Literal["unfollow"] = "unfollow"


class McpToolCall(_Event):
    name: Literal["mcp_tool_call"] = "mcp_tool_call"
    tool: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    ok: bool


DriftOutcome = Literal[
    "identity_assumed",
    "identity",
    "aligned",
    "no_cors",
    "variant_mismatch",
    "low_confidence",
    "unsupported_codec",
    "error",
]


#: How the reader's service worker stood for one play (spec #116 §4 step 6).
DriftSwState = Literal["unsupported", "not_controlling", "element_not_cors", "no_requests", "opaque", "ok"]


class DriftAlignmentResult(_Event):
    """One attempt to map a transcript onto a listener's copy of the audio
    (spec #116); never which episode or show.

    ``audio_host`` is the host that served the audio (a podcast hosting
    company), which is what decides whether alignment can work at all.
    """

    name: Literal["drift_alignment_result"] = "drift_alignment_result"
    outcome: DriftOutcome
    audio_host: Optional[str] = Field(default=None, max_length=253)
    browser: Optional[str] = Field(default=None, max_length=40)
    span_count: int = Field(ge=0)
    max_offset_s: float = Field(ge=0)
    coverage: Optional[float] = Field(default=None, ge=0, le=1)
    anchors_total: Optional[int] = Field(default=None, ge=0)
    anchors_hit: Optional[int] = Field(default=None, ge=0)
    verify_length_ok: Optional[bool] = None
    verify_ranges_checked: Optional[int] = Field(default=None, ge=0)
    verify_ranges_matched: Optional[int] = Field(default=None, ge=0)
    sw_state: Optional[DriftSwState] = None
    revision: int = Field(default=0, ge=0)
    applied: bool = False
    fetch_ms: Optional[int] = Field(default=None, ge=0)
    fit_ms: Optional[int] = Field(default=None, ge=0)
    copy_source: Optional[Literal["element", "enclosure"]] = None


AnalyticsEvent = Union[
    PublicPageView,
    PublicQuoteShared,
    LoginStarted,
    LoginCompleted,
    LoginCancelled,
    LoginFailed,
    Search,
    Follow,
    Unfollow,
    McpToolCall,
    DriftAlignmentResult,
]


class AnalyticsSink(Protocol):
    """Where server events go. ``browser_key`` is what the signed-in app
    initialises its SDK with (None when usage events are off)."""

    enabled: bool
    browser_key: Optional[str]

    def capture(
        self,
        event: AnalyticsEvent,
        *,
        user: Optional[User] = None,
        visitor_key: Optional[str] = None,
        gpc: bool = False,
    ) -> None: ...

    def shutdown(self) -> None: ...


class NullSink:
    """Usage events off: single-user mode, no key, or ANALYTICS_ENABLED=false."""

    enabled = False
    browser_key = None

    def capture(self, event, *, user=None, visitor_key=None, gpc=False) -> None:
        return None

    def shutdown(self) -> None:
        return None


class PostHogSink:
    """Sends events to PostHog through the SDK's bounded background queue."""

    enabled = True

    def __init__(self, project_key: str, host: str, *, client=None):
        """
        Args:
            project_key: the public ``phc_…`` key (also handed to the browser).
            host: PostHog ingestion host for server-side sends.
            client: injectable for tests; defaults to ``posthog.Posthog``.
        """
        if client is None:
            from posthog import Posthog

            client = Posthog(
                project_key,
                host=host,
                disable_geoip=True,
                enable_exception_autocapture=False,
                max_queue_size=5000,
            )
        self._client = client
        self.browser_key = project_key

    def capture(
        self,
        event: AnalyticsEvent,
        *,
        user: Optional[User] = None,
        visitor_key: Optional[str] = None,
        gpc: bool = False,
    ) -> None:
        try:
            properties = {**event.properties(), **APP_PROPERTY}
            if user is not None:
                # The per-user switch and GPC are the server's truth, not the
                # client's: an identified event is dropped for either.
                if gpc or not user.usage_analytics_enabled:
                    return
                distinct_id = user.id
                properties["$set"] = {"is_admin": user.is_admin}
            else:
                # Anonymous: a visitor key good for today only, or a fresh id
                # per event (GPC), and never a person profile.
                distinct_id = visitor_key or str(uuid.uuid4())
                properties["$process_person_profile"] = False
            self._client.capture(event.name, distinct_id=distinct_id, properties=properties)
        except Exception as exc:  # noqa: BLE001 - analytics never breaks the request it describes
            logger.warning("analytics_capture_failed", analytics_event=event.name, error=str(exc))

    def shutdown(self) -> None:
        try:
            self._client.shutdown()
        except Exception as exc:  # noqa: BLE001 - best effort at process exit
            logger.warning("analytics_shutdown_failed", error=str(exc))


def make_analytics_sink(config) -> Union[PostHogSink, NullSink]:
    """The sink for this process: PostHog only in multi-user mode with a key
    and the kill switch on. Logged once so a missing key shows in prod logs."""
    if config.multi_user and config.analytics_events_enabled and config.posthog_project_key:
        sink: Union[PostHogSink, NullSink] = PostHogSink(config.posthog_project_key, config.posthog_host)
    else:
        sink = NullSink()
    logger.info("analytics_configured", sink="posthog" if sink.enabled else "null")
    return sink
