"""HTML pages for auth + user dashboard (imported by ui_server)."""
from __future__ import annotations

import html


def login_body(msg: str = "", next_path: str = "/") -> str:
    note = f'<p class="note">{html.escape(msg)}</p>' if msg else ""
    return f"""
<h1>Log in</h1>
{note}
<p class="note">When <code>FORGECAD_AUTH=1</code>, every design run is attributed to your account
(tokens, cost, history). Seed admin via <code>FORGECAD_ADMIN_USER</code> /
<code>FORGECAD_ADMIN_PASSWORD</code> (defaults <b>admin</b> / <b>forgecad</b>).</p>
<form method="POST" action="/login" class="card">
  <input type="hidden" name="next" value="{html.escape(next_path or '/')}">
  <label>Username<input name="username" autocomplete="username" required></label>
  <label>Password<input name="password" type="password" autocomplete="current-password" required></label>
  <button type="submit">Log in</button>
</form>
<p class="note"><a href="/register">Create account</a> · <a href="/">home</a></p>
"""


def register_body(msg: str = "") -> str:
    note = f'<p class="note">{html.escape(msg)}</p>' if msg else ""
    return f"""
<h1>Create account</h1>
{note}
<form method="POST" action="/register" class="card">
  <label>Username<input name="username" required minlength="2"></label>
  <label>Password<input name="password" type="password" required minlength="4"></label>
  <button type="submit">Register</button>
</form>
<p class="note"><a href="/login">Log in</a></p>
"""


def me_body(summary: dict) -> str:
    summary = summary or {}
    username = html.escape(str(summary.get("username") or "user"))
    note = html.escape(summary.get("cost_note") or "")
    active_rows = ""
    for r in summary.get("active") or []:
        rid = html.escape(str(r.get("run_id") or ""))
        active_rows += (
            f'<tr><td><span class="badge live">{html.escape(str(r.get("status")))}</span></td>'
            f'<td>{html.escape(str(r.get("prompt") or ""))}</td>'
            f'<td><a href="/status?run={rid}">{rid}</a></td></tr>'
        )
    if not active_rows:
        active_rows = '<tr><td colspan="3" class="note">No active runs</td></tr>'
    recent_rows = ""
    for r in (summary.get("recent") or [])[:40]:
        rid = html.escape(str(r.get("run_id") or ""))
        recent_rows += (
            f'<tr><td>{html.escape(str(r.get("started_at") or "")[:19])}</td>'
            f'<td>{html.escape(str(r.get("title") or r.get("prompt") or "")[:50])}</td>'
            f'<td>{html.escape(str(r.get("final_verdict") or "—"))}</td>'
            f'<td>{html.escape(str(r.get("prompt_tokens") or 0))}</td>'
            f'<td>{html.escape(str(r.get("completion_tokens") or 0))}</td>'
            f'<td>${html.escape(str(r.get("est_cost") or 0))}</td>'
            f'<td><a href="/status?run={rid}">open</a></td></tr>'
        )
    if not recent_rows:
        recent_rows = (
            '<tr><td colspan="7" class="note">No attributed history yet. '
            "Finish a run while logged in.</td></tr>"
        )
    return f"""
<div class="status-head">
  <h1>My dashboard</h1>
  <span class="badge on">{username}</span>
  <a class="btn" href="/board" style="text-decoration:none">Board</a>
  <a class="btn" href="/" style="text-decoration:none">+ New run</a>
</div>
<p class="note">Your designs, RLM token usage (from fast-rlm JSONL), and estimated cost from
<code>config/pricing.yaml</code>. Product PASS still requires human Approve on
<a href="/review">Review</a>.</p>
{"<p class='note'>" + note + "</p>" if note else ""}

<div class="caps" style="margin-top:12px">
  <div class="cap"><div class="cap-icon">R</div><h3>Runs</h3>
    <p><b>{summary.get("n_runs") or 0}</b> attributed ·
    <b>{summary.get("geometry_pass") or 0}</b> geom PASS</p></div>
  <div class="cap"><div class="cap-icon">T</div><h3>Tokens</h3>
    <p>in <b>{summary.get("prompt_tokens") or 0}</b> ·
    out <b>{summary.get("completion_tokens") or 0}</b> ·
    cached <b>{summary.get("cached_tokens") or 0}</b></p></div>
  <div class="cap"><div class="cap-icon">$</div><h3>Est. cost</h3>
    <p><b>${summary.get("est_cost") or 0}</b> USD</p></div>
</div>

<div class="section-card">
  <h2>Active now</h2>
  <div class="tablewrap"><table>
    <tr><th>status</th><th>prompt</th><th>run</th></tr>
    {active_rows}
  </table></div>
</div>
<div class="section-card">
  <h2>History (attributed to you)</h2>
  <div class="tablewrap"><table>
    <tr><th>when</th><th>title</th><th>verdict</th><th>prompt tok</th>
    <th>compl tok</th><th>cost</th><th></th></tr>
    {recent_rows}
  </table></div>
</div>
<p class="note"><a href="/api/me">/api/me JSON</a> · <a href="/board">live board</a> ·
<a href="/logout">log out</a></p>
"""
