# How this is made

Thestill turns podcast episodes into text you can read, search and quote. This page says where that text comes from, what is checked before a quote appears on a public page, who is responsible, and how to report a mistake.

## Where it comes from

- **Episodes** come from the shows' own public feeds: their RSS feeds, and YouTube for shows published there. Thestill does not host or play audio on public pages. "Play from" opens the moment in the reader for signed-in readers, and episode pages link to the episode on Apple Podcasts, Spotify and YouTube where we can find it.
- **Transcripts** are made by speech recognition, which also separates the voices in the conversation.
- **Speakers** are named from the show's own credits and from the conversation itself: hosts from the show, guests from the episode. People are linked to their Wikidata entry only where the match is clear.
- **Summaries** are written by a language model (currently Google Gemini) from the transcript. The model also picks each episode's best quotes and says who said them and when.

## What is checked before a quote is public

A quote on an episode page is checked by code, not by the model:

1. **The words are in the transcript.** The quote must match the transcript, at the moment the summary cites or elsewhere in the episode. Small differences are allowed, such as a dropped "um" or a marked cut ("…"). A paraphrase is not allowed.
2. **The speaker is who the summary says.** The person the summary names must be the person speaking at that moment in the transcript.
3. **It is their own words.** A quote the summary marks as read out, quoted or retold from someone else is dropped. This check relies on the summary saying so, so it is the one most worth reporting when it misses.

A quote that fails any check is not shown. About a quarter of the model's picks fail and are left out. The timestamp on each quote is where it starts in the episode.

Person, topic and company pages, and the home page's "Who said what this week" panel, are moving to the same check. Until then, their quotes are passages picked automatically from the transcript, in which the person speaks or the subject is named.

## The weekly edition

The weekly edition, at [/who-said-what](/who-said-what), is written and edited by a person, not generated. Every quote in it is checked by code before it is published: the words must be in the transcript word for word, said by the person the edition names. If the transcript later gives those words to someone else, the quote comes off the page. The editor answers for the third check, that the words are the speaker's own. Each quote links to its episode and minute.

## Who is responsible

Thestill is made by {{operator_name}}, {{operator_description}}. They are responsible for what it publishes.

## Corrections

Every quote has a **Report** link. Choose what is wrong (the speaker, the words, the time, or that the words were someone else's) and add a note if you like. You need to be signed in, so a report can be followed up.

Each report is read. When a quote is wrong, it is fixed or withdrawn wherever it appears: on the episode page, on person and topic pages, in the weekly edition, and in any short link already shared. Fixes are logged.

Shows that would rather not appear on Thestill can ask to be removed; see the [Terms](/terms).
