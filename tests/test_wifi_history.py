"""wifi_history: the Wi-Fi log read back for the dashboard's chart and list of outages."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from photopainter import state, watchdog, wifi_history
from photopainter.watchdog import Check, Radio
from photopainter.wifi_history import history, read_log

LA = ZoneInfo("America/Los_Angeles")
START = datetime(2026, 11, 28, 0, 0, tzinfo=LA)
RADIO = Radio("Home", "02:00:00:00:00:01", -70)
ONLINE = Check(link=True, dns=True, internet=True)
ROUTER_SILENT = Check(link=True, dns=False, internet=False, router=False)
HOUSE_OUT = Check(link=True, dns=True, internet=False, router=True)
GONE = Check(link=False, internet=False, interface=False)


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def write(tmp_path, entries):
    """entries: (minute, check, note) or (minute, check, note, radio), as the tick writes them."""
    for minute, check, note, *radio in entries:
        watchdog.append_log(tmp_path, watchdog.log_line(at(minute), radio[0] if radio else RADIO, check, note))
    return read_log(tmp_path / wifi_history.LOG)


def minutes(first, last, check, note=""):
    return [(m, check, note) for m in range(first, last)]


def test_it_reads_the_file_the_watchdog_writes(tmp_path):
    assert wifi_history.LOG == watchdog.LOG
    lines = write(tmp_path, [(0, ONLINE, ""), (1, ROUTER_SILENT, ""), (2, GONE, "", Radio()),
                             (3, Check(), "paused: low power")])
    assert [line.state for line in lines] == ["online", "offline", "chip", "paused"]
    assert lines[0].signal_dbm == -70 and lines[2].signal_dbm is None
    assert [line.cause for line in lines[1:3]] == ["router", "chip"]


def test_bad_lines_are_skipped_and_the_rest_put_in_order(tmp_path):
    lines = write(tmp_path, [(5, ONLINE, ""), (1, ONLINE, "")])
    with open(tmp_path / wifi_history.LOG, "a", encoding="utf-8") as fh:
        fh.write("2026-11-28T00:09:00-08:00,cut short\nnot a line\n")
    assert [line.t for line in read_log(tmp_path / wifi_history.LOG)] == [at(1), at(5)]
    assert read_log(tmp_path / "missing.csv") == []


def test_the_chip_crash_of_2026_11_28(tmp_path):
    """No wlan0 from 13:57, the driver reload 20 minutes in, the restart a minute later, online after it."""
    entries = [*minutes(0, 10, ONLINE), *minutes(10, 30, GONE),
               (30, GONE, "reset (no internet since 00:10): Wi-Fi driver reloaded, still no wlan0"),
               (31, GONE, "restart: its Wi-Fi interface is gone"), *minutes(32, 40, ONLINE)]
    h = history(write(tmp_path, entries), at(40))
    [o] = h["outages"]
    assert o["start"] == at(10) and o["end"] == at(32) and o["seconds"] == 22 * 60
    assert o["kind"] == "chip" and o["cause"] == "chip" and o["ended"] == "online" and o["fixed_by"] == "restart"
    assert [(s["kind"], s["driver"], s["worked"]) for s in o["steps"]] == [("reset", True, False), ("restart", False, True)]
    assert o["short"] is False
    assert [s["state"] for s in h["spans"]] == ["online", "chip", "online"]
    assert h["now"] == {"state": "online", "since": at(32)}


def test_the_routers_nightly_two_minutes_are_a_blip(tmp_path):
    h = history(write(tmp_path, [*minutes(0, 5, ONLINE), *minutes(5, 7, ROUTER_SILENT), *minutes(7, 10, ONLINE)]), at(10))
    [o] = h["outages"]
    assert o["short"] is True and o["fixed_by"] == "itself" and o["cause"] == "router" and o["steps"] == []


def test_the_house_internet_out_is_told_apart(tmp_path):
    entries = [*minutes(0, 25, HOUSE_OUT), (25, HOUSE_OUT, "reset (no internet since 00:00): radio off and on, back on Home"),
               *minutes(26, 30, HOUSE_OUT), *minutes(30, 31, ONLINE)]
    [o] = history(write(tmp_path, entries), at(31))["outages"]
    assert o["kind"] == "internet" and o["cause"] == "internet"
    assert o["fixed_by"] == "reset" and o["steps"][0]["worked"] is True and o["steps"][0]["driver"] is False


def test_a_reset_long_before_the_end_didnt_fix_it(tmp_path):
    entries = [*minutes(0, 20, ROUTER_SILENT), (20, ROUTER_SILENT, "reset (no internet since 00:00): radio off and on, still off"),
               *minutes(21, 60, ROUTER_SILENT), *minutes(60, 61, ONLINE)]
    [o] = history(write(tmp_path, entries), at(61))["outages"]
    assert o["fixed_by"] == "itself" and o["steps"][0]["worked"] is False


def test_a_failed_reset(tmp_path):
    entries = [*minutes(0, 20, ROUTER_SILENT), (20, ROUTER_SILENT, "reset (no internet since 00:00) failed: OSError: x"),
               *minutes(21, 22, ONLINE)]
    [o] = history(write(tmp_path, entries), at(22))["outages"]
    assert o["steps"][0]["failed"] is True and o["steps"][0]["worked"] is False and o["fixed_by"] == "itself"


def test_an_outage_going_on_now(tmp_path):
    h = history(write(tmp_path, [*minutes(0, 5, ONLINE), *minutes(5, 30, GONE)]), at(30))
    [o] = h["outages"]
    assert o["end"] is None and o["ended"] is None and o["seconds"] == 25 * 60 and o["short"] is False
    assert h["now"] == {"state": "chip", "since": at(5)}


def test_an_outage_that_ends_where_the_log_stops(tmp_path):
    """Switched off by hand mid-outage: the outage ends at its last line, then there's no record."""
    entries = [*minutes(0, 5, ONLINE), *minutes(5, 30, GONE), *minutes(120, 130, ONLINE)]
    h = history(write(tmp_path, entries), at(130))
    [o] = h["outages"]
    assert o["ended"] == "gap" and o["end"] == at(30) and o["fixed_by"] is None
    [gap] = [g for g in h["gaps"] if not g["first"]]
    assert gap["start"] == at(30) and gap["end"] == at(120) and gap["seconds"] == 90 * 60


