"""fetch_klines.py 的單元測試。

🔴 絕不登入群益：autouse 守衛把 CapitalClient、create_os_quote_lib、_make_pump、
comtypes 的事件註冊換成「一叫就拋 BaseException」的替身，並刪掉帳密環境變數。
每個要跑 main 的測試都用 _run 換成假物件；不叫 _run 的測試（參數錯誤）靠守衛證明
參數檢查先於讀帳密與建任何群益物件。
"""
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "fetch_klines", REPO / "scripts" / "fetch_klines.py")
fk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fk)

NOW = datetime(2026, 12, 8, 7, 31, 2, tzinfo=timezone(timedelta(hours=8)))
OJ = ["2026/11/10, 132.9000000000, 134.0000000000, 131.5000000000, 133.2500000000, 1520",
      "2026/11/11, 133.2500000000, 133.5000000000, 130.0000000000, 130.4000000000, 980"]
W_ROWS = ["2026/11/10, 600.0, 610.0, 590.0, 605.0, 100", "2026/11/11, 605.0, 615.0, 600.0, 610.0, 90"]
MIN_ROWS = ["2026/12/04 08:00, 600.0, 601.0, 599.0, 600.5, 10"]


class _RealLoginAttempt(BaseException):
    """測試碰到真登入路徑就拋它；BaseException 讓 except Exception 接不到。"""


def _raiser(*_a, **_k):
    raise _RealLoginAttempt("測試嘗試真登入群益")


@pytest.fixture(autouse=True)
def _no_real_login(monkeypatch):
    monkeypatch.setattr(fk, "CapitalClient", _raiser)
    monkeypatch.setattr(fk, "create_os_quote_lib", _raiser)
    monkeypatch.setattr(fk, "_make_pump", _raiser)
    monkeypatch.setattr(fk, "comtypes", SimpleNamespace(client=SimpleNamespace(GetEvents=_raiser)))
    monkeypatch.delenv("CAPITAL_USER_ID", raising=False)
    monkeypatch.delenv("CAPITAL_PASSWORD", raising=False)


class _FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _FakeClient:
    def __init__(self, login_error=None):
        self.login_error = login_error
        self.login_calls = 0
        self.logout_calls = 0
        self.is_logged_in = False

    def login(self, _user, _password):
        self.login_calls += 1
        if self.login_error is not None:
            raise self.login_error
        self.is_logged_in = True

    def logout(self):
        self.logout_calls += 1
        self.is_logged_in = False


