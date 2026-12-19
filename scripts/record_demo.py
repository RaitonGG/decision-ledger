"""Record docs/demo.gif: a short walk through the review flow, on a throwaway ledger.

    python scripts/record_demo.py            # needs: pip install -e ".[dev]", playwright install chromium, ffmpeg

Nothing here touches your own ledger or agent settings: the ledger, the linked folder and the example
Claude Code session all live in a temporary directory. The last scene shows the real output of the
SessionStart hook for that folder, which is what Claude Code adds to the start of a new session.
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "demo.gif"
W, H = 1120, 700

# An example session: what a person might say to Claude Code over an afternoon.
SESSION = [
    ("user", "Let's add the refunds endpoint to the shop API."),
    ("assistant", "I'll add POST /refunds using the existing payments client."),
    ("user", "From now on, all money amounts are integer cents, never floats."),
    ("assistant", "Understood. I'll store amount_cents as an integer."),
    ("user", "We decided to keep PostgreSQL 16 as the only database; don't add Redis for caching."),
    ("assistant", "Okay, I'll cache in-process instead."),
    ("user", "Refunds must go through the Stripe test keys in development, never the live ones."),
    ("user", "Actually, just do not delete."),
    ("user", "Always write a migration for schema changes instead of editing the tables by hand."),
    ("user", "Why did you rename the handler?"),
    ("user", "Don't touch the checkout page today, I'm demoing it to a client at 3pm."),
]

# Set through element.style: the app's Content-Security-Policy blocks injected <style> elements.
CAPTION_STYLE = {"position": "fixed", "left": "50%", "bottom": "22px", "transform": "translateX(-50%)", "zIndex": "99999",
                 "background": "rgba(15,17,21,.94)", "color": "#fff", "font": "600 19px/1.35 -apple-system,system-ui,sans-serif",
                 "padding": "12px 22px", "borderRadius": "10px", "boxShadow": "0 6px 24px rgba(0,0,0,.45)",
                 "maxWidth": "88%", "textAlign": "center", "border": "1px solid rgba(255,255,255,.15)"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_session(path: Path, cwd: Path) -> None:
    lines = []
    for i, (role, text) in enumerate(SESSION):
        lines.append({"type": role, "uuid": f"m{i}", "sessionId": "3f2a9c1e-demo", "cwd": str(cwd),
                      "timestamp": f"2026-12-19T14:{10 + i:02d}:00Z",
                      "message": {"role": role, "content": text if role == "user" else [{"type": "text", "text": text}]}})
    path.write_text("\n".join(json.dumps(l) for l in lines) + "\n")


def main() -> None:
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is needed to make the GIF.")
    tmp = Path(tempfile.mkdtemp(prefix="dl-demo-"))
    env = {**os.environ, "DL_DB": str(tmp / "ledger.sqlite3"), "XDG_CACHE_HOME": str(tmp / "cache"),
           "XDG_DATA_HOME": str(tmp / "data"), "DL_EDITION": "local"}
    run = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decision_ledger", *a], env=env, check=True,
                                          capture_output=True, text=True, **kw)
    folder = tmp / "shop-api"
    folder.mkdir()
    run("setup", "--root", str(folder), "--name", "shop-api", "--agent", "claude")
    transcript = tmp / "3f2a9c1e-demo.jsonl"
    write_session(transcript, folder)
    # The session that produced the transcript started with the hook, as a real one would.
    run("hook", "claude", input=json.dumps({"cwd": str(folder), "hook_event_name": "SessionStart", "source": "startup"}))
    run("capture-worker", "--slug", "shop-api", "--org-slug", "", "--transcript", str(transcript))

    port = free_port()
    server = subprocess.Popen([sys.executable, "-m", "decision_ledger", "serve", "--port", str(port)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    login = None
    deadline = time.time() + 20
    while time.time() < deadline and not login:
        line = server.stdout.readline()
        m = re.search(r"(http://127\.0\.0\.1:\d+/local-login\?token=\S+)", line or "")
        login = m.group(1) if m else None
    if not login:
        server.kill()
        sys.exit("The server did not print a sign-in link.")
    base = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception:  # fall back to a Chromium already in the Playwright cache, as the browser tests do
                import glob
                found = sorted(glob.glob(os.path.expanduser(
                    "~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/*.app/Contents/MacOS/*"))
                    + glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
                if not found:
                    raise
                browser = p.chromium.launch(executable_path=found[-1])
            ctx = browser.new_context(viewport={"width": W, "height": H}, color_scheme="dark",
                                      record_video_dir=str(tmp / "video"), record_video_size={"width": W, "height": H})
            page = ctx.new_page()
            page.on("dialog", lambda d: d.accept())

            def caption(text: str, wait: float = 2.2) -> None:
                page.evaluate("""([style, text]) => {
                    let c = document.getElementById('demo-caption');
                    if (!c) { c = document.createElement('div'); c.id = 'demo-caption'; Object.assign(c.style, style);
                              document.body.appendChild(c); }
                    c.textContent = text;
                }""", [CAPTION_STYLE, text])
                page.wait_for_timeout(int(wait * 1000))

            page.goto(login)
            page.goto(f"{base}/p/shop-api")
            caption("After a Claude Code session, its decisions show up here as suggestions", 3.2)
            caption("Questions and vague replies (“Actually, just do not delete.”) were left out", 2.8)

            first = page.locator(".dcard a[href^='/d/']").first
            first.hover()
            page.wait_for_timeout(500)
            first.click()
            page.wait_for_load_state()
            page.get_by_role("heading", name="Sources").scroll_into_view_if_needed()
            page.mouse.wheel(0, 260)
            page.wait_for_timeout(400)
            caption("Each one links back to the exact message it came from", 3.4)
            page.go_back()
            page.wait_for_load_state()

            boxes = page.locator("input.dsel")
            caption("Tick the real decisions…", 0.8)
            for i in range(min(4, boxes.count())):
                boxes.nth(i).check()
                page.wait_for_timeout(450)
            page.wait_for_timeout(600)
            page.get_by_role("button", name="Approve selected").click()
            page.wait_for_load_state()
            caption("…and approve them. Only approved decisions are given to agents", 3.0)

            reject = page.get_by_role("button", name=re.compile(r"^Reject all \d+ shown"))
            if reject.count():
                reject.click()
                page.wait_for_load_state()
                caption("Reject the rest. Rejected ideas are not suggested again", 2.6)

            # The last scene: what the SessionStart hook really prints for that folder.
            out = subprocess.run([sys.executable, "-m", "decision_ledger", "hook", "claude"], env=env, check=True,
                                 capture_output=True, text=True,
                                 input=json.dumps({"cwd": str(folder), "hook_event_name": "SessionStart", "source": "startup"}))
            ctx_text = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
            ctx_text = ctx_text.replace(str(tmp), "~")
            page.goto("about:blank")  # a blank page, free of the app's Content-Security-Policy
            page.set_content(f"""<!doctype html><html><body style="margin:0;background:#0d1016;color:#d6deeb;
              font:15px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace">
              <div style="padding:18px 26px;border-bottom:1px solid #222a36;color:#8b97a8">
                ~/code/shop-api — <b style="color:#e6edf3">claude</b> · new session</div>
              <pre style="white-space:pre-wrap;margin:0;padding:20px 26px">{html.escape(ctx_text)}</pre></body></html>""")
            caption("The next Claude Code or Codex session in that folder starts with them", 5.0)

            video = page.video.path()
            ctx.close()
            browser.close()
    finally:
        server.terminate()

    palette = tmp / "palette.png"
    vf = "fps=12,scale=900:-1:flags=lanczos"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", video, "-vf", f"{vf},palettegen=stats_mode=diff", str(palette)], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", video, "-i", str(palette), "-lavfi",
                    f"{vf}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle", str(OUT)], check=True)
    shutil.copy(video, tmp / "demo.webm")
    print(f"Wrote {OUT} ({OUT.stat().st_size // 1024} KB). Video and ledger kept in {tmp}")


if __name__ == "__main__":
    main()
