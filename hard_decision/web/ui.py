"""HTML building blocks. Every dynamic value passes through h()."""
from __future__ import annotations

import datetime as dt
import html
import time

STATUS_LABEL = {"suggested": "Suggested", "pending": "Pending review", "approved": "Approved", "rejected": "Rejected"}
VERIF_LABEL = {"verified": "Source verified", "changed": "Source changed", "unavailable": "Source not available",
               "unverifiable": "Source unverified"}
ORIGIN_LABEL = {"import_heuristic": "Found in a conversation", "import_ai": "Found by AI in a conversation",
                "capture": "Found in a finished session", "legacy": "Migrated from v1", "sync": "Sent from a local ledger",
                "manual": "Added by hand"}


def h(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def when(ts) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def day(ts) -> str:
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d") if ts else ""


def ago(ts) -> str:
    """A short relative time, with the exact time as a tooltip."""
    if not ts:
        return ""
    s = max(0, int(time.time()) - int(ts))
    if s < 90:
        txt = "just now"
    elif s < 3600:
        txt = f"{s // 60} min ago"
    elif s < 86400:
        txt = f"{s // 3600} h ago"
    elif s < 86400 * 2:
        txt = "yesterday"
    elif s < 86400 * 14:
        txt = f"{s // 86400} days ago"
    else:
        d = dt.datetime.fromtimestamp(int(ts), dt.timezone.utc)
        txt = f"{d.day} {d.strftime('%b %Y')}"
    return f'<time datetime="{dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).isoformat()}" title="{when(ts)}">{txt}</time>'


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def clip(text: str, n: int = 240) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def badge(status: str) -> str:
    return f'<span class="badge badge-{h(status)}">{h(STATUS_LABEL.get(status, status))}</span>'


def verif_badge(v: str) -> str:
    return f'<span class="vbadge v-{h(v)}">{h(VERIF_LABEL.get(v, v))}</span>'


def injected_note(d: dict) -> str:
    ok = d["status"] == "approved" and not d.get("archived_at") and d.get("approved_revision") == d.get("revision")
    if ok:
        return '<span class="inject inject-yes">Given to agents</span>'
    return '<span class="inject inject-no">Not given to agents</span>'


def csrf_field(csrf: str) -> str:
    return f'<input type="hidden" name="csrf" value="{h(csrf)}">'


def post_button(action: str, label: str, csrf: str, *, cls: str = "btn", extra: dict | None = None, aria: str = "") -> str:
    fields = "".join(f'<input type="hidden" name="{h(k)}" value="{h(v)}">' for k, v in (extra or {}).items())
    al = f' aria-label="{h(aria)}"' if aria else ""
    return (f'<form method="post" action="{h(action)}" class="inline">{csrf_field(csrf)}{fields}'
            f'<button type="submit" class="{h(cls)}"{al}>{h(label)}</button></form>')


def field(name: str, label: str, value: str = "", *, type: str = "text", required: bool = False, help: str = "",
          textarea: bool = False, autocomplete: str = "", rows: int = 4, maxlength: int | None = None, attrs: str = "") -> str:
    fid = f"f-{name}"
    req = " required" if required else ""
    ac = f' autocomplete="{h(autocomplete)}"' if autocomplete else ""
    ml = f' maxlength="{maxlength}"' if maxlength else ""
    hid = f' aria-describedby="{fid}-help"' if help else ""
    helptext = f'<p class="help" id="{fid}-help">{help}</p>' if help else ""
    if textarea:
        ctl = f'<textarea id="{fid}" name="{h(name)}" rows="{rows}"{req}{ml}{hid} {attrs}>{h(value)}</textarea>'
    else:
        ctl = f'<input id="{fid}" name="{h(name)}" type="{h(type)}" value="{h(value)}"{req}{ac}{ml}{hid} {attrs}>'
    star = ' <span class="req" aria-hidden="true">*</span>' if required else ""
    return f'<div class="field"><label for="{fid}">{h(label)}{star}</label>{ctl}{helptext}</div>'


def checkbox(name: str, label: str, checked: bool = False, help: str = "", disabled: bool = False) -> str:
    fid = f"f-{name}"
    hid = f' aria-describedby="{fid}-help"' if help else ""
    helptext = f'<p class="help" id="{fid}-help">{help}</p>' if help else ""
    return (f'<div class="field check"><input type="checkbox" id="{fid}" name="{h(name)}" value="1"'
            f'{" checked" if checked else ""}{" disabled" if disabled else ""}{hid}>'
            f'<label for="{fid}">{h(label)}</label>{helptext}</div>')


def select(name: str, label: str, options: list[tuple[str, str]], value: str = "", help: str = "") -> str:
    fid = f"f-{name}"
    opts = "".join(f'<option value="{h(v)}"{" selected" if v == value else ""}>{h(t)}</option>' for v, t in options)
    helptext = f'<p class="help" id="{fid}-help">{help}</p>' if help else ""
    hid = f' aria-describedby="{fid}-help"' if help else ""
    return f'<div class="field"><label for="{fid}">{h(label)}</label><select id="{fid}" name="{h(name)}"{hid}>{opts}</select>{helptext}</div>'


def command(text: str, label: str = "Copy") -> str:
    """A shell command the reader copies. The button is progressive enhancement; the text stays selectable."""
    return (f'<div class="cmd"><pre><code>{h(text)}</code></pre>'
            f'<button class="btn small copy" type="button" data-copy-prev>{h(label)}</button></div>')


def steps(items: list[tuple[str, str, str]]) -> str:
    """A numbered list of (state, title, body_html). state is done, now or later."""
    out = []
    for i, (state, title, body) in enumerate(items, 1):
        mark = "✓" if state == "done" else str(i)
        word = {"done": "Done", "now": "Next", "later": ""}[state]
        sr = f'<span class="sr-only"> ({word})</span>' if word else ""
        out.append(f'<li class="step step-{state}"><span class="stepmark" aria-hidden="true">{mark}</span>'
                   f'<div class="stepbody"><h3>{h(title)}{sr}</h3>{body}</div></li>')
    return f'<ol class="stepper">{"".join(out)}</ol>'


def layout(title: str, body: str, *, ctx: dict) -> str:
    user = ctx.get("user")
    nav = ""
    if user:
        orgs = ctx.get("orgs") or []
        org = ctx.get("org")
        switch = ""
        if len(orgs) > 1:
            opts = "".join(f'<option value="{o["id"]}"{" selected" if org and o["id"] == org["id"] else ""}>{h(o["name"])}</option>'
                           for o in orgs)
            switch = (f'<form method="post" action="/org/switch" class="orgswitch">{csrf_field(ctx["csrf"])}'
                      f'<label for="org-switch" class="sr-only">Team</label>'
                      f'<select id="org-switch" name="org_id" data-autosubmit>{opts}</select>'
                      f'<noscript><button class="btn small">Switch</button></noscript></form>')
        links = [("/", "Projects")]
        if ctx.get("multi_user"):
            links.append(("/org", "Team"))
            links.append(("/account", "Account"))
        if user["is_site_admin"]:
            links.append(("/admin", "Server"))
        cur = ctx.get("path", "")
        on_project = cur.startswith(("/p/", "/d/", "/projects/"))
        items = "".join(
            f'<li><a href="{u}"{" aria-current=page" if (cur == u or (u == "/" and on_project) or (u != "/" and cur.startswith(u))) else ""}>{t}</a></li>'
            for u, t in links)
        out = ""
        if ctx.get("multi_user"):
            out = f'<li class="signout">{post_button("/logout", "Sign out", ctx["csrf"], cls="linkbtn")}</li>'
        nav = f'<nav aria-label="Main"><ul>{items}{out}</ul></nav>{switch}'
    elif ctx.get("multi_user"):
        nav = '<nav aria-label="Main" class="guest"><ul><li><a href="/about">How it works</a></li><li><a class="btn small" href="/login">Sign in</a></li></ul></nav>'
    flash = ""
    for kind, msg in ctx.get("flash") or []:
        role = "alert" if kind == "error" else "status"
        flash += f'<div class="flash flash-{h(kind)}" role="{role}">{h(msg)}</div>'
    src = ctx.get("source_url") or ""
    source = f' · <a href="{h(src)}">Source code</a> (AGPL-3.0)' if src else " · AGPL-3.0"
    edition = {"local": "On this computer", "selfhost": "", "hosted": ""}.get(ctx.get("edition", ""), "")
    ed = f' <span class="edition">{h(edition)}</span>' if edition else ""
    wide = " wide" if ctx.get("wide") else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)} · Hard Decision</title>
