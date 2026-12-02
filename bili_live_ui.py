#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DD轨迹 · 本地互动记录控制台。

双击「启动控制台.vbs」或运行 python bili_live_ui.py 即可，浏览器会打开仪表盘。
界面提供：采集状态、我的弹幕/礼物/上舰/互动、直播间管理、启停采集、生成报告。
"""

import json
import hmac
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
import ctypes
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

_HAD_STDOUT = sys.stdout is not None

import bili_live as L
import collector_runtime as runtime
from log_tail import tail
from runtime_log import rotate_log

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = L.HERE
PORT = int(os.environ.get("BILI_UI_PORT", "8765"))
PID_FILE = os.path.join(HERE, "collector.pid")
DISABLED_FILE = os.path.join(HERE, "collector.disabled")
CONSOLE_LOG = os.path.join(HERE, "console.log")
READY_FILE = os.path.join(HERE, "console.ready")
TOKEN_FILE = os.path.join(HERE, "console.token")
SETTINGS_FILE = os.path.join(HERE, "settings.json")
COLLECTOR_ARGS_FILE = os.path.join(HERE, "collector.args.json")
UI_MUTEX = "Local\\BiliLiveWatch.Console.v1"
_ui_mutex_handle = None
_api_token = ""
TZ = timezone(timedelta(hours=8))
_event_cache = {"revision": 0}
_event_lock = threading.Lock()
_room_files = {}
_room_cache = {"names": {}, "revision": 0}
_room_lock = threading.Lock()
_settings_lock = threading.Lock()
CREATE_NO_WINDOW = 0x08000000
_alive = {"pid": None, "at": 0.0, "ok": False}
_scan = {"at": 0.0, "pid": None}

import local_security

def acquire_console_lock():
    """控制台只启动一份；重复启动时复用已经监听的本机页面。"""
    global _ui_mutex_handle
    if _ui_mutex_handle:
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, UI_MUTEX)
        if not handle:
            return False
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(handle)
            return False
        _ui_mutex_handle = handle
        return True
    except Exception:
        return True


def console_port_open():
    import socket
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=0.5):
            return True
    except OSError:
        return False


def write_ready():
    try:
        with open(READY_FILE, "w", encoding="utf-8") as fh:
            fh.write("%d %d\n" % (os.getpid(), int(time.time())))
    except OSError:
        pass


def create_api_token():
    global _api_token
    _api_token = secrets.token_urlsafe(32)
    local_security.write_private_text(TOKEN_FILE, _api_token + "\n")
    return _api_token


def read_api_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def local_url(token=None):
    return public_url() + "#token=" + quote(_api_token if token is None else token, safe="")


def public_url():
    return "http://127.0.0.1:%d/" % PORT


def ready_heartbeat():
    while True:
        write_ready()
        time.sleep(5)


def run_quiet(args, timeout=15):
    """执行外部命令但不弹出控制台窗口。"""
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          creationflags=CREATE_NO_WINDOW)


def file_signature(path):
    try:
        stat = os.stat(path)
        return path, stat.st_mtime_ns, stat.st_size
    except OSError:
        return path, None, None


def events_cached(mid, *, chart_time=None):
    """同一批文件只解析一次，每个 UID 复用去重、统计和明细排序。"""
    with _event_lock:
        paths = L.event_files()
        key = tuple(map(file_signature, paths))
        if key != _event_cache.get("key"):
            events = L.load_events(paths)
            _event_cache.update(key=key, events=events, accounts={},
                                revision=_event_cache["revision"] + 1)
        accounts = _event_cache["accounts"]
        if mid not in accounts:
            accounts[mid] = account_summary(_event_cache["events"], mid)
        account = accounts[mid]
        charts = None
        if chart_time is not None:
            since, until, charts = account.get("charts", (0, 0, None))
            if not since <= chart_time < until:
                until, charts = chart_counts(account["by_kind"]["all"], chart_time)
                account["charts"] = chart_time, until, charts
        return _event_cache["revision"], account, charts


def read_pid():
    if not collector_alive():
        return None
    try:
        # 心跳文件里带着采集器真实 PID，比单独维护 PID 文件可靠
        with open(os.path.join(HERE, "collector.alive"), "r", encoding="utf-8") as fh:
            pid = int(fh.read().split()[0])
    except Exception:
        pid = None
    if pid:
        try:
            with open(PID_FILE, "w", encoding="utf-8") as fh:
                fh.write(str(pid))
        except OSError:
            pass
        return pid
    found = find_collector_pid()
    if found:
        try:
            with open(PID_FILE, "w", encoding="utf-8") as fh:
                fh.write(str(found))
        except OSError:
            pass
    return found


def collector_alive():
    """以心跳文件为准判断采集器是否真的在跑（PID 会被系统复用，不可靠）。"""
    try:
        age = time.time() - os.path.getmtime(os.path.join(HERE, "collector.alive"))
    except OSError:
        return False
    return age < 120


def pid_alive(pid):
    """纯 Python 存活判断，不启动外部进程（避免弹出控制台窗口）。"""
    now = time.time()
    if _alive["pid"] == pid and now - _alive["at"] < 10:
        return _alive["ok"]
    ok = False
    try:
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(pid))
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            ok = True
    except Exception:
        ok = False
    _alive.update(pid=pid, at=now, ok=ok)
    return ok


def find_collector_pid():
    """兜底：扫描正在运行的采集进程（结果缓存 60 秒，避免频繁起进程）。"""
    now = time.time()
    if now - _scan["at"] < 60:
        return _scan["pid"]
    pid = None
    try:
        out = run_quiet(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*bili_live.py*collect*' }"
             " | Select-Object -First 1).ProcessId"], timeout=25).stdout.strip()
        candidate = int(out)
        pid = candidate if pid_alive(candidate) else None
    except Exception:
        pid = None
    _scan.update(at=now, pid=pid)
    return pid


def collection_settings():
    defaults = {
        "collection_mode": "auto",
        "manual_rooms": [],
        "follow": True,
        "interval": 60,
        "cap": 0,
        "rotate_mb": 64,
        "keep": 0,
    }
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            defaults.update(saved)
    except Exception:
        pass
    mode = defaults.get("collection_mode")
    if mode not in ("auto", "manual"):
        mode = "auto" if defaults.get("follow", True) else "manual"
    defaults["collection_mode"] = mode
    defaults["follow"] = mode == "auto"
    defaults["cap"] = 0
    defaults["keep"] = 0
    try:
        defaults["manual_rooms"] = sorted({
            int(room) for room in (defaults.get("manual_rooms") or [])
            if str(room).strip().isdigit()
        })
    except Exception:
        defaults["manual_rooms"] = []
    return defaults


def collection_args(settings):
    args = ["collect"]
    if settings.get("collection_mode", "auto") == "auto":
        args.append("--follow")
    else:
        args += ["--rooms", ",".join(
            str(int(room)) for room in settings.get("manual_rooms") or [])]
    args += [
        "--interval", str(int(settings.get("interval", 60))),
        "--cap", "0",
        "--rotate-mb", str(int(settings.get("rotate_mb", 64))),
        "--keep", "0",
    ]
    return args


def write_collection_settings(changes):
    with _settings_lock:
        settings = collection_settings()
        settings.update(changes or {})
        mode = settings.get("collection_mode", "auto")
        if mode not in ("auto", "manual"):
            raise ValueError("collection_mode 必须是 auto 或 manual")
        settings["collection_mode"] = mode
        settings["follow"] = mode == "auto"
        settings["cap"] = 0
        settings["keep"] = 0
        settings["manual_rooms"] = sorted({
            int(room) for room in (settings.get("manual_rooms") or [])
            if str(room).strip().isdigit()
        })
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, ensure_ascii=False, indent=2)
        with open(COLLECTOR_ARGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(collection_args(settings), fh,
                      ensure_ascii=False, indent=1)
        return settings


def collector_start(*, explicit=True):
    from bili_client import ensure_watchdog

    if not explicit and os.path.isfile(DISABLED_FILE):
        return "已停止（手动暂停）"
    settings = collection_settings()
    if (settings.get("collection_mode") == "manual"
            and not settings.get("manual_rooms")):
        return "手动采集模式尚未选择直播间"
    if runtime.read_status(HERE).get("kind") == runtime.LOGIN_REQUIRED:
        return runtime.LOGIN_MESSAGE
    with _settings_lock:
        if explicit or not os.path.isfile(COLLECTOR_ARGS_FILE):
            with open(COLLECTOR_ARGS_FILE, "w", encoding="utf-8") as fh:
                json.dump(collection_args(settings), fh, ensure_ascii=False, indent=1)
    if explicit:
        try:
            os.remove(DISABLED_FILE)   # 解除「停止采集」标记，守护进程才会代管
        except FileNotFoundError:
            pass
    current = read_pid()
    if current and pid_alive(current):
        return "已在运行"
    if explicit:
        runtime.request_start(HERE)
    ensure_watchdog()
    return "已通知守护进程启动采集"


def collector_stop():
    with open(DISABLED_FILE, "w", encoding="utf-8") as fh:
        fh.write("stopped by user\n")   # 置标记，避免守护进程立刻把它拉起来
    pid = read_pid()
    if not pid:
        return "未在运行"
    run_quiet(["taskkill", "/F", "/PID", str(pid)], timeout=15)
    try:
        os.remove(PID_FILE)
    except OSError:
        pass
    return "已停止"


def restart_collection_if_running():
    current = read_pid()
    if not current or not pid_alive(current):
        return ""
    collector_stop()
    time.sleep(0.6)
    _alive.update(pid=None, at=0.0, ok=False)
    try:
        old = time.time() - 3600
        os.utime(os.path.join(HERE, "collector.alive"), (old, old))
    except OSError:
        pass
    return collector_start()


def restart_or_start_collection():
    """应用新的采集参数；未运行时也立即按当前模式启动。"""
    current = read_pid()
    if current and pid_alive(current):
        return restart_collection_if_running()
    return collector_start()


def load_rooms():
    if not os.path.isfile(L.ROOMS_FILE):
        return []
    with open(L.ROOMS_FILE, "r", encoding="utf-8") as fh:
        return json.load(fh).get("rooms", [])


def save_rooms(rooms):
    with open(L.ROOMS_FILE, "w", encoding="utf-8") as fh:
        json.dump({"rooms": rooms}, fh, ensure_ascii=False, indent=2)


def room_names(rooms):
    return {r["roomid"]: r.get("uname") or "" for r in rooms}


def cached_room_file(path, field):
    key = file_signature(path)
    empty = [] if field == "rooms" else {}
    previous = _room_files.get(field, ((None, None, None), empty))
    previous_key = previous[0]
    if key == previous_key:
        return previous

    data = empty
    if key[1] is not None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                items = json.load(fh).get(field) or []
            if not isinstance(items, list):
                raise ValueError("房间数据应为列表")
            if field == "rooms":
                data = items
            else:
                for item in items:
                    channel = item.get("channel") or {}
                    if channel.get("roomId") and channel.get("uName"):
                        data[channel["roomId"]] = channel["uName"]
        except (OSError, ValueError, TypeError, AttributeError):
            # 写文件时可以保留同一路径的上次结果，下次读取会重试。
            return previous if path == previous_key[0] else ((path, None, None), empty)
    entry = key, data
    _room_files[field] = entry
    return entry


def known_room_names():
    """缓存房间清单、旧历史与 v3 历史，保持原有名称覆盖顺序。"""
    with _room_lock:
        rooms_key, rooms = cached_room_file(L.ROOMS_FILE, "rooms")
        history_key, history = cached_room_file(os.path.join(HERE, "danmakus_history.json"), "channels")
        snapshot_key, snapshot = cached_room_file(os.path.join(L.DATA_DIR, "danmakus_v3_snapshot.json"), "items")
        key = rooms_key, history_key, snapshot_key
        if key != _room_cache.get("key"):
            names = room_names(rooms) | history | snapshot
            if names != _room_cache["names"]:
                _room_cache["revision"] += 1
            _room_cache.update(key=key, names=names)
        return rooms, _room_cache["names"], _room_cache["revision"]


KIND_MAP = {"DANMU_MSG": "弹幕", "SEND_GIFT": "礼物", "GUARD_BUY": "上舰",
            "SUPER_CHAT_MESSAGE": "醒目留言"}

EVENT_FILTERS = {
    "danmu": lambda e: e["cmd"] == "DANMU_MSG",
    "gift": lambda e: e["cmd"] == "SEND_GIFT",
    "sc": lambda e: e["cmd"] == "SUPER_CHAT_MESSAGE",
    "guard": lambda e: e["cmd"] == "GUARD_BUY",
    "enter": lambda e: e["cmd"].startswith(("ENTRY_EFFECT", "INTERACT_WORD")),
    "manual": lambda e: e.get("src") == "manual",
}


def event_item(e, names):
    """把一条事件转成界面展示用的结构。"""
    dt = datetime.fromtimestamp((e.get("ts") or 0) / 1000.0, TZ)
    extra = ""
    if e["cmd"] == "SEND_GIFT":
        extra = "×%s" % e.get("num")
    elif e["cmd"] == "GUARD_BUY":
        extra = "%s 个月" % e.get("num")
    amount = L.yuan_of(e)
    return {
        "time": dt.strftime("%m-%d %H:%M:%S"),
        "room": "账号通知" if e.get("room") == 0 else (names.get(e.get("room")) or str(e.get("room"))),
        "kind": KIND_MAP.get(e["cmd"], "互动"),
        "text": (e.get("text") or e.get("gift") or e.get("guard") or e.get("interact")
                 or {"ENTRY_EFFECT": "进入直播间", "ENTRY_EFFECT_MUST_RECEIVE": "进入直播间",
                     "INTERACT_WORD": "进入直播间"}.get(e["cmd"], e["cmd"])),
        "extra": extra,
        "src": e.get("src") or "live",
        "amount": round(amount, 2),
    }


def events_payload(kind="all", limit=100, offset=0):
    """按分类返回明细；kind 可选 all/danmu/gift/sc/guard/enter/manual。"""
    _, names, _ = known_room_names()
    _, account, _ = events_cached(L.cookie_uid())
    by_kind = account["by_kind"]
    sel = by_kind.get(kind, by_kind["all"])
    total = len(sel)
    limit = max(1, min(2000, int(limit or 100)))
    offset = max(0, int(offset or 0))
    pages = max(1, (total + limit - 1) // limit)
    page = min(pages, offset // limit + 1)
    offset = (page - 1) * limit
    return {
        "total": total,
        "kind": kind,
        "offset": offset,
        "limit": limit,
        "page": page,
        "pages": pages,
        "has_prev": page > 1,
        "has_next": page < pages,
        "items": [event_item(e, names) for e in sel[offset:offset + limit]],
    }


def account_summary(events, mid):
    events = L.account_events(events, mid)
    mine = L.dedupe_events(events)
    ordered = sorted(mine, key=lambda e: -(e.get("ts") or 0))
    by_kind = {kind: [e for e in ordered if matches(e)]
               for kind, matches in EVENT_FILTERS.items()}
    by_kind["all"] = ordered
    counts = {kind: len(by_kind[kind]) for kind in ("danmu", "gift", "guard", "sc", "enter")}
    counts.update({
        "total": len(mine),
        "all_events": len(mine),
        "interact": sum(1 for e in mine
                        if (e["cmd"].startswith("INTERACT_WORD")
                            and e.get("interact") != "进入直播间")
                        or e["cmd"] in ("DANMU_MSG", "SEND_GIFT", "GUARD_BUY",
                                        "SUPER_CHAT_MESSAGE", "LIKE_INFO_V3_CLICK")),
    })
    by_room = {}
    for e in mine:
        if not e["cmd"].startswith("MESSAGEBOX"):
            room = e.get("room")
            by_room[room] = by_room.get(room, 0) + 1
    return {
        "by_kind": by_kind,
        "counts": counts,
        "src": L.src_compare(events),
        "spend": L.spend_summary(mine),
        "by_room": sorted(by_room.items(), key=lambda item: -item[1])[:12],
    }


def chart_counts(events, now):
    today = datetime.fromtimestamp(now, TZ).date()
    tomorrow = today + timedelta(days=1)
    expires = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=TZ).timestamp()
    hourly = [0] * 24
    daily = {}
    for e in events:
        ts = (e.get("ts") or 0) / 1000.0
        cutoff = ts + 30 * 86400
        if not ts or cutoff <= now:
            continue
        expires = min(expires, cutoff)
        dt = datetime.fromtimestamp(ts, TZ)
        if dt.date() == today:
            hourly[dt.hour] += 1
        day = dt.strftime("%m-%d")
        daily[day] = daily.get(day, 0) + 1
    return expires, {"hourly": hourly, "daily": sorted(daily.items())}


def build_state():
    rooms, names, room_revision = known_room_names()
    mid = L.cookie_uid()
    now = time.time()
    event_revision, account, charts = events_cached(mid, chart_time=now)
    assets = L.account_snapshot(mid)
    pid = read_pid()
    retry = runtime.read_status(HERE)
    notice = runtime.status_message(retry)
    disabled = os.path.isfile(DISABLED_FILE)
    if disabled and retry.get("kind") != runtime.LOGIN_REQUIRED:
        notice = "已停止（手动暂停）"
    collector_running = bool(not notice and pid and pid_alive(pid))
    w = assets.get("wealth_info") or {}
    selection = collection_settings()
    manual_rooms = set(selection.get("manual_rooms") or [])
    room_rows = [
        {"roomid": r["roomid"], "uname": r.get("uname") or "",
         "selected": r["roomid"] in manual_rooms,
         "live": r.get("live_status") == 1, "online": r.get("online") or 0}
        for r in rooms
    ]
    room_rows.sort(key=lambda r: (
        0 if r["live"] else 1,
        -int(r.get("online") or 0),
        str(r.get("uname") or ""),
    ))
    return {
        "uid": mid,
        "collector": {
            "running": collector_running,
            "pid": pid,
            "notice": notice,
            "log_tail": tail(os.path.join(HERE, "collector.log"), 6),
        },
        "assets": {
            "coin": assets.get("billCoin", "-"), "level": assets.get("user_level", "-"),
            "wealth": w.get("level", "-"), "wealth_total": w.get("level_total_score", "-"),
            "intimacy": assets.get("user_intimacy", "-"),
        },
        "counts": account["counts"],
        "spend": account["spend"],
        "collection": {
            "mode": selection.get("collection_mode", "auto"),
            "manual_rooms": sorted(manual_rooms),
        },
        "src": account["src"],
        **charts,
        "by_room": [(names.get(r) or str(r), c) for r, c in account["by_room"]],
        "rooms": room_rows,
        "events_version": "%d:%d" % (event_revision, room_revision),
        "updated": datetime.now(TZ).strftime("%H:%M:%S"),
    }


def refresh_live_status():
    """后台线程：每 5 分钟刷新各直播间开播状态。"""
    while True:
        try:
            rooms = load_rooms()
            uids = [r["uid"] for r in rooms if r.get("uid")]
            if uids:
                st = L.resolve_rooms(uids, L.cookie())
                for r in rooms:
                    v = st.get(r.get("uid"))
                    if v:
                        r["live_status"] = v.get("live_status")
                        r["online"] = v.get("online") or 0
                        r["title"] = v.get("title") or r.get("title")
                save_rooms(rooms)
        except Exception:
            pass
        time.sleep(300)




PAGE_STYLE = """
:root{--bg:#0e1119;--card:#171c28;--line:#29304a;--fg:#e9eefb;--dim:#8b9ac0;
--pink:#fb7299;--blue:#00aeec;--ok:#3ddc97;--warn:#ffb454}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 "Segoe UI","Microsoft YaHei",system-ui,sans-serif}
header{position:sticky;top:0;z-index:9;background:linear-gradient(180deg,#151a26,#12161f);
border-bottom:1px solid var(--line);padding:14px 22px;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
h1{font-size:17px;margin:0;font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;margin-right:7px}
.on{background:var(--ok);box-shadow:0 0 8px var(--ok)}
.off{background:#5a6480}
button{background:#243050;color:var(--fg);border:1px solid var(--line);border-radius:8px;
padding:7px 13px;cursor:pointer;font-size:13px}
button:hover{background:#2e3d64}
button.primary{background:linear-gradient(90deg,var(--blue),var(--pink));border:0;color:#fff}
button:disabled{opacity:.45;cursor:default}
.chip{background:#11161e;border:1px solid var(--line);border-radius:999px;padding:4px 13px;
font-size:12px;color:var(--dim);cursor:pointer}
.chip.on{background:linear-gradient(90deg,var(--blue),var(--pink));color:#fff;border-color:transparent}
main{padding:20px 22px 60px;width:100%;max-width:none}
h2{font-size:14px;color:var(--dim);text-transform:none;margin:26px 0 10px;font-weight:600;letter-spacing:.4px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.card .k{color:var(--dim);font-size:12px}
.card .v{font-size:21px;font-weight:600;margin-top:3px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--dim);font-weight:500}
.wrap{max-height:420px;overflow:auto;border:1px solid var(--line);border-radius:10px}
.pager{display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-top:10px;flex-wrap:wrap}
.pager input{width:72px;background:#11161e;color:var(--fg);border:1px solid var(--line);
border-radius:8px;padding:6px 8px}
.bars{display:flex;align-items:flex-end;gap:3px;height:90px}
.bars div{flex:1;background:linear-gradient(180deg,var(--pink),var(--blue));border-radius:3px 3px 0 0;min-height:2px}
.row{display:grid;grid-template-columns:190px 1fr 54px;gap:10px;align-items:center;margin:5px 0}
.label{color:var(--dim);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.track{height:9px;background:#0d1119;border-radius:5px;overflow:hidden}
.fill{height:100%;background:linear-gradient(90deg,var(--blue),var(--pink))}
.num{text-align:right;font-size:12px;font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;border:1px solid var(--line);color:var(--dim)}
.live{color:#fff;background:var(--pink);border:0}
.muted{color:var(--dim);font-size:12px}
pre{margin:0;font-size:11.5px;color:var(--dim);white-space:pre-wrap;max-height:110px;overflow:auto}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
#dashboardMeta,#recentFilter,#collectionMode{margin-bottom:10px}
.chart-caption{margin-top:6px}
.room-add{margin-bottom:12px}
.warning{color:var(--warn)}
input[type=text]{background:#0d1119;border:1px solid var(--line);color:var(--fg);border-radius:8px;padding:7px 11px;width:150px}
#toast{position:fixed;top:66px;right:22px;z-index:99;padding:10px 16px;border-radius:10px;
background:linear-gradient(90deg,var(--blue),var(--pink));color:#fff;font-size:13px;
opacity:0;transform:translateY(-10px);transition:all .25s ease;pointer-events:none;
box-shadow:0 8px 22px rgba(0,0,0,.4)}
#toast.err{background:linear-gradient(90deg,#e74c3c,#c0392b)}
#toast.show{opacity:1;transform:translateY(0)}
"""

PAGE = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DD轨迹 · 互动记录</title>
<link rel="stylesheet" href="/console.css">
<script src="/console.js" defer></script>
</head><body>
<div id="toast"></div>
<header>
  <h1>DD轨迹 · 互动记录</h1>
  <span id="status" class="muted"><span class="dot off"></span>加载中…</span>
</header>
<main id="dashboard" hidden>
  <div class="muted" id="dashboardMeta">数据每 3 秒自动刷新 · 最后更新 <span id="updated">-</span></div>
  <div class="cards" id="cards"></div>
  <h2>消费统计</h2>
  <div class="cards" id="spendcards"></div>
  <h2>我的直播行为</h2>
  <div class="cards" id="mycards"></div>
  <h2>今日事件分布（按小时）</h2>
  <div class="panel"><div class="bars" id="hourly"></div>
    <div class="muted chart-caption">0 时 → 23 时</div></div>
  <h2>我参与最多的直播间</h2>
  <div class="panel" id="byroom"></div>
  <h2>我的记录 <span class="muted" id="recentCount"></span></h2>
  <div class="panel">
    <div class="toolbar" id="recentFilter">
      <button class="chip on" data-kind="all">全部</button>
      <button class="chip" data-kind="danmu">弹幕</button>
      <button class="chip" data-kind="gift">礼物</button>
      <button class="chip" data-kind="sc">醒目留言</button>
      <button class="chip" data-kind="guard">上舰</button>
      <button class="chip" data-kind="enter">进入</button>
      <button class="chip" data-kind="manual">手动补录</button>
    </div>
    <div class="wrap"><table id="recent"></table></div>
    <div class="pager">
      <button id="recentPrev">上一页</button>
      <span class="muted" id="recentPageInfo">第 1 / 1 页</span>
      <input id="recentJump" type="number" min="1" value="1" aria-label="跳转页码">
      <button id="recentGo">跳转</button>
      <button id="recentNext">下一页</button>
    </div>
  </div>
  <h2>数据来源对照（查漏记）</h2>
  <div class="panel" id="src"></div>
  <h2>直播间管理</h2>
  <div class="panel">
    <div class="toolbar" id="collectionMode">
      <span class="muted">采集模式</span>
      <button class="chip on" data-mode="auto">自动采集全部开播</button>
      <button class="chip" data-mode="manual">手动选择本次采集</button>
      <span class="muted" id="collectionModeHint"></span>
    </div>
    <div class="toolbar room-add">
      <input type="text" id="roomInput" placeholder="直播间号">
      <button id="btnAdd">添加</button>
      <button id="btnDiscover">从关注列表重新发现</button>
      <input type="search" id="roomSearch" placeholder="搜索主播名或房间号">
      <span class="muted" id="roomCount"></span>
    </div>
    <div class="wrap"><table id="rooms"></table></div>
    <div class="pager">
      <button id="roomPrev">上一页</button>
      <span class="muted" id="roomPageInfo">第 1 / 1 页</span>
      <input id="roomJump" type="number" min="1" value="1" aria-label="直播间跳转页码">
      <button id="roomGo">跳转</button>
      <button id="roomNext">下一页</button>
    </div>
  </div>
  <h2>运行日志</h2>
  <div class="panel"><pre id="log"></pre></div>
</main>
</body></html>"""

PAGE_SCRIPT = r"""
const $=s=>document.querySelector(s);
function readToken(){
  const token=new URLSearchParams(location.hash.slice(1)).get('token');
  if(location.hash||location.search)history.replaceState(null,'',location.pathname);
  const key='ddtracker-api-token';
  try{
    if(token)sessionStorage.setItem(key,token);
    return token||sessionStorage.getItem(key)||'';
  }catch(error){return token||'';}
}
const API_TOKEN=readToken();
let authExpired=false;
function showOpenFromClient(){
  $('#dashboard').hidden=true;
  $('#status').textContent='请从 DD轨迹 客户端重新打开互动记录。';
}
function element(tag,text=null,classes=''){
  const node=document.createElement(tag);
  if(text!==null)node.textContent=text;
  if(classes)node.className=classes;
  return node;
}
function row(...cells){
  const tr=element('tr');
  tr.append(...cells);
  return tr;
}
function renderTable(table,headings,rows,emptyText,numericColumn=-1){
  const head=element('thead'), body=element('tbody');
  head.append(row(...headings.map((text,i)=>element('th',text,i===numericColumn?'num':''))));
  if(rows.length){
    body.append(...rows);
  }else{
    const cell=element('td',emptyText,'muted');
    cell.colSpan=headings.length;
    body.append(row(cell));
  }
  table.replaceChildren(head,body);
}
let recentKind='all', lastVersion=null, lastUid=null, recentPage=1, recentPages=1;
const RECENT_PAGE_SIZE=100;
let recentRequest=0;
let latestRooms=[], roomSearchText='', roomPage=1, roomPages=1, roomMode='auto';
const ROOM_PAGE_SIZE=100;
async function loadRecent(){
  const request=++recentRequest;
  const offset=(recentPage-1)*RECENT_PAGE_SIZE;
  const d=await api('/api/events?kind='+encodeURIComponent(recentKind)+
    '&limit='+RECENT_PAGE_SIZE+'&offset='+offset);
  if(request!==recentRequest)return;
  recentPage=d.page; recentPages=d.pages;
  const label={danmu:'弹幕',gift:'礼物',sc:'醒目留言',guard:'上舰',enter:'进入',manual:'手动补录'}[recentKind]||'全部';
  $('#recentCount').textContent=`${label} · 共 ${d.total} 条 · 每页 ${d.limit} 条`;
  $('#recentPageInfo').textContent=`第 ${d.page} / ${d.pages} 页`;
  $('#recentPrev').disabled=!d.has_prev;
  $('#recentNext').disabled=!d.has_next;
  $('#recentJump').value=d.page;
  $('#recentJump').max=d.pages;
  const rows=d.items.map(e=>row(
    element('td',e.time), element('td',e.room), element('td',e.kind),
    element('td',(e.text||'—')+(e.extra?' '+e.extra:'')),
    element('td',e.amount>0?'¥'+Number(e.amount).toFixed(2):'—','num'),
    element('td',e.src==='manual'?'手动':e.src==='backfill'?'回补':e.src==='danmakus'?'导入':'实时','muted')
  ));
  renderTable($('#recent'),['时间','直播间','类型','内容','金额','来源'],rows,'该分类暂无记录',4);
}
function gotoRecentPage(page){
  const target=Math.max(1,Math.min(recentPages,Number(page)||1));
  if(target===recentPage)return;
  recentPage=target; loadRecent();
}
document.querySelectorAll('#recentFilter .chip').forEach(b=>{
  b.onclick=()=>{document.querySelectorAll('#recentFilter .chip').forEach(x=>x.classList.remove('on'));
    b.classList.add('on'); recentKind=b.dataset.kind; recentPage=1; loadRecent();};
});
$('#recentPrev').onclick=()=>gotoRecentPage(recentPage-1);
$('#recentNext').onclick=()=>gotoRecentPage(recentPage+1);
$('#recentGo').onclick=()=>gotoRecentPage($('#recentJump').value);
$('#recentJump').addEventListener('keydown',e=>{
  if(e.key==='Enter')gotoRecentPage($('#recentJump').value);
});
async function api(path,opt={}){
  const headers=new Headers(opt.headers||{});
  headers.set('X-DD-Token',API_TOKEN);
  const r=await fetch(path,{...opt,headers,credentials:'omit'});
  if(r.status===403){
    authExpired=true;
    showOpenFromClient();
  }
  if(!r.ok)throw new Error('HTTP '+r.status);
  return r.json();
}
function cards(el,items){
  el.replaceChildren(...items.map(([name,value])=>{
    const card=element('div',null,'card');
    card.append(element('div',name,'k'),element('div',value,'v'));
    return card;
  }));
}
function bars(el,arr){
  const maximum=Math.max(1,...arr);
  el.replaceChildren(...arr.map((count,hour)=>{
    const bar=element('div');
    bar.style.height=`${Math.round(count/maximum*100)}%`;
    bar.title=`${hour}时 · ${count} 条`;
    return bar;
  }));
}
function bars2(el,arr){
  const total=arr.reduce((sum,[,count])=>sum+count,0)||1;
  const rows=arr.map(([name,count])=>{
    const line=element('div',null,'row');
    const track=element('div',null,'track'), fill=element('div',null,'fill');
    fill.style.width=`${count/total*100}%`;
    track.append(fill);
    line.append(element('div',name,'label'),track,element('div',count,'num'));
    return line;
  });
  el.replaceChildren(...(rows.length?rows:[element('div','暂无数据','muted')]));
}
function renderRooms(){
  const q=roomSearchText.trim().toLowerCase();
  const list=latestRooms.filter(x=>!q||String(x.uname||'').toLowerCase().includes(q)||String(x.roomid).includes(q));
  roomPages=Math.max(1,Math.ceil(list.length/ROOM_PAGE_SIZE));
  roomPage=Math.max(1,Math.min(roomPage,roomPages));
  const pageRows=list.slice((roomPage-1)*ROOM_PAGE_SIZE,roomPage*ROOM_PAGE_SIZE);
  const automatic=roomMode==='auto';
  const rows=pageRows.map(room=>{
    const status=element('td');
    status.append(element('span',room.live?'直播中':'未开播',room.live?'pill live':'pill'));
    const action=element('td');
    const button=element('button',automatic?'自动':room.selected?'已选择':'选择',
      !automatic&&room.selected?'chip on':'chip');
    button.disabled=automatic;
    button.addEventListener('click',()=>post('/api/rooms/select',{roomid:room.roomid}));
    action.append(button);
    return row(status,element('td',room.uname),element('td',room.roomid),element('td',room.online),action);
  });
  renderTable($('#rooms'),['状态','主播','直播间号','人气','采集'],rows,'没有匹配的直播间');
  $('#roomCount').textContent=`共 ${latestRooms.length} 个，开播 ${latestRooms.filter(x=>x.live).length} 个，匹配 ${list.length} 个`;
  $('#roomPageInfo').textContent=`第 ${roomPage} / ${roomPages} 页`;
  $('#roomPrev').disabled=roomPage<=1; $('#roomNext').disabled=roomPage>=roomPages;
  $('#roomJump').value=roomPage; $('#roomJump').max=roomPages;
  document.querySelectorAll('#collectionMode .chip').forEach(b=>b.classList.toggle('on',b.dataset.mode===roomMode));
  $('#collectionModeHint').textContent=roomMode==='auto'?
    '自动连接全部开播房间' : `已选择 ${latestRooms.filter(x=>x.selected).length} 个房间`;
}
function goRoomPage(page){roomPage=Math.max(1,Math.min(roomPages,Number(page)||1));renderRooms();}
async function renderState(){
  const s=await api('/api/state');
  if(document.hidden||authExpired)return;
  $('#dashboard').hidden=false;
  $('#status').replaceChildren(element('span',null,s.collector.running?'dot on':'dot off'),
    s.collector.notice||(s.collector.running?`采集运行中 · PID ${s.collector.pid}`:'采集未运行'));
  $('#updated').textContent=s.updated;
  cards($('#cards'),[
    ['B币',s.assets.coin],
    ['直播等级','LV'+s.assets.level],['财富等级','LV'+s.assets.wealth],
    ['财富累计分',s.assets.wealth_total],['亲密度',s.assets.intimacy],
    ['采集模式',s.collection?.mode==='manual'?'手动选择':'自动全部'],
    ['已选择房间',(s.collection?.manual_rooms||[]).length],['已采集事件',s.counts.all_events]]);
  const y=n=>'¥'+Number(n||0).toFixed(2);
  cards($('#spendcards'),[
    ['总支出',y(s.spend.total)],['礼物支出',y(s.spend.gift)],['上舰支出',y(s.spend.guard)],
    ['SC 支出',y(s.spend.sc)],['免费礼物',s.spend.free_gift_count]]);
  cards($('#mycards'),[
    ['我的弹幕',s.counts.danmu],['我的礼物',s.counts.gift],['我的上舰',s.counts.guard],
    ['醒目留言',s.counts.sc],['进入直播间',s.counts.enter]]);
  bars($('#hourly'),s.hourly);
  bars2($('#byroom'),s.by_room);
  $('#src').replaceChildren('实时流弹幕 ',element('b',s.src.live),' ｜ 回补弹幕 ',element('b',s.src.backfill),
    ' ｜ 两路重叠 ',element('b',s.src.both),' ｜ 仅回补有（实时流可能漏记） ',element('b',s.src.backfill_only,'warning'),
    ' ｜ 仅实时流有 ',element('b',s.src.live_only));
  if(lastUid!==s.uid){lastUid=s.uid; recentPage=1; lastVersion=null;}
  if(lastVersion!==s.events_version){
    lastVersion=s.events_version;
    loadRecent().catch(error=>{
      if(lastUid===s.uid&&lastVersion===s.events_version)lastVersion=null;
      console.error(error);
    });
  }
  roomMode=s.collection?.mode||'auto';
  latestRooms=s.rooms;
  renderRooms();
  $('#log').textContent=s.collector.log_tail.join('\n');
}
let stateRequest=null, refreshTimer=null;
function refresh(){
  if(document.hidden||authExpired||!API_TOKEN)return Promise.resolve();
  if(!stateRequest)stateRequest=renderState().finally(()=>{stateRequest=null;});
  return stateRequest;
}
function pollState(){
  clearTimeout(refreshTimer);
  if(document.hidden||authExpired||!API_TOKEN)return;
  refresh().catch(error=>console.error(error)).finally(()=>{
    clearTimeout(refreshTimer);
    if(!document.hidden&&!authExpired)refreshTimer=setTimeout(pollState,3000);
  });
}
let toastTimer=null;
function toast(msg,ok){const el=$('#toast');el.textContent=msg;
  el.className=(ok===false?'err ':'')+'show';
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>{el.className=(ok===false?'err':'')+' ';},2800);}
async function post(p,b){
  try{
    const r=await api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});
    toast(r.msg||'完成', r.ok!==false);
    if(stateRequest)await stateRequest.catch(()=>{});
    await refresh();
    return r;
  }catch(e){ toast('请求失败：'+e.message,false); }
}
$('#btnAdd').onclick=()=>{const v=$('#roomInput').value.trim();if(v)post('/api/rooms/add',{roomid:v});};
$('#btnDiscover').onclick=()=>post('/api/discover');
document.querySelectorAll('#collectionMode .chip').forEach(b=>{
  b.onclick=()=>post('/api/rooms/mode',{mode:b.dataset.mode});
});
$('#roomSearch').addEventListener('input',e=>{roomSearchText=e.target.value;roomPage=1;renderRooms();});
$('#roomPrev').onclick=()=>goRoomPage(roomPage-1);
$('#roomNext').onclick=()=>goRoomPage(roomPage+1);
$('#roomGo').onclick=()=>goRoomPage($('#roomJump').value);
$('#roomJump').addEventListener('keydown',e=>{if(e.key==='Enter')goRoomPage($('#roomJump').value);});
document.addEventListener('visibilitychange',pollState);
window.addEventListener('hashchange',()=>{
  if(new URLSearchParams(location.hash.slice(1)).has('token'))location.reload();
});
if(API_TOKEN)pollState();
else showOpenFromClient();
"""


CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        supplied = self.headers.get("X-DD-Token", "")
        return bool(_api_token and supplied.isascii() and
                    hmac.compare_digest(supplied, _api_token))

    def do_GET(self):
        target = urlparse(self.path)
        path = target.path
        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/console.js":
            return self._send(200, PAGE_SCRIPT, "text/javascript; charset=utf-8")
        if path == "/console.css":
            return self._send(200, PAGE_STYLE, "text/css; charset=utf-8")
        if not self._authorized():
            return self._send(403, json.dumps({"error": "forbidden"}))
        if path == "/api/state":
            return self._send(200, json.dumps(build_state(), ensure_ascii=False))
        if path == "/api/manual":
            return self._send(200, json.dumps(
                L.manual_schema(), ensure_ascii=False))
        if path == "/api/events":
            q = parse_qs(target.query)
            kind = (q.get("kind") or ["all"])[0]
            try:
                limit = max(1, min(2000, int((q.get("limit") or ["100"])[0])))
            except ValueError:
                limit = 100
            try:
                offset = max(0, int((q.get("offset") or ["0"])[0]))
            except ValueError:
                offset = 0
            return self._send(200, json.dumps(
                events_payload(kind, limit, offset), ensure_ascii=False))
        return self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if not self._authorized():
            return self._send(403, json.dumps({"error": "forbidden"}))
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            payload = {}
        result = {"ok": True}
        try:
            if path == "/api/manual":
                confirmed = payload.get("confirm_duplicate") in (
                    True, 1, "1", "true", "yes")
                event = L.append_manual_event(
                    payload, confirm_duplicate=confirmed)
                result.update(event=event, msg="手动补录已保存")
            elif path == "/api/collector":
                result["msg"] = collector_start() if payload.get("action") == "start" else collector_stop()
            elif path == "/api/assets":
                L.cmd_snapshot()
                result["msg"] = "资产已刷新"
            elif path == "/api/report":
                L.cmd_report()
                result["msg"] = "报告已生成"
            elif path == "/api/rooms/mode":
                mode = str(payload.get("mode") or "")
                settings = write_collection_settings({"collection_mode": mode})
                if (mode == "manual"
                        and not settings.get("manual_rooms")):
                    current = read_pid()
                    if current and pid_alive(current):
                        collector_stop()
                    result["msg"] = "已切换手动模式，请选择本次采集直播间"
                else:
                    start_msg = restart_or_start_collection()
                    result["msg"] = ("已切换自动采集全部开播房间；%s"
                                     if mode == "auto" else "已切换手动采集；%s") % start_msg
            elif path == "/api/rooms/select":
                settings = collection_settings()
                if settings.get("collection_mode") != "manual":
                    raise ValueError("自动采集模式下不能选择单个直播间")
                roomid = int(payload.get("roomid"))
                roomids = set(settings.get("manual_rooms") or [])
                if roomid in roomids:
                    roomids.remove(roomid)
                else:
                    if not any(r.get("roomid") == roomid for r in load_rooms()):
                        raise ValueError("直播间不存在")
                    roomids.add(roomid)
                settings = write_collection_settings(
                    {"manual_rooms": sorted(roomids)})
                if settings.get("manual_rooms"):
                    start_msg = restart_or_start_collection()
                    result["msg"] = "已更新手动采集房间；%s" % start_msg
                else:
                    current = read_pid()
                    if current and pid_alive(current):
                        collector_stop()
                    result["msg"] = "尚未选择采集房间，采集器已暂停"
            elif path == "/api/rooms/add":
                result["msg"] = "已添加"
                L.cmd_add(int(payload.get("roomid")))
            elif path == "/api/discover":
                def discover_and_reload():
                    L.cmd_discover()
                    restart_collection_if_running()
                threading.Thread(target=discover_and_reload, daemon=True).start()
                result["msg"] = "正在后台发现，稍后刷新"
            else:
                return self._send(404, json.dumps({"error": "not found"}))
        except L.PossibleDuplicateError as exc:
            return self._send(409, json.dumps({
                "ok": False,
                "code": "possible_duplicate",
                "msg": str(exc),
                "candidates": exc.candidates,
            }, ensure_ascii=False))
        except Exception as exc:
            result = {"ok": False, "msg": str(exc)}
        return self._send(200, json.dumps(result, ensure_ascii=False))


def main():
    if not acquire_console_lock():
        for _ in range(40):
            if console_port_open():
                break
            time.sleep(0.25)
        existing_token = read_api_token()
        print("控制台已经在运行：%s" % public_url())
        if "--no-browser" not in sys.argv and console_port_open() and existing_token:
            webbrowser.open(local_url(existing_token))
        return
    if not _HAD_STDOUT and sys.stdout is None:
        try:
            rotate_log(CONSOLE_LOG)
            sys.stdout = open(CONSOLE_LOG, "a", encoding="utf-8", buffering=1)
            sys.stderr = sys.stdout
        except OSError:
            pass
    create_api_token()
    url = local_url()
    threading.Thread(target=refresh_live_status, daemon=True).start()
    # 采集器的生命周期由 bili_watchdog.py 独立守护；这里只是兜底，且尊重「停止采集」标记
    if not os.path.isfile(DISABLED_FILE) and not read_pid():
        collector_start(explicit=False)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        srv.daemon_threads = True
    except OSError as exc:
        print("控制台端口 %d 启动失败：%s" % (PORT, exc))
        if console_port_open():
            print("已有控制台在监听，本次进程退出。")
            existing_token = read_api_token()
            if "--no-browser" not in sys.argv and existing_token:
                webbrowser.open(local_url(existing_token))
            return
        raise
    write_ready()
    threading.Thread(target=ready_heartbeat, daemon=True).start()
    print("控制台已启动：%s（访问令牌见 console.token）" % public_url())
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.server_close()
        except Exception:
            pass
        try:
            with open(READY_FILE, "r", encoding="utf-8") as fh:
                ready_pid = int(fh.read().split()[0])
            if ready_pid == os.getpid():
                os.remove(READY_FILE)
        except Exception:
            pass
        try:
            os.remove(TOKEN_FILE)
        except OSError:
            pass


if __name__ == "__main__":
    main()
