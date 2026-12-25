import { ACT_NAMES, END, sceneAt } from './timeline.js'

const mix = (a, b, t) => a + (b - a) * t
const move = (x, y, rest = '') => `translate3d(${x.toFixed(2)}px,${y.toFixed(2)}px,0)${rest}`

/**
 * Drives the story from the scroll position. Everything it writes is a transform, an opacity or
 * a clip-path; the acts are an attribute that CSS answers to. Returns a function that stops it.
 */
export function startScene(section) {
  const one = (name) => section.querySelector(`[data-part="${name}"]`)
  const all = (name) => [...section.querySelectorAll(`[data-part="${name}"]`)]
  const [stage, plane, sheet, stack, pen, hero] = ['stage', 'plane', 'sheet', 'stack', 'pen', 'hero'].map(one)
  const [slots, steps, strips, bodies, tickets] = ['slot', 'step', 'strip', 'body', 'ticket'].map(all)
  const inks = strips.map((strip) => [...strip.querySelectorAll('[data-ink]')])
  const moving = [plane, sheet, stack, pen, ...steps, ...strips, ...tickets]

  let size
  function measure() {
    for (const element of moving) element.style.transform = 'none'
    const origin = plane.getBoundingClientRect()
    const box = (element) => {
      const r = element.getBoundingClientRect()
      return { x: r.left - origin.left, y: r.top - origin.top, w: r.width, h: r.height }
    }
    const phone = getComputedStyle(plane).getPropertyValue('--phone').trim() === '1'
    const at = steps.map(box)
    size = {
      phone,
      unit: (section.offsetHeight - stage.offsetHeight) / END,
      height: stage.offsetHeight,
      // On a phone the sheet waits under the hero text and scrolls up with it.
      rise: Math.max(0, hero.offsetTop + hero.offsetHeight - origin.top + stage.getBoundingClientRect().top),
      toSlot: strips.map((strip, i) => {
        const [from, to] = [box(strip), box(slots[i])]
        return { x: to.x - from.x, y: to.y - from.y }
      }),
      lines: slots.map((slot) => [...slot.children].map(box)),
      steps: at,
      ticket: box(tickets[0]),
      em: parseFloat(getComputedStyle(plane).fontSize),
    }
  }

  let act = -1
  function draw(p, opening) {
    const now = sceneAt(p, opening)
    if (now.act !== act) {
      act = now.act
      stage.dataset.act = ACT_NAMES[act]
      stage.dataset.past = ACT_NAMES.slice(0, act + 1).join(' ')
    }

    const { phone, em } = size
    const away = 1 - now.settle
    plane.style.transform = phone
      ? move(0, Math.max(0, size.rise - p * size.unit))
      : move(away * em * 4.6, away * em * 3, ` rotate(${(away * 4).toFixed(3)}deg) scale(${(1 + away * 0.16).toFixed(4)})`)

    // On a phone the request stays in place and the procedure moves up under it.
    const room = phone ? size.ticket.h * now.run : 0
    const reached = Math.min(3, Math.max(0, p < 7 ? now.first : now.second))
    const camera = phone ? room - mixStep(size.steps, reached) : 0
    stack.style.transform = move(0, camera)
    // Until the last sentence has its step they pass over each other; then each step lies on the next.
    stack.toggleAttribute('data-joined', now.open[3] === 1)
    sheet.style.transform = move(0, now.sheet * size.height * 1.15 + room)

    steps.forEach((step, i) => {
      const spread = (phone ? i : i - 1.5) * em * 1.4 * now.gap
      const lift = now.lift[i]
      const rest = i === 0 ? 1 : now.rest
      step.style.transform = move(0, spread)
      step.style.opacity = rest
      const open = now.open[i]
      bodies[i].style.clipPath = open === 1 ? 'none' : `inset(0 ${((1 - open) * 100).toFixed(2)}% -1em 0)`
      const { x, y } = size.toSlot[i]
      const hop = Math.sin(lift * Math.PI) * em * 0.8
      strips[i].style.transform = move(x * (1 - lift) + hop, (y + room - camera - spread) * (1 - lift) - hop)

      const width = size.lines[i].reduce((sum, line) => sum + line.w, 0)
      let drawn = now.strokes[i] * width
      inks[i].forEach((ink, k) => {
        const line = size.lines[i][k].w
        const part = Math.min(1, Math.max(0, drawn / line))
        ink.style.clipPath = `inset(0 ${((1 - part) * 100).toFixed(2)}% 0 0)`
        drawn -= line
      })
    })

    const from = penOn(size.lines[now.pen.stroke], now.strokes[now.pen.stroke])
    const to = now.pen.stroke < 3 ? penOn(size.lines[now.pen.stroke + 1], 0) : from
    const t = now.pen.travel
    pen.style.transform = move(
      mix(from.x, to.x, t) + now.pen.away * em * 30,
      mix(from.y, to.y, t) - Math.sin(t * Math.PI) * em + now.pen.away * em * 14,
    )
    pen.style.opacity = 1 - now.pen.away
    pen.dataset.ink = t > 0.5 ? now.pen.stroke + 1 : now.pen.stroke

    placeTicket(tickets[0], now.first)
    placeTicket(tickets[1], now.second)
  }

  function placeTicket(ticket, at) {
    const { phone, em, steps: rows } = size
    const outside = at < 0 ? -at : Math.max(0, at - 3)
    ticket.style.opacity = 1 - outside
    const held = Math.min(3, Math.max(0, at))
    const y = phone ? 0 : rows[0].y + mixStep(rows, held) + (rows[0].h - size.ticket.h) / 2 - size.ticket.y
    ticket.style.transform = move(0, y + (at < 0 ? -1 : 1) * outside * em * 7)
  }

  let frame = 0
  let last = 0
  let position = null
  let opening = 0
  const target = () => Math.min(END, Math.max(0, window.scrollY / size.unit))
  function tick(time) {
    const dt = Math.min(0.05, (time - last) / 1000)
    last = time
    const goal = target()
    opening = Math.min(1, opening + dt / 1.1)
    // A wheel moves in jumps; this rounds them off without holding the page back.
    position += (goal - position) * (1 - Math.exp(-dt * 14))
    if (Math.abs(goal - position) < 0.0005) position = goal
    draw(position, opening)
    frame = position === goal && opening === 1 ? 0 : requestAnimationFrame(tick)
  }
  const wake = () => {
    if (frame) return
    last = performance.now()
    frame = requestAnimationFrame(tick)
  }
  const onScroll = () => {
    // Below the scene there is nothing to draw: land on the end once and rest.
    if (window.scrollY > section.offsetHeight && position === END) return
    wake()
  }

  measure()
  position = target()
  if (position > 0) opening = 1
  draw(position, opening)

  const resize = new ResizeObserver(() => {
    measure()
    draw(position, opening)
  })
  resize.observe(stage)
  resize.observe(plane)
  // The page opens first; then the first stroke is drawn.
  const start = setTimeout(wake, 900)
  window.addEventListener('scroll', onScroll, { passive: true })
  section.dataset.ready = ''

  return () => {
    clearTimeout(start)
    cancelAnimationFrame(frame)
    resize.disconnect()
    window.removeEventListener('scroll', onScroll)
  }
}

/** How far below the first step a request stands that is at step `at`, between two steps too. */
function mixStep(steps, at) {
  const i = Math.min(2, Math.floor(at))
  return mix(steps[i].y, steps[i + 1].y, at - i) - steps[0].y
}

/** The point the pen touches when `t` of a sentence is marked. */
function penOn(lines, t) {
  let left = t * lines.reduce((sum, line) => sum + line.w, 0)
  for (const line of lines) {
    if (left <= line.w || line === lines.at(-1)) return { x: line.x + left, y: line.y + line.h * 0.6 }
    left -= line.w
  }
}
