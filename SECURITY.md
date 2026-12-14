# Handling private data

Authenticate through your own Codex and Robinhood clients. Keep passwords, tokens, MFA secrets, session files and private account data outside Git. The shipped broker tool list and Python transport allow read calls only. Simulated trading writes to local SQLite records.

Personal databases, watchlists, research, logs and configuration belong under ignored `private/`. Reports and common database, export, credential and environment file types are also ignored. Git can force-add ignored files, and ignore rules do not remove content already committed. Inspect `git diff --cached` and tracked files before pushing.

OAuth access lives in your client, outside this source tree. Only connect trusted tools and review what account and research information each provider receives. Public source distribution does not provide authentication for your installation. A fork starts with its own empty records.

The dashboard listens on loopback and enforces local request checks. Remote hosting requires a separately designed authentication and access-control layer. Prefer private backups for moving financial records. Keep one authoritative virtual ledger and one scheduler for it.

Avoid posting account output, private research, screenshots, tokens or raw logs in public issues. Report a vulnerability privately through the repository's available private reporting channel. If a secret is accidentally published, revoke it through the issuing service and coordinate removal from Git history and copies.
