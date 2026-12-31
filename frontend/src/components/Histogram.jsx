import { useState } from 'react'
import Icon from './Icon.jsx'
import { plural } from './format.js'

// 1, 2 or 5 times a power of ten, so that at most `most` steps cover `span`
function niceStep(span, most) {
  const power = 10 ** Math.floor(Math.log10(span / most))
  return [1, 2, 5, 10].map(m => m * power).find(s => span / s <= most) ?? 10 * power
}

// How `select … from (…)` is answered: the distribution of a value over the approved frames
export default function Histogram({ chart, stale }) {
  const [active, setActive] = useState(null)
  const { value, count, missing, edges, counts, below, above, decimals } = chart
  const num = (x, digits = decimals) => x.toLocaleString(undefined, { maximumFractionDigits: digits })
  const stat = x => x.toLocaleString(undefined, { maximumSignificantDigits: Math.abs(x) >= 1000 ? 6 : 4 })

  let bars = []
  if (edges) {
    bars = counts.map((n, i) => ({ n, range: `${num(edges[i])} to ${num(edges[i + 1])}`, upTo: edges[i + 1] }))
    if (below) bars.unshift({ n: below, range: `Under ${num(edges[0])}`, upTo: edges[0], outlier: true })
    if (above) bars.push({ n: above, range: `${num(edges.at(-1))} and over`, outlier: true })
    let sum = 0
    bars.forEach(b => { sum += b.n; b.sum = sum })
  }
  const share = b => {
    const pct = b.sum / count * 100
    return pct > 99 && pct < 100 ? '>99%' : pct < 1 && pct > 0 ? '<1%' : `${Math.round(pct)}%`
  }

  const top = Math.max(1, ...bars.map(b => b.n))
  const yStep = Math.max(1, niceStep(top, 4))
  const yTicks = Array.from({ length: Math.floor(top / yStep) }, (_, i) => (i + 1) * yStep)
  // Where an edge or a value sits, in % of the width
  const slot = i => (i + (below ? 1 : 0)) / bars.length * 100
  const every = edges ? [1, 2, 5, 10].find(k => edges.length / k <= 8) ?? 10 : 1
  const labelled = e => Math.round(e / (edges[1] - edges[0])) % every === 0        // 2, 3, 4 rather than 1.4, 2.4, 3.4
  const median = edges && slot((chart.median - edges[0]) / (edges[1] - edges[0]))
  const tip = bars[active]
  const tipAt = (active + 0.5) / bars.length * 100

  const onKeyDown = (e) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key]
    if (!step) return
    e.preventDefault()
    setActive(a => (a === null ? 0 : Math.min(bars.length - 1, Math.max(0, a + step))))
  }

  return (
    <section className={`card hist${stale ? ' is-stale' : ''}`}>
      <div className="card-header">
        <div>
          <h2 className="card-title">Distribution of {value}</h2>
          <p className="card-subtitle">
            {plural(count, 'frame')} · median {stat(chart.median)} · MAD {stat(chart.mad)} · range {stat(chart.min)} to {stat(chart.max)}
            {missing > 0 && ` · ${missing.toLocaleString()} without a value`}
          </p>
        </div>
      </div>
      <div className="card-body">
        {!edges ? <p className="note">Every frame has the same value, {stat(chart.median)}.</p> : <>
          <div className="hist-plot" role="group" tabIndex={0} onKeyDown={onKeyDown}
               onBlur={() => setActive(null)} onPointerLeave={() => setActive(null)}
               aria-label={`Histogram of ${value}. Use the arrow keys to read the bars.`}>
            {yTicks.map(t => (
              <div key={t} className="hist-grid" style={{ bottom: `${t / top * 100}%` }}><span>{t.toLocaleString()}</span></div>
            ))}
            <div className="hist-bars">
              {bars.map((b, i) => (
                <div key={i} className={`hist-slot${b.outlier ? ' outlier' : ''}${i === active ? ' active' : ''}`}
                     onPointerEnter={() => setActive(i)} onPointerDown={() => setActive(i)}>
                  {b.n > 0 && <i style={{ height: `max(2px, ${b.n / top * 100}%)` }} />}
                </div>
              ))}
            </div>
            <div className="hist-median" style={{ left: `${median}%` }}>
              <span style={median > 70 ? { right: 0 } : { left: 0 }}>median {stat(chart.median)}</span>
            </div>
            {edges.map((e, i) => labelled(e) && (
              <span key={i} className="hist-tick" style={{ left: `${slot(i)}%` }}>{num(e)}</span>
            ))}
            {tip && (
              <div className="hist-tip" role="status" style={{ left: `${tipAt}%`, transform: `translateX(-${tipAt}%)` }}>
                <b>{plural(tip.n, 'frame')}</b>
                {tip.range}
                {tip.upTo !== undefined && <><br />{share(tip)} of frames are under {num(tip.upTo)}</>}
              </div>
            )}
          </div>
          {(below > 0 || above > 0) && (
            <p className="note">Grey bars gather {plural(below + above, 'outlier')} beyond the scale.</p>
          )}
          <details className="disclosure">
            <summary><Icon name="chevronDown" size={14} />Show as table</summary>
            <div className="disclosure-body">
              <div className="table-frame">
                <table className="data-table compact">
                  <thead><tr><th>{value}</th><th className="num">Frames</th><th className="num">Running total</th><th className="num">Share</th></tr></thead>
                  <tbody>
                    {bars.map((b, i) => (
                      <tr key={i}><td>{b.range}</td><td className="num">{b.n.toLocaleString()}</td>
                        <td className="num">{b.sum.toLocaleString()}</td><td className="num">{share(b)}</td></tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </details>
        </>}
      </div>
    </section>
  )
}
