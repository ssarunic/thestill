// Spec #121 A3 — "Report a mistake" on a public quote. Every quote card
// links to one signed-in page, /report, that carries the quote in short
// query parameters (the sign-in return path is capped at 512 characters,
// so the words are cut; the server takes the full text from the quote's
// short link when there is one). The server writes the same link
// (``public_prerender.report_path``).

export type ReportCategory = 'wrong_speaker' | 'wrong_words' | 'wrong_timestamp' | 'relayed' | 'other'
export type ReportSurface = 'episode' | 'person' | 'entity' | 'edition' | 'share' | 'landing'

/** In the order the form lists them, in the reader's words. */
export const REPORT_CATEGORIES: { value: ReportCategory; label: string }[] = [
  { value: 'wrong_speaker', label: 'Someone else said this' },
  { value: 'wrong_words', label: 'The words are not what was said' },
  { value: 'wrong_timestamp', label: 'The time is wrong' },
  { value: 'relayed', label: "They are quoting someone else's words" },
  { value: 'other', label: 'Something else' },
]

const SURFACES: readonly ReportSurface[] = ['episode', 'person', 'entity', 'edition', 'share', 'landing']
export const REPORT_WORDS_MAX = 160
/** Under ``safeNextPath``'s 512, encoded: a non-Latin quote percent-encodes
 * to several times its length, so the words are cut to fit this. */
export const REPORT_PATH_MAX = 480

/** Which kind of public page ``pathname`` is, for the report's record. */
export function reportSurface(pathname: string): ReportSurface {
  if (pathname === '/' || pathname === '') return 'landing'
  if (pathname.startsWith('/who-said-what')) return 'edition'
  if (pathname.startsWith('/entities/person/')) return 'person'
  if (pathname.startsWith('/entities/')) return 'entity'
  if (pathname.startsWith('/q/') || pathname.startsWith('/share')) return 'share'
  return 'episode'
}

export interface ReportableQuote {
  text: string
  start_seconds: number
  share_id?: string | null
  speaker: { name: string }
  episode: { slug: string }
  podcast: { slug: string }
}

function cut(words: string, max: number): string {
  const text = words.replace(/\s+/g, ' ').trim()
  if (text.length <= max) return text
  return `${text.slice(0, max - 1).replace(/\s+\S*$/, '')}…`
}

/** ``/report?…`` for ``quote`` seen on a ``surface`` page. */
export function reportPath(quote: ReportableQuote, surface: ReportSurface): string {
  const params = new URLSearchParams({
    p: quote.podcast.slug,
    e: quote.episode.slug,
    t: String(Math.max(0, Math.floor(quote.start_seconds))),
    s: surface,
  })
  if (quote.share_id) params.set('q', quote.share_id)
  params.set('n', cut(quote.speaker.name, 80))
  // Shrink the words first; if long slugs and a long (non-Latin) name still
  // overflow, drop the name, which is display-only (the server has its own).
  // Past the sign-in limit, ``next`` would be dropped and the report lost.
  for (const withName of [true, false]) {
    if (!withName) params.delete('n')
    for (let max = REPORT_WORDS_MAX; ; max = Math.floor(max * 0.8)) {
      params.set('w', cut(quote.text, max))
      const path = `/report?${params.toString()}`
      if (path.length <= REPORT_PATH_MAX || (max <= 12 && !withName)) return path
      if (max <= 12) break
    }
  }
  return `/report?${params.toString()}`
}

export interface ReportRequest {
  podcastSlug: string
  episodeSlug: string
  startSeconds: number
  surface: ReportSurface
  shareId: string | null
  speakerName: string | null
  words: string
}

/** The quote a ``/report`` URL names, or null when it names none. */
export function parseReportParams(search: string): ReportRequest | null {
  const params = new URLSearchParams(search)
  const podcastSlug = params.get('p') ?? ''
  const episodeSlug = params.get('e') ?? ''
  const startSeconds = Number(params.get('t'))
  const words = (params.get('w') ?? '').trim()
  if (!/^[a-z0-9][a-z0-9-]*$/.test(podcastSlug) || !/^[a-z0-9][a-z0-9-]*$/.test(episodeSlug)) return null
  if (!Number.isInteger(startSeconds) || startSeconds < 0 || !words) return null
  const surface = SURFACES.find((s) => s === params.get('s')) ?? 'episode'
  return {
    podcastSlug,
    episodeSlug,
    startSeconds,
    surface,
    shareId: params.get('q') || null,
    speakerName: params.get('n') || null,
    words,
  }
}
