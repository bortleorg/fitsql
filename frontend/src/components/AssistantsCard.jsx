import { useCallback, useEffect, useState } from 'react'
import {
  BASE, createMcpToken, deleteMcpConnection, deleteMcpToken, errorText, getMcp, saveMcpPassword, saveMcpSettings,
} from './api.js'
import Icon from './Icon.jsx'
import { Alert, LoadingBlock, copyText, useConfirm, useToast } from './ui.jsx'

const day = (iso) => new Date(iso).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
// The address this browser uses works for apps on the same network
const localUrl = new URL('/mcp', BASE || window.location.origin).href
const usage = (x) => (x.last_used_at ? `last used ${day(x.last_used_at)}` : 'never used')

function CopyField({ label, value, multiline }) {
  const toast = useToast()
  const copy = () => copyText(value)
    .then(() => toast('Copied', { tone: 'success' }))
    .catch(() => toast('Could not copy to the clipboard', { tone: 'danger' }))
  return (
    <div className="copy-field">
      {multiline ? <pre>{value}</pre> : <code>{value}</code>}
      <button type="button" className="icon-btn" onClick={copy} title="Copy" aria-label={`Copy ${label}`}>
        <Icon name="copy" size={15} />
      </button>
    </div>
  )
}

function AccessBadge({ access }) {
  return access === 'write'
    ? <span className="badge badge-warning">Can make changes</span>
    : <span className="badge">Read only</span>
}

// ── How to connect each client ────────────────────────────────────────────────
const CLIENTS = [
  { id: 'claude', label: 'Claude' },
  { id: 'chatgpt', label: 'ChatGPT' },
  { id: 'code', label: 'Claude Code' },
  { id: 'webui', label: 'Open WebUI' },
  { id: 'other', label: 'Other' },
]

function Instructions({ mcp, token }) {
  const [client, setClient] = useState('claude')
  const secret = token || 'YOUR_TOKEN'
  const proof = mcp.login ? `sign in with ${mcp.login}` : 'enter the connection password'
  const cloud = mcp.sign_in_ready
    ? null
    : <Alert tone="info">This app connects from the internet and signs in: set a public address{!mcp.login && ' and a connection password'} above first.</Alert>
  const claudeLink = 'https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=fitsql'
    + `&connectorUrl=${encodeURIComponent(mcp.url)}`

  return (
    <div className="stack-sm">
      <div className="segmented" role="group" aria-label="App to connect">
        {CLIENTS.map(c => (
          <button key={c.id} type="button" className={client === c.id ? 'active' : ''} aria-pressed={client === c.id}
                  onClick={() => setClient(c.id)}>{c.label}</button>
        ))}
      </div>
      {client === 'claude' && <>
        {cloud}
        <ol className="steps">
          <li>In Claude, open <b>Customize → Connectors</b> and add a custom connector
            {mcp.sign_in_ready && <> (<a href={claudeLink} target="_blank" rel="noreferrer">open it filled in</a>)</>}.</li>
          <li>Enter the address below, then press <b>Connect</b>.</li>
          <li>On the fitsql page that opens, {proof} and choose what Claude may do.</li>
        </ol>
        <CopyField label="server address" value={mcp.url} />
      </>}
      {client === 'chatgpt' && <>
        {cloud}
        <ol className="steps">
          <li>In ChatGPT on the web, open <b>Plugins</b>, press <b>+</b> and choose <b>Add custom MCP server</b>. This needs a Plus, Pro, Business or Enterprise plan.</li>
          <li>Enter the address below and choose <b>OAuth</b>.</li>
          <li>On the fitsql page that opens, {proof} and choose what ChatGPT may do.</li>
          <li>Install the plugin, start a new chat, type <b>@</b> and select fitsql.</li>
        </ol>
        <CopyField label="server address" value={mcp.url} />
        <p className="help-text">After updating fitsql, press Refresh on the plugin and start a new chat to see new tools.</p>
      </>}
      {client === 'code' && <>
        <p className="help-text">Create an access token above, then run this. It works on your local network without a public address.</p>
        <CopyField label="command" multiline
                   value={`claude mcp add --transport http fitsql ${localUrl} --header "Authorization: Bearer ${secret}"`} />
      </>}
      {client === 'webui' && <>
        <ol className="steps">
          <li>As an admin, open <b>Settings → Integrations → Tools</b>, add a connection and set its type to <b>MCP (Streamable HTTP)</b>.</li>
          <li>Enter the address below. Open WebUI's server must be able to reach it.</li>
          <li>Set authentication to <b>Bearer</b> and paste an access token from above.</li>
        </ol>
        <CopyField label="server address" value={localUrl} />
        <p className="help-text">OAuth 2.1 works too when a public address is set, and then each user signs in separately.</p>
      </>}
      {client === 'other' && <>
        <p className="help-text">Any client that speaks MCP over Streamable HTTP works. Send an access token as a header; many clients take this configuration:</p>
        <CopyField label="configuration" multiline value={JSON.stringify({
          mcpServers: { fitsql: { type: 'http', url: localUrl, headers: { Authorization: `Bearer ${secret}` } } },
        }, null, 2)} />
      </>}
    </div>
  )
}

