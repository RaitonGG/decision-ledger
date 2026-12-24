"""Skills kept in the repository for both agents: copying, keeping copies equal, and what is refused."""
import json
import os
import subprocess

import pytest

from hard_decision import cli, core, project_skills as ps, skills
from test_real_integrations import _find_claude, _find_codex
from test_skills import WORD_A, home, skill  # noqa: F401 - home is a fixture

AGENTS = {"claude": _find_claude(), "codex": _find_codex()}  # found now, before a test changes HOME


@pytest.fixture
def repo(home):  # noqa: F811
    r = home / "code"
    (r / ".git").rmdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    return r


@pytest.fixture
def ctx(db, local, tmp_path):
    a, p = local
    return db, a, p, tmp_path / "kept"


def by_id(sid, folders=()):
    return next(s for s in skills.inventory([str(f) for f in folders]) if s.id == sid)


def give(ctx, repo, sid):
    db, a, p, keep = ctx
    inv = skills.inventory([str(repo)])
    return ps.share(db, a, p, repo, next(s for s in inv if s.id == sid), inv, keep)


def test_share_gives_both_agents_the_same_skill(home, repo, ctx):  # noqa: F811
    d = skill(home / ".agents/skills", "docx", WORD_A)
    (d / "scripts").mkdir()
    (d / "scripts/run.sh").write_text("#!/bin/sh\n")
    os.chmod(d / "scripts/run.sh", 0o755)
    (d / ".env").write_text("TOKEN=x")
    (d / "__pycache__").mkdir()
    (d / "__pycache__/a.pyc").write_text("x")
    before = skills.inventory([str(repo)])
    assert [s.agents for s in before] == [{"codex"}]
    give(ctx, repo, "docx")
    for place in (".agents", ".claude"):
        base = repo / place / "skills/docx"
        assert sorted(f.relative_to(base).as_posix() for f in base.rglob("*") if f.is_file()) == ["SKILL.md", "scripts/run.sh"]
        assert os.access(base / "scripts/run.sh", os.X_OK)
        assert [x.name for x in base.parent.iterdir()] == ["docx"]  # no temporary folders left
    (s,) = ps.status(repo)
    assert s["state"] == "same" and s["ignored"] == [] and s["personal"] == []
    # Still one skill, same id, now for both agents: nothing to choose between.
    (one,) = skills.inventory([str(repo)])
    assert one.id == "docx" and one.agents == {"codex", "claude"} and one.where == "project"
    assert skills.similarity([one]) == {} and (d / ".env").exists()
    give_again = [f.stat().st_mtime_ns for f in repo.rglob("SKILL.md")]
    ps.sync(*ctx[:3], repo, "docx", "codex", ctx[3])
    assert [f.stat().st_mtime_ns for f in repo.rglob("SKILL.md")] == give_again and not ctx[3].exists()


def test_a_teammate_with_only_the_other_agent_gets_it_through_git(home, repo, ctx, tmp_path, monkeypatch):  # noqa: F811
    skill(home / ".agents/skills", "docx", WORD_A)
    give(ctx, repo, "docx")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "x"], cwd=repo, check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(tmp_path / "friend")], check=True)
    monkeypatch.setenv("HOME", str(tmp_path / "friend-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "friend-home/.claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "friend-home/.codex"))
    assert by_id("docx", [tmp_path / "friend"]).agents == {"codex", "claude"}


def test_copies_that_drift_are_reported_and_fixed_without_losing_anything(home, repo, ctx):  # noqa: F811
    skill(home / ".agents/skills", "docx", WORD_A)
    give(ctx, repo, "docx")
    f = repo / ".claude/skills/docx/SKILL.md"
    f.write_text(f.read_text() + "Better.\n")
    (s,) = ps.status(repo)
    assert s["state"] == "differs" and s["personal"] == []
    ps.sync(*ctx[:3], repo, "docx", "claude", ctx[3])
    assert ps.status(repo)[0]["state"] == "same" and "Better." in (repo / ".agents/skills/docx/SKILL.md").read_text()
    (old,) = ctx[3].rglob("SKILL.md")
    assert "Better." not in old.read_text()
    assert ps.status(repo)[0]["personal"] == ["codex"]  # your own copy is now the older one


def test_one_sided_skill_can_be_added_for_the_other_agent_and_removed(home, repo, ctx):  # noqa: F811
    skill(repo / ".claude/skills", "ship", "Release it.")
    assert ps.status(repo)[0]["state"] == "one"
    ps.sync(*ctx[:3], repo, "ship", "claude", ctx[3])
    assert ps.status(repo)[0]["state"] == "same"
    ps.remove(*ctx[:3], repo, "ship", ctx[3])
    assert ps.status(repo) == [] and len(list(ctx[3].rglob("SKILL.md"))) == 2


