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

"""The weekly *Who said what* edition as written (spec #121 A4). Pure: no I/O.

An edition is a Markdown file a person writes. It opens with a front-matter
block and quotes people only through a fenced directive, so code can find
every quote and check it against the transcript before anything is
published::

    ---
    series: ai
    date: 2026-12-04
    title: "Who said what this week: AI"
    standfirst: "One paragraph that says what the week was about."
    topic: topic:artificial-intelligence
    ---

    ## The argument of the week

    Prose…

    :::quote episode=/podcasts/<show>/episodes/<slug> at=20:56 speaker="Jane Doe"
    The words, as said.
    :::

``topic`` (optional) is the entity id whose topic page links to the
series' latest edition. The body becomes a list of blocks: Markdown
between quotes, and the quotes.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Tuple, Union

#: A series is the URL segment after ``/who-said-what/``.
SERIES_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_EPISODE_PATH_RE = re.compile(r"^/podcasts/([a-z0-9][a-z0-9-]*)/episodes/([a-z0-9][a-z0-9-]*)$")
_TIME_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")
_FRONT_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_DIRECTIVE_OPEN = ":::quote"
_DIRECTIVE_CLOSE = ":::"
_REQUIRED = ("series", "date", "title", "standfirst")
_TOPIC_RE = re.compile(r"^(?:person|company|product|topic):[a-z0-9][a-z0-9-]*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ELLIPSIS_RE = re.compile(r"\.\.\.|…")
_BRACKET_RE = re.compile(r"\[([^\]]*)\]")
#: An editor's clarification inside a quote ("[Nvidia]") is a few words at
#: most; a longer one would put words in the speaker's mouth.
MAX_BRACKET_WORDS = 3
MAX_TITLE_CHARS = 120
MAX_STANDFIRST_CHARS = 400


class EditionFormatError(ValueError):
    """The file is not a valid edition; the message says where and why."""


@dataclass(frozen=True)
class QuoteRef:
    """One ``:::quote`` directive, as written."""

    #: Position among the edition's quotes, from 0.
    index: int
    podcast_slug: str
    episode_slug: str
    #: Where the editor heard it, in playback seconds: a hint, not the answer.
    at_seconds: int
    speaker: str
    text: str
    line: int

    @property
    def episode_path(self) -> str:
        return f"/podcasts/{self.podcast_slug}/episodes/{self.episode_slug}"


@dataclass(frozen=True)
class MarkdownBlock:
    text: str


Block = Union[MarkdownBlock, QuoteRef]


@dataclass(frozen=True)
class EditionSource:
    series: str
    edition_date: date
    title: str
    standfirst: str
    #: The file's body without the front matter, kept for the record.
    body_md: str
    blocks: List[Block] = field(default_factory=list)
    topic_entity_id: Optional[str] = None

    @property
    def quotes(self) -> List[QuoteRef]:
        return [block for block in self.blocks if isinstance(block, QuoteRef)]

    @property
    def path(self) -> str:
        return edition_path(self.series, self.edition_date)


def edition_path(series: str, edition_date: Union[date, str]) -> str:
    day = edition_date.isoformat() if isinstance(edition_date, date) else edition_date
    return f"/who-said-what/{series}/{day}"


def parse_edition_date(value: str) -> Optional[date]:
    """``YYYY-MM-DD`` as a date, or None for anything else (``2026-02-30``)."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_time(value: str) -> int:
    """``20:56`` or ``1:13:53`` as seconds."""
    match = _TIME_RE.match(value.strip())
    if not match:
        raise ValueError(value)
    hours, minutes, seconds = (int(part) if part else 0 for part in match.groups())
    if seconds >= 60 or (hours and minutes >= 60):
        raise ValueError(value)
    return hours * 3600 + minutes * 60 + seconds


