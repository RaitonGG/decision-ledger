# Hard Decision

*Formerly Decision Ledger.*

Your coding agent forgets what you decided last week. Hard Decision remembers it for you, but only what **you** approved.

1. While you work with **Claude Code** or **Codex**, it notices sentences that sound like decisions ("from now on…", "never…", "we decided…") and saves them as **suggestions**, each with a link back to where it was said.
2. You review them in a small local web app: approve, edit or reject.
3. Every new agent session in that project starts with the **approved** decisions. Change one, and it goes back to review before agents see it again.

Everything runs on your computer. Nothing is uploaded, and no AI account is needed.

![The review queue](https://raw.githubusercontent.com/RaitonGG/hard-decision/main/docs/screenshots/review-queue.png)

## Install

**Ask your agent.** In Claude Code or Codex, in your project:

```text
Install Hard Decision in this project. Follow https://raw.githubusercontent.com/RaitonGG/hard-decision/main/INSTALL.md step by step, then tell me what you did.
```

Or do it yourself:

You need Python 3.10 or newer, on macOS or Linux.

```bash
pipx install hard-decision
```

(or `pip install hard-decision` in a virtual environment). This installs the `hard-decision` command. The package name is `hard-decision`; the `decision-ledger` package on PyPI is an unrelated project.

## Use

```bash
cd /path/to/your/code
hard-decision setup        # links this folder and adds the Claude Code / Codex hooks
hard-decision serve --open # review suggestions in your browser
```

Then work as usual. Agents only receive decisions you approved, and approved decisions are context, not a guarantee: an agent can still ignore them.

## More

- Self-hosting for a team (Docker, any VPS), importing old conversations, configuration and security: see the [full README](https://github.com/RaitonGG/hard-decision#readme).
- **License:** [GNU AGPL-3.0](https://github.com/RaitonGG/hard-decision/blob/main/LICENSE), free including at work. If you distribute it, or run a changed version as a service, publish your source under the AGPL. A [commercial license](https://github.com/RaitonGG/hard-decision/blob/main/COMMERCIAL-LICENSE.md) is available for companies that can't.
