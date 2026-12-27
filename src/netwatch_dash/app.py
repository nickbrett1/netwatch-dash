"""The dashboard's HTTP surface.

Read-only, and deliberately narrow. It answers what the release is responsible
for (`/healthz`) and what the producers wrote (the `/api/…` endpoints), and it
computes no alerts and sends none (memo v3 D5) — alerting stays `netwatch`'s job.

There is exactly one exception, and it is a *request* rather than a computation:
`POST /api/rerun/{check}` asks launchd to re-run one of the two daily bandwidth
checks now (see `runner.py`). It runs no producer itself — it starts the same
job the 04:00 schedule starts — and it is fenced to a fixed pair of jobs, a
header a cross-origin page cannot set, and a per-check cooldown. Everything else
here reads.

Three rules hold across every endpoint:

* **Never raise over a file.** A missing, empty or malformed file is a reported
  absence with a reason, never a 500. `/healthz` is a `siteMonitor` target, so a
  crash there would show as the Mac being down.
* **The CSV is never parsed per request** (schema §3) — ~8.4 MB/day, ~3 GB/yr.
  `/healthz` and the Phase 2 endpoints read `events.jsonl`'s bounded tail, which
  is cheap and rotation-proof; the CSV's reader is a tailer plus a rollup, and
  until it exists the inputs that live in it are named as not-read.
* **Unknown is never a good value** (schema §6). An absent field is `null`, an
  ignorable one is called out, and the drift the parser counts is returned rather
  than swallowed.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response

from . import buildinfo, csvrollup, icons, snapshot
from .landing import LANDING_HTML
from .runner import ACTION_HEADER, ACTION_HEADER_VALUE, CHECKS, Runner
from .settings import PROJECT, Settings

# How many records a collection endpoint returns when nobody asked for a number.
PROBE_DEFAULT_LIMIT = 60  # a 5-hour window at the 300 s cadence
SPEED_DEFAULT_LIMIT = 20  # a few weeks of daily runs
LAN_SPEED_DEFAULT_LIMIT = 20  # likewise: a few weeks of daily LAN runs, per peer
LINK_DEFAULT_LIMIT = 288  # a day of 300 s samples, per peer


def healthz_body(
    settings: Settings, now: datetime | None = None, csv: object | None = None
) -> dict:
    """The whole of ``/healthz``, as a plain function so it is testable alone.

    `csv` is an already-built snapshot when the caller has one (the app owns the
    rollup cache); otherwise the state is read here, without the csv — which is
    what the smoke gate and the unit tests want.
    """
    snap = csv if isinstance(csv, snapshot.Snapshot) else snapshot.build(settings, now)
    info = buildinfo.load(settings.build_info_path)
    producers = buildinfo.producer_report(info, settings.home)
    launcher = buildinfo.launcher_report()

    reasons = list(snap.status_reason())
    if not info.found:
        reasons.append(f"this payload cannot report its own build: {info.error}")
    if producers["skew"]:
        reasons.append(
            "installed producers differ from the ones this release ships: "
            + ", ".join(producers["skew"])
        )
    if producers["missing"]:
        reasons.append(
            "producers this release ships are not installed here: "
            + ", ".join(producers["missing"])
        )

    drift = snap.events.drift
    return {
        "status": snap.status,
        "status_reason": reasons,
        "version": info.get("version"),
        "commit": info.get("commit"),
        "build": info.as_dict(),
        "producers": producers,
        "launcher": launcher,
        "config": snap.config,
        "config_error": snap.config_error,
        # Owed to schema §6: a producer/schema separation has to become a visible
        # number rather than a silently missing panel. Both files are parsed now,
        # so both drifts are counted — a clean run of either is the invariant.
        "data": {
            "drift_count": drift.count + snap.csv.drift.count,
            "drift": {
                "events.jsonl": drift.as_dict(),
                "gateway_rtt.csv": snap.csv.drift.as_dict(),
            },
        },
        "sources": snap.sources(),
        "not_implemented": dict(sorted(snapshot.NOT_IMPLEMENTED.items())),
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # The seed runs here, at start-up, and not on the first request: it reads
        # up to `csv_tail_bytes` of a file that grows ~8.4 MB/day (schema §3).
        app.state.csv.prewarm(app.state.settings)
        yield

    app = FastAPI(
        title=PROJECT,
        summary="read-only view of the netwatch data files",
        lifespan=lifespan,
    )
    app.state.settings = settings or Settings.from_env()
    # One tailer for the process, not one per request: the cursor is the whole
    # reason the csv is affordable (schema §3).
    app.state.csv = csvrollup.RollupCache(app.state.settings.csv_tail_bytes)
    # The cooldown lives on the instance, so it is per-process and resets when the
    # dashboard restarts. That is the right scope: it exists to stop a burst of
    # clicks saturating the link, not to enforce a schedule.
    app.state.runner = Runner()

    # The API is read-only, GET-only and bound to one interface, and it exists to
    # be drawn somewhere else: the gethomepage `customapi` widget fetches from the
    # BROWSER, not from the homepage server, so without these headers a browser
    # blocks the response and the tile renders an error chip (2026-12-09).
    # `*` is the honest origin here — any page on the tailnet may read numbers
    # that are already on the tile. Nothing here mutates, so there is no
    # credentialed request to protect.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    def snap(now: datetime | None = None) -> snapshot.Snapshot:
        return snapshot.build_with_csv(app.state.settings, app.state.csv, now)

    @app.get("/", response_class=HTMLResponse)
    def landing() -> str:
        """The drill-in: the verdict, and the per-minute history behind it.

        The homepage tile is a summary; clicking it opens this, which fetches the
        app's own JSON rather than re-deriving anything (see landing.py).
        """
        return LANDING_HTML

    # --- the app icon -------------------------------------------------------
    # Generated by `icons.py` rather than read from a static directory: the
    # payload carries no static assets, and a generated module needs no
    # package-data wiring or build step. iOS fetches `apple-touch-icon` by
    # convention *and* by the <link> in the landing page; the PNG is opaque and
    # square because iOS applies its own corner mask and discards alpha.
    def icon_response(content: bytes, media_type: str) -> Response:
        return Response(
            content=content,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    def apple_touch_icon() -> Response:
        return icon_response(icons.png(icons.APPLE_TOUCH_ICON_SIZE), "image/png")

    @app.get("/icon-512.png", include_in_schema=False)
    def icon_512() -> Response:
        return icon_response(icons.png(512), "image/png")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon_ico() -> Response:
        return icon_response(icons.ico(), "image/x-icon")

    @app.get("/favicon.svg", include_in_schema=False)
    def favicon_svg() -> Response:
        return icon_response(icons.ICON_SVG.encode("utf-8"), "image/svg+xml")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def webmanifest() -> Response:
        return icon_response(
            json.dumps(icons.manifest()).encode("utf-8"),
            "application/manifest+json",
        )

    @app.get("/healthz")
    def healthz() -> dict:
        return healthz_body(app.state.settings, csv=snap())

    @app.get("/api/summary")
    def api_summary() -> dict:
        """Everything the tile needs, from one read."""
        return snap().summary()

    @app.get("/api/probe")
    def api_probe(limit: int = Query(PROBE_DEFAULT_LIMIT, ge=1, le=1000)) -> dict:
        return snap().collection("probe", limit)

    @app.get("/api/speed")
    def api_speed(limit: int = Query(SPEED_DEFAULT_LIMIT, ge=1, le=1000)) -> dict:
        return snap().collection("speed", limit)

    @app.get("/api/lan-speed")
    def api_lan_speed(
        limit: int = Query(LAN_SPEED_DEFAULT_LIMIT, ge=1, le=1000)
    ) -> dict:
        """The Mac<->peer LAN runs, grouped by peer: the internal wire's capacity.

        A separate endpoint from `/api/speed` because it is a separate question —
        the WAN runs measure the internet, these measure the switch and cable
        between two boxes we own — and a chart that mixed them would be one axis
        for two links.

        The answer carries both the flat `lan_speeds` list (every run) and
        `by_peer`: the same records split by the peer they measured, so the page
        draws one chart per link — Mac↔NAS at ~1 Gb, Mac↔ryzen at ~2.5 Gb — on
        its own scale rather than two very different capacities on one axis.
        """
        return snap().collection("lan_speed", limit)

    @app.get("/api/links")
    def api_links(limit: int = Query(LINK_DEFAULT_LIMIT, ge=1, le=5000)) -> dict:
        """Per-peer NEGOTIATED link speed, loss and RTT (`kind:"link"`).

        The question `/api/lan-speed` cannot answer: a link can carry almost
        nothing while iperf3 is the only thing asked, and a renegotiation to
        100 Mb/s is invisible to a WAN test. The answer carries the flat
        `links` list and `by_peer`, one entry per peer, newest activity first.
        """
        return snap().collection("link", limit)

    @app.post("/api/rerun/{check}")
    def api_rerun(
        check: str, x_netwatch_rerun: str | None = Header(default=None)
    ) -> dict:
        """Ask the host to re-run a daily bandwidth check now.

        `check` is one of the fixed pair in `runner.CHECKS` (`speed`,
        `lan-speed`) — never a job label, so the request cannot name a job the
        table does not. The action runs through launchd (§ runner.py), so what it
        starts is the same job the 04:00 schedule runs and the event it writes is
        indistinguishable from a scheduled run's.

        The header is a CSRF fence, not authentication: a cross-origin form
        cannot set a custom header without a preflight this app never answers.
        Unknown check and missing header are both client errors; the run itself
        reports its own failure in the body rather than by raising, so "the job
        is not loaded here" reads as a sentence, not a 500.
        """
        if check not in CHECKS:
            raise HTTPException(
                status_code=404,
                detail=f"no such check {check!r}; try {', '.join(sorted(CHECKS))}",
            )
        if x_netwatch_rerun != ACTION_HEADER_VALUE:
            raise HTTPException(
                status_code=403, detail=f"missing the {ACTION_HEADER} header"
            )
        return app.state.runner.rerun(check)

    @app.get("/api/link")
    def api_link() -> dict:
        """The link rate now, and every renegotiation in the window."""
        return snap().link()

    @app.get("/api/localise")
    def api_localise() -> dict:
        """Which hop the numbers implicate: forwarded path, or router CPU."""
        return snap().localise()

    @app.get("/api/incidents")
    def api_incidents() -> dict:
        """Loss, bursts and the last alert the producer raised."""
        return snap().incidents()

    return app
