import { useEffect, useState } from 'react'
import { BASE, SIGNED_OUT, getLogin, signOut } from './api.js'
import Icon from './Icon.jsx'
import { LoadingBlock, useToast } from './ui.jsx'

function LoginScreen({ provider }) {
  // The page you were on lives in the hash, which only the browser knows
  const next = encodeURIComponent(`/${window.location.hash}`)
  return (
    <main className="login">
      <div className="login-card">
        <div className="brand-mark"><Icon name="logo" size={24} strokeWidth={2} /></div>
        <h1>fitsql</h1>
        <p className="help-text">Sign in to see your catalog.</p>
        <a className="btn-primary" href={`${BASE}/auth/login?next=${next}`}><Icon name="key" size={15} />Sign in with {provider}</a>
      </div>
    </main>
  )
}

// Shows `children(login)` to whoever may see the catalog, else the sign-in screen
export function LoginGate({ children }) {
  const [login, setLogin] = useState(null)
  useEffect(() => {
    let checking = false
    const check = () => {
      if (checking) return
      checking = true
      getLogin().then(setLogin).catch(() => setLogin(l => l ?? { required: false })).finally(() => { checking = false })
    }
    check()
    window.addEventListener(SIGNED_OUT, check)       // the session ended while the app was open
    return () => window.removeEventListener(SIGNED_OUT, check)
  }, [])
  if (!login) return <main className="login"><LoadingBlock /></main>
  if (login.required && !login.user) return <LoginScreen provider={login.provider} />
  return children(login)
}

export function AccountButton({ user }) {
  const toast = useToast()
  const leave = () => signOut()
    .then(() => window.dispatchEvent(new Event(SIGNED_OUT)))
    .catch(() => toast('Could not sign out', { tone: 'danger' }))
  return (
    <button className="queue-status" onClick={leave} title={`Signed in as ${user.name}. Sign out`}>
      <Icon name="logout" size={14} />
      <span>{user.name}<small>Sign out</small></span>
    </button>
  )
}
