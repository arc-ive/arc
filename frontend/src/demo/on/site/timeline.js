// Where everything in the scene is, as a pure function of how far the page has scrolled.
// `p` counts in units of scroll; the scene ends at END. Nothing here touches the page.

export const END = 8.4

export const span = (p, a, b) => Math.min(1, Math.max(0, (p - a) / (b - a)))
export const ease = (t) => (t < 0.5 ? 4 * t ** 3 : 1 - (-2 * t + 2) ** 3 / 2)

/** The value at `p` on a path of [position, value] stops, eased between them. */
export function path(p, stops) {
  let [from, value] = stops[0]
  for (const [to, next] of stops) {
    if (p < to) return value + (next - value) * ease(span(p, from, to))
    from = to
    value = next
  }
  return value
}

/** Each act starts at its position and stays until the next one. CSS does the rest. */
const ACTS = [
  ['hero', 0],
  ['mark', 0.75],
  ['build', 2.15],
  ['arrive', 3.3],
  ['check', 3.95],
  ['decide', 4.5],
  ['wait', 5.05],
  ['stamp', 5.7],
  ['tool', 6.15],
  ['next', 6.75],
  ['refuse', 7.3],
]
export const ACT_NAMES = ACTS.map(([name]) => name)

// The first stroke is drawn when the page opens, the others by scrolling.
const STROKES = [null, [0.95, 1.25], [1.4, 1.7], [1.8, 2.1]]

/** `opening` runs from 0 to 1 once, after the page has loaded. */
export function sceneAt(p, opening = 1) {
  let act = 0
  while (act < ACTS.length - 1 && p >= ACTS[act + 1][1]) act += 1

  // The pen: on which stroke it is, and how far it has moved on to the next one.
  let stroke = 0
  while (stroke < 3 && p >= STROKES[stroke + 1][0]) stroke += 1
  const lifted = stroke === 0 ? 0.7 : STROKES[stroke][1]
  const travel = stroke < 3 ? ease(span(p, lifted, STROKES[stroke + 1][0])) : 0

  const back = ease(span(p, 7.35, 7.85))
  return {
    act,
    settle: ease(span(p, 0, 0.75)),
    strokes: STROKES.map((at) => (at ? span(p, ...at) : ease(opening))),
    pen: { stroke, travel, away: ease(span(p, 2.12, 2.4)) },
    // The sentences leave the sheet one after another and the sheet falls away. Then each gets its step,
    // and the steps close up. For the refusal the first sentence goes back to its sheet.
    lift: STROKES.map((_, i) => ease(span(p, 2.25 + i * 0.07, 2.6 + i * 0.07)) * (i === 0 ? 1 - back : 1)),
    sheet: ease(span(p, 2.4, 2.85)) - back,
    open: STROKES.map((_, i) => ease(span(p, 2.75 + i * 0.07, 2.98 + i * 0.07)) - (i === 0 ? ease(span(p, 7.3, 7.5)) : 0)),
    gap: 1 - ease(span(p, 3.1, 3.3)),
    rest: 1 - ease(span(p, 7.25, 7.5)),
    run: ease(span(p, 3.35, 3.75)),
    // Which step each request stands at: -1 is above the first, 4 below the last.
    first: path(p, [[3.35, -1], [3.75, 0], [4.25, 0], [4.5, 1], [4.8, 1], [5.05, 2], [5.9, 2], [6.15, 3], [6.65, 3], [6.95, 4]]),
    second: path(p, [[6.75, -1], [7.15, 0]]),
  }
}
