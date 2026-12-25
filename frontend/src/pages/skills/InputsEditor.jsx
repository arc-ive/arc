import { X } from 'lucide-react'
import { Button } from '../../components/ui/Button.jsx'
import { Checkbox } from '../../components/ui/Checkbox.jsx'
import { IconButton } from '../../components/ui/IconButton.jsx'
import { Input } from '../../components/ui/Input.jsx'
import { Select } from '../../components/ui/Select.jsx'
import { nameFrom, renameInput } from '../../lib/skillForm.js'
import { INPUT_TYPES } from '../../lib/skillWords.js'

/** What a person fills in before a run. `_new` and `_choices` exist only while editing. */
export function InputsEditor({ definition, onChange }) {
  const { inputs } = definition
  const patch = (i, change) =>
    onChange({ ...definition, inputs: inputs.map((x, n) => (n === i ? { ...x, ...change } : x)) })
  const relabel = (i, label) => {
    const input = inputs[i]
    let next = definition
    // A new input takes its name from the label; a stored one keeps the name it is referred by.
    if (input._new) {
      const taken = inputs.filter((_, n) => n !== i).map((x) => x.name)
      next = renameInput(definition, input.name, nameFrom(label, taken))
    }
    onChange({ ...next, inputs: next.inputs.map((x, n) => (n === i ? { ...x, label } : x)) })
  }
  const add = () => {
    const name = nameFrom('input', inputs.map((x) => x.name))
    onChange({
      ...definition,
      inputs: [...inputs, { name, label: '', type: 'text', required: true, _choices: '', _new: true }],
    })
  }

  return (
    <div className="flex flex-col gap-4">
      {inputs.map((input, i) => (
        <div key={i} className="flex items-start gap-2 border-b border-line pb-4">
          <div className="grid min-w-0 flex-1 gap-3 sm:grid-cols-2">
            <Input
              label="Question or field name"
              required
              maxLength={120}
              value={input.label}
              autoFocus={input._new && !input.label}
              onChange={(e) => relabel(i, e.target.value)}
            />
            <Select label="Kind of answer" value={input.type} onChange={(e) => patch(i, { type: e.target.value })}>
              {Object.entries(INPUT_TYPES).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </Select>
            {input.type === 'choice' && (
              <Input
                className="sm:col-span-2"
                label="Choices"
                required
                hint="Separate with commas."
                value={input._choices}
                onChange={(e) => patch(i, { _choices: e.target.value })}
              />
            )}
            <Checkbox
              label="Required"
              checked={input.required}
              onChange={(e) => patch(i, { required: e.target.checked })}
            />
          </div>
          <IconButton
            label={`Remove input ${input.label || i + 1}`}
            size="sm"
            className="mt-6"
            onClick={() => onChange({ ...definition, inputs: inputs.filter((_, n) => n !== i) })}
          >
            <X className="size-4" />
          </IconButton>
        </div>
      ))}
      <Button variant="secondary" size="sm" className="self-start" onClick={add} disabled={inputs.length >= 20}>
        Add input
      </Button>
    </div>
  )
}
