import os
import socket
import sys
import threading
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FIXTURES = Path(__file__).parent / "fixtures"

from decision_ledger import auth, config, core  # noqa: E402
from decision_ledger.db import connect  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Keep tests away from the user's real ledger, caches and credentials."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for var in ("DL_DB", "DL_EDITION", "DECISION_LEDGER_TOKEN", "DL_BILLING_PROVIDER", "DL_AI_ENABLED", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(var, raising=False)
    yield


@pytest.fixture
def db(tmp_path):
    d = connect(tmp_path / "ledger.sqlite3")
    yield d
    d.close()


@pytest.fixture
def local(db):
    actor = core.ensure_local(db)
    project = core.create_project(db, actor, "Demo")
    return actor, project


def make_user(db, email, org_id=None, role="member", password="correct horse battery"):
    uid = core.create_user(db, email, email.split("@")[0], auth.hash_password(password))
    if org_id:
        db.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (?,?,?)", (org_id, uid, role))
        return core.actor_for(db, uid, org_id)
    return uid


@pytest.fixture
def team(db):
    """Two organizations with members of different roles."""
    owner_id = make_user(db, "owner@a.test")
    org_a = core.create_org(db, "Org A", owner_id)
    owner = core.actor_for(db, owner_id, org_a)
    member = make_user(db, "member@a.test", org_a)
    reviewer = make_user(db, "reviewer@a.test", org_a)
    outsider_id = make_user(db, "owner@b.test")
    org_b = core.create_org(db, "Org B", outsider_id)
    outsider = core.actor_for(db, outsider_id, org_b)
    pa = core.create_project(db, owner, "Alpha")
    core.set_project_member(db, owner, pa, member.user_id, "contributor")
    core.set_project_member(db, owner, pa, reviewer.user_id, "reviewer")
    pb = core.create_project(db, outsider, "Bravo")
    return {"owner": owner, "member": member, "reviewer": reviewer, "outsider": outsider, "pa": pa, "pb": pb, "org_a": org_a, "org_b": org_b}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture
def server(tmp_path):
    """Start a real HTTP server around the app. Usage: url, app = server(edition='selfhost', ...)."""
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer

    from decision_ledger.web.app import App

    class TServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    started = []

    def start(**overrides):
        cfg = config.load(db_path=str(tmp_path / f"srv-{len(started)}.sqlite3"), **overrides)
        assert not cfg.validate(), cfg.validate()
        app = App(cfg)
        port = free_port()
        httpd = make_server("127.0.0.1", port, app, server_class=TServer, handler_class=_Quiet)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        started.append(httpd)
        return f"http://127.0.0.1:{port}", app

    yield start
    for h in started:
        h.shutdown()
        h.server_close()
