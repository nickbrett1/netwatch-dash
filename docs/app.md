# The dashboard app

A read-only view of the netwatch data files, served by FastAPI. It computes no
alerts and sends none (memo v3 D5); alerting stays `netwatch`'s job. It is a
**LaunchAgent**, not a LaunchDaemon, bound to the tailnet address only, with no
authentication (memo v3 §3) — so the bind address is the whole of the access
control and the code never becomes a way to reach something the tailnet cannot.

The one thing that is not a read is `POST /api/rerun/{check}`: it asks launchd to
re-run one of the two daily bandwidth checks, so a reader who has just changed the
network does not have to wait until 04:00 to see the effect. It runs no producer
itself — it starts the same launchd job the schedule starts — and is fenced to a
fixed pair of jobs, a header a cross-origin page cannot set, and a per-check
cooldown (see "Re-running a daily check" below).

```
bin/netwatch-dash            exec python/bin/python3.13 -m netwatch_dash
python -m netwatch_dash      serve (no flags) · --version · --help
```

## Layout

| File | What it owns |
| --- | --- |
| `src/netwatch_dash/__main__.py` | the entry point: `--version`/`--help` *before* the ASGI import, then `serve()` |
| `src/netwatch_dash/settings.py` | every path and address, from the environment, with host defaults |
| `src/netwatch_dash/buildinfo.py` | reads `build-info.json` back out of the payload; compares shipped producers with installed ones |
| `src/netwatch_dash/app.py` | the HTTP surface |
| `src/netwatch_dash/snapshot.py` | one read of the live state, and the status that comes out of it |
| `src/netwatch_dash/events.py` | the bounded tail-reader for `events.jsonl` |
| `src/netwatch_dash/parse.py` | the tolerant parsers (the data contract, `schema/netwatch-data.md`) |
| `src/netwatch_dash/runner.py` | re-runs a daily bandwidth check via launchd — the one action on the surface |

`--version` and `--help` deliberately do not import the ASGI stack: the Buildkite
smoke gate probes them against the assembled payload on the macOS agent, and a
gate that fails because of an import a *different* machine lacks is a gate failing
for a reason that is not the payload's. The gate then starts the payload for real
and reads `/healthz` back, so "the flags answer" and "the app serves" are two
separate verdicts rather than one check standing in for the other
(`docs/release-payload.md`, "At smoke time").

## The app icon

The landing page is installable to an iOS/Android home screen, and the icon is
**generated in Python** (`src/netwatch_dash/icons.py`) rather than shipped as a
file: the payload has no static directory, and a module needs no package-data
wiring or build step. The icon is a dark screen with a green→blue network pulse
(the chart colours) whose ends are nodes.

| Route | Answer |
| --- | --- |
| `/apple-touch-icon.png`, `/apple-touch-icon-precomposed.png` | 180x180 opaque RGB PNG — iOS discards alpha, so it is opaque by construction |
| `/icon-512.png` | 512x512 PNG for the manifest |
| `/favicon.svg` | the same motif as vector (rounded rect for the tab) |
| `/favicon.ico` | 16/32/64 PNG-in-ICO entries |
| `/manifest.webmanifest` | name, short_name, standalone display, theme/background `#0f1117`, the two icons |

The `<head>` links all of these and sets `apple-mobile-web-app-capable`,
`apple-mobile-web-app-title`, `apple-mobile-web-app-status-bar-style` and
`theme-color`. Nothing sits at these paths before; the routes are part of the
app, so a redeploy/restart of the payload serves them — no extra deploy step.

## Configuration

Nothing is required and nothing is compiled in. `deploy/install-host.sh` writes
`$HOME/.config/netwatch-dash/env`; the launchd job inherits it.

| Variable | Default |
| --- | --- |
| `NETWATCH_DASH_BIND` | `127.0.0.1:8791` — loopback, **not** `0.0.0.0`. The installer writes the tailnet address (`100.77.144.14:8791`); the default has to be the one that cannot be reached from off-host, because there is no auth to fall back on |
| `NETWATCH_DASH_STATE` | `~/.local/state/netwatch` |
| `NETWATCH_DASH_GWCSV` | `~/netwatch/gateway_rtt.csv` |
| `NETWATCH_DASH_CONFIG` | `~/.config/netwatch/config` |
| `NETWATCH_DASH_TZ` | `America/New_York` — render only; the canonical internal time is `unixtime` (schema §1) |
| `NETWATCH_DASH_BUILD_INFO` | discovered (see below) |
| `NETWATCH_DASH_HOME` | `$HOME` — the root the installed producers are looked for under |