<link rel="stylesheet" href="/static/app.css">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect width='16' height='16' rx='4' fill='%231d6b48'/%3E%3Cpath d='M4 8.3l2.7 2.7L12 5.4' stroke='white' stroke-width='1.9' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<script src="/static/app.js" defer></script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="top"><div class="top-in">
  <a class="brand" href="/"><span class="logo" aria-hidden="true"></span>Hard Decision{ed}</a>
  {nav}
</div></header>
<main id="main" tabindex="-1" class="main{wide}">
<div id="flash-region" aria-live="polite">{flash}</div>
{body}
</main>
<footer class="foot">
  <p>Agents receive only decisions a person approved. They can still ignore or misread them.</p>
  <p><a href="/about">How it works</a> · <a href="/self-hosting">Self-hosting</a>{source}</p>
</footer>
</body>
</html>"""


def empty_state(title: str, text: str, action: str = "") -> str:
    act = f'<div class="empty-actions">{action}</div>' if action else ""
    return f'<div class="empty"><h2>{h(title)}</h2><p>{text}</p>{act}</div>'


def page_header(title: str, subtitle: str = "", actions: str = "", crumbs: list[tuple[str, str]] | None = None) -> str:
    bc = ""
    if crumbs:
        bc = '<nav aria-label="Breadcrumb" class="crumbs"><ol>' + "".join(
            f'<li><a href="{h(u)}">{h(t)}</a></li>' for u, t in crumbs) + "</ol></nav>"
    sub = f'<p class="subtitle">{subtitle}</p>' if subtitle else ""
    act = f'<div class="actions">{actions}</div>' if actions else ""
    return f'<div class="pagehead">{bc}<div class="pagehead-row"><div><h1>{h(title)}</h1>{sub}</div>{act}</div></div>'


def project_header(p, active: str, counts: dict, *, can_manage: bool, connected: bool, q: str = "", skills: int | None = None) -> str:
    """Title, the sections of a project, and one search box that looks through everything."""
    slug = h(p["slug"])
    to_review = counts["suggested"] + counts["pending"]
    dot = '<span class="dot dot-on" aria-hidden="true"></span>' if connected else '<span class="dot" aria-hidden="true"></span>'
    tabs = [("review", f"/p/{slug}", "Review", f'<span class="tabcount{" hot" if to_review else ""}">{to_review}</span>'),
            ("decisions", f"/p/{slug}?view=approved", "Decisions", f'<span class="tabcount">{counts["approved"]}</span>'),
            ("connect", f"/p/{slug}/agents", "Connect", dot)]
    if skills is not None:
        tabs.append(("skills", f"/p/{slug}/skills", "Skills", f'<span class="tabcount hot">{skills}</span>' if skills else ""))
    if can_manage:
        tabs.append(("settings", f"/p/{slug}/settings", "Settings", ""))
    items = "".join(f'<li><a href="{u}"{" aria-current=page" if k == active else ""}>{t} {extra}</a></li>' for k, u, t, extra in tabs)
    desc = f'<p class="subtitle">{h(p["description"])}</p>' if p["description"] else ""
    return f"""<div class="pagehead project-head"><nav aria-label="Breadcrumb" class="crumbs"><ol><li><a href="/">Projects</a></li></ol></nav>
<h1>{h(p['name'])}</h1>{desc}
<div class="ptabs-row"><nav aria-label="Project sections" class="ptabs"><ul>{items}</ul></nav>
<form method="get" action="/p/{slug}" class="search" role="search"><input type="hidden" name="view" value="all">
<label for="q" class="sr-only">Search decisions</label>
<input id="q" name="q" type="search" value="{h(q)}" placeholder="Search decisions">
<button class="btn small" type="submit">Search</button></form></div></div>"""
