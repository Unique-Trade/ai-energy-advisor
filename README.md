# AEA Energibriefing

AEA is a read-only Home Assistant integration. HSEM remains the only energy controller. AEA reads HSEM diagnostics and selected Home Assistant state; it does not issue inverter, battery, or HSEM control commands.

## Features

- Preserves the existing passive, local SQLite archive of HSEM plans, selected states, source provenance, and application observations.
- Sends a compact read-only snapshot of current measurements, solar forecasts, published prices, and HSEM's next 24-hour plan to GPT-6.2 Sol.
- Shows one short, natural Danish Energibriefing as plain text, with relevant solar production, prices, battery planning, and illustrative EV charging periods.
- Runs at 06:00, 10:00, 14:00, 18:00, and 22:00 local time. The existing manual refresh button remains available.
- Uses the same complete future hourly price averages as the dashboard heatmap for concrete price and charging windows; an unavailable HSEM plan does not block a briefing from other available data.
- Keeps the latest successful briefing and timestamp visible if a later request fails. It makes one API request per scheduled or manual run and does not retry failed calls.
- Adds a separate read-only **AI-analyse** view with one daily 07:00 analysis and its own manual button. It compares Recorder totals for the latest hourly 24-hour window, 7 days, and 30 days with the available HSEM plan and forecast horizon.
- Shows actual Recorder coverage and missing days; the analysis never fills gaps. HSEM plan coverage is reported as available and can be shorter than 48 future hours because the native plan is aligned to the calendar horizon.
- Uses the same GPT-6.2 Sol Responses API plain-text path. The deep analysis is separate from the five Energibriefing runs and preserves its own latest successful result after an error.
- Remains advisory only. No HSEM or device control is added.

## Install with Home Assistant Marketplace

Add `Unique-Trade/ai-energy-advisor` as a custom integration repository and select the `main` branch. Download or update the integration from Marketplace, then restart Home Assistant Core once so the installed code loads. Do not install a second copy: the existing local archive at `/config/aea_passiv/archive.sqlite3` is preserved by an update.

The API key is stored in the Home Assistant config entry. It is not shown in sensor states or logs; Home Assistant backups may include it. OpenAI usage is billed by the provider. AEA does not apply a local spend cap or reserve API budget.

## Local tests

The integration uses only dependencies bundled with Home Assistant. The local tests use Python's standard library:

```sh
python -m unittest discover -s tests -v
```

## Data handling

AEA requests `hsem.export_diagnostics` with `write_file: false` and reads Home Assistant state plus read-only Recorder statistics. The API request sends a compact energy snapshot with `store: false`; the API key is used only in the HTTPS authorization header and is not included in the prompt. AEA does not change configuration, historical data, or energy-device state.

The response-only `aea_passiv.solar_history` action reads a fixed local energy archive if present. Historical forecasts are returned only when captured before the target day; missing intervals remain missing. See `CHANGELOG.md` for release history.
