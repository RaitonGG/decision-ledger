# Contributing

Thanks for helping. Bug reports, ideas and pull requests are welcome.

## Before you open a pull request

1. **Sign the Contributor License Agreement.** Decision Ledger is offered under AGPL-3.0 and under a [commercial license](COMMERCIAL-LICENSE.md). To keep offering both, the maintainer needs permission to license your contribution under both. Read [CLA.md](CLA.md), then add this line to your pull request description:

   > I have read the CLA in CLA.md and I agree to its terms for this and all my future contributions to Decision Ledger.

   Pull requests without it can't be merged.

2. **Run the tests.**

   ```bash
   python -m pip install -e ".[dev]"
   python -m pytest
   ```

   Browser tests need Playwright's Chromium. Tests marked `integration` run the real Claude Code and Codex command-line tools and are skipped if they aren't installed.

3. **Keep secrets and private data out.** Don't commit `.env` files, API keys, real conversations or database files.

## Reporting a security problem

Don't open a public issue. Contact the maintainer through <https://github.com/RaitonGG> and ask for a private channel.