class _FakeOSLib:
    """只留連線、抓 K、LeaveMonitor。資料在泵（tick）時才經回呼送出。"""

    def __init__(self, rows=None, rc=None, raise_for=None, drip=(), extra=None,
                 connected=True, crash_on_type=None, crash_after=0, extra_at_tick=1, pre_extra=None):
        self.rows = rows or {}                  # (target, type) -> list[str]
        self.rc = rc or {}                      # (target, type) -> 非 0 回傳碼
        self.raise_for = raise_for or {}        # (target, type) -> 例外
        self.drip = set(drip)                   # 這些請求每泵吐一列、不停
        self.extra = list(extra or [])          # [(stock_no, line)]，第一次送資料時夾帶
        self.connected = connected
        self.crash_on_type = crash_on_type
        self.crash_after = crash_after          # 該請求泵過幾次以後才開始拋
        self.extra_at_tick = extra_at_tick      # extra 在該請求的第幾次泵送出
        self.pre_extra = list(pre_extra or [])  # 沒有請求在跑時（第一次泵）送出的回呼
        self._k = 0
        self.calls = []                         # (target, type, start, end, minutes, 時鐘)
        self.event = None
        self.clock = None
        self.out = None
        self.part_at_minute = None
        self.left = 0
        self._cur = None
        self._sent = 0
        self._n = 0

    def SKOSQuoteLib_EnterMonitorLONG(self):  # noqa: N802
        return 0

    def SKOSQuoteLib_IsConnected(self):  # noqa: N802
        return 1 if self.connected else 0

    def SKOSQuoteLib_RequestKLineByDate(self, target, ktype, start, end, minutes):  # noqa: N802
        self.calls.append((target, ktype, start, end, minutes, self.clock.time()))
        if ktype == 0 and self.part_at_minute is None:
            part = Path(str(self.out) + ".part")
            if part.exists():
                self.part_at_minute = json.loads(part.read_text(encoding="utf-8"))
        key = (target, ktype)
        if key in self.raise_for:
            raise self.raise_for[key]
        if key in self.rc:
            return self.rc[key]
        self._cur, self._sent, self._k = key, 0, 0
        return 0

    def SKOSQuoteLib_LeaveMonitor(self):  # noqa: N802
        self.left += 1
        return 0

    def tick(self):
        """泵一次：送出目前請求的資料。"""
        while self.pre_extra and self._cur is None:
            stock_no, line = self.pre_extra.pop(0)
            self.event.OnKLineData(stock_no, line)
        if self._cur is None:
            return
        target, ktype = self._cur
        self._k += 1
        if (self.crash_on_type is not None and ktype == self.crash_on_type
                and self._k > self.crash_after):
            raise RuntimeError("tick boom")
        code = target.split(",", 1)[1]
        if self._cur in self.drip:
            self._n += 1
            self.event.OnKLineData(code, f"2026/11/{self._n:02d}, 1, 1, 1, 1, 1")
            return
        if self._k == self.extra_at_tick:
            for stock_no, line in self.extra:
                self.event.OnKLineData(stock_no, line)
            self.extra = []
        if self._k == 1:
            for row in self.rows.get(self._cur, []):
                self.event.OnKLineData(code, row)


def _run(monkeypatch, tmp_path, argv, lib, client=None, creds=True, constructed=None):
    clock = _FakeClock()
    out = tmp_path / "o.json"
    constructed = [] if constructed is None else constructed
    client = client if client is not None else _FakeClient()
    if isinstance(lib, _FakeOSLib):
        lib.clock, lib.out = clock, out

    def _client_factory():
        constructed.append(client)
        return client

    def _lib_factory():
        if isinstance(lib, Exception):
            raise lib
        return lib

    def _pump():
        def pump(seconds):
            clock.sleep(seconds)
            if isinstance(lib, _FakeOSLib):
                lib.tick()
        return pump

    def _get_events(os_lib, ev):
        os_lib.event = ev
        return object()

    monkeypatch.setattr(fk, "time", clock)
    monkeypatch.setattr(fk, "_make_pump", _pump)
    monkeypatch.setattr(fk, "CapitalClient", _client_factory)
    monkeypatch.setattr(fk, "create_os_quote_lib", _lib_factory)
    monkeypatch.setattr(fk, "comtypes", SimpleNamespace(client=SimpleNamespace(GetEvents=_get_events)))
    monkeypatch.setattr(fk, "now_taipei", lambda: NOW)
    if creds:
        monkeypatch.setenv("CAPITAL_USER_ID", "fake-user")
        monkeypatch.setenv("CAPITAL_PASSWORD", "fake-password")
    rc = fk.main(list(argv) + ["--out", str(out)])
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    return rc, data


DAY_ARGS = ["--kind", "day", "--start", "2026-11-10", "--end", "2026-12-07"]


def test_guard_blocks_real_login():
    for f in (fk.CapitalClient, fk.create_os_quote_lib, fk._make_pump, fk.comtypes.client.GetEvents):
        with pytest.raises(_RealLoginAttempt):
            f()
    assert "CAPITAL_USER_ID" not in os.environ and "CAPITAL_PASSWORD" not in os.environ


