# Changelog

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
