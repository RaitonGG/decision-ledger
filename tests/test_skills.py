"""Skills page: what agents can load, what they used, overlaps, and turning a choice into a decision."""
import json

import pytest

from hard_decision import core, integrations, skills
from hard_decision.db import connect


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "code" / ".git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(h / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(h / ".codex"))
    return h


def skill(base, name, description="", body=None, extra=""):
    d = base / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n{extra}---\n\n{body or f'Steps for {name}.'}")
    return d


WORD_A = "Create, read and edit Word documents (.docx), including tracked changes and comments."
WORD_B = "Use when the user wants to create or edit a Word document, .docx reports, comments or tracked changes."


def ids(folders):
    return [s.id for s in skills.inventory(folders)]


def test_inventory_follows_each_agents_folders(home):
    skill(home / ".claude/skills", "docx", WORD_A)
    skill(home / ".agents/skills", "word", WORD_B)
    skill(home / "code/.claude/skills", "ship", "Release this service.")
    (home / "code/api").mkdir()
    found = {s.id: s for s in skills.inventory([str(home / "code/api")])}
    assert set(found) == {"docx", "word", "ship"}
    assert found["docx"].agents == {"claude"} and found["word"].agents == {"codex"} and found["ship"].where == "project"
    # Different agents never compete, however alike the skills are.
    assert skills.similarity(list(found.values())) == {}


def test_plugins_and_switched_off_skills(home):
    plug = home / "cache/office/1.0"
    skill(plug / "skills", "docx", WORD_A)
    skill(home / ".claude/skills", "old", "x")
    (home / ".claude/plugins").mkdir()
    (home / ".claude/plugins/installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"office@m": [{"installPath": str(plug)}], "off@m": [{"installPath": str(plug)}]}}))
    (home / ".claude/settings.json").write_text(json.dumps({"enabledPlugins": {"office@m": True}, "skillOverrides": {"old": "off"}}))
    for v in ("9.0", "10.0"):
        skill(home / f".codex/plugins/cache/m/pdf/{v}/skills", "pdf", v)
    off = skill(home / ".agents/skills", "quiet", "x")
    (home / ".codex/config.toml").write_text(
        f'[plugins."pdf@m"]\nenabled = true\n[plugins."gone@m"]\nenabled = false\n[[skills.config]]\npath = "{off}/SKILL.md"\nenabled = false\n')
    found = {s.id: s for s in skills.inventory([])}
    assert set(found) == {"office:docx", "pdf:pdf"} and found["pdf:pdf"].description == "10.0"


def test_symlinked_skill_is_one_skill_for_both_agents(home):
    d = skill(home / ".agents/skills", "docx", WORD_A)
    (home / ".claude/skills").mkdir(parents=True)
    (home / ".claude/skills/docx").symlink_to(d)
    (s,) = skills.inventory([])
    assert s.agents == {"claude", "codex"}


def test_frontmatter_block_and_quoted_values():
    head, body = skills._frontmatter('---\nname: "a"\ndescription: >-\n  Two\n  lines: here\n---\nBody')
    assert head == {"name": "a", "description": "Two lines: here"} and body == "Body"
    assert skills._frontmatter("no header") == ({}, "no header")


def overlaps(home):
    inv = skills.inventory([])
    return {frozenset((inv[i].id, inv[j].id)) for i, j in skills.similarity(inv)}


def test_overlap_found_and_deliberate_splits_left_alone(home):
    base = home / ".claude/skills"
    skill(base, "docx", WORD_A)
    skill(base, "word-writer", WORD_B)
    skill(base, "review-charts", "Review charts and dashboards for clarity, color and labels.")
    skill(base, "make-charts", "Build charts and dashboards with clear color and labels.")  # building is not reviewing
    skill(base, "grilling", "Interview the user about a plan or design until it is sharp.")
    skill(base, "grill-me", "Interview the user about a plan or design until sharp.", 'Call the Skill tool with "grilling".')
    skill(base, "deploy-web", "Deploy the web app to production servers.")
    assert overlaps(home) == {frozenset(("docx", "word-writer"))}


def test_skills_of_one_plugin_are_not_compared(home):
    for n in ("one", "two"):
        skill(home / ".codex/plugins/cache/m/office/1/skills", n, WORD_A, body=n)
    (home / ".codex/config.toml").write_text('[plugins."office@m"]\nenabled = true\n')
    assert len(skills.inventory([])) == 2 and overlaps(home) == set()


def _l(o):
    return json.dumps(o).encode()


def test_find_uses_reads_tool_calls_only():
    t = "2026-12-20T10:00:00Z"
    claude = [
        _l({"type": "assistant", "timestamp": t, "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "office:docx"}}]}}),
        _l({"type": "user", "timestamp": t, "message": {"content": "<command-message>ship</command-message>\n<command-name>/ship</command-name>"}}),
        _l({"type": "user", "timestamp": t, "message": {"content": 'I typed <command-name>/fake</command-name> and "Skill"'}}),
        b'{"broken "Skill"',
    ]
    assert set(skills.find_uses(claude)) == {("claude", "office:docx"), ("claude", "/ship")}

    def call(cmd):
        return _l({"type": "response_item", "timestamp": t, "payload": {"type": "custom_tool_call", "name": "exec", "input": cmd}})
    codex = [
        call('exec({cmd:"cat /h/.agents/skills/canvas/SKILL.md"})'),
        call('exec({cmd:"sed -n \'1,80p\' /h/.codex/plugins/cache/m/pdf/1.2/skills/pdf/SKILL.md"})'),
        call('exec({cmd:"rg --files -g SKILL.md .agents; ls /h/.agents/skills/listed/SKILL.md"})'),
        _l({"type": "response_item", "payload": {"type": "message", "role": "developer", "content": "cat /h/.agents/skills/told/SKILL.md"}}),
    ]
    assert set(skills.find_uses(codex)) == {("codex", "canvas"), ("codex", "pdf:pdf")}


def test_history_scan_counts_each_session_once_and_drives_the_recommendation(home, db, local):
    a, p = local
    base = home / ".claude/skills"
    skill(base, "docx", WORD_A)
    skill(base, "word-writer", WORD_B)
    code = str(home / "code")
    tdir = home / ".claude/projects" / __import__("re").sub(r"[^A-Za-z0-9]", "-", code)
    tdir.mkdir(parents=True)
    line = _l({"type": "assistant", "sessionId": "s", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "docx"}}]}})
    for n in (1, 2):
        (tdir / f"{n}.jsonl").write_bytes(line + b"\n" + line + b"\n")
    before = skills.overview(db, a, p, [code])["groups"][0]
    assert before["best"].id == "word-writer"  # its description says when to use it
    assert skills.scan_history(db, a, p, [code]) == {"sessions": 2}
    skills.scan_history(db, a, p, [code])  # again: nothing is counted twice
    g = skills.overview(db, a, p, [code])["groups"][0]
    assert g["best"].id == "docx" and g["best"].sessions == 2 and g["clear"] and "2 sessions" in g["reasons"][0]
    assert db.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0


