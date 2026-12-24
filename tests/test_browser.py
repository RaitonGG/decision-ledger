"""Browser tests (Playwright/Chromium): end-to-end workflow on desktop and mobile, keyboard use, accessibility basics."""
import re

import pytest

from conftest import FIXTURES

pw = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.browser

A11Y_JS = """() => {
  const problems = [];
  for (const el of document.querySelectorAll('input:not([type=hidden]), select, textarea')) {
    const id = el.id;
    const labelled = (id && document.querySelector(`label[for="${id}"]`)) || el.closest('label') || el.getAttribute('aria-label');
    if (!labelled) problems.push('unlabelled ' + el.outerHTML.slice(0, 80));
  }
  for (const el of document.querySelectorAll('button, a[href]')) {
    const name = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();  // textContent: inside a closed <details>
    if (!name) problems.push('unnamed control ' + el.outerHTML.slice(0, 80));
  }
  if (!document.querySelector('main')) problems.push('no main landmark');
  if (!document.documentElement.lang) problems.push('no lang');
  if (document.querySelectorAll('h1').length !== 1) problems.push('h1 count ' + document.querySelectorAll('h1').length);
  const ids = [...document.querySelectorAll('[id]')].map(e => e.id);
  const dup = ids.filter((x, i) => ids.indexOf(x) !== i);
  if (dup.length) problems.push('duplicate ids ' + dup.join(','));
  return problems;
}"""

