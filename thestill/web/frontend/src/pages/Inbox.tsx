import { useState, useMemo } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { useArrivingSoon, useInboxInfinite } from '../hooks/useApi'
import { useDebouncedSearchParam } from '../hooks/useDebouncedSearchParam'
import type { InboxItem, InboxState } from '../api/types'
import BriefingCard from '../components/BriefingCard'
import ContinueListening from '../components/ContinueListening'
import Button, { PlusIcon } from '../components/Button'
import ImportEpisodeModal from '../components/ImportEpisodeModal'
import ListGroup from '../components/ListGroup'
import ListRow, { ListRowArtwork } from '../components/ListRow'
import SearchBox from '../components/SearchBox'
import SegmentedControl from '../components/SegmentedControl'
import { ProgressPill } from '../components/InboxProgress'
import { ArtworkWithProgress, ListeningLabel } from '../components/ListeningProgress'
import { useResolvedListening } from '../hooks/useListening'
import { arrivingProgress, deriveProgress } from '../utils/inbox'
import { listeningState, progressFraction, timeLeftLabel } from '../utils/listeningFormat'

// Compact, single-token timestamp: today → "12:50", this year → "8 Aug",
// older → "8 Aug 24". Never wraps, so the meta row stays one line on phones.
function formatCompact(iso: string): string {
  const date = new Date(iso)
  const now = new Date()
  if (date.toDateString() === now.toDateString()) {
    return date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
  }
  return date.toLocaleDateString(undefined, {
    day: 'numeric',
    month: 'short',
    ...(date.getFullYear() === now.getFullYear() ? {} : { year: '2-digit' }),
  })
}

function formatFull(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

// Read state is conveyed like an email client: title weight is the *sole*
// unread signal (a dot alongside it was redundant), quiet styling for read,
// a bookmark glyph for saved, and a dimmed row for dismissed. Screen readers
// still get the state as text.
function SavedIcon() {
  return (
    <svg
      viewBox="0 0 20 20"
      fill="currentColor"
      aria-hidden="true"
      className="w-3.5 h-3.5 text-yellow-500 flex-shrink-0"
    >
      <path d="M5 3a2 2 0 0 0-2 2v12l7-4 7 4V5a2 2 0 0 0-2-2H5z" />
    </svg>
  )
}

function InboxRow({ item }: { item: InboxItem }) {
  const { entry, episode, podcast } = item
  // Spec #52 — carrying the inbox location in navigation state makes App
  // render the episode in the reader overlay above the still-mounted list.
  // Cmd/middle-click opens a new tab with no state → standalone page.
  const location = useLocation()
  const episodeHref = `/podcasts/${podcast.slug || podcast.id}/episodes/${episode.slug || episode.id}`
  const progress = deriveProgress(episode)
  // Only surface the progress pill while the row hasn't reached the inbox's
  // "ready to read" state — once summarised, the read-state styling is
  // enough signal.
  const showProgress = progress.kind !== 'ready'
  const isUnread = entry.state === 'unread'
  const isDismissed = entry.state === 'dismissed'
  // The row shows when the episode was published (what the content's age
  // means to the reader); the list stays sorted by delivery, and the delivery
  // time lives in the tooltip. Feeds without a pub date fall back to delivery.
  const shownAt = episode.pub_date ?? entry.delivered_at
  // Spec #90 — listening progress in the existing artwork and meta line;
  // no extra row height (spec #73).
  const listening = useResolvedListening(episode.id, item.listening)
  const played = listeningState(listening) === 'played'
  const timeLeft = timeLeftLabel(listening, episode.duration)
  return (
    <ListRow
      align="start"
      to={episodeHref}
      state={{ backgroundLocation: location }}
      className={isDismissed ? 'opacity-60' : ''}
      // Episode artwork first (matches the reader header), podcast artwork as
      // the fallback when the feed item carries none.
      leading={
        <ArtworkWithProgress
          artwork={<ListRowArtwork sources={[episode.image_url, podcast.image_url]} />}
          fraction={progressFraction(listening, episode.duration)}
        />
      }
      overline={
        <div className="flex items-center gap-1.5">
          {entry.state === 'saved' && <SavedIcon />}
          <p className="flex-1 min-w-0 truncate text-xs sm:text-sm text-gray-500">
            {podcast.title}
          </p>
          {entry.source === 'import' && (
            <span className="text-xs text-gray-400 italic flex-shrink-0">imported</span>
          )}
          {(played || timeLeft) && (
            <span className="text-xs text-gray-500">
              <ListeningLabel label={timeLeft} played={played} />
            </span>
          )}
          <time
            dateTime={shownAt}
            title={`Delivered ${formatFull(entry.delivered_at)}`}
            className="text-xs text-gray-400 whitespace-nowrap flex-shrink-0"
          >
            {formatCompact(shownAt)}
          </time>
          <span className="sr-only">{entry.state}</span>
        </div>
      }
      title={episode.title}
      titleClassName={`group-hover:text-primary-600 ${
        isUnread ? 'font-semibold text-gray-900' : 'font-normal text-gray-600'
      }`}
      footer={
        showProgress ? (
          <div className="mt-1.5">
            <ProgressPill status={progress} />
          </div>
        ) : undefined
      }
    />
  )
}

// Spec #88: mail-style views over the same immutable delivery log. ``All``
// is the triage list (dismissed hidden); the others filter by row state.
type InboxView = 'all' | 'unread' | 'saved'

const VIEWS: { key: InboxView; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'unread', label: 'Unread' },
  { key: 'saved', label: 'Saved' },
]