def test_a_different_project_skill_is_never_overwritten(home, repo, ctx):  # noqa: F811
    skill(home / ".agents/skills", "docx", WORD_A)
    theirs = skill(repo / ".claude/skills", "docx", "Something else")
    mine = next(s for s in skills.inventory([str(repo)]) if s.where == "personal")
    with pytest.raises(core.Invalid, match="already has a different skill"):
        give(ctx, repo, mine.id)
    assert "Something else" in (theirs / "SKILL.md").read_text() and not (repo / ".agents").exists()


def test_refusals(home, repo, ctx):  # noqa: F811
    base = home / ".agents/skills"
    skill(base, "leaky", "x", body="key sk-ant-" + "a1b2" * 8)
    out = skill(base, "linked", "x")
    (home / "private.txt").write_text("private")
    (out / "notes.txt").symlink_to(home / "private.txt")
    skill(home / ".codex/skills/.system", "builtin", "x")
    skill(home / ".codex/plugins/cache/m/pdf/1/skills", "pdf", "x")
    (home / ".codex/config.toml").write_text('[plugins."pdf@m"]\nenabled = true\n')
    for sid, why in (("leaky", "secret"), ("linked", "link"), ("builtin", "built into"), ("pdf:pdf", "plugin")):
        with pytest.raises(core.Invalid, match=why):
            give(ctx, repo, sid)
    assert not (repo / ".agents").exists() and not (repo / ".claude").exists()


def test_skill_folder_linked_outside_the_project_is_not_written_to(home, repo, ctx):  # noqa: F811
    skill(home / ".agents/skills", "docx", WORD_A)
    (home / "elsewhere").mkdir()
    (repo / ".claude").mkdir()
    (repo / ".claude/skills").symlink_to(home / "elsewhere")
    with pytest.raises(core.Invalid, match="outside this project"):
        give(ctx, repo, "docx")
    assert list((home / "elsewhere").iterdir()) == [] and not (repo / ".agents").exists()


def test_folders_linked_to_each_other_get_one_copy(home, repo, ctx):  # noqa: F811
    skill(home / ".agents/skills", "docx", WORD_A)
    (repo / ".agents/skills").mkdir(parents=True)
    (repo / ".claude").mkdir()
    (repo / ".claude/skills").symlink_to("../.agents/skills")
    give(ctx, repo, "docx")
    assert ps.status(repo)[0]["state"] == "same"
    ps.remove(*ctx[:3], repo, "docx", ctx[3])
    assert ps.status(repo) == []


def test_warnings_before_sharing(home, repo):  # noqa: F811
    skill(home / ".agents/skills", "grilling", "Interview the user.")
    skill(home / ".agents/skills", "grill", "Start it.", extra="disable-model-invocation: true\n",
          body=f'Call the Skill tool with "grilling". See {home}/notes. $ARGUMENTS')
    inv = skills.inventory([])
    text = " ".join(ps.review(next(s for s in inv if s.id == "grill"), inv)["notes"])
    for part in ("only starts when", "may not fully work in Codex", "folder on your computer", "aren't in the project: grilling", "no licence"):
        assert part in text
    d = skill(home / ".agents/skills", "free", "Use freely.")
    (d / "LICENSE").write_text("MIT License")
    assert ps.review(by_id("free"))["notes"] == []


def test_gitignored_copies_are_pointed_out(home, repo, ctx):  # noqa: F811
    (repo / ".gitignore").write_text(".claude/\n")
    skill(home / ".agents/skills", "docx", WORD_A)
    give(ctx, repo, "docx")
    assert ps.status(repo)[0]["ignored"] == [".claude/skills"]


def test_wanted_plugins_file(repo, ctx):
    db, a, p, _ = ctx
    ps.want_plugin(db, a, p, repo, "codex", "pdf@m", True)
    ps.want_plugin(db, a, p, repo, "codex", "pdf@m", True)
    assert ps.wanted_plugins(repo) == [{"agent": "codex", "plugin": "pdf@m"}]
    f = repo / ps.PLUGIN_FILE
    f.write_text(json.dumps({"plugins": [{"agent": "codex", "plugin": "ok@m"}, {"agent": "x", "plugin": "a@b"}, 3,
                                         {"agent": "claude", "plugin": "a@b; rm -rf /"}]}))
    assert ps.wanted_plugins(repo) == [{"agent": "codex", "plugin": "ok@m"}]
    ps.want_plugin(db, a, p, repo, "codex", "ok@m", False)
    assert not f.exists()


