import { expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { PageErrorBoundary } from './PageErrorBoundary.jsx'

it('replaces a crashed page and recovers on retry', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {})
  let broken = true
  const Page = () => {
    if (broken) throw new Error('boom')
    return <p>Fine again</p>
  }
  render(
    <PageErrorBoundary>
      <Page />
    </PageErrorBoundary>,
  )
  expect(screen.getByText('This page could not be shown')).toBeInTheDocument()

  broken = false
  await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(screen.getByText('Fine again')).toBeInTheDocument()
})
