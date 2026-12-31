import { useMemo, useRef, useState } from 'react'
import Icon from './Icon.jsx'
import { niceStep, roundTo, stat, ticks } from './chartScale.js'
import { plural } from './format.js'

const TABLE_ROWS = 500
const utc = ms => new Date(ms).toISOString().slice(0, 19).replace('T', ' ')
const clamp = (x, lo, hi) => Math.min(hi, Math.max(lo, x))

// A dot per frame along time or another number. Clicking offers cutoffs there, dragging a range.
export default function ValuePlot({ chart, onPick }) {
  const { value, order, term, order_term: orderTerm, count, points, sessions = [], edges } = chart
  const dated = chart.x_kind === 'date'
  const [active, setActive] = useState(null)
  const [mark, setMark] = useState(null)              // what was picked: { x, y } or { x, to }, in % of the plot
  const drag = useRef(null)
  const canPick = term || orderTerm

  const p = useMemo(() => {
    // The histogram's bins leave far outliers out; here they are grey dots at the edge
    const flat = Math.abs(chart.median) * 0.1 || 1
    const [y0, y1] = edges ? [edges[0], edges.at(-1)] : [chart.median - flat, chart.median + flat]
    let [x0, x1] = [0, count]
    if (!dated) {
      x0 = Math.min(points.x[0], points.x.at(-1)); x1 = Math.max(points.x[0], points.x.at(-1))
      const pad = (x1 - x0) * 0.02 || Math.abs(x0) * 0.1 || 1
      x0 -= pad; x1 += pad
    }
    const left = x => (x - x0) / (x1 - x0) * 100
    const up = y => clamp((y - y0) / (y1 - y0) * 100, 0, 100)
    const dots = points.y.map((y, i) => ({
      left: left(dated ? points.x[i] + 0.5 : points.x[i]), up: up(y), out: y < y0 || y > y1,
    }))
    const path = out => dots.filter(d => d.out === out).map(d => `M${d.left.toFixed(3)} ${(100 - d.up).toFixed(3)}h0`).join('')
    return { x0, x1, y0, y1, left, up, dots, inside: path(false), outside: path(true) }
  }, [chart])

  const yStep = niceStep(p.y1 - p.y0, 5)
  const size = count > 1500 ? 3 : count > 200 ? 5 : 8
  let labelled = -100, major = -100
  const xTicks = (dated ? sessions.map(s => ({ left: p.left(s.at), text: s.date }))
    : ticks(p.x0, p.x1, niceStep(p.x1 - p.x0, 8)).map(x => ({ left: p.left(x), text: x.toLocaleString(undefined, { maximumSignificantDigits: 6 }) }))
  ).filter(t => {
    if (dated && (t.left - labelled < 13 || t.left > 91)) return false
    labelled = t.left
    t.minor = t.left - major < (dated ? 36 : 18) || (dated && t.left > 65)
    if (!t.minor) major = t.left
    return true
  })
  // Lines between hundreds of nights would only be a grey haze
  const separators = sessions.length <= 60 ? sessions.slice(1) : []

  const at = (e) => {
    const r = e.currentTarget.getBoundingClientRect()
    return { r, x: clamp((e.clientX - r.left) / r.width * 100, 0, 100), y: clamp(100 - (e.clientY - r.top) / r.height * 100, 0, 100) }
  }
  const nearest = ({ r, x, y }) => {
    let best = null, least = 40 ** 2                  // within 40 px
    p.dots.forEach((d, i) => {
      const dist = ((d.left - x) * r.width / 100) ** 2 + ((d.up - y) * r.height / 100) ** 2
      if (dist < least) { least = dist; best = i }
    })
    return best
  }
  const kept = test => (points.y.length === count ? points.y.filter((_, i) => test(i)).length : undefined)
  // The first and last frame between two places on the time axis, or null
  const between = (from, to) => {
    const i = p.dots.findIndex(d => d.left >= from), j = p.dots.findLastIndex(d => d.left <= to)
    return i >= 0 && j >= i ? [points.t[i], points.t[j]].sort((a, b) => a - b) : null
  }

  const pickPoint = (x, y, frame) => {
    const offers = []
    if (term) {
      const cut = frame === undefined ? roundTo(p.y0 + (p.y1 - p.y0) * y / 100, niceStep(p.y1 - p.y0, 200)) : points.y[frame]
      offers.push({ clause: `${term} < ${cut}`, keeps: kept(i => points.y[i] < cut) },
                  { clause: `${term} >= ${cut}`, keeps: kept(i => points.y[i] >= cut) })
    }
    if (orderTerm && dated) {
      const near = p.dots.reduce((b, d, i) => (Math.abs(d.left - x) < Math.abs(p.dots[b].left - x) ? i : b), 0)
      const t = Math.floor(points.t[near] / 1000)     // the clause is precise to the second
      const second = i => Math.floor(points.t[i] / 1000)
      offers.push({ clause: `${orderTerm} >= '${utc(t * 1000)}'`, keeps: kept(i => second(i) >= t) },
                  { clause: `${orderTerm} <= '${utc(t * 1000)}'`, keeps: kept(i => second(i) <= t) })
    } else if (orderTerm) {
      const cut = roundTo(p.x0 + (p.x1 - p.x0) * x / 100, niceStep(p.x1 - p.x0, 200))
      offers.push({ clause: `${orderTerm} >= ${cut}`, keeps: kept(i => points.x[i] >= cut) },
                  { clause: `${orderTerm} <= ${cut}`, keeps: kept(i => points.x[i] <= cut) })
    }
    setMark({ x, y })
    onPick(offers)
  }

  const pickRange = (from, to) => {
    let clause, keeps
    if (dated) {
      const range = between(from, to)
      if (!range) { setMark(null); onPick(null); return }
      const [a, b] = range.map(t => Math.floor(t / 1000))
      clause = `${orderTerm} >= '${utc(a * 1000)}' && ${orderTerm} <= '${utc(b * 1000)}'`
      if (/^\w+$/.test(orderTerm)) clause = `${orderTerm} between '${utc(a * 1000)}' and '${utc(b * 1000)}'`
      keeps = kept(i => Math.floor(points.t[i] / 1000) >= a && Math.floor(points.t[i] / 1000) <= b)
    } else {
      const [a, b] = [from, to].map(x => roundTo(p.x0 + (p.x1 - p.x0) * x / 100, niceStep(p.x1 - p.x0, 200)))
      clause = `${orderTerm} >= ${a} && ${orderTerm} <= ${b}`
      keeps = kept(i => points.x[i] >= a && points.x[i] <= b)
    }
    onPick([{ clause, keeps }])
  }

  const onPointerDown = (e) => {
    if (!canPick || e.button !== 0) return
    drag.current = { x: at(e).x, px: e.clientX, moved: false }
    e.currentTarget.setPointerCapture(e.pointerId)
  }
  const onPointerMove = (e) => {
    const here = at(e), d = drag.current
    if (d && orderTerm && (d.moved || Math.abs(e.clientX - d.px) > 6)) {
      d.moved = true
      setActive(null)
      setMark({ x: Math.min(d.x, here.x), to: Math.max(d.x, here.x) })
    } else setActive(nearest(here))
  }
  const onPointerUp = (e) => {
    const d = drag.current, { x, y } = at(e)
    drag.current = null
    if (!d) return
    if (d.moved) pickRange(Math.min(d.x, x), Math.max(d.x, x))
    else pickPoint(x, y)
  }
  const onKeyDown = (e) => {
    if ((e.key === 'Enter' || e.key === ' ') && active !== null && canPick) {
      e.preventDefault()
      pickPoint(p.dots[active].left, p.dots[active].up, active)
      return
    }
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key]
    if (!step) return
    e.preventDefault()
    setActive(a => (a === null ? 0 : clamp(a + step, 0, p.dots.length - 1)))
  }

  const dot = p.dots[active]
  const place = i => (dated ? `${utc(points.t[i])} UTC` : `${order} ${stat(points.x[i])}`)
  return (
    <>
      <div className={`hist-plot${canPick ? '' : ' no-cut'}`} role="group" tabIndex={0} onKeyDown={onKeyDown}
           onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp}
           onPointerCancel={() => { drag.current = null; setMark(null) }}
           onPointerLeave={() => setActive(null)} onBlur={() => setActive(null)}
           aria-label={`${value} by ${order}. Use the arrow keys to read the frames${canPick ? ' and Enter to set a cutoff' : ''}.`}>
        {ticks(p.y0, p.y1, yStep).map(t => (
          <div key={t} className="hist-grid" style={{ bottom: `${p.up(t)}%` }}>
            <span>{t.toLocaleString(undefined, { maximumSignificantDigits: 6 })}</span>
          </div>
        ))}
        {separators.map(s => <div key={s.at} className="hist-session" style={{ left: `${p.left(s.at)}%` }} />)}
        {mark?.to !== undefined && <div className="hist-range" style={{ left: `${mark.x}%`, width: `${mark.to - mark.x}%` }} />}
        <svg className="hist-dots" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
          <path className="outlier" d={p.outside} strokeWidth={size} />
          <path className="dot" d={p.inside} strokeWidth={size} />
          {sessions.length > 1 && sessions.length <= 60 && sessions.map(s => (
            <path key={s.at} className="night" d={`M${p.left(s.at)} ${100 - p.up(s.median)}H${p.left(s.at + s.count)}`} />
          ))}
          {dot && <path className="active" d={`M${dot.left} ${100 - dot.up}h0`} />}
        </svg>
        {mark && mark.to === undefined && <>
          {term && <div className="hist-line" style={{ bottom: `${mark.y}%`, left: 0, right: 0, height: 1 }} />}
          {orderTerm && <div className="hist-line" style={{ left: `${mark.x}%`, top: 0, bottom: 0, width: 1 }} />}
        </>}
        {xTicks.map(t => (
          <span key={t.left} className={`hist-tick${t.minor ? ' minor' : ''}`}
                style={{ left: `${t.left}%`, ...(dated && { transform: 'none' }) }}>{t.text}</span>
        ))}
        {dot && (
          <div className="hist-tip" role="status"
               style={{ left: `${dot.left}%`, transform: `translateX(-${dot.left}%)`, ...(dot.up > 60 && { top: 'auto', bottom: 4 }) }}>
            <b>{stat(points.y[active])}</b>
            {place(active)}
          </div>
        )}
      </div>
      {(dated && sessions.length > 1 || p.outside || points.y.length < count) && (
        <p className="note">
          {dated && sessions.length > 1 && 'Frames are spaced evenly, without the gaps between nights. '}
          {sessions.length > 1 && sessions.length <= 60 && 'White lines are the median of each night. '}
          {p.outside && 'Grey dots at the edge lie beyond the scale. '}
          {points.y.length < count && `Showing ${points.y.length.toLocaleString()} of ${plural(count, 'frame')}, with all extremes.`}
        </p>
      )}
      <details className="disclosure">
        <summary><Icon name="chevronDown" size={14} />Show as table</summary>
        <div className="disclosure-body">
          <div className="table-frame">
            <table className="data-table compact">
              {dated ? <>
                <thead><tr><th>Night from (UTC)</th><th className="num">Frames</th><th className="num">Median</th><th className="num">Lowest</th><th className="num">Highest</th></tr></thead>
                <tbody>
                  {sessions.slice(0, TABLE_ROWS).map(s => (
                    <tr key={s.at}><td>{s.date}</td><td className="num">{s.count.toLocaleString()}</td><td className="num">{stat(s.median)}</td>
                      <td className="num">{stat(s.min)}</td><td className="num">{stat(s.max)}</td></tr>
                  ))}
                </tbody>
              </> : <>
                <thead><tr><th className="num">{order}</th><th className="num">{value}</th></tr></thead>
                <tbody>
                  {points.y.slice(0, TABLE_ROWS).map((y, i) => (
                    <tr key={i}><td className="num">{stat(points.x[i])}</td><td className="num">{stat(y)}</td></tr>
                  ))}
                </tbody>
              </>}
            </table>
          </div>
          {(dated ? sessions : points.y).length > TABLE_ROWS && <p className="note">The first {TABLE_ROWS} rows.</p>}
        </div>
      </details>
    </>
  )
}