const VIEW_STATE: Record<InboxView, InboxState | undefined> = {
  all: undefined,
  unread: 'unread',
  saved: 'saved',
}

function parseView(raw: string | null): InboxView {
  return raw === 'unread' || raw === 'saved' ? raw : 'all'
}

// Spec #88 "Arriving soon": followed podcasts' episodes still in the
// pipeline. Read-only, not inbox rows; each leaves the strip when publish
// fan-out delivers it. A failed request hides the strip rather than
// pretending nothing is on its way.
function ArrivingSoon() {
  const { data, isError } = useArrivingSoon()
  // Folded to its one-line summary: the strip is news about the pipeline,
  // not something to read, so it should not push the inbox off a phone.
  const [open, setOpen] = useState(false)
  if (isError || !data || data.items.length === 0) return null
  const more = data.total - data.items.length
  return (
    <section aria-labelledby="arriving-soon-heading" data-testid="arriving-soon">
      <h2 id="arriving-soon-heading" className="text-sm font-medium text-gray-500">
        <button
          type="button"
          onClick={() => setOpen((o) => !o)}
          aria-expanded={open}
          aria-controls="arriving-soon-list"
          className="flex items-center gap-1 hover:text-gray-700"
        >
          Arriving soon <span className="text-gray-400">· {data.total}</span>
          <svg
            className={`w-4 h-4 text-gray-400 transition-transform ${open ? 'rotate-90' : ''}`}
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
            aria-hidden="true"
          >
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
          </svg>
        </button>
      </h2>
      {open && (
        <div id="arriving-soon-list" className="mt-2">
          <ul className="space-y-1">
            {data.items.map(({ episode, podcast, active_stage, active_status }) => (
              <li key={episode.id}>
                <Link
                  to={`/podcasts/${podcast.slug || podcast.id}/episodes/${episode.slug || episode.id}`}
                  className="flex items-center gap-3 rounded-md px-2 py-1.5 hover:bg-gray-50"
                >
                  <ListRowArtwork sources={[episode.image_url, podcast.image_url]} />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-xs text-gray-500">{podcast.title}</span>
                    <span className="block truncate text-sm text-gray-700">{episode.title}</span>
                  </span>
                  <ProgressPill status={arrivingProgress(episode, active_stage, active_status)} />
                </Link>
              </li>
            ))}
          </ul>
          {more > 0 && <p className="mt-1 px-2 text-xs text-gray-400">and {more} more</p>}
        </div>
      )}
    </section>
  )
}

