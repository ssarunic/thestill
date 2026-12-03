import { afterEach, describe, expect, it } from 'vitest'
import { consumePendingFollow, notNowPath, parseIntent, parseSignInFragment, rememberPendingFollow, followSlugFromNext, signInPath } from './signIn'

describe('sign-in links (spec #102)', () => {
  it('builds the one /login URL with a validated next and an intent in the fragment', () => {
    expect(signInPath('/podcasts/prof-g', 'follow')).toBe('/login#next=%2Fpodcasts%2Fprof-g&intent=follow')
    expect(signInPath('/entities/person/x?about=company:y')).toBe('/login#next=%2Fentities%2Fperson%2Fx%3Fabout%3Dcompany%3Ay')
    expect(signInPath('//evil.example')).toBe('/login')
  })

  it('reads only a valid next and intent back out of the fragment', () => {
    expect(parseSignInFragment('#next=%2Fpodcasts%2Fprof-g&intent=follow')).toEqual({ next: '/podcasts/prof-g', intent: 'follow' })
    expect(parseSignInFragment('next=%2Fpodcasts%2Fprof-g')).toEqual({ next: '/podcasts/prof-g', intent: null })
    expect(parseSignInFragment('#next=%2F%2Fevil.example&intent=delete-account')).toEqual({ next: null, intent: null })
    expect(parseSignInFragment('')).toEqual({ next: null, intent: null })
  })

  it('accepts only known intents', () => {
    expect(parseIntent('follow')).toBe('follow')
    expect(parseIntent('summary')).toBe('summary')
    expect(parseIntent('play')).toBe('play')
    expect(parseIntent('delete-account')).toBeNull()
    expect(parseIntent(null)).toBeNull()
  })

  it('recognises a show page as next', () => {
    expect(followSlugFromNext('/podcasts/prof-g')).toBe('prof-g')
    expect(followSlugFromNext('/podcasts/prof-g?x=1')).toBe('prof-g')
    // Spec #117 — an episode's Follow is for its show.
    expect(followSlugFromNext('/podcasts/prof-g/episodes/a')).toBe('prof-g')
    expect(followSlugFromNext('/podcasts/prof-g/episodes/a?view=transcript&t=90')).toBe('prof-g')
    expect(followSlugFromNext('/podcasts/prof-g/episodes')).toBeNull()
    expect(followSlugFromNext('/podcasts/prof-g/episodes/a/b')).toBeNull()
    expect(followSlugFromNext('/entities/person/x')).toBeNull()
    expect(followSlugFromNext(null)).toBeNull()
  })

  it('sends Not now back to public pages only', () => {
    expect(notNowPath('/podcasts/prof-g/episodes/a?t=12')).toBe('/podcasts/prof-g/episodes/a?t=12')
    expect(notNowPath('/entities/company/nvidia')).toBe('/entities/company/nvidia')
    expect(notNowPath('/how-this-is-made')).toBe('/how-this-is-made')
    expect(notNowPath('/who-said-what/ai/2026-12-04')).toBe('/who-said-what/ai/2026-12-04')
    expect(notNowPath('/inbox')).toBe('/')
    expect(notNowPath(null)).toBe('/')
  })
})

describe('pending follow (spec #102)', () => {
  afterEach(() => window.sessionStorage.clear())

  it('is consumed once, for the same show, while fresh', () => {
    rememberPendingFollow('prof-g', 1_000)
    expect(consumePendingFollow('prof-g', 2_000)).toBe(true)
    expect(consumePendingFollow('prof-g', 2_000)).toBe(false)
  })

  it('is cleared by a different show without following it', () => {
    rememberPendingFollow('prof-g', 1_000)
    expect(consumePendingFollow('all-in', 2_000)).toBe(false)
    expect(consumePendingFollow('prof-g', 2_000)).toBe(false)
  })

  it('expires after 15 minutes', () => {
    rememberPendingFollow('prof-g', 0)
    expect(consumePendingFollow('prof-g', 15 * 60_000 + 1)).toBe(false)
  })
})
