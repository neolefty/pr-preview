# AGENTS.md

Read README.md first: it covers architecture, conventions and operations.

- **This checkout may be on the live host** (`calcite`, which also serves production).
  Look freely, but don't restart services, remove containers or volumes, or edit
  `/etc/caddy` or `/etc/pr-preview` without asking.
- **Merging doesn't deploy.** Timers run `/opt/pr-preview/reconcile.py`. Installing needs
  sudo, so give Bill the command. To see if it's current:
  `diff reconcile.py /opt/pr-preview/reconcile.py`
- **This repo is public; preview and index keys are not.** They live in
  `/etc/pr-preview/*.json`, the generated Caddy blocks and `/var/lib/pr-preview/`. Never
  commit them or paste them into PRs or logs.
- **One change affects every project.** Existing `/etc/pr-preview` configs must keep
  working, so give new settings a default or migrate them in `setup-root.sh`.
- **`reconcile.py` stays stdlib-only**, Python 3.10+. Run `python3 -m unittest`.
- Update README.md in the same PR when behavior changes.
- **Default to convenience.** Protect what needs it (private repos' previews, secrets, the
  production host), and don't add locks, settings or steps beyond that.
