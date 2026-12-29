# Changelog

## 1.5.1

- Correct Recorder coverage expectations for metrics combined from multiple source statistics, including the two inverter DC totals.

## 1.5.0

- Add a separate AI-analyse sensor, manual button, dashboard view, and one daily 07:00 local analysis without changing the Energibriefing schedule or output.
- Build a compact plain-text model input from 24-hour, 7-day, and 30-day Recorder statistics, current system status, and the available HSEM plan/prognosis horizon.
- Preserve per-period data coverage and unavailable values; calculate future import and battery-cycle estimates only when their inputs are complete. Do not estimate sales revenue without a verified settlement basis.
- Keep the latest successful deep analysis visible after a request error. Add no retries, schema validation, budget reservation, or HSEM/device controls.

## 1.4.1

- Fix the scheduled briefing callback so all five local update times run on Home Assistant's event loop.
- Continue with available measurements, Solcast and published prices when HSEM diagnostics or its current plan are unavailable; briefly mark the plan as unavailable in the snapshot.
- Give the briefing the heatmap's complete future hourly price averages and matching 2h/4h charging examples.

## 1.4.0

- Replaced schema-driven JSON output and fact-ID validation with a short, natural Danish plain-text briefing.
- Send current measurements, solar and price context, and the complete HSEM plan for the next 24 hours to GPT-6.2 Sol.
- Removed AI budget reservations, local budget enforcement, blind model comparison, and automatic retries.
- Keep the latest successful briefing and timestamp visible when an API request fails.
- Keep five daily update times and the existing dashboard entity layout; preserve the local archive and its historical data handling.

## 1.3.2

- Remove unsupported `uniqueItems` from the strict Responses JSON Schema while retaining duplicate fact-reference rejection in the local validator.
- Store only redacted HTTP 400 diagnostics (safe code, field, and recognized schema keyword) so a rejected request can be diagnosed without persisting the API response text.
- Preserve the explicit unknown-usage state and released budget reservation when the API rejects a request before returning usage.

## 1.3.1

- Aligned strict JSON Schema and local validation with the briefing prompt, including matching field, text-length, fact-reference, and list-size limits.
- Preserve a valid headline and core narrative when an optional EV or follow-up claim is malformed; omit the invalid optional field and retain a redacted diagnostic with field, reason, and text length where available.
- Permit concrete local clock times only when they match a time in the facts cited by that claim.
- Add collector diagnostics with source, field path, safe cause, and value type; normalize known JSON-safe HA values and reject unsupported values without logging their contents.
- Persist and expose a bounded per-attempt ledger for all outbound API calls, including retries, rejected outputs, token counts, reasoning tokens, cost, and explicitly unknown usage after transport/API failures.
- Keep `archive.py` and its existing archive format and historical data handling unchanged.

## 1.3.0

- Replaced the change-since-last-analysis report with a natural Danish rolling Energibriefing about recent operation and the next 24 hours.
- Added fixed local-time briefing slots at 06:00, 10:00, 14:00, 18:00, and 22:00; retained the manual refresh action and latest-valid-result retention.
- Raised the configurable local monthly budget ceiling to USD 9 and allowed six accepted analyses per day for the five scheduled briefings plus one manual briefing.
- Compactly summarize HSEM flows, complete three-hour low/high price periods, charge windows, solar and EV context instead of sending all 96 raw plan and price rows to the model. Incomplete intervals remain explicitly incomplete.
- Include the local time and configured time zone so the narrative can match the day's progression.
- Include fresh master/slave DC measurements with units and quality, and preserve the existing local archive, solar history reader, budget ledger, and backup hooks. No HSEM or device control was added.

## 1.1.0 (test candidate, not deployed)

- Bounded shared local solar archive reader; response-only action.
- Request-specific grounded-reference schema and unchanged local validation.
- 15-minute manual cooldown; separate accepted-analysis and attempted-analysis caps; persistent budget.
- Explicit execution and historical-result status.

## 1.0.4

- Filter HSEM plan slots to the rolling 24-hour horizon before applying the bounded slot limit.
- Check interval coverage for HSEM energy totals, Solcast forecasts, and price sources; incomplete periods are not presented as complete-day totals.
- Prorate interval energy for the first and last partial periods in a rolling horizon.

## 1.0.3 (candidate)

- Preserve response validation and grounding while reporting fixed, redacted diagnostic codes for schema, fact-reference, refusal, truncation, and JSON errors.
- Never persist model output or arbitrary exception text in rejection diagnostics.

## 1.0.2

- Udbygget rådgiverinstruktionen med praktiske 24-timers forklaringer og datagrundede råd om bilopladning.
- Adskilt engangstestkald fra den daglige ordinære analysetæller; ældre ledger migreres automatisk.
- Budgetoversigten summerer reasoning tokens på tværs af test og ordinære kald uden at dobbeltregne dem som output.
- Tilføjet målrettede regressionstests for kaldetæller, migrering, reasoning tokens og afviste AI-svar.

## 1.0.1

- Fixed options-flow construction for Home Assistant Core 2026.12.2; API key and existing options remain preserved.
- Loaded blind-comparison fixtures in the executor instead of synchronously in the event loop.
- Kept the 128 KiB source cap and classified rejected records as non-finite, non-JSON, or over-limit without logging source data.

## 1.0.0

- Combined AEA Passiv archive and AEA 1.0 read-only energy advisor in one Home Assistant integration.
- Added OpenAI Responses API advice, structured response validation, local budget accounting, and latest-valid-result retention.
- Added one-time blind Luna/Sol comparison in Home Assistant with a shared $5 monthly ledger and separate $1 comparison cap.
- Ordinary AI analyses default to disabled until the blind comparison has been reviewed and a model selected.
- Added Home Assistant sensor, manual action, and comparison result access without changing HSEM control.

## 0.1.0 - 2026-12-16

- First passive archive release.
- Versioned, compressed, deduplicated native HSEM plans and inputs.
- Bounded sampling, queue, storage, and diagnostics.
- SQLite-aware Home Assistant backup hooks.
- Read-only local backup verification utility.