export default function Inbox() {
  const [isImportModalOpen, setIsImportModalOpen] = useState(false)

  // Spec #88: the view lives in ``?view=`` beside ``?q=`` so Back restores
  // both; switching views keeps the search, clearing the search keeps the view.
  const [searchParams, setSearchParams] = useSearchParams()
  const view = parseView(searchParams.get('view'))
  const setView = (next: InboxView) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev)
        if (next === 'all') params.delete('view')
        else params.set('view', next)
        return params
      },
      { replace: true },
    )

  // Spec #85: the search filters the user's own deliveries server-side (the
  // list is paginated, so a client-side filter would miss unloaded pages).
  // It lives in ``?q=`` so Back restores it.
  const { value: searchInput, debouncedValue: q, setValue: setSearchInput } =
    useDebouncedSearchParam('q')
  const isFiltering = q.length > 0
  // The phone search row shows once opened, and whenever there is a query
  // (a Back to ``?q=…`` restores it open).
  const [phoneSearchOpen, setPhoneSearchOpen] = useState(false)
  const showPhoneSearch = phoneSearchOpen || searchInput.length > 0
  const searchBoxProps = {
    value: searchInput,
    onChange: setSearchInput,
    placeholder: 'Search your inbox',
    ariaLabel: 'Search your inbox',
  }

  // Poll while at least one episode is still working through the pipeline.
  // Once everything is summarised or failed the query goes back to its
  // default 15s staleTime. A search is a lookup, not a live view: no poll.
  const POLL_INTERVAL_MS = 5_000
  const { data, isLoading, error, hasNextPage, fetchNextPage, isFetchingNextPage } =
    useInboxInfinite({
      state: VIEW_STATE[view],
      q: isFiltering ? q : undefined,
      refetchInterval: isFiltering
        ? false
        : (query) => {
            const pages = query.state.data?.pages
            if (!pages) return false
            return pages.some((page) =>
              page.items.some((it) => deriveProgress(it.episode).kind === 'processing'),
            )
              ? POLL_INTERVAL_MS
              : false
          },
    })

  const items = useMemo(() => data?.pages.flatMap((page) => page.items) ?? [], [data])

  if (error) {
    return (
      <div className="text-center py-12">
        <div className="bg-red-50 border border-red-200 rounded-lg p-6 max-w-md mx-auto">
          <h2 className="text-red-700 font-medium mb-2">Error loading inbox</h2>
          <p className="text-red-600 text-sm">{error.message}</p>
        </div>
      </div>
    )
  }

  // Phone budget: the controls share one row and the strips stay compact,
  // so the inbox list itself starts above the fold (tests/inbox-phone-fold).
  return (
    <div className="space-y-3 sm:space-y-6">
      {/* Top-level pages carry no visible title: the nav already says where
          you are. The heading stays for screen readers. */}
      <h1 className="sr-only">Inbox</h1>
      <div className="flex items-center gap-3">
        <SegmentedControl options={VIEWS} value={view} onChange={setView} ariaLabel="Inbox view" />
        <div className="ml-auto flex items-center gap-2 sm:gap-3">
          <div className="hidden sm:block">
            <SearchBox {...searchBoxProps} inputClassName="py-1.5 w-56" testId="inbox-search-input" />
          </div>
          {/* Phone: search hides behind an icon until it is wanted. Closing
              it clears the search, so a hidden filter never lingers. */}
          <button
            type="button"
            onClick={() => {
              if (showPhoneSearch) setSearchInput('')
              setPhoneSearchOpen(!showPhoneSearch)
            }}
            aria-expanded={showPhoneSearch}
            aria-controls="inbox-phone-search"
            aria-label={showPhoneSearch ? 'Close search' : 'Open search'}
            className={`sm:hidden h-10 w-10 p-2.5 rounded-lg transition-colors ${
              showPhoneSearch ? 'bg-gray-100 text-ink' : 'text-gray-600 hover:bg-gray-100'
            }`}
          >
            <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" className="w-full h-full" aria-hidden="true">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M21 21l-4.35-4.35M11 19a8 8 0 100-16 8 8 0 000 16z" />
            </svg>
          </button>
          <Button
            onClick={() => setIsImportModalOpen(true)}
            icon={<PlusIcon />}
            iconOnlyMobile
          >
            Import
          </Button>
        </div>
      </div>

      {showPhoneSearch && (
        <div className="sm:hidden" id="inbox-phone-search">
          <SearchBox {...searchBoxProps} inputClassName="py-2 w-full" autoFocus={phoneSearchOpen} />
        </div>
      )}

      {isFiltering && !isLoading && (
        <p className="text-sm text-gray-500" role="status">
          {items.length}
          {hasNextPage ? '+' : ''} matching
        </p>
      )}

      {/* The briefing, Continue listening and the arriving strip belong to
          the whole inbox, not to a search result or a state-filtered view. */}
      {!isFiltering && view === 'all' && <BriefingCard />}
      {!isFiltering && view === 'all' && <ContinueListening />}
      {!isFiltering && view === 'all' && <ArrivingSoon />}

      {isLoading ? (
        <ListGroup>
          {Array.from({ length: 4 }, (_, i) => i).map((i) => (
            <li key={i} className="animate-pulse h-20" />
          ))}
        </ListGroup>
      ) : items.length === 0 && isFiltering ? (
        <div className="text-center py-12 bg-white rounded-lg border border-gray-200">
          <h3 className="text-lg font-medium text-gray-900 mb-2">
            Nothing in your inbox matches “{q}”
          </h3>
          <p className="text-gray-500 mb-4">
            Search matches episode titles, podcast names and descriptions of episodes delivered to you.
          </p>
          <div className="flex items-center justify-center gap-6">
            <button
              type="button"
              onClick={() => setSearchInput('')}
              data-testid="inbox-search-clear"
              className="text-primary-600 hover:text-primary-800 text-sm font-medium"
            >
              Clear search
            </button>
            <Link
              to={`/search?q=${encodeURIComponent(q)}`}
              className="text-primary-600 hover:text-primary-800 text-sm font-medium"
            >
              Search everything →
            </Link>
          </div>
        </div>
      ) : items.length === 0 && view !== 'all' ? (
        <div className="text-center py-12 bg-white rounded-lg border border-gray-200" data-testid="inbox-view-empty">
          <h3 className="text-lg font-medium text-gray-900 mb-2">
            {view === 'unread' ? 'Nothing unread. Nice.' : 'Nothing saved yet'}
          </h3>
          {view === 'saved' && (
            <p className="text-gray-500">
              Save an episode from its page or the import dialog to find it here.
            </p>
          )}
        </div>
      ) : items.length === 0 ? (
        <div className="text-center py-12 bg-white rounded-lg border border-gray-200">
          <h3 className="text-lg font-medium text-gray-900 mb-2">No deliveries yet</h3>
          <p className="text-gray-500 mb-4">
            Follow a podcast to receive new episodes — or paste a link to import one.
          </p>
          <Button onClick={() => setIsImportModalOpen(true)} icon={<PlusIcon />}>
            Import episode
          </Button>
        </div>
      ) : (
        <>
          <ListGroup data-testid="inbox-list">
            {items.map((item) => (
              <InboxRow key={item.entry.id} item={item} />
            ))}
          </ListGroup>
          {hasNextPage && (
            <div className="text-center">
              <Button onClick={() => fetchNextPage()} disabled={isFetchingNextPage}>
                {isFetchingNextPage ? 'Loading…' : 'Load older'}
              </Button>
            </div>
          )}
        </>
      )}

      <ImportEpisodeModal
        isOpen={isImportModalOpen}
        onClose={() => setIsImportModalOpen(false)}
      />
    </div>
  )
}
