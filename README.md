# AEA Energirådgiver

AEA is a read-only Home Assistant integration that combines the AEA Passiv archive with an AI energy advisor. HSEM remains the only energy controller. AEA reads HSEM diagnostics and selected Home Assistant state; it does not issue inverter, battery, or HSEM control commands.

## Install with HACS

Add this repository as a custom integration repository in HACS, choose a reviewed release, and install it. Updating AEA 1.1.0 to 1.2.0 preserves `/config/aea_passiv/archive.sqlite3`; do not install a second copy of the integration. Restart Home Assistant Core once, then add or open **AEA Energirådgiver** in Settings → Devices & services.

The passive archive works without an API key. To enable advice, enter a dedicated OpenAI key in the integration options. The key is stored in the Home Assistant config entry. It is not shown in sensors or logs; Home Assistant backups may include it. Protect those backups.

## Features

- Passive, bounded local SQLite archive of HSEM plan versions, selected states, source provenance, and application observations.
- Optional 24-hour Danish energy advice through the OpenAI Responses API with structured output and fact-reference validation.
- 07:00 morning analysis, afternoon analysis when complete next-day published prices are available, bounded extra plan-change analysis, manual analysis, latest-valid-result retention, and a local monthly USD limit. Ordinary analyses stay disabled until the blind model comparison has been reviewed and a model selected.
- One-time blind comparison button: three scenarios sent to Luna (`gpt-6-luna`) and Sol (`gpt-6.2-sol`), six calls maximum. Actual token use, reasoning tokens, estimated list cost, latency, and errors appear in a Home Assistant sensor. The comparison has a $1 cap within the same monthly budget and does not retry or resume after interruption.

The comparison is manually started after the key is configured. Model A/B identities are stored separately and can be revealed with `aea_passiv.reveal_model_comparison` after review. Keep **Enable ordinary AI analyses after model selection** off until the model has been chosen. One fresh HSEM snapshot may replace the synthetic winter scenario when its input is complete; all fixture scenarios are labelled synthetic.

## Development and tests

The integration requires no third-party Python packages beyond the dependencies bundled with Home Assistant. The included tests use Python 3.11+ standard library:

```sh
python -m unittest discover -s tests -v
```

Build the reproducible HACS/release asset with:

```sh
python tools/build_release.py --version 1.2.0
```

## Data handling

AEA stores its database below Home Assistant's configuration directory. It only requests `hsem.export_diagnostics` with `write_file: false`, and reads Home Assistant state/events. OpenAI calls send only the compact 24-hour analysis input, with `store: false`; the API key is used only in the HTTPS authorization header and is not included in the prompt. The external AI service processes the supplied energy facts. The integration does not control energy devices or change HSEM configuration.

See `CHANGELOG.md` for release history.

The response-only `aea_passiv.solar_history` action reads a fixed local energy archive if present. Historical forecasts are returned only when captured before the target day; missing intervals remain missing. Back up the instance before updating and keep the previous version available for rollback.
