# Contributing to LocalMotion

Thanks for your interest in improving LocalMotion!

## Ground rules

- **No auto-merge, ever.** Every pull request is reviewed before it is
  merged — automation never merges; a maintainer does. All changes land
  through pull requests, and branch protection requires the secret-scan
  check to pass before merge. Do not ask to bypass this.
- **No functional surprises.** LocalMotion runs on people's machines managing
  live services. Changes must not alter endpoints, payloads or behavior
  unless the change is the point of the PR and is clearly described.
- **Keep it dependency-free.** The server is stdlib-only Python 3. Do not add
  pip dependencies.
- **Never commit secrets or runtime state.** No API keys, tokens, personal
  paths, `config.json`, logs, backups (`tools/*.bak-*`) or `__pycache__`.
  The `.gitignore` covers the known cases — keep it that way.

## How to contribute

1. **Open an issue first** for anything significant (new features, behavior
   changes, new endpoints). Small fixes (typos, obvious bugs) can go straight
   to a PR referencing the problem.
2. **Fork** the repo and create a branch from `main`:
   `git checkout -b fix/short-description`
3. **Make your change.** Back up any file you modify locally
   (`<file>.bak-<timestamp>`) — that is this project's own convention, and it
   keeps your working copy safe.
4. **Test it.** At minimum: the server starts, `GET /api/engines` responds,
   and the UI at `http://localhost:8999` renders. If you touched a code path,
   exercise it and say how in the PR.
5. **Open a pull request** against `main` with:
   - what changed and why,
   - how you verified it,
   - any endpoints/payloads affected (should be none, unless intended).

## Code style

- Python: stdlib only, follow the existing style in `server.py` (the UI is a
  single embedded HTML/JS string — keep frontend changes inside it).
- Design/visual changes must not alter any endpoint, payload or behavior.
- After changing `server.py`, delete `__pycache__` before restarting.
- Restart/testing of a running instance is done only via the LaunchAgent
  (`launchctl kickstart -k gui/$(id -u)/com.engine-manager`), never a second
  manual copy.

## Review process

- A maintainer reviews every PR and comments or requests changes.
- CI runs a secret scan and a syntax check on each PR (see
  `.github/workflows/`); a failing check blocks merge.
- The structured PR-review workflow posts a review summary on every pull
  request (see Code review below). The earlier PR-analysis workflow was
  removed; its review role is covered by `pr-review.yml`.
- Merging is done by a maintainer, after review. There is no path —
  automatic or otherwise — that merges without a maintainer looking first.

## Reporting issues

Use GitHub Issues. Include: what you did, what happened, the relevant lines
from `logs/stderr.log`, and your macOS/Python version. Do not paste secrets,
tokens or personal file contents into issue reports.

## Code review

Every pull request gets an automated structured review (`.github/workflows/pr-review.yml`):

- It scans added lines for secret material, merge-conflict markers, debug statements, and TODO/FIXME markers.
- It posts **inline comments** on flagged lines plus a **summary comment** (Critical / Warnings / Suggestions / Looks Good), updated in place on each push.
- It is a review aid only: it never approves, never requests changes, and never merges. A maintainer must review and approve before merge.

