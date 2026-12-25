import { useState } from 'react'
import { Button } from '../../components/ui/Button.jsx'
import { Dialog } from '../../components/ui/Dialog.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { Textarea } from '../../components/ui/Textarea.jsx'
import { errorMessage } from '../../api/errors.js'

/**
 * Confirms one action, with a note when `noteLabel` is given. Mount it only while open, so
 * each time starts empty.
 */
export function NoteDialog({
  title,
  description,
  noteLabel,
  noteRequired = false,
  confirm,
  variant = 'primary',
  mutation,
  onClose,
}) {
  const [note, setNote] = useState('')
  const submit = (event) => {
    event.preventDefault()
    mutation.mutate(note.trim() || undefined, { onSuccess: onClose })
  }
  return (
    <Dialog open onClose={() => !mutation.isPending && onClose()} title={title} description={description}>
      <form onSubmit={submit} className="flex flex-col gap-4">
        {noteLabel && (
          <Textarea
            label={noteLabel}
            required={noteRequired}
            maxLength={2000}
            rows={3}
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
        )}
        {mutation.isError && <InlineError>{errorMessage(mutation.error)}</InlineError>}
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose} disabled={mutation.isPending}>
            Cancel
          </Button>
          <Button
            type="submit"
            variant={variant}
            isLoading={mutation.isPending}
            disabled={noteRequired && !note.trim()}
          >
            {confirm}
          </Button>
        </div>
      </form>
    </Dialog>
  )
}
