import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { QuoteShareItem } from '../api/types'
import SummaryViewer from './SummaryViewer'
import { ToastProvider } from './Toast'

const track = vi.hoisted(() => vi.fn())
vi.mock('../analytics/client', () => ({ track }))
vi.mock('../hooks/useApi', () => ({
  useEntitySummary: vi.fn(() => ({ data: undefined })),
}))

const SUMMARY = [
  '## 1. The Gist',
  '',
  'Spreadsheets changed banking [26:45](?t=1605&cite=c7).',
  '',
  '## 2. Best Quotes',
  '',
  '* "Before spreadsheets, junior bankers worked really long hours." - Benedict Evans [26:45](?t=1605&cite=c8)',
  '* "A line the checker could not find in the transcript." - Steven Sinofsky [30:00](?t=1800&cite=c9)',
  '* "The best teams *change* their minds fast." - Steven Sinofsky [31:00]',
  '',
  '## 3. Takeaways',
  '',
  '* Excel did not shorten the week [40:00](?t=2400&cite=c10).',
  '* Sinofsky again: "The best teams change their minds fast."',
].join('\n')

const shares: QuoteShareItem[] = [
  {
    id: 'zzqqpujwzg',
    segment_id: 12,
    text: 'Before spreadsheets, junior bankers worked really long hours.',
    start_seconds: 1601,
    speaker: 'Benedict Evans',
    cite_id: 'c8',
    quote: 'Before spreadsheets, junior bankers worked really long hours.',
  },
  // Its bullet has no citation link: found by the words the summary wrote.
  {
    id: 'bbbbbbbbbb',
    segment_id: 15,
    text: 'The best teams change their minds fast.',
    start_seconds: 1860,
    speaker: 'Steven Sinofsky',
    cite_id: null,
    // As the summary's markdown wrote it; the page shows it rendered.
    quote: 'The best teams *change* their minds fast.',
  },
]

function renderSummary(quoteShares?: QuoteShareItem[]) {
  return render(
    <ToastProvider>
      <SummaryViewer content={SUMMARY} available citations={[]} quoteShares={quoteShares} />
    </ToastProvider>,
  )
}

describe('sharing a Best Quote from the summary (spec #114)', () => {
  const writeText = vi.fn(async () => {})
  afterEach(() => {
    writeText.mockClear()
    track.mockClear()
  })

  it('puts a share button on each bullet that is a public quote, and on no other', () => {
    renderSummary(shares)
    const buttons = screen.getAllByRole('button', { name: /Share this quote from/ })
    expect(buttons).toHaveLength(2)
    const evans = screen.getByTestId('summary-quote-share-zzqqpujwzg')
    expect(evans.closest('li')).toHaveTextContent('Before spreadsheets')
    // Found by its words, and only in the quotes section: the takeaway that
    // repeats the line gets no button.
    expect(screen.getByTestId('summary-quote-share-bbbbbbbbbb').closest('li')).toHaveTextContent('Steven Sinofsky [31:00]')
  })

  it('keeps the dialog out of the prose block, whose rules would restyle it', () => {
    renderSummary(shares)
    fireEvent.click(screen.getByRole('button', { name: 'Share this quote from Benedict Evans' }))
    expect(screen.getByRole('dialog', { name: 'Share this quote' }).closest('.prose')).toBeNull()
  })

  it('renders the summary as before without shares', () => {
    renderSummary(undefined)
    expect(screen.queryByRole('button', { name: /Share this quote/ })).toBeNull()
    renderSummary([])
    expect(screen.queryByRole('button', { name: /Share this quote/ })).toBeNull()
  })

  it('opens the card and copies the short link', async () => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    renderSummary(shares)
    fireEvent.click(screen.getByRole('button', { name: 'Share this quote from Benedict Evans' }))

    const dialog = screen.getByRole('dialog', { name: 'Share this quote' })
    expect(dialog.querySelector('img')).toHaveAttribute('src', '/q/zzqqpujwzg.png')
    fireEvent.click(screen.getByRole('button', { name: 'Copy link' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/q/zzqqpujwzg`))
    expect(track).toHaveBeenCalledWith('share', { kind: 'quote', surface: 'summary' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })
})
