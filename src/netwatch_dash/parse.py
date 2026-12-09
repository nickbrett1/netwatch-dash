"""Tolerant, read-only parsers for the netwatch data files.

Contract: `schema/netwatch-data.md`. Nothing here writes, nothing raises on bad
input, and `unknown` is never coerced to a good value. Unrecognised fields,
markers and targets are **counted** (`Drift`) rather than dropped, so a producer
schema change becomes a visible number instead of a silently missing panel.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

PROBE_FIELDS = frozenset(
    {
        "ts",
        "kind",
        "gw",
        "iface",
        "rtt_ms",
        "loss_pct",
        "media",
        # added by the producer 2026-09-20
        "link",
        "rx_mbps",
        "saturated",
        "peer",
        "peer_ms",
        "peer_loss_pct",
    }
)
SPEED_FIELDS = frozenset({"ts", "kind", "dl_mbps", "ul_mbps", "ping_ms", "server"})
# The Mac<->peer LAN throughput test (`netwatch lan-speed`), added 2026-09-29.
# Same dl/ul shape as `speed`, but the peer is named instead of a speed-test
# server: this measures the wire between two boxes we own, not the WAN.
#
# `peer_name` (added 2026-10-16) is the human label for that peer — "nas",
# "ryzen" — so the page can head a section with a name rather than an IP. It is
# optional: a single-peer config that never set `LAN_PEERS` writes only `peer`,
# and the consumer then falls back to the address as the identity.
LAN_SPEED_FIELDS = frozenset(
    {"ts", "kind", "peer", "peer_name", "dl_mbps", "ul_mbps"}
)
# The peer's own NIC rate plus a ping from here. `duplex`, `loss_pct` and
# `rtt_ms` are optional: an interface read that succeeded but a ping that did
# not is a real record, and the absent field is the fact.
LINK_FIELDS = frozenset(
    {"ts", "kind", "peer", "peer_name", "speed_mbps", "duplex", "loss_pct", "rtt_ms"}
)
CSV_TARGETS = frozenset({"gw", "wire", "wl", "net"})
CSV_MARKERS = frozenset(
    {
        "start",
        "stop",
        "loss",
        "burst_start",
        "burst_end",
        "link_change",
        "orbi",
        "iferrs",
    }
)
# The dashboard reads only these keys from ~/.config/netwatch/config.
# NTFY_TOPIC is deliberately absent and must never be read or emitted.
CONFIG_WHITELIST = frozenset(
    {
        "RTT_WARN_MS",
        "RTT_WARN_CONSEC",
        # The dashboard's own addition, 2026-09-20: the excess over the gateway
        # above which the forwarded path is at fault. A judgement about a WAN, so
        # the host sets it — the dashboard invents no default (schema §7).
        "RTT_EXCESS_MS",
        "DL_WARN_MBPS",
        "UL_WARN_MBPS",
        "ALERT_COOLDOWN",
        "NET_PEER",
        # The producer's own switch for gateway-RTT alarms. Read so /healthz can
        # report that RTT alerting is off and why RTT is shown but never moves
        # status (schema §7): it is the config-level form of that decision.
        "RTT_ALERT",
        # The peer link-health producer (kind:"link"). The threshold is a host
        # judgement like DL/UL_WARN_MBPS: the dashboard re-states it on the
        # tile but invents no default.
        "LINK_MIN_MBPS",
        "LINK_LOSS_ALERT",
    }
)


@dataclass
class Drift:
    """Everything the parser saw that the schema does not describe."""

    unknown_fields: list[str] = field(default_factory=list)
    unknown_markers: list[str] = field(default_factory=list)
    unknown_targets: list[str] = field(default_factory=list)
    unknown_kinds: list[str] = field(default_factory=list)
    bad_lines: int = 0

    @property
    def count(self) -> int:
        return (
            len(self.unknown_fields)
            + len(self.unknown_markers)
            + len(self.unknown_targets)
            + len(self.unknown_kinds)
            + self.bad_lines
        )

    def as_dict(self) -> dict:
        """The drift, for a response body.

        `count` is every occurrence and the names are de-duplicated: the count
        answers "has the producer changed?" and the names answer "how?", and one
        field repeated down a log must not look like a growing problem.
        """
        return {
            "count": self.count,
            "unknown_fields": sorted(set(self.unknown_fields)),
            "unknown_markers": sorted(set(self.unknown_markers)),
            "unknown_targets": sorted(set(self.unknown_targets)),
            "unknown_kinds": sorted(set(self.unknown_kinds)),
            "bad_lines": self.bad_lines,
        }


def parse_event(line: str, drift: Drift | None = None) -> dict | None:
    """Parse one `events.jsonl` line. Returns the record or None."""
    if not line.strip():
        return None
    try:
        rec = json.loads(line)
    except (ValueError, TypeError):
        if drift:
            drift.bad_lines += 1
        return None
    if not isinstance(rec, dict):
        if drift:
            drift.bad_lines += 1
        return None
    kind = rec.get("kind")
    known = {
        "probe": PROBE_FIELDS,
        "speed": SPEED_FIELDS,
        "lan_speed": LAN_SPEED_FIELDS,
        "link": LINK_FIELDS,
    }.get(kind)
    if drift:
        if known is None:
            drift.unknown_kinds.append(str(kind))
        else:
            drift.unknown_fields.extend(k for k in rec if k not in known)
    return rec


def parse_csv_line(line: str, drift: Drift | None = None) -> tuple[str, dict] | None:
    """Parse one `gateway_rtt.csv` line.

    Returns `("marker", {...})`, `("sample", {...})`, `("header", {})` or None.
    A sample with empty `rtt_ms` is loss, and carries `loss=True`.
    """
    line = line.rstrip("\n")
    if not line.strip():
        return None
    if line.startswith("ts_iso,"):
        return ("header", {})
    if line.startswith("#"):
        parts = line.split(maxsplit=3)
        marker = parts[1] if len(parts) > 1 else ""
        if drift and marker not in CSV_MARKERS:
            drift.unknown_markers.append(marker)
        return ("marker", {"type": marker, "raw": line})
    cols = line.split(",")
    if len(cols) != 4:
        if drift:
            drift.bad_lines += 1
        return None
    ts_iso, unixtime, target, rtt = cols
    if drift and target not in CSV_TARGETS:
        drift.unknown_targets.append(target)
    return (
        "sample",
        {
            "ts_iso": ts_iso,
            "unixtime": float(unixtime) if unixtime else None,
            "target": target,
            "rtt_ms": float(rtt) if rtt else None,
            "loss": not rtt,
        },
    )


IFERR_FIELDS = frozenset({"iface", "ierrs", "oerrs", "coll", "rx_bytes", "tx_bytes"})


def parse_iferrs(marker: dict, drift: Drift | None = None) -> dict | None:
    """Payload of an `# iferrs <ts> {json}` marker, or None.

    Raw counters are returned untouched (the schema says the *dashboard* owns
    deltas); unrecognised keys are counted as drift, never dropped.
    """
    parts = marker.get("raw", "").split(maxsplit=3)
    if len(parts) < 4:
        if drift:
            drift.bad_lines += 1
        return None
    try:
        payload = json.loads(parts[3])
    except (ValueError, TypeError):
        if drift:
            drift.bad_lines += 1
        return None
    if not isinstance(payload, dict):
        if drift:
            drift.bad_lines += 1
        return None
    if drift:
        drift.unknown_fields.extend(
            f"iferrs.{k}" for k in payload if k not in IFERR_FIELDS
        )
    return payload


def iface_error_deltas(prev: dict | None, cur: dict) -> dict:
    """Counter deltas, treating any decrease as a reset -> 0 (schema §8).

    Byte counters and error counters are handled identically: a reboot or
    interface bounce must read as "no new errors", never as a huge negative.
    """
    keys = ("ierrs", "oerrs", "coll", "rx_bytes", "tx_bytes")
    if not prev:
        return dict.fromkeys(keys, 0)
    return {k: max(0, cur.get(k, 0) - prev.get(k, 0)) for k in keys}


def parse_config(text: str) -> dict[str, str]:
    """Whitelisted keys only. NTFY_TOPIC can never appear in the result."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in CONFIG_WHITELIST:
            out[key] = value.strip().strip('"').strip("'")
    return out


