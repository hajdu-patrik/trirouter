# Tests

`python -m pytest tests -q` (CI runs it on Linux, macOS and Windows with Python 3.10 to 3.14). Nothing here may touch
the real home, `~/.trirouter`, `~/.claude`, a real CLI or the network.

- From a checkout that a live hook runs, point `TRIROUTER_HOME` (and `USERPROFILE` / `HOME`) at a scratch folder first.
- `conftest.py` isolates every test: shim, state, log, agent and skill-hub folders, the PATH and registry fakes, no
  detached spawn, no `ROUTER_*` or `ANTHROPIC_*` variables. A test that exercises one of those patches it itself (a later `monkeypatch` wins).
- Fakes over mocks of internals: JEV is a function or a local echo server, a CLI is a `platforms.run` fake, a terminal
  is a fake backend. Shared fixtures go into `conftest.py`, plain helpers into a module such as `skillscan_helpers.py`;
  never import a fixture from another test module.
- The test name says what it checks; a comment only says why. `test_policy.py` checks the model policy across
  `config/*.json`, `test_site_browser.py` drives the project page in Chromium, Firefox and WebKit (`pip install -e .[ui]`,
  `python -m playwright install`; skipped without them, `.github/workflows/site.yml` runs it), `test_cli_manual.py` that `docs/cli.md` matches `manual.py`.
