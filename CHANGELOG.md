# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- ✨(frontend) preview images and PDFs in the browser: the service worker
  decrypts the file, and a preview counts as a download for receipts and
  single-use links (#54)
- ✨(frontend) let senders preview their files before and after they send
  them, and keep the key of a confidential transfer in the sending browser
  until the transfer expires (#54)
- ✨(frontend) show an icon for each file type and each history event (#54)
- ✨(back) record the downloads and previews of each deposit in the history
  (#54)

### Changed

- ⬆️(frontend) move from ui-kit 0.23 and cunningham-react to
  ui-components 2.0 (#54)
- ♻️(deposits) only the owner of a deposit space can deactivate its
  deposits. Members can still rename them (#54)

### Fixed

- 🐛(frontend) check the Drive relay before the picker opens, with a 5 s
  limit, and check it again when the tab gets the focus (#54)
- 🐛(deposits) count the size of a deposit once, as the API stores it
  (encrypted) (#54)
- 🐛(deposits) a code request for a deleted or closed space gets a 410, and
  the page says when no code attempts remain (#54)

### Security

- 🔒(deposits) count deposit space share notices in the agent's
  `THROTTLE_USER_OUTBOUND_RECIPIENTS` budget, and send one address at most
  `THROTTLE_DEPOSIT_SPACE_NOTICES_PER_EMAIL` notices (`5/day`), one per
  space. Removing a member or deleting a space gives nothing back
- 🔒(logs) write `REDACTED` in place of the tokens that URLs carry, in the
  Caddy, Gunicorn and Django logs
- 🔒(deps) move the backend image to Python 3.14.11 (CVE-2026-119170) with
  uv 0.13.15
- 🔒(deps) refresh libssl3t64 to 3.5.10-1~deb13u1 (CVE-2026-84786,
  CVE-2026-88823, CVE-2026-95691, CVE-2026-95692, CVE-2026-107493,
  CVE-2026-107494, CVE-2026-107496, CVE-2026-121482, CVE-2026-124709) and
  libc6 to 2.41-12+deb13u6 (CVE-2026-84243, CVE-2026-136270) in the
  backend images
- 🔒(deps) bump Vite to 8.1.7 (CVE-2026-140097): the flaw only affects a
  dev server open to the network, not the production build

### Deployment

- Drive picker: the target Drive must set `SDK_ENABLED=True`.
- Access logs collected before this release still hold the full URLs,
  tokens included. Purge them, or restrict who can read them.

## [0.6.1] - 2026-12-03

### Security

- 🔒(deps) bump Django to 5.2.20 (CVE-2026-132092, CVE-2026-124827,
  CVE-2026-115868, CVE-2026-125673, CVE-2026-119642, CVE-2026-127929,
  CVE-2026-132809), with the fixes of 5.2.18 and 5.2.19

## [0.6.0] - 2026-12-02

### Added

- ✨(deposits) let agents receive files from people without an account:
  deposit spaces with a public link, and anonymous sends on `/send` to an
  address that matches `INBOX_RECIPIENT_EMAIL_REGEX` (#45)

### Fixed

- 🐛(back) use the container IP as `Host` in the healthcheck, and pin the
  base images by digest (#53)
- 🐛(frontend) allow the Drive origin in the CSP `connect-src`. Without it,
  the Drive picker did not add the selected files to the form (#56)

### Security

- 🔒(deps) refresh the backend base images for libc6 2.41-12+deb13u5
  (CVE-2026-19499, CVE-2026-5435) (#55)

### Deployment

- Run the migrations (migration 0014).
- Optional new settings: `DEPOSIT_*`, `INBOX_RECIPIENT_EMAIL_REGEX`,
  `INBOX_RETENTION_DAYS`, `THROTTLE_DEPOSIT*` and four throttle scopes (see
  the README). The CORS configuration allows the `x-deposit-token` header.
- Frontend: set `TRANSFERS_FRONTEND_DRIVE_ORIGIN` to the origin of
  `DRIVE_BASE_URL` when the Drive picker is on.

### Internal

- 🔧(release) add `make release`, `bin/release.py` and this changelog

### Known issue

- Python 3.14.10 stays affected by CVE-2026-119170 until 3.14.11 is released
  and available through uv.

## [0.5.3] - 2026-11-16

### Security

- Build Caddy 2.11.9 with Go 1.26.11 (GO-2026-6809, GO-2026-6859),
  golang.org/x/net 0.62.0 (GO-2026-6860, GO-2026-6866) and
  klauspost/compress 1.20.4 (GO-2026-6865).
- Build lprobe 0.2.3 with Go 1.26.11 and x/net 0.62.0. go-jose is no longer
  forced: Caddy 2.11.9 and lprobe 0.2.3 pull fixed releases
  (GHSA-mgcc-cww5-fp2q).
- Refresh zlib1g to 1:1.3.dfsg+really1.3.1-1+deb13u1 in the backend images
  (CVE-2026-76844, CVE-2026-85091).
- Scalingo: move the downloaded Caddy binary from 2.11.4 to 2.11.9.

### Known issue

- Python 3.14.10 stays affected by CVE-2026-119170 until 3.14.11 is
  released and available through uv.

### Internal

- Add Playwright end-to-end tests on an isolated stack (`make e2e`).

## [0.5.2] - 2026-11-02

### Security

- Move the backend image to Python 3.14.10 (CVE-2026-115557).
- Build Caddy and lprobe with go-jose 4.1.7 (GHSA-mgcc-cww5-fp2q).
- msgpack 1.2.4 (dev only, CVE-2026-114613).

## [0.5.1] - 2026-10-27

### Security

- Bump djangorestframework to 3.18.2 (GHSA-33wh-fxxf-88vv,
  GHSA-3547-9m27-7rxg, GHSA-xw6w-gcfp-cf8m) and certifi to 2026.10.23
  (GHSA-6q48-6c7w-9gw2).

### Fixed

- Bound the OIDC provider calls (token, JWKS, userinfo) with a timeout:
  `OIDC_CONNECT_TIMEOUT` (3 s) and `OIDC_READ_TIMEOUT` (10 s). An
  unreachable provider now fails the login instead of holding a gunicorn
  worker until it is killed.

## [0.5.0] - 2026-10-22

### Deployment

- `WORKER_BROKER_URL` replaces `CELERY_BROKER_URL` (Redis >= 7,
  `noeviction`). The worker runs `python worker.py`: drop the beat and
  flower containers. Entitlements stay allow-all until
  `ENTITLEMENTS_BACKEND` is set.

## [0.3.4] - 2026-10-26

### Security

- djangorestframework 3.18.2 (GHSA-33wh-fxxf-88vv, GHSA-3547-9m27-7rxg,
  GHSA-xw6w-gcfp-cf8m).
- certifi 2026.10.23 (GHSA-6q48-6c7w-9gw2).

## [0.3.0] - 2026-09-18

### Added

- Each recipient of an emailed transfer has a delivery state (sending,
  failed, sent, opened, downloaded) shown on the transfer page; the send
  no longer waits on email delivery. Opt-in download receipts email the
  sender when a recipient has fetched the files (all of them, or what was
  taken after `TRANSFER_DOWNLOAD_RECEIPT_DELAY`, one email per recipient).

### Changed

- The scan wait budget scales with the file size instead of a fixed
  timeout (`SCAN_WAIT_BASE_SECONDS` + `SCAN_WAIT_SECONDS_PER_GIB` × size),
  shared by the page, `/rescan/` and the reaper, which no longer
  re-submits a scan still running.

### Fixed

- Large encrypted downloads survive interruptions: the decryption key
  outlives the Service Worker (Firefox kills it mid-download), the
  download manager can pause and resume (Chrome), a resume on a one-shot
  transfer is let through during its grace window on a signed capability,
  and the page tells the recipient what to do when the browser cannot
  resume (Firefox).
- Deep links to the SPA answer 200 again behind Caddy.

### Deployment

- Migration 0007 (recipient tokens, download receipts): run `migrate`.
- New settings, all optional: `TRANSFER_DOWNLOAD_RECEIPT_DELAY` (3600 s),
  `SCAN_WAIT_BASE_SECONDS` (120), `SCAN_WAIT_SECONDS_PER_GIB` (600).
- Emailed links now carry a per-recipient `?r=` token; links sent before
  this release keep working, unattributed.

Earlier releases (0.1.0, 0.2.0, 0.3.1 to 0.3.3, 0.4.0) have no release
notes. See their git tags.

[unreleased]: https://github.com/suitenumerique/transfers/compare/v0.6.1...main
[0.6.1]: https://github.com/suitenumerique/transfers/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/suitenumerique/transfers/compare/v0.5.3...v0.6.0
[0.5.3]: https://github.com/suitenumerique/transfers/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/suitenumerique/transfers/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/suitenumerique/transfers/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/suitenumerique/transfers/compare/v0.4.0...v0.5.0
[0.3.4]: https://github.com/suitenumerique/transfers/compare/v0.3.3...v0.3.4
[0.3.0]: https://github.com/suitenumerique/transfers/compare/v0.2.0...v0.3.0
