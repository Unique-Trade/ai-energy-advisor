# Changelog

## 1.2.0

- Contextual advice with prior accepted analysis and material plan-change comparison.
- Morning and published-next-day-price triggers, with bounded extra plan-change analysis.
- Expiration and freshness metadata, persistent trigger deduplication and unchanged budget safeguards.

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