OVERFLOW_JS = "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        import glob, os
        exe = os.environ.get("DL_TEST_CHROMIUM")
        try:
            b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        except Exception:
            # Fall back to any Chromium already in the Playwright cache (no download).
            found = sorted(glob.glob(os.path.expanduser(
                "~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/*.app/Contents/MacOS/*"))
                + glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
            if not found:
                pytest.skip("No Chromium available; run `playwright install chromium`")
            b = p.chromium.launch(executable_path=found[-1])
        yield b
        b.close()


def check_page(page):
    problems = page.evaluate(A11Y_JS)
    assert problems == [], f"{page.url}: {problems}"


def admin_session(server, browser, **ctx):
    url, app = server(edition="selfhost")
    context = browser.new_context(**ctx)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(url + "/")
    page.get_by_label("Setup token").fill(app.setup_token)
    page.get_by_label("Your name").fill("Ada Admin")
    page.get_by_label("Email").fill("ada@team.test")
    page.get_by_label("Password").fill("correct horse battery")
    page.get_by_label("Organization name").fill("Team")
    page.get_by_role("button", name="Create administrator").click()
    page.wait_for_url(url + "/")
    return url, page, errors


def test_desktop_end_to_end_workflow(server, browser, tmp_path):
    url, page, errors = admin_session(server, browser, viewport={"width": 1280, "height": 900})
    check_page(page)
    assert page.get_by_role("heading", name="Start with one codebase").is_visible()  # a new team is told what to do first
    page.goto(url + "/projects/new")
    page.get_by_label("Project name").fill("Checkout service")
    page.get_by_label("Description").fill("Payments API")
    page.get_by_role("button", name="Create project").click()
    page.wait_for_url(re.compile(r".*/p/checkout-service$"))
    assert page.get_by_role("heading", name="Get this project going").is_visible()
    check_page(page)

    # Manual decision
    page.get_by_role("link", name="Add a decision").click()
    check_page(page)
    page.get_by_role("textbox", name="Decision", exact=True).fill("Deploy only from the main branch")
    page.get_by_label("Source reference").fill("Team meeting 2026-12-10")
    page.get_by_role("button", name="Add for review").click()
    page.get_by_text("Pending review. Agents do not receive it").wait_for()
    assert page.get_by_text("Source unverified").first.is_visible()
    check_page(page)

    # Import a conversation
    page.goto(url + "/p/checkout-service/import")
    check_page(page)
    page.get_by_label("Transcript file").set_input_files(str(FIXTURES / "claude_code_session.jsonl"))
    page.get_by_role("button", name="Scan for decisions").click()
    page.get_by_text(re.compile(r"suggestion\(s\) added for review")).wait_for()
    assert page.get_by_text("Never add an ORM to this project.").first.is_visible()
    check_page(page)

    # Approve one suggestion from the list, reject another
    page.get_by_role("button", name=re.compile(r"Approve decision \d+")).first.click()
    page.get_by_text(re.compile(r"approved — agents will receive it")).wait_for()
    page.get_by_role("button", name=re.compile(r"Reject decision \d+")).first.click()
    page.get_by_text(re.compile(r"rejected\.")).wait_for()

    # Search
    page.get_by_label("Search decisions").fill("ORM")
    page.get_by_role("button", name="Search").click()
    assert page.get_by_text("Never add an ORM to this project.").first.is_visible()

    # Approved items appear in the agent preview, others do not
    page.goto(url + "/p/checkout-service/agents")
    check_page(page)
    preview = page.locator("pre.preview").inner_text()
    assert "approved decision(s)" in preview and "Deploy only from the main branch" not in preview

    # Edit an approved decision -> back to review and out of the preview
    page.goto(url + "/p/checkout-service?view=approved")
    page.locator(".dcard .dtext a").first.click()
    approved_text = page.locator(".bigtext").inner_text()
    page.get_by_role("link", name="Edit").click()
    assert page.get_by_text("Saving a change sends it back to review").is_visible()
    page.get_by_role("textbox", name="Decision", exact=True).fill(approved_text + " (revised)")
    page.get_by_role("button", name="Save and send to review").click()
    page.get_by_text("Pending review. Agents do not receive it").wait_for()
    page.goto(url + "/p/checkout-service/agents")
    assert "(revised)" not in page.locator("pre.preview").inner_text()

    # Archive then delete with confirmation
    page.goto(url + "/p/checkout-service?view=review")
    page.locator(".dcard .dtext a").first.click()
    page.get_by_role("button", name="Archive").click()
    page.get_by_text("Archived. Agents do not receive archived decisions.").wait_for()
    page.get_by_role("link", name="Delete").click()
    check_page(page)
    page.get_by_role("button", name="Delete permanently").click()
    page.wait_for_url(re.compile(r".*/p/checkout-service$"))

    # Organization, invites, token creation
    page.goto(url + "/org")
    check_page(page)
    page.get_by_role("button", name="Create invitation link").click()
    assert "/invite/" in page.locator("code.token").inner_text()
    page.goto(url + "/p/checkout-service/agents")
    check_page(page)
    page.screenshot(path=str(Path_out("connect.png")), full_page=True)
    page.get_by_role("button", name="Create token").click()
    assert page.locator("code.token").inner_text().startswith("dlt_")
    check_page(page)
    page.goto(url + "/p/checkout-service/settings")
    check_page(page)
    assert errors == [], errors


def test_mobile_layout(server, browser):
    url, page, errors = admin_session(server, browser, viewport={"width": 375, "height": 812}, is_mobile=True, has_touch=True,
                                      device_scale_factor=2)
    page.get_by_label("Project name").fill("Mobile project with a fairly long name to wrap")  # the first-project form on the home page
    page.get_by_role("button", name="Create project").click()
    page.get_by_role("link", name="Add a decision").click()
    page.get_by_role("textbox", name="Decision", exact=True).fill("A very long decision " + "word " * 60)
    page.get_by_label("Source reference").fill("https://example.com/" + "x" * 150)
    page.get_by_role("button", name="Add for review").click()
    page.get_by_text("Pending review. Agents do not receive it").wait_for()
    for path in ("/", "/p/mobile-project-with-a-fairly-long-name-to-wrap", "/d/1", "/p/mobile-project-with-a-fairly-long-name-to-wrap/agents",
                 "/p/mobile-project-with-a-fairly-long-name-to-wrap/import", "/org", "/account"):
        page.goto(url + path)
        assert page.evaluate(OVERFLOW_JS) <= 1, f"horizontal overflow on {path}"
        check_page(page)
    page.goto(url + "/p/mobile-project-with-a-fairly-long-name-to-wrap")
    btn = page.get_by_role("button", name=re.compile("Approve decision")).first
    box = btn.bounding_box()
    assert box and box["height"] >= 32 and box["x"] + box["width"] <= 375  # reachable touch target
    btn.tap()
    page.get_by_text(re.compile("approved — agents will receive it")).wait_for()
    page.screenshot(path=str(Path_out("mobile-project.png")), full_page=True)
    assert errors == []


def Path_out(name):
    from pathlib import Path
    d = Path(__file__).resolve().parent.parent / "docs" / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def test_keyboard_only_review(server, browser):
    url, page, errors = admin_session(server, browser, viewport={"width": 1280, "height": 900})
    page.goto(url + "/projects/new")
    page.get_by_label("Project name").fill("Keys")
    page.keyboard.press("Enter")
    page.wait_for_url(re.compile(r".*/p/keys$"))
    page.goto(url + "/p/keys/new")
    page.get_by_role("textbox", name="Decision", exact=True).focus()
    page.keyboard.type("Keyboard decision")
    page.keyboard.press("Tab")  # rationale
    page.keyboard.press("Tab")  # source
    page.keyboard.type("Keyboard source")
    page.keyboard.press("Tab")  # excerpt
    page.keyboard.press("Tab")  # submit
    assert page.evaluate("document.activeElement.textContent") == "Add for review"
    page.keyboard.press("Enter")
    page.get_by_text("Pending review. Agents do not receive it").wait_for()

    page.goto(url + "/p/keys")
    # First Tab reaches the skip link, which moves focus to main content.
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.className") == "skip"
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "main"
    # Tab until the Approve button and press it.
    for _ in range(40):
        page.keyboard.press("Tab")
        label = page.evaluate("document.activeElement.getAttribute('aria-label') || ''")
        if label.startswith("Approve decision"):
            break
    else:
        pytest.fail("Approve button not reachable by keyboard")
    outline = page.evaluate("getComputedStyle(document.activeElement).outlineStyle")
    assert outline != "none", "focused control has no visible focus indicator"
    page.keyboard.press("Enter")
    page.get_by_text(re.compile("approved — agents will receive it")).wait_for()
    assert page.locator('[role="status"]').count() >= 1
    assert errors == []


def test_front_page_for_signed_out_visitors(server, browser):
    url, page, errors = admin_session(server, browser, viewport={"width": 1280, "height": 860})
    page.get_by_role("button", name="Sign out").click()
    page.goto(url + "/")
    assert page.get_by_role("heading", name="How a team uses it").is_visible()
    check_page(page)
    page.screenshot(path=str(Path_out("front-page.png")))
    page.set_viewport_size({"width": 375, "height": 812})
    assert page.evaluate(OVERFLOW_JS) <= 1
    page.get_by_role("link", name="Sign in").first.click()
    page.wait_for_url(re.compile(r".*/login$"))
    check_page(page)
    assert errors == []


def test_screenshots_for_docs(server, browser):
    url, page, _ = admin_session(server, browser, viewport={"width": 1280, "height": 860})
    page.goto(url + "/projects/new")
    page.get_by_label("Project name").fill("Checkout service")
    page.get_by_role("button", name="Create project").click()
    page.goto(url + "/p/checkout-service/import")
    page.get_by_label("Transcript file").set_input_files(str(FIXTURES / "claude_code_session.jsonl"))
    page.get_by_role("button", name="Scan for decisions").click()
    page.get_by_text(re.compile("suggestion")).first.wait_for()
    page.screenshot(path=str(Path_out("review-queue.png")))
    page.locator(".dcard .dtext a").first.click()
    page.screenshot(path=str(Path_out("decision-detail.png")), full_page=True)


def test_skills_page_layout_and_choice(server, browser, tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    lines = "\n".join(f"{i}. Step {i}." for i in range(1, 60))
    for name, desc, body in [
            ("docx", "Use when the user wants to create, read or edit Word documents (.docx), tracked changes or comments.", lines),
            ("word-documents", "Create and edit Word documents (.docx) with comments and tracked changes.", "1. Write the document."),
            ("release-notes", "Write release notes from merged pull requests.", "1. List the pull requests.")]:
        d = home / ".claude" / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n")
    url, app = server(edition="local")
    page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
    errors = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(f"{url}/local-login?token={app.local_login_token}")
    page.goto(url + "/projects/new")
    page.get_by_label("Project name").fill("Checkout service")
    page.get_by_role("button", name="Create project").click()
    page.goto(url + "/p/checkout-service/skills")
    check_page(page)
    page.screenshot(path=str(Path_out("skills.png")))
    repo = home / "checkout-service"
    for place, body in ((".agents", "old"), (".claude", "new")):
        d = repo / place / "skills" / "payments-testing"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: payments-testing\ndescription: Water plants.\n---\n{body}\n")
    app._connections = lambda a, p: [{"id": None, "name": str(repo), "slug": p["slug"], "agents": {"Codex"}, "last_used_at": 1,
                                      "user_name": "", "scope": "local"}]
    page.goto(url + "/p/checkout-service/skills/share?skill=release-notes")
    check_page(page)
    page.get_by_role("button", name="Add to project").click()
    page.get_by_text("is in the project for Codex and Claude Code").wait_for()
    check_page(page)
    page.locator("#project-skills").screenshot(path=str(Path_out("project-skills.png")))
    for width in (375, 320):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate(OVERFLOW_JS) <= 0
    page.get_by_role("button", name="Use docx").click()
    page.get_by_text("Agents will be told to use docx").wait_for()
    check_page(page)
    assert errors == []