def _front_matter(raw: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for number, line in enumerate(raw.splitlines(), start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip().isidentifier():
            raise EditionFormatError(f"line {number}: front matter is 'key: value', got {line!r}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _directive_attrs(line: str, number: int) -> Dict[str, str]:
    try:
        parts = shlex.split(line[len(_DIRECTIVE_OPEN) :])
    except ValueError as exc:
        raise EditionFormatError(f"line {number}: {exc}") from exc
    attrs: Dict[str, str] = {}
    for part in parts:
        key, sep, value = part.partition("=")
        if not sep:
            raise EditionFormatError(f"line {number}: quote attributes are key=value, got {part!r}")
        attrs[key] = value
    missing = [key for key in ("episode", "at", "speaker") if not attrs.get(key)]
    if missing:
        raise EditionFormatError(f"line {number}: the quote needs {', '.join(missing)}")
    return attrs


def _quote(attrs: Dict[str, str], lines: List[str], index: int, number: int) -> QuoteRef:
    path = _EPISODE_PATH_RE.match(attrs["episode"].strip().rstrip("/"))
    if not path:
        raise EditionFormatError(f"line {number}: episode= is an episode page path, /podcasts/<show>/episodes/<slug>")
    try:
        at = parse_time(attrs["at"])
    except ValueError as exc:
        raise EditionFormatError(f"line {number}: at= is mm:ss or h:mm:ss, got {attrs['at']!r}") from exc
    text = " ".join(" ".join(lines).split())
    if not text:
        raise EditionFormatError(f"line {number}: the quote has no words")
    if _ELLIPSIS_RE.search(text):
        raise EditionFormatError(f"line {number}: a quote is one unbroken passage; to cut, write two quotes, not …")
    for inserted in _BRACKET_RE.findall(text):
        if len(inserted.split()) > MAX_BRACKET_WORDS:
            raise EditionFormatError(
                f"line {number}: [{inserted}] is more than {MAX_BRACKET_WORDS} words; say it outside the quote"
            )
    return QuoteRef(index, path.group(1), path.group(2), at, attrs["speaker"].strip(), text, number)


def _blocks(body: str, first_line: int) -> List[Block]:
    blocks: List[Block] = []
    prose: List[str] = []
    quote_lines: Optional[List[str]] = None
    attrs: Dict[str, str] = {}
    opened_at = 0

    def flush_prose() -> None:
        text = "\n".join(prose).strip()
        if text:
            blocks.append(MarkdownBlock(text))
        prose.clear()

    for offset, line in enumerate(body.splitlines()):
        number = first_line + offset
        stripped = line.strip()
        if quote_lines is None:
            if stripped.startswith(_DIRECTIVE_OPEN):
                flush_prose()
                attrs = _directive_attrs(stripped, number)
                quote_lines, opened_at = [], number
            elif stripped.startswith(":::"):
                raise EditionFormatError(f"line {number}: only :::quote blocks are allowed, got {stripped!r}")
            elif stripped.startswith(">"):
                # A blockquote would look like a quote without being checked.
                raise EditionFormatError(f"line {number}: quote people with :::quote, not a > blockquote")
            else:
                prose.append(line)
        elif stripped == _DIRECTIVE_CLOSE:
            index = sum(1 for block in blocks if isinstance(block, QuoteRef))
            blocks.append(_quote(attrs, quote_lines, index, opened_at))
            quote_lines = None
        else:
            quote_lines.append(stripped)
    if quote_lines is not None:
        raise EditionFormatError(f"line {opened_at}: the quote is not closed with :::")
    flush_prose()
    return blocks


def parse_edition(source: str) -> EditionSource:
    """The edition in ``source``, or :class:`EditionFormatError`."""
    source = source.replace("\r\n", "\n")
    match = _FRONT_RE.match(source)
    if not match:
        raise EditionFormatError("the file must start with a --- front matter block ---")
    values = _front_matter(match.group(1))
    missing = [key for key in _REQUIRED if not values.get(key)]
    if missing:
        raise EditionFormatError(f"front matter needs {', '.join(missing)}")
    if not SERIES_RE.match(values["series"]):
        raise EditionFormatError(f"series is lower-case letters, digits and dashes, got {values['series']!r}")
    edition_date = parse_edition_date(values["date"])
    if edition_date is None:
        raise EditionFormatError(f"date is YYYY-MM-DD, got {values['date']!r}")
    if len(values["title"]) > MAX_TITLE_CHARS:
        raise EditionFormatError(f"title is longer than {MAX_TITLE_CHARS} characters")
    if len(values["standfirst"]) > MAX_STANDFIRST_CHARS:
        raise EditionFormatError(f"standfirst is longer than {MAX_STANDFIRST_CHARS} characters")
    topic = values.get("topic") or None
    if topic is not None and not _TOPIC_RE.match(topic):
        raise EditionFormatError(f"topic is an entity id such as topic:artificial-intelligence, got {topic!r}")
    body = source[match.end() :]
    first_line = source[: match.end()].count("\n") + 1
    blocks = _blocks(body, first_line)
    if not any(isinstance(block, QuoteRef) for block in blocks):
        raise EditionFormatError("an edition quotes at least one person")
    return EditionSource(
        series=values["series"],
        edition_date=edition_date,
        title=values["title"],
        standfirst=values["standfirst"],
        body_md=body.strip(),
        blocks=blocks,
        topic_entity_id=topic,
    )


def describe(quote: QuoteRef) -> Tuple[str, str]:
    """A quote as the CLI names it: where, and its first words."""
    words = quote.text.split()
    head = " ".join(words[:8]) + (" …" if len(words) > 8 else "")
    return f"line {quote.line} ({quote.episode_path} at {quote.at_seconds}s)", head
