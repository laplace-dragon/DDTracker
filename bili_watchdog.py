#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集器守护进程。

独立于控制台界面运行：负责启动采集器，并在它崩溃/退出后自动拉起。
心跳文件 collector.alive 由采集器每 30 秒刷新；本进程据此判断存活。
存在 collector.disabled 标记文件时暂停守护（对应界面上的「停止采集」）。
"""

import ctypes
import json
import os
import subprocess
import sys
import time

import psutil

import collector_runtime as runtime
from runtime_log import rotate_log

HERE = (os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__)))
ALIVE = os.path.join(HERE, "collector.alive")
DISABLED = os.path.join(HERE, "collector.disabled")
PID_FILE = os.path.join(HERE, "collector.pid")
WATCHDOG_PID = os.path.join(HERE, "watchdog.pid")
WATCHDOG_ALIVE = os.path.join(HERE, "watchdog.alive")
WATCH_LOG = os.path.join(HERE, "watchdog.log")
ARGS_FILE = os.path.join(HERE, "collector.args.json")
PYTHONW = (sys.executable if getattr(sys, "frozen", False)
           else os.path.join(os.path.dirname(sys.executable), "pythonw.exe"))
if not os.path.exists(PYTHONW):
    PYTHONW = sys.executable
CREATE_NO_WINDOW = 0x08000000
ARGS = ["collect", "--follow", "--interval", "60", "--cap", "0",
        "--rotate-mb", "64", "--keep", "0"]
WATCHDOG_MUTEX = "Local\\BiliLiveWatch.Watchdog.v1"
RETRY_DELAYS = (5, 15, 30, 60, 120, 240, 300)
_watchdog_mutex_handle = None


def acquire_watchdog_lock():
    """同一时刻只保留一个守护进程，避免它重复拉起采集器。"""
    global _watchdog_mutex_handle
    if _watchdog_mutex_handle:
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, WATCHDOG_MUTEX)
        if not handle:
            return False
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(handle)
            return False
        _watchdog_mutex_handle = handle
        return True
    except Exception:
        return True


def load_args():
    try:
        with open(ARGS_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, list) and saved and saved[0] == "collect":
            return [str(x) for x in saved]
    except Exception:
        pass
    return list(ARGS)


def log(msg):
    rotate_log(WATCH_LOG)
    try:
        with open(WATCH_LOG, "a", encoding="utf-8", buffering=1) as fh:
            fh.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def alive():
    try:
        updated = os.path.getmtime(ALIVE)
        if time.time() - updated >= 120:
            return False
        with open(ALIVE, encoding="utf-8") as handle:
            pid = int(handle.read().split()[0])
        process = psutil.Process(pid)
        return process.create_time() <= updated and process.is_running()
    except (OSError, ValueError, IndexError, psutil.Error):
        return False


def heartbeat():
    try:
        with open(WATCHDOG_ALIVE, "w", encoding="utf-8") as fh:
            fh.write("%d %d\n" % (os.getpid(), int(time.time())))
        with open(WATCHDOG_PID, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        pass


def start():
    argv = load_args()
    if getattr(sys, "frozen", False):
        cmd = [sys.executable] + argv
    else:
        cmd = [PYTHONW, os.path.join(HERE, "bili_live.py")] + argv
    proc = subprocess.Popen(cmd, cwd=HERE, creationflags=CREATE_NO_WINDOW,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=dict(os.environ, DDTRACKER_COLLECTOR_LOG="1"))
    try:
        with open(PID_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(proc.pid))
    except OSError:
        pass
    log("已启动采集器（PID %d）" % proc.pid)
    return proc


class CollectorSupervisor:
    def __init__(self):
        self.proc = None
        self.started_at = 0
        self.cookie_at_start = None
        self.request = runtime.start_stamp(HERE)
        self.status = runtime.read_status(HERE)
        self.login_cookie = self.status.get("cookie") if self.status.get("kind") == runtime.LOGIN_REQUIRED else None
        self.fail_streak = 0
        self.retry_at = 0
        self.status_pending = False
        if self.status.get("kind") == runtime.BACKOFF:
            if self.status.get("request") == self.request:
                self.fail_streak = self.status["fail_streak"]
                remaining = min(RETRY_DELAYS[-1], self.status["retry_at"] - time.time())
                self.retry_at = time.monotonic() + max(0, remaining)
            else:
                self.publish({})

    def publish(self, status):
        self.status = status
        self.status_pending = not runtime.write_status(HERE, status)

    def reset_retry(self):
        self.fail_streak = 0
        self.retry_at = 0
        if self.status.get("kind") == runtime.BACKOFF:
            self.publish({})

    def schedule_retry(self, now, reason, duration=None, code=None):
        if duration is None or (duration < 30 and code != 0):
            self.fail_streak += 1
        elif duration >= 60 or code == 0:
            self.fail_streak = 0
        index = min(len(RETRY_DELAYS) - 1, max(0, self.fail_streak - 1))
        delay = RETRY_DELAYS[index]
        self.retry_at = now + delay
        retry_at = int(time.time()) + delay
        runtime_text = "，运行 %.1f 秒" % duration if duration is not None else ""
        log("%s%s，连续快速失败 %d 次，%d 秒后重试（%s）" % (
            reason, runtime_text, self.fail_streak, delay,
            time.strftime("%H:%M:%S", time.localtime(retry_at))))
        self.publish({"kind": runtime.BACKOFF, "reason": reason, "code": code,
                      "fail_streak": self.fail_streak, "retry_at": retry_at,
                      "request": self.request})

    def step(self, now):
        if self.status_pending:
            self.publish(self.status)
        request = runtime.start_stamp(HERE)
        manual_start = request != self.request
        self.request = request
        cookie = runtime.cookie_stamp(HERE)
        if self.login_cookie is not None and cookie != self.login_cookie:
            self.login_cookie = None
            self.publish({})
            self.reset_retry()
            log("检测到新登录凭证，解除登录暂停")

        code = self.proc.poll() if self.proc is not None else None
        if os.path.isfile(DISABLED):
            if self.proc is not None and code is None:
                self.proc.kill()
                log("收到停止标记，已结束采集器")
            self.proc = None
            self.reset_retry()
            return
        if self.login_cookie is not None:
            return

        if manual_start:
            self.reset_retry()
        if self.proc is not None:
            duration = now - self.started_at
            if code is None:
                if duration >= 60:
                    self.fail_streak = 0
                return
            self.proc = None
            if code == runtime.EXIT_LOGIN_REQUIRED:
                if cookie == self.cookie_at_start:
                    self.login_cookie = cookie
                    self.reset_retry()
                    self.publish({"kind": runtime.LOGIN_REQUIRED, "cookie": cookie})
                    log("采集器退出（code=%d），%s，已暂停自动重拉" % (code, runtime.LOGIN_MESSAGE))
                    return
                self.reset_retry()  # 检查期间已更新凭证，直接用新凭证尝试。
            elif not manual_start:
                reason = "采集器退出（code=%d）" % code
                if code == 3:
                    reason += "（健康自检）"
                self.schedule_retry(now, reason, duration, code)
                return

        if now < self.retry_at or alive():
            return
        try:
            self.started_at = time.monotonic()
            self.cookie_at_start = cookie
            self.proc = start()
        except OSError as exc:
            log("无法启动采集器：%s" % exc)
            self.schedule_retry(now, "采集器启动失败")
        else:
            self.retry_at = 0
            if self.status:
                self.publish({})


def main():
    if not acquire_watchdog_lock():
        return
    heartbeat()
    log("守护进程启动（PID %d）" % os.getpid())
    supervisor = CollectorSupervisor()
    try:
        while True:
            heartbeat()
            try:
                supervisor.step(time.monotonic())
            except Exception as exc:
                log("异常：%s" % exc)
            if supervisor.proc is not None:
                try:
                    supervisor.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            else:
                remaining = supervisor.retry_at - time.monotonic()
                time.sleep(min(5, remaining) if remaining > 0 else 5)
    finally:
        try:
            with open(WATCHDOG_ALIVE, "r", encoding="utf-8") as fh:
                alive_pid = int(fh.read().split()[0])
            if alive_pid == os.getpid():
                os.remove(WATCHDOG_ALIVE)
        except Exception:
            pass


if __name__ == "__main__":
    main()
