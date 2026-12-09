// Spec #94 — a public episode: the summary, who spoke and their best
// lines. The transcript exists behind sign-in; the tab says so. Spec #120:
// the lines are the summary's Best Quotes, and "Play from" signs in and
// plays them in the signed-in reader; nothing here sends a visitor away.
import { Suspense, useEffect } from 'react'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { PublicNotFound, entityPath, episodePath, formatDate } from '../../api/public'
import {
  Avatar,
  Button,
  EntityGroups,
  TakingPart,
  FilterChip,
  ListenOn,
  QuoteCard,
  type QuoteCardQuote,
  QuoteSkeleton,
  SignInCard,
  Skeleton,
} from '../../components/public/ui'
import { PublicSummaryViewer as SummaryViewer } from '../../components/public/summaryViewer'
import { useSignIn } from '../../components/public/helpers'
import { deepLinkParam } from '../../hooks/useDeepLinkSeek'
import {
  usePublicEpisode,
  usePublicEpisodeQuotes,
  usePublicPodcastEpisodes,
  usePublicQuoteShare,
  usePublicSummary,
} from '../../hooks/usePublicApi'
import NotFound, { ModuleError } from './NotFound'


// The signed-in reader's section names (EntityRail). The people who take
// part are listed apart, under "In this episode" (TakingPart).
const MENTIONED_TITLES = {
  person: 'People mentioned',
  company: 'Companies mentioned',
  product: 'Products',
  topic: 'Topics',
} as const

