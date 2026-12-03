// Spec #121 — one weekly Who said what edition: written by a person, every
// quote checked against the transcript before it was published. The server
// writes the same page for crawlers (``public_prerender.edition_fallback``).
import ReactMarkdown from 'react-markdown'
import { Link, useParams } from 'react-router-dom'
import remarkGfm from 'remark-gfm'
import { PublicNotFound, formatDate, type PublicEditionRef } from '../../api/public'
import { QuoteCard, Skeleton } from '../../components/public/ui'
import { usePublicEdition, usePublicEditions } from '../../hooks/usePublicApi'
import NotFound, { ModuleError } from './NotFound'

// The same rule as the server's ``_safe_href``: same-site paths stay in
// the app, http(s) links open as plain links, anything else (``//host``,
// ``mailto:``, a scrubbed ``javascript:``) is text. No images.
const markdownComponents = {
  a: ({ href, children }: { href?: string; children?: React.ReactNode }) => {
    if (href && href.startsWith('/') && !href.startsWith('//') && !href.startsWith('/\\')) {
      return (
        <Link to={href} className="ts-link">
          {children}
        </Link>
      )
    }
    if (href && /^https?:\/\//i.test(href)) {
      return (
        <a href={href} className="ts-link" rel="noopener noreferrer">
          {children}
        </a>
      )
    }
    return <>{children}</>
  },
  img: () => null,
}

export function EditionList({ editions }: { editions: PublicEditionRef[] }) {
  return (
    <ul className="ts-edition-list" style={{ listStyle: 'none', padding: 0, margin: 0 }}>
      {editions.map((item) => (
        <li key={item.path} className="ts-eprow">
          <Link to={item.path} className="ts-eprow-title">
            {item.title}
          </Link>{' '}
          <span className="ts-meta">{formatDate(item.date)}</span>
          <p className="ts-muted" style={{ margin: '4px 0 0' }}>
            {item.standfirst}
          </p>
        </li>
      ))}
    </ul>
  )
}

export default function Edition() {
  const { series = '', date = '' } = useParams()
  const { data, isLoading, isError, error, refetch } = usePublicEdition(series, date)
  if (error instanceof PublicNotFound) return <NotFound />
  if (isLoading) {
    return (
      <div className="ts-container" style={{ paddingTop: 40 }}>
        <Skeleton width="100%" height={320} />
      </div>
    )
  }
  if (isError || !data) return <ModuleError onRetry={() => void refetch()} />
  return (
    <article className="ts-container">
      <section className="ts-hero" style={{ flexDirection: 'column', gap: 10 }}>
        <span className="ts-eyebrow">
          Edition of <time dateTime={data.date}>{formatDate(data.date)}</time>
        </span>
        <h1 className="ts-page-title">{data.title}</h1>
        <p className="ts-standfirst">{data.standfirst}</p>
      </section>
      <div className="ts-stack ts-edition" style={{ maxWidth: 'var(--main-column)', paddingTop: 24 }}>
        {data.blocks.map((block, index) =>
          block.kind === 'markdown' ? (
            <div key={index} className="ts-summary">
              <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
                {block.text}
              </ReactMarkdown>
            </div>
          ) : (
            <QuoteCard key={index} quote={block.quote} showDate={false} play />
          ),
        )}
        {data.more.length > 0 && (
          <section className="ts-section" aria-labelledby="more-editions">
            <div className="ts-section-head">
              <h2 className="ts-h2" id="more-editions">
                More editions
              </h2>
            </div>
            <EditionList editions={data.more} />
          </section>
        )}
      </div>
    </article>
  )
}

/** ``/who-said-what`` and ``/who-said-what/:series``: the editions, newest first. */
export function EditionIndex() {
  const { series = null } = useParams()
  const { data, isLoading, isError, error, refetch } = usePublicEditions(series)
  if (error instanceof PublicNotFound) return <NotFound />
  return (
    <article className="ts-container">
      <section className="ts-hero" style={{ flexDirection: 'column', gap: 10 }}>
        <h1 className="ts-page-title">{data?.title ?? 'Who said what'}</h1>
        <p className="ts-standfirst">
          Each week, what was said on the podcasts, written by a person. Every quote is attributed, timed and checked
          against the transcript.
        </p>
      </section>
      <div style={{ maxWidth: 'var(--main-column)', paddingTop: 24 }}>
        {isLoading ? (
          <Skeleton width="100%" height={200} />
        ) : isError || !data ? (
          <ModuleError onRetry={() => void refetch()} />
        ) : data.editions.length ? (
          <EditionList editions={data.editions} />
        ) : (
          <p>No editions yet.</p>
        )}
      </div>
    </article>
  )
}
