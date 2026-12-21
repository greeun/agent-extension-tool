"""Per-device usage: config parsing, SSH fetch, sort, CLI, TUI Devices table."""
from __future__ import annotations

import io
import json
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import axt


def _entry(session: str, model: str = "claude-opus-4-7", out: int = 2000) -> "axt.UnifiedUsageEntry":
    return axt.UnifiedUsageEntry(
        platform="claude", model=model, timestamp="2026-05-20T00:00:00.000Z",
        session_id=session, project_path="proj-x", input_tokens=1000,
        output_tokens=out, cache_write_tokens=500, cache_read_tokens=8000)


def _row(name: str, cost: float, status: str = "ok", sessions: int = 1) -> "axt.DeviceUsage":
    return axt.DeviceUsage(name=name, status=status, cost_usd=cost, sessions=sessions,
                           messages=sessions, input_tokens=int(cost * 10))


# ─── Config ──────────────────────────────────────────────────────────────────


def test_devices_config_round_trips(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"devices": [
        {"name": "host-a", "ssh": "alias-a"}, "host-b", {"name": ""}, 3, "host-b"]}))
    cfg = axt.load_config(path)
    assert cfg.devices == (axt.DeviceConfig("host-a", "alias-a"), axt.DeviceConfig("host-b"))
    axt.save_config(path, cfg)
    assert json.loads(path.read_text())["devices"] == [
        {"name": "host-a", "ssh": "alias-a"}, {"name": "host-b"}]


def test_save_config_omits_devices_when_empty(tmp_path: Path):
    path = tmp_path / "config.json"
    axt.save_config(path, axt.AxtConfig())
    assert "devices" not in json.loads(path.read_text())


# ─── Local IDs / fetch / collect ─────────────────────────────────────────────


def test_local_session_ids_reads_only_per_machine_traces(tmp_path: Path):
    (tmp_path / "session-env" / "sess-a").mkdir(parents=True)
    (tmp_path / "file-history" / "sess-b").mkdir(parents=True)
    (tmp_path / "history.jsonl").write_text(
        json.dumps({"sessionId": "sess-c"}) + "\nnot json\n" + json.dumps({"display": "x"}) + "\n")
    (tmp_path / "projects" / "proj-x").mkdir(parents=True)
    (tmp_path / "projects" / "proj-x" / "sess-synced.jsonl").write_text("")
    assert axt.local_session_ids(tmp_path) == {"sess-a", "sess-b", "sess-c"}


def _fake_run(returncode: int, stdout: str = "", stderr: str = ""):
    def run(cmd, **kw):
        run.cmd = cmd
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)
    return run


def test_fetch_remote_parses_session_ids(monkeypatch):
    run = _fake_run(0, json.dumps({"device": "host-a", "sessionIds": ["s1", "s2"]}))
    monkeypatch.setattr(subprocess, "run", run)
    r = axt.fetch_remote_session_ids(axt.DeviceConfig("host-a", "alias-a"))
    assert (r.status, r.session_ids) == ("ok", frozenset({"s1", "s2"}))
    assert "BatchMode=yes" in run.cmd and "alias-a" in run.cmd
    assert run.cmd[-1].endswith("axt usage sessions --json")


def test_fetch_remote_ssh_failure_is_unreachable(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(255, stderr="Connection refused"))
    r = axt.fetch_remote_session_ids(axt.DeviceConfig("host-a"))
    assert (r.status, r.error) == ("unreachable", "Connection refused")


def test_fetch_remote_old_axt_is_outdated(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(
        2, stderr="axt usage: error: argument action: invalid choice: 'sessions'"))
    r = axt.fetch_remote_session_ids(axt.DeviceConfig("host-a"))
    assert r.status == "outdated"


def test_fetch_remote_timeout_is_unreachable(monkeypatch):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(subprocess, "run", run)
    assert axt.fetch_remote_session_ids(axt.DeviceConfig("host-a")).status == "unreachable"


def _answers(mapping: dict):
    def fetch(device):
        fetch.asked.append(device.name)
        v = mapping[device.name]
        if isinstance(v, str):
            return axt.DeviceSessions(name=device.name, status=v, error="x")
        return axt.DeviceSessions(name=device.name, session_ids=frozenset(v))
    fetch.asked = []
    return fetch


