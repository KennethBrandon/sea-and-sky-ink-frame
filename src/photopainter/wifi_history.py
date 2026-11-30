"""The Wi-Fi log read back for the dashboard: the last days of `wifi.csv` (a line a minute from
the watchdog, `watchdog.py`) as stretches of online and offline, every outage with what was done
about it, and the signal. `GET /api/wifi/history` returns `summary()`; Health draws it.

Each line is in one *state*:

- `online`: the internet answered;
- `offline`: it didn't, with the Wi-Fi chip there (on no network, the router silent, or the
  house's internet out: `cause` says which);
- `chip`: it didn't, and `wlan0` was gone: the Wi-Fi chip had dropped out (its firmware crashed,
  2026-11-28);
- `paused`: Wi-Fi off or busy on purpose (low power, the setup hotspot, a nearly flat battery).

A line stands for the time up to the next one when that comes within `JOIN`; past that there's no
record (the frame was off, or not logging), and the chart shows a gap. An *outage* is a run of
offline and chip lines. Its steps are the watchdog's resets and restart from the lines' notes, and
the last one *worked* when the outage ended within `WORKED` of it. Outages under `SHORT` are blips,
such as the router's nightly two minutes, which the dashboard folds into one line.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from photopainter import hotspot, state

LOG = "wifi.csv"  # watchdog.LOG; not imported, so the dashboard doesn't load the watchdog
HISTORY_DAYS = 5  # what the log keeps
JOIN = timedelta(minutes=5)  # lines further apart than this leave a gap with no record
GAP_NOTE = timedelta(minutes=10)  # gaps at least this long are listed
SHORT = timedelta(minutes=5)  # outages shorter than this are blips
WORKED = timedelta(minutes=5)  # a step the outage ended within this long after worked
SIGNAL_POINTS = 480  # the signal's buckets: 15 minutes each over 5 days, like the battery chart
NO_WLAN0 = f"no {hotspot.IFACE}"


def _flag(text: str) -> bool | None:
    return True if text == "1" else False if text == "0" else None


@dataclass(frozen=True)
class Line:
    """One line of wifi.csv (its header is `watchdog.LOG_HEADER`)."""

    t: datetime
    ssid: str
    signal_dbm: float | None
    link: bool | None
    dns: bool | None
    internet: bool | None
    route: bool | None
    router: bool | None
    note: str

    @property
    def state(self) -> str | None:
        if self.internet is True:
            return "online"
        if self.internet is False:
            return "chip" if self.note == NO_WLAN0 or self.note.startswith(NO_WLAN0 + ";") else "offline"
        return "paused" if self.note.startswith("paused") else None

    @property
    def cause(self) -> str:
        """Why there was no internet, as far as the checks say."""
        if self.state == "chip":
            return "chip"
        if self.link is False:
            return "off_network"
        if self.router is False:
            return "router"
        if self.dns is False and self.route is True:
            return "dns"
        if self.router is True:
            return "internet"
        return "unknown"

    @property
    def step(self) -> dict | None:
        """The watchdog's reset or restart on this line, from its note."""
        note = self.note
        if note == NO_WLAN0 or note.startswith(NO_WLAN0 + "; "):
            note = note[len(NO_WLAN0) + 2:]
        if note.startswith("reset ("):
            _, _, did = note.partition("): ")
            failed = not did and ") failed: " in note
            return {"t": self.t, "kind": "reset", "text": note.partition(") failed: ")[2] if failed else did,
                    "failed": failed, "driver": "driver" in note}
        if note.startswith("restart: "):
            return {"t": self.t, "kind": "restart", "text": note[len("restart: "):], "failed": False,
                    "driver": False}
        return None


