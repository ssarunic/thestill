import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { AnnotatedSegment, AnnotatedTranscriptDump, QuoteShareItem, SegmentKind } from '../api/types'
import { PlayerProvider } from '../contexts/PlayerContext'
import SegmentedTranscriptViewer from './SegmentedTranscriptViewer'
import { ToastProvider } from './Toast'

const track = vi.hoisted(() => vi.fn())
vi.mock('../analytics/client', () => ({ track }))

function seg(id: number, speaker: string, text: string, kind: SegmentKind = 'content'): AnnotatedSegment {
  return {
    id,
    start: id * 10,
    end: id * 10 + 10,
    speaker,
    text,
    kind,
    sponsor: null,
    source_segment_ids: [id],
    source_word_span: null,
    user_segment_id: null,
    metadata: {},
  }
}

const transcript: AnnotatedTranscriptDump = {
  episode_id: 'ep1',
  segments: [
    seg(1, 'Alice', 'Opening chat. The best teams change their minds fast when the evidence changes. Then more talk.'),
    seg(2, 'Bob', 'Something else entirely, with no public quote in it.'),
    seg(3, 'Alice', 'This turn was edited since the quote was cut.'),
  ],
  playback_time_offset_seconds: 0,
  algorithm_version: 'v1',
  transcript_source_duration_s: null,
  cleaning: null,
}

const shares: QuoteShareItem[] = [
  {
    id: 'k7m2xq3dpa',
    segment_id: 1,
    text: 'The best teams change their minds  fast when the evidence changes.',
    start_seconds: 10,
    speaker: 'Alice',
  },
  // Its turn no longer holds these words: no icon rather than a wrong one.
  { id: 'aaaaaaaaaa', segment_id: 3, text: 'Words that are not in that turn any more.', start_seconds: 30, speaker: 'Alice' },
]

function renderViewer(quoteShares?: QuoteShareItem[]) {
  return render(
    <ToastProvider>
      <PlayerProvider>
        <SegmentedTranscriptViewer transcript={transcript} quoteShares={quoteShares} />
      </PlayerProvider>
    </ToastProvider>,
  )
}

