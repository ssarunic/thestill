# Who Said What: Repositioning, Trust Pages and the Weekly Edition

> **Status:** 🚧 Active development (2026-12-03); Phase A1 in progress
> **Created:** 2026-12-03
> **Updated:** 2026-12-03
> **Priority:** High. Google search was the only way people found the site.
> On 2026-11-10 it fell by 95%, and signups fell with it: 7 of the last 8
> came from episode pages, and only 1 has come since 11-14. The site needs a
> reason to be read, and links to it, that do not depend on ranking.
> **Author:** Product & Engineering
> **Related:** [94-public-pages.md](94-public-pages.md),
> [105-server-rendered-public-pages.md](105-server-rendered-public-pages.md)
> (prerender, sitemap, the entity indexing rule),
> [120-summary-quotes-public.md](120-summary-quotes-public.md) (checked
> quotes; its Phase 2 is a phase here),
> [119-speaker-claims.md](119-speaker-claims.md) (claims; its Phase 1 is a
> phase here), [86-quality-feedback-loop.md](86-quality-feedback-loop.md)
> (the `reports` table this spec starts), [111-product-health-metrics.md](111-product-health-metrics.md)
> (activation), [36-per-user-digest-from-inbox.md](36-per-user-digest-from-inbox.md)
> and [51](51-briefing-email-delivery.md) (briefings and their email)

---

## Executive summary

A brief written outside the codebase (2026-12-03) proposed repositioning
thestill.me from "read your podcasts" to **"Know what the podcast world
said this week"**: one morning briefing across the shows a professional
follows, and public "who said what" pages built on attributed, timed,
checkable quotes. It was evaluated against live data the same day. The
positioning and the trust work were adopted. Two of its asks were not
adopted as written: noindexing every episode page, and a paid tier.

This spec is the umbrella. It does six things, in this order:

1. **Phase A: positioning and trust.** A new homepage headline, a "How this
   is made" page naming the person responsible, a "Report a mistake" link on
   every public quote in place of the site-wide disclaimer, and the weekly
   **Who said what** edition. Each edition is written by a person, published
   by a CLI without a deploy, and every quote in it is checked against the
   transcript before it goes live.
