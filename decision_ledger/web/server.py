"""Run the web app. Uses waitress when installed (container), otherwise a threaded stdlib server."""
from __future__ import annotations

import os
import socketserver
import sys
import threading
import time
import webbrowser
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from .. import core
from ..db import backup as db_backup, connect
from .app import App


class _ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):  # do not log query strings (they may carry the local sign-in token)
        sys.stderr.write(f"{self.address_string()} {self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}\n")


def list_backups(cfg) -> list[dict]:
    if not cfg.backup_dir or not os.path.isdir(cfg.backup_dir):
        return []
    out = [{"name": p.name, "path": str(p), "bytes": p.stat().st_size, "modified": int(p.stat().st_mtime)}
           for p in Path(cfg.backup_dir).glob("ledger-*.sqlite3")]
    return sorted(out, key=lambda b: -b["modified"])


def run_backup(cfg) -> dict:
    if not cfg.backup_dir:
        raise RuntimeError("DL_BACKUP_DIR is not set")
    info = db_backup(cfg.db_path, os.path.join(cfg.backup_dir, f"ledger-{time.strftime('%Y%m%d-%H%M%S')}.sqlite3"))
    for old in list_backups(cfg)[cfg.backup_keep:]:
        os.remove(old["path"])
    return info


def _maintenance(cfg, stop: threading.Event):
    last_backup = 0.0
    while not stop.wait(60):
        try:
            db = connect(cfg.db_path)
            core.purge_expired(db)
            db.close()
            if cfg.backup_interval_hours and cfg.backup_dir and time.time() - last_backup >= cfg.backup_interval_hours * 3600:
                info = run_backup(cfg)
                last_backup = time.time()
                print(f"[decision-ledger] backup written {info['path']}", file=sys.stderr)
        except Exception as e:  # keep serving
            print(f"[decision-ledger] maintenance error: {e}", file=sys.stderr)


def build(cfg):
    problems = cfg.validate()
    if problems:
        raise SystemExit("Configuration problems:\n  - " + "\n  - ".join(problems))
    return App(cfg)


def _port_free(host: str, port: int) -> bool:
    import socket
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(fam, socket.SOCK_STREAM) as s:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def choose_port(host: str, port: int | None, edition: str) -> int:
    """Use the requested port, or 8765. The local edition moves to the next free port if the default is taken."""
    explicit = port or os.environ.get("DL_PORT") or os.environ.get("PORT")
    wanted = int(explicit or 8765)
    if _port_free(host, wanted):
        return wanted
    if not explicit and edition == "local":
        for p in range(wanted + 1, wanted + 20):
            if _port_free(host, p):
                print(f"Port {wanted} is in use by another program; using {p} instead.", flush=True)
                return p
    raise SystemExit(f"Port {wanted} is already in use by another program. Start with another port, "
                     f"for example: decision-ledger serve --port {wanted + 1}")


def serve(cfg, host: str | None = None, port: int | None = None, open_browser: bool = False):
    app = build(cfg)
    host = host or (os.environ.get("DL_HOST") or ("127.0.0.1" if cfg.edition == "local" else "0.0.0.0"))
    if cfg.edition == "local" and host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("The local edition has a single built-in user and must listen on localhost only.")
    port = choose_port(host, port, cfg.edition)
    stop = threading.Event()
    threading.Thread(target=_maintenance, args=(cfg, stop), daemon=True).start()
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"Decision Ledger ({cfg.edition}) on http://{shown}:{port}  database: {cfg.db_path}", flush=True)
    if cfg.edition == "local":
        url = f"http://{shown}:{port}/local-login?token={app.local_login_token}"
        print(f"Open this private link to sign in (valid while this process runs):\n  {url}", flush=True)
        if open_browser:
            webbrowser.open(url)
    elif app.needs_setup():
        if cfg.setup_token:
            print("First run: open /setup and enter the token from DL_SETUP_TOKEN.", flush=True)
        else:
            print(f"First run: open /setup and use setup token: {app.setup_token}", flush=True)
    try:
        import waitress  # type: ignore
        # Forwarded headers are interpreted by the app itself, only when DL_TRUST_PROXY=1.
        waitress.serve(app, host=host, port=port, threads=8, ident="decision-ledger")
    except ImportError:
        pass
    else:
        stop.set()
        return
    try:
        with make_server(host, port, app, server_class=_ThreadingWSGIServer, handler_class=_QuietHandler) as httpd:
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        stop.set()
