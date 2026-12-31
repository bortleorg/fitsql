// 1, 2 or 5 times a power of ten, so that at most `most` steps cover `span`
export function niceStep(span, most) {
  const power = 10 ** Math.floor(Math.log10(span / most))
  return [1, 2, 5, 10].map(m => m * power).find(s => span / s <= most) ?? 10 * power
}

export const stat = x => x.toLocaleString(undefined, { maximumSignificantDigits: Math.abs(x) >= 1000 ? 6 : 4 })

// The multiples of `step` from lo to hi, without the noise of adding fractions
export function ticks(lo, hi, step) {
  const first = Math.ceil(lo / step - 1e-9)
  return Array.from({ length: Math.max(0, Math.floor(hi / step + 1e-9) - first + 1) }, (_, i) => roundTo((first + i) * step, step))
}

export const roundTo = (x, step) => Number((Math.round(x / step) * step).toFixed(Math.max(0, -Math.floor(Math.log10(step) + 1e-9))))
