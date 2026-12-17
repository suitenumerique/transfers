# Mocks of the external services

These mocks let you use the features that need an external service on the
development stack, without these services:

| Service | Mock | Feature |
|---|---|---|
| file-scanner | [`file_scanner.py`](file_scanner.py) | Antivirus scan of each file, scan statuses, rescan |
| DeployCenter | [`deploycenter.py`](deploycenter.py) | Entitlements: access to the app and to uploads |
| Drive | [`drive.py`](drive.py) | "Attach from Drive" picker and server-side import |

Each mock is one Python file that uses only the standard library. It runs in
the `python:3.14-slim` image, so there is nothing to build. The mocks are for
development only: they do not check what the real services check.

## Start

```bash
make start-mocks
```

This command starts the usual stack with [`compose.mocks.yaml`](../../compose.mocks.yaml)
on top of `compose.yaml`. The backend and the worker then also read
[`env.d/mocks/backend.mocks`](../../env.d/mocks/backend.mocks), after
`backend.local`. `make start` removes the mocks and starts the stack without them.
`make stop` and `make down` also stop the mocks.

To follow what the mocks receive:

```bash
docker compose -f compose.yaml -f compose.mocks.yaml logs -f file-scanner deploycenter drive
```

## File-scanner

The mock answers `POST /api/v2.0/scan-async`. After 3 seconds
(`MOCK_SCAN_DELAY`), it downloads the file from its presigned URL. Then it
posts a verdict to the webhook. It does not read the content. The file name
selects the verdict. The first marker that the name contains wins:

| Marker in the file name | Callback | Scan status in Transfers |
|---|---|---|
| `lost` | No callback | `pending`, until the reaper submits the file again |
| `eicar` | Verdict `malware` | `infected` |
| `flagged` | Verdict `flagged` | `error` (kind `file`) |
| `password` | Verdict `partial` | `unscannable` |
| `engine-error` | Verdict `error` | `error` (kind `transient`) |
| `undecryptable` | Job error, kind `file` | `error` (kind `file`) |
| `unreachable` | Job error, kind `transient` | `error` (kind `transient`) |
| _(no marker)_ | Verdict `clean` | `clean` |

A name that also contains `slow` waits 10 times longer, so you can see the
"scan in progress" state. A file that the mock cannot download gets a
`transient` job error.

The mock refuses a request (401) when a JWT claim is wrong: `iss`, `aud`,
`exp`, `htm`, `htu` or `bh` (the body hash). It does not verify the Ed25519
signature, because the standard library cannot. Thus the private key in
`backend.mocks` has no public key to configure.

## DeployCenter

The mock answers `GET` on any path with
`{"entitlements": {"can_access": ..., "can_access_reason": ...}}`.
Keycloak sends no `siret`, so the backend sends the `claim_defaults` value.

| Case | Answer |
|---|---|
| `user3@example.local` signs in or uploads | `can_access: false`, reason `not_activated` |
| Wrong `X-Service-Auth` key | 401 |
| A required query parameter is missing | 400 |
| Any other user | `can_access: true` |

Set these variables on the `deploycenter` service to change the rules
(comma-separated lists):

- `MOCK_DEPLOYCENTER_DENIED_EMAILS`: users without access.
- `MOCK_DEPLOYCENTER_DENIED_SIRETS`: organizations without access.
- `MOCK_DEPLOYCENTER_DOWN_EMAILS`: users that get a 503. The backend then
  serves the cached answer, or refuses access when it has none.

The backend keeps an answer for 10 seconds (`cache_timeout`). Wait that long
after you change a rule.

## Drive

The browser opens the picker at `http://drive.localhost:8990/sdk`. The worker
downloads the picked files from the same URL. Browsers resolve `*.localhost`
to the loopback address, and the `drive.localhost` network alias makes the
same name resolve to the mock inside Docker. The backend imports only from
`DRIVE_BASE_URL`, so the two URLs must be the same.

The picker shows these files:

| File | Behaviour |
|---|---|
| `meeting-notes.txt`, `budget-2027.csv` | Import correctly |
| `survey-export-60MiB.bin` | Imports in 3 encrypted chunks of 25 MiB |
| `slow-download-20MiB.bin` | Downloads at 2 MiB/s, so you can see the import progress |
| `eicar-test.txt` | Imports, then the scanner mock reports malware |
| `deleted-in-drive.pdf` | The download answers 404: the import fails |
| `wrong-size.txt` | The download is shorter than the announced size: the import fails |

The permalink (`/media/<id>/`) redirects to `/download/<id>/`, as the real
Drive redirects to its object storage. This exercises the redirect checks of
the import.