def parse_streak(text: str) -> int | None:
    try:
        return int(text.strip())
    except (ValueError, AttributeError):
        return None


def parse_last_alert(text: str) -> dict[str, int]:
    """`kind epoch` lines -> {kind: epoch}. Unparseable lines are skipped."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return out


_MEDIA_SPEED_RE = re.compile(r"(\d+)\s*base", re.IGNORECASE)


def media_speed_mbps(media: object) -> int | None:
    """The numeric rate a `media` string names, or None if it names none.

    `media` is not a fixed format (schema §2), but every rate it carries is
    written as `<n>base…`: `1000baseT`, `2500Base-T`, `100Base-TX`, `10Base-T`.
    The number is the fact; the trailing duplex / flow-control /
    energy-efficient-ethernet text is decoration. A string with no `<n>base`
    token — `autoselect`, a bare `active` — has no rate and returns None.
    """
    if not isinstance(media, str):
        return None
    match = _MEDIA_SPEED_RE.search(media)
    return int(match.group(1)) if match else None


def media_is_gigabit(media: object) -> bool:
    """Whether `media` reports a link at or **above** gigabit.

    The test is the numeric rate >= 1000, not the literal string `1000baseT`:
    en0 also links up at `2500Base-T full-duplex flow-control`, which is a
    *faster* link, not the renegotiation fault this canary exists to catch. A
    rate below 1000 (`100Base-TX`, `10Base-T`) is that fault.

    Fallback: a media string that parses to no rate at all (`autoselect`) is
    **not** healthy — the same "unknown is never coerced to a good value" rule
    as a missing field (schema §2), and what keeps an unrecognised format from
    reading as a clean gigabit link. Absent/None also returns False here;
    `link_ok` is what turns a *missing* media into the three-valued `None`.
    """
    speed = media_speed_mbps(media)
    return speed is not None and speed >= 1000


# The two ways the forwarded path can be at fault, from `path_fault`.
BEYOND_ROUTER = "beyond-router"
PATH_CEILING = "path-ceiling"


def path_excess_ms(
    forwarded_rtt_ms: float | None, gateway_rtt_ms: float | None
) -> float | None:
    """How much of the forwarded-path RTT the router cannot account for.

    The forwarded path is `gateway + transit`, so subtracting the gateway's own
    echo reply cancels the router out of the number and leaves the leg that is
    actually beyond it. Its floor is ~0 ms on a healthy WAN whatever the router
    is doing, which is the property the absolute RTT does not have: measured on
    mac-studio 2026-09-20, the router's floor is 2.5 ms and its spikes reach
    50 ms, so it alone can put the forwarded path over any threshold close to
    the path's own 5–7 ms band.

    None when either hop is missing — a residual needs both ends.
    """
    if forwarded_rtt_ms is None or gateway_rtt_ms is None:
        return None
    return forwarded_rtt_ms - gateway_rtt_ms


def path_fault(
    *,
    forwarded_rtt_ms: float | None,
    gateway_rtt_ms: float | None,
    ceiling_ms: float | None,
    excess_ms: float | None,
) -> str | None:
    """Which condition, if any, puts the forwarded path at fault.

    Two independent conditions, because they name different faults:

    - ``BEYOND_ROUTER`` — the path sits more than `excess_ms` above the router,
      so the delay is out on the WAN. This is the primary signal and the one
      §7's prose describes.
    - ``PATH_CEILING`` — the whole path, router included, is above
      `ceiling_ms`. Judging the path absolutely is still worth having, but the
      ceiling has to clear the router's own floor or it is not a threshold at
      all: at RTT_WARN_MS=4.0 on mac-studio it fired on 120 of 120 minutes
      (the path's *minimum* was 5.4 ms), which made the verdict a constant.

    A missing threshold means the comparison cannot be made and is skipped —
    never made against zero, which would call every reading above 0 ms a fault.
    """
    if forwarded_rtt_ms is None:
        return None
    if excess_ms is not None:
        excess = path_excess_ms(forwarded_rtt_ms, gateway_rtt_ms)
        if excess is not None and excess > excess_ms:
            return BEYOND_ROUTER
    if ceiling_ms is not None and forwarded_rtt_ms > ceiling_ms:
        return PATH_CEILING
    return None


def derive_status(
    *,
    loss_pct: float | None,
    link_ok: bool | None,
    forwarded_rtt_ms: float | None,
    forwarded_warn_ms: float | None,
    probe_age_s: float | None,
    probe_stale_s: float,
    csv_loss_pct: float | None = None,
    en0_errors: int | None = None,
    rtt_streak: int | None = None,
    gw_rtt_ms: float | None = None,
    forwarded_excess_ms: float | None = None,
    forwarded_gw_rtt_ms: float | None = None,
    dl_mbps: float | None = None,
    ul_mbps: float | None = None,
    dl_warn_mbps: float | None = None,
    ul_warn_mbps: float | None = None,
    speed_age_s: float | None = None,
    speed_stale_s: float | None = None,
) -> str:
    """Status from the health signals only.

    `gw_rtt_ms` is accepted **for display** and is never authoritative: gateway
    ICMP measures the router's control-plane CPU, not the path (schema §7), so
    it must never move the status on its own. Pinned by a test.

    `forwarded_gw_rtt_ms` is the *other* gateway number — the csv's, paired with
    `forwarded_rtt_ms` — and it is the residual's baseline rather than a signal.
    Subtracting it cannot break the invariant above: a router spike only
    *shrinks* the residual, so it can never raise a status.
    """
    if loss_pct is None and link_ok is None and probe_age_s is None:
        return "unknown"
    if probe_age_s is not None and probe_age_s > probe_stale_s:
        return "crit"
    if loss_pct is not None and loss_pct > 0:
        return "crit"
    # The csv is the other loss source (§7: "empty `rtt_ms` in the CSV"). Passed
    # separately from the probe's so a red tile can name which side saw it.
    if csv_loss_pct is not None and csv_loss_pct > 0:
        return "crit"
    if link_ok is False:
        return "crit"
    if en0_errors:
        return "crit"
    # §7: the forwarded path replaces the gateway as the latency canary. Both
    # sides optional, and a missing threshold means no comparison is possible —
    # which must not become a comparison against zero, or every reading over 0 ms
    # would be a warning. The test itself is `path_fault`'s, shared with the
    # panel's verdict so the status and the explanation cannot disagree.
    if (
        path_fault(
            forwarded_rtt_ms=forwarded_rtt_ms,
            gateway_rtt_ms=forwarded_gw_rtt_ms,
            ceiling_ms=forwarded_warn_ms,
            excess_ms=forwarded_excess_ms,
        )
        is not None
    ):
        return "warn"
    if rtt_streak:
        return "warn"
    # Throughput is a health signal (schema §7) — the recommended replacement for
    # gateway RTT as a capacity check. Only a *current* measurement counts: a
    # days-old speed test is not evidence about the link now, so a stale one is
    # ignored rather than reported as either good or bad.
    if speed_is_stale(speed_age_s, speed_stale_s) is False:
        if dl_warn_mbps is not None and dl_mbps is not None and dl_mbps < dl_warn_mbps:
            return "warn"
        if ul_warn_mbps is not None and ul_mbps is not None and ul_mbps < ul_warn_mbps:
            return "warn"
    return "ok"


def speed_is_stale(age_s: float | None, stale_s: float | None) -> bool | None:
    """Whether a speed measurement is too old to speak for the link now.

    None when either side is unknown — the caller then leaves throughput out of
    the status instead of guessing which way the missing side would have gone.
    """
    if age_s is None or stale_s is None:
        return None
    return age_s > stale_s
