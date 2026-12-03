// Spec #94 — client for the signed-out public API under /api/public.
// Shapes mirror thestill/web/routes/api_public.py, which builds every
// response from an allowlist: no pipeline state, feed URLs or per-user flags.

export type PublicEntityType = 'person' | 'company' | 'product' | 'topic'
export type PublicSpeakerRole = 'guest' | 'host' | 'recurring'

export interface PublicEntityRef {
  name: string
  type: PublicEntityType
  slug: string
  /** Wikimedia image when the entity has one (people: a portrait). */
  image_url?: string | null
}

export interface PublicPodcast {
  slug: string
  title: string
  description: string | null
  author: string | null
  image_url: string | null
  explicit: boolean | null
  copyright: string | null
  website_url: string | null
  primary_category: string | null
  episodes_count: number
  summarised_count: number
  latest_pub_date: string | null
  apple_url: string | null
  spotify_url: string | null
  youtube_url: string | null
  hosts: PublicEntityRef[]
  recurring: PublicEntityRef[]
}

export interface PublicEpisodeListItem {
  slug: string
  title: string
  pub_date: string | null
  duration_formatted: string | null
  image_url: string | null
  summary_preview: string | null
  guests: PublicEntityRef[]
  podcast?: { slug: string; title: string; image_url: string | null }
}

export interface PublicEpisode {
  slug: string
  title: string
  description: string | null
  pub_date: string | null
  duration_formatted: string | null
  image_url: string | null
  explicit: boolean | null
  episode_number: number | null
  season_number: number | null
  website_url: string | null
  audio_url: string | null
  platform_links: { platform: string; url: string }[]
  has_transcript: boolean
  hosts: PublicEntityRef[]
  guests: PublicEntityRef[]
  podcast: {
    slug: string
    title: string
    author: string | null
    image_url: string | null
    apple_url: string | null
    spotify_url: string | null
    youtube_url: string | null
  }
}

export interface PublicSummary {
  /** The gist and key takeaways only; the full summary needs sign-in. */
  content: string
  /** Titles of the sections a signed-in reader also gets. */
  more_sections: string[]
  language: string
  canonical_language: string
  available_languages: string[]
}

export interface PublicQuote {
  text: string
  start_seconds: number
  /** Spec #114: the quote's short link id (`/q/<id>`), when it may become a
   * card. Absent from responses cached before the field existed. */
  share_id?: string | null
  speaker: { name: string; slug: string }
  /** What the quote names. Null on an episode page's quotes (spec #120:
   * the summary's Best Quotes are about the episode, not one thing). */
  about: { name: string; type: PublicEntityType; slug: string; id: string } | null
  episode: { slug: string; title: string; pub_date: string | null; image_url: string | null }
  podcast: { slug: string; title: string }
}

export interface PublicEntityPayload {
  entity: { name: string; type: PublicEntityType; slug: string; description: string | null; wikidata_qid: string | null }
  enrichment: {
    headline: string | null
    image_url: string | null
    image_attribution: string | null
    wikipedia_extract: string | null
    wikipedia_url: string | null
    facts: { label: string; value: string; url: string | null }[]
    affiliations: { relation: string; label: string; ref: { type: PublicEntityType; slug: string } | null }[]
  } | null
  stats: { shows: number; episodes: number; since: string | null; last_30_days: number }
  activity: { start: string; weeks: number[] }
  roles: {
    hosts: { slug: string; title: string; count: number | null }[]
    recurring: { slug: string; title: string; count: number | null }[]
    guest_episodes: {
      podcast_slug: string
      podcast_title: string
      episode_slug: string
      episode_title: string
      published_at: string | null
    }[]
  }
  most_discussed_on: { slug: string; title: string; count: number | null }[]
  related: (PublicEntityRef & { episode_count: number })[]
  featured_quote: PublicQuote | null
  topics: (PublicEntityRef & { id: string; quotes: number })[]
  speakers: { name: string; slug: string; quotes: number; shows: number; image_url: string | null; quote: string | null }[]
  quote_counts: { said: number; about: number }
  indexable: boolean
  /** Spec #121: this entity's latest Who said what edition, when there is one. */
  edition?: PublicEditionRef | null
}

