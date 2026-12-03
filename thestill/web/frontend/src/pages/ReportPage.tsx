// Spec #121 A3 — Report a mistake in a public quote. Every quote card links
// here (through sign-in for signed-out readers); the quote travels in the
// URL (``utils/reportQuote``). Outside the app layout, in the public site's
// look, like the edition pages.
import { useState, type FormEvent } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { reportQuote } from '../api/client'
import { Button } from '../components/public/ui'
import { formatTimestamp } from '../api/public'
import { REPORT_CATEGORIES, parseReportParams, type ReportCategory } from '../utils/reportQuote'
import '../styles/public.css'

export default function ReportPage() {
  const location = useLocation()
  const request = parseReportParams(location.search)
  const [category, setCategory] = useState<ReportCategory | null>(null)
  const [comment, setComment] = useState('')
  const [state, setState] = useState<'idle' | 'sending' | 'sent' | 'error'>('idle')
  const [error, setError] = useState<string | null>(null)

  const episode = request ? `/podcasts/${request.podcastSlug}/episodes/${request.episodeSlug}` : '/'
  // The same moment link quote cards use (``quoteUrl``); ``?t=`` is legacy (#448).
  const back = request ? `${episode}#t=${request.startSeconds}` : '/'

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (!request) return
    if (!category) {
      setError('Choose what is wrong.')
      return
    }
    setState('sending')
    setError(null)
    try {
      await reportQuote({
        category,
        podcast_slug: request.podcastSlug,
        episode_slug: request.episodeSlug,
        start_seconds: request.startSeconds,
        text: request.words,
        surface: request.surface,
        speaker_name: request.speakerName,
        share_id: request.shareId,
        comment: comment.trim() || null,
      })
      setState('sent')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Something went wrong.')
      setState('error')
    }
  }

  return (
    <div className="public-theme" style={{ minHeight: '100vh' }}>
      <div className="ts-container" style={{ paddingTop: 24, maxWidth: 640 }}>
        <Link to="/" className="ts-wordmark">
          thestill
        </Link>
        <h1 className="ts-page-title" style={{ marginTop: 32 }}>
          Report a mistake
        </h1>
        {!request ? (
          <p>This link does not name a quote. Use Report on the quote itself.</p>
        ) : state === 'sent' ? (
          <section aria-live="polite">
            <p className="ts-standfirst">Thank you. Every report is read, and a wrong quote is fixed or withdrawn wherever it appears.</p>
            <p>
              <Link to={back} className="ts-link">
                Back to the episode →
              </Link>
            </p>
          </section>
        ) : (
          <form onSubmit={submit}>
            <figure className="ts-quote ts-quote-stream" style={{ margin: '24px 0' }}>
              <blockquote className="ts-quote-text">{`“${request.words}”`}</blockquote>
              <figcaption className="ts-quote-meta">
                {request.speakerName ?? 'Unnamed speaker'}
                <span className="ts-sep" aria-hidden="true">
                  ·
                </span>
                <Link to={back}>at {formatTimestamp(request.startSeconds)}</Link>
              </figcaption>
            </figure>
            <fieldset style={{ border: 0, padding: 0, margin: '0 0 16px' }}>
              <legend className="ts-h2" style={{ marginBottom: 12 }}>
                What is wrong?
              </legend>
              {REPORT_CATEGORIES.map((option) => (
                <label key={option.value} style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '6px 0' }}>
                  <input
                    type="radio"
                    name="category"
                    value={option.value}
                    checked={category === option.value}
                    onChange={() => setCategory(option.value)}
                  />
                  {option.label}
                </label>
              ))}
            </fieldset>
            <label style={{ display: 'block', marginBottom: 16 }}>
              <span className="ts-meta" style={{ display: 'block', marginBottom: 6 }}>
                Anything to add? (optional)
              </span>
              <textarea
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                maxLength={2000}
                rows={4}
                style={{ width: '100%', font: 'inherit', padding: 8, borderRadius: 8, border: '1px solid var(--outline-variant)' }}
              />
            </label>
            {error && (
              <p className="ts-error-line" role="alert">
                {error}
              </p>
            )}
            <Button type="submit">{state === 'sending' ? 'Sending…' : 'Send report'}</Button>
          </form>
        )}
      </div>
    </div>
  )
}
