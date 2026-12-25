// The refund procedure the page tells, in the shape of ARC's skill format: four kinds of step,
// each with the sentence it came from. The policy and the requests are invented.

export const KINDS = {
  check: { name: 'Check', means: 'A rule that must hold.' },
  decide: { name: 'Decide', means: 'Picks which way to go.' },
  approval: { name: 'Approval', means: 'Waits for a person.' },
  tool: { name: 'Tool', means: 'Does one thing.' },
}

/** `lines` are where a narrow screen breaks the sentence. */
export const STEPS = [
  {
    kind: 'check',
    lines: ['Orders can be refunded', 'within 30 days of delivery.'],
    rule: 'delivered_on within 30 days',
    result: '12 days ago. It passes.',
  },
  {
    kind: 'decide',
    lines: ['Refunds above 10,000 rupees', 'go to a manager.'],
    rule: 'amount over 10,000: manager',
    result: '14,500 goes to the manager.',
  },
  {
    kind: 'approval',
    lines: ['The manager says yes', 'before anything goes out.'],
    rule: 'Refund {amount} for order {order_id}?',
    result: 'Refund 14,500 for order 1042? Yes.',
  },
  {
    kind: 'tool',
    lines: ['Tell the finance team', 'about every refund.'],
    rule: 'post_channel_message to finance',
    result: 'Posted: Refund 14,500 approved.',
  },
]

export const sentence = (step) => step.lines.join(' ')

export const REQUESTS = [
  { order: '1042', amount: '14,500 rupees', delivered: '12 days ago' },
  { order: '1057', amount: '2,300 rupees', delivered: '41 days ago' },
]

export const REFUSAL = 'Order 1057 was delivered more than 30 days ago.'