A bind that is not `host:port` raises at start rather than at request time: a
service that cannot listen should say so once, not answer 500 to every request.

### Finding `build-info.json`

`scripts/build-payload.sh` writes it to `<payload-root>/share/netwatch-dash/`.
The bundled interpreter is installed at `<payload-root>/python`, so `sys.prefix`'s
parent is the payload root; a source checkout is found relative to the module.
Both are tried, because the same code runs in both places. An explicit
`NETWATCH_DASH_BUILD_INFO` wins and is used **even if it does not exist** —
naming a file means the answer should be about that file, not about whichever one
was discovered instead.

## `GET /healthz`

Always `200`, always JSON, never raises. It is a `siteMonitor` target, so a
failure here would be a false alarm about the Mac rather than a fact about the
dashboard; a file it cannot read is a *reported absence*.

```json
{
  "status": "warn",
  "status_reason": ["RTT_ALERT=off on the host: …", "not read yet - …"],
  "version": "0.1.15", "commit": "deadbeef…",
  "build": {"found": true, "path": "…", "tag": "v0.1.15", "target": "aarch64-apple-darwin",
            "built_at": "…", "python": {…}, "wheel": {…}, "dependencies": {…}},
  "producers": {"shipped": {…}, "installed": {…}, "skew": [], "missing": ["netwatch"]},
  "launcher": {"found": true, "path": "…/fetch-launch.sh", "version": "0.1.18", "sha256": "…"},
  "config": {"RTT_ALERT": "off", "RTT_WARN_MS": "25.0", "RTT_EXCESS_MS": "10.0"},
  "config_error": null,
  "data": {"drift_count": 0, "drift": {"unknown_fields": [], "bad_lines": 0, …}},
  "sources": {"events": {…}, "config": {…}, "csv": {"read": false, "reason": "…"}},
  "not_implemented": {"/api/localise": "needs the csv targets …"}
}
```

Five things it says, and why each is shaped the way it is:

- **`version`/`commit` come from `build-info.json`, never from a constant.** A
  constant is true in exactly one of the two places this code runs — a wheel
  unpacked on a host, or a checkout in CI — and a lie in the other. A payload
  that cannot read its own build says so (`build.found: false`, with the reason).
- **`producers.skew` and `producers.missing` are counted, and kept apart.** Skew
  is a host running a *different* producer; missing is a host running *none* of
  it. Both are normal on a machine the producers do not run on (a CI agent, a
  laptop), so neither is an error — the count is the signal (schema §6). On
  mac-studio both are empty as of 2026-09-20, when `deploy/install-host.sh`
  installed the payload's `gwping.py` over the drifted one; before that
  `gwping.py` sat in `skew`, and the drifted copy was the reason `/api/summary`
  reported `en0_errors: null` — the `# iferrs` marker §8 reads was never written
  by the version running (producers/README.md).
- **`launcher` is what started this payload, read back from the three variables
  `fetch-launch.sh` exports on the way out.** A payload started by hand (a test,
  `python -m netwatch_dash`) reports `found: false` rather than a guess. The
  values are the launcher's own belief about itself — its version and digest can
  lag this payload by one start, because a swap takes effect next start — so they
  are reported, never corrected here.
- **`config` is the whitelist, so `NTFY_TOPIC` cannot appear.** `parse_config`
  drops it by not listing it; a test asserts the token cannot reach a response
  even when it is in the file (schema §5). Verified against the host's own config
  file, not only a fixture.
- **`data.drift_count` is the parser's count over the real log.** Zero across the
  full 2012-line `events.jsonl` as captured (2026-09-20), which is the invariant
  schema §6 asks CI to hold: a non-zero count means producer and schema have
  separated, and it is a number rather than a missing panel.
- **`status`** is `unknown` only when there is nothing to derive it from (no
  usable probe); otherwise it is the health signals. Every reason is printed, and
  every `ok` is qualified by what was *not* looked at — an unqualified green light
  is the failure this list exists to prevent.

## The data endpoints