/** Spec #114: one shared quote, as it was shared (`/q/<id>`). */
export interface PublicQuoteShare {
  id: string
  text: string
  start_seconds: number
  /** Null when the speaker can no longer be named. */
  speaker: { name: string; slug: string } | null
  episode: { slug: string; title: string }
  podcast: { slug: string; title: string }
}

export interface PublicQuotePage {
  quotes: PublicQuote[]
  total: number
  page: number
  next_page: number | null
}

export interface PublicEpisodeQuotes {
  quotes: PublicQuote[]
  /** Quotes matching the speaker filter (all of them without one). */
  total: number
  page: number
  next_page: number | null
  linked: PublicQuote | null
  /** Everyone quoted in the episode, most quotes first (ignores the filter). */
  speakers: { name: string; slug: string; quotes: number }[]
  // ``role`` is set on the people who take part in the episode; absent in
  // a response cached from before the field existed.
  mentioned: (PublicEntityRef & { count: number; role?: PublicSpeakerRole | null })[]
}

export interface PublicTopChart {
  region: string
  available_regions: string[]
  available_categories: string[]
  top_podcasts: {
    rank: number
    name: string
    artist: string | null
    image_url: string | null
    category: string | null
    apple_url: string | null
    podcast_slug: string | null
  }[]
}

export interface PublicWhoSaidWhat {
  entity: PublicEntityRef | null
  days: number
  shows: number
  speakers: number
  quotes: PublicQuote[]
  /** Spec #121: the latest weekly edition, when there is one. */
  edition?: PublicEditionRef | null
}

/** Spec #121 — a weekly Who said what edition, as a link. */
export interface PublicEditionRef {
  series: string
  date: string
  title: string
  standfirst: string
  path: string
}

export type PublicEditionBlock = { kind: 'markdown'; text: string } | { kind: 'quote'; quote: PublicQuote }

export interface PublicEdition extends PublicEditionRef {
  published_at: string | null
  updated_at: string | null
  topic: PublicEntityRef | null
  blocks: PublicEditionBlock[]
  more: PublicEditionRef[]
}

export interface PublicEditionList {
  series: string | null
  title: string
  editions: PublicEditionRef[]
}

/** A 404 from the public API: the page does not exist or is not public. */
export class PublicNotFound extends Error {}

async function get<T>(path: string): Promise<T> {
  const response = await fetch(`/api/public${path}`, { credentials: 'include' })
  // 410: a withdrawn edition (spec #121) is as gone as a missing page.
  if (response.status === 404 || response.status === 410) throw new PublicNotFound(path)
  if (!response.ok) throw new Error(`Public API error: ${response.status}`)
  return response.json() as Promise<T>
}

const enc = encodeURIComponent

