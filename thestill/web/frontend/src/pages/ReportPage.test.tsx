import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import ReportPage from './ReportPage'

const URL = '/report?p=prof-g&e=portfolio&t=238&s=episode&q=abc123&n=Scott+Galloway&w=The+economy+is+an+iceberg.'

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <ReportPage />
    </MemoryRouter>,
  )
}

describe('ReportPage (spec #121 A3)', () => {
  afterEach(() => vi.restoreAllMocks())

  it('shows the quote and sends the chosen reason', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(new Response(JSON.stringify({ status: 'ok', id: 'r1', duplicate: false }), { status: 200 }))
    renderAt(URL)
    expect(screen.getByText('“The economy is an iceberg.”')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
    expect(screen.getByRole('alert')).toHaveTextContent('Choose what is wrong.')
    expect(fetchMock).not.toHaveBeenCalled()

    fireEvent.click(screen.getByLabelText('Someone else said this'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'It was the host.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
    await waitFor(() => expect(screen.getByText(/Every report is read/)).toBeInTheDocument())
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/reports')
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({
      category: 'wrong_speaker',
      podcast_slug: 'prof-g',
      episode_slug: 'portfolio',
      start_seconds: 238,
      text: 'The economy is an iceberg.',
      surface: 'episode',
      speaker_name: 'Scott Galloway',
      share_id: 'abc123',
      comment: 'It was the host.',
    })
    expect(screen.getByRole('link', { name: /Back to the episode/ })).toHaveAttribute(
      'href',
      '/podcasts/prof-g/episodes/portfolio#t=238',
    )
  })

  it("shows the server's refusal", async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ status: 'error', error: "You've sent 20 reports today." }), { status: 429 }),
    )
    renderAt(URL)
    fireEvent.click(screen.getByLabelText('Something else'))
    fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent("You've sent 20 reports today."))
  })

  it('says so when the link names no quote', () => {
    renderAt('/report?p=x')
    expect(screen.getByText(/does not name a quote/)).toBeInTheDocument()
  })
})
