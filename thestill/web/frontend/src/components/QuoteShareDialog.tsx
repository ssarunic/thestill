import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import Button, { CloseIcon } from './Button'
import { useToast } from './Toast'
import { track } from '../analytics/client'
import type { QuoteShareItem } from '../api/types'
import { trapTabKey } from '../utils/focusTrap'

/**
 * Spec #114 — share a quote from the transcript or from the summary's Best
 * Quotes (`surface` says which, for the usage event). Shows the quote's card as
 * its link will preview, and copies the short link (or opens the phone's
 * share sheet). Only quotes that are already public reach here, so sharing
 * one makes nothing new public. Click outside or Escape closes, focus lands
 * on the main action.
 *
 * It is a modal over everything, wherever it is opened from:
 * - portaled to <body>, so the transient rung (z-[70]) is not trapped in the
 *   reader overlay's stacking context, under the mini player and video;
 * - Escape is taken on the document in the capture phase, so it closes this
 *   dialog and never the reader overlay behind it, wherever focus is;
 * - Tab stays inside, and focus goes back to the share button on close.
 */
interface QuoteShareDialogProps {
  share: QuoteShareItem | null
  onClose: () => void
  surface?: 'transcript' | 'summary'
}

export default function QuoteShareDialog({ share, onClose, surface = 'transcript' }: QuoteShareDialogProps) {
  if (!share || typeof document === 'undefined') return null
  return createPortal(<OpenQuoteShareDialog share={share} onClose={onClose} surface={surface} />, document.body)
}

function OpenQuoteShareDialog({
  share,
  onClose,
  surface,
}: {
  share: QuoteShareItem
  onClose: () => void
  surface: 'transcript' | 'summary'
}) {
  const { showToast } = useToast()
  const panelRef = useRef<HTMLDivElement>(null)
  const primaryRef = useRef<HTMLButtonElement>(null)
  const canShare = typeof navigator !== 'undefined' && !!navigator.share

  // Take focus on open and hand it back to the opener (the share button) on
  // close, so a keyboard user is not dropped at the top of the page.
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    primaryRef.current?.focus()
    return () => opener?.focus()
  }, [])

  // Capture phase on the document: before the reader overlay's own Escape
  // listener (spec #52), and whether or not focus is still in the dialog
  // (a click on the card or the text leaves it on the panel or the body).
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      e.preventDefault()
      e.stopPropagation()
      onClose()
    }
    document.addEventListener('keydown', onKey, { capture: true })
    return () => document.removeEventListener('keydown', onKey, { capture: true })
  }, [onClose])

  const url = `${window.location.origin}/q/${share.id}`
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(url)
      track('share', { kind: 'quote', surface }) // spec #95 usage event: the kind and where, never the URL
      showToast('Quote link copied', 'success')
      onClose()
    } catch {
      showToast('Failed to copy link', 'error')
    }
  }
  const shareNative = async () => {
    try {
      await navigator.share({ title: `${share.speaker}`, text: `“${share.text}”`, url })
      track('share', { kind: 'quote', surface })
      onClose()
    } catch (err) {
      if (err instanceof Error && err.name !== 'AbortError') showToast('Failed to share', 'error')
    }
  }

  return (
    <div
      className="fixed inset-0 z-[70] flex items-center justify-center p-4 bg-black/50"
      // Portaled, but React events still bubble up the component tree: a
      // click must not reach the transcript turn behind, nor a Tab the
      // reader overlay's own focus trap.
      onClick={(e) => {
        e.stopPropagation()
        onClose()
      }}
      onKeyDown={(e) => {
        trapTabKey(e, panelRef.current)
        // Stops the native event too (React listens on the portal's
        // container, <body>), so the app's window shortcuts (Space plays,
        // [ and ] seek, ⌘K opens search) do not act on the page behind.
        e.stopPropagation()
      }}
      role="presentation"
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="quote-share-title"
        // A click on the card or the text lands focus here, inside the trap.
        tabIndex={-1}
        className="bg-white rounded-xl shadow-xl max-w-lg w-full p-5 outline-none"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-3">
          <h2 id="quote-share-title" className="text-lg font-semibold text-gray-900">
            Share this quote
          </h2>
          <Button variant="ghost" size="sm" icon={<CloseIcon />} onClick={onClose} aria-label="Close" />
        </div>
        <img
          src={`/q/${share.id}.png`}
          alt={`“${share.text}” — ${share.speaker}`}
          width={1200}
          height={630}
          className="w-full h-auto rounded-lg border border-gray-200 bg-gray-100"
        />
        <p className="mt-3 text-sm text-gray-600">
          The link shows this card wherever you paste it, and opens the episode at this moment.
        </p>
        <div className="mt-4 flex justify-end gap-2">
          {canShare && (
            <Button variant="secondary" size="sm" onClick={shareNative}>
              Share…
            </Button>
          )}
          <Button ref={primaryRef} variant="primary" size="sm" onClick={copy}>
            Copy link
          </Button>
        </div>
      </div>
    </div>
  )
}