@pytest.fixture
def pair(home, db, local):
    skill(home / ".claude/skills", "docx", WORD_A)
    skill(home / ".claude/skills", "word-writer", WORD_B)
    return local


def test_pick_becomes_an_approved_decision_and_undo_reopens(db, pair):
    a, p = pair
    r = skills.pick(db, a, p, [], ["word-writer", "docx"], "docx")  # the person overrules the recommendation
    assert r["status"] == "approved"
    texts = [d["text"] for d in core.context_payload(db, a, p)["decisions"]]
    assert texts == ["In Claude Code, when a task fits both, use the skill `docx`, not `word-writer`."]
    o = skills.overview(db, a, p, [])
    assert o["groups"] == [] and o["decided"][0]["chosen"] == "docx"
    with pytest.raises(core.Invalid):
        skills.pick(db, a, p, [], ["docx", "word-writer"], "word-writer")
    skills.undo(db, a, p, o["decided"][0]["id"])
    assert len(skills.overview(db, a, p, [])["groups"]) == 1 and core.context_payload(db, a, p)["decisions"] == []


def test_rejecting_the_decision_asks_again_and_keep_all_makes_none(db, pair):
    a, p = pair
    did = skills.pick(db, a, p, [], ["docx", "word-writer"], "docx")["decision_id"]
    core.review_decision(db, a, did, False)
    assert len(skills.overview(db, a, p, [])["groups"]) == 1
    assert skills.pick(db, a, p, [], ["docx", "word-writer"], None)["decision_id"] is None
    assert skills.overview(db, a, p, [])["groups"] == []
    assert core.context_payload(db, a, p)["decisions"] == []


