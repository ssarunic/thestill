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

"""Spec #121 — the edition file format."""

from datetime import date

import pytest

from thestill.core.editions import EditionFormatError, MarkdownBlock, QuoteRef, parse_edition, parse_time

EDITION = """---
series: ai
date: 2026-12-04
title: "Who said what this week: AI"
standfirst: "The week the agents shipped."
topic: topic:artificial-intelligence
---

## The argument of the week

Two hosts disagreed.

:::quote episode=/podcasts/pivot/episodes/ai-week at=20:56 speaker="Scott Galloway"
I think Nvidia has built
the deepest moat.
:::

And then:

:::quote episode=/podcasts/hard-fork/episodes/agents/ at=1:02:03 speaker='Kevin Roose'
Agents are here.
:::
"""


def test_parses_front_matter_prose_and_quotes():
    edition = parse_edition(EDITION)
    assert edition.series == "ai"
    assert edition.edition_date == date(2026, 12, 4)
    assert edition.title == "Who said what this week: AI"
    assert edition.topic_entity_id == "topic:artificial-intelligence"
    assert edition.path == "/who-said-what/ai/2026-12-04"
    kinds = [type(block) for block in edition.blocks]
    assert kinds == [MarkdownBlock, QuoteRef, MarkdownBlock, QuoteRef]
    first, second = edition.quotes
    assert (first.index, first.podcast_slug, first.episode_slug) == (0, "pivot", "ai-week")
    assert first.at_seconds == 20 * 60 + 56
    assert first.speaker == "Scott Galloway"
    assert first.text == "I think Nvidia has built the deepest moat."
    assert first.line == 13
    assert (second.index, second.episode_slug, second.at_seconds) == (1, "agents", 3723)


def test_topic_is_optional():
    edition = parse_edition(EDITION.replace("topic: topic:artificial-intelligence\n", ""))
    assert edition.topic_entity_id is None


@pytest.mark.parametrize(
    "change, message",
    [
        (("---\nseries", "series"), "front matter block"),
        (("series: ai", "series: AI!"), "series is"),
        (("date: 2026-12-04", "date: 4 Dec"), "date is YYYY-MM-DD"),
        (('title: "Who said what this week: AI"\n', ""), "needs title"),
        (("topic: topic:artificial-intelligence", "topic: Artificial Intelligence"), "topic is an entity id"),
        (("at=20:56", "at=twenty"), "at= is mm:ss"),
        (("at=20:56", "at=20:61"), "at= is mm:ss"),
        (("episode=/podcasts/pivot/episodes/ai-week", "episode=https://x.test/p"), "episode page path"),
        ((' speaker="Scott Galloway"', ""), "needs speaker"),
        (("Agents are here.\n:::\n", "Agents are here.\n"), "not closed"),
        (("Two hosts disagreed.", ":::note\nhi\n:::"), "only :::quote"),
        (("date: 2026-12-04", "date: 2026-02-30"), "date is YYYY-MM-DD"),
        (("the deepest moat.", "the deepest … moat."), "two quotes"),
        (("the deepest moat.", "the deepest... moat."), "two quotes"),
        (("I think Nvidia", "I think [the chip company everyone talks about]"), "more than 3 words"),
        (("Two hosts disagreed.", '> "Nvidia is done." — Someone'), "not a > blockquote"),
    ],
)
def test_rejects_malformed_files(change, message):
    old, new = change
    assert old in EDITION
    with pytest.raises(EditionFormatError, match=message):
        parse_edition(EDITION.replace(old, new, 1))


def test_an_edition_quotes_someone():
    head = EDITION.split("## The argument")[0]
    with pytest.raises(EditionFormatError, match="at least one"):
        parse_edition(head + "Just prose.\n")


def test_a_short_bracket_is_allowed():
    edition = parse_edition(EDITION.replace("I think Nvidia", "I think [Nvidia]"))
    assert edition.quotes[0].text.startswith("I think [Nvidia] has built")


def test_parse_edition_date():
    from thestill.core.editions import parse_edition_date

    assert parse_edition_date("2026-12-04") == date(2026, 12, 4)
    for bad in ("2026-99-99", "2026-02-30", "2026-1-1", "", "tomorrow"):
        assert parse_edition_date(bad) is None


@pytest.mark.parametrize("value, seconds", [("0:05", 5), ("20:56", 1256), ("1:13:53", 4433)])
def test_parse_time(value, seconds):
    assert parse_time(value) == seconds


@pytest.mark.parametrize("value", ["5", "1:5", "1:60:00", "aa:bb"])
def test_parse_time_rejects(value):
    with pytest.raises(ValueError):
        parse_time(value)
