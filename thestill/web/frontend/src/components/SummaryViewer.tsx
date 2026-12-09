import { useMemo } from 'react'
import ReactMarkdown from 'react-markdown'
import type { Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { PluggableList } from 'unified'
import type { EpisodeEntity, SummaryCitation } from '../api/types'
import { parseCitationId } from '../utils/citationHref'
import { escapeListItemLeadingNumbers } from '../utils/summaryMarkdown'
import { useIsSmUp } from '../hooks/useMediaQuery'
import { buildEntityTermIndex } from './episode-entities/entityTerms'
import { rehypeEntityMentions } from './episode-entities/rehypeEntityMentions'
import SummaryEntityMention from './episode-entities/SummaryEntityMention'

interface SummaryViewerProps {
  content: string
  isLoading?: boolean
  available?: boolean
  episodeState?: string
  citations?: SummaryCitation[] | null
  onCite?: (citation: SummaryCitation) => void
  // Spec #82 — this episode's resolved entities (already filtered by the
  // reader's type filter). Names in the summary that match one become
  // entity peeks. Absent or empty: the markdown renders as before.
  entities?: EpisodeEntity[]
  episodeId?: string | null
  // ▶ inside a summary peek: plain playback seek, no tab change.
  onSeek?: (seconds: number) => void
  // "Show in transcript" inside a summary peek: tab switch + scroll, no seek.
  onShowInTranscript?: (segmentId: number) => void
}

function stringProperty(value: unknown): string | undefined {
  return typeof value === 'string' ? value : undefined
}

// Get status message based on episode state
function getSummaryStatus(state?: string): { title: string; description: string; icon: 'pending' | 'progress' } {
  switch (state) {
    case 'discovered':
      return {
        title: 'Summarization pending',
        description: 'This episode is queued for processing.',
        icon: 'pending',
      }
    case 'downloaded':
      return {
        title: 'Summarization pending',
        description: 'Audio downloaded. Waiting to be transcribed first.',
        icon: 'pending',
      }
    case 'downsampled':
      return {
        title: 'Summarization pending',
        description: 'Audio is being transcribed. Summarization will follow.',
        icon: 'pending',
      }
    case 'transcribed':
      return {
        title: 'Summarization pending',
        description: 'Transcript is being cleaned. Summarization will follow.',
        icon: 'pending',
      }
    case 'cleaned':
      return {
        title: 'Summarization in progress',
        description: 'Episode is being summarized. This may take a minute.',
        icon: 'progress',
      }
    default:
      return {
        title: 'Summary not yet available',
        description: 'This episode hasn\'t been summarized yet.',
        icon: 'pending',
      }
  }
}

export default function SummaryViewer({
  content,
  isLoading,
  available,
  episodeState,
  citations,
  onCite,
  entities,
  episodeId = null,
  onSeek,
  onShowInTranscript,
}: SummaryViewerProps) {
  const citationById = useMemo(() => {
    const out = new Map<string, SummaryCitation>()
    for (const citation of citations ?? []) {
      out.set(citation.id, citation)
    }
    return out
  }, [citations])

  const markdown = useMemo(() => escapeListItemLeadingNumbers(content), [content])

  // Spec #82 — one term index per entity list; the plugin is registered
  // only when there is something to match, so an episode without
  // entities renders exactly as before.
  const entityById = useMemo(() => {
    const out = new Map<string, EpisodeEntity>()
    for (const e of entities ?? []) out.set(e.entity.id, e)
    return out
  }, [entities])
  const rehypePlugins = useMemo<PluggableList>(() => {
    if (!entities?.length) return []
    const index = buildEntityTermIndex(entities)
    return index.terms.length ? [[rehypeEntityMentions, index]] : []
  }, [entities])
  // Desktop hover card vs phone sheet — resolved once here, not per name.
  const isSmUp = useIsSmUp()

  const markdownComponents = useMemo<Components>(() => ({
    span({ node, children }) {
      const entityId = stringProperty(node?.properties['data-entity-id'])
      if (!entityId) return <span>{children}</span>
      return (
        <SummaryEntityMention
          entityId={entityId}
          term={stringProperty(node?.properties['data-term']) ?? ''}
          citeId={stringProperty(node?.properties['data-cite-id'])}
          entityById={entityById}
          citationById={citationById}
          episodeId={episodeId}
          isSmUp={isSmUp}
          onSeek={onSeek}
          onShowInTranscript={onShowInTranscript}
        >
          {children}
        </SummaryEntityMention>
      )
    },
    a({ href, children }) {
      const citationId = parseCitationId(href)
      if (citationId) {
        const citation = citationById.get(citationId)
        if (!citation || !onCite) return <>{children}</>
        return (
          <button
            type="button"
            onClick={() => onCite(citation)}
            title={`Play from ${citation.raw_label}`}
            aria-label={`Play summary citation at ${citation.raw_label}`}
            className="not-prose inline items-baseline rounded font-mono text-[0.82em] text-primary-600 align-baseline hover:text-primary-800 hover:underline decoration-primary-300 underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 focus-visible:rounded-sm"
          >
            <span aria-hidden="true" className="text-primary-300">[</span>
            {children}
            <span aria-hidden="true" className="text-primary-300">]</span>
          </button>
        )
      }

      const external = typeof href === 'string' && /^https?:\/\//i.test(href)
      return (
        <a
          href={href}
          target={external ? '_blank' : undefined}
          rel={external ? 'noreferrer' : undefined}
        >
          {children}
        </a>
      )
    },
  }), [citationById, onCite, entityById, episodeId, isSmUp, onSeek, onShowInTranscript])

  if (isLoading) {
    return (
      <div className="space-y-6 min-h-[300px]">
        {Array.from({ length: 4 }, (_, i) => i).map((i) => (
          <div key={i} className="animate-pulse">
            <div className="h-5 bg-gray-200 rounded w-1/3 mb-3" />
            <div className="space-y-2">
              <div className="h-4 bg-gray-200 rounded w-full" />
              <div className="h-4 bg-gray-200 rounded w-5/6" />
              <div className="h-4 bg-gray-200 rounded w-4/6" />
            </div>
          </div>
        ))}
      </div>
    )
  }

  if (!available) {
    const status = getSummaryStatus(episodeState)
    return (
      <div className="text-center py-12 min-h-[300px]">
        {status.icon === 'progress' ? (
          <div className="w-16 h-16 mx-auto mb-4 flex items-center justify-center">
            <div className="animate-spin rounded-full h-12 w-12 border-4 border-primary-200 border-t-primary-600"></div>
          </div>
        ) : (
          <svg className="w-16 h-16 mx-auto text-gray-300 mb-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
          </svg>
        )}
        <p className="text-gray-600 font-medium">{status.title}</p>
        <p className="text-sm text-gray-400 mt-1">{status.description}</p>
      </div>
    )
  }

  return (
    <div className="prose prose-gray max-w-none prose-headings:text-primary-900 prose-h1:text-xl prose-h2:text-lg prose-h2:mt-6 prose-h2:mb-3 prose-h3:text-base prose-h3:mt-5 prose-h3:mb-2 prose-h4:text-base prose-h4:mt-4 prose-h4:mb-2 prose-blockquote:border-l-secondary-400 prose-blockquote:bg-secondary-50 prose-blockquote:py-3 prose-blockquote:px-4 prose-blockquote:not-italic prose-blockquote:text-gray-700 prose-li:marker:text-gray-400">
      <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={rehypePlugins} components={markdownComponents}>
        {markdown}
      </ReactMarkdown>
    </div>
  )
}