def test_command_line(home, repo, tmp_path, monkeypatch, capsys):  # noqa: F811
    skill(home / ".agents/skills", "docx", WORD_A)
    monkeypatch.chdir(repo)
    run = lambda *x: cli.main(["--db", str(tmp_path / "l.sqlite3"), "--project", "shop", "skills", *x])
    run("--share", "docx")
    run()
    out = capsys.readouterr().out
    assert "Nothing was committed" in out and "Project skill docx: for Codex and Claude Code" in out
    with pytest.raises(SystemExit):
        run("--share", "nope")


def test_page_flow(home, repo, server):  # noqa: F811
    import re
    from test_web import Client
    skill(home / ".agents/skills", "docx", WORD_A)
    skill(home / ".codex/plugins/cache/m/pdf/1/skills", "pdf", "Read PDF files")
    (home / ".codex/config.toml").write_text('[plugins."pdf@m"]\nenabled = true\n')
    url, app = server(edition="local")
    app._connections = lambda a, p: [{"id": None, "name": str(repo), "slug": p["slug"], "agents": {"Codex"}, "last_used_at": 1,
                                      "user_name": "", "scope": "local"}]
    c = Client(url)
    c.get(f"/local-login?token={app.local_login_token}")
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    assert "Add to project" in c.get("/p/shop/skills")[1]
    text = c.get("/p/shop/skills/share?skill=docx")[1]
    assert "Nothing is committed" in text and "1 file to copy" in text
    root = str(repo.resolve())
    text = c.post("/p/shop/skills/share", {"skill": "docx", "root": root})[1]
    assert "is in the project for Codex and Claude Code" in text and "Commit .agents/skills/docx" in text
    assert c.post("/p/shop/skills/share", {"skill": "docx", "root": "/etc"})[0] == 404
    assert c.post("/p/shop/skills/remove", {"name": "../../x", "root": root})[0] == 404
    c.get("/p/shop/skills")
    (repo / ".claude/skills/docx/SKILL.md").write_text("changed")
    text = c.get("/p/shop/skills")[1]
    assert "The two copies differ" in text and re.search(r"Keep Codex(&#39;|&#x27;|')s", text)
    text = c.post("/p/shop/skills/sync", {"name": "docx", "agent": "codex", "root": root})[1]
    assert "now have the same docx" in text
    c.get("/p/shop/skills/share?skill=pdf:pdf")
    text = c.post("/p/shop/skills/plugin", {"agent": "codex", "plugin": "pdf@m", "on": "1", "root": root})[1]
    assert "asks for pdf@m" in text and "Installed" in text
    (home / ".codex/config.toml").write_text("")
    assert "Not installed here" in c.get("/p/shop/skills")[1]
    text = c.post("/p/shop/skills/remove", {"name": "docx", "root": root})[1]
    assert "taken out of the project" in text and (home / ".agents/skills/docx/SKILL.md").exists()
    assert c.req("POST", "/p/shop/skills/share", {"skill": "docx", "root": root, "csrf": "bad"})[0] == 403


@pytest.mark.integration
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_real_agent_lists_the_shared_skill_in_a_fresh_clone(home, repo, ctx, tmp_path, agent):  # noqa: F811
    """Asks the installed agent itself which skills it loaded. Needs no login and makes no model call."""
    exe = AGENTS[agent]
    if not exe:
        pytest.skip(f"{agent} not found")
    skill(home / ".agents/skills", "plant-care-xyz", "Use when watering plants.")
    give(ctx, repo, "plant-care-xyz")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "x"], cwd=repo, check=True)
    friend = tmp_path / "friend"
    subprocess.run(["git", "clone", "-q", str(repo), str(friend)], check=True)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    env = {**os.environ, "HOME": str(fresh), "CLAUDE_CONFIG_DIR": str(fresh), "CODEX_HOME": str(fresh)}
    env.pop("ANTHROPIC_API_KEY", None)
    if agent == "claude":
        out = subprocess.run([exe, "-p", "OK", "--output-format", "stream-json", "--verbose"], cwd=friend, env=env,
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90).stdout
        rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        names = next(r for r in rows if r.get("subtype") == "init")["skills"]
    else:
        import threading
        p = subprocess.Popen([exe, "app-server"], cwd=friend, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
        stop = threading.Timer(60, p.kill)
        stop.start()
        try:
            for m in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test", "version": "1"}}},
                      {"method": "initialized"}, {"id": 2, "method": "skills/list", "params": {"cwds": [str(friend)]}}):
                p.stdin.write(json.dumps(m) + "\n")
                p.stdin.flush()
            answer = next(r for r in map(json.loads, p.stdout) if r.get("id") == 2)
        finally:
            stop.cancel()
            p.kill()
            p.wait()
        names = [s["name"] for e in answer["result"]["data"] for s in e["skills"] if s["scope"] == "repo"]
    assert "plant-care-xyz" in names
