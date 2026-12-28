"""
Pages outside the web UI: the one where the owner lets an app connect to the MCP server, and
plain messages. Self-contained HTML — no scripts, no outside resources.
"""
import secrets
from dataclasses import dataclass
from html import escape
from typing import Optional

from starlette.responses import HTMLResponse

_CSS = """
:root{color-scheme:light dark;--bg:#f4f5f8;--card:#fff;--text:#1b1f2a;--dim:#5d6578;--line:#d9dde6;
--accent:#3b5bdb;--on-accent:#fff;--warn-bg:#fff4e0;--warn:#7a4a00;--bad-bg:#fdecec;--bad:#9b1c1c}
@media (prefers-color-scheme:dark){:root{--bg:#0d1018;--card:#161a25;--text:#e8ebf3;--dim:#9aa3b8;--line:#2b3142;
--accent:#7b95ff;--on-accent:#0b1020;--warn-bg:#33270f;--warn:#ffd48a;--bad-bg:#3a1a1d;--bad:#ffb4b4}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:var(--bg);color:var(--text);
font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{width:100%;max-width:440px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px}
.brand{font-weight:600;color:var(--dim);font-size:14px;margin:0 0 14px}
h1{font-size:21px;line-height:1.3;margin:0 0 6px;overflow-wrap:anywhere}
p{margin:0 0 14px;overflow-wrap:anywhere}.dim{color:var(--dim);font-size:14px}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;margin:16px 0;padding:12px 14px;border:1px solid var(--line);
border-radius:10px;font-size:14px}dt{color:var(--dim)}dd{margin:0;font-weight:600;overflow-wrap:anywhere}
.note{padding:10px 12px;border-radius:10px;font-size:14px;background:var(--warn-bg);color:var(--warn)}
.bad{background:var(--bad-bg);color:var(--bad)}
fieldset{border:0;padding:0;margin:0 0 16px}legend{font-weight:600;padding:0;margin-bottom:8px}
.opt{display:flex;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;margin-bottom:8px;cursor:pointer}
.opt:has(:checked){border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.opt input{margin:4px 0 0;accent-color:var(--accent)}.opt b{display:block;font-weight:600}
.opt span span{color:var(--dim);font-size:14px}
label.pw{display:block;font-weight:600;margin-bottom:6px}
input[type=password]{width:100%;padding:10px 12px;font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);
border-radius:10px}
.hint{color:var(--dim);font-size:13px;margin:6px 0 18px}
.row{display:flex;flex-direction:row-reverse;gap:10px}button{flex:1;padding:11px;font:inherit;font-weight:600;border-radius:10px;cursor:pointer;
border:1px solid var(--line);background:transparent;color:inherit}
a.go{display:block;padding:11px;font-weight:600;text-align:center;text-decoration:none;border-radius:10px;margin-bottom:10px}
a.go,button.go{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    html = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)} · fitsql</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f'<style nonce="{nonce}">{_CSS}</style></head><body><main><p class="brand">fitsql</p>{body}</main></body></html>')
    return HTMLResponse(html, status, headers={
        # No form-action: Chrome applies it to the redirect that follows the form, which
        # would silently stop the browser from returning to the app
        "Content-Security-Policy": f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; "
                                   "frame-ancestors 'none'",
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store"})


def message(title: str, text: str, status: int = 200, link: Optional[tuple] = None) -> HTMLResponse:
    """`link` is (label, address)."""
    button = f'<a class="go" href="{escape(link[1])}">{escape(link[0])}</a>' if link else ""
    return _page(title, f"<h1>{escape(title)}</h1><p>{escape(text)}</p>{button}", status)


@dataclass(frozen=True)
class Owner:
    """The login that approves apps, and who is signed in."""
    provider: str
    sign_in: str
    name: Optional[str]
    form_token: Optional[str]


def _option(value: str, title: str, text: str, checked: bool) -> str:
    return (f'<label class="opt"><input type="radio" name="access" value="{value}"{" checked" if checked else ""}>'
            f"<span><b>{title}</b><span>{text}</span></span></label>")


def consent(*, client_name: str, document_host: Optional[str], redirect_host: str, local: bool, can_write: bool,
            access: str, params: dict, password_from_env=False, message: Optional[str] = None,
            owner: Optional[Owner] = None) -> HTMLResponse:
    """Ask the owner to let an app in. Everything about the app is its own claim except the
    host its description came from and where the browser goes next, so those are spelled out."""
    e = escape
    hidden = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in params.items())
    identity = f"<dt>Described by</dt><dd>{e(document_host)}</dd>" if document_host else ""
    where = "an app on this computer" if local else e(redirect_host)
    if local:
        note = ('<p class="note">The app says it runs on the computer you are using now. '
                "Continue only if you just started connecting it yourself.</p>")
    elif document_host:
        note = ""
    else:
        note = (f'<p class="note">fitsql can\'t check the name “{e(client_name)}”. Continue only if you know '
                f"<b>{e(redirect_host)}</b> and just started connecting it.</p>")
    if can_write:
        choice = ("<fieldset><legend>What may it do?</legend>"
                  + _option("read", "Read only", "Search frames, metadata, metrics and images.", access != "write")
                  + _option("write", "Read and make changes",
                            "Also grade frames, edit targets and saved queries, manage library folders, start or clear "
                            "jobs, and set the observing site and export paths. It can't touch your image files.", access == "write") + "</fieldset>")
    else:
        choice = "<p>It will be able to <b>read</b> your catalog: frames, metadata, metrics and images.</p>"
    error = f'<p class="note bad" role="alert">{e(message)}</p>' if message else ""
    if owner and not owner.name:
        return _page(f"Connect {client_name}", f"""
<h1>Connect {e(client_name)} to your catalog?</h1>
<p class="dim">You started this from another app. Sign in to fitsql first; then you choose what the app may do.</p>
<dl>{identity}<dt>Returns to</dt><dd>{where}</dd></dl>{note}{error}
<a class="go" href="{e(owner.sign_in)}">Sign in with {e(owner.provider)}</a>
<form method="post" action="/authorize">{hidden}<div class="row"><button name="action" value="deny">Cancel</button></div></form>""")
    source = "The value of MCP_PASSWORD" if password_from_env else "The one set in fitsql under Settings → AI assistants"
    if owner:
        proof = (f'<input type="hidden" name="form_token" value="{e(owner.form_token)}">'
                 f'<p class="hint">Signed in as <b>{e(owner.name)}</b>.</p>')
    else:
        proof = f"""<label class="pw" for="pw">Connection password</label>
<input id="pw" type="password" name="password" autocomplete="current-password" autofocus>
<p class="hint">{source}.</p>"""
    # Connect comes first because Enter in the password field presses the first button
    return _page(f"Connect {client_name}", f"""
<h1>Connect {e(client_name)} to your catalog?</h1>
<p class="dim">You started this from another app. You can disconnect it at any time in Settings.</p>
<dl>{identity}<dt>Returns to</dt><dd>{where}</dd></dl>{note}
<form method="post" action="/authorize">{hidden}{choice}{error}
{proof}
<div class="row"><button class="go" name="action" value="allow">Connect</button>
<button name="action" value="deny">Cancel</button></div></form>""")