export const publicApi = {
  podcast: (slug: string) => get<{ podcast: PublicPodcast }>(`/podcasts/${enc(slug)}`),
  podcastEpisodes: (slug: string, offset = 0, limit = 10) =>
    get<{ episodes: PublicEpisodeListItem[]; total: number; next_offset: number | null }>(
      `/podcasts/${enc(slug)}/episodes?limit=${limit}&offset=${offset}`,
    ),
  episode: (podcastSlug: string, episodeSlug: string) =>
    get<{ episode: PublicEpisode }>(`/podcasts/${enc(podcastSlug)}/episodes/${enc(episodeSlug)}`),
  summary: (podcastSlug: string, episodeSlug: string) =>
    get<PublicSummary>(`/podcasts/${enc(podcastSlug)}/episodes/${enc(episodeSlug)}/summary`),
  episodeQuotes: (podcastSlug: string, episodeSlug: string, q?: number | null, speaker?: string | null, page = 1) => {
    const params = new URLSearchParams({ page: String(page) })
    if (q != null) params.set('q', String(q))
    if (speaker) params.set('speaker', speaker)
    return get<PublicEpisodeQuotes>(`/podcasts/${enc(podcastSlug)}/episodes/${enc(episodeSlug)}/quotes?${params.toString()}`)
  },
  quoteShare: (id: string) => get<{ share: PublicQuoteShare }>(`/quote-shares/${enc(id)}`),
  whoSaidWhat: () => get<PublicWhoSaidWhat>('/who-said-what'),
  recentSummaries: (limit = 6) => get<{ episodes: PublicEpisodeListItem[] }>(`/recent-summaries?limit=${limit}`),
  topChart: (region?: string, category?: string) => {
    const params = new URLSearchParams()
    if (region) params.set('region', region)
    if (category) params.set('category', category)
    const qs = params.toString()
    return get<PublicTopChart>(`/top-podcasts${qs ? `?${qs}` : ''}`)
  },
  entity: (type: string, slug: string) => get<PublicEntityPayload>(`/entities/${enc(type)}/${enc(slug)}`),
  edition: (series: string, date: string) => get<PublicEdition>(`/editions/${enc(series)}/${enc(date)}`),
  editions: (series: string | null) => get<PublicEditionList>(`/editions${series ? `?series=${enc(series)}` : ''}`),
  entityQuotes: (type: string, slug: string, kind: 'said' | 'about', page = 1, about?: string | null) => {
    const params = new URLSearchParams({ kind, page: String(page) })
    if (about) params.set('about', about)
    return get<PublicQuotePage>(`/entities/${enc(type)}/${enc(slug)}/quotes?${params.toString()}`)
  },
}

/**
 * Spec #105 — every public React Query key, in one place. The hooks read
 * through these, and the server's data block names a factory here plus its
 * arguments (``{query: 'episode', args: [show, episode]}``), so the seeded
 * key is always the key the hook reads.
 */
export const publicKeys = {
  podcast: (slug: string) => ['public', 'podcast', slug] as const,
  podcastEpisodes: (slug: string) => ['public', 'podcast-episodes', slug] as const,
  episode: (podcastSlug: string, episodeSlug: string) => ['public', 'episode', podcastSlug, episodeSlug] as const,
  summary: (podcastSlug: string, episodeSlug: string) => ['public', 'summary', podcastSlug, episodeSlug] as const,
  episodeQuotes: (podcastSlug: string, episodeSlug: string, q: number | null, speaker: string | null) =>
    ['public', 'episode-quotes', podcastSlug, episodeSlug, q, speaker ?? ''] as const,
  quoteShare: (id: string) => ['public', 'quote-share', id] as const,
  recent: (limit: number) => ['public', 'recent', limit] as const,
  top: (region?: string, category?: string) => ['public', 'top', region ?? '', category ?? ''] as const,
  entity: (type: string, slug: string) => ['public', 'entity', type, slug] as const,
  entityQuotes: (type: string, slug: string, kind: 'said' | 'about', about: string | null) =>
    ['public', 'entity-quotes', type, slug, kind, about ?? ''] as const,
  whoSaidWhat: () => ['public', 'who-said-what'] as const,
  /** A Markdown help page, filled (``Help.tsx``; spec #121 server-writes it). */
  help: (doc: string) => ['public', 'help', doc] as const,
  edition: (series: string, date: string) => ['public', 'edition', series, date] as const,
  editions: (series: string | null) => ['public', 'editions', series ?? ''] as const,
}

export type PublicQueryName = keyof typeof publicKeys

/** "mm:ss" or "h:mm:ss" for a start second. */
export function formatTimestamp(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = String(s % 60).padStart(2, '0')
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`
}

/** "11 Oct 2026" in the visitor's locale order. */
export function formatDate(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
}

export function entityPath(ref: { type: string; slug: string }): string {
  return `/entities/${ref.type}/${ref.slug}`
}

export function episodePath(podcastSlug: string, episodeSlug: string): string {
  return `/podcasts/${podcastSlug}/episodes/${episodeSlug}`
}
