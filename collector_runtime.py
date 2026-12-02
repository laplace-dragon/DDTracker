"""Runtime messages shared by the watchdog and the two user interfaces."""

import json
import os
import time
from pathlib import Path


EXIT_LOGIN_REQUIRED = 4
LOGIN_REQUIRED = "login_required"
BACKOFF = "backoff"
LOGIN_MESSAGE = "登录已失效，请重新扫码"


def file_stamp(path):
    try:
        info = os.stat(path)
        return [info.st_mtime_ns, info.st_size]
    except OSError:
        return [None, None]


def cookie_stamp(directory):
    return file_stamp(Path(directory) / "cookie.txt")


def start_stamp(directory):
    return file_stamp(Path(directory) / "collector.start")


def request_start(directory):
    (Path(directory) / "collector.start").touch()


def read_status(directory):
    try:
        with (Path(directory) / "collector.retry.json").open(encoding="utf-8") as handle:
            status = json.load(handle)
        if not isinstance(status, dict):
            return {}
        kind = status.get("kind")
        if kind == LOGIN_REQUIRED and status.get("cookie") == cookie_stamp(directory):
            return status
        if (kind == BACKOFF and isinstance(status.get("retry_at"), int)
                and 0 <= status["retry_at"] < 4_102_444_800
                and isinstance(status.get("fail_streak"), int) and status["fail_streak"] >= 0
                and isinstance(status.get("reason"), str)):
            return status
    except (OSError, ValueError):
        pass
    return {}


def write_status(directory, status):
    path = Path(directory) / "collector.retry.json"
    pending = path.with_suffix(".tmp")
    try:
        pending.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        pending.replace(path)
        return True
    except OSError:
        return False


def status_message(status):
    if status.get("kind") == LOGIN_REQUIRED:
        return LOGIN_MESSAGE
    if status.get("kind") == BACKOFF:
        retry_time = time.strftime("%H:%M:%S", time.localtime(status["retry_at"]))
        return "采集失败（%s），%s 重试" % (status["reason"], retry_time)
    return ""