def test_day_lines_kept_verbatim_in_order(monkeypatch, tmp_path):
    lib = _FakeOSLib(rows={("ICEUS,OJF2701", 1): OJ})
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "ICEUS,OJF2701"], lib)
    assert rc == 0 and d["kind"] == "day" and d["minutes"] is None and d["stray"] == []
    assert d["fetched_at"] == "2026-12-08T07:31:02+08:00"
    assert d["requests"] == [{"kind": "day", "minutes": None, "code": "ICEUS,OJF2701", "start": "2026-11-10",
                              "end": "2026-12-07", "status": "ok", "error": None, "lines": OJ}]
    assert [c[:5] for c in lib.calls] == [("ICEUS,OJF2701", 1, "20261110", "20261207", 1)]


def test_codes_one_at_a_time_after_two_quiet_seconds(monkeypatch, tmp_path):
    codes = ["CBOT,W2703", "SGX,STF2701", "CME,LC2702"]
    lib = _FakeOSLib(rows={(c, 1): W_ROWS for c in codes})
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", *codes], lib)
    assert rc == 0 and [r["status"] for r in d["requests"]] == ["ok"] * 3
    assert [c[0] for c in lib.calls] == codes
    assert all(2.0 < b[5] - a[5] <= 3.0 for a, b in zip(lib.calls, lib.calls[1:]))


def test_no_rows_is_empty_after_20s(monkeypatch, tmp_path):
    lib = _FakeOSLib(rows={("SGX,STF2701", 1): W_ROWS})
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703", "SGX,STF2701"], lib)
    assert rc == 0
    first, second = d["requests"]
    assert (first["status"], first["error"], first["lines"]) == ("empty", None, [])
    assert second["status"] == "ok" and second["lines"] == W_ROWS
    assert 20.0 <= lib.calls[1][5] - lib.calls[0][5] < 21.0


def test_still_streaming_at_20s_is_error_with_lines_kept(monkeypatch, tmp_path):
    lib = _FakeOSLib(drip=[("CBOT,W2703", 1)])
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], lib)
    assert rc == 0
    r = d["requests"][0]
    assert r["status"] == "error" and r["error"] == "20 秒上限時仍在收" and r["lines"]
    assert all(line.startswith("2026/11/") for line in r["lines"])


def test_request_rc_nonzero_is_error_without_waiting(monkeypatch, tmp_path):
    lib = _FakeOSLib(rc={("CBOT,W2703", 1): 101}, rows={("SGX,STF2701", 1): W_ROWS})
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703", "SGX,STF2701"], lib)
    assert rc == 0
    r = d["requests"][0]
    assert (r["status"], r["error"], r["lines"]) == ("error", "RequestKLineByDate rc=101", [])
    assert lib.calls[1][5] - lib.calls[0][5] < 1.0


def test_request_exception_is_per_code_error(monkeypatch, tmp_path):
    lib = _FakeOSLib(raise_for={("CBOT,W2703", 1): RuntimeError("x")},
                     rows={("SGX,STF2701", 1): W_ROWS})
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703", "SGX,STF2701"], lib)
    assert rc == 0
    assert (d["requests"][0]["status"], d["requests"][0]["error"]) == ("error", "RuntimeError: x")
    assert d["requests"][1]["status"] == "ok"


def test_other_stock_no_goes_to_stray_not_lines(monkeypatch, tmp_path):
    own_rows = W_ROWS
    lib = _FakeOSLib(rows={("CBOT,W2703", 1): own_rows}, extra=[("W2612", "x")])
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], lib)
    assert rc == 0 and d["requests"][0]["status"] == "ok"
    assert d["requests"][0]["lines"] == own_rows
    assert d["stray"] == [{"stock_no": "W2612", "line": "x", "during": "CBOT,W2703", "during_kind": "day"}]


def test_login_failure_exit_2_no_file(monkeypatch, tmp_path):
    lib = _FakeOSLib()
    client = _FakeClient(login_error=fk.LoginError("fake", 9999))
    part = tmp_path / "o.json.part"
    part.write_text("{}", encoding="utf-8")        # 舊殘檔：2 的出口要刪掉
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], lib, client=client)
    out = tmp_path / "o.json"
    assert rc == 2 and not out.exists() and not part.exists() and lib.calls == []
    assert client.login_calls == 1 and client.logout_calls == 0


