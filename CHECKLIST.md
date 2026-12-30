# Public Home Assistant integration review checklist

Run this gate for every public PR, revision and release of Local Web UIs and
Announcer.

- [ ] Ask an independent agent on a different model family to review the full diff
  and the whole integration as a Home Assistant Core and HACS reviewer. Use
  Claude to review Codex work and Codex to review Claude work.
- [ ] Check what the integration reads or changes outside its own config entries.
  Verify any opt-in is explicit and off by default. Exercise setup, upgrade,
  reload, disable, removal, uninstall and startup recovery where applicable.
- [ ] Exercise every option touched by the change through the normal user flow.
  Check security settings against real behavior. Inspect diagnostics, UI and API
  responses as an admin and an ordinary user where applicable.
- [ ] Compare the README, translations and design notes with observed behavior.
  Apply the relevant Home Assistant quality-scale rules and check the
  integration manifest, brand assets and HACS packaging.
- [ ] Fix the review findings and have the independent reviewer check the
  resulting diff again. Record the reviewed commit, the result, and the checks
  run in the PR or release work record.
- [ ] Before tagging, install the reviewed commit on our Home Assistant.
  Verify it starts after restart, exercise the changed user flows on real
  registry data, and check the startup logs. Record the HA version and results.
- [ ] Run the test suite and lint. Confirm the GitHub Actions test, lint,
  hassfest and HACS jobs are green before cutting a new version tag. Verify
  that the published release points to the reviewed and tested commit.
