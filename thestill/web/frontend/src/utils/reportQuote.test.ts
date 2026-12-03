import { describe, expect, it } from 'vitest'
import { safeNextPath } from './safeNext'
import { signInPath, parseSignInFragment } from './signIn'
import { parseReportParams, reportPath, reportSurface } from './reportQuote'

const quote = {
  text: 'I think Nvidia has built the deepest moat in enterprise computing.',
  start_seconds: 120,
  share_id: 'abc123',
  speaker: { name: 'Scott Galloway' },
  episode: { slug: 'summarised' },
  podcast: { slug: 'public-show' },
}

describe('reportQuote (spec #121 A3)', () => {
  it('round-trips a quote through the /report URL', () => {
    const path = reportPath(quote, 'edition')
    expect(path.startsWith('/report?p=public-show&e=summarised&t=120&s=edition&q=abc123')).toBe(true)
    expect(parseReportParams(path.split('?')[1])).toEqual({
      podcastSlug: 'public-show',
      episodeSlug: 'summarised',
      startSeconds: 120,
      surface: 'edition',
      shareId: 'abc123',
      speakerName: 'Scott Galloway',
      words: quote.text,
    })
  })

  it('cuts long words so the sign-in return path survives', () => {
    const long = { ...quote, text: 'déjà vu "quoted" & more '.repeat(60), speaker: { name: 'A'.repeat(200) } }
    const path = reportPath(long, 'episode')
    expect(safeNextPath(path)).toBe(path)
    const { next, intent } = parseSignInFragment(signInPath(path, 'report').split('#')[1])
    expect(intent).toBe('report')
    const parsed = parseReportParams(next!.split('?')[1])!
    expect(parsed.words.length).toBeLessThanOrEqual(160)
    expect(parsed.words.endsWith('…')).toBe(true)
  })

  it('fits a non-Latin quote, whose encoding is several times its length', () => {
    const path = reportPath({ ...quote, text: '人工智能正在改变我们的工作方式和生活方式。'.repeat(10) }, 'episode')
    expect(path.length).toBeLessThanOrEqual(480)
    expect(safeNextPath(path)).toBe(path)
    expect(parseReportParams(path.split('?')[1])!.words.startsWith('人工智能')).toBe(true)
  })

  it('drops the speaker name when long slugs and a long non-Latin name still overflow', () => {
    const path = reportPath(
      {
        ...quote,
        text: '人工智能正在改变我们的工作方式。'.repeat(10),
        share_id: 'a'.repeat(20),
        speaker: { name: '张'.repeat(28) },
        podcast: { slug: 'p'.repeat(90) },
        episode: { slug: 'e'.repeat(90) },
      },
      'episode',
    )
    expect(path.length).toBeLessThanOrEqual(480)
    expect(safeNextPath(path)).toBe(path)
    const parsed = parseReportParams(path.split('?')[1])!
    expect(parsed.speakerName).toBeNull()
    expect(parsed.words.startsWith('人工')).toBe(true)
  })

  it('refuses a URL that names no quote', () => {
    expect(parseReportParams('p=show&e=ep&t=-1&w=x')).toBeNull()
    expect(parseReportParams('p=Show!&e=ep&t=1&w=x')).toBeNull()
    expect(parseReportParams('p=show&e=ep&t=1')).toBeNull()
    expect(parseReportParams('p=show&e=ep&t=1&w=x&s=bogus')!.surface).toBe('episode')
  })

  it('names the page a quote was seen on', () => {
    expect(reportSurface('/')).toBe('landing')
    expect(reportSurface('/who-said-what/ai/2026-12-04')).toBe('edition')
    expect(reportSurface('/entities/person/scott-galloway')).toBe('person')
    expect(reportSurface('/entities/company/nvidia')).toBe('entity')
    expect(reportSurface('/podcasts/x/episodes/y')).toBe('episode')
  })
})
