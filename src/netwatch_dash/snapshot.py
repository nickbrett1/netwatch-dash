"""One read of the live state, and the status that comes out of it.

Every endpoint renders a piece of the same read, so the read lives here rather
than in the routes: two endpoints answering from two reads is how a page ends up
showing a probe the status never saw.

What this deliberately does **not** do:

* It does not read the RTT CSV. It is ~8.4 MB/day and must never be parsed per
  request (schema §3); its reader is a tailer and a rollup (Phase 3).
* It does not pass `rtt_streak` into the status. The streak counts consecutive
  over-threshold *gateway* probes, and gateway RTT is not a health input
  (schema §7) — the producer's own `RTT_ALERT=off` default says the same thing.
  The streak is still reported, as a diagnostic with its provenance (schema §7's
  table row, "Gateway RTT — diagnostic only").
* It computes no alerts and sends none (memo v3 D5). Alerting is `netwatch`'s.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import csvrollup, events
from .parse import (
    BEYOND_ROUTER,
    PATH_CEILING,
    derive_status,
    media_is_gigabit,
    parse_config,
    parse_last_alert,
    parse_streak,
    path_excess_ms,
    path_fault,
    speed_is_stale,
)
from .settings import Settings

# The contract's signals that are deliberately *not* status inputs, named in
# every answer so their absence reads as a decision rather than an oversight.
NOT_STATUS_INPUTS = (
    (
        "peer RTT and peer loss (probe `peer_ms`/`peer_loss_pct`): §7 lists them as "
        "health signals but leaves them out of the derivation, because a busy peer "
        "is not a path fault. Reported in /api/localise as evidence instead."
    ),
    (
        "Negotiated link speed (`kind: link`, one sample per peer): the peer's own "
        "ethtool rate plus a ping from here, drawn on the peer's own tile. Not a "
        "status input, for the same reason as LAN throughput: it describes one "
        "wire, not the path the status derives from."
    ),
    (
        "LAN throughput (`kind: lan_speed`, one run per peer — NAS, ryzen, …): a "
        "capacity measurement of the wire between our own boxes, reported per "
        "peer in /api/lan-speed and drawn on the drill-in. It is not a status "
        "input — the WAN `speed` run is the one §7 lists — so a slow LAN run "
        "colours its own tile and nothing else."
    ),
)

# Endpoints that exist by name and not by behaviour, and why. Empty now: the
# csv rollup was the last thing owed.
NOT_IMPLEMENTED: dict[str, str] = {}

# The fields a probe view carries: the schema's field set and nothing else, so a
# field the producer adds shows up as drift rather than as a silent extra key.
PROBE_FIELDS = (
    "ts",
    "gw",
    "iface",
    "rtt_ms",
    "loss_pct",
    "media",
    "link",
    "rx_mbps",
    "saturated",
    "peer",
    "peer_ms",
    "peer_loss_pct",
)
SPEED_FIELDS = ("ts", "dl_mbps", "ul_mbps", "ping_ms", "server")
# The Mac<->peer LAN test's field set, and nothing else, so a field the producer
# adds shows up as drift rather than as a silent extra key. `peer_name` is the
# human label ("nas", "ryzen"); it is absent on a single-peer run, so the peer
# address is the fallback identity.
LAN_SPEED_FIELDS = ("ts", "peer", "peer_name", "dl_mbps", "ul_mbps")
# A peer's NEGOTIATED link sample: the rate its own NIC reported, plus this
# host's ping of it. `duplex` may be absent; `loss_pct`/`rtt_ms` may be absent
# when the interface was readable but the ping was not — neither is zeroed.
LINK_FIELDS = ("ts", "peer", "peer_name", "speed_mbps", "duplex", "loss_pct", "rtt_ms")

# How many LAN runs a per-peer group carries in `/api/summary`. The drill-in's
# chart reads the roomier `/api/lan-speed`; this is only the newest-run-per-peer
# the Now tiles need, and a bounded number keeps a summary a summary.
LAN_SUMMARY_RUNS = 20

#: kind -> (the view builder, the record list the bounded tail actually held).
#: One table so `/api/probe`, `/api/speed` and `/api/lan-speed` cannot disagree
#: about which list a kind reads or what the answer is keyed by.
COLLECTIONS = {
    "probe": ("probe_views", "probes"),
    "speed": ("speed_views", "speeds"),
    "lan_speed": ("lan_speed_views", "lan_speeds"),
    "link": ("link_views", "links"),
}


def _number(value: object) -> float | None:
    """A JSON number as a float, or None.

    `bool` is excluded deliberately: `True` is an `int` in Python, and a
    saturated flag read as a loss figure is exactly the kind of quiet coercion
    the contract forbids (schema §6).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _config_number(config: dict[str, str], key: str) -> float | None:
    value = config.get(key)
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _read_text(path: Path) -> tuple[str | None, str | None]:
    if not path.is_file():
        return None, "not present"
    try:
        return path.read_text(encoding="utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"


def link_ok(probe: dict | None) -> bool | None:
    """Whether the link is at or above gigabit, from the probe's `media`.

    Three-valued, because "no media recorded" and "media recorded below
    gigabit" are different facts: the first is unknown and the second is the
    renegotiation canary (schema §2, §7). Absent `media` is never healthy *and*
    never a fault — it is unknown. A rate >= 1000Base-T is healthy; 2500Base-T
    links up are healthy too.
    """
    media = probe.get("media") if probe else None
    if not isinstance(media, str) or not media:
        return None
    return media_is_gigabit(media)


@dataclass
class Snapshot:
    settings: Settings
    now: datetime
    events: events.EventLog
    config: dict[str, str]
    config_error: str | None
    streak: int | None
    streak_error: str | None
    last_alert: dict[str, int]
    last_alert_error: str | None
    csv: csvrollup.Rollup

    # --- the csv rollup, as status inputs --------------------------------

    @property
    def csv_age_s(self) -> float | None:
        """How long ago the csv last had a sample with a timestamp."""
        last = self.csv.last_unixtime
        if last is None:
            return None
        return max(0.0, self.now.timestamp() - last)

    @property
    def csv_current(self) -> bool | None:
        """Whether the csv reading speaks for the link *now*.

        None before anything has been read — the seed runs off the request path,
        so "not read yet" and "read and stale" have to stay distinguishable.
        """
        age = self.csv_age_s
        if age is None:
            return None
        return age <= self.settings.csv_stale_s

    @property
    def forwarded_rtt(self) -> tuple[str, dict] | None:
        if self.csv_current is not True:
            return None
        return self.csv.forwarded_latest()

    @property
    def forwarded_rtt_ms(self) -> float | None:
        found = self.forwarded_rtt
        return found[1]["rtt_ms"] if found else None

    @property
    def csv_gw_rtt_ms(self) -> float | None:
        """The csv's newest gateway RTT — the baseline the residual subtracts.

        Paired with `forwarded_rtt_ms` by construction: same file, same 1 s
        cadence, same minute. `gw_rtt_ms` on `status_inputs` is deliberately a
        different value (the probe's, every 300 s) and is never the baseline.
        """
        sample = self.csv.latest_of("gw")
        return sample["rtt_ms"] if sample else None

    @property
    def csv_loss_pct(self) -> float | None:
        """The worst per-minute loss in the newest minute the csv holds.

        A minute at the 1 s cadence is ~60 samples, so one dropped ICMP reads as
        ~1.7% — measured across 500 real minutes on mac-studio, 99.4% of minutes
        have none, and the lossy ones are real events (worst: 10%). That is why
        this can be a `crit` input at face value: it is not a twitchy signal, and
        the producer's own `# loss` markers are the same events in event form.
        """
        if self.csv_current is not True or self.csv.last_unixtime is None:
            return None
        minute = int(self.csv.last_unixtime // 60)
        buckets = self.csv.minutes.get(minute)
        if not buckets:
            return None
        return max((b.as_dict()["loss_pct"] or 0.0) for b in buckets.values())

    @property
    def en0_errors(self) -> int | None:
        """New error counters since the window began (§8), or None if unread.

        A decrease is a reset and reads as 0, and the first marker is a baseline
        rather than a delta — so this can only ever say "these many new errors
        were observed", never invent history.
        """
        if not self.csv.iferrs:
            return None
        totals = self.csv.error_totals
        return totals["ierrs"] + totals["oerrs"] + totals["coll"]


    # --- the measurements ---------------------------------------------------

    def age_s(self, record: dict | None) -> float | None:
        """How long ago a record was written, or None if it cannot be aged.

        Clamped at 0: a record from the future is a clock that disagrees with
        this host, and a negative age would make "stale" arithmetic quietly
        wrong. Zero says "now, as far as this process can tell".
        """
        timestamp = events.timestamp(record) if record else None
        if timestamp is None:
            return None
        return max(0.0, (self.now - timestamp).total_seconds())

    @property
    def probe(self) -> dict | None:
        return self.events.newest_probe

    @property
    def speed(self) -> dict | None:
        return self.events.newest_speed

    @property
    def lan_speed(self) -> dict | None:
        return self.events.newest_lan_speed

    @property
    def probe_age_s(self) -> float | None:
        return self.age_s(self.probe)

    @property
    def speed_age_s(self) -> float | None:
        return self.age_s(self.speed)

    @property
    def lan_speed_age_s(self) -> float | None:
        return self.age_s(self.lan_speed)

    @property
    def link_sample(self) -> dict | None:
        """The newest `kind: "link"` sample (negotiated speed, not `media`).

        Named apart from `link()`, the phase-3 panel that answers a different
        question about the same wire (`/api/link`: the probe's `media` now, and
        every `# link_change` in the window). This one is the per-peer producer's
        own reading — the far end's `ethtool Speed` — which is what says a peer
        renegotiated to 100 Mb/s.
        """
        return self.events.newest_link

    @property
    def link_age_s(self) -> float | None:
        return self.age_s(self.link_sample)

    def view(self, record: dict | None, fields: tuple[str, ...]) -> dict | None:
        """A record as the schema describes it, with its age.

        Absent fields are `None`, not omitted and not zero (schema §6): the page
        then has to decide what to do about unknown, rather than being handed a
        value that looks measured.
        """
        if record is None:
            return None
        rendered = {name: record.get(name) for name in fields}
        rendered["age_s"] = self.age_s(record)
        return rendered

    def probe_views(self, limit: int) -> list[dict]:
        """The most recent probes, oldest first."""
        if limit <= 0:
            return []
        return [self.view(r, PROBE_FIELDS) for r in self.events.probes[-limit:]]

    def speed_views(self, limit: int) -> list[dict]:
        if limit <= 0:
            return []
        return [self.view(r, SPEED_FIELDS) for r in self.events.speeds[-limit:]]

    def lan_speed_views(self, limit: int) -> list[dict]:
        if limit <= 0:
            return []
        return [
            self.view(r, LAN_SPEED_FIELDS) for r in self.events.lan_speeds[-limit:]
        ]

    def link_views(self, limit: int) -> list[dict]:
        if limit <= 0:
            return []
        return [self.view(r, LINK_FIELDS) for r in self.events.links[-limit:]]

    def link_peers(self, limit: int) -> list[dict]:
        """The link samples grouped by peer, newest activity first.

        The NAME is the peer here, NOT the address — the opposite of
        `lan_peers`, and deliberately. A link peer exists because someone wrote
        it into the config by name (`LINKS="tiny"`, `LINK_tiny=<address>`); the
        address is an attribute of that peer, and it moves. Grouping by address
        put two cards headed "tiny" on the page the first time tiny changed IP
        (2026-12-09, 192.168.1.77 → .56), and the older card went on describing a
        wire that no longer existed — the same stale-fact failure the page is
        meant to avoid.

        So: one card per configured peer. The newest sample is the sample, and
        `addresses` records every address that peer has been sampled at, so a
        move stays visible instead of being silently merged away.
        """
        records = self.events.links[-limit:] if limit > 0 else []
        groups: dict[str, dict] = {}
        order: list[str] = []
        for record in records:
            key = str(record.get("peer_name") or record.get("peer") or "unknown")
            group = groups.get(key)
            if group is None:
                group = groups[key] = {
                    "key": key,
                    "name": record.get("peer_name") or None,
                    "runs": [],
                    "addresses": [],
                }
                order.append(key)
            group["runs"].append(record)
            group["name"] = record.get("peer_name") or group["name"]
            address = record.get("peer")
            if address and address not in group["addresses"]:
                group["addresses"].append(address)
        out: list[dict] = []
        for key in order:
            group = groups[key]
            newest = max(group["runs"], key=lambda r: str(r.get("ts") or ""))
            out.append(
                {
                    "key": key,
                    "name": group["name"] or newest.get("peer") or key,
                    "peer": newest.get("peer"),
                    "addresses": group["addresses"],
                    "newest": self.view(newest, LINK_FIELDS),
                    "age_s": self.age_s(newest),
                    "runs": [self.view(r, LINK_FIELDS) for r in group["runs"]],
                }
            )
        out.sort(key=lambda g: g["newest"].get("ts") or "", reverse=True)
        return out

    def lan_peers(self, limit: int) -> list[dict]:
        """The LAN runs grouped by the peer they measured, newest peer first.

        The event carries one run against one peer; the page wants one section
        per peer (Mac↔NAS, Mac↔ryzen, …), so the grouping is done here rather
        than in the browser. A peer's identity is its ADDRESS (`peer`) — the
        stable thing that was measured; `peer_name` is only the label to head the
        section with. Keying on the address (not the name) keeps one wire in one
        chart when its labelling changes: the first named run does not split off
        from the unnamed runs that came before it, and a single-peer config that
        writes only `peer` still gets a group, keyed by its address, so the page
        never has to special-case "no name".

        Each group carries every run in the window (oldest first, so the chart
        draws left-to-right), the newest run on its own, and its age. A group
        with no runs cannot exist — the peer is what was measured.
        """
        records = self.events.lan_speeds[-limit:] if limit > 0 else []
        groups: dict[str, dict] = {}
        order: list[str] = []
        for record in records:
            # The address is the identity; the name is only a label. A record
            # with no address (should not happen) falls back to its name.
            key = str(record.get("peer") or record.get("peer_name") or "unknown")
            group = groups.get(key)
            if group is None:
                group = groups[key] = {
                    "key": key,
                    "name": record.get("peer_name") or None,
                    "peer": record.get("peer"),
                    "runs": [],
                }
                order.append(key)
            group["runs"].append(record)
            # Later records are newer (the list is ts-ordered), so the last write
            # wins; a peer labelled later keeps the newest label it was given.
            group["peer"] = record.get("peer") or group["peer"]
            group["name"] = record.get("peer_name") or group["name"]
        out: list[dict] = []
        for key in order:
            group = groups[key]
            newest = group["runs"][-1]
            out.append(
                {
                    "key": key,
                    # The human label to head a section with; the address when
                    # the producer did not name the peer.
                    "name": group["name"] or group["peer"] or key,
                    "peer": group["peer"],
                    "newest": self.view(newest, LAN_SPEED_FIELDS),
                    "age_s": self.age_s(newest),
                    "runs": [self.view(r, LAN_SPEED_FIELDS) for r in group["runs"]],
                }
            )
        # Newest activity first: the peer measured most recently heads the page.
        out.sort(key=lambda g: g["newest"].get("ts") or "", reverse=True)
        return out

    # --- the status ---------------------------------------------------------

    def status_inputs(self) -> dict:
        """Exactly the arguments `derive_status` is called with.

        Returned to callers as well as used internally, so the answer to "why is
        it that colour" is the same object as the decision that produced it.
        """
        probe = self.probe
        speed = self.speed
        return {
            "loss_pct": _number(probe.get("loss_pct")) if probe else None,
            # The csv's loss, from the per-minute rollup. Both are loss; kept
            # apart so a red tile can say which side saw it.
            "csv_loss_pct": self.csv_loss_pct,
            "link_ok": link_ok(probe),
            # §7: the forwarded path (`net` 1.1.1.1, then the wired peer) is the
            # latency canary that replaced the gateway. Two thresholds, and a
            # host that has set neither gets no comparison rather than a
            # comparison against zero: `RTT_EXCESS_MS` for the latency *beyond*
            # the router (the residual, so the router's own floor cannot move
            # the status) and `RTT_WARN_MS` as a ceiling on the whole path.
            "forwarded_rtt_ms": self.forwarded_rtt_ms,
            "forwarded_warn_ms": _config_number(self.config, "RTT_WARN_MS"),
            "forwarded_excess_ms": _config_number(self.config, "RTT_EXCESS_MS"),
            # The gateway number that belongs to that test: the csv's, so the
            # residual subtracts two samples from the same file and the same
            # minute. (`gw_rtt_ms` below is the *probe's* 300 s reading — the
            # same quantity at a coarser cadence, and up to five minutes old, so
            # it must not be the thing a 1 s forwarded sample is measured
            # against.)
            "forwarded_gw_rtt_ms": self.csv_gw_rtt_ms,
            "probe_age_s": self.probe_age_s,
            "probe_stale_s": self.settings.probe_stale_s,
            # New en0 errors observed in the csv window (§8).
            "en0_errors": self.en0_errors,
            # Not passed, on purpose: see the module docstring.
            "rtt_streak": None,
            # Accepted by `derive_status` for display and ignored by design.
            "gw_rtt_ms": _number(probe.get("rtt_ms")) if probe else None,
            "dl_mbps": _number(speed.get("dl_mbps")) if speed else None,
            "ul_mbps": _number(speed.get("ul_mbps")) if speed else None,
            "dl_warn_mbps": _config_number(self.config, "DL_WARN_MBPS"),
            "ul_warn_mbps": _config_number(self.config, "UL_WARN_MBPS"),
            "speed_age_s": self.speed_age_s,
            "speed_stale_s": self.settings.speed_stale_s,
        }

    @property
    def status(self) -> str:
        return derive_status(**self.status_inputs())

    def status_reason(self) -> list[str]:
        """Why the status is what it is, and what it is not looking at.

        Every `unknown` has a cause that is worth printing, and every `ok` is
        qualified by the inputs that are missing — an unqualified green light is
        the failure mode this list exists to prevent.
        """
        reasons: list[str] = []
        if self.events.error:
            reasons.append(f"events.jsonl: {self.events.error}")
        elif not self.events.probes:
            reasons.append(
                "no probe record with a usable timestamp in the "
                f"{events.DEFAULT_TAIL_BYTES}-byte tail of events.jsonl"
            )

        probe = self.probe
        age = self.probe_age_s
        if probe and age is not None and age > self.settings.probe_stale_s:
            reasons.append(
                f"the newest probe is {age:.0f}s old "
                f"(stale after {self.settings.probe_stale_s:.0f}s)"
            )
        loss = self.status_inputs()["loss_pct"]
        if loss:
            reasons.append(f"loss {loss}% on the newest probe")
        link = link_ok(probe)
        if link is False:
            reasons.append(
                f"link media is {probe.get('media')!r}, which is below 1000Base-T"
            )
        if link is None and probe:
            reasons.append("no `media` recorded on the newest probe: link rate unknown")

        self._throughput_reasons(reasons)
        self._csv_reasons(reasons)

        if self.config_error:
            reasons.append(
                f"config {self.config_error} - thresholds are the defaults, not the host's"
            )
        if "RTT_ALERT" in self.config:
            reasons.append(
                f"RTT_ALERT={self.config['RTT_ALERT']} on the host: gateway RTT is "
                "diagnostic only and never moves the status (schema §7)"
            )
        if self.streak_error:
            reasons.append(f".rtt_streak: {self.streak_error}")
        if self.last_alert_error:
            reasons.append(f".last_alert: {self.last_alert_error}")

        reasons.extend(f"not read yet - {item}" for item in NOT_STATUS_INPUTS)
        return reasons

    def _csv_reasons(self, reasons: list[str]) -> None:
        """What the csv did, and what that means for the status.

        Every branch here exists because the alternative is a status that looks
        informed when it is not: an unread file, a stale reading and a reading
        with no threshold are three different silences.
        """
        if self.csv.error:
            reasons.append(f"gateway_rtt.csv: {self.csv.error}")
        if not self.csv.seeded:
            reasons.append(
                "gateway_rtt.csv is still being read for the first time "
                "(the seed runs off the request path), so the forwarded path, "
                "csv loss and en0 counters are not inputs yet"
            )
            return
        if self.csv.reading:
            reasons.append("a gateway_rtt.csv refresh is in flight; this answer is at most one refresh old")
        age = self.csv_age_s
        if age is None:
            reasons.append(
                "gateway_rtt.csv: no sample with a usable `unixtime` in the window"
            )
        elif self.csv_current is False:
            reasons.append(
                f"the newest gateway_rtt.csv sample is {age:.0f}s old "
                f"(stale after {self.settings.csv_stale_s:.0f}s), so it does not "
                "speak for the link now"
            )
        else:
            forwarded = self.forwarded_rtt
            if forwarded:
                target, sample = forwarded
                self._forwarded_reasons(reasons, target, sample)
            loss = self.csv_loss_pct
            if loss:
                reasons.append(f"loss {loss:.1f}% in the newest csv minute")
        errors = self.en0_errors
        if errors:
            reasons.append(f"{errors} new interface error(s) in the csv window")

    def _forwarded_reasons(
        self, reasons: list[str], target: str, sample: dict
    ) -> None:
        """Say which forwarded-path condition fired, and against which number.

        A threshold that fires is only useful next to the number it fired on —
        and, since the residual and the ceiling name different faults, next to
        the hop it implicates.
        """
        ceiling = _config_number(self.config, "RTT_WARN_MS")
        excess_limit = _config_number(self.config, "RTT_EXCESS_MS")
        rtt = sample["rtt_ms"]
        gateway = self.csv_gw_rtt_ms
        excess = path_excess_ms(rtt, gateway)
        fault = path_fault(
            forwarded_rtt_ms=rtt,
            gateway_rtt_ms=gateway,
            ceiling_ms=ceiling,
            excess_ms=excess_limit,
        )
        if fault is None:
            if ceiling is None and excess_limit is None:
                reasons.append(
                    "the host sets neither RTT_WARN_MS nor RTT_EXCESS_MS, so the "
                    "forwarded-path RTT is reported but has no threshold to be "
                    "judged against"
                )
            elif excess is None:
                # The residual needs both ends; without a gateway reply there is
                # only the ceiling left, if the host set one.
                reasons.append(
                    "no gateway reply to subtract, so the forwarded path is judged "
                    f"against RTT_WARN_MS={ceiling:g} alone and not against RTT_EXCESS_MS"
                    if ceiling is not None
                    else "no gateway reply to subtract and no RTT_WARN_MS, so the "
                    "forwarded path has no threshold to be judged against"
                )
            return
        if fault == BEYOND_ROUTER:
            reasons.append(
                f"forwarded-path RTT ({target}) is {rtt:.1f}ms with the gateway at "
                f"{gateway:.1f}ms: {excess:.1f}ms beyond the router, above the "
                f"host's RTT_EXCESS_MS={excess_limit:g}"
            )
            return
        reasons.append(
            f"forwarded-path RTT ({target}) is {rtt:.1f}ms, above the host's "
            f"RTT_WARN_MS={ceiling:g}"
            + (
                f" — the router replies in {gateway:.1f}ms too, so the whole path "
                "is slow rather than the WAN alone"
                if gateway is not None
                else ""
            )
        )

    def _throughput_reasons(self, reasons: list[str]) -> None:
        speed = self.speed
        if not speed:
            reasons.append("no speed measurement in the window")
            return
        age = self.speed_age_s
        if speed_is_stale(age, self.settings.speed_stale_s):
            reasons.append(
                f"the newest speed measurement is {age:.0f}s old, so it does not "
                "speak for the link now"
            )
            return
        for key, name, field in (
            ("DL_WARN_MBPS", "download", "dl_mbps"),
            ("UL_WARN_MBPS", "upload", "ul_mbps"),
        ):
            threshold = _config_number(self.config, key)
            if threshold is None:
                if self.config.get(key) is not None:
                    reasons.append(f"{key} is not a number, so {name} has no threshold")
                continue
            value = _number(speed.get(field))
            if value is None:
                reasons.append(
                    f"no {name} figure in the newest speed measurement, so "
                    f"{key}={threshold:g} has nothing to compare"
                )
            elif value < threshold:
                # Without this the tile can be amber for a reason the list never
                # states — which is the same defect as a verdict that never
                # changes, one level down.
                reasons.append(
                    f"{name} is {value:.0f} Mbps, below the host's {key}={threshold:g}"
                )

    # --- the evidence -------------------------------------------------------

    def sources(self) -> dict:
        """Where each answer came from, and what happened when it was read."""
        return {
            "events": {
                "path": str(self.events.path),
                "error": self.events.error,
                "size": self.events.size,
                "bytes_read": self.events.bytes_read,
                "lines": self.events.lines,
                "truncated": self.events.truncated,
            },
            "config": {"path": str(self.settings.config_path), "error": self.config_error},
            "streak": {"path": str(self.settings.streak_path), "error": self.streak_error},
            "last_alert": {
                "path": str(self.settings.last_alert_path),
                "error": self.last_alert_error,
            },
            "csv": self.csv.window(),
        }

    # --- the panels --------------------------------------------------------

    def link(self) -> dict:
        """`/api/link`: the link rate now, and every renegotiation in the window.

        The probe's `media` is the current answer; `# link_change` is the history.
        They are different ages of the same question, so both are returned with
        their own timestamps rather than merged into one confident line.
        """
        probe = self.probe
        changes = self.csv.markers_of("link_change", "start", "stop")
        return {
            "current": {
                "media": probe.get("media") if probe else None,
                "link_ok": link_ok(probe),
                "iface": probe.get("iface") if probe else None,
                "ts": probe.get("ts") if probe else None,
                "age_s": self.probe_age_s,
                "reading": (
                    "the newest probe records no `media`: link rate unknown"
                    if link_ok(probe) is None
                    else "gigabit"
                    if link_ok(probe)
                    else "not gigabit - the renegotiation canary"
                ),
            },
            "changes": [m.as_dict() for m in changes][-50:],
            "change_count": len(changes),
            "window": self.csv.window(),
            "drift": self.events.drift.as_dict(),
            "sources": self.sources(),
        }

    def localise(self) -> dict:
        """`/api/localise`: which hop is slow, from the csv's per-target rollup.

        §7's inversion lives here: a `gw` spike with `net`/`wire` flat is the
        router's control-plane CPU, which is benign for the path — so the answer
        carries a `reading` that names the hop the numbers actually implicate,
        with the numbers it used.
        """
        threshold = _config_number(self.config, "RTT_WARN_MS")
        # The drill-in reaches back over the rollup's whole retention window, not
        # the last two hours. `series` keeps the newest hours per-minute and folds
        # the older ones into hourly buckets, so "what just happened" stays sharp
        # while "what has been happening for days" is still on the same axis.
        series = {t: self.csv.series(t) for t in csvrollup.TARGETS}
        latest = {t: self.csv.latest_of(t) for t in csvrollup.TARGETS}
        return {
            "thresholds": {
                "rtt_warn_ms": threshold,
                "rtt_excess_ms": _config_number(self.config, "RTT_EXCESS_MS"),
            },
            "targets": {
                # `series`, not `minutes`: past the recent window these rows are
                # hourly, and each carries `bucket_s` so the reader can tell.
                t: {"latest": latest[t], "series": series[t]}
                for t in csvrollup.TARGETS
            },
            "host": {
                "iface": self.csv.iface(),
                "errors": self.csv.error_totals,
                "intervals": self.csv.error_intervals[:50],
            },
            "peer": self._peer(),
            "reading": self._reading(threshold, latest),
            "window": self.csv.window(),
            "drift": self.events.drift.as_dict(),
            "sources": self.sources(),
        }

    def _peer(self) -> dict | None:
        """The peer check from the newest probe — evidence, not a status input."""
        probe = self.probe
        if not probe or "peer" not in probe:
            return None
        return {
            "peer": probe.get("peer"),
            "peer_ms": _number(probe.get("peer_ms")),
            "peer_loss_pct": _number(probe.get("peer_loss_pct")),
            "age_s": self.probe_age_s,
        }

    def _reading(self, threshold: float | None, latest: dict) -> dict:
        """The localisation verdict, and the numbers behind it.

        Deliberately a comparison of the forwarded path against the gateway, not
        a threshold test on one of them: the question "is this hop at fault?" is
        only answerable relative to the path. `path_fault` owns the test — the
        same one `derive_status` uses, so the status and this sentence cannot
        disagree.

        The verdict follows the residual, because that is what localises: an
        excess beyond the router is the WAN's, and its absence means the slow hop
        is the router, even when the forwarded path is elevated too.
        """
        def rtt(target: str) -> float | None:
            sample = latest.get(target)
            return sample["rtt_ms"] if sample else None

        excess_limit = _config_number(self.config, "RTT_EXCESS_MS")
        forwarded = self.forwarded_rtt_ms
        gateway = rtt("gw")
        excess = path_excess_ms(forwarded, gateway)
        fault: str | None = None
        numbers = {
            "gw": gateway,
            "forwarded": forwarded,
            "excess": excess,
            "threshold": threshold,
            "excess_threshold": excess_limit,
        }
        if forwarded is None or gateway is None:
            return {
                "verdict": "unknown",
                "fault": fault,
                "detail": "the csv window does not hold both a gateway and a "
                "forwarded-path sample, so no hop can be implicated",
                "numbers": numbers,
            }
        if threshold is None and excess_limit is None:
            return {
                "verdict": "unknown",
                "fault": fault,
                "detail": "the host sets neither RTT_WARN_MS nor RTT_EXCESS_MS, so "
                "there is no threshold to judge either hop against",
                "numbers": numbers,
            }
        fault = path_fault(
            forwarded_rtt_ms=forwarded,
            gateway_rtt_ms=gateway,
            ceiling_ms=threshold,
            excess_ms=excess_limit,
        )
        if fault == BEYOND_ROUTER:
            return {
                "verdict": "forwarded path",
                "fault": fault,
                "detail": f"the forwarded path is {forwarded:.1f}ms against a gateway"
                f" {gateway:.1f}ms: {excess:.1f}ms of it is beyond the router, above"
                f" RTT_EXCESS_MS={excess_limit:g}, so it is a path or upstream fault",
                "numbers": numbers,
            }
        if gateway > forwarded and (threshold is None or gateway > threshold):
            # The router is the slowest hop and the path beyond it is not: §7's
            # benign case, whatever the forwarded path reads in absolute terms.
            detail = (
                f"the gateway replies in {gateway:.1f}ms while the forwarded path is"
                f" {forwarded:.1f}ms — the path sits {abs(excess):.1f}ms *below* the"
                " hop in front of it, so the delay is the router deprioritising its"
                " own ICMP, which §7 measured as benign for the path"
            )
            if fault == PATH_CEILING:
                detail += (
                    f" (the path is also above RTT_WARN_MS={threshold:g}, so it is"
                    " slow in absolute terms too, just not relative to the router)"
                )
            return {
                "verdict": "router control plane",
                "fault": fault,
                "detail": detail,
                "numbers": numbers,
            }
        if fault == PATH_CEILING:
            return {
                "verdict": "whole path",
                "fault": fault,
                "detail": f"the forwarded path is {forwarded:.1f}ms, above"
                f" RTT_WARN_MS={threshold:g}, and only {excess:.1f}ms of that is"
                f" beyond the router (RTT_EXCESS_MS={excess_limit:g} not met): the"
                " router is slow *and* so is the path, so this is not the WAN alone",
                "numbers": numbers,
            }
        return {
            "verdict": "no hop implicated",
            "fault": fault,
            "detail": f"gateway {gateway:.1f}ms and forwarded path {forwarded:.1f}ms"
            f" ({(excess if excess is not None else 0):.1f}ms beyond the router) are"
            + (
                f" within RTT_EXCESS_MS={excess_limit:g}"
                + (f" and RTT_WARN_MS={threshold:g}" if threshold is not None else "")
                if excess_limit is not None
                else f" within RTT_WARN_MS={threshold:g}"
            ),
            "numbers": numbers,
        }

    def incidents(self) -> dict:
        """`/api/incidents`: what the producers already called an event.

        This endpoint does not decide what an incident is — it reports the
        markers the producers wrote (`# loss`, `# burst_*`) plus the alert kinds
        and timestamps `netwatch` last raised, which is the only place the
        alerting side's view is recorded.
        """
        loss = self.csv.markers_of("loss")
        bursts = self._bursts()
        return {
            "alerts": {
                kind: {"unixtime": epoch, "at": _iso_from_epoch(epoch, self.settings.tz)}
                for kind, epoch in sorted(self.last_alert.items())
            },
            "alerts_error": self.last_alert_error,
            "last_alert": self._last_alert(),
            "loss": [m.as_dict() for m in loss][-50:],
            "bursts": bursts[:50],
            "counts": {"loss": len(loss), "bursts": len(bursts)},
            "window": self.csv.window(),
            "drift": self.events.drift.as_dict(),
            "sources": self.sources(),
        }

    def _last_alert(self) -> dict | None:
        """The newest alert the producer raised, with its age."""
        if not self.last_alert:
            return None
        kind, epoch = max(self.last_alert.items(), key=lambda kv: kv[1])
        return {
            "kind": kind,
            "unixtime": epoch,
            "at": _iso_from_epoch(epoch, self.settings.tz),
            "age_s": max(0.0, self.now.timestamp() - epoch),
        }

    def _bursts(self) -> list[dict]:
        """`# burst_start`/`# burst_end` paired in file order.

        A `burst_start` with no `burst_end` is reported as an open burst rather
        than dropped: the writer was interrupted mid-burst, and that is itself
        worth seeing.
        """
        out: list[dict] = []
        open_burst: dict | None = None
        for marker in self.csv.markers_of("burst_start", "burst_end"):
            if marker.kind == "burst_start":
                if open_burst is not None:
                    out.append(open_burst)
                open_burst = {
                    "start": marker.as_dict(),
                    "end": None,
                    "open": True,
                }
            elif open_burst is not None:
                open_burst["end"] = marker.as_dict()
                open_burst["open"] = False
                out.append(open_burst)
                open_burst = None
        if open_burst is not None:
            out.append(open_burst)
        return list(reversed(out))

    def summary(self) -> dict:
        return {
            "status": self.status,
            "status_reason": self.status_reason(),
            "status_inputs": self.status_inputs(),
            "now": _iso(self.now),
            "probe": self.view(self.probe, PROBE_FIELDS),
            "speed": self.view(self.speed, SPEED_FIELDS),
            # The newest LAN run overall (kept for a reader that wants one), and
            # the per-peer groups the Now tiles and section headings are built
            # from — one entry per peer, newest activity first.
            "lan_speed": self.view(self.lan_speed, LAN_SPEED_FIELDS),
            "lan_peers": self.lan_peers(LAN_SUMMARY_RUNS),
            # Per-peer negotiated link health (kind:"link"): `tiny` at 100 or
            # 1000 Mb/s, with loss and RTT from this host.
            "link": self.view(self.link_sample, LINK_FIELDS),
            "link_peers": self.link_peers(LAN_SUMMARY_RUNS),
            "streak": self.streak,
            "last_alert": self.last_alert,
            "config": self.config,
            "config_error": self.config_error,
            "drift": self.events.drift.as_dict(),
            "sources": self.sources(),
            "tz": self.settings.tz,
            # The csv, as the status saw it: the same two numbers that went into
            # the derivation, with the window they came out of.
            "csv": {
                **self.csv.window(),
                "age_s": self.csv_age_s,
                "current": self.csv_current,
                "forwarded": (
                    {"target": self.forwarded_rtt[0], **self.forwarded_rtt[1]}
                    if self.forwarded_rtt
                    else None
                ),
                "loss_pct": self.csv_loss_pct,
                "en0_errors": self.en0_errors,
                "iferrs": len(self.csv.iferrs),
            },
            "not_status_inputs": list(NOT_STATUS_INPUTS),
        }

    def collection(self, kind: str, limit: int) -> dict:
        """The shape `/api/probe`, `/api/speed` and `/api/lan-speed` all return."""
        builder, held_attr = COLLECTIONS[kind]
        views = getattr(self, builder)(limit)
        held = len(getattr(self.events, held_attr))
        answer = {
            kind + "s": views,
            "returned": len(views),
            # How much the bounded tail actually held: "no data" and "no data in
            # the window I read" are different answers, and a page that cannot
            # tell them apart will draw an empty chart over a full file.
            "in_window": held,
            "limit": limit,
            "truncated": self.events.truncated,
            "drift": self.events.drift.as_dict(),
            "sources": self.sources(),
        }
        if kind == "link":
            answer["by_peer"] = self.link_peers(limit)
        if kind == "lan_speed":
            # The flat list is every run; `by_peer` is the same records split by
            # the peer they measured, so the page can draw one chart per link
            # without re-grouping in the browser. Both come from one read.
            answer["by_peer"] = self.lan_peers(limit)
        return answer


def build(
    settings: Settings,
    now: datetime | None = None,
    rollup: csvrollup.Rollup | None = None,
) -> Snapshot:
    """One read of everything the dashboard can reach.

    `rollup` is passed in rather than read here: the csv is a tailer with a
    cursor and a seed that runs off the request path, so its life is longer than
    a request's (`csvrollup.RollupCache`). A snapshot without one says so — it
    does not read the file, which is what "never parsed per request" means.
    """
    now = now or datetime.now(UTC)
    config_text, config_error = _read_text(settings.config_path)
    streak_text, streak_error = _read_text(settings.streak_path)
    alert_text, alert_error = _read_text(settings.last_alert_path)
    return Snapshot(
        settings=settings,
        now=now,
        events=events.read(settings.events_path),
        config=parse_config(config_text) if config_text is not None else {},
        config_error=config_error,
        streak=parse_streak(streak_text) if streak_text is not None else None,
        streak_error=streak_error,
        last_alert=parse_last_alert(alert_text) if alert_text is not None else {},
        last_alert_error=alert_error,
        csv=rollup if rollup is not None else csvrollup.Rollup(path=settings.csv_path),
    )


def build_with_csv(
    settings: Settings, cache: csvrollup.RollupCache, now: datetime | None = None
) -> Snapshot:
    """`build`, with the rollup taken from the cache (refreshed if due).

    The snapshot's own `now` is the cache's clock too: a caller that pins the
    clock (a test, or a replay) must get an answer whose freshness and retention
    are judged at that instant, not at whatever the wall clock says. Otherwise a
    pinned call would still refresh on real-now and prune the very window the
    caller asked about.
    """
    epoch = now.timestamp() if now is not None else None
    return build(settings, now, cache.get(settings, now_epoch=epoch))


def _iso_from_epoch(epoch: float, tz: str) -> str:
    """An epoch in the host's own zone — the spelling the producers use.

    §1: the epoch is canonical, and local time is a rendering. Markers and
    `.last_alert` are *written* in local time, so reading them back in it is what
    makes them comparable with the file they came from.
    """
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    return (
        datetime.fromtimestamp(float(epoch), tz=zone)
        .replace(microsecond=0)
        .isoformat()
    )


def _iso(moment: datetime) -> str:
    """UTC, `Z`-suffixed, second precision — the same spelling the producers use."""
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )
