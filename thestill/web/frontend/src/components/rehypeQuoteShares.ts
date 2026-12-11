import type { Element, ElementContent, Root } from 'hast'
import type { QuoteShareItem } from '../api/types'
import { parseCitationId } from '../utils/citationHref'

// Spec #114 — a rehype plugin that marks the summary bullets a reader can
// share: the Best Quotes that are already public (spec #120), each with a
// short link. It appends an empty `span[data-quote-share]` carrying the
// share id to the end of the bullet's own line; SummaryViewer renders that
// span as the share button. A bullet whose quote did not pass the check has
// no share and is left exactly as it was.
//
// A bullet is matched by its citation link (`?cite=<id>`, unique in a
// summary), or, for the few bullets written without one, by holding the
// quote's words inside the quotes section. Words are compared as letters
// and digits only: the share carries the bullet's markdown as written
// (`*really*`, `\$100`), the tree its rendered text. Each share marks one
// bullet, the first in reading order, so a line repeated elsewhere in the
// summary gets no second button.

const NESTED_LIST_TAGS = new Set(['ul', 'ol'])
const HEADING_TAGS = new Set(['h1', 'h2', 'h3'])
// The section the server reads the quotes from (core/summary_quotes.py).
const QUOTES_HEADING_RE = /\bquotes?\b/i

function words(text: string): string {
  return ` ${text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim()} `
}

/** The bullet's own text and citation ids: a nested list is other bullets. */
function ownContent(node: Element, out: { text: string; cites: string[] }): void {
  for (const child of node.children) {
    if (child.type === 'text') {
      out.text += child.value
    } else if (child.type === 'element' && !NESTED_LIST_TAGS.has(child.tagName)) {
      if (child.tagName === 'a') {
        const href = child.properties?.href
        const cite = parseCitationId(typeof href === 'string' ? href : null)
        if (cite) out.cites.push(cite)
      }
      ownContent(child, out)
    }
  }
}

/** Where the marker goes: the end of the bullet's first line, which is its
 * leading paragraph in a loose list and the bullet itself in a tight one. */
function lineOf(item: Element): { parent: Element; at: number } {
  const first = item.children.find((child) => child.type === 'element')
  if (first && first.type === 'element' && first.tagName === 'p') {
    return { parent: first, at: first.children.length }
  }
  const nested = item.children.findIndex((child) => child.type === 'element' && NESTED_LIST_TAGS.has(child.tagName))
  return { parent: item, at: nested === -1 ? item.children.length : nested }
}

export function rehypeQuoteShares(shares: QuoteShareItem[]) {
  const byCite = new Map<string, QuoteShareItem>()
  const byWords: Array<{ words: string; share: QuoteShareItem }> = []
  for (const share of shares) {
    if (share.cite_id) {
      if (!byCite.has(share.cite_id)) byCite.set(share.cite_id, share)
    } else if (share.quote && words(share.quote).trim()) {
      byWords.push({ words: words(share.quote), share })
    }
  }
  const placed = new Set<string>()
  let inQuotes = false

  function visit(node: Root | Element): void {
    // Reading order: a bullet before the bullets nested under it.
    for (const child of [...node.children]) {
      if (child.type !== 'element') continue
      if (HEADING_TAGS.has(child.tagName)) {
        const heading = { text: '', cites: [] as string[] }
        ownContent(child, heading)
        inQuotes = QUOTES_HEADING_RE.test(heading.text)
        continue
      }
      if (child.tagName !== 'li') {
        visit(child)
        continue
      }
      const own = { text: '', cites: [] as string[] }
      ownContent(child, own)
      visit(child)
      let share = own.cites.map((cite) => byCite.get(cite)).find((found) => found && !placed.has(found.id))
      if (!share && inQuotes && byWords.length) {
        const text = words(own.text)
        share = byWords.find((entry) => !placed.has(entry.share.id) && text.includes(entry.words))?.share
      }
      if (!share) continue
      placed.add(share.id)
      const marker: ElementContent = {
        type: 'element',
        tagName: 'span',
        properties: { 'data-quote-share': share.id },
        children: [],
      }
      const { parent, at } = lineOf(child)
      parent.children.splice(at, 0, marker)
    }
  }

  return (tree: Root) => visit(tree)
}
