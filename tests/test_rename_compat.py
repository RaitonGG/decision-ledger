"""Setups made before the project was renamed from Decision Ledger keep working."""
import json
import subprocess
import sys

from hard_decision import cli, config, integrations


def test_old_link_file_is_read_and_replaced_on_relink(tmp_path):
    (tmp_path / ".decision-ledger.json").write_text(json.dumps({"project": "shop"}))
    (tmp_path / "src").mkdir()
    root, link = integrations.find_link(str(tmp_path / "src"))
    assert root == tmp_path and link["project"] == "shop"
    integrations.write_link(str(tmp_path), "shop")
    assert (tmp_path / ".hard-decision.json").is_file() and not (tmp_path / ".decision-ledger.json").exists()


def test_old_hooks_are_recognised_and_replaced(tmp_path):
    old = {"hooks": {"SessionStart": [{"hooks": [{"type": "command",
                                                   "command": '"/x/python" -m decision_ledger hook claude'}]}]}}
    merged = integrations._merge_session_start(old, "claude")
    cmds = [h["command"] for g in merged["hooks"]["SessionStart"] for h in g["hooks"]]
    assert len(cmds) == 1 and "-m hard_decision hook claude" in cmds[0]


def test_old_module_name_still_runs():
    r = subprocess.run([sys.executable, "-m", "decision_ledger", "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "hard-decision" in r.stdout


def test_old_token_variable(monkeypatch):
    monkeypatch.delenv("HARD_DECISION_TOKEN", raising=False)
    monkeypatch.setenv("DECISION_LEDGER_TOKEN", "dlt_old")
    assert integrations.env_token() == "dlt_old"
    monkeypatch.setenv("HARD_DECISION_TOKEN", "dlt_new")
    assert integrations.env_token() == "dlt_new"


def test_old_folders_are_used_until_a_new_one_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    assert config.default_db_path() == str(tmp_path / "data" / "hard-decision" / "ledger.sqlite3")
    (tmp_path / "data" / "decision-ledger").mkdir(parents=True)
    (tmp_path / "data" / "decision-ledger" / "ledger.sqlite3").write_text("")
    assert config.default_db_path() == str(tmp_path / "data" / "decision-ledger" / "ledger.sqlite3")
    (tmp_path / "config" / "decision-ledger").mkdir(parents=True)
    integrations.save_token("https://t.example", "dlt_x", "shop")
    assert (tmp_path / "config" / "decision-ledger" / "credentials.json").is_file()
    assert integrations._token_for("https://t.example", "shop") == "dlt_x"


def test_old_managed_block_is_replaced(tmp_path):
    f = tmp_path / "AGENTS.md"
    f.write_text("# Notes\n\n<!-- decision-ledger:start (generated) -->\nold\n<!-- decision-ledger:end -->\n")
    integrations.write_managed_block(str(f), "- new decision")
    text = f.read_text()
    assert "decision-ledger:start" not in text and "hard-decision:start" in text and "- new decision" in text
    assert text.startswith("# Notes")


def test_doctor_sees_a_setup_made_under_the_old_name(tmp_path, monkeypatch, capsys):
    for var in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(var, str(tmp_path / "home"))
    repo = tmp_path / "shop"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".decision-ledger.json").write_text(json.dumps({"project": "shop"}))
    settings = repo / ".claude/settings.local.json"
    settings.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": '"/x/python" -m decision_ledger hook claude'}]}]}}))
    monkeypatch.chdir(repo)
    cli.main(["--db", str(tmp_path / "l.sqlite3"), "doctor"])
    out = capsys.readouterr().out
    assert f"claude hook: {settings}" in out and "codex hook: not installed" in out
    assert f"{repo / '.decision-ledger.json'} ->" in out
