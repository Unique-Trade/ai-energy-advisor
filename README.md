# AEA Passiv

AEA Passiv is a passive Home Assistant integration for recording versioned HSEM planning inputs, native plans, relevant application observations, and sampled energy measurements in a local SQLite archive. It does not control HSEM or inverter entities.

## Install

Install this repository through Home Assistant Marketplace as an integration. Select a reviewed version tag such as `v0.1.0`; do not install the floating `main` branch in production. Restart Home Assistant Core after installing, then add **AEA Passiv** from **Settings → Devices & services**. The integration uses a local configuration entry and does not request credentials or network access.

The repository has no production auto-deployment workflow. Updating an installed instance requires an explicit Marketplace update and a separately planned Core restart.

## Local tests

The test suite uses synthetic inputs and a local SQLite database. It needs Python 3.11 or later and no third-party packages:

```sh
python -m unittest discover -s tests -v
```

CI runs the same test suite on pushes and pull requests. The release builder makes a deterministic ZIP of the integration source; it excludes tests, local data, and this repository's history:

```sh
python tools/build_release.py --version 0.1.0
```

The output is `dist/aea_passiv-0.1.0.zip`. Its SHA-256 can be recorded with `sha256sum` or `Get-FileHash`.

## Data and privacy

The integration stores its database below Home Assistant's local configuration directory. It only reads Home Assistant state and events and requests HSEM diagnostics with file writing disabled. It does not issue controller commands, trigger replanning, or change settings. This repository contains no production archive, measurements, credentials, site identifiers, or backup files.

The local archive is separate from any existing energy archive. The integration's backup hooks quiesce its single SQLite writer while Home Assistant copies configuration data. Database growth has a 1 GiB limit and reports a capacity issue instead of deleting history.

See [CHANGELOG.md](CHANGELOG.md) for version history.
