import { describe, it, expect, vi } from 'vitest'
import { useState } from 'react'
import { render, screen, waitFor } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { Dialog } from './Dialog.jsx'

// `onClose` is a new function on every render, as most callers pass it.
function Harness({ onClose }) {
  const [value, setValue] = useState('')
  return (
    <>
      <button type="button">Outside</button>
      <Dialog open onClose={() => onClose()} title="Add member">
        <input aria-label="User ID" value={value} onChange={(e) => setValue(e.target.value)} />
        <button type="button">Save</button>
      </Dialog>
    </>
  )
}

async function renderDialog(onClose = vi.fn()) {
  const user = userEvent.setup()
  render(<Harness onClose={onClose} />)
  await waitFor(() => expect(screen.getByRole('dialog')).toHaveFocus())
  return user
}

describe('Dialog', () => {
  it('keeps focus while typing when onClose changes on every render', async () => {
    const user = await renderDialog()
    const input = screen.getByLabelText('User ID')

    await user.type(input, 'abcdef')

    expect(input).toHaveValue('abcdef')
    expect(input).toHaveFocus()
  })

  it('keeps Tab and Shift+Tab inside the dialog', async () => {
    const user = await renderDialog()
    const close = screen.getByRole('button', { name: 'Close dialog' })
    const save = screen.getByRole('button', { name: 'Save' })

    await user.tab({ shift: true })
    expect(save).toHaveFocus()
    await user.tab()
    expect(close).toHaveFocus()
    await user.tab({ shift: true })
    expect(save).toHaveFocus()
  })

  it('closes on Escape', async () => {
    const onClose = vi.fn()
    const user = await renderDialog(onClose)

    await user.keyboard('{Escape}')

    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
