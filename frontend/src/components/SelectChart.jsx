import { useState } from 'react'
import Histogram from './Histogram.jsx'
import Icon from './Icon.jsx'
import ValuePlot from './ValuePlot.jsx'
import { stat } from './chartScale.js'
import { plural } from './format.js'

// The query with `clause` in its condition, in place of a wider limit from the click before
function narrowed({ narrow: [before, after], term }, clause) {
  const last = before.match(/^(.* && |[^&]*? from \()(.+?) && $/s)
  const limit = (c, op) => (c.startsWith(`${term} ${op} `) ? Number(c.slice(term.length + op.length + 2)) : NaN)
  if (last && (limit(clause, '<') <= limit(last[2], '<') || limit(clause, '>=') >= limit(last[2], '>='))) before = last[1]
  return before + clause + after
}

// Answer to `select VALUE from (…) [order by …]`: a histogram, or the value along what it is ordered by
export default function SelectChart({ chart, stale, onRun, onCutoff, onUndo }) {
  const [offers, setOffers] = useState(null)
  const { value, order, term, count, missing } = chart
  const overTime = chart.x_kind === 'date'

  return (
    <section className={`card hist${stale ? ' is-stale' : ''}`}>
      <div className="card-header">
        <div>
          <h2 className="card-title">{order ? `${value} by ${order}` : `Distribution of ${value}`}</h2>
          <p className="card-subtitle">
            {plural(count, 'frame')} · median {stat(chart.median)} · MAD {stat(chart.mad)} · range {stat(chart.min)} to {stat(chart.max)}
            {missing > 0 && ` · ${missing.toLocaleString()} without a value`}
          </p>
        </div>
        <div className="segmented" role="group" aria-label="Chart type">
          <button className={order ? '' : 'active'} aria-pressed={!order} onClick={() => onRun(chart.select)}>Distribution</button>
          <button className={overTime ? 'active' : ''} aria-pressed={overTime}
                  onClick={() => onRun(`${chart.select} order by date`)}>Over time</button>
        </div>
      </div>
      <div className="card-body">
        <div className="hist-cut" aria-live="polite">
          {offers ? <>
            <span className="note">Keep only</span>
            {offers.map(o => (
              <button key={o.clause} className="btn-secondary btn-sm" disabled={o.keeps === 0 || o.keeps === count || stale}
                      onClick={() => onCutoff(narrowed(chart, o.clause))}>
                <code>{o.clause}</code>{o.keeps !== undefined && <small>{plural(o.keeps, 'frame')}</small>}
              </button>
            ))}
          </> : (
            <span className="note">
              {order ? `Click to set a cutoff${chart.order_term ? `, or drag across to keep a ${overTime ? 'time range' : 'range'}` : ''}.`
                : term ? 'Click a bar to set a cutoff.' : 'A value compared with a median can’t be used as a cutoff here.'}
            </span>
          )}
          {onUndo && <button className="btn-ghost btn-sm" onClick={onUndo} disabled={stale}><Icon name="x" size={13} />Undo last cutoff</button>}
        </div>
        {order ? <ValuePlot chart={chart} onPick={setOffers} /> : <Histogram chart={chart} onPick={setOffers} />}
      </div>
    </section>
  )
}