def test_missing_credentials_exit_2_before_client(monkeypatch, tmp_path):
    constructed = []
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], _FakeOSLib(),
                 creds=False, constructed=constructed)
    assert rc == 2 and constructed == [] and d is None


_C = ["--codes", "CBOT,W2703"]
_M = ["--minute-codes", "CBOT,W2703", "--minute-start", "2026-12-03"]
BAD_ARGV = [
    (DAY_ARGS + _C, False),                                                          # 缺 --out
    (["--kind", "day", "--start", "2026-12-08", "--end", "2026-12-07"] + _C, True),  # start 晚於 end
    (DAY_ARGS + ["--codes", "W2703"], True),                                         # 無逗號
    (DAY_ARGS + ["--codes", "CBOT,W2703", "CBOT,W2703"], True),                      # --codes 同代碼兩次
    (DAY_ARGS + _C + ["--minutes", "5"], True),                                      # --minutes 沒配 --minute-codes
    (["--kind", "week", "--start", "2026-11-10", "--end", "2026-12-07"] + _C, True),
    (["--kind", "minute", "--start", "2026-12-04", "--end", "2026-12-04"] + _C + _M, True),
    (DAY_ARGS + _C + ["--minute-codes", "CBOT,W2703"], True),                        # 缺 --minute-start
    (DAY_ARGS + _C + ["--minute-start", "2026-12-03"], True),                        # 缺 --minute-codes
    (DAY_ARGS + _C + ["--minute-codes", "CBOT,W2703", "--minute-start", "2026-12-08"], True),
    (DAY_ARGS + _C + ["--minute-codes", "CBOT,W2703", "CBOT,W2703",
                      "--minute-start", "2026-12-03"], True),
    (DAY_ARGS + _C + _M + ["--minutes", "0"], True),
    (DAY_ARGS + ["--codes", "CBOT, W2703"], True),                                   # 代碼內有空白
]


@pytest.mark.parametrize("argv,with_out", BAD_ARGV)
def test_bad_arguments_exit_3_not_2(argv, with_out, tmp_path):
    # 不叫 _run：守衛開著、帳密已刪 ⇒ 回 3 不是 2，證明參數檢查先於讀帳密、建泵與建 client
    out = tmp_path / "o.json"
    full = list(argv) + (["--out", str(out)] if with_out else [])
    assert fk.main(full) == 3 and not out.exists()


def test_not_connected_in_20s_exit_3_no_file_and_logout(monkeypatch, tmp_path):
    lib = _FakeOSLib(connected=False)
    client = _FakeClient()
    (tmp_path / "o.json.part").write_text("{}", encoding="utf-8")   # 舊殘檔：3 的出口要刪掉
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], lib, client=client)
    assert rc == 3 and d is None and not (tmp_path / "o.json.part").exists()
    assert lib.calls == [] and client.logout_calls == 1 and lib.left == 1


def test_unexpected_error_exit_3_no_file_and_logout(monkeypatch, tmp_path):
    client = _FakeClient()
    (tmp_path / "o.json.part").write_text("{}", encoding="utf-8")   # 舊殘檔：3 的出口要刪掉
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"],
                 RuntimeError("no com"), client=client)
    assert rc == 3 and d is None and not (tmp_path / "o.json.part").exists()
    assert client.login_calls == 1 and client.logout_calls == 1


def test_minute_kind_passes_type_0_and_minutes(monkeypatch, tmp_path):
    lib = _FakeOSLib(rows={("CBOT,W2703", 0): MIN_ROWS})
    argv = ["--kind", "minute", "--start", "2026-12-04", "--end", "2026-12-04", "--minutes", "1",
            "--codes", "CBOT,W2703"]
    rc, d = _run(monkeypatch, tmp_path, argv, lib)
    assert rc == 0 and d["requests"][0]["lines"] == MIN_ROWS
    assert lib.calls[0][:5] == ("CBOT,W2703", 0, "20261204", "20261204", 1)
    assert d["minutes"] == 1 and (d["requests"][0]["kind"], d["requests"][0]["minutes"]) == ("minute", 1)