2. **Phase B: [spec #120](120-summary-quotes-public.md) Phase 2.** Checked
   summary quotes on person and topic pages, stored per episode, in place of
   transcript excerpts.
3. **Phase C: the topic page as synthesis.** This week against last week,
   the three best checked quotes, and an operator allowlist that indexes the
   AI topic page and nothing else yet.
4. **Phase D: [spec #119](119-speaker-claims.md) Phase 1.** Claims feed the
   person writing the edition, who picks disagreements and changes of mind
   by hand. Public pages do not show machine-judged disagreement.
5. **Phase E: briefings that arrive.** Email delivery on, an opt-in at the
   first follow, a schedule created at the first follow, and email links that
   count as opens. Then a 60-second first run.
6. **Phase F: measure, then prune; and a Pro waitlist.** A report of thin
   episode pages before any episode `noindex`, and a waitlist panel with no
   billing.

## Problem and evidence

### Search

Search Console (`dataState: all`), read 2026-12-03:

| Window | Impressions a day | Clicks a day | Average position |
|---|---|---|---|
| 11-04 to 11-09 | 543-799 | 5-16 | 10.3-12.2 |
| 11-10 | 92 | 3 | 16.8 |
| 11-11 to 12-02 | 5-56 | 0-2 | 13-70, mostly 23-40 |

- Impressions and position fell together. That is a ranking drop. It is
  not AI Overviews taking clicks, which would keep impressions and lose CTR.
- The drop came on 2026-11-10 at about 03:00 PT. That is about six hours
  before Google announced the November 2026 core update. There was no
  deploy between 11-05 and 11-11.
- On 11-19 the user confirmed there is no manual action.
- Every page type fell together. Impressions kept, 11-02..09 against
  11-11..18: episodes 3%, entities 7%, shows 8%.
- Former top pages are still indexed and fetch cleanly.
- Search Console lists **no external links** to the site.
- On 12-01, a week after the update finished rolling out, there was no
  recovery: the week was at 2% of pre-drop impressions. Treat it as a
  lasting site-level demotion. Sites demoted by a core update usually
  recover, if at all, at a later core update.

Already shipped in response:

- v1.49.0 (11-20) indexes only people with a role, so topic, company and
  product pages are `noindex`.
- The sitemap went from 6,610 to 3,099 URLs (3,486 on 12-03).
- Merged entity URLs return 301.
- The sitemap was registered on `sc-domain:thestill.me`.

### Product

Prod analytics, 28 days to 2026-12-03:

- 8 signups, 7 of them from episode pages.
- 1 of 7 new readers activated.
- Engagement last week: 0 of 20 members.
- 29 briefings generated, 0 opened.

Why 0 opened is mostly not measurement:

- **No email has ever been sent.** Prod reports
  `email_delivery_available: false`, because `EMAIL_PROVIDER` is unset.
  Even with a provider, `BriefingSchedule.email_enabled` defaults to false
  ([briefing_schedule.py:52](../thestill/models/briefing_schedule.py#L52)).
- **New readers may get no schedule.** The schedule is created only when
  the inbox card calls `GET /api/briefings/latest?tz=`
  ([api_briefings.py:198-234, 291](../thestill/web/routes/api_briefings.py#L198)).
  A reader who never opens `/inbox` never gets a scheduled briefing.
- **Most opens can't be counted.** An open is counted only on
  `/briefings/:id` (`useReportBriefingOpened`, mounted only in
  `BriefingDetail.tsx`). The email's "Read in app" link goes to the list
  (`/briefings`), and the inbox card's link does not count either.

### The public pages

The AI topic page, `/entities/topic/artificial-intelligence`, read
2026-12-03:

- It is `noindex`.
- It says "78 shows · 1,021 episodes · 270 in the last 30 days".
- Its "Who's talking" list opens with two relayed quotes:
  - Nathaniel Whittemore reading out Julie Menin's words.
  - Cal Newport relaying a plaintiff lawyer.

  Topic and person pages still show transcript excerpts. Spec #120's
  checker, and PR #563's relayed-quote rule, cover only the episode page.
  PR #563 is merged but not deployed.

The homepage's "Who said what this week: Artificial intelligence" panel
reads "63 speakers on 32 shows". That is the 7-day window of `trending_sql`,
the topic with the most distinct shows
([public_quotes.py:192](../thestill/repositories/public_quotes.py#L192)).

The site-wide footer says: "Summaries and quotes are produced by a language
model and speech recognition; they can be wrong." It says this without
offering a way to fix anything.

## Goals

1. The homepage promise is "Know what the podcast world said this week",
   and it leads with "Who said what", not with a single summary.
2. A "How this is made" page is live, server-written and indexable. It
   names Sasa Sarunic as responsible and describes the correction process.
3. Every public quote has a speaker, show, episode and timestamp, and a
   "Report a mistake" action. Reports land in an operator queue.
4. A weekly edition, "Who said what this week: AI", is published from a
   markdown file by a CLI, without a deploy. The first edition is dated
   Friday 2026-12-04. The CLI refuses an edition if any of its quotes cannot
   be found in the transcript with the named speaker.
5. Person and topic pages show only checked quotes (spec #120 Phase 2).
6. The AI topic page shows what changed this week against last week, plus
   three checked, timed quotes. It is indexed through an operator
   allowlist. A threshold for indexing other topics is measured and
   reported, not enabled.
7. A new reader who follows a show is scheduled for tomorrow's briefing,
   and is asked once whether to get it by email. Opens from email are
   counted.
8. A report on thin episode pages exists before any episode page is
   noindexed.
9. A Pro waitlist panel records interest in three named features, with no
   billing.

## Non-goals

- **Noindexing all episode pages.** They carried nearly every search click
  and 7 of 8 signups, and they are already gated: the public page shows only
  the gist, the key takeaways and the checked quotes. Phase F measures a
  subset instead.
- **Machine-judged disagreement on public pages.** This keeps the
  2026-11-25 spec #119 decision. Claims help the editor, and the edition
  states disagreements in human words.
- **Billing, payments, plans or gates.** Public topic pages and editions
  are never behind sign-in or payment.
- **B2B reports and podcaster repurposing tools.**
- **The full spec #86 loop.** No proposals, cases, replay or guards. Phase A
  builds only its capture step, for public quotes.
- **Changing URL slugs** of any indexed page.

## Decisions (2026-12-03)

The user answered these when the plan was set:

| # | Question | Decision | Why |
|---|---|---|---|
| D1 | How the weekly edition is written and published | **The CLI publishes markdown.** Claude drafts from live data, the user edits, and `thestill edition publish` stores the file in an audited `editions` table. It goes live without a deploy. | Prod restarts kill running tasks ([batch deploys]), so a weekly deploy just to publish is costly. |
| D2 | Disagreement and changes of mind on public pages | **By hand first.** The editor picks them from claim output and writes them into the edition. Automated topic-page sections wait for measured claim precision. | Attribution errors about real people are the costliest mistake. Spec #119's spike was 87-90% right on a hand check. |
| D3 | Email for briefings | **SES, with an opt-in at the first follow.** The user sets `EMAIL_PROVIDER=ses` in SSM, with the SES domain verified and the account out of the sandbox. The first follow shows a pre-ticked "Email me my briefing each morning". Email links deep-link to `/briefings/{id}`. | The promise is "get tomorrow's briefing". Email has never been on. |
| D4 | Corrections contact | **The name plus a form.** "Sasa Sarunic" is named. A signed-in "Report a mistake" link on every public quote feeds an admin queue. No email address is published. | `admin_contact_email` is unset. A form keeps reports structured. |

Taken by default (recommended in the evaluation, not contested):

- The disclaimer is replaced by a line linking to the How page and the
  report action, not deleted. 27% of summary quotes still fail the checker.
- The Pro waitlist shows no price.
- Topic indexing uses an operator allowlist first, then a measured
  threshold.

## Design

### A1. Homepage copy

| Where | Before | After |
|---|---|---|
| h1 ([Landing.tsx:139](../thestill/web/frontend/src/pages/public/Landing.tsx#L139), [public_prerender.py:1101](../thestill/web/public_prerender.py#L1101)) | Read your podcasts. | Know what the podcast world said this week. |
| Standfirst ([Landing.tsx:141](../thestill/web/frontend/src/pages/public/Landing.tsx#L141), `_LANDING_STANDFIRST`) | thestill turns every episode you follow into a summary… | Thestill listens to the AI, tech and business shows you follow and turns them into one morning briefing, with every quote attributed and timed. |
| Order | Latest summary, Who said what, outcomes, fresh | Who said what (with the latest edition's link), outcomes, latest summary, fresh |
| `DEFAULT_TITLE` ([public_shell.py:76](../thestill/web/public_shell.py#L76)) | Thestill — read your podcasts | Thestill — know what the podcast world said this week |
| `DEFAULT_DESCRIPTION` | Podcast episodes you can read in three minutes… | One morning briefing across the shows you follow, and who said what this week, every quote attributed and timed. |
| Footer tagline ([PublicLayout.tsx:39](../thestill/web/frontend/src/components/public/PublicLayout.tsx#L39), `_chrome`) | Read your podcasts. | Who said what, this week. |

The React page and its server mirror change together, and so do
`UI_STRINGS` and the tests that assert the old h1
([test_public_prerender.py:718](../tests/integration/web/test_public_prerender.py#L718),
[public-pages.spec.ts:122](../thestill/web/frontend/tests/public-pages.spec.ts#L122)).

### A2. "How this is made"

- `/how-this-is-made` is a markdown page, `public/help/how-this-is-made.md`,
  shown by the existing `Help` component (as `/claude` is).
- Unlike `/claude` today, it is **server-written**. A new prerender kind,
  `doc`, reads the `.md` from the built static directory and renders it with
  the existing server markdown renderer (`render_markdown`,
  [public_prerender.py:314](../thestill/web/public_prerender.py#L314)).
  `/claude` moves to the same kind.
- Placeholder filling (`{{key}}` from `operator.json`) gets a Python twin of
  `legalPlaceholders.ts`, so both copies agree.
- The page is in `_PUBLIC_STATIC_PATHS`, the sitemap, and robots
  `Allow`. It is indexed.

Contents, in plain words:

- **Source.** Episodes come from public RSS feeds and YouTube. They are
  transcribed by speech recognition.
- **Summary.** A language model summarises each episode and picks its best
  quotes.
- **Checks.** Every public quote is checked by code against the
  transcript: the words, and the speaker the summary names. Quotes that
  fail are not shown. A quote that retells someone else's words is dropped.
- **Who said it.** Speakers are named from the show's own credits and the
  conversation. Named people link to Wikidata where we are sure.
- **The weekly edition** is written and checked by a person, and its quotes
  pass the same check.
- **Who is responsible.** Sasa Sarunic.
- **Corrections.** "Report a mistake" is on every quote. Each report is
  read, fixed quotes change everywhere they appear, and the fix is logged.
- **What it is not.** Thestill does not play audio publicly. "Play from"
  opens the moment in the reader.

### A3. Report a mistake (spec #86, capture only)

- **Table.** `reports` is created with spec #86's columns
  (§Reports), so #86 extends it later rather than migrating it. Phase A
  writes one new `target_kind`, `public_quote`:
  - Anchor: `{episode_id, start_ms, text_sha256, share_id?, surface: episode|person|entity|edition}`.
  - Snapshot: the quote text, the speaker name and entity id, the show and
    episode titles.
- **Categories.** `wrong_speaker`, `wrong_words`, `wrong_timestamp`,
  `relayed` (someone else's words) and `other`. There is no proposal, only
  a flag and a comment.
- **API.** `POST /api/reports`, signed in only. Signed-out readers go
  through `/login#next=/report?…&intent=report`. A reader can send
  `reports_per_day` reports in 24 hours (default 20, env `REPORTS_PER_DAY`),
  counted from their own rows in `reports`. This is not a spec #104 quota,
  because a new quota kind would mean rebuilding the `usage_events` CHECK
  constraint on both backends. The same reader, quote and category again
  returns the open report instead of a second one (by `fingerprint`, which
  also counts other readers' reports of the same thing for the operator).
- **Operator side.** `thestill reports list [--status open] [--json]`,
  `thestill reports resolve <id> --status fixed|rejected|duplicate --note …`.
  These are audited, like the entity CLI. Fixes use the existing tools:
  `transcript rename-speaker`, `quote-share revoke`, `entity …`. An
  operator alert fires on each new report.
- **UI.** A small "Report" link on every public quote card (`QuoteCard`)
  and its server mirror. It opens a signed-in page, `/report?…`, with the
  five categories and a comment box. It is a page, not a dialog, because
  signing in returns to the app, whose pages have no quote cards to reopen
  a dialog on. The quote travels in short query parameters, cut to fit the
  512-character sign-in return path. With a share id, the server uses the
  share's own full text.

### A4. The weekly edition

**Storage.** Table `editions`, created by an Alembic migration (both
backends) and written only through a repository and an `EditionService`:

```sql
CREATE TABLE editions (
    id            TEXT PRIMARY KEY,        -- uuid4
    series        TEXT NOT NULL,           -- 'ai' (the URL segment)
    topic_entity_id TEXT,                  -- 'topic:artificial-intelligence'
    edition_date  TEXT NOT NULL,           -- YYYY-MM-DD, the Friday it covers up to
    title         TEXT NOT NULL,
    standfirst    TEXT NOT NULL,           -- one paragraph, also the meta description
    body_md       TEXT NOT NULL,           -- the edition, markdown without raw HTML
    quotes_json   TEXT NOT NULL,           -- the checked quotes it cites (below)
    status        TEXT NOT NULL,           -- draft | published | withdrawn
    published_at  TEXT, published_by TEXT,
    created_at    TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE (series, edition_date)
);
```

**The file.** Markdown with a front-matter block. A quote is a fenced
directive, so the CLI can find and check every one:

```markdown
---
series: ai
date: 2026-12-04
title: "Who said what this week: AI"
standfirst: "…"
---

## The argument of the week
…prose…

:::quote episode=/podcasts/<show>/episodes/<slug> at=20:56 speaker="Nathaniel Whittemore"
Now, whether this means that only those top 1% of businesses…
:::
```

**Publish.** `thestill edition check FILE`, then `thestill edition publish
FILE [--dry-run]`:

1. It resolves each quote's episode by path.
2. It checks the quote with spec #120's checker, run against that episode's
   transcript at `at=` (`verify_quotes`, with the directive as a one-quote
   `BestQuote`). The words must be found, and the named speaker must be the
   resolved speaker there. On top of that, an edition quote must be word for
   word (`not_verbatim` otherwise). Only fillers (um, uh) may be skipped. A
   quote is one unbroken passage: no "…", so a cut is two quotes. A
   `[bracket]` is at most 3 words and stands for at most 4 spoken words.
   The summary checker's 85% tolerance suits a model's tidying, not a
   person's quote, and it would pass a dropped "not". Prose may not use
   `>` blockquotes.
3. On a pass, it stores the checked start time and the speaker's entity id
   in `blocks_json`, and mints a short link (`quote_shares`,
   `source='summary'`: a checked quote, like the episode page's, so one
   quote has one link wherever it appears).
4. On any failure, nothing is published, and the CLI prints the reason
   (`not_in_transcript`, `speaker_mismatch`, …) with the nearest match.
5. Publishing again with the same series and date replaces the edition,
   audited. `thestill edition withdraw SERIES DATE --reason` sets
   `withdrawn` (410) and is audited.
6. After publish, the page is submitted to IndexNow (synchronously; the
   CLI would kill a background thread). The CLI runs in its own process,
   so the server's caches are not cleared. Instead they are short: edition
   payloads and their head tags live a minute, and the sitemap reads
   editions on every request.
7. When the page is built, each quote is re-read: its episode by id, and
   its speaker as the transcript now gives that segment. A spec #110 fix
   or an entity merge reaches the edition. If the words are now someone
   else's, or the speaker is hidden, the quote is withheld.

**Pages.**

- `/who-said-what` is the archive of all series, newest first.
- `/who-said-what/ai` is that series' archive.
- `/who-said-what/ai/2026-12-04` is the edition.

All three are prerendered (new kinds `edition` and `edition_index`),
indexed, self-canonical, in the sitemap, and get `Article` JSON-LD with the
author "Sasa Sarunic". Each quote renders as the standard public quote card:
the speaker (linked to the person page), the show, the episode, "Play from
mm:ss", and "Report".

**Links in.**

- The AI topic page shows "This week's edition →" under its hero.
- The homepage's Who said what panel links to the latest edition.
- The footer links to `/who-said-what`.

The topic page is `noindex` until Phase C. The editions are found through
the homepage, the footer and the sitemap.

**Drafting.** Each week Claude drafts from live data and the user edits.
The draft goes to `data/editions/<series>/<date>.md`, which is not
committed. The sources are the Thestill connector (`search_corpus`,
`list_quotes_by`, `find_mentions`) and, from Phase D, claims. Claude never
writes a quote that it has not taken from a transcript; the check enforces
this.

### B. Spec #120 Phase 2: checked quotes on person and topic pages

This is detailed in spec #120 §Phase 2, which gets the design below. In
brief:

- **Table.** `public_summary_quotes` (episode_id, summary_sha, rank, text,
  speaker_entity_id, start_ms, end_ms, first_segment_id, last_segment_id,
  coverage, stands_alone, about_entity_ids, checked_at).
  - It is written by a new `CHECK_SUMMARY_QUOTES` task, chained after
    `RESOLVE_ENTITIES`, because the speaker check needs resolved `speaking`
    rows.
  - It is re-run by the triggers that already refresh entities: re-summarize,
    `transcript rename-speaker`, `reprocess`, and entity merge or split.
  - The backfill is `thestill summary-quotes backfill [--since-days]`.
- **What a quote is about.** `about_entity_ids` holds the resolved mentions
  in the quote's voiced segments whose surface form (or an alias) appears in
  the quote text. A name elsewhere in a long turn does not count. Spec #119
  tags later add targets.
- **The pages.**
  - The person page's "said" stream and featured quote read the table.
  - On the topic page, "Who's talking" and the "about" stream read it,
    through `about_entity_ids`.
  - The homepage panel's speaker and show counts read it.
  - The old gate stays for the sitemap's person counts until parity tests
    pass on both backends.
- **The episode page** reads the table when a row is fresh. Otherwise it
  computes as today.

### C. The topic page as synthesis

- **This week against last week.** Rolling 7 days against the 7 before,
  from `public_summary_quotes` joined to `episodes.pub_date`:
  - shows, speakers and quotes in each window, with the change;
  - speakers new this week;
  - the related entities that rose most, from co-mentions inside checked
    quotes.

  It is one payload field, `week`, rendered in React and in the server
  mirror. There is no prose generated by a model.
- **The best three.** Three checked quotes from the last 7 days, from three
  different speakers and shows. They are ranked by `stands_alone`, then
  coverage, then length. Each shows the speaker, show, episode, "Play from"
  and "Report".
- **Latest edition.** A link, when the topic has a series.
- **Indexing.**
  - A new operator setting, `entity_index`, lists entities indexed
    regardless of type. It is the reverse of `entity_noindex`, which still
    wins.
  - `entity_is_indexable` reads it. Phase C sets it to
    `["topic:artificial-intelligence"]`.
  - A report command, `thestill entity index-report --days 7`, prints how
    many topics would pass candidate thresholds. The brief's candidate is
    10+ speakers, 5+ shows and 3+ checked quotes in 7 days. The command
    prints the distribution so a threshold can be chosen. It changes nothing.

### D. Spec #119 Phase 1

- First merge the 2026-11-25 spec update (`docs/119-tagged-quotes`): tagged
  summary quotes first, then extract-claims.
- Phase 1 follows spec #119. The only addition here is a CLI view for the
  editor:

  ```text
  thestill claims digest --topic topic:artificial-intelligence --days 7
  ```

  It lists positions per target, grouped by stance, with the opposite
  stances side by side. A pair is listed only when both are checked quotes.
  The view is for the editor. Nothing from it is published without being
  written into an edition.

### E. Briefings that arrive

1. **Email on (user action).** SES domain identity and DKIM for
   `thestill.me`, production access (out of the sandbox), and
   `/thestill/prod/EMAIL_PROVIDER=ses` plus the sender in SSM. These are
   already designed in spec #104.
2. **Deep links.**
   - "Read in app" goes to `/briefings/{id}?from=email`.
   - The inbox card links to `/briefings/{id}`.
   - `?from=email` is passed to `POST /opened` and stored as
     `opened_via` (`email|inbox|list|direct`), so the analytics can split
     opens.
3. **A schedule at the first follow.**
   - The follow endpoints accept an optional `tz` (the browser's IANA
     zone).
   - On a reader's first follow, `_ensure_default_schedule` runs
     server-side. A reader who never opens `/inbox` is still scheduled.
4. **Opt-in at the first follow.**
   - After the first follow, a one-time panel appears: "Your first briefing
     arrives tomorrow at 08:00. [x] Email it to me".
   - The box is pre-ticked only when delivery is available.
   - It writes `email_enabled` with the consent time. The email carries the
     existing one-click unsubscribe.
5. **The first 60 seconds.**
   - A signed-in reader with no follows sees, in place of the empty inbox,
     a "Pick 3 shows" step: six AI, tech and business shows from the top
     chart, plus "Paste a feed or Apple/YouTube link".
   - Following any of them goes through the same first-follow panel.
   - It is logged as experiment 3 in `docs/experiments.md`, read against
     activation.

### F. Measure, then prune; Pro waitlist

1. **Thin episode report.** `thestill public thin-report [--json]` lists
   each public episode with:
   - the words on the public page;
   - the checked quotes kept;
   - whether it has a named guest;
   - its search impressions over 90 days, from a Search Console CSV the user
     exports.

   It proposes a `noindex` rule and prints the count it would affect. Any
   rule that ships keeps a reversible list (`episode_noindex` setting) with
   a date and reason for each entry.
2. **Pro waitlist.**
   - A panel in Settings, and in the follow-quota refusal message: "Pro —
     coming later: unlimited follows, alerts on a person, company or topic,
     and full search history. [Tell me when it's ready]".
   - Each click records `pro_interest(user_id, feature, created_at)` once
     per user and feature, and a PostHog event.
   - The count appears in `thestill analytics` and `get_analytics`.
   - No price is shown.

## Execution plan

Each phase is its own PR from its own branch, merged in order. A release is
tagged when a phase is merged, with no more than one tag a day.

Exception: A0 to A3 ship as one release, tagged only once A1, A2 and A3
are all merged. A1's How page and footer promise a Report link on every
quote (A2) and link the weekly edition (A3), so A1 must not reach
production without them.

| Phase | PR content | Gate |
|---|---|---|
| A0 | Release `origin/main` as is: PR #563 plus the dependency bumps | The deploy succeeds. PostHog server events still arrive (posthog 8). An episode page drops a relayed quote. |
| A1 | Copy (A1), How page and the `doc` prerender kind (A2), the disclaimer line | `make test` on touched suites. Prerender parity. The landing h1 and the How page are server-written and in the sitemap. |
| A2 | `reports` table, API, CLI, quote-card button (A3) | Repository contract tests on both backends. A signed-out report round trip in Playwright. |
| A3 | `editions` table, service, CLI with the quote check, pages, links (A4) | `edition check` refuses a quote with a wrong speaker and an invented quote. The edition page is prerendered and in the sitemap. |
| — | First edition drafted, edited by the user, published | Every quote passes the check. It is live at `/who-said-what/ai/2026-12-04`. |
| B | Spec #120 Phase 2 | Parity tests. The AI topic page shows no relayed quote. Pass rate on prod reported. |
| C | Week section, best three, `entity_index`, `index-report` | The AI topic page is indexed and in the sitemap. Distribution reported. |
| D | Spec #119 Phase 1 and `claims digest` | Spec #119's golden-set gate. |
| E | Deep links, `opened_via`, schedule at first follow, opt-in panel, first-run step | Contract tests. On prod, after SES: one real email, opened, counted. |
| F | `thin-report`, `pro_interest`, panel | Report run on prod, numbers in this spec. |

Each phase updates this spec's status line and the README row.

## Alternatives considered

- **Noindex every episode page** (the brief's 3.2). Rejected: it removes
  the pages that brought every click and signup. The evidence that episode
  pages are what drags the site is the same as for any other type. Phase F
  measures a subset instead.
- **Index topic pages now by threshold.** Rejected. Today's topic page is
  the templated pattern the brief warns about: excerpts, some relayed.
  Topics are indexed only after Phases B and C.
- **Editions as markdown files in the repo.** Rejected: each edition would
  need a PR and a deploy (D1).
- **An in-app editions editor.** Deferred: it is the most to build, and the
  CLI flow serves one editor.
- **Automated "who disagrees" sections.** Deferred (D2).
- **Delete the disclaimer.** Rejected: moved and made actionable instead.
- **A paid tier now.** Rejected: no engaged readers to price against, and
  no billing code. A waitlist measures interest.

## Files touched (planned)

**Modified:**

- `thestill/web/frontend/src/pages/public/Landing.tsx`
- `thestill/web/frontend/src/components/public/PublicLayout.tsx`
- `thestill/web/frontend/src/pages/public/EntityPage.tsx`
- `thestill/web/frontend/src/PublicApp.tsx`
- `thestill/web/frontend/src/App.tsx`
- `thestill/web/public_prerender.py`
- `thestill/web/public_shell.py`
- `thestill/web/public_access.py`
- `thestill/web/routes/api_public.py`
- `thestill/web/routes/api_briefings.py`
- `thestill/services/briefing_email_renderer.py`
- `thestill/repositories/public_quotes.py`
- `thestill/cli.py`
- `thestill/services/abuse/settings_registry.py`
- `thestill/services/abuse/quotas.py`
- `thestill/utils/page_kind.py`
- `thestill/web/frontend/public/legal/terms.md` (its "can be wrong" line
  points to the How page)

**Created:**

- `thestill/web/frontend/public/help/how-this-is-made.md`
- `editions` and `reports` repositories, services, routes and migrations
- `public_summary_quotes` (Phase B)
- `pro_interest` (Phase F)
- the matching tests

## Risks

- **No recovery from search in weeks, whatever ships.** This spec is
  judged on links, editions read, and activation. Search recovery is not
  the measure.
- **The edition is a weekly commitment.** If an edition is skipped, the
  series shows the last one with its date, not an empty page.
- **Pre-ticked email consent.** UK PECR allows email the reader asked for,
  as a service email. The box is shown, never hidden, and unsubscribe is
  one click.
- **Spec #119 Phase 1 cost and precision** are unproven at corpus scale.
  Phase D's gate protects the rest.
- **Shared checkout.** Work happens in `../thestill-121` and later worktrees,
  never in the main checkout.

## Rollback

Each phase reverts on its own:

- Copy and the How page: revert the PR.
- Editions: `withdraw`, or revert. Their tables stay.
- Reports: the table stays, and the button goes.
- Phase B: pages fall back to computing per request.
- Phase C: clear `entity_index`.
- Email: `email_enabled` stays per reader, and `EMAIL_PROVIDER=none` stops
  sending.

The migrations only add tables and columns.

## Open questions

1. The series slug and topic for a second edition (tech? business?) are
   decided after four AI editions, by what they earn: links and readers.
2. Whether `/how-this-is-made` should be linked from every quote card, or
   only from the footer. Decided in A1 by looking at a phone-width page.
3. Spec #120's open question 2 (written at summarize time, or lazily) is
   answered here: written by a task after entity resolution.