export default function Episode() {
  const { podcastSlug = '', episodeSlug = '' } = useParams()
  const [params] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  // ``t`` is the shared deep-link parameter (signed-in reader too), in the
  // query or the fragment; ``q`` was its first name and still works for
  // links shared before.
  const q = deepLinkParam(location.search, location.hash, 't') ?? params.get('q')
  const linkedSeconds = q && /^\d{1,6}$/.test(q) ? Number(q) : null
  // Spec #114: a quote short link lands here with its id (`#t=…&s=…`). The
  // time alone cannot say which quote was shared: several excerpts of one
  // turn start at the same second.
  const s = deepLinkParam(location.search, location.hash, 's')
  const shareId = s && /^[a-z2-7]{10,12}$/.test(s) ? s : null
  const tab = params.get('view') === 'transcript' ? 'transcript' : 'summary'
  const speaker = params.get('speaker')

  const episodeQuery = usePublicEpisode(podcastSlug, episodeSlug)
  const summary = usePublicSummary(podcastSlug, episodeSlug)
  // Signed out, the API serves only the gist and key takeaways; the rest of
  // the summary is behind sign-in and comes back to this episode.
  const episodeHref = episodePath(podcastSlug, episodeSlug)
  const readFullSummary = useSignIn('summary', episodeHref)
  // Spec #117 — Follow signs in and comes back to this episode, where the
  // follow completes (the pending follow set on /login).
  const signInToFollow = useSignIn('follow', episodeHref)
  // A response cached from before the cut has no ``more_sections``.
  const moreSections = summary.data?.more_sections ?? []
  // The signed-in reader opens on the transcript with ?view=transcript; a
  // visitor who came from a quote lands on its line (?t=, see
  // episodeTimestampPath).
  const transcriptPath = `${episodeHref}?view=transcript${linkedSeconds != null ? `&t=${linkedSeconds}` : ''}`
  const quotes = usePublicEpisodeQuotes(podcastSlug, episodeSlug, linkedSeconds, speaker)
  const firstPage = quotes.data?.pages[0]
  const more = usePublicPodcastEpisodes(podcastSlug)

  const mentioned = firstPage?.mentioned ?? []
  const takingPart = mentioned.flatMap((entity) => (entity.role ? [{ ...entity, role: entity.role }] : []))
  const onlyMentioned = mentioned.filter((entity) => !entity.role)

  // The shared quote as it was shared, when the link names one of this
  // episode; otherwise (no id, a withdrawn link, still loading) the quote
  // at that time, as before.
  const sharedQuery = usePublicQuoteShare(shareId)
  const share = sharedQuery.data?.share
  const shared: QuoteCardQuote | null =
    share && share.podcast.slug === podcastSlug && share.episode.slug === episodeSlug
      ? {
          text: share.text,
          start_seconds: share.start_seconds,
          share_id: share.id,
          speaker: share.speaker ?? { name: 'A guest', slug: null },
          episode: { ...share.episode, pub_date: null, image_url: null },
          podcast: share.podcast,
        }
      : null
  const linked: QuoteCardQuote | null = shared ?? firstPage?.linked ?? null
  const linkedId = linked ? `quote-${linked.start_seconds}` : null
  // A shared quote is matched by its id: another excerpt of the same turn
  // is not it, and its card may show fewer words than the list does (the
  // card drops a spoken "And so" and keeps whole sentences).
  const isLinkedQuote = (quote: { start_seconds: number; share_id?: string | null }) =>
    !!linked && quote.start_seconds === linked.start_seconds && (!shared || quote.share_id === shared.share_id)
  const shown = quotes.data?.pages.flatMap((p) => p.quotes) ?? []
  const linkedInList = shown.some(isLinkedQuote)
  // The page scrolls to the linked quote once, when both the share lookup
  // and the episode's quotes are in: before that, the quote at that time
  // may not be the one that was shared, and the linked card may yet move
  // from above the list into it. `linkedWords` and `linkedInList` re-run
  // the scroll if either still changes afterwards.
  const awaitingLinked = (!!shareId && sharedQuery.isLoading) || quotes.isLoading
  const linkedWords = linked?.text ?? null
  useEffect(() => {
    if (!linkedId || awaitingLinked) return
    const el = document.getElementById(linkedId)
    if (!el) return
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' })
  }, [linkedId, linkedWords, linkedInList, awaitingLinked])

  const speakers = firstPage?.speakers ?? []
  const quoteCount = speakers.reduce((n, s) => n + s.quotes, 0)

  if (episodeQuery.error instanceof PublicNotFound) {
    return <NotFound title="This episode isn't summarised yet" message="Its show may have newer episodes with summaries." />
  }
  const episode = episodeQuery.data?.episode
  // Filter and tab changes keep the fragment, so the linked quote stays pinned.
  const setParams = (next: URLSearchParams) => {
    const search = next.toString()
    void navigate({ search: search ? `?${search}` : '', hash: location.hash }, { replace: true })
  }
  const setSpeaker = (slug: string | null) => {
    const nextParams = new URLSearchParams(params)
    if (slug) nextParams.set('speaker', slug)
    else nextParams.delete('speaker')
    setParams(nextParams)
  }
  const setTab = (next: 'summary' | 'transcript') => {
    const nextParams = new URLSearchParams(params)
    if (next === 'transcript') nextParams.set('view', 'transcript')
    else nextParams.delete('view')
    setParams(nextParams)
  }
  const people = episode ? [...episode.hosts, ...episode.guests] : []
  const youtube = episode?.platform_links.find((l) => l.platform === 'youtube')?.url ?? null
  const moreEpisodes = (more.data?.pages[0]?.episodes ?? []).filter((e) => e.slug !== episodeSlug).slice(0, 3)

  return (
    <div className="ts-container">
      <section className="ts-hero">
        {episode ? <Avatar src={episode.image_url} name={episode.title} size={112} shape="square" eager /> : <Skeleton width={112} height={112} />}
        <div className="ts-hero-body">
          {episode ? (
            <>
              <span className="ts-eyebrow">
                <Link to={`/podcasts/${episode.podcast.slug}`}>{episode.podcast.title}</Link>
                <Button to={signInToFollow} rel="nofollow" variant="secondary" size="sm">
                  Follow
                </Button>
                {episode.pub_date && <span>· {formatDate(episode.pub_date)}</span>}
                {episode.duration_formatted && <span>· {episode.duration_formatted}</span>}
              </span>
              <h1 className="ts-episode-title">{episode.title}</h1>
              {people.length > 0 && (
                <div className="ts-eprow-guests" style={{ fontSize: 15 }}>
                  <span>With </span>
                  {people.slice(0, 4).map((p, i) => (
                    <span key={p.slug}>
                      {i > 0 && (i === Math.min(people.length, 4) - 1 ? ' and ' : ', ')}
                      <Link to={entityPath(p)}>{p.name}</Link>
                    </span>
                  ))}
                  {people.length > 4 && <span> and {people.length - 4} others</span>}
                </div>
              )}
              <ListenOn
                label={false}
                links={[
                  { platform: 'apple', url: episode.platform_links.find((l) => l.platform === 'apple')?.url ?? episode.podcast.apple_url },
                  { platform: 'spotify', url: episode.platform_links.find((l) => l.platform === 'spotify')?.url ?? episode.podcast.spotify_url },
                  { platform: 'youtube', url: youtube ?? episode.podcast.youtube_url },
                ]}
              />
            </>
          ) : (
            <>
              <Skeleton width={180} height={14} />
              <Skeleton width="80%" height={30} />
            </>
          )}
        </div>
      </section>

      <div className="ts-columns" style={{ paddingTop: 32 }}>
        <div className="ts-stack">
          <div className="ts-tabs">
            <div role="tablist" className="ts-tabs-list">
              <button type="button" role="tab" aria-selected={tab === 'summary'} className={`ts-tab ${tab === 'summary' ? 'ts-tab-active' : ''}`} onClick={() => setTab('summary')}>
                Summary
              </button>
              {/* Spec #102 — the tab opens in place and shows the sign-in card;
                  its button signs in and comes back to the transcript. */}
              <button type="button" role="tab" aria-selected={tab === 'transcript'} className={`ts-tab ${tab === 'transcript' ? 'ts-tab-active' : ''}`} onClick={() => setTab('transcript')}>
                Transcript
              </button>
            </div>
          </div>

          {tab === 'transcript' ? (
            <SignInCard title="The full transcript, with speaker names and timestamps, is one sign-in away." buttonLabel="Read the transcript" intent="transcript" next={transcriptPath}>
              Sign in to read every word, with speaker names and timestamps.
            </SignInCard>
          ) : (
            <article className="ts-summary ts-fade-in">
              {summary.isLoading && (
                <>
                  <Skeleton width="100%" height={16} />
                  <div style={{ height: 10 }} />
                  <Skeleton width="92%" height={16} />
                  <div style={{ height: 10 }} />
                  <Skeleton width="85%" height={16} />
                </>
              )}
              {summary.isError && <ModuleError onRetry={() => summary.refetch()} />}
              {summary.data && (
                <Suspense fallback={<Skeleton width="100%" height={200} />}>
                  <SummaryViewer content={summary.data.content} available />
                </Suspense>
              )}
              {moreSections.length > 0 && (
                <div className="ts-summary-more">
                  <Button variant="secondary" to={readFullSummary} rel="nofollow">
                    Read the full summary
                  </Button>
                  <span className="ts-meta">Also: {moreSections.join(' · ')}</span>
                </div>
              )}
            </article>
          )}

          {(quotes.isLoading || quoteCount >= 2 || linked) && (
            <section className="ts-section" aria-labelledby="episode-quotes">
              <div className="ts-section-head">
                <h2 className="ts-h2" id="episode-quotes">
                  Quotes from this episode
                </h2>
              </div>
              {speakers.length > 1 && (
                <div className="ts-chips" role="group" aria-label="Filter by speaker">
                  <FilterChip selected={!speaker} onClick={() => setSpeaker(null)}>
                    All
                  </FilterChip>
                  {speakers.map((s) => (
                    <FilterChip key={s.slug} selected={speaker === s.slug} onClick={() => setSpeaker(s.slug)}>
                      {s.name}
                    </FilterChip>
                  ))}
                </div>
              )}
              <div className="ts-quote-list">
                {quotes.isLoading && (
                  <>
                    <QuoteSkeleton />
                    <QuoteSkeleton />
                  </>
                )}
                {linked && !linkedInList && !speaker && (
                  <QuoteCard quote={linked} variant="linked" label="Linked quote" showShow={false} showDate={false} play id={linkedId ?? undefined} className="ts-highlight" />
                )}
                {shown.map((quote) => {
                  const isLinked = isLinkedQuote(quote)
                  return (
                    <QuoteCard
                      key={`${quote.start_seconds}-${quote.share_id ?? quote.text.slice(0, 32)}`}
                      // The shared quote shows the words that were shared
                      // (the card's), wherever in the list it sits.
                      quote={isLinked && shared ? shared : quote}
                      variant={isLinked ? 'linked' : 'stream'}
                      label={isLinked ? 'Linked quote' : undefined}
                      showShow={false}
                      showDate={false}
                      play
                      id={isLinked ? linkedId ?? undefined : undefined}
                      className={isLinked ? 'ts-highlight' : undefined}
                    />
                  )
                })}
                {quotes.isFetchingNextPage && <QuoteSkeleton />}
                {quotes.hasNextPage && !quotes.isFetchingNextPage && (
                  <div>
                    <Button variant="text" onClick={() => quotes.fetchNextPage()}>
                      Show more quotes
                    </Button>
                  </div>
                )}
              </div>
            </section>
          )}
        </div>

        <aside className="ts-rail" aria-label="About this episode">
          {firstPage && (
            <>
              <TakingPart people={takingPart} />
              <EntityGroups
                items={onlyMentioned}
                titles={MENTIONED_TITLES}
                count={(entity) => `${entity.count}×`}
              />
            </>
          )}
          {episode?.description && (
            <section className="ts-rail-module">
              <h3 className="ts-rail-label">From the publisher</h3>
              <p className="ts-about ts-description ts-clamp-5 ts-muted" style={{ fontSize: 14, lineHeight: '21px' }}>
                {episode.description}
              </p>
            </section>
          )}
          {moreEpisodes.length > 0 && episode && (
            <section className="ts-rail-module">
              <h3 className="ts-rail-label">More from {episode.podcast.title}</h3>
              <ul className="ts-related">
                {moreEpisodes.map((e) => (
                  <li key={e.slug} style={{ display: 'block' }}>
                    <Link to={episodePath(podcastSlug, e.slug)} style={{ display: 'block' }}>
                      <span className="ts-meta" style={{ display: 'block' }}>
                        {formatDate(e.pub_date)}
                      </span>
                      <span style={{ fontWeight: 600 }}>{e.title}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </aside>
      </div>
    </div>
  )
}