def test_collect_attributes_shared_sessions_to_their_device():
    entries = [_entry("s1"), _entry("s1"), _entry("s2"), _entry("s3"), _entry("s9")]
    fetch = _answers({"host-a": {"s2"}, "host-b": {"s3"}})
    devices = (axt.DeviceConfig("host-a"), axt.DeviceConfig("host-self"), axt.DeviceConfig("host-b"))
    rows = axt.collect_device_usage(devices, entries=entries, local_name="host-self",
                                    local_ids={"s1"}, fetch=fetch)
    assert sorted(fetch.asked) == ["host-a", "host-b"]  # never SSH to self
    by = {r.name: r for r in rows}
    assert [r.name for r in rows] == ["host-a", "host-self", "host-b", "unknown"]
    assert (by["host-self"].messages, by["host-self"].sessions, by["host-self"].is_local) == (2, 1, True)
    assert by["host-a"].messages == 1 and by["host-b"].messages == 1 and by["unknown"].messages == 1
    assert sum(r.cost_usd for r in rows) > 0


def test_collect_first_claimant_wins_and_failed_device_keeps_a_status_row():
    entries = [_entry("s1"), _entry("s2")]
    fetch = _answers({"host-a": {"s1"}, "host-b": "unreachable"})
    devices = (axt.DeviceConfig("host-a"), axt.DeviceConfig("host-b"))
    rows = axt.collect_device_usage(devices, entries=entries, local_name="host-self",
                                    local_ids={"s1"}, fetch=fetch)
    by = {r.name: r for r in rows}
    assert [r.name for r in rows] == ["host-self", "host-a", "host-b", "unknown"]
    # Unlisted self is prepended, so it is the first claimant of shared "s1".
    assert by["host-self"].messages == 1 and by["host-a"].messages == 0
    assert by["host-b"].status == "unreachable" and by["unknown"].messages == 1


def test_collect_turns_a_crashing_fetch_into_an_error_row():
    def fetch(device):
        raise RuntimeError("boom")
    rows = axt.collect_device_usage((axt.DeviceConfig("host-a"),), entries=[],
                                    local_name="host-self", local_ids=set(), fetch=fetch)
    assert rows[1].status == "error" and "boom" in rows[1].error


# ─── Sort ────────────────────────────────────────────────────────────────────


def test_sort_by_device_and_cost_keeps_unknown_and_failed_rows_last():
    rows = [_row("bravo", 1.0), _row("unknown", 9.0), _row("alpha", 3.0),
            _row("zulu", 0, status="unreachable"), _row("charlie", 2.0)]
    assert [r.name for r in axt.sort_device_usage(rows, "cost")] == [
        "alpha", "charlie", "bravo", "unknown", "zulu"]
    assert [r.name for r in axt.sort_device_usage(rows, "device")] == [
        "alpha", "bravo", "charlie", "unknown", "zulu"]
    assert [r.name for r in axt.sort_device_usage(rows, "device", desc=True)] == [
        "charlie", "bravo", "alpha", "unknown", "zulu"]
    # Unknown column → the first (cost).
    assert axt.sort_device_usage(rows, "nope")[0].name == "alpha"


# ─── CLI ─────────────────────────────────────────────────────────────────────


def _isolate(tmp_path: Path, monkeypatch, config: dict | None = None) -> None:
    monkeypatch.setattr("axt.load_unified_usage", lambda **kw: [_entry("s1")])
    cfg = tmp_path / "config.json"
    if config is not None:
        cfg.write_text(json.dumps(config))
    monkeypatch.setattr("axt.AXT_CONFIG_PATH", cfg)
    monkeypatch.setattr("axt.CACHE_DIR_FOR_USAGE", tmp_path / "cache")
    monkeypatch.setattr("axt.PATHS", axt.Paths(projects=tmp_path / "projects"))
    monkeypatch.setattr("axt.local_device_name", lambda: "host-self")


