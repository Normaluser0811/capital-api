#!/usr/bin/env python
"""群益海期 K 線抓價小程式（同一次登入：先日 K、可接著分 K）。

用法（真登入只在主 repo 跑；測試一律用假物件）：

    fetch_klines.py --kind day|minute --start YYYY-MM-DD --end YYYY-MM-DD --out <檔.json>
                    --codes <交易所,代碼> ...
                    [--minute-codes <交易所,代碼> ... --minute-start YYYY-MM-DD] [--minutes N]

輸出 JSON（UTF-8）：fetched_at、kind、minutes、requests[]、stray[]。K 線字串照群益回呼收到的原樣放進
lines，一字不改。結束碼：0＝檔已寫（個別代碼可能 empty／error）；2＝缺帳密或登入失敗（不留檔）；
3＝參數錯誤或其他錯誤（不留檔）。
"""
import argparse
import json
import os
import sys
import time
import traceback
from datetime import date as _date, datetime, timedelta, timezone
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure") and _stream.encoding != "utf-8":
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

import comtypes.client  # noqa: E402

from capitalapi import CapitalClient, LoginError  # noqa: E402
from capitalapi.skcom import create_os_quote_lib  # noqa: E402

KLINE_TYPE = {"day": 1, "minute": 0}
QUIET_S = 2.0
MAX_WAIT_S = 20.0
POLL_S = 0.5
CONNECT_WAIT_S = 20.0
EXIT_OK, EXIT_LOGIN, EXIT_OTHER = 0, 2, 3

_TAIPEI = timezone(timedelta(hours=8))   # 台灣沒有夏令時間；不用 ZoneInfo（venv 沒裝 tzdata）


def now_taipei() -> datetime:
    return datetime.now(_TAIPEI)


