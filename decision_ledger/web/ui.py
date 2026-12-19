"""HTML building blocks. Every dynamic value passes through h()."""
from __future__ import annotations

import datetime as dt
import html

STATUS_LABEL = {"suggested": "Suggested", "pending": "Pending review", "approved": "Approved", "rejected": "Rejected"}
VERIF_LABEL = {"verified": "Source verified", "changed": "Source changed", "unavailable": "Source not available",
               "unverifiable": "Source unverified"}


def h(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def when(ts) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def day(ts) -> str:
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d") if ts else ""


def badge(status: str) -> str:
    return f'<span class="badge badge-{h(status)}">{h(STATUS_LABEL.get(status, status))}</span>'


def verif_badge(v: str) -> str:
    return f'<span class="vbadge v-{h(v)}" title="{h(VERIF_LABEL.get(v, v))}">{h(VERIF_LABEL.get(v, v))}</span>'


def injected_note(d: dict) -> str:
    ok = d["status"] == "approved" and not d.get("archived_at") and d.get("approved_revision") == d.get("revision")
    if ok:
        return '<span class="inject inject-yes">Sent to agents</span>'
    return '<span class="inject inject-no">Not sent to agents</span>'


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
                      f'<label for="org-switch" class="sr-only">Organization</label>'
                      f'<select id="org-switch" name="org_id" data-autosubmit>{opts}</select>'
                      f'<noscript><button class="btn small">Switch</button></noscript></form>')
        links = [("/", "Projects")]
        if ctx.get("multi_user"):
            links.append(("/org", "Organization"))
            links.append(("/account", "Account"))
        if user["is_site_admin"]:
            links.append(("/admin", "Admin"))
        cur = ctx.get("path", "")
        items = "".join(f'<li><a href="{u}"{" aria-current=page" if (cur == u or (u != "/" and cur.startswith(u))) else ""}>{t}</a></li>'
                        for u, t in links)
        out = ""
        if ctx.get("multi_user"):
            out = f'<li>{post_button("/logout", "Sign out", ctx["csrf"], cls="linkbtn")}</li>'
        nav = f'<nav aria-label="Main"><ul>{items}{out}</ul></nav>{switch}'
    flash = ""
    for kind, msg in ctx.get("flash") or []:
        role = "alert" if kind == "error" else "status"
        flash += f'<div class="flash flash-{h(kind)}" role="{role}">{h(msg)}</div>'
    src = ctx.get("source_url") or ""
    source = f' · <a href="{h(src)}">Source code</a> (AGPL-3.0)' if src else " · AGPL-3.0"
    edition = {"local": "Local", "selfhost": "Self-hosted", "hosted": "Team"}.get(ctx.get("edition", ""), "")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)} · Decision Ledger</title>
<link rel="stylesheet" href="/static/app.css">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect width='16' height='16' rx='3' fill='%23345'/%3E%3Cpath d='M4 8l3 3 5-6' stroke='white' stroke-width='2' fill='none'/%3E%3C/svg%3E">
<script src="/static/app.js" defer></script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="top">
  <a class="brand" href="/"><span class="logo" aria-hidden="true">✓</span> Decision Ledger <span class="edition">{h(edition)}</span></a>
  {nav}
</header>
<main id="main" tabindex="-1">
<div id="flash-region" aria-live="polite">{flash}</div>
{body}
</main>
<footer class="foot">
  <p>Decision Ledger keeps decisions a person approved and hands them to coding agents at session start.
  Agents are not guaranteed to follow them. <a href="/about">How it works</a> · <a href="/self-hosting">Self-hosting</a>{source}</p>
</footer>
</body>
</html>"""


def empty_state(title: str, text: str, action: str = "") -> str:
    return f'<div class="empty"><h2>{h(title)}</h2><p>{text}</p>{action}</div>'


def page_header(title: str, subtitle: str = "", actions: str = "", crumbs: list[tuple[str, str]] | None = None) -> str:
    bc = ""
    if crumbs:
        bc = '<nav aria-label="Breadcrumb" class="crumbs"><ol>' + "".join(
            f'<li><a href="{h(u)}">{h(t)}</a></li>' for u, t in crumbs) + "</ol></nav>"
    sub = f'<p class="subtitle">{subtitle}</p>' if subtitle else ""
    act = f'<div class="actions">{actions}</div>' if actions else ""
    return f'<div class="pagehead">{bc}<div class="pagehead-row"><div><h1>{h(title)}</h1>{sub}</div>{act}</div></div>'