| Endpoint | Reads | Phase |
| --- | --- | --- |
| `/api/summary` | everything below, as one object for the tile — status, its reasons, the inputs it used, the newest probe and speed test, the state files, drift and sources | **2 — built** |
| `/api/probe` | the most recent `kind: "probe"` events (oldest first), `?limit=` 1–1000 | **2 — built** |
| `/api/speed` | the most recent `kind: "speed"` events | **2 — built** |
| `/api/lan-speed` | the most recent `kind: "lan_speed"` events — the daily Mac↔peer iperf3 runs, charted separately from the WAN runs and from each other (one axis per link). Carries the flat `lan_speeds` list and `by_peer`, the same records grouped by the peer's address (one section per wire, headed with its `peer_name` when named), so a 2.5 Gb peer (ryzen, hub, …) is never drawn on a 1 Gb peer's scale. Peers are data from the producer's `LAN_PEERS`, not a list in this code: adding one needs only the host config | **2 — built** |
| `/api/links` | the most recent `kind: "link"` samples — one record per peer per run, carrying the **peer's own** negotiated rate (`ethtool` over ssh) plus ping loss/RTT from here. Carries the flat `links` list and `by_peer`, the same records grouped by the peer's **name** (the address is an attribute that moves; `addresses` lists every one sampled), which is what the Now tiles are built from. Not a status input (§7): a peer at 100 Mb/s colours its own tile and nothing else | **2 — built** |
| `/api/link` | `media` history and the `# link_change` markers — renegotiation / bad-cable, **for this host's own interface** | 3 |
| `/api/localise` | which segment is at fault: the csv targets (`gw`/`wire`/`wl`/`net`) with their history (`series` — per minute for the newest six hours, hourly beyond, each row carrying `bucket_s`) and `# iferrs` deltas, with the `reading` verdict **and the fault condition it came from** (§7.1) | 3 |
| `/api/incidents` | the `# loss` / `# burst_*` markers, `.last_alert`, `.rtt_streak` | 3 |

### `POST /api/rerun/{check}` — the one action

`check` is `speed` or `lan-speed`: the two daily bandwidth checks, named the way
their sections are. Anything else is a `404`, and the job label is looked up in a
table in `runner.py` rather than built from the request — an endpoint that could
name any job would be a way to run anything on the host.

The action does **not** run `netwatch`. It runs
`launchctl kickstart -k gui/$UID/<label>`, so what it starts is the *same* job the
04:00 `StartCalendarInterval` starts — same program, same environment
(`SPEEDTEST_SERVER_IDS`, `LAN_PEER_MODE`, the interpreter the plist pins), same
logging — and the run it produces is indistinguishable from a scheduled one. This
is also what `deploy/install-host.sh` already uses to adopt a replaced producer,
so it is an existing mechanism made reachable, not a new one. `-k` means "kill if
running, then start", so a click that lands on top of a scheduled run replaces it
rather than queueing a second.

```json
{"check": "speed", "label": "com.nickbrett.netwatch.speed", "started": true,
 "detail": "launchctl kickstart gui/501/com.nickbrett.netwatch.speed",
 "cooldown_s": 120.0}
```

A refusal for any reason is the same shape with `started: false` and a `reason`
sentence — no `launchctl` on the host, the job not loaded, a timeout:

```json
{"check": "lan-speed", "label": "com.nickbrett.netwatch.lan-speed",
 "started": false, "reason": "launchctl kickstart gui/501/… failed: Could not find service …",
 "detail": "…", "cooldown_s": 120.0}
```

Three fences, because this is the only write on an unauthenticated surface:

- **A fixed job table**, never assembled from the request (above).
- **A required header**, `X-Netwatch-Rerun: 1`. A `403` without it. The CORS
  grant is `allow_methods=["GET"]` (added 0.1.46 so a browser can read the JSON
  for a gethomepage `customapi` tile), so a cross-origin POST preflight is
  refused with `400` and never advertises `POST` — a page the reader merely
  visited cannot start a bandwidth test behind their back. It is a CSRF fence,
  not authentication; the bind address is still the whole of the access control.
- **A per-check cooldown**, 120 s by default, held in the process. A bandwidth
  test saturates the link it is measuring, so a retry loop would corrupt the very
  numbers the button exists to refresh. A second call inside the window is
  refused with `retry_after_s`; the two checks are limited independently. The
  cooldown is recorded on the *attempt*, so a job that is not loaded says so once
  rather than inviting a click loop.

The cooldown resets when the dashboard restarts, which is the right scope: it
exists to stop a burst of clicks, not to enforce a schedule — the schedule is
launchd's, and it is untouched.

