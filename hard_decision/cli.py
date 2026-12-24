"""Command line interface. Keeps the v1 commands (add, list, approve, reject, edit, delete, export)."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time
from pathlib import Path

from . import __version__, config, core, db as dbm, importers, integrations


def _open(args):
    return dbm.connect(args.db)


def _actor(db, args) -> core.Actor:
    if getattr(args, "org", None):
        org = db.execute("SELECT id FROM orgs WHERE slug=?", (args.org,)).fetchone()
        if not org:
            sys.exit(f"Organization {args.org} not found.")
        owner = db.execute("SELECT user_id FROM memberships WHERE org_id=? AND role='owner' LIMIT 1", (org["id"],)).fetchone()
        return core.actor_for(db, owner["user_id"], org["id"])
    return core.ensure_local(db)


def _project(db, actor, args, create: bool = True):
    slug = getattr(args, "project", None)
    if not slug:
        link = integrations.find_link(os.getcwd())
        if link:
            slug = link[1].get("project")
    projects = core.list_projects(db, actor, include_archived=True)
    if not slug:
        if len(projects) == 1:
            return core.get_project(db, actor, projects[0]["id"])
        slug = core.slugify(Path.cwd().name)
    try:
        return core.get_project(db, actor, core.slugify(slug))
    except core.NotFound:
        match = [p for p in projects if p["name"] == slug]
        if match:
            return core.get_project(db, actor, match[0]["id"])
        if not create:
            raise
        p = core.create_project(db, actor, slug)
        print(f"Created project \"{p['name']}\" ({p['slug']}).", file=sys.stderr)
        return p


def _print(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def cmd_add(args):
    db = _open(args); a = _actor(db, args); p = _project(db, a, args)
    if not args.decision.strip() or not args.source.strip():
        sys.exit("decision and source must not be empty")
    did = core.create_decision(db, a, p, args.decision, rationale=args.rationale or "", source={"label": args.source})
    print(f"Added pending decision {did}.")


def cmd_list(args):
    db = _open(args); a = _actor(db, args); p = _project(db, a, args)
    rows = core.list_decisions(db, a, p, status=args.status, q=args.query or "", archived=args.archived)
    if args.legacy_format:
        rows = sorted(rows, key=lambda r: r["id"])
        _print([{"id": r["id"], "decision": r["text"], "source": _first_source(db, r["id"]), "status": r["status"]} for r in rows])
        return
    _print([{"id": r["id"], "status": r["status"], "decision": r["text"], "revision": r["revision"], "origin": r["origin"],
             "sources": r["n_sources"], "verification": r["verifications"]} for r in rows])


def _first_source(db, did):
    r = db.execute("SELECT label FROM decision_sources WHERE decision_id=? ORDER BY id LIMIT 1", (did,)).fetchone()
    return r["label"] if r else ""


def cmd_show(args):
    db = _open(args); a = _actor(db, args)
    d = core.get_decision(db, a, args.id)
    d.pop("project", None)
    _print(d)


def cmd_review(args):
    db = _open(args); a = _actor(db, args)
    core.review_decision(db, a, args.id, args.command == "approve", note=args.note or "")
    print("Done.")


def cmd_edit(args):
    db = _open(args); a = _actor(db, args)
    core.edit_decision(db, a, args.id, text=args.decision, rationale=args.rationale,
                       source={"label": args.source} if args.source else None)
    print("Done. The decision is pending review again.")


def cmd_delete(args):
    db = _open(args); a = _actor(db, args)
    core.delete_decision(db, a, args.id)
    print("Done.")


def cmd_archive(args):
    db = _open(args); a = _actor(db, args)
    core.set_archived(db, a, args.id, args.command == "archive")
    print("Done.")


def cmd_verify(args):
    db = _open(args); a = _actor(db, args)
    d = core.get_decision(db, a, args.id)
    for s in d["sources"]:
        r = core.verify_source(db, a, s["id"])
        print(f"source {s['id']}: {r['verification']} - {r['note']}")


def cmd_export(args):
    db = _open(args); a = _actor(db, args); p = _project(db, a, args, create=False)
    payload = core.context_payload(db, a, p)
    if args.format == "json":
        _print(payload)
    elif args.format == "context":
        print(core.render_context(payload, limit=10**9))
    else:
        print("# Approved project decisions\n")
        for d in payload["decisions"]:
            srcs = "; ".join(s["label"] for s in d["sources"])
            print(f"- {d['text']}\n  Source: {srcs} (decision {d['id']})")


def cmd_context(args):
    text, status = integrations.load_context_text(args.cwd or os.getcwd())
    print(text if text is not None else "This directory is not linked to a Hard Decision project (no .hard-decision.json).")
    print(f"\n[{len(text or '')} characters; status: {status}]", file=sys.stderr)


def cmd_write_context(args):
    text, status = integrations.load_context_text(os.getcwd(), limit=args.limit)
    if text is None:
        sys.exit("Link this directory to a project first: hard-decision link PROJECT")
    path = integrations.write_managed_block(args.file, text)
    print(f"Wrote approved decisions to {path} ({status.get('count', 0)} decisions). Run this again after approving changes.")


def cmd_projects(args):
    db = _open(args); a = _actor(db, args)
    _print([{k: p[k] for k in ("slug", "name", "approved", "to_review", "archived_at")} for p in
            core.list_projects(db, a, include_archived=True)])


def cmd_init_project(args):
    db = _open(args); a = _actor(db, args)
    p = core.create_project(db, a, args.name, args.description or "")
    print(f"Created project {p['slug']}.")


def cmd_import(args):
    db = _open(args); a = _actor(db, args); p = _project(db, a, args)
    cfg = config.load()
    data = Path(args.file).read_bytes()
    if args.ai:
        print("AI processing sends redacted excerpts of this conversation to the Claude API.", file=sys.stderr)
    r = importers.import_transcript(db, a, p, data, kind=args.format, filename=os.path.basename(args.file),
                                    local_path=None if args.no_keep_reference else args.file,
                                    include_assistant=args.include_assistant, use_ai=args.ai, cfg=cfg)
    print(f"Scanned {r['messages']} messages ({r['kind']}); {len(r['created'])} suggestion(s) added for review"
          + (f", {r['duplicates_skipped']} duplicate(s) skipped" if r["duplicates_skipped"] else "")
          + (f"; redacted: {', '.join(r['redacted'])}" if r["redacted"] else "") + ".")
    print("Suggestions are not used by agents until a person approves them: hard-decision list --status suggested")


def cmd_transcripts(args):
    agent = {"claude": "claude_code", "codex": "codex"}[args.agent]
    for t in importers.find_local_transcripts(args.cwd or os.getcwd(), agent):
        print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(t['modified']))}  {t['bytes']:>9}  {t['path']}")


def cmd_link(args):
    root = args.root or os.getcwd()
    db = args.link_db
    if not db and not args.server and os.path.abspath(args.db) != os.path.abspath(config.default_db_path()):
        db = os.path.abspath(args.db)  # a non-default ledger was named: the hook must read the same one
    f = integrations.write_link(root, core.slugify(args.project), server=args.server, db=db)
    print(f"Linked {root} to project {core.slugify(args.project)} ({f}).")


def cmd_install(args):
    root = args.root or os.getcwd()
    if not integrations.find_link(root):
        if not args.project:
            sys.exit("Pass --project NAME (or run `hard-decision link NAME` first).")
        db = None
        if not args.server and os.path.abspath(args.db) != os.path.abspath(config.default_db_path()):
            db = os.path.abspath(args.db)
        integrations.write_link(root, core.slugify(args.project), server=args.server, db=db)
    path = integrations.install(args.agent, root, args.scope)
    print(f"Installed {args.agent} SessionStart hook in {path}.")
    if args.agent == "codex" and args.scope == "project":
        print("Codex loads project hooks only for trusted projects. Trust this folder in Codex, or use --scope user.")
    if args.agent == "claude":
        print("Claude Code may ask you to review new hooks (/hooks) before they run.")
    print("Agents receive approved decisions at session start, resume, /clear and after compaction. "
          "They are not guaranteed to follow them.")


def cmd_skills(args):
    from . import project_skills, skills
    db = _open(args); a = _actor(db, args); p = _project(db, a, args)
    link = integrations.find_link(os.getcwd())
    folders = [str(link[0])] if link else [os.getcwd()]
    keep = Path(args.db).resolve().parent / "replaced-skills"
    root = project_skills.roots(folders)
    if args.share:
        everything = skills.inventory(folders)
        s = next((x for x in everything if x.id == args.share), None)
        if not s or not root:
            sys.exit(f"No skill called {args.share} was found. Run `hard-decision skills` in your code folder to see the list."
                     if root else "Run this in a code folder.")
        name = project_skills.share(db, a, p, root[0], s, everything, keep)
        print(f"Added {name} to {root[0]} for Codex (.agents/skills) and Claude Code (.claude/skills).")
        for n in project_skills.review(s, everything)["notes"]:
            print(f"  Check: {n}")
        print("Commit both folders to share it. Nothing was committed.")
        return
    if args.scan:
        print(f"Counted skill use in {skills.scan_history(db, a, p, folders)['sessions']} past session(s).")
    o = skills.overview(db, a, p, folders)
    print(f"{len(o['skills'])} skill(s) available, {sum(1 for s in o['skills'] if s.sessions)} used in this project.")
    for g in o["groups"]:
        print(f"\n{'Same job' if g['score'] >= skills.STRONG else 'May overlap'}: {', '.join(m.id for m in g['members'])}")
        print("  No clear winner" if g["unsure"] else f"  Recommended{' (close call)' if g['tie'] else ''}: {g['best'].id}")
        for r in g["reasons"]:
            print(f"    - {r}")
    for r in root:
        for s in project_skills.status(r):
            state = {"same": "for Codex and Claude Code", "differs": "THE TWO COPIES DIFFER",
                     "one": f"for {skills.AGENT_NAME[next(iter(s['at']))]} only"}[s["state"]]
            print(f"Project skill {s['name']}: {state}" + (f" (git ignores {', '.join(s['ignored'])})" if s["ignored"] else ""))
    print("\nPick one in the app, on the project's Skills page." if o["groups"] else "No overlapping skills found.")


def _person_only(what: str):
    from . import guard
    if guard.run_by_agent():
        sys.exit(f"error: {what} is for the person only. Ask them to run it in their own terminal.")


def _vault_root() -> str:
    link = integrations.find_link(os.getcwd())
    return str(link[0]) if link else os.getcwd()


def cmd_rule(args):
    from . import guard
    if args.action == "log":
        runs = guard.recent_blocks(args.n)
        print("Recent refusals:" if runs else "Nothing has been refused yet.")
        for r in runs:
            print(f"  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['at']))} {r['agent']} {r['result']} "
                  f"by {r['rule']}: {r['what']}")
        return
    if args.action == "test":
        scope = guard.load_scope(os.getcwd())
        if not scope:
            sys.exit("This folder is not linked to a project. Run `hard-decision setup` first.")
        if args.file:
            v = guard.check_path(scope, args.what, os.getcwd(), write=args.write)
        else:
            v = guard.check_command(scope, args.what, os.getcwd())
        print(f"BLOCKED by {v.rule.label}\n  {v.message}" if v else "Allowed: no rule refuses this.")
        return
    db = _open(args); a = _actor(db, args); p = _project(db, a, args, create=False)
    if args.action == "list":
        rules = guard.list_rules(db, a, p)
        print(f"{len(rules)} rule(s) for \"{p['name']}\", checked by code before the agent acts:" if rules
              else f"No rules for \"{p['name']}\" yet. Example: hard-decision rule add no-command 'git push.*--force'")
        for r in rules:
            print(f"  #{r.id} [{r.kind}]{'' if r.enabled else ' (off)'} {r.pattern}"
                  + (f"  - {r.reason}" if r.reason else "") + (f"  (decision #{r.decision_id})" if r.decision_id else ""))
        print("Always on: .env files and the vault cannot be read; hook settings and the ledger cannot be changed.")
        return
    _person_only("Changing rules")
    if args.action == "add":
        rid = guard.add_rule(db, a, p, args.kind, args.pattern, reason=args.why or "", decision_id=args.decision)
        print(f"Added rule #{rid}: {guard.describe(guard.Rule(rid, args.kind, args.pattern, args.why or ''))}")
        root = _vault_root()
        if not any("hard_decision guard" in f.read_text() for f in
                   (integrations.claude_settings_path(root, "local"), integrations.claude_settings_path(root, "project"),
                    integrations.claude_settings_path(root, "user"), integrations.codex_hooks_path(root, "project"),
                    integrations.codex_hooks_path(root, "user")) if f.is_file()):
            print("Nothing checks it yet: run `hard-decision setup` in the project folder to add the checking hooks.")
    elif args.action in ("on", "off"):
        guard.set_enabled(db, a, p, args.id, args.action == "on")
        print(f"Rule #{args.id} is {args.action}.")
    else:
        guard.remove_rule(db, a, p, args.id)
        print(f"Removed rule #{args.id}.")


def cmd_vault(args):
    from . import guard, vault
    root = _vault_root()
    if args.action == "list":
        names = vault.names(root)
        print("Values the agent can use through `hard-decision vault run -- <command>` (names only):" if names
              else "The vault is empty and this folder has no .env file. Add a value: hard-decision vault set NAME")
        for name, where in names:
            print(f"  {name}  ({where})")
        return
    if args.action == "run":
        cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
        if not cmd:
            sys.exit("Give the command to run, for example: hard-decision vault run -- npm test")
        only = [n.strip() for n in (args.only or "").split(",") if n.strip()] or None
        sys.exit(vault.run(root, cmd, only=only, env_files_extra=args.env_file or None))
    _person_only("Showing or changing vault values")
    scope = None if args.everywhere else root
    try:
        if args.action == "set":
            vault.check_name(args.name)
            value = sys.stdin.read().rstrip("\n") if args.stdin else getpass.getpass(f"Value for {args.name} (hidden): ")
            vault.set_value(scope, args.name, value)
            print(f"Saved {args.name} for {'every folder' if args.everywhere else root}. It is kept in {vault.store_path()}.")
            if len(value) < vault.MIN_MASK:
                print(f"Note: it is shorter than {vault.MIN_MASK} characters, so it cannot be hidden in command output.")
        elif args.action == "rm":
            print(f"Removed {args.name}." if vault.remove(scope, args.name) else f"There is no {args.name} here.")
        else:  # show
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                sys.exit("error: vault show prints a secret, so it only runs in a terminal a person is typing in.")
            hit = [e for e in vault.entries(root) if e["name"] == args.name]
            print(hit[-1]["value"] if hit else f"There is no {args.name} here.")
    except (ValueError, RuntimeError) as e:
        sys.exit(f"error: {e}")


def cmd_guard(args):
    from . import guard
    out = guard.run_guard(args.agent, sys.stdin.read())
    if out:
        sys.stdout.write(out + "\n")


def cmd_uninstall(args):
    path = integrations.uninstall(args.agent, args.root or os.getcwd(), args.scope)
    print(f"Removed Hard Decision hook from {path} (if present).")


def cmd_hook(args):
    out = integrations.run_hook(args.agent, sys.stdin.read())
    if out:
        sys.stdout.write(out + "\n")


def cmd_capture(args):
    # SessionEnd / PreCompact hook. Prints nothing: on Claude Code, PreCompact output would steer the summary.
    integrations.run_capture(args.agent, sys.stdin.read())


def cmd_capture_worker(args):
    if args.server:
        r = integrations.capture_remote(args.server, args.slug, args.transcript)
    else:
        r = integrations.capture_transcript(args.db, args.slug, args.transcript, org=args.org_slug, cfg=config.load())
    integrations._log_hook("worker", "capture", os.path.dirname(args.transcript), r)


def _agent_present(agent: str) -> bool:
    import shutil
    home = Path.home()
    if agent == "claude":
        return bool(shutil.which("claude")) or Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")).is_dir()
    return bool(shutil.which("codex")) or Path(os.environ.get("CODEX_HOME", home / ".codex")).is_dir()


def cmd_setup(args):
    root = os.path.abspath(args.root or os.getcwd())
    existing = integrations.find_link(root)
    if existing and Path(existing[0]) != Path(root):
        print(f"Note: {existing[0]} is already linked; this sets up {root} separately.")
        existing = None
    db = _open(args); a = _actor(db, args)
    name = args.name or (existing[1].get("project") if existing else None) or Path(root).name
    try:
        p = core.get_project(db, a, core.slugify(name))
        made = False
    except core.NotFound:
        match = [x for x in core.list_projects(db, a, include_archived=True) if x["name"] == name]
        p = core.get_project(db, a, match[0]["id"]) if match else core.create_project(db, a, name)
        made = not match
    link_db = None if os.path.abspath(args.db) == os.path.abspath(config.default_db_path()) else os.path.abspath(args.db)
    integrations.write_link(root, p["slug"], db=link_db)
    core.update_project_settings(db, a, p, auto_capture=0 if args.no_capture else 1)

    agents = _pick_agents(args.agent)
    done = []
    for ag in agents:
        scope = "local" if ag == "claude" else "user"
        done.append((ag, integrations.install(ag, root, scope)))

    print(f"{'Created' if made else 'Using'} project \"{p['name']}\" for {root}.")
    for ag, path in done:
        print(f"  {'Claude Code' if ag == 'claude' else 'Codex'}: hooks added to {path}")
    print()
    print("What happens now:")
    print("  - Each new session in this folder starts with the project's APPROVED decisions.")
    if args.no_capture:
        print("  - Suggestions from your sessions are off. Turn them on in the project settings.")
    else:
        print("  - When a session ends (or is compacted), Hard Decision reads that conversation on this computer")
        print("    and adds sentences that look like decisions as SUGGESTIONS. Nothing is sent anywhere.")
        print("    Suggestions reach the agent only after you approve them. Turn this off in the project settings,")
        print("    or run setup again with --no-capture.")
    print("  - Rules you add with `hard-decision rule add` are checked by code before the agent acts, and .env files")
    print("    are kept from it: it uses their values through `hard-decision vault run -- <command>`.")
    if "claude" in agents:
        print("  - Claude Code may ask you once to review the new hooks (/hooks).")
    if "codex" in agents:
        print("  - Codex asks you to trust new hooks in /hooks before they run.")
    print()
    print("Review suggestions and approve decisions in the app:  hard-decision serve --open")


def _pick_agents(choice: str | None) -> list[str]:
    if choice == "all":
        return ["claude", "codex"]
    if choice:
        return [choice]
    return [x for x in ("claude", "codex") if _agent_present(x)] or ["claude"]


def cmd_connect(args):
    """Team server: one command that saves the token, links this folder and adds the agent hooks."""
    import urllib.error
    import urllib.parse
    u = urllib.parse.urlsplit(args.url if "://" in args.url else "https://" + args.url)
    if u.scheme not in ("http", "https") or not u.netloc:
        sys.exit("Give the project address from its Connect page, for example https://ledger.example.com/p/checkout-service")
    server = f"{u.scheme}://{u.netloc}"
    parts = [x for x in u.path.split("/") if x]
    slug = args.project or (parts[1] if len(parts) >= 2 and parts[0] == "p" else None)
    if not slug:
        sys.exit("That address has no project in it. Copy the command from the project's Connect page, or add --project NAME.")
    slug = core.slugify(slug)
    token = (args.token or integrations.env_token() or getpass.getpass("Paste the connection token: ")).strip()
    if not token:
        sys.exit("No token given. Create one on the project's Connect page.")
    try:
        payload = integrations.fetch_remote_payload(server, slug, token, timeout=10)
        state = integrations.api_call(server, f"/api/v1/projects/{slug}/capture", token)
    except urllib.error.HTTPError as e:
        sys.exit({401: "The server did not accept that token. Create a new one on the project's Connect page.",
                  404: f"Project \"{slug}\" was not found on {server}, or this token belongs to another project."}
                 .get(e.code, f"The server answered with an error ({e.code}). Nothing was changed."))
    except (urllib.error.URLError, OSError, ValueError) as e:
        sys.exit(f"Could not reach {server} ({e.__class__.__name__}). Check the address and your connection. Nothing was changed.")
    root = os.path.abspath(args.root or os.getcwd())
    integrations.save_token(server, token, slug)
    integrations.write_link(root, slug, server=server, capture=False if args.no_capture else None)
    done = [(ag, integrations.install(ag, root, "local" if ag == "claude" else "user")) for ag in _pick_agents(args.agent)]
    name = payload.get("project", {}).get("name", slug)
    print(f"Connected {root} to \"{name}\" on {server}.")
    for ag, path in done:
        print(f"  {'Claude Code' if ag == 'claude' else 'Codex'}: hooks added to {path}")
    print()
    print("What happens now:")
    print(f"  - Each new session in this folder starts with the project's APPROVED decisions ({len(payload.get('decisions', []))} right now).")
    if args.no_capture:
        print("  - Suggestions from your sessions are off for this folder (--no-capture).")
    elif not state.get("enabled"):
        print("  - Suggestions from finished sessions are switched off for this project. A maintainer can turn them on")
        print("    on the project's Connect page; no change is needed on this computer.")
    elif not state.get("can_submit"):
        print("  - This token can only read. To send suggestions from your sessions, create a new token on the Connect page.")
    else:
        print("  - When a session ends (or is compacted), it is read on this computer. Sentences that look like decisions")
        print("    are sent to the server as SUGGESTIONS, with secrets removed. The rest of the conversation is not sent.")
        print("    Suggestions reach agents only after someone on the team approves them.")
    if any(ag == "claude" for ag, _ in done):
        print("  - Claude Code may ask you once to review the new hooks (/hooks).")
    if any(ag == "codex" for ag, _ in done):
        print("  - Codex asks you to trust new hooks in /hooks before they run.")
    print()
    print(f"Review suggestions here: {server}/p/{slug}")


def cmd_migrate_legacy(args):
    db = _open(args); a = _actor(db, args)
    args.project = args.project or Path(args.file).resolve().parent.name
    p = _project(db, a, args)
    r = dbm.import_legacy_file(db, args.file, a.org_id, p["id"], a.user_id)
    print(f"Copied {r['migrated']} decisions from {args.file} into project {p['slug']} "
          f"({r['approved']} approved, {r['pending']} pending, {r['rejected']} rejected). The source file was not changed.")


def cmd_backup(args):
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.db)), "backups",
                                   f"ledger-{time.strftime('%Y%m%d-%H%M%S')}.sqlite3")
    _print(dbm.backup(args.db, out))


def cmd_restore(args):
    info = dbm.verify_backup(args.file)
    if not args.yes:
        ans = input(f"Replace {args.db} with {args.file} ({info['decisions']} decisions)? The current database is saved first. [y/N] ")
        if ans.strip().lower() != "y":
            sys.exit("Cancelled.")
    _print(dbm.restore(args.file, args.db))


def cmd_verify_backup(args):
    _print(dbm.verify_backup(args.file))


def cmd_purge(args):
    db = _open(args)
    print(f"Deleted {core.purge_expired(db)} expired suggestion(s)/rejection(s).")


def cmd_serve(args):
    from .web.server import serve
    cfg = config.load()
    cfg.db_path = args.db
    if args.edition:
        cfg.edition = args.edition
    serve(cfg, host=args.host, port=args.port, open_browser=args.open)


def cmd_create_admin(args):
    from . import auth
    db = _open(args)
    pw = os.environ.get("DL_ADMIN_PASSWORD") or getpass.getpass("Password (min 10 chars): ")
    uid = core.create_user(db, args.email, args.name or args.email.split("@")[0], auth.hash_password(pw), site_admin=True)
    org_id = core.adopt_local_org(db, uid, args.org_name)
    if org_id:
        print(f"Created site admin {args.email}; they now own the existing local ledger (organization #{org_id}).")
    else:
        org_id = core.create_org(db, args.org_name, uid)
        print(f"Created site admin {args.email} and organization #{org_id}.")


def cmd_login(args):
    token = args.token or integrations.env_token() or getpass.getpass("API token: ")
    path = integrations.save_token(args.server, token.strip())
    print(f"Saved token for {args.server} in {path} (permissions 600).")


def cmd_sync(args):
    link = integrations.find_link(os.getcwd())
    if not link or not link[1].get("server"):
        sys.exit("This directory is not linked to a server project (hard-decision link PROJECT --server URL).")
    server, slug = link[1]["server"], link[1]["project"]
    token = integrations._token_for(server, slug)
    if not token:
        sys.exit("No token; run hard-decision connect with the address on the project's Connect page")
    if args.direction == "pull":
        payload = integrations.fetch_remote_payload(server, slug, token)
        print(f"Fetched {len(payload['decisions'])} approved decisions; cached for offline sessions.")
        integrations._remote_context(server, slug, core.CONTEXT_CHAR_LIMIT)
        return
    import urllib.request
    db = _open(args); a = _actor(db, args); p = _project(db, a, args, create=False)
    rows = core.list_decisions(db, a, p, status=args.status)
    sent = 0
    for r in rows:
        body = json.dumps({"text": r["text"], "rationale": r["rationale"],
                           "source": f"Synced from local ledger ({p['slug']} #{r['id']}): {_first_source(db, r['id'])}"}).encode()
        req = urllib.request.Request(f"{server}/api/v1/projects/{slug}/decisions", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
            json.loads(resp.read())
        sent += 1
    print(f"Sent {sent} decision(s). They arrive as pending and need review by the team before agents receive them.")


def cmd_doctor(args):
    cfg = config.load()
    print(f"Hard Decision {__version__}; Python {sys.version.split()[0]}")
    link = integrations.find_link(os.getcwd())
    if link and link[1].get("server"):
        has = integrations._token_for(link[1]["server"], link[1].get("project"))
        print(f"Team server: {link[1]['server']}; token saved on this computer: {'yes' if has else 'NO (run hard-decision connect again)'}")
    else:
        print(f"Edition: {cfg.edition}; database: {args.db} ({'exists' if os.path.exists(args.db) else 'missing'})")
    for p in cfg.validate():
        print("Config problem:", p)
    names = (integrations.LINK_FILE, integrations.LEGACY_LINK_FILE)
    link_file = next((link[0] / n for n in names if (link[0] / n).is_file()), None) if link else None
    print("Link:", f"{link_file} -> {link[1]}" if link else "this directory is not linked")
    root = str(link[0]) if link else os.getcwd()
    for agent, paths in (("claude", [integrations.claude_settings_path(root, s) for s in ("local", "project", "user")]),
                         ("codex", [integrations.codex_hooks_path(root, s) for s in ("project", "user")])):
        hits = [str(p) for p in paths if p.is_file() and re.search(r"(hard_decision|decision_ledger) hook\b", p.read_text())]
        print(f"{agent} hook:", ", ".join(hits) if hits else "not installed")
        checks = [str(p) for p in paths if p.is_file() and "hard_decision guard" in p.read_text()]
        print(f"{agent} rule checks:", ", ".join(checks) if checks else "not installed (run `hard-decision setup`)")
    runs = integrations.last_hook_runs(5)
    print("Recent hook runs:" if runs else "No hook runs recorded yet.")
    for r in runs:
        print(f"  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['at']))} {r['agent']} source={r.get('source') or '-'} "
              f"status={r['status']} decisions={r.get('count', '-')}")


def build_parser(default_db: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hard-decision", description="Human-reviewed decisions for Claude Code and Codex projects.")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--db", default=default_db, help=f"ledger database (default {default_db})")
    ap.add_argument("--project", help="project slug or name (default: linked project or current folder name)")
    ap.add_argument("--org", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)

    s = sub.add_parser("add", help="add a decision for review"); s.add_argument("decision"); s.add_argument("--source", required=True)
    s.add_argument("--rationale"); s.set_defaults(fn=cmd_add)
    s = sub.add_parser("list", help="list decisions"); s.add_argument("--status", choices=core.STATUSES); s.add_argument("--query", "-q")
    s.add_argument("--archived", action="store_true"); s.add_argument("--legacy-format", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("search", help="search decision text, sources and excerpts"); s.add_argument("query")
    s.set_defaults(fn=lambda a: (setattr(a, "status", None), setattr(a, "archived", False), setattr(a, "legacy_format", False), cmd_list(a)))
    s = sub.add_parser("show"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_show)
    for name in ("approve", "reject"):
        s = sub.add_parser(name); s.add_argument("id", type=int); s.add_argument("--note"); s.set_defaults(fn=cmd_review)
    s = sub.add_parser("edit", help="edit; returns the decision to pending review"); s.add_argument("id", type=int)
    s.add_argument("decision"); s.add_argument("--source"); s.add_argument("--rationale"); s.set_defaults(fn=cmd_edit)
    s = sub.add_parser("delete", help="permanently delete a decision and its history"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_delete)
    for name in ("archive", "unarchive"):
        s = sub.add_parser(name); s.add_argument("id", type=int); s.set_defaults(fn=cmd_archive)
    s = sub.add_parser("verify", help="re-check a decision's transcript sources"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_verify)
    s = sub.add_parser("export", help="print approved decisions"); s.add_argument("--format", choices=["markdown", "context", "json"], default="markdown")
    s.set_defaults(fn=cmd_export)
    s = sub.add_parser("context", help="show exactly what the hook would give an agent here"); s.add_argument("--cwd"); s.set_defaults(fn=cmd_context)
    s = sub.add_parser("write-context", help="manual fallback: write approved decisions into AGENTS.md or CLAUDE.md")
    s.add_argument("file"); s.add_argument("--limit", type=int, default=30000); s.set_defaults(fn=cmd_write_context)
    s = sub.add_parser("projects"); s.set_defaults(fn=cmd_projects)
    s = sub.add_parser("init-project"); s.add_argument("name"); s.add_argument("--description"); s.set_defaults(fn=cmd_init_project)
    s = sub.add_parser("import", help="scan a transcript you choose for candidate decisions")
    s.add_argument("file"); s.add_argument("--format", default="auto", choices=["auto", *importers.KINDS])
    s.add_argument("--include-assistant", action="store_true"); s.add_argument("--ai", action="store_true", help="use the Claude API (needs consent)")
    s.add_argument("--no-keep-reference", action="store_true", help="do not record the file path"); s.set_defaults(fn=cmd_import)
    s = sub.add_parser("transcripts", help="list local transcripts for this folder"); s.add_argument("agent", choices=["claude", "codex"])
    s.add_argument("--cwd"); s.set_defaults(fn=cmd_transcripts)
    s = sub.add_parser("link", help="link this folder to a project"); s.add_argument("project"); s.add_argument("--server")
    s.add_argument("--root"); s.add_argument("--link-db", help="database path recorded in the link file"); s.set_defaults(fn=cmd_link)
    for name, fn in (("install", cmd_install), ("uninstall", cmd_uninstall)):
        s = sub.add_parser(name, help=f"{name} the SessionStart hook"); s.add_argument("agent", choices=["claude", "codex"])
        s.add_argument("--scope", choices=["local", "project", "user"], default="local" if name else None)
        s.add_argument("--root"); s.add_argument("--server")
        s.set_defaults(fn=fn)
    s = sub.add_parser("hook", help="SessionStart hook entry point (reads JSON on stdin)"); s.add_argument("agent", choices=["claude", "codex"])
    s.set_defaults(fn=cmd_hook)
    s = sub.add_parser("capture", help="SessionEnd/PreCompact hook entry point (reads JSON on stdin)")
    s.add_argument("agent", choices=["claude", "codex"]); s.set_defaults(fn=cmd_capture)
    s = sub.add_parser("capture-worker", help=argparse.SUPPRESS); s.add_argument("--slug", required=True)
    s.add_argument("--org-slug", default=""); s.add_argument("--server", default="")
    s.add_argument("--transcript", required=True); s.set_defaults(fn=cmd_capture_worker)
    s = sub.add_parser("setup", help="set up this folder in one step: project, link, agent hooks, suggestions")
    s.add_argument("--name", help="project name (default: this folder's name)")
    s.add_argument("--agent", choices=["claude", "codex", "all"], help="default: every agent found on this computer")
    s.add_argument("--no-capture", action="store_true", help="do not suggest decisions from finished sessions")
    s.add_argument("--root"); s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("connect", help="team server: connect this folder in one step (token, link, agent hooks)")
    s.add_argument("url", help="the project address shown on its Connect page, e.g. https://ledger.example.com/p/my-project")
    s.add_argument("--token", help="connection token (default: asked for, or HARD_DECISION_TOKEN)")
    s.add_argument("--agent", choices=["claude", "codex", "all"], help="default: every agent found on this computer")
    s.add_argument("--no-capture", action="store_true", help="never send suggestions from this folder's sessions")
    s.add_argument("--root"); s.set_defaults(fn=cmd_connect)
    s = sub.add_parser("skills", help="list overlapping agent skills and which one to keep")
    s.add_argument("--scan", action="store_true", help="first count skill use in this folder's past sessions")
    s.add_argument("--share", metavar="SKILL", help="copy a skill into this project for Codex and Claude Code, to commit with git")
    s.set_defaults(fn=cmd_skills)
    s = sub.add_parser("rule", help="rules that code checks before the agent acts (it cannot ignore them)")
    rs = s.add_subparsers(dest="action", required=True)
    r = rs.add_parser("add", help="add a rule"); r.add_argument("kind", choices=["no-command", "no-read", "no-edit", "must-pass"])
    r.add_argument("pattern", help="no-command: a regular expression; no-read/no-edit: a file pattern like secrets/** ; "
                                   "must-pass: a command like 'pytest -q'")
    r.add_argument("--why", help="shown to the agent when the rule stops it")
    r.add_argument("--decision", type=int, help="the approved decision this rule enforces")
    rs.add_parser("list", help="show the project's rules")
    for name in ("on", "off", "rm"):
        r = rs.add_parser(name); r.add_argument("id", type=int)
    r = rs.add_parser("test", help="say whether a command (or, with --file, a file) would be refused here")
    r.add_argument("what"); r.add_argument("--file", action="store_true"); r.add_argument("--write", action="store_true")
    r = rs.add_parser("log", help="what was refused recently"); r.add_argument("-n", type=int, default=20)
    s.set_defaults(fn=cmd_rule)
    s = sub.add_parser("vault", help="values the agent can use but not read (API keys, cards, .env files)")
    vs = s.add_subparsers(dest="action", required=True)
    v = vs.add_parser("set", help="store a value; you are asked for it, so it never appears on screen or in history")
    v.add_argument("name"); v.add_argument("--everywhere", action="store_true", help="for every folder, not only this one")
    v.add_argument("--stdin", action="store_true", help="read the value from standard input")
    vs.add_parser("list", help="names only")
    v = vs.add_parser("run", help="run a command with the values as environment variables; they are hidden in its output")
    v.add_argument("--only", help="comma-separated names to pass (default: all)")
    v.add_argument("--env-file", action="append", help="also pass the values of this .env file")
    v.add_argument("cmd", nargs=argparse.REMAINDER)
    for name in ("show", "rm"):
        v = vs.add_parser(name); v.add_argument("name"); v.add_argument("--everywhere", action="store_true")
    s.set_defaults(fn=cmd_vault)
    s = sub.add_parser("guard", help="PreToolUse/Stop hook entry point (reads JSON on stdin)")
    s.add_argument("agent", choices=["claude", "codex"]); s.set_defaults(fn=cmd_guard)
    s = sub.add_parser("migrate-legacy", help="copy a v1 .decision-ledger.sqlite3 into this ledger"); s.add_argument("file")
    s.set_defaults(fn=cmd_migrate_legacy)
    s = sub.add_parser("backup"); s.add_argument("--out"); s.set_defaults(fn=cmd_backup)
    s = sub.add_parser("restore"); s.add_argument("file"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_restore)
    s = sub.add_parser("verify-backup"); s.add_argument("file"); s.set_defaults(fn=cmd_verify_backup)
    s = sub.add_parser("purge", help="apply retention settings now"); s.set_defaults(fn=cmd_purge)
    s = sub.add_parser("serve", help="run the web interface"); s.add_argument("--host", default=None); s.add_argument("--port", type=int, default=None)
    s.add_argument("--edition", choices=config.EDITIONS); s.add_argument("--open", action="store_true"); s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("create-admin", help="self-hosted: create the first admin account"); s.add_argument("email")
    s.add_argument("--name"); s.add_argument("--org-name", default="My team"); s.set_defaults(fn=cmd_create_admin)
    s = sub.add_parser("login", help="save an API token for a team server"); s.add_argument("--server", required=True)
    s.add_argument("--token"); s.set_defaults(fn=cmd_login)
    s = sub.add_parser("sync", help="team server: pull approved decisions, or push local ones for review")
    s.add_argument("direction", choices=["pull", "push"]); s.add_argument("--status", choices=core.STATUSES, default="approved")
    s.set_defaults(fn=cmd_sync)
    s = sub.add_parser("doctor", help="check configuration and hook status"); s.set_defaults(fn=cmd_doctor)
    return ap


def main(argv=None, default_db: str | None = None):
    args = build_parser(default_db or os.environ.get("DL_DB") or config.default_db_path()).parse_args(argv)
    try:
        args.fn(args)
    except core.LedgerError as e:
        sys.exit(f"error: {e}")
    except dbm.LegacyDatabase as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
