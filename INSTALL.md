# Install Hard Decision (instructions for a coding agent)

You are a coding agent (Claude Code, Codex or similar) and your user asked you to install Hard Decision in the project you
are working in. Follow these steps in order. They are safe to run again: every step checks before it changes anything.

**What you are installing.** Hard Decision keeps the decisions a person makes while working with a coding agent ("from now
on use pnpm", "never add an ORM"). A person approves each one, and approved decisions are added to the context of every new
agent session in the project. It runs on the user's computer; this install uploads nothing.

**Three rules for you:**

1. **Never approve, reject, edit or delete a decision for the user**, now or in later sessions, unless they name the
   decision and ask you to. The product only works if a person does the reviewing.
2. **Do not run `hard-decision serve` yourself.** It runs until stopped and would block you. Give the user the command.
3. If a step fails and its fix is not listed here, stop and show the user the command and its output. Do not improvise
   another way to install.

## 1. Check Python

```bash
python3 --version
```

It must be 3.10 or newer. If it is older or missing, stop and tell the user; do not install Python for them.

## 2. Install the command (skip if it is already there)

```bash
command -v hard-decision || ls ~/.hard-decision/bin/hard-decision
```

If either prints a path, the tool is installed: go to step 3 and use that path wherever these steps say `hard-decision`.

Otherwise install it with the first of these that exists on the computer:

```bash
uv tool install hard-decision
```

```bash
pipx install hard-decision
```

```bash
python3 -m venv ~/.hard-decision && ~/.hard-decision/bin/pip install hard-decision
```

The package name on PyPI is exactly `hard-decision`. Do not install `decision-ledger`: that is an unrelated project.

After the third one the command is `~/.hard-decision/bin/hard-decision`; use that full path in the steps below. Do not
edit the user's shell profile to change `PATH`.

Check it:

```bash
hard-decision --version
```

## 3. Set up this project

Run this from the project's root folder (the one that holds `.git`, if it is a git repository):

```bash
hard-decision setup
```

It creates a project named after the folder, writes `.hard-decision.json` there, adds session hooks for the agents found
on this computer (Claude Code in `.claude/settings.local.json`, Codex in `~/.codex/hooks.json`), and turns on suggestions
from finished sessions. Those suggestions are found by reading each finished conversation on this computer; nothing is
sent anywhere. If the user said they do not want that, run `hard-decision setup --no-capture` instead.

If the folder is already linked, `setup` reuses the existing project and does not duplicate hooks.

## 4. Keep machine-specific files out of git

Only if the project is a git repository. These files hold paths from this computer and should not be committed (the
second line also covers the backup copy `setup` keeps of the settings file it changed):

```bash
git check-ignore -q .hard-decision.json || echo ".hard-decision.json" >> .gitignore
git check-ignore -q .claude/settings.local.json.bak || echo ".claude/settings.local.json*" >> .gitignore
```

Do not commit anything. Mention the `.gitignore` change in your final message if you made one.

## 5. Verify

```bash
hard-decision doctor
```

The output must show a `Link:` line pointing at this folder and at least one hook that is not `not installed`.

Then check the hook itself answers. Use `codex` in place of `claude` if only Codex is installed:

```bash
echo "{\"cwd\": \"$PWD\", \"source\": \"startup\"}" | hard-decision hook claude
```

It must print one line of JSON containing `additionalContext`. On a new project the text says there are no approved
decisions yet. That is correct.

## 6. Tell the user

Finish with a short message that says, in your own words:

- Hard Decision is installed and this folder is set up, with the project name `setup` printed.
- **It starts working in the next agent session, not this one.** Claude Code may ask once to review the new hooks in
  `/hooks`; Codex asks them to trust the hooks there.
- When a session ends, sentences that look like decisions are saved as suggestions. Nothing reaches an agent until they
  approve it.
- To review suggestions they run this themselves, and it opens in their browser:

  ```bash
  hard-decision serve --open
  ```

  (Give the full path from step 2 if the command is not on their `PATH`.)
- Any change you made to `.gitignore`.

## If the user wants a team server instead

If they gave you a project address on a Hard Decision server (for example `https://ledger.example.com/p/checkout-service`),
do steps 1 and 2, then ask **them** to run this in the project folder. It asks for a token, which they create on that
project's Connect page and should paste into the command, not into this conversation:

```bash
hard-decision connect https://ledger.example.com/p/checkout-service
```

Then do steps 4 to 6. On a team server, sentences that look like decisions are sent to that server as suggestions, with
secrets removed; the rest of each conversation stays on the computer. Say so in your final message.

## Removing it

```bash
hard-decision uninstall claude --scope local
hard-decision uninstall codex --scope user
```

Then delete `.hard-decision.json`. The decisions stay in `~/.local/share/hard-decision/ledger.sqlite3` until the user
deletes that file.