def test_low_power_pauses_end_an_outage_and_dont_count(tmp_path):
    entries = [*minutes(0, 30, ONLINE), *minutes(30, 40, ROUTER_SILENT), *minutes(40, 60, Check(), "paused: low power")]
    h = history(write(tmp_path, entries), at(60))
    [o] = h["outages"]
    assert o["ended"] == "paused" and o["fixed_by"] is None
    assert h["online_percent"] == 75.0 and h["logged_s"] == 40 * 60  # the pause isn't in it
    assert h["now"]["state"] == "paused"


def test_the_gaps_before_and_after_the_lines(tmp_path):
    h = history(write(tmp_path, minutes(60, 70, ONLINE)), at(100), days=1)
    assert [(g["first"], g["last"]) for g in h["gaps"]] == [(True, False), (False, True)]
    assert h["gaps"][0]["end"] == at(60) and h["gaps"][1]["start"] == at(70)
    assert h["now"] == {"state": "unknown", "since": None}  # the last line is 30 minutes old


def test_only_the_last_days_count(tmp_path):
    h = history(write(tmp_path, [*minutes(0, 10, GONE), *minutes(10, 20, ONLINE)]), at(10 + 3 * 24 * 60), days=2)
    assert h["spans"] == [] and h["outages"] == [] and h["online_percent"] is None
    assert h["from"] == at(10 + 24 * 60)


def test_the_signal_is_averaged_and_breaks_at_gaps(tmp_path):
    entries = [(0, ONLINE, "", Radio("Home", "x", -60)), (1, ONLINE, "", Radio("Home", "x", -70)),
               (200, ONLINE, "", Radio("Home", "x", -80))]
    h = history(write(tmp_path, entries), at(240), days=1, points=96)  # 15-minute buckets
    assert h["step_s"] == 900
    assert [(p["dbm"], p["after_gap"]) for p in h["signal"]] == [(-65.0, False), (-80.0, True)]


def test_nothing_logged(tmp_path):
    h = wifi_history.summary(tmp_path, at(0))
    assert h["spans"] == [] and h["outages"] == [] and h["signal"] == [] and h["online_percent"] is None
    assert json.loads(state.dumps(h))["now"] == {"state": "unknown", "since": None}  # all of it goes out as JSON
