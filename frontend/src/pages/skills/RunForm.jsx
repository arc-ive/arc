import { useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { startRun } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { Button } from '../../components/ui/Button.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { Input } from '../../components/ui/Input.jsx'
import { Select } from '../../components/ui/Select.jsx'
import { toRunInputs } from '../../lib/skillForm.js'
import { humanize } from '../../lib/skillWords.js'

export function InputField({ input, value, error, onChange }) {
  const shared = {
    label: input.label,
    required: input.required,
    error,
    value: value ?? '',
    onChange: (e) => onChange(e.target.value),
  }
  if (input.type === 'boolean' || input.type === 'choice') {
    const options =
      input.type === 'boolean'
        ? [['true', 'Yes'], ['false', 'No']]
        : input.choices.map((c) => [c, humanize(c)])
    return (
      <Select {...shared} aria-required={input.required}>
        <option value="">Choose…</option>
        {options.map(([v, label]) => (
          <option key={v} value={v}>
            {label}
          </option>
        ))}
      </Select>
    )
  }
  // Text for numbers too, so what was typed is checked and not silently emptied by the browser.
  return (
    <Input
      {...shared}
      aria-required={input.required}
      type={input.type === 'date' ? 'date' : 'text'}
      inputMode={input.type === 'number' ? 'decimal' : undefined}
    />
  )
}

/** Runs the published version. Nobody writes JSON: one field per declared input. */
export function RunForm({ skillId, inputs }) {
  const { tenantId } = useParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [values, setValues] = useState({})
  const [errors, setErrors] = useState({})
  const mutation = useMutation({
    mutationFn: (typed) => startRun(tenantId, skillId, typed),
    onSuccess: (run) => {
      queryClient.setQueryData(queryKeys.skillRun(tenantId, run.id), run)
      queryClient.invalidateQueries({ queryKey: queryKeys.skillRuns(tenantId, skillId) })
      navigate(`/app/t/${encodeURIComponent(tenantId)}/runs/${encodeURIComponent(run.id)}`)
    },
  })
  const submit = (event) => {
    event.preventDefault()
    const result = toRunInputs(inputs, values)
    setErrors(result.errors)
    if (!Object.keys(result.errors).length) mutation.mutate(result.inputs)
  }
  return (
    <form onSubmit={submit} noValidate className="flex flex-col gap-4">
      {inputs.length > 0 && (
        <div className="grid gap-4 sm:grid-cols-2">
          {inputs.map((input) => (
            <InputField
              key={input.name}
              input={input}
              value={values[input.name]}
              error={errors[input.name]}
              onChange={(value) => {
                setValues({ ...values, [input.name]: value })
                setErrors({ ...errors, [input.name]: undefined })
              }}
            />
          ))}
        </div>
      )}
      {mutation.isError && <InlineError>{errorMessage(mutation.error)}</InlineError>}
      <Button type="submit" className="self-start" isLoading={mutation.isPending} loadingText="Running…">
        Run procedure
      </Button>
    </form>
  )
}