describe('sharing a quote from the transcript (spec #114, Rule A)', () => {
  const writeText = vi.fn(async () => {})
  afterEach(() => {
    writeText.mockClear()
    track.mockClear()
  })

  it('puts a share icon only on a turn that holds a public quote', () => {
    renderViewer(shares)
    expect(screen.getByTestId('quote-share-1')).toBeInTheDocument()
    expect(screen.queryByTestId('quote-share-2')).toBeNull()
    expect(screen.queryByTestId('quote-share-3')).toBeNull()
  })

  it('finds a card whose words were trimmed and capitalised from the turn', () => {
    renderViewer([
      // The turn says "...changes. Then more talk."; the card dropped nothing
      // but starts with a capital the transcript has lower case elsewhere.
      { id: 'cccccccccc', segment_id: 2, text: 'Something else entirely, with no public quote in it.', start_seconds: 20, speaker: 'Bob' },
      { id: 'dddddddddd', segment_id: 1, text: 'THE BEST TEAMS change their minds fast when the evidence changes.', start_seconds: 10, speaker: 'Alice' },
    ])
    expect(screen.getByTestId('quote-share-1')).toBeInTheDocument()
    expect(screen.getByTestId('quote-share-2')).toBeInTheDocument()
  })

  it('offers nothing without shares (single-user installs, private shows)', () => {
    renderViewer([])
    expect(screen.queryByRole('button', { name: /Share a quote/ })).toBeNull()
    renderViewer(undefined)
    expect(screen.queryByRole('button', { name: /Share a quote/ })).toBeNull()
  })

  it('opens the card and copies the short link', async () => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    renderViewer(shares)
    fireEvent.click(screen.getByRole('button', { name: 'Share a quote from Alice' }))

    const dialog = screen.getByRole('dialog', { name: 'Share this quote' })
    expect(dialog.querySelector('img')).toHaveAttribute('src', '/q/k7m2xq3dpa.png')
    fireEvent.click(screen.getByRole('button', { name: 'Copy link' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/q/k7m2xq3dpa`))
    expect(track).toHaveBeenCalledWith('share', { kind: 'quote', surface: 'transcript' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(await screen.findByText('Quote link copied')).toBeInTheDocument()
  })

  it('closes on Escape without sharing, and the Escape goes no further', () => {
    // The reader overlay (spec #52) closes on any Escape left unhandled.
    const overlayEscape = vi.fn((e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) overlayClosed()
    })
    const overlayClosed = vi.fn()
    document.addEventListener('keydown', overlayEscape)
    try {
      renderViewer(shares)
      fireEvent.click(screen.getByRole('button', { name: 'Share a quote from Alice' }))
      fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(overlayClosed).not.toHaveBeenCalled()
      expect(track).not.toHaveBeenCalled()
    } finally {
      document.removeEventListener('keydown', overlayEscape)
    }
  })

  it('closes on Escape wherever focus is, and never the reader behind it', () => {
    // A click on the card leaves focus on the body: the Escape then starts
    // there, not inside the dialog.
    const overlayClosed = vi.fn()
    const overlayEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) overlayClosed()
    }
    document.addEventListener('keydown', overlayEscape)
    try {
      renderViewer(shares)
      fireEvent.click(screen.getByRole('button', { name: 'Share a quote from Alice' }))
      ;(document.activeElement as HTMLElement | null)?.blur()
      fireEvent.keyDown(document.body, { key: 'Escape' })
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(overlayClosed).not.toHaveBeenCalled()
    } finally {
      document.removeEventListener('keydown', overlayEscape)
    }
  })

  it('is a modal over the page: outside the reader, Tab stays inside, focus goes back to the icon', () => {
    const { container } = renderViewer(shares)
    const icon = screen.getByRole('button', { name: 'Share a quote from Alice' })
    icon.focus()
    fireEvent.click(icon)

    const dialog = screen.getByRole('dialog', { name: 'Share this quote' })
    // On the body, not inside the reader overlay's stacking context.
    expect(container.contains(dialog)).toBe(false)
    const copy = screen.getByRole('button', { name: 'Copy link' })
    const close = screen.getByRole('button', { name: 'Close' })
    expect(copy).toHaveFocus()

    // Tab from the last control wraps to the first; Shift+Tab goes back.
    fireEvent.keyDown(copy, { key: 'Tab' })
    expect(close).toHaveFocus()
    fireEvent.keyDown(close, { key: 'Tab', shiftKey: true })
    expect(copy).toHaveFocus()

    fireEvent.click(close)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(icon).toHaveFocus()
  })

  it('keeps a click or a key in the dialog away from the page behind it', () => {
    // The dialog is portaled, but React events still bubble up the component
    // tree (here: to whatever wraps the viewer, as the reader overlay does),
    // and native keys bubble on to the window, where the app's shortcuts
    // listen (Space plays, [ and ] seek).
    const ancestorClick = vi.fn()
    const ancestorKey = vi.fn()
    const windowKey = vi.fn()
    window.addEventListener('keydown', windowKey)
    try {
      render(
        <div onClick={ancestorClick} onKeyDown={ancestorKey}>
          <ToastProvider>
            <PlayerProvider>
              <SegmentedTranscriptViewer transcript={transcript} quoteShares={shares} />
            </PlayerProvider>
          </ToastProvider>
        </div>,
      )
      fireEvent.click(screen.getByRole('button', { name: 'Share a quote from Alice' }))
      ancestorClick.mockClear()
      const dialog = screen.getByRole('dialog', { name: 'Share this quote' })
      fireEvent.click(dialog.querySelector('img')!)
      fireEvent.keyDown(dialog, { key: ' ' })
      fireEvent.keyDown(screen.getByRole('button', { name: 'Copy link' }), { key: ']' })
      expect(screen.getByRole('dialog')).toBeInTheDocument()
      expect(ancestorClick).not.toHaveBeenCalled()
      expect(ancestorKey).not.toHaveBeenCalled()
      expect(windowKey).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener('keydown', windowKey)
    }
  })
})