`/healthz` names the ones that do not exist yet, with the reason, so a missing
endpoint is a documented absence rather than a 404 to interpret.

`/api/probe` and `/api/speed` both return `returned`, `in_window` and
`truncated`. That trio is not decoration: *"no data"* and *"no data in the window
I read"* are different answers, and a page that cannot tell them apart will draw
an empty chart over a full file.

### Rules the readers are built to

- **The CSV is never parsed per request** (schema §3) — ~8.4 MB/day, ~3 GB/yr. It
  is read by a tailer into a per-minute rollup, and the endpoints read the
  rollup. A byte offset is only valid while the file grows, so the reader
  invalidates it on inode change or `size < offset` (memo v3 §2, item 8 — an open
  gap, specified but not implemented).
- **The seed is the whole file, and the rollup keeps three days** (schema §3).
  The seed used to be a bounded 4 MiB tail (~12 h), which capped the drill-in's
  reach *silently*: a chart that stops twelve hours ago looks like a network that
  was quiet twelve hours ago. The file is the producer's own rotated record, so
  reading all of it is the honest seed; an explicit byte bound is still honoured
  for a caller that wants one. The history is reported per minute for the newest
  six hours and folded to hourly buckets beyond, each row carrying `bucket_s`, so
  a three-day window costs ~430 points per target rather than ~4,300. The window
  carries `tail_bytes` (the seed bound; 0 = whole file) beside `truncated`
  (which describes the last *read*, and so is true of every incremental read),
  because a panel has to say *why* its left edge is where it is: the file begins
  earlier than the chart, or the seed was bounded.
- **`events.jsonl` is read as a bounded tail** (`events.py`, 1 MiB default).
  Cheap enough per request, but not unbounded, and the bounded read *also*
  sidesteps the rotation gap: there is no persisted offset to invalidate, so a
  rotated or truncated file is a shorter tail rather than a pointer into a
  different file. `bytes_read`, `lines` and `truncated` are in every answer.
- **Record order is not trusted.** The real file is append-ordered; the captured
  fixture is not, and a reader that trusted position would answer with whatever
  line happened to be last. Everything is ordered by the record's own `ts`, and a
  record whose `ts` cannot be parsed is dropped *and counted* — it cannot be
  placed in time, so it cannot be used.
- **A torn tail is not drift.** The writer appends to a file a reader may open
  mid-write, so a final line that does not parse is discarded silently. A final
  line that *does* parse is a record and is subject to the contract like any
  other — otherwise the last line of every file would be exempt.
- **`unknown` is never coerced, in either direction.** A missing field is `null`,
  an unrecognised field/marker is counted into the drift number (schema §6), and
  an absent `media` is *unknown*, not a bad link — the mirror error to reading
  unknown as good.

### Two judgement calls, recorded

- **`link_ok` is three-valued.** `media` naming a rate **>= 1000Base-T**
  (`1000baseT`, `2500Base-T`) is `true`; `media` present and naming a lower or
  unreadable rate (`100Base-TX`, `10Base-T`, `autoselect`) is `false` and moves
  the status to `crit`, because that is the renegotiation canary (schema §7);
  `media` absent is `null` — unknown, and it moves nothing. The rule parses the
  numeric speed, so a 2.5 Gb link-up is healthy rather than a false fault.
- **`.rtt_streak` is reported and never passed to the status.** The streak counts
  consecutive over-threshold *gateway* probes, and gateway RTT is not a health
  input (schema §7); the producer's own `RTT_ALERT=off` default says the same.
  It is rendered with its provenance, like the gateway RTT beside it. Throughput
  *is* a status input (§7's table) — but only a current measurement: a days-old
  speed test is not evidence about the link now, so a stale one is ignored rather
  than reported as either good or bad.
- **The forwarded path is judged on its excess over the gateway** (schema §7.1),
  with `RTT_WARN_MS` demoted to a backstop for a path that is slow everywhere.
  The reason is arithmetic rather than taste: the forwarded path contains the
  router, so measuring it absolutely measures the router too. At the host's
  original `RTT_WARN_MS=4.0` the rule fired on 120 of 120 live minutes — the
  path's own minimum was 5.42 ms — which made the verdict constant and therefore
  empty. The residual's floor is ~0 ms whatever the router is doing, so 10 ms
  above the router means the WAN and nothing else. `reading.fault` names which
  of the two conditions fired, and a gateway spike can only ever *lower* the
  status now, because it only ever shrinks the residual.
