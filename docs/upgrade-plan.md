# Upgrade plan

A plan to bring MeeseeksDev back to a healthy state **slowly and safely**:
small changes, each one deployed and observed on Heroku before the next one
starts. Tick boxes as steps land; add notes (PR links, dates, surprises) inline.

## Where things run

- **Production** deploys from `scientific-python/MeeseeksDev` `main`.
- **Staging** deploys from the `Carreau/MeeseeksDev` fork `main`, as a
  separate Heroku app with its **own GitHub App and bot name** (e.g.
  `meeseeksdev-staging`), so it never answers mentions meant for the
  production bot.
- Changes flow fork → upstream: they are tried on staging first, then sent
  upstream as a PR. The fork's `main` should never drift from upstream for
  long: after each upstream merge, fast-forward the fork to upstream `main`.

## Ground rules

- **One concern per PR.** A PR either changes behaviour, upgrades a
  dependency, or refactors, never more than one of these. Formatting-only
  churn gets its own PR.
- **Every change goes through the same loop:**
  1. PR on the fork, CI green (tests, pre-commit, zizmor).
  1. Merge to the fork's `main`: staging deploys it.
  1. Run the smoke test below on staging.
  1. Open the same change as a PR on `scientific-python/MeeseeksDev`; merge:
     production deploys it.
  1. Smoke test production, watch `heroku logs -t` for errors for at least a
     day of normal traffic before sending the next behaviour change
     upstream.
  1. If anything looks wrong: `heroku rollback -a <app>` first, investigate
     after.
- Prefer adding a test *before* changing the code it covers.

## Smoke test (staging, then production)

- [ ] `GET /` answers `No`, `GET /webhook` answers `Webhook alive and listening`.
- [ ] `heroku logs` shows `====== (re) starting ======` and no traceback.
- [ ] In a test repo/issue, `@<bot> hello` and `@<bot> zen` get a reply.
- [ ] When the change touches git operations: `@<bot> backport` on a merged
  test PR, `@<bot> black` / `@<bot> pre-commit` on a test PR.
- [ ] GitHub App > Advanced > Recent Deliveries: recent deliveries are 2xx.

## Phase 0: safety net (no runtime change)

- [x] Sync fork with `scientific-python/MeeseeksDev` `main`.
- [x] Rename the fork's default branch `master` → `main`, like upstream (CI
  only triggers on `main`).
- [x] Pin actions to SHAs, `permissions: {}`, no persisted credentials,
  Dependabot cooldown.
- [x] zizmor in its own workflow (`.github/workflows/zizmor.yml`).
- [ ] Note the current production release (`heroku releases -a <app>`) as the
  known-good rollback target, and check who can run `heroku rollback` on the
  production app.
- [ ] Production app: check whether deploys are automatic from upstream
  `main` and whether "Wait for CI to pass before deploy" is ticked.
- [ ] Staging app: create it on the same stack as production (`heroku-26`),
  with automatic deploys from the fork's `main` (and "Wait for CI to pass").
  Create a second GitHub App for it and install it on a test repo.
- [ ] Optional, real traffic on staging: set `FORWARD_STAGING_URL` on
  production to the staging `/webhook` URL, and give staging the same
  `WEBHOOK_SECRET` as production. Staging then receives every event but only
  acts on mentions of its own name, in repos where its App is installed.
  Best done after the Phase 1 fix (forward only after the signature check)
  is in production; staging checks signatures itself either way.
- [ ] Branch ruleset on `main` (fork and upstream): require the `Tests` and
  `zizmor` checks, no force-push.
- [ ] Send the Phase 0 CI changes (SHA pinning, permissions, zizmor workflow)
  upstream.
- [ ] Tests for what later phases touch: webhook signature check, config
  loading from env, command parsing (`process_mentioning_comment`),
  permission checks (allow/deny lists, superusers).

## Phase 1: small security fixes

One PR each, each deployed on its own.

- [ ] Forward to staging only **after** the signature check
  (`meeseeksdev/meeseeksbox/core.py`, `WebHookHandler.post`): today
  unverified payloads are forwarded.
- [ ] Verify `X-Hub-Signature-256` (SHA-256) when present, keep SHA-1 as a
  fallback; also forward that header to staging. Deploy staging first, since
  staging verifies forwarded payloads too.
- [ ] Once deliveries are confirmed to carry the SHA-256 header, drop the
  SHA-1 fallback.

## Phase 2: dependency hygiene

- [ ] Make keen optional: `import keen` at startup is outside the `try`
  (`meeseeksdev/__init__.py`), so a broken keen install crashes the app on
  Heroku. keen.io looks defunct: guard it, then remove it and the
  `heroku addons:create keen` instructions.
- [ ] Replace `mock` (runtime use in `commands.py`) with `unittest.mock`, drop
  the dependency.
- [ ] Upgrade `pre-commit` (pinned at 2.17, used at runtime by the
  `pre-commit` command): 2.17 cannot read current hook repos. Test the
  command on staging against a repo using recent hooks.
- [ ] Split runtime and dev requirements: `pip` should not be a runtime pin;
  decide whether `black` stays pinned for the `black` command.
- [ ] Re-evaluate `there` and `yieldbreaker` (tiny, unmaintained); vendor or
  drop.
- [ ] Add the `pip` ecosystem to Dependabot (grouped, with cooldown) once
  the above is done, so update PRs are few and meaningful.

## Phase 3: packaging and tooling

- [ ] `pyproject.toml` (CONTRIBUTING already says `pip install -e ".[test]"`,
  which does not work today). Keep `requirements.txt` for Heroku, or move to
  a `uv.lock` (supported by the Heroku Python buildpack) in its own deploy.
- [ ] Replace black + isort + flake8 + pyupgrade with ruff, in one
  formatting-only PR. Bump the pyupgrade target from `--py38-plus` to match
  `.python-version`.
- [ ] Fix CONTRIBUTING drift (`meeseeksdev=$USER` typo in `heroku logs`,
  `git push heroku ...:master` is fine as Heroku's own branch name).

## Phase 4: operability

- [ ] Replace `print` with `logging` (keeps Heroku logs greppable, makes
  `redact` apply in one place).
- [ ] Long git operations vs. dyno restarts: Heroku restarts dynos daily and
  on every deploy, killing in-flight backports. Measure how often this
  happens before deciding on a worker dyno/queue.
- [ ] README: refresh the "2 min deadline" note (Heroku's router timeout is
  30 s for the first byte; check which work runs inside the request).

## Phase 5: code health

- [ ] Split `meeseeksbox/commands.py` (~1300 lines) by command family,
  one move-only PR at a time.
- [ ] Grow tests around backport/migrate before touching them.
