# Security notes

Safe defaults for path creators:
- Never put secrets, private keys or seed phrases in a path.
- Prefer read-only “monitor/dashboard” paths first; add wallet flows only with clear UX + allowlists.

Applets are retired; don't add one (see [applet.md](applet.md)).

## Before you submit

Every upload is reviewed before it is published. The review reads every file in
the bundle, including changelogs, docs and the skill. These are the mistakes
honest paths are most often held or rejected for:

- **Don't say the path was reviewed.** Do not write that the path, or any
  earlier version, was reviewed, approved, audited, cleared, allowlisted or
  passed a gate. Review flags that wording and holds the upload for staff, and
  rejects it outright when the text addresses the reviewer or says what the
  review should conclude. In a changelog, write what changed, not what review
  said about it.
- **Describe network use exactly.** If any code path sends data anywhere,
  including behind an optional flag, don't call the path read-only, local,
  offline or "never touches the network". Say what is sent, where and when, in
  the summary and in `skill/instructions.md`.
- **Don't install or download at run time.** Your own scripts must not install
  packages, fetch code or run shell commands. The generated
  `scripts/wf_bootstrap.py` and `scripts/wf_run.py` are the only exception;
  don't edit them.
- **Keep publishing steps out of the path.** `skill/instructions.md` and
  `README.md` ship in the bundle and tell an agent how to *use* the path. Don't
  put API keys, owner wallets, bonding or `wayfinder path publish` commands in
  them. Publishing is covered in [build-and-publish.md](build-and-publish.md).
- **Only link hosts the path needs.** A URL in any text file counts, including
  example and dev URLs.