def _run(argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = axt.main(argv)
    return code, out.getvalue()


def test_usage_month_json_reports_totals(tmp_path: Path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    code, out = _run(["usage", "month", "--json", "--timezone", "UTC"])
    data = json.loads(out)
    assert code == 0
    assert (data["device"], data["sessions"], data["messages"]) == ("host-self", 1, 1)
    assert data["cost"]["usd"] > 0


def test_usage_sessions_json_is_the_device_wire_format(tmp_path: Path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr("axt.local_session_ids", lambda: {"s2", "s1"})
    code, out = _run(["usage", "sessions", "--json"])
    assert code == 0
    data = json.loads(out)
    assert data == {"device": "host-self", "sessionIds": ["s1", "s2"]}
    assert axt.device_sessions_from_json("host-self", data).session_ids == {"s1", "s2"}


def test_usage_devices_sorts_by_device(tmp_path: Path, monkeypatch):
    _isolate(tmp_path, monkeypatch, {"devices": ["host-b", "host-self", "host-a"]})
    monkeypatch.setattr("axt.local_session_ids", lambda: {"s1"})
    fake = lambda d: axt.DeviceSessions(name=d.name)
    monkeypatch.setattr("axt.fetch_remote_session_ids", fake)
    monkeypatch.setattr("axt.core.fetch_remote_session_ids", fake)
    code, out = _run(["usage", "devices", "--sort", "device", "--json", "--timezone", "UTC"])
    assert code == 0
    rows = json.loads(out)
    assert [r["device"] for r in rows] == ["host-a", "host-b", "host-self"]
    assert rows[2]["messages"] == 1 and rows[2]["local"] is True
    code, out = _run(["usage", "devices", "--sort", "device", "--desc", "--timezone", "UTC"])
    assert out.index("host-self") < out.index("host-b") < out.index("host-a")


# ─── TUI ─────────────────────────────────────────────────────────────────────


def _tui_state() -> "axt.TuiState":
    s = axt.TuiState()
    s.usage_config = axt.AxtConfig(devices=(axt.DeviceConfig("host-a"), axt.DeviceConfig("host-b")))
    s.usage_devices = [_row("host-b", 1.0), _row("host-a", 2.0), _row("host-c", 0, "unreachable")]
    return s


def _device_names(state) -> list[str]:
    lines = axt.tui.tabs._usage_device_lines(state, state.usage_config, 120)
    return [t.split()[0] for _, t, _, _ in lines[2:] if t]


def test_tui_s_cycles_device_sort_and_S_flips(monkeypatch):
    s = _tui_state()
    assert _device_names(s) == ["host-a", "host-b", "host-c"]  # cost▼
    msg = axt.handle_usage_input(s, ord("s"))
    assert s.usage_device_sort == "device" and "device▲" in msg
    assert _device_names(s) == ["host-a", "host-b", "host-c"]
    axt.handle_usage_input(s, ord("S"))
    assert s.usage_device_sort_desc is True
    assert _device_names(s) == ["host-b", "host-a", "host-c"]
    # A new column resets to its natural direction.
    axt.handle_usage_input(s, ord("s"))
    assert (s.usage_device_sort, s.usage_device_sort_desc) == ("tokens", None)


def test_tui_device_header_marks_the_sorted_column():
    s = _tui_state()
    s.usage_device_sort = "device"
    lines = axt.tui.tabs._usage_device_lines(s, s.usage_config, 120)
    assert "sort=device▲" in lines[0][1]
    assert "device▲" in lines[1][1] and "cost▼" not in lines[1][1]


def test_tui_no_devices_hides_table_and_s_explains():
    s = axt.TuiState()
    s.usage_config = axt.AxtConfig()
    assert axt.tui.tabs._usage_device_lines(s, s.usage_config, 120) == []
    assert "no devices configured" in axt.handle_usage_input(s, ord("s"))


def test_device_sort_pref_persists():
    s = axt.TuiState()
    s.usage_device_sort, s.usage_device_sort_desc = "device", True
    prefs = axt.collect_sort_prefs(s)
    assert prefs["usage-devices"] == axt.SortPref(column="device", desc=True)
    fresh = axt.TuiState()
    axt.apply_sort_prefs(fresh, prefs)
    assert (fresh.usage_device_sort, fresh.usage_device_sort_desc) == ("device", True)
    assert "usage-devices" not in axt.collect_sort_prefs(axt.TuiState())