class _BadArgs(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401
        raise _BadArgs(message)


class _State:
    def __init__(self):
        self.want = ""        # 正在要的代碼（不含交易所）
        self.target: str | None = None   # 正在要的「交易所,代碼」；沒有請求在跑時為 None
        self.kind: str | None = None
        self.lines: list[str] = []
        self.last: float | None = None
        self.stray: list[dict] = []


def _make_pump():
    import pythoncom

    def pump(seconds: float):
        end = time.time() + seconds
        while time.time() < end:
            pythoncom.PumpWaitingMessages()
            time.sleep(0.05)

    return pump


def _build_event(state: _State):
    class Ev:
        def OnConnect(self, code, socket_code):
            print(f"[OnConnect] code={code} socket={socket_code}")

        def OnKLineData(self, stock_no, data):
            if str(stock_no) == state.want:
                state.lines.append(str(data))
                state.last = time.time()
            else:
                state.stray.append({"stock_no": str(stock_no), "line": str(data),
                                    "during": state.target, "during_kind": state.kind})

    return Ev()


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = _Parser(description="群益海期 K 線抓價（日 K／分 K，同一次登入）")
    p.add_argument("--kind", required=True, choices=sorted(KLINE_TYPE))
    p.add_argument("--start", required=True, help="YYYY-MM-DD")
    p.add_argument("--end", required=True, help="YYYY-MM-DD")
    p.add_argument("--out", required=True, help="輸出 JSON 路徑")
    p.add_argument("--codes", required=True, nargs="+", help="<交易所,代碼> ...")
    p.add_argument("--minute-codes", nargs="+", default=None, help="同一次登入接著抓分 K 的代碼")
    p.add_argument("--minute-start", default=None, help="分 K 起日 YYYY-MM-DD（終日用 --end）")
    p.add_argument("--minutes", type=int, default=None, help="分 K 的分鐘數（>=1，預設 1）")
    return p.parse_args(argv)


def _bad_codes(codes: list[str], label: str) -> str | None:
    for c in codes:
        parts = c.split(",")
        if len(parts) != 2 or not parts[0] or not parts[1] or any(x != x.strip() for x in parts):
            return f"{label} 需為「交易所,代碼」：{c!r}"
    if len(set(codes)) != len(codes):
        return f"{label} 有重複代碼"
    return None


def _validate(args: argparse.Namespace) -> str | None:
    """回錯誤說明；None＝通過。通過時另外在 args 加 start_d／end_d／minute_start_d（date；原字串欄位不動）。"""
    try:
        start = _date.fromisoformat(args.start)
        end = _date.fromisoformat(args.end)
        mstart = _date.fromisoformat(args.minute_start) if args.minute_start else None
    except ValueError as exc:
        return f"日期格式錯誤：{exc}"
    if start > end:
        return "--start 晚於 --end"
    msg = _bad_codes(args.codes, "--codes")
    if msg:
        return msg
    if args.minutes is not None and args.minutes < 1:
        return "--minutes 需 >= 1"
    if args.minute_codes is not None:
        if args.kind != "day":
            return "--minute-codes 只能配 --kind day"
        msg = _bad_codes(args.minute_codes, "--minute-codes")
        if msg:
            return msg
        if mstart is None:
            return "--minute-codes 必須帶 --minute-start"
        if mstart > end:
            return "--minute-start 晚於 --end"
    else:
        if mstart is not None:
            return "--minute-start 必須配 --minute-codes"
        if args.kind == "day" and args.minutes is not None:
            return "--minutes 只配 --kind minute 或 --minute-codes"
    args.start_d, args.end_d, args.minute_start_d = start, end, mstart
    return None


def _request_dict(kind: str, minutes: int | None, code: str, start: _date, end: _date,
                  status: str, error: str | None, lines: list[str], rc) -> dict:
    """requests[] 的唯一建構點（含中止的那幾檔），順便印每檔一行。"""
    print(f"{kind} {code} rc={rc} rows={len(lines)} status={status}")
    return {"kind": kind, "minutes": minutes, "code": code, "start": start.isoformat(),
            "end": end.isoformat(), "status": status, "error": error, "lines": list(lines)}


def _collect(os_lib, pump, state: _State, target: str, kind: str, start: _date, end: _date,
             minutes: int | None) -> dict:
    """向群益要一檔 K 線並收齊；minutes 是記進結果的值（日 K 為 None）。"""
    state.want, state.target, state.kind = target.split(",", 1)[1], target, kind
    state.lines, state.last = [], None
    rc = None

    def req(status: str, error: str | None) -> dict:
        return _request_dict(kind, minutes, target, start, end, status, error, state.lines, rc)

    t0 = time.time()
    try:
        rc = os_lib.SKOSQuoteLib_RequestKLineByDate(
            target, KLINE_TYPE[kind], start.strftime("%Y%m%d"), end.strftime("%Y%m%d"),
            minutes if kind == "minute" else 1)
    except Exception as exc:  # noqa: BLE001
        return req("error", f"{type(exc).__name__}: {exc}")
    if rc != 0:
        return req("error", f"RequestKLineByDate rc={rc}")
    while time.time() - t0 < MAX_WAIT_S:
        pump(POLL_S)              # 泵的例外不在此接
        if state.lines and time.time() - state.last > QUIET_S:
            return req("ok", None)
    return req("empty", None) if not state.lines else req("error", "20 秒上限時仍在收")


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def _fetch(args: argparse.Namespace, out: Path, part: Path) -> int:
    user_id = os.getenv("CAPITAL_USER_ID", "")
    password = os.getenv("CAPITAL_PASSWORD", "")
    if not user_id or not password:
        print("❌ 請在 .env 設定 CAPITAL_USER_ID / CAPITAL_PASSWORD")
        return EXIT_LOGIN

    pump = _make_pump()
    state = _State()
    client = CapitalClient()
    os_lib = None
    handler = None
    try:
        print("📡 登入群益…")
        try:
            client.login(user_id, password)
        except LoginError as exc:
            print(f"❌ 群益登入失敗：{exc.message} (code={exc.code})")
            return EXIT_LOGIN
        os_lib = create_os_quote_lib()
        handler = comtypes.client.GetEvents(os_lib, _build_event(state))

        rc = os_lib.SKOSQuoteLib_EnterMonitorLONG()
        print(f"EnterMonitorLONG rc={rc}")
        deadline = time.time() + CONNECT_WAIT_S
        connected = False
        while time.time() < deadline:
            pump(POLL_S)
            try:
                if int(os_lib.SKOSQuoteLib_IsConnected()) == 1:
                    connected = True
                    break
            except Exception:  # noqa: BLE001
                pass
        if not connected:
            print(f"❌ {CONNECT_WAIT_S:.0f} 秒內未連上群益報價")
            return EXIT_OTHER
        pump(3.0)

        fetched_at = now_taipei().isoformat(timespec="seconds")
        minutes = args.minutes if args.minutes is not None else 1
        requests: list[dict] = []

        def payload() -> dict:
            return {"fetched_at": fetched_at, "kind": args.kind,
                    "minutes": minutes if args.kind == "minute" else None,
                    "requests": requests, "stray": state.stray}

        for code in args.codes:
            requests.append(_collect(os_lib, pump, state, code, args.kind, args.start_d, args.end_d,
                                     minutes if args.kind == "minute" else None))

        if args.minute_codes:
            _write_json(part, payload())      # 日 K 先落檔：分 K 階段被砍時還撿得回
            for i, code in enumerate(args.minute_codes):
                try:
                    requests.append(_collect(os_lib, pump, state, code, "minute",
                                             args.minute_start_d, args.end_d, minutes))
                except Exception as exc:  # noqa: BLE001
                    msg = f"分 K 階段中止：{type(exc).__name__}: {exc}"
                    print(f"❌ {msg}")
                    for j, rest in enumerate(args.minute_codes[i:]):
                        requests.append(_request_dict(
                            "minute", minutes, rest, args.minute_start_d, args.end_d, "error", msg,
                            state.lines if j == 0 else [], None))
                    break

        _write_json(part, payload())
        os.replace(part, out)
        print(f"📝 已寫出：{out}")
        return EXIT_OK
    finally:
        try:
            if os_lib is not None:
                os_lib.SKOSQuoteLib_LeaveMonitor()
        except Exception:  # noqa: BLE001
            pass
        handler = None  # noqa: F841
        if client.is_logged_in:
            client.logout()
        print("📴 已結束。")


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse(argv)
        problem = _validate(args)
    except _BadArgs as exc:
        print(f"❌ 參數錯誤：{exc}", file=sys.stderr)
        return EXIT_OTHER
    out = Path(args.out)
    part = Path(str(out) + ".part")
    if problem:
        print(f"❌ 參數錯誤：{problem}", file=sys.stderr)
        part.unlink(missing_ok=True)
        return EXIT_OTHER
    try:
        rc = _fetch(args, out, part)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        rc = EXIT_OTHER
    if rc in (EXIT_LOGIN, EXIT_OTHER):
        part.unlink(missing_ok=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