def test_no_winner_is_named_when_nothing_separates_them(home):
    skill(home / ".claude/skills", "a", "Water plants.")
    skill(home / ".claude/skills", "b", "Water plants.")
    g = skills.compare(skills.inventory([]))
    assert g["unsure"] and g["reasons"] == []


def test_pick_refuses_unknown_skills(db, pair):
    a, p = pair
    for members, chosen in ((["docx", "nope"], "docx"), (["docx"], "docx"), (["docx", "word-writer"], "nope")):
        with pytest.raises(core.Invalid):
            skills.pick(db, a, p, [], members, chosen)


def test_distinct_reviewer_rule_still_applies(db, pair):
    a, p = pair
    core.update_project_settings(db, a, p, require_distinct_reviewer=1)
    p = core.get_project(db, a, p["id"])
    assert skills.pick(db, a, p, [], ["docx", "word-writer"], "docx")["status"] == "pending"
    assert core.context_payload(db, a, p)["decisions"] == []


def test_v3_database_gains_the_tables(tmp_path):
    f = tmp_path / "v3.sqlite3"
    con = connect(f)
    con.executescript("DROP TABLE skill_uses; DROP TABLE skill_choices; PRAGMA user_version=3;")
    con.close()
    con = connect(f)
    assert con.execute("SELECT count(*) FROM skill_choices").fetchone()[0] == 0
    con.close()


def test_capture_also_records_skill_use(home, tmp_path):
    dbp = str(tmp_path / "l.sqlite3")
    con = connect(dbp)
    a = core.ensure_local(con)
    p = core.create_project(con, a, "Shop")
    core.update_project_settings(con, a, p, auto_capture=1)
    t = tmp_path / "s1.jsonl"
    t.write_bytes(_l({"type": "assistant", "sessionId": "s1", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "docx"}}]}}))
    assert integrations.capture_transcript(dbp, "shop", str(t))["status"] == "ok"
    assert tuple(con.execute("SELECT agent, skill, session_id FROM skill_uses").fetchone()) == ("claude", "docx", "s1")
    con.close()


# ---------------------------------------------------------------- the page

def test_skills_page_flow(home, server):
    from test_web import Client
    skill(home / ".claude/skills", "docx", WORD_A + " <b>x</b>")
    skill(home / ".claude/skills", "docx-writer", WORD_B)
    skill(home / ".agents/skills", "other", "Water the plants.")
    url, app = server(edition="local")
    c = Client(url)
    c.get(f"/local-login?token={app.local_login_token}")
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    assert "Some of your skills do the same job" in c.get("/p/shop")[1]
    st, text, _ = c.get("/p/shop/skills")
    assert st == 200 and "1 choice to make" in text and "Recommended" in text and "<b>x</b>" not in text
    assert "No agent loads both" in c.get("/p/shop/skills?a=docx&b=other")[1]
    assert "Choose two different skills" in c.get("/p/shop/skills?a=docx&b=docx")[1]
    c.get("/p/shop/skills")
    # The test client sends one value per name, so build the repeated field by hand.
    import urllib.parse
    form = urllib.parse.urlencode([("csrf", c.csrf), ("ids", "docx"), ("ids", "docx-writer"), ("chosen", "docx")]).encode()
    st, text, _ = c.req("POST", "/p/shop/skills/choose", raw=form, headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert "Agents will be told to use docx" in text and "No overlapping skills" in text and "Your choices" in text
    assert "Some of your skills" not in c.get("/p/shop")[1]
    assert "use the skill `docx`, not `docx-writer`" in c.get("/p/shop/agents")[1]
    c.get("/p/shop/skills")
    assert "1 choice to make" in c.post("/p/shop/skills/undo", {"id": "1"})[1]
    assert c.req("POST", "/p/shop/skills/undo", {"id": "1", "csrf": "bad"})[0] == 403


def test_team_server_has_no_skills_page(server):
    from test_web import Client, setup_admin
    url, app = server(edition="selfhost")
    c = setup_admin(url, app)
    c.get("/projects/new")
    c.post("/projects/new", {"name": "Shop"})
    assert "/p/shop/skills" not in c.get("/p/shop")[1]
    assert c.get("/p/shop/skills")[0] == 404