MINUTE_ARGS = DAY_ARGS + ["--codes", "CBOT,W2703", "ICEUS,OJF2701",
                          "--minute-codes", "CBOT,W2703", "--minute-start", "2026-12-03"]


def _minute_lib(**kw):
    rows = {("CBOT,W2703", 1): W_ROWS, ("ICEUS,OJF2701", 1): OJ, ("CBOT,W2703", 0): MIN_ROWS}
    return _FakeOSLib(rows=rows, **kw)


def test_minute_codes_same_login_day_first(monkeypatch, tmp_path):
    lib, client, constructed = _minute_lib(), _FakeClient(), []
    rc, d = _run(monkeypatch, tmp_path, MINUTE_ARGS, lib, client=client, constructed=constructed)
    assert rc == 0
    assert len(constructed) == 1 and client.login_calls == 1 and client.logout_calls == 1
    assert [c[:5] for c in lib.calls] == [("CBOT,W2703", 1, "20261110", "20261207", 1),
        ("ICEUS,OJF2701", 1, "20261110", "20261207", 1), ("CBOT,W2703", 0, "20261203", "20261207", 1)]
    assert [(r["kind"], r["minutes"], r["start"]) for r in d["requests"]] == [
        ("day", None, "2026-11-10"), ("day", None, "2026-11-10"), ("minute", 1, "2026-12-03")]
    assert d["requests"][2]["end"] == "2026-12-07" and d["requests"][2]["lines"] == MIN_ROWS
    assert d["kind"] == "day" and d["minutes"] is None


def test_day_written_to_part_before_minute(monkeypatch, tmp_path):
    lib = _minute_lib()
    rc, d = _run(monkeypatch, tmp_path, MINUTE_ARGS, lib)
    assert rc == 0
    assert [(r["kind"], r["status"]) for r in lib.part_at_minute["requests"]] == [("day", "ok"), ("day", "ok")]
    assert lib.part_at_minute["fetched_at"] == "2026-12-08T07:31:02+08:00" and lib.part_at_minute["kind"] == "day"  # R61：.part 與最後輸出同形
    assert set(lib.part_at_minute) == set(d) and lib.part_at_minute["minutes"] is None
    assert lib.part_at_minute["stray"] == []


def test_minute_error_keeps_day_ok(monkeypatch, tmp_path):
    lib = _minute_lib(drip=[("CBOT,W2703", 0)])
    rc, d = _run(monkeypatch, tmp_path, MINUTE_ARGS, lib)
    assert rc == 0 and (tmp_path / "o.json").exists()
    assert [(r["kind"], r["status"]) for r in d["requests"]] == [("day", "ok"), ("day", "ok"), ("minute", "error")]
    assert d["requests"][2]["error"] == "20 秒上限時仍在收" and d["requests"][2]["lines"]
    assert d["requests"][0]["lines"] == W_ROWS and d["requests"][1]["lines"] == OJ


def test_minute_phase_exception_keeps_day(monkeypatch, tmp_path):
    lib = _minute_lib(crash_on_type=0)
    argv = DAY_ARGS + ["--codes", "CBOT,W2703", "--minute-codes", "CBOT,W2703", "ICEUS,OJF2701",
                       "--minute-start", "2026-12-03"]
    rc, d = _run(monkeypatch, tmp_path, argv, lib)
    assert rc == 0 and [r["status"] for r in d["requests"]] == ["ok", "error", "error"]
    assert all(r["error"].startswith("分 K 階段中止：RuntimeError") for r in d["requests"][1:])
    assert [(r["kind"], r["code"]) for r in d["requests"][1:]] == [("minute", "CBOT,W2703"),
                                                                    ("minute", "ICEUS,OJF2701")]
    assert d["requests"][0]["lines"] == W_ROWS
    # 中止＝其後各檔連請求都沒送出（不是逐檔接例外照常往下抓）
    assert [c[:2] for c in lib.calls] == [("CBOT,W2703", 1), ("CBOT,W2703", 0)]