// ── The card ──────────────────────────────────────────────────────────────────
export default function AssistantsCard({ id }) {
  const toast = useToast()
  const confirm = useConfirm()
  const [mcp, setMcp] = useState(null)
  const [error, setError] = useState(null)
  const [form, setForm] = useState({ public_url: '', ui_url: '', public_ui: false })
  const [password, setPassword] = useState('')
  const [draft, setDraft] = useState({ name: '', access: 'read', expires: '' })
  const [created, setCreated] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const m = await getMcp()
      setMcp(m); setError(null)
      return m
    } catch (e) { setError(errorText(e)); return null }
  }, [])
  const loadForm = useCallback(async () => {
    const m = await load()
    if (m) setForm({ public_url: m.public_url ?? '', ui_url: m.ui_url ?? '', public_ui: !!m.public_ui })
  }, [load])
  useEffect(() => { loadForm() }, [loadForm])

  const run = async (fn, done) => {
    setBusy(true)
    try { const r = await fn(); if (done) toast(done, { tone: 'success' }); return r ?? true }
    catch (e) { toast(errorText(e), { tone: 'danger' }); return null }
    finally { setBusy(false) }
  }

  const addToken = async (e) => {
    e.preventDefault()
    const t = await run(() => createMcpToken({
      name: draft.name.trim(), access: draft.access, expires_days: draft.expires ? Number(draft.expires) : null,
    }))
    if (t) { setCreated(t); setDraft({ name: '', access: 'read', expires: '' }); load() }
  }
  const revokeToken = async (t) => {
    const ok = await confirm({
      title: `Revoke “${t.name}”?`, message: 'Apps that use this token lose access immediately.',
      confirmLabel: 'Revoke token', tone: 'danger',
    })
    if (ok && await run(() => deleteMcpToken(t.id), 'Token revoked')) {
      if (created?.id === t.id) setCreated(null)
      load()
    }
  }
  const disconnect = async (c) => {
    const ok = await confirm({
      title: `Disconnect ${c.name}?`, message: 'It loses access immediately and has to sign in again to come back.',
      confirmLabel: 'Disconnect', tone: 'danger',
    })
    if (ok && await run(() => deleteMcpConnection(c.id), 'Disconnected')) load()
  }
  const saveSettings = async () => {
    const body = { public_url: form.public_url.trim() || null, ui_url: form.ui_url.trim() || null, public_ui: form.public_ui }
    if (mcp.connections.length && (body.public_url ?? '') !== (mcp.public_url ?? '')) {
      const ok = await confirm({
        title: 'Change the public address?', message: 'Connected apps are tied to the current address and will have to be connected again.',
        confirmLabel: 'Change address',
      })
      if (!ok) return
    }
    if (await run(() => saveMcpSettings(body), 'Address saved')) loadForm()
  }
  const savePassword = async (e) => {
    e.preventDefault()
    if (await run(() => saveMcpPassword(password), 'Connection password saved')) { setPassword(''); load() }
  }
  const removePassword = async () => {
    const ok = await confirm({
      title: 'Remove the connection password?', message: 'No new apps can sign in until you set another. Connected apps keep working.',
      confirmLabel: 'Remove password', tone: 'danger',
    })
    if (ok && await run(() => saveMcpPassword(null), 'Connection password removed')) load()
  }

  const fixed = (k) => mcp.from_env.includes(k)
  // Links in answers need an address that shows the UI: suggest the one in use
  const setPublicUrl = (public_url) => setForm(f => ({
    ...f, public_url,
    ui_url: f.ui_url || mcp.ui_url || fixed('ui_url') || f.public_ui || !public_url ? f.ui_url : window.location.origin,
  }))
  const setPublicUi = (public_ui) => setForm(f => ({
    ...f, public_ui, ui_url: public_ui && !mcp.ui_url && f.ui_url === window.location.origin ? '' : f.ui_url,
  }))
  const changed = mcp && (form.public_url.trim() !== (mcp.public_url ?? '') || form.ui_url.trim() !== (mcp.ui_url ?? '')
    || form.public_ui !== !!mcp.public_ui)

  return (
    <section id={id} className="card settings-card">
      <div className="card-header">
        <div>
          <h2 className="card-title">AI assistants</h2>
          <p className="card-subtitle">Let Claude, ChatGPT and other apps search, view and (if you allow it) change your catalog over MCP</p>
        </div>
      </div>
      <div className="card-body">
        {error && <Alert>{error}</Alert>}
        {!mcp ? !error && <LoadingBlock /> : !mcp.enabled ? (
          <Alert tone="info">The MCP server is turned off (<code>MCP_ENABLED=false</code>).</Alert>
        ) : <>
          {mcp.problems.map(p => <Alert key={p} tone="warning">{p}</Alert>)}
          {mcp.read_only && <Alert tone="info">Every connection is read-only (<code>MCP_READ_ONLY</code>).</Alert>}

          <div className="stack-sm settings-part">
            <div className="sub-heading">Access tokens</div>
            <p className="help-text">For apps where you can paste a token: Claude Code, Open WebUI, Cursor, scripts. Give each app its own.</p>
            {created && (
              <Alert tone="success">
                <div className="stack-sm">
                  <span>Token “{created.name}” created. Copy it now, it won't be shown again.</span>
                  <CopyField label="token" value={created.token} />
                </div>
              </Alert>
            )}
            {mcp.tokens.length > 0 && (
              <div className="list-frame">
                {mcp.tokens.map(t => (
                  <div key={t.id} className="list-row">
                    <Icon name="key" size={15} />
                    <div className="db-info">
                      <span className="db-name">{t.name}</span>
                      <span className="db-note">
                        <code>{t.hint}…</code> · created {day(t.created_at)} · {usage(t)}
                        {t.expires_at && !t.expired && ` · expires ${day(t.expires_at)}`}
                      </span>
                    </div>
                    {t.expired ? <span className="badge badge-danger">Expired</span> : <AccessBadge access={t.access} />}
                    <button className="icon-btn danger" onClick={() => revokeToken(t)} disabled={busy}
                            title="Revoke token" aria-label={`Revoke ${t.name}`}><Icon name="trash" size={15} /></button>
                  </div>
                ))}
              </div>
            )}
            {mcp.env_tokens > 0 && <p className="help-text">Tokens set in the environment: {mcp.env_tokens}.</p>}
            <form className="form-row" onSubmit={addToken}>
              <input type="text" placeholder="Name, e.g. Claude Code on my laptop" value={draft.name} maxLength={80}
                     aria-label="Token name" onChange={e => setDraft({ ...draft, name: e.target.value })} />
              <select value={draft.access} aria-label="Token access" onChange={e => setDraft({ ...draft, access: e.target.value })}>
                <option value="read">Read only</option>
                <option value="write" disabled={mcp.read_only}>Read and make changes</option>
              </select>
              <select value={draft.expires} aria-label="Token expiry" onChange={e => setDraft({ ...draft, expires: e.target.value })}>
                <option value="">Never expires</option>
                <option value="30">30 days</option>
                <option value="90">90 days</option>
                <option value="365">1 year</option>
              </select>
              <button className="btn-primary" disabled={busy || !draft.name.trim()}><Icon name="plus" size={14} />Create token</button>
            </form>
          </div>

          <div className="stack-sm settings-part">
            <div className="sub-heading">Sign-in for Claude and ChatGPT</div>
            <p className="help-text">
              These connect from the internet, so they need an https address that reaches this server, for example through a
              Cloudflare Tunnel or your reverse proxy. Anyone can open that address, so each app must be approved{' '}
              {mcp.login ? `by someone signed in with ${mcp.login}.` : 'with the connection password.'}
            </p>
            <div className="field">
              <label htmlFor="mcp-public">Public address</label>
              <input id="mcp-public" type="text" placeholder="https://fits.example.com" value={form.public_url}
                     disabled={fixed('public_url')} onChange={e => setPublicUrl(e.target.value)} />
              {fixed('public_url') && <span className="field-hint">Set by MCP_PUBLIC_URL.</span>}
              {mcp.login && form.public_url.trim() && (
                <span className="field-hint">
                  Where you registered fitsql for {mcp.login}, also allow the callback URL <code>{form.public_url.trim().replace(/\/+$/, '')}/auth/callback</code>
                </span>
              )}
            </div>
            <label className="checkbox">
              <input type="checkbox" checked={form.public_ui} disabled={fixed('public_ui')}
                     onChange={e => setPublicUi(e.target.checked)} />
              Also serve the web UI at the public address
            </label>
            {form.public_ui && !mcp.login && (
              <Alert tone="warning">The web UI and its API have no login. Turn this on only if something else, such as Cloudflare Access, protects them.</Alert>
            )}
            {(form.public_url || form.ui_url) && (
              <div className="field">
                <label htmlFor="mcp-ui">Web UI address</label>
                <input id="mcp-ui" type="text" placeholder="http://nas.local:8400" value={form.ui_url}
                       disabled={fixed('ui_url')} onChange={e => setForm({ ...form, ui_url: e.target.value })} />
                <span className="field-hint">
                  {fixed('ui_url') ? 'Set by MCP_UI_URL.'
                    : form.public_ui ? 'Where links in answers point. Leave empty to use the public address.'
                    : 'Where you open fitsql yourself. Links in answers point there, because the public address doesn\'t show the web UI.'}
                </span>
              </div>
            )}
            <div className="row">
              <button className="btn-secondary" onClick={saveSettings} disabled={busy || !changed}>Save address settings</button>
            </div>
            {!mcp.login && <form className="field" onSubmit={savePassword}>
              <label htmlFor="mcp-password">Connection password</label>
              {mcp.password === 'environment' ? <span className="field-hint">Set by MCP_PASSWORD.</span> : (
                <div className="form-row">
                  <input id="mcp-password" type="password" className="grow" autoComplete="new-password" value={password}
                         placeholder={mcp.password ? 'Set. Enter another to change it' : 'At least 10 characters'}
                         onChange={e => setPassword(e.target.value)} />
                  <button className="btn-secondary" disabled={busy || !password.trim()}>{mcp.password ? 'Change' : 'Set password'}</button>
                  {mcp.password && <button type="button" className="btn-ghost" onClick={removePassword} disabled={busy}>Remove</button>}
                </div>
              )}
            </form>}
            {mcp.connections.length > 0 && (
              <div className="list-frame">
                {mcp.connections.map(c => (
                  <div key={c.id} className="list-row">
                    <Icon name="plug" size={15} />
                    <div className="db-info">
                      <span className="db-name">{c.name}</span>
                      <span className="db-note">{c.host} · connected {day(c.created_at)} · {usage(c)}</span>
                    </div>
                    <AccessBadge access={c.access} />
                    <button className="btn-ghost btn-sm" onClick={() => disconnect(c)} disabled={busy}>Disconnect</button>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="stack-sm settings-part">
            <div className="sub-heading">Connect an app</div>
            <Instructions mcp={mcp} token={created?.token} />
          </div>
        </>}
      </div>
    </section>
  )
}
