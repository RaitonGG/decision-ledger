# Hard Decision

*Formerly called Decision Ledger. Setups made under the old name keep working; see [Renamed from Decision Ledger](#renamed-from-decision-ledger).*

Hard Decision records the decisions behind a software project, keeps a link to where each was made, and asks a person to approve each one. Approved decisions are added to the context of Claude Code and Codex sessions.

- Every decision has a source reference. The interface states whether that source could be checked.
- **Only approved decisions are given to agents.** Editing an approved decision, or adding a source to it, sends it back to review. It is not given to agents again until someone approves the new revision.
- Decisions can be found automatically in conversations you import, and, if it is switched on for a project, in finished Claude Code and Codex sessions, on your own computer or on a team server. Those come in as **suggestions**, kept separate from approved decisions.
- On your own computer, it also shows which [skills](#skills-that-do-the-same-job) your agents use, points out the ones that do the same job, and recommends one. You pick.
- Approved decisions are not a guarantee. An agent can still ignore or misread them.

There are three editions, all built from this one codebase:

| Edition | For | Accounts | Billing |
|---|---|---|---|
| `local` (default) | One person on one machine | A single built-in user, reached by a private sign-in link | None |
| `selfhost` | A team on its own server, e.g. a Hostinger VPS | Accounts, invitations, project roles | None. It never needs our subscription. |
| `hosted` | A team service run by the owner | Sign-up, organizations, project roles | Optional Stripe subscription. It is off unless configured. |

> **License: [GNU AGPL-3.0](LICENSE), with a [commercial license](COMMERCIAL-LICENSE.md) available.** You may use, change and share Hard Decision for free, including at work. If you distribute it, or run a changed version as a service for others, you must publish your full source under AGPL-3.0. Companies that can't or won't do that can buy a commercial license instead. See [License](#license).

---

## Contents

1. [Quick start (local)](#quick-start-local)
2. [Using the ledger](#using-the-ledger)
3. [Claude Code and Codex](#claude-code-and-codex)
4. [Importing conversations and finding decisions](#importing-conversations-and-finding-decisions)
5. [Skills that do the same job](#skills-that-do-the-same-job)
6. [Self-hosting (Docker, Hostinger)](#self-hosting-docker-hostinger)
7. [Hosted team edition and billing](#hosted-team-edition-and-billing)
8. [Configuration reference](#configuration-reference)
9. [Backup, restore and updates](#backup-restore-and-updates)
10. [Upgrading from the v1 prototype](#upgrading-from-the-v1-prototype) and [Renamed from Decision Ledger](#renamed-from-decision-ledger)
11. [Architecture](#architecture)
12. [Security and privacy](#security-and-privacy)
13. [Operating costs and unknowns](#operating-costs-and-unknowns)
14. [Tests](#tests)
15. [What is verified and what is not](#what-is-verified-and-what-is-not)
16. [License](#license)

---

## Quick start (local)

**The short way: ask your agent.** Open Claude Code or Codex in your project and give it this:

```text
Install Hard Decision in this project. Follow https://raw.githubusercontent.com/RaitonGG/hard-decision/main/INSTALL.md step by step, then tell me what you did.
```

[`INSTALL.md`](INSTALL.md) is written for the agent. It installs the command, sets up the folder, keeps the machine-specific files out of git, checks that the hook answers, and tells you how to review. It is told never to approve a decision for you. Hard Decision starts working in your next session.

**By hand:**

You need Python 3.10 or newer (tested on 3.13 and 3.14). The core has no dependencies.

**1. Install:**

```bash
pipx install hard-decision
```

[pipx](https://pipx.pypa.io/) installs a Python program in its own folder and puts its command on your `PATH` (on macOS: `brew install pipx`, then `pipx ensurepath`). Without pipx:

```bash
python3 -m venv ~/.hard-decision && ~/.hard-decision/bin/pip install hard-decision
```

Then use `~/.hard-decision/bin/hard-decision`, or add `~/.hard-decision/bin` to your `PATH`. From a checkout, `pip install .` works too. The package on PyPI is [`hard-decision`](https://pypi.org/project/hard-decision/); `decision-ledger` there is an unrelated project.

**Where the `hard-decision` command comes from:** the package declares a command-line entry point in `pyproject.toml`. Installing it writes a small launcher called `hard-decision` into the install's `bin` folder. Once that folder is on your `PATH`, the command works in any terminal. Update with `pipx upgrade hard-decision` (or `~/.hard-decision/bin/pip install --upgrade hard-decision`).

**2. Set up the code folder you work on with Claude Code or Codex:**

```bash
cd /path/to/your/code
hard-decision setup
```

This one command:

- creates a project named after the folder (or use `--name "My project"` for an existing one);
- links the folder to it (`.hard-decision.json`);
- adds the hooks for every agent found on this computer: Claude Code in `.claude/settings.local.json`, Codex in `~/.codex/hooks.json`;
- turns on **suggestions from finished sessions** for the project (add `--no-capture` to leave them off).

**3. Work as usual.** Each new session in that folder starts with the project's approved decisions. When a session ends, or its conversation is compacted, Hard Decision reads that conversation on your computer and adds anything that looks like a decision ("we decided…", "from now on…", "don't use…") as a suggestion.

**4. Now and then, review:**

```bash
hard-decision serve --open
```

Approve the suggestions that are real decisions and reject the rest; tick several and use **Approve selected**, **Reject selected** or **Reject all shown** to go faster. Only approved decisions reach the agent. Rejected suggestions, and close variants of them, are not suggested again.

The server listens on `127.0.0.1:8765` only (or the next free port if that one is taken). It prints a private sign-in link that works only while that process runs. Requests that arrive with a different `Host` header are refused, which blocks DNS-rebinding attacks.

The ledger is kept in `~/.local/share/hard-decision/ledger.sqlite3`. To use another path, set `DL_DB` or pass `--db`.

Everything in the web interface is also available on the command line:

```bash
hard-decision init-project "Checkout service"
hard-decision --project checkout-service add "Use PostgreSQL 16 for the main database" --source "Kickoff call 2026-12-10"
hard-decision --project checkout-service list --status pending
hard-decision --project checkout-service approve 1
hard-decision --project checkout-service export --format markdown
```

Run `hard-decision --help` to see every command. Running `python -m hard_decision` does the same thing.

## Using the ledger

**Projects.** Each project has its own decisions, members, retention setting and AI setting.

**Decision states:**

| State | Meaning | Given to agents? |
|---|---|---|
| Suggested | Found by an import; nobody has reviewed it | No |
| Pending | Added by hand, or edited since it was approved | No |
| Approved | A person approved this exact revision | **Yes** |
| Rejected | Reviewed and turned down | No |
| Archived (flag) | Hidden from the active lists | No, even if approved |

- **Actions:** create, review, approve, edit, reject, search (text, sources and excerpts), archive and unarchive, delete (permanent, after a confirmation page). The same actions exist in the web interface and the CLI.
- **History:** every change is kept as a revision, with who made it and when.
- **Optional second reviewer:** a project setting can require that the person who approves a decision is not its last editor.

**Sources.** Every decision needs at least one source reference. Each source has one of four verification states:

- **Verified:** the referenced line of a local transcript still contains the same message. This is checked by comparing a SHA-256 hash.
- **Changed:** the file is there, but that message is different now.
- **Unavailable:** the file is gone or can't be read.
- **Unverified:** the source was typed by hand, uploaded through the browser, or migrated from v1. These can't be checked automatically, and the interface says so.

Use **Re-check source** to run the check again.

**Roles.** Organization roles are owner, admin and member. Project roles:

| Role | Can |
|---|---|
| Viewer | Read |
| Contributor | Add and edit; changes go to review |
| Reviewer | Approve and reject |
| Maintainer | Manage settings and members |

Organization owners and admins act as maintainers on every project.

## Claude Code and Codex

Hard Decision uses only hooks that both agents document:

| Hook | What Hard Decision does |
|---|---|
| `SessionStart` | Prints the linked project's approved decisions; the agent adds them to its context. |
| `SessionEnd`, `PreCompact` | If the project has suggestions from sessions switched on, starts a background scan of the session's transcript (`transcript_path` in the hook input). Prints nothing. |

`hard-decision setup` installs all three. To do it step by step instead:

```bash
cd /path/to/your/repo
hard-decision link checkout-service                     # writes .hard-decision.json
hard-decision install claude --scope project            # .claude/settings.json
hard-decision install codex  --scope user               # $CODEX_HOME/hooks.json (~/.codex/hooks.json)
```

The hook prints the approved decisions of the linked project:

- **Claude Code:** as `hookSpecificOutput.additionalContext`.
- **Codex:** as `additionalContext`, with `additionalContextLimit: 4000`.

The hook never fails a session. If the ledger can't be read, it adds nothing and writes the reason to `~/.cache/hard-decision/hook-log.jsonl`.

### When decisions are supplied

| Moment | Claude Code | Codex |
|---|---|---|
| New session | `SessionStart` with source `startup` | `SessionStart` with source `startup` |
| Resume | `resume` | `resume` |
| `/clear` | `clear` | `clear` |
| **After compaction** | `compact` | `compact` |

The hook entry has no matcher, so it runs for all of these.

### Limits and documented requirements

- **Claude Code:**
  - Hooks in `.claude/settings.json` may need to be reviewed in `/hooks` before they run.
  - `additionalContext` is capped at 10,000 characters. Hard Decision keeps its text under 9,500 characters and states how many approved decisions it left out.
- **Codex:**
  - Hooks that are not admin-managed must be reviewed and trusted in `/hooks` before they run. Trust is tied to the hook's hash.
  - Project hooks in `.codex/hooks.json` load only in projects you have marked as trusted.
  - The user-level `$CODEX_HOME/hooks.json` is the simplest setup.
  - The default context limit is 2,500 tokens. Hard Decision sets 4,000.
  - Codex ignores the output of the `PreCompact`/`PostCompact` events, so the post-compaction path is `SessionStart` with `compact`.
- **Windows:** the hook command `PYTHONPATH=… python -m hard_decision hook …` uses POSIX shell syntax and has not been tested on Windows. If you install the package with pip, the `PYTHONPATH` prefix is left out.

### Without hooks (manual reload)

```bash
hard-decision --project checkout-service context              # print the exact text the hook would send
hard-decision --project checkout-service write-context AGENTS.md   # or CLAUDE.md: a managed block between markers
hard-decision --project checkout-service export --format markdown
```

Each project's **Connect** section in the web interface shows which folders or computers are connected, the setup steps, an exact preview of the context and its size, and export downloads.

### Team server

The server, whether self-hosted or the hosted edition, holds the decisions, the review screens and the accounts. Claude Code and Codex run on each developer's computer, and so do their hooks, so **each developer also installs the `hard-decision` command** on their own computer. The hooks use it to fetch approved decisions when a session starts and to read the finished session locally. Conversations never leave the computer; only the redacted suggested sentences are sent.

| What | Where it runs | Who sets it up |
|---|---|---|
| Server: web app, database, accounts | A server (Docker, a VPS, or the hosted edition) | Once, by whoever runs it |
| The `hard-decision` command and the agent hooks | Each developer's computer | Each developer, once |
| `.hard-decision.json` (project name and server address, no secret) | The code folder | Written by `connect`; safe to commit so teammates get the link |
| The connection token | `~/.config/hard-decision/credentials.json`, mode 600 | Written by `connect`; never commit it |

Nothing goes in a `.env` file. Each developer connects their code folder once:

1. Open the project's **Connect** section and press **Create token**. The token is shown once.
2. Install the command-line tool (`pipx install hard-decision`, see [Quick start](#quick-start-local)), then run this in the code folder and paste the token when asked:

```bash
hard-decision connect https://ledger.example.com/p/checkout-service
```

That one command checks the token, saves it with mode 600, links the folder (`.hard-decision.json`) and adds the hooks for every agent found on the computer. Nothing is changed if the token or address is wrong.

From then on:

- **Session start:** the hook fetches `GET /api/v1/projects/<slug>/context` and caches the last good answer for when the server can't be reached.
- **Session end or compaction**, if the project has suggestions from sessions switched on: a background worker asks the server whether the project wants suggestions, reads the transcript **on the developer's computer**, and sends only the candidate sentences, each with a short excerpt, after removing secrets and email addresses. The server redacts them again and stores them as **suggestions**. A session with no candidates sends nothing. Add `--no-capture` to `connect` to keep one folder out of this.
- The Connect section lists each connected computer, what its token may do and when it was last used. **Disconnect** revokes the token.

A token made by a contributor, reviewer or maintainer can read approved decisions and submit suggestions; a viewer's token can only read. No token can approve, edit or delete. `hard-decision sync push` sends local decisions to the server; they arrive there as **pending**, not approved. The older step-by-step commands (`login`, `link --server`, `install`) still work.

## Hard rules and the vault

Approved decisions are text: the agent reads them and may still ignore them. A **rule** is different. Code checks it before the agent's action runs, through the `PreToolUse` and `Stop` hooks that `hard-decision setup` installs.

```bash
hard-decision rule add no-command 'git push.*--force' --why "History on main is never rewritten"
hard-decision rule add no-edit 'migrations/*.sql' --decision 12
hard-decision rule add no-read 'keys'
hard-decision rule add must-pass 'pytest -q'
hard-decision rule list
hard-decision rule test 'git push --force origin main'
hard-decision rule log
```

| Kind | What is checked |
|---|---|
| `no-command` | A shell command that matches the regular expression is refused. |
| `no-read` | Files matching the pattern cannot be read or changed. |
| `no-edit` | Files matching the pattern can be read but not changed. |
| `must-pass` | The agent cannot finish its turn while the command fails. After three failed attempts in a row it may stop, and you are told the check still fails. The command is skipped when nothing in the git working tree changed since it last passed. |

`--decision` links a rule to an approved decision, and the agent sees that decision when the rule stops it. Only a person can add, switch off or remove rules: the same hook refuses those commands, and edits to the hook settings and the ledger, when an agent tries them.

**The vault** holds values the agent may use but not read.

```bash
hard-decision vault set STRIPE_KEY          # you are asked for the value; it is not shown
hard-decision vault set CARD_NUMBER --everywhere
hard-decision vault list                    # names only
hard-decision vault run -- npm test         # the agent runs this
```

`vault run` gives the command the values as environment variables and replaces them in its output with `[vault:NAME]`, including their base64, hex and URL-encoded forms. A project's `.env` files are part of the vault where they are: the agent cannot open `.env`, `.env.local`, `.env.production` and so on (templates such as `.env.example` stay readable), and `vault run` passes the values of `.env` and `.env.local` and hides the values of all of them. `must-pass` commands get the same values.

**Limits, stated plainly:**

- File tools name the file they touch, so those checks are exact. Shell commands are checked by reading the command text. A command that builds a file name while it runs, or changes files without naming them (`git checkout .`), is not caught. On Claude Code, `setup` also adds `permissions.deny` rules for `.env` files as a second layer; turning on its sandbox adds a third.
- A command run through `vault run` holds the real values. One written to disguise a value (reversed, or one character per line) gets past the output filter. The vault file is readable by your user account and is not encrypted. To stop a determined agent, run it under a separate account or in a sandbox.
- Rules live in local ledgers. A folder linked to a team server gets the always-on protections and the vault, not project rules.
- If the rules cannot be loaded, tool calls are refused rather than let through. Codex describes its tool hooks as a guardrail, not a complete boundary.

## Importing conversations and finding decisions

There are two ways conversations are scanned, and both are under your control:

- **Suggestions from finished sessions** (per project; offered as a ticked box when you create a project in the web interface, and turned on by `hard-decision setup`). When a Claude Code or Codex session in a linked folder ends or is compacted, its transcript is scanned on your computer. The session-end hooks get about a second, so the hook only starts a background worker and returns. The same transcript is never scanned twice, a decision text that already exists in the project (including rejected ones) is not suggested again, and with a ledger on the same computer nothing is sent anywhere. For folders connected to a team server, only the redacted candidate sentences are sent; see [Team server](#team-server). Switch it on or off in the project's **Connect** section or its settings.
- **Importing a file you choose**, as below. Nothing else is read.

**What counts as a suggestion.** Sentences in *your* messages with decision phrasing ("we decided", "from now on", "never", "don't", "must", "let's use"…). Left out on purpose:

- questions, complaints about the agent ("I never asked you to…", "I don't understand why…") and short replies that only make sense mid-conversation ("Actually, just do not delete.");
- Claude Code's own compaction summaries (they are the agent's words, not yours) and long pasted documents with headings and lists (import those deliberately if you want them scanned);
- near-duplicates of each other or of any decision already in the project, including rejected ones.

This is pattern matching, so some noise still gets through and some real decisions are phrased in ways it misses; that is why everything arrives as a suggestion for a person to review.

```bash
hard-decision transcripts                         # list local Claude Code / Codex transcripts (read only)
hard-decision --project checkout-service import ~/.claude/projects/<dir>/<session>.jsonl
```

In the web interface, use **Import a conversation** (in a project's Review or Decisions section) to upload a file.

**Formats:**

- Claude Code session JSONL
- Codex rollout JSONL
- Plain text with `User:` / `Assistant:` lines

**What the parser skips:** tool output, system reminders, sidechains, `AGENTS.md` and environment messages. By default only your own messages are scanned; add `--include-assistant` to scan the agent's messages too.

**Finding decisions without an AI account.** By default the parser uses pattern matching, which needs no account. It looks for phrasing such as "we decided…", "from now on…", "never…" or "use X instead of Y". Each match becomes a **suggestion** with:

- a redacted excerpt
- a reference: file name, line, role, message id, session id and the file's hash

Suggestions are never given to agents until a person approves them.

**Redaction before storage.** These are replaced with `[REDACTED:…]` in excerpts and decision text:

- API keys and tokens (Anthropic, OpenAI, Stripe, GitHub, AWS, Slack, JWTs, bearer tokens, `password=` values)
- private key blocks
- card numbers (Luhn-checked)
- email addresses

**AI suggestions (optional).** To send a conversation to Anthropic's API, all three of these must be on:

1. the operator sets `DL_AI_ENABLED=1` and provides `ANTHROPIC_API_KEY`;
2. an organization owner records consent on the Team page;
3. the project enables AI in its settings.

Messages are redacted before they are sent. The model used is `claude-opus-5-5`, and it can be changed with `DL_AI_MODEL`. Set `DL_DISABLE_AI=1` to turn AI off everywhere, whatever the other settings say.

## Skills that do the same job

Coding agents load skills (folders with a `SKILL.md`) from several places, and it is easy to end up with two that do the same thing. In the local edition, each project has a **Skills** page that shows:

- **every skill** Claude Code and Codex can load in the project's folders, and how many sessions in this project used it;
- **skills that overlap**, with a recommendation and the reasons for it;
- **your choices**, which you can undo.

![Two skills that do the same job, with a recommendation](docs/screenshots/skills.png)

Press **Use …** on the one you want, whether or not it is the recommended one. That creates an approved decision ("In Codex, when a task fits both, use the skill `pdf`, not `pdf:pdf`"), so agents are told from their next session. **Keep them all** stops the question. Nothing is deleted or switched off, and an agent can still ignore the decision. If the project requires a second reviewer, the decision waits for that person.

From a terminal, in a linked folder: `hard-decision skills` (add `--scan` to count past sessions first).

**How overlaps are found.** Names and descriptions are compared on your computer, without an AI model. Skills are not compared when no single agent loads both, when one names the other in its text, when one builds and the other reviews, or when they come from the same plugin. Because only wording is compared, some overlaps are missed and some are wrong. Use **Compare any two** for a pair it missed.

**What the recommendation is based on.** Things that can be counted: which one your sessions already use, whether the agent can start it by itself, whether its description says when to use it, how detailed its instructions are, whether it comes with helper files, and whether it belongs to this project. It does not test which skill gives better results. When nothing separates them, it says so.

**How use is counted.** In Claude Code, calls to the Skill tool and skills you start as `/name`. Codex has no skill tool, so a command that opens a skill's `SKILL.md` counts. Use is recorded when a finished session is scanned for suggestions, or when you press **Count past sessions**. Only the skill's name, the session id and the time are stored.

**Where skills are read from:** `~/.claude/skills`, `~/.agents/skills`, `~/.codex/skills`, enabled plugins of both agents, and `.claude/skills` and `.agents/skills` from the linked folder up to its repository root. Skills you switched off in either agent are left out. Skills built into Claude Code or provided by an app are listed once used, but can't be compared, because their text is not in those folders.

### Share skills with everyone on the project

Codex and Claude Code read project skills from different folders, so a skill committed for one is not seen by the other. On the Skills page, under **All skills**, press **Add to project** on a skill you have. It is copied into the repository twice:

| Folder | Read by |
|---|---|
| `.agents/skills/<name>` | Codex |
| `.claude/skills/<name>` | Claude Code |

Commit both. Everyone who pulls the project has the skill, whichever of the two agents they use, and without needing Hard Decision. From a terminal: `hard-decision skills --share <name>`.

![Project skills, one with two copies that differ](docs/screenshots/project-skills.png)

- **Nothing installs itself.** A skill is instructions, sometimes with scripts, that an agent follows. Sharing through git means a new or changed skill shows up in the diff and can be reviewed like code. Hard Decision doesn't commit, download or install anything.
- **Before copying,** the page lists what to check: settings or tools that only one of the agents has, other skills it relies on, folders on your computer, and its licence. It refuses a skill that contains a recognizable key or token, or links to files outside its folder. `.env` files are never copied. These checks look for known patterns, so read the skill yourself too.
- **If the two copies come to differ,** the page says so and you choose which to keep. The replaced copy is moved to `replaced-skills/` next to your ledger, and so is a skill you remove.
- **Your own skill with the same name** wins over the project's in Claude Code, and Codex shows both. The page points this out when yours is different.
- **Plugin skills are not copied.** The project can list the plugin in `hard-decision-skills.json` instead. Teammates who use Hard Decision see which of those plugins they are missing; others won't notice the list.

Team servers don't have this page: skill folders are on each person's computer, and nothing about them is sent.

## Self-hosting (Docker, Hostinger)

The self-hosted edition works without any subscription or billing configuration.

### Any Docker host

```bash
cp deploy/.env.example deploy/.env      # edit: DL_BASE_URL, DL_DOMAIN, optionally DL_SETUP_TOKEN
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs app      # shows the setup token if you did not set one
```

Without the TLS profile, the app is published on `127.0.0.1:${DL_HOST_PORT:-8765}` only. Use an SSH tunnel or your own reverse proxy to reach it.

For automatic HTTPS with Caddy and Let's Encrypt:

1. Point a DNS record for `DL_DOMAIN` at the server.
2. Open ports 80 and 443.
3. Start with the TLS profile:

```bash
docker compose -f deploy/docker-compose.yml --profile tls up -d --build
```

Then open `https://<your domain>/setup`, enter the setup token, and create the first administrator. Add teammates from **Organization → Invite someone**. That creates an invitation link for you to send; the server sends no email.

**How the container runs:**

- as an unprivileged user (uid 10001), with a read-only root filesystem
- with all capabilities dropped and `no-new-privileges` set
- with a health check on `/healthz`
- with data, including automatic backups in `/data/backups`, in the `ledger-data` volume

### Hostinger VPS

These are generic Docker-on-VPS steps. They have not yet been run on a Hostinger VPS, and Hostinger's control panel may differ.

[![Get a Hostinger VPS](https://img.shields.io/badge/Hostinger-Get%20a%20VPS-673DE6?style=for-the-badge&logo=hostinger&logoColor=white)](https://www.hostinger.com?REFERRALCODE=S7ZNOTABODCM)

1. Choose a VPS plan running Ubuntu, or Hostinger's Docker template if one is offered. 1 vCPU and 1–2 GB of RAM is plenty for a small team.
2. Connect with SSH. Install Docker Engine and the compose plugin if they are missing, using Docker's official instructions for Ubuntu.
3. Copy this repository to the server with `git clone` or `scp`.
4. Create a DNS `A` record for your domain pointing at the VPS IP. In the VPS firewall, allow ports 22, 80 and 443.
5. Follow "Any Docker host" above, using `--profile tls`.

The `/self-hosting` page of a running server can also show a **Hostinger referral or affiliate link**:

- It appears only when `DL_HOSTINGER_AFFILIATE_URL` is set to an `https://` URL. **It is unset by default**, so your own installation never shows the maintainer's link, or any link, unless you set one.
- The page shows a disclosure from `DL_AFFILIATE_DISCLOSURE` and says Hard Decision is not affiliated with Hostinger.
- Only set it to a link from your own Hostinger referral or affiliate account.

### Without Docker

```bash
pip install ".[server]"
DL_EDITION=selfhost DL_DB=/srv/ledger/ledger.sqlite3 DL_BASE_URL=https://ledger.example.com \
  DL_SECURE_COOKIES=1 DL_TRUST_PROXY=1 hard-decision serve --port 8765
```

Run it under systemd, behind a TLS reverse proxy.

## Hosted team edition and billing

Set `DL_EDITION=hosted` and `DL_ALLOW_SIGNUP=1`. Each person who signs up gets their own organization, and organizations are isolated from each other. See [Security and privacy](#security-and-privacy).

**Billing is optional and off by default.** To turn it on (test mode):

```bash
DL_BILLING_PROVIDER=stripe
DL_STRIPE_SECRET_KEY=sk_test_...
DL_STRIPE_WEBHOOK_SECRET=whsec_...
DL_STRIPE_PRICE_ID=price_...          # monthly price
DL_STRIPE_PRICE_ID_YEARLY=price_...   # optional yearly price
```

The amount and currency come from the Stripe prices, not from this code. The suggested pricing for the owner's hosted service is €9 a month or €90 a year per team.

**What billing does:**

- **Checkout:** Stripe Checkout in subscription mode, with an idempotency key on the request. Admins choose monthly or, if `DL_STRIPE_PRICE_ID_YEARLY` is set, yearly.
- **Cancellation:** at the end of the billing period, and it can be resumed.
- **Webhooks** at `POST /webhooks/stripe`:
  - Checked by HMAC-SHA256 signature, with a 5-minute tolerance.
  - Processed once per event id, so duplicates are ignored.
  - Handled events: `checkout.session.completed`, `customer.subscription.*` and `invoice.payment_failed`.
  - An event can only change the organization it names.
- **Live safety:** live keys (`sk_live_`) and live-mode events are refused unless `DL_BILLING_ALLOW_LIVE=1` is set.
- **Free plan limits:** `DL_FREE_MAX_PROJECTS` and `DL_FREE_MAX_MEMBERS`. These apply only when billing is configured.

The local and self-hosted editions never load billing. Setting `DL_BILLING_PROVIDER` in those editions is an error.

**Not done here:** no Stripe account, keys or price exist for this project. Billing has been tested only with signed test webhooks and the code's test-mode paths. No real Stripe API call was made and no charge was created.

## Configuration reference

All settings are environment variables. `deploy/.env.example` has a commented copy with no secrets in it.

| Variable | Default | Purpose |
|---|---|---|
| `DL_EDITION` | `local` | `local`, `selfhost` or `hosted` |
| `DL_DB` | `~/.local/share/hard-decision/ledger.sqlite3` | SQLite database path |
| `DL_HOST` / `DL_PORT` | `127.0.0.1` (local) or `0.0.0.0` / `8765` | Listen address |
| `DL_BASE_URL` | – | Public URL, used for links and the Origin check |
| `DL_SECURE_COOKIES` | `0` | Set to `1` behind HTTPS |
| `DL_TRUST_PROXY` | `0` | Trust `X-Forwarded-*` headers. Only enable this behind your own proxy. |
| `DL_SOURCE_URL` | this repository | The "Source code" link in every page footer. AGPL-3.0 requires that users of a modified version running as a service can get its source, so point this at your modified source if you change the code. |
| `DL_SETUP_TOKEN` | random, printed at start | Token required by `/setup` |
| `DL_ALLOW_SIGNUP` | `0` | Open sign-up (hosted edition) |
| `DL_AI_ENABLED`, `DL_DISABLE_AI`, `DL_AI_MODEL`, `ANTHROPIC_API_KEY` | off | Optional AI suggestions |
| `DL_BILLING_PROVIDER`, `DL_STRIPE_*`, `DL_BILLING_ALLOW_LIVE` | off | Optional billing (hosted edition) |
| `DL_FREE_MAX_PROJECTS`, `DL_FREE_MAX_MEMBERS` | – | Free plan limits when billing is on |
| `DL_BACKUP_DIR`, `DL_BACKUP_INTERVAL_HOURS`, `DL_BACKUP_KEEP` | –, off, 14 | Automatic backups |
| `DL_HOSTINGER_AFFILIATE_URL`, `DL_AFFILIATE_DISCLOSURE` | unset | Optional affiliate link |
| `HARD_DECISION_TOKEN` | – | API token for hooks and sync with a team server |

## Backup, restore and updates

**Backups.** Each backup uses SQLite's online backup API, so it is consistent even while the server is running. It is then integrity-checked, saved with mode 600, and recorded with its SHA-256 hash.

```bash
hard-decision backup                     # -> $DL_BACKUP_DIR or next to the database
hard-decision verify-backup FILE
hard-decision restore FILE               # asks first; saves the current database as *.before-restore-*.bak
```

**Docker.**

```bash
docker compose -f deploy/docker-compose.yml exec app hard-decision backup
docker compose -f deploy/docker-compose.yml exec app sh -c 'ls -l /data/backups'
docker compose -f deploy/docker-compose.yml cp app:/data/backups/<file> ./      # keep a copy off the server
docker compose -f deploy/docker-compose.yml exec app hard-decision restore /data/backups/<file> --yes
docker compose -f deploy/docker-compose.yml restart app
```

Set `DL_BACKUP_INTERVAL_HOURS=24` to take automatic backups; the newest `DL_BACKUP_KEEP` are kept. Admins can also see backups and start one from the **Admin** page.

**Retention.** A project can delete unreviewed suggestions and rejected decisions after N days. Account deletion and organization deletion (with a JSON export first) are in the interface.

**Updates.**

```bash
git pull                                                     # or copy the new release
docker compose -f deploy/docker-compose.yml up -d --build    # data stays in the volume
```

Database schema changes run automatically at startup. Take a backup before updating.

## Renamed from Decision Ledger

The project was called Decision Ledger until version 2.0.0. Everything set up under the old name keeps working without changes:

| Old | New | What happens to the old one |
|---|---|---|
| `decision-ledger` command | `hard-decision` | Still installed as an alias |
| `python -m decision_ledger` (in hooks) | `python -m hard_decision` | Still runs. `hard-decision setup` or `connect` replaces old hooks with new ones instead of adding duplicates |
| `.decision-ledger.json` link file | `.hard-decision.json` | Still read. Linking the folder again writes the new file and removes the old one |
| `~/.local/share/decision-ledger/ledger.sqlite3` | `~/.local/share/hard-decision/ledger.sqlite3` | Still used if it exists and no new ledger does. Nothing is moved |
| `~/.config/decision-ledger/`, `~/.cache/decision-ledger/` | `~/.config/hard-decision/`, `~/.cache/hard-decision/` | Same rule: used until a new folder exists |
| `DECISION_LEDGER_TOKEN` | `HARD_DECISION_TOKEN` | Still read when the new one is not set |
| `<!-- decision-ledger:start -->` block in `AGENTS.md` / `CLAUDE.md` | `<!-- hard-decision:start -->` | Replaced by `write-context`, not duplicated |
| github.com/RaitonGG/decision-ledger | github.com/RaitonGG/hard-decision | GitHub redirects the old address |

The `DL_*` settings variables, the `dlt_` token prefix and the v1 file name `.decision-ledger.sqlite3` keep their names. To move to the new names fully, run `hard-decision setup` (or `connect`) again in each folder.

## Upgrading from the v1 prototype

The original `ledger.py` is kept unchanged in [`legacy/ledger_v1.py`](legacy/ledger_v1.py), and its README is in [`legacy/README_v1.md`](legacy/README_v1.md). The `ledger.py` at the repository root is now a compatibility wrapper, so `python3 ledger.py add|list|approve|reject|delete|edit|export` keeps working on `.decision-ledger.sqlite3`.

**What happens the first time v2 opens a v1 database:**

1. A copy of the untouched file is saved as `<db>.pre-v2-<timestamp>.bak`.
2. The database is upgraded in place, in a single transaction:
   - every row is kept, with its id, text, source and status;
   - the original table is kept as `legacy_v1_decisions`;
   - only decisions that were approved in v1 are given to agents.
3. The decisions go into a project named after the folder the database is in. You can rename it in **Settings**.

On a self-hosted server, the first administrator becomes the owner of the migrated ledger.

To copy a v1 file into a central ledger without changing the file:

```bash
hard-decision --project shop migrate-legacy /path/to/.decision-ledger.sqlite3
```

## Architecture

```
hard_decision/
  db.py           SQLite schema v2, migrations, v1 upgrade, backup/restore
  core.py         Rules: permissions, tenant scoping, review/approval, context rendering
  importers.py    Transcript parsers, pattern-based detection, source verification
  skills.py       Skill inventory, use counts, overlap detection and the recommendation
  project_skills.py  Skills kept in the repository for both agents: copy, compare, sync, checks
  redact.py       Secret / personal data redaction
  ai.py           Optional Anthropic API detection (consent-gated)
  integrations.py Hook entry point, installers, link file, remote fetch, AGENTS.md/CLAUDE.md block
  billing.py      Optional Stripe checkout/cancel, webhook verification, idempotent processing
  auth.py         scrypt passwords, sessions, invitations, roles, throttling
  cli.py          Command line
  web/            WSGI app (server-rendered HTML, no JS framework), HTTP helpers, server, CSS/JS
legacy/           Untouched v1 prototype
deploy/           Dockerfile, docker-compose.yml, Caddyfile, .env.example
tests/            pytest suites (unit, HTTP, browser, real agent CLIs)
docs/verification Sanitised evidence from runs against the real Claude Code and Codex CLIs
```

**Design choices:**

- **Runtime:** standard library only (WSGI, sqlite3, hashlib.scrypt). `waitress` and `anthropic` are optional extras.
- **Storage:** one SQLite file in WAL mode. That is enough for a team server, though not for a large multi-region service.
- **Tenant scoping:** every query goes through `core.py`, which checks organization and project scope. A request for another organization's data returns 404, not 403.

## Security and privacy

**Authentication and sessions:**

- Passwords are hashed with scrypt and must be at least 10 characters.
- Sign-in attempts are throttled.
- Session tokens are stored only as SHA-256 hashes, in `HttpOnly; SameSite=Lax` cookies, which are also `Secure` when configured.
- Every form is CSRF-protected, and the Origin header is checked.
- Security headers include a strict CSP, `frame-ancestors 'none'` and `nosniff`.

**Authorization:**

- Every action checks the user's role on that project.
- Tokens: API tokens are scoped to one project and to read or write, and only their SHA-256 hash is stored. Invitations expire after 7 days, can be used once, and can be locked to one email address.
- The local edition binds to localhost only and checks the Host header.

**Tenant isolation:**

- Every table carries `org_id`.
- Cross-tenant access is tested at the level of core functions, the HTTP routes and the API.
- A billing webhook can't move a subscription to another organization.

**Secrets:**

- No secrets are stored in the repository.
- `.env.example` contains placeholders only.
- API credentials are saved with mode 600.
- Server logs leave out query strings.
- A setup token you configure yourself is never printed.

**Conversation import:**

- Only files you choose are read, plus, for projects where you switched on suggestions from sessions, the transcripts of sessions in folders linked to that project. Those are read locally and never uploaded.
- Uploads are size-limited and parsed as data, never executed.
- Excerpts are redacted before they are stored.
- For browser uploads only the reference is stored, not the file.

**AI processing:** off by default, and it needs the three switches described in [Importing conversations](#importing-conversations-and-finding-decisions). `DL_DISABLE_AI=1` turns it off everywhere.

**Assumptions:**

- In a networked deployment, a TLS reverse proxy is in front of the app.
- Whoever operates the server is trusted with the data.
- An agent hook runs with the user's own permissions.
- The SQLite file is protected by the host's file permissions.

**What this is not:**

- The data is not encrypted at rest. Use disk encryption if you need that.
- There is no SSO or 2FA.
- The software has not been audited for compliance with any standard.

## Operating costs and unknowns

| Item | Cost | Notes |
|---|---|---|
| Local edition | None | Runs on your machine |
| Self-hosted server | Whatever your VPS costs | Use your provider's current prices. A small 1 vCPU / 1–2 GB VPS is enough. |
| TLS certificate | None | Let's Encrypt via Caddy |
| AI suggestions (optional) | Anthropic API usage | `claude-opus-5-5` is $4 per million input tokens and $20 per million output tokens. A 50,000-token transcript costs roughly $0.20–0.30 to scan. Off by default. |
| Hosted billing (optional) | Stripe fees | Depend on the country and the Stripe account. See Stripe's pricing page. |
| Email | None | No email is sent; invitation links are shared by hand |

**Unknowns:**

- Hostinger plan prices and template details.
- Stripe fees for the owner's account.
- Load beyond a single SQLite server.
- Behaviour on Windows.
- Whether a given model follows the supplied decisions.

## Tests

```bash
uv venv && uv pip install -e ".[dev]"       # or: python -m venv .venv && pip install -e ".[dev]"
python -m playwright install chromium       # once, for browser tests
python -m pytest -q                         # everything
python -m pytest -q -m "not browser and not integration"   # fast core suite
DL_REAL_CODEX=1 python -m pytest -q tests/test_real_integrations.py   # also run the real Codex check
```

**What each suite covers:**

| File | Covers |
|---|---|
| `test_rules.py` | Approval and injection rules, editing sends back to review, archive, the distinct-reviewer rule, context size limit |
| `test_imports_sources.py` | Claude Code, Codex and text parsers; detection; redaction; source references and verification states; deduplication |
| `test_migration_backup.py` | A real v1 database made by the original script; in-place migration; the v1 CLI after migration; legacy import; backup, verify and restore (including corrupt and foreign files); the first server admin taking over a migrated ledger |
| `test_permissions_tenancy.py` | Roles, tenant isolation, tokens, invitations, last-owner protection, account deletion |
| `test_billing.py` | Signature checks (valid, tampered, stale, multiple signatures), idempotency, cross-tenant protection, live-key guard, Checkout and cancel calls against a local fake Stripe API, billing independence of the other editions |
| `test_integrations.py` | Hook output format for both agents, the installers merging existing settings, remote fetch and cache, managed AGENTS.md block |
| `test_web.py` | A real HTTP server: security headers, setup token, CSRF and Origin, throttling, the review flow, upload import, tenant isolation over HTTP, API token scopes, local-edition protections, the webhook endpoint, the affiliate link, escaping |
| `test_browser.py` | Chromium via Playwright: the desktop end-to-end workflow, the mobile layout (375×812, no horizontal scrolling, touch targets), a keyboard-only review (skip link, focus visible, Approve reachable), accessibility checks on every page the tests open (labels, landmarks, one h1, unique ids, `lang`), no console errors |
| `test_real_integrations.py` | The real Claude Code CLI, in a throwaway config folder, injects only the approved decision, and its `SessionEnd` hook turns the session's own words into a suggestion. The real Codex CLI (opt-in) answers with the approved decision and its `SessionEnd` hook adds a suggestion. |
| `test_capture.py` | `setup`, the per-project switch, background capture, de-duplication, the `connect` command, team-server capture (only redacted candidates are sent), schema upgrade v2 to v3 |

## What is verified and what is not

Results on 2026-12-19, macOS (Apple silicon), Python 3.13:

- **Automated tests:** `python -m pytest -q` gives **198 passed, 2 skipped**. The skipped tests are the opt-in Codex checks.
- **Skills page:** checked against one real computer with 90 installed skills and real Claude Code and Codex session files, and the overlap detection against a catalogue of about 500 published plugin skills it was not tuned on. It has not been checked with real installed Claude Code plugins; that path is covered by tests with sample files.
- **Project skills:** a skill was shared, committed and cloned into a fresh folder, and the real Claude Code and Codex programs both listed it there. This checks that they load it, not how well a skill written for one works in the other.
- **Team-server connection and capture:** `hard-decision connect` was run against a local hosted-edition server, followed by the `SessionStart` and `SessionEnd` hook commands with a fixture transcript. The approved decisions were returned, two suggestions arrived on the server with the Stripe key and email address redacted, and the Connect section showed the computer as connected. This used hook input fed by hand; **it has not yet been run from a real Claude Code or Codex session against a team server.**
- **Suggestions from sessions, real CLIs:** with Claude Code 2.1.353, a `claude -p` session's `SessionEnd` hook started the worker and the sentence "We decided to use PostgreSQL 16…" appeared as a suggestion. With Codex 0.179.0-alpha.5, `codex exec`'s `SessionEnd` hook did the same from the real Codex session file (the model call itself was refused by an account usage limit, which does not affect the hook). The `PreCompact` path uses the same code and documented input but was not run end to end.
- **Claude Code 2.1.353, real CLI:**
  - The `SessionStart` hook ran for `startup` and `resume`.
  - The session transcript records the hook's additional context, and the API request carried it as "SessionStart hook additional context: …".
  - The pending decision was absent.
  - The model call itself could not run from this environment because there was no Claude login, so no model answer was checked.
  - The `compact` source follows Claude Code's documentation but **was not run end to end**. To check it yourself: in a linked project, start `claude`, run `/compact`, then ask about an approved decision. `hook-log.jsonl` will show `"source": "compact"`.
- **Codex 0.178.0-alpha.5, real CLI, logged in:**
  - The answer at startup used the approved decision.
  - A resumed session with forced auto-compaction ran the hook with `resume` and then `compact`, and the answer after compaction still used it.
  - The unapproved decision never appeared.
  - These runs passed the hook for one invocation (`-c hooks…`, `--dangerously-bypass-hook-trust`). A normal setup needs the `/hooks` review step described above.
  - The evidence is in [`docs/verification/`](docs/verification/).
- **Docker 29.10:**
  - The image builds.
  - The container runs read-only, without root, with all capabilities dropped, and passes its health check.
  - A v1 database placed in the volume was migrated. After setup over HTTP, the admin saw all v1 decisions, and only the approved one was in the agent preview.
  - Backup, verify, restore and copying a backup out of the container worked.
  - Replacing the container kept the data.
  - The `docker compose` stack came up healthy. The `tls` profile was checked for valid configuration only; issuing a certificate needs a real domain.
- **Not verified:**
  - **Stripe:** a Stripe test-mode (sandbox) account with the product and both euro prices now exists, but the app has not yet been run against it, because that needs a test secret key and a public webhook address. The webhook and Checkout code were tested against signed fixtures and a local fake API.
  - **Anthropic API suggestions:** no API key in this environment, so `ai.py` has not been run against the live API.
  - **Hostinger:** the VPS steps have not been run on Hostinger yet.
  - **Windows.**
  - **Hosted service:** nothing has been deployed. No hosted service is live and billing is not operational.

**Decisions only the owner can make:**

- Put the Stripe test keys into the server's `.env`, and later complete Stripe's live-account verification (identity and bank details) before taking real payments.
- Add the "Deploy to Hostinger" button once Hostinger's open-source partner program opens (the maintainer is on its waitlist).
- Choose a domain and server for any hosted deployment.

---

## License

Copyright (C) 2026 RaitonGG and contributors.

Hard Decision is free software: you can redistribute it and/or modify it under the terms of the [GNU Affero General Public License version 3](LICENSE) as published by the Free Software Foundation. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the license for details.

In plain words (the license text is what counts):

- **Free to use** for anyone, for any purpose, including inside a company.
- **Changes stay open.** If you distribute Hard Decision or a changed version, or let people use a changed version over a network (for example as a hosted service), you must offer them the complete source of your version under AGPL-3.0. Every page links to the source; set `DL_SOURCE_URL` to your own copy if you change the code.
- **Commercial license.** If your company wants to build Hard Decision into a closed-source product or service, or can't accept the AGPL terms, buy a commercial license. See [COMMERCIAL-LICENSE.md](COMMERCIAL-LICENSE.md).

Contributions are accepted under the [Contributor License Agreement](CLA.md), so the project can keep offering both licenses. See [CONTRIBUTING.md](CONTRIBUTING.md).

The files in `legacy/` are the original prototype, kept for reference, and are covered by the same license.
