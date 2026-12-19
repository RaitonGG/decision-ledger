# Decision Ledger

Your coding agent forgets what you decided last week. Decision Ledger remembers it for you, but only what **you** approved.

1. While you work with **Claude Code** or **Codex**, it notices sentences that sound like decisions ("from now on…", "never…", "we decided…") and saves them as **suggestions**, each with a link back to where it was said.
2. You review them in a small local web app: approve, edit or reject.
3. Every new agent session in that project starts with the **approved** decisions. Change one, and it goes back to review before agents see it again.

Everything runs on your computer. Nothing is uploaded, and no AI account is needed.

![The review queue](https://raw.githubusercontent.com/RaitonGG/decision-ledger/main/docs/screenshots/review-queue.png)

## Install

You need Python 3.10 or newer, on macOS or Linux.

```bash
pipx install harddecision
```

(or `pip install harddecision` in a virtual environment). The package is called **harddecision** on PyPI; the command it installs is `decision-ledger`.

## Use

```bash
cd /path/to/your/code
decision-ledger setup        # links this folder and adds the Claude Code / Codex hooks
decision-ledger serve --open # review suggestions in your browser
```

Then work as usual. Agents only receive decisions you approved, and approved decisions are context, not a guarantee: an agent can still ignore them.

## More

- Self-hosting for a team (Docker, any VPS), importing old conversations, configuration and security: see the [full README](https://github.com/RaitonGG/decision-ledger#readme).
- **License:** [GNU AGPL-3.0](https://github.com/RaitonGG/decision-ledger/blob/main/LICENSE), free including at work. If you distribute it, or run a changed version as a service, publish your source under the AGPL. A [commercial license](https://github.com/RaitonGG/decision-ledger/blob/main/COMMERCIAL-LICENSE.md) is available for companies that can't.
