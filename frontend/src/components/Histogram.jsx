import { useState } from 'react'
import Icon from './Icon.jsx'
import { plural } from './format.js'
import { niceStep, stat } from './chartScale.js'

// The distribution of a value over the approved frames. A click on a bar offers its edges as cutoffs.
export default function Histogram({ chart, onPick }) {
  const [active, setActive] = useState(null)
  const [picked, setPicked] = useState(null)
  const { value, count, term, edges, counts, below, above, decimals } = chart
  const num = (x, digits = decimals) => x.toLocaleString(undefined, { maximumFractionDigits: digits })

  let bars = []
  if (edges) {
    bars = counts.map((n, i) => ({ n, range: `${num(edges[i])} to ${num(edges[i + 1])}`, from: edges[i], upTo: edges[i + 1] }))
    if (below) bars.unshift({ n: below, range: `Under ${num(edges[0])}`, upTo: edges[0], outlier: true })
    if (above) bars.push({ n: above, range: `${num(edges.at(-1))} and over`, from: edges.at(-1), outlier: true })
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

  // Up to and including this bar, or from it on. Outliers are cut off instead.
  const pick = (i) => {
    if (!term || i === null) return
    const b = bars[i]
    const [under, over] = [b.upTo ?? b.from, b.from ?? b.upTo]
    const upTo = b.upTo === undefined ? count - b.n : b.sum
    setPicked(i)
    onPick([{ clause: `${term} < ${under}`, keeps: upTo },
            { clause: `${term} >= ${over}`, keeps: b.from === undefined ? count - b.n : count - b.sum + b.n }])
  }

  const onKeyDown = (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(active); return }
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key]
    if (!step) return
    e.preventDefault()
    setActive(a => (a === null ? 0 : Math.min(bars.length - 1, Math.max(0, a + step))))
  }

  if (!edges) return <p className="note">Every frame has the same value, {stat(chart.median)}.</p>
  return (
    <>
      <div className={`hist-plot${term ? '' : ' no-cut'}`} role="group" tabIndex={0} onKeyDown={onKeyDown}
           onBlur={() => setActive(null)} onPointerLeave={() => setActive(null)}
           aria-label={`Histogram of ${value}. Use the arrow keys to read the bars${term ? ' and Enter to set a cutoff' : ''}.`}>
        {yTicks.map(t => (
          <div key={t} className="hist-grid" style={{ bottom: `${t / top * 100}%` }}><span>{t.toLocaleString()}</span></div>
        ))}
        <div className="hist-bars">
          {bars.map((b, i) => (
            <div key={i} className={`hist-slot${b.outlier ? ' outlier' : ''}${i === picked ? ' picked' : ''}${i === active ? ' active' : ''}`}
                 onPointerEnter={() => setActive(i)} onPointerDown={() => setActive(i)} onClick={() => pick(i)}>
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
    </>
  )
}