def read_log(path: Path) -> list[Line]:
    """Every readable line of wifi.csv, oldest first; the header and bad lines are skipped."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for raw in text.splitlines():
        parts = raw.rstrip("\n").split(",")
        if len(parts) != 10:
            continue
        try:
            t = state.from_iso(parts[0])
            signal = float(parts[3]) if parts[3] else None
        except ValueError:
            continue  # the header, or a line cut short by a power cut
        out.append(Line(t, parts[1], signal, *map(_flag, parts[4:9]), parts[9]))
    out.sort(key=lambda line: line.t)  # a clock set at boot can write one out of order
    return out


def _spans(rows: list[Line], now: datetime) -> list[dict]:
    """{state, start, end}: each line stands for the time up to the next one, or a minute where
    the log stops."""
    spans: list[dict] = []
    for a, b in zip(rows, [*rows[1:], None]):
        joined = b is not None and b.t - a.t <= JOIN
        end = b.t if joined else min(a.t + timedelta(minutes=1), now)
        last = spans[-1] if spans else None
        if last is not None and last["state"] == a.state and last["end"] == a.t:
            last["end"] = end
        else:
            spans.append({"state": a.state, "start": a.t, "end": end})
    return spans


def _gaps(spans: list[dict], start: datetime, now: datetime) -> list[dict]:
    """The stretches with no record, `GAP_NOTE` or longer: before the first line, between lines and
    since the last one."""
    edges = [start, *[e for s in spans for e in (s["start"], s["end"])], now]
    out = []
    for a, b in zip(edges[::2], edges[1::2]):
        if b - a >= GAP_NOTE:
            out.append({"start": a, "end": b, "seconds": round((b - a).total_seconds()),
                        "first": a == start, "last": b == now})
    return out


def _outages(rows: list[Line], now: datetime) -> list[dict]:
    out: list[dict] = []
    run: list[Line] = []

    def close(after: Line | None) -> None:
        if not run:
            return
        last = run[-1]
        if after is not None and after.t - last.t <= JOIN and after.state == "online":
            end, ended = after.t, "online"
        elif after is not None and after.t - last.t <= JOIN:
            end, ended = after.t, "paused"
        elif after is None and now - last.t <= JOIN:
            end, ended = None, None  # still going
        else:
            end, ended = min(last.t + timedelta(minutes=1), now), "gap"
        steps = [s for s in (line.step for line in run) if s is not None]
        for s in steps:
            s["worked"] = False
        fixed_by = None
        if ended == "online":
            fixed_by = "itself"
            if steps and not steps[-1]["failed"] and end - steps[-1]["t"] <= WORKED:
                steps[-1]["worked"] = True
                fixed_by = steps[-1]["kind"]
        causes = Counter(line.cause for line in run if line.state == "offline")
        chip = any(line.state == "chip" for line in run)
        seconds = round(((end or now) - run[0].t).total_seconds())
        out.append({
            "start": run[0].t, "end": end, "seconds": seconds, "ended": ended, "fixed_by": fixed_by,
            "kind": "chip" if chip else "internet",
            "cause": "chip" if chip else causes.most_common(1)[0][0],
            "steps": steps, "short": end is not None and seconds < SHORT.total_seconds(),
        })
        run.clear()

    for line in rows:
        if line.state in ("offline", "chip"):
            if run and line.t - run[-1].t > JOIN:
                close(line)  # the log stopped in between: that one ends at the gap
            run.append(line)
        else:
            close(line)
    close(None)
    return out


def _signal(rows: list[Line], start: datetime, now: datetime, points: int) -> tuple[list[dict], int]:
    """The signal averaged into `points` buckets, with `after_gap` where the bucket before had none."""
    step = (now - start) / points
    groups: list[tuple[int, list[Line]]] = []
    for line in rows:
        if line.signal_dbm is None:
            continue
        i = min(points - 1, int((line.t - start) / step))
        if groups and groups[-1][0] == i:
            groups[-1][1].append(line)
        else:
            groups.append((i, [line]))
    out = []
    prev = None
    for i, group in groups:
        t0 = group[0].t
        out.append({
            "t": (t0 + sum((line.t - t0 for line in group), timedelta(0)) / len(group)).replace(microsecond=0),
            "dbm": round(statistics.fmean(line.signal_dbm for line in group), 1),
            "after_gap": prev is not None and i - prev > 1,
        })
        prev = i
    return out, round(step.total_seconds())


def history(lines: list[Line], now: datetime, days: float = HISTORY_DAYS, points: int = SIGNAL_POINTS) -> dict:
    """The last `days` up to `now` (see the module docstring). `now`: {state, since}, the state
    of the last line if it's recent (else "unknown") and when that stretch began.
    `online_percent`: of the time with a record, outside pauses."""
    # In UTC, as in power.history: the log's fixed offsets and a clock change don't mix.
    utc_now = now.astimezone(timezone.utc)
    start = utc_now - timedelta(days=days)
    rows = [line for line in lines if start <= line.t <= now and line.state is not None]
    spans = _spans(rows, now)
    seconds = Counter()
    for s in spans:
        seconds[s["state"]] += (s["end"] - s["start"]).total_seconds()
    logged = seconds["online"] + seconds["offline"] + seconds["chip"]
    current = {"state": "unknown", "since": None}
    if rows and now - rows[-1].t <= JOIN:
        current = {"state": spans[-1]["state"], "since": spans[-1]["start"]}
    signal, step_s = _signal(rows, start, utc_now, points)
    return {
        "from": start.astimezone(now.tzinfo), "to": now,
        "now": current,
        "online_percent": round(100 * seconds["online"] / logged, 1) if logged else None,
        "logged_s": round(logged),
        "spans": spans,
        "outages": _outages(rows, now),
        "gaps": _gaps(spans, start.astimezone(now.tzinfo), now),
        "signal": signal, "step_s": step_s,
    }


def summary(state_dir: Path, now: datetime) -> dict:
    """What `GET /api/wifi/history` returns."""
    return history(read_log(state_dir / LOG), now)