def test_output_replaced_from_part_file(monkeypatch, tmp_path):
    real = os.replace
    replaced = []

    def _record(src, dst):
        replaced.append((Path(src), Path(dst)))
        real(src, dst)

    monkeypatch.setattr(fk.os, "replace", _record)
    out = tmp_path / "o.json"
    lib = _FakeOSLib(rows={("CBOT,W2703", 1): W_ROWS})
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], lib)
    assert rc == 0
    assert replaced == [(Path(str(out) + ".part"), out)]
    assert d is not None and not Path(str(out) + ".part").exists()


def test_day_phase_pump_exception_exit_3_removes_part_and_logs_out(monkeypatch, tmp_path):
    lib = _minute_lib(crash_on_type=1)
    client = _FakeClient()
    part = tmp_path / "o.json.part"
    part.write_text("{}", encoding="utf-8")        # 舊殘檔
    rc, d = _run(monkeypatch, tmp_path, MINUTE_ARGS, lib, client=client)
    assert rc == 3 and d is None and not part.exists()
    assert [c[:2] for c in lib.calls] == [("CBOT,W2703", 1)]
    assert client.logout_calls == 1 and lib.left == 1


def test_abort_keeps_partial_lines_of_the_current_code(monkeypatch, tmp_path):
    lib = _minute_lib(crash_on_type=0, crash_after=1)   # 第一泵送出列、第二泵才拋
    argv = DAY_ARGS + ["--codes", "CBOT,W2703", "--minute-codes", "CBOT,W2703", "ICEUS,OJF2701",
                       "--minute-start", "2026-12-03"]
    rc, d = _run(monkeypatch, tmp_path, argv, lib)
    assert rc == 0
    cur, rest = d["requests"][1:]
    assert cur["status"] == "error" and cur["error"].startswith("分 K 階段中止：RuntimeError")
    assert cur["lines"] == MIN_ROWS
    assert rest["status"] == "error" and rest["lines"] == []
    assert set(cur) == set(d["requests"][0]) == set(rest)      # 中止的那幾檔與一般請求同形


def test_stray_does_not_reset_quiet_timer(monkeypatch, tmp_path):
    # 正常列在第 1 泵（+0.5s），extra 在第 5 泵（+2.5s）；若 stray 也更新計時，收齊會晚到 +5.5s
    lib = _FakeOSLib(rows={("CBOT,W2703", 1): W_ROWS, ("SGX,STF2701", 1): W_ROWS},
                     extra=[("W2612", "x")], extra_at_tick=5)
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703", "SGX,STF2701"], lib)
    assert rc == 0 and [r["status"] for r in d["requests"]] == ["ok", "ok"]
    assert 2.0 < lib.calls[1][5] - lib.calls[0][5] <= 3.0
    assert d["requests"][0]["lines"] == W_ROWS
    assert d["stray"] == [{"stock_no": "W2612", "line": "x", "during": "CBOT,W2703", "during_kind": "day"}]


def test_stray_before_first_request_has_no_during(monkeypatch, tmp_path):
    lib = _FakeOSLib(rows={("CBOT,W2703", 1): W_ROWS}, pre_extra=[("W2612", "early")])
    rc, d = _run(monkeypatch, tmp_path, DAY_ARGS + ["--codes", "CBOT,W2703"], lib)
    assert rc == 0
    assert d["stray"] == [{"stock_no": "W2612", "line": "early", "during": None, "during_kind": None}]
    assert d["requests"][0]["lines"] == W_ROWS
