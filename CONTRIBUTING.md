# Contributing to ArmME

Use this repository for the Home Assistant integration: setup, entities,
state updates and recovery. The [pyfskelec SDK](https://github.com/RenierM26/pyfskelec)
handles the cloud protocol, device metadata checks, scoped partition and
zone readings, supported modes, Stay flags, scan dispatch and command
verification. Keep Home Assistant entity IDs, layouts, control policies,
admin checks, scheduling and persistent session recovery here. An SDK
capability or eligible target never overrides application permissions.

## Local checks

From the repository root, use Python 3.14 in a fresh virtual environment.
The test requirements and integration manifest both pin
the [pyfskelec deadline preview](https://github.com/RenierM26/pyfskelec/commit/331fe957f6ce42727663aba6493fc06b870ea52c)
by commit and SHA-256 with the async and MQTT extras. Keep these pins identical.

The preview still reports 0.3.12. In a reused development environment,
pip can keep the PyPI build instead. After installing the requirements,
replace just the SDK with `python -m pip install --force-reinstall --no-deps "$(grep '^pyfskelec' requirements-test.txt)"`.
A fresh environment does not need this step.

Tests run the integration and the installed SDK
against the **loopback simulator** in
[`tests/conftest.py`](tests/conftest.py). No cloud login, real panel or
Home Assistant configuration is needed. MQTT tests replace only the Paho
network client, not the SDK decoder or Home Assistant lifecycle.

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-test.txt
python -m pip check
python -m ruff check .
python -m ruff format --check .
python -m mypy --strict custom_components/fsk_armme tests
python -m pylint --disable=all --enable=attribute-defined-outside-init custom_components/fsk_armme
python -m pytest -q --cov=custom_components.fsk_armme --cov-report=term-missing
```

Use the same 88-column Ruff formatting and import ordering as Home
Assistant Core. The integration and `homeassistant` are first-party here.
Run `python -m ruff check --select I --fix .` and `python -m ruff format .`
to apply these conventions. The focused Pylint check catches attributes
first assigned during async setup (W0201). Declare these on the class
when they are only available after discovery.

Run `python -m mypy` from the repository root for the same strict checks.
Annotate the integration, simulator, fixtures and test helpers. Narrow optional
Home Assistant results before using them. Keep each `pytest.raises` block
focused on one operation (Ruff PT012) so a setup error cannot pass the test.

On Windows, create the environment with `py -3.14 -m venv .venv` and activate
it with `.\.venv\Scripts\Activate.ps1` in PowerShell instead of the first two
commands. The [integration workflow](.github/workflows/tests.yaml) runs
against the latest stable Core and the minimum Core from [hacs.json](hacs.json).
To reproduce the minimum job, add `"homeassistant==2026.12.3"` to the install
command above in a separate clean environment. GitHub also runs hassfest and
HACS validation.

## Preparing a change

- For behavior changes, add a regression test using synthetic data.
  The simulator can refuse a request (`panel.fail`), hold it in flight
  (`panel.pause`, `panel.started`, `panel.resume`) and count requests
  (`panel.calls`). Check both the entity state **and** what the integration
  did not send. See [the cancelled Open cases](tests/test_pr4_open_races.py).
- Keep credentials, identifiers, real logs and panel activity out of examples,
  screenshots and fixtures. Never send a live command to reproduce a bug.
  See [security reporting](SECURITY.md) for sensitive issues.
- If you change user-facing strings, update both `strings.json` and
  `translations/en.json` under [the component](custom_components/fsk_armme).
- Document user-visible changes under [Unreleased](CHANGELOG.md#unreleased).
  Explain any impact on entity identity, automations, permissions or recovery,
  and how users should upgrade. Include the checks you actually ran in the PR.

## Before a release

1. Match the Core minimum in [hacs.json](hacs.json) to the lower bound in
   [requirements-test.txt](requirements-test.txt). Match the exact published
   `pyfskelec[async,mqtt]` pin there to the
   [manifest](custom_components/fsk_armme/manifest.json). Do not ship a
   preview archive or branch reference.
2. Update the manifest version and move the unreleased notes into a dated
   section. Check the README against the installation path for that release.
   Keep the integration version separate from the SDK version.
3. Run the local checks and verify the PR checks. After merge, verify the
   exact revision and its checks before tagging. The tag must match the
   integration manifest version. Include upgrade steps in the release notes.
