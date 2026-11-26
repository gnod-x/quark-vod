# Unified Jellyfin2 Web architecture

This is the isolated **3.3.0a1** candidate; SQLite state schema remains **3**.
The package owns playback coordination, cinema management, controlled maintenance,
task execution and frontend assets. Jellyfin2, OpenList, FFmpeg, TMDB, Quark and
search services remain independent components. Hub owns the home-server entry point.

## Repository and runtime

| Source | Responsibility |
| --- | --- |
| `web/src/` and `web/build.mjs` | Authoritative HTML/CSS/native ES modules; independent deterministic build/tests |
| `static/admin*` and `admin_assets.py` | Packaged same-origin page and manifest/hash allowlisted resources |
| `app/main.py`, `cinema_api.py` | Single-worker HTTP API, cinema discovery, exact-file selection and playback |
| `workbench_api/library/operations` | Verified work keys, read-only previews, immutable execution plans and local operations |
| `workbench_media/metadata/calendar/people_images/legacy` | Fixed adapters for existing engines; each has independent gates and validation |
| `workbench_settings/memory*_api` | Revisioned non-secret preferences and future-only recognition overrides |
| `automation_*.py`, `workbench_child.py` | Shared queue, independent worker/children, bounded private history/events and cancellation |
| `integrations/hometheater` | Packaged source authority for optional cinema jobs |
| `integrations/jellyfin/scripts` | Project wrappers only; upstream FFmpeg/ffprobe are installed separately |

The frontend and backend are separate directories/builds in one repository.
There is no second repository or production Node server. One HTTP process and
one optional independent worker share an installed version/data directory/config.
The worker has at most two execution slots; workbench operations share its
existing queue rather than creating another scheduler. API startup does not start jobs.

## Workbench flow

Browser capability discovery and work reads do not launch AI or cloud writes.
A server-generated work key fixes category, canonical title/year and variant.
Only mapped STRM files and associated sidecars are eligible; arbitrary browser
paths, media URLs and commands are rejected. Explicit global operations use
exactly `{"kind":"global"}`.

The user chooses scope/parameters, requests a read-only preview and reviews its
changes. The server stores a private 15-minute frozen plan; run accepts that ID,
settings revision and an idempotency key. The worker rechecks identity, files,
permissions, configuration, library/work locks, Jellyfin protection and unresolved
write intents before each supported mutation. Unknown remote results retain
receipts and block blind retries. Read-only reconciliation never resends writes.

NFO/subtitle writes use existing atomic owner/mode/ACL/xattr-preserving helpers.
Metadata/People disk cleanup uses frozen exact candidates and descriptor-relative
unlink; Person API cleanup is a distinct operation. Calendar backfill only inserts
missing rows and does not change explicit subscriptions, pinning or preheat.
Details and limits are in [operations](workbench-operations.md) and
[manual stages](workbench-manual-stages.md).

## Playback and ownership

Jellyfin2 clients play configured STRM entries through Quark-VOD `/play` or
`/pending`, exact identity/save-intent coordination, OpenList and the bounded
media path. Jellyfin2 and separately installed FFmpeg perform media decoding.
The Web workbench does not replace the player, codecs, track selection or watch state.
The wrapper is source-only; no upstream FFmpeg/jq binaries are bundled.

IPTV/TVBox/EPG and danmaku are independent host/third-party integrations.
The workbench exposes configured same-origin entry points and explains missing
configuration; it cannot claim those external services/devices were verified.
The former Jellyfin traditional-library `auto_sync` is retired at settings,
API, enqueue and worker boundaries. It is not a supported optional runtime.

## Authentication, proxy and frontend

All management APIs use the shared Bearer dependency. The page keeps the token
only in memory and never places it in URLs, localStorage or iframe messages.
A refresh requires authenticating again, then `#tasks/<run-id>` can restore detail.
Existing tab hashes remain compatible. Five navigation groups cover cinema,
enhancement, tasks, storage/protection and settings/diagnostics.

Assets use content-addressed filenames and a manifest allowlist; the API verifies
the file hash, MIME and regular-file identity. HTML is no-store, assets immutable.
The same origin and reverse-proxy prefix are retained, including authentication.
A host proxy must explicitly forward `/admin-assets/admin-<hash>.js|css`.
The isolated host compatibility patch must be reviewed/applied before a future
host deployment. Never expose manifest/source paths through a generic proxy.

## Deployment and verification boundary

Upgrade API and worker together after stopping old writers and verifying backups.
No new scheduler/cron should overlap the existing owner. New write adapters are
opt-in and have separate gates; manually running once does not enable a schedule.
Schema remains 3; credentials, private databases, media and deployment paths stay
outside the public repository. Older binaries must not write state concurrently.

This candidate was built on one using synthetic files, databases and credentials.
See [acceptance](jellyfin2-web-acceptance.md) for exact evidence. Health, fixture
success and UI visibility do not establish real playback, AI, cloud writes,
public routing or production deployment.
