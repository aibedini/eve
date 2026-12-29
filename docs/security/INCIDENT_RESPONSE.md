# Git Credential and Data Exposure Runbook

Use this when a credential, database, backup or customer file reaches a commit,
a release asset, a container image or a CI artifact. Treat everything in it as
copied, even if it was public for a short time.

1. Restrict repository access and preserve audit logs and the affected commit
   identifiers.
2. Rotate X-UI passwords/API tokens, administrator passwords and sessions,
   Telegram/SMS/WhatsApp tokens, database credentials, and any exposed payment
   identifiers. If the encryption keys may be affected, rotate them as described
   in [KEY_MANAGEMENT.md](KEY_MANAGEMENT.md). Notify affected data owners as
   required by applicable law.
3. Back up the current remote refs. Coordinate a maintenance window with every
   contributor and deployment that clones the repository.
4. Use `git filter-repo` on a fresh mirror clone to remove the files from all
   refs. Re-run Gitleaks and TruffleHog against all history.
5. Force-push the rewritten branches/tags only after rotation. Pull request refs
   keep the old commits until GitHub Support removes them. Require everyone to
   delete old clones and clone again. Never merge an old branch back into clean
   history. An installation that already fetched the old tags must delete them
   once, because `git fetch --tags` refuses to replace a tag.
6. Record the response timeline privately and verify that CI blocks future
   database and secret commits (`scripts/check_tracked_artifacts.py`).

History rewriting is destructive and is intentionally not performed by the
application or an unattended update.
