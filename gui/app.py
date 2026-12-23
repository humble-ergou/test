#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""12306 抢票台：本地可视化服务（电脑 / 手机浏览器共用）。"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from collections import deque
from datetime import date as Date
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import grab_12306 as core  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

CONFIG_PATH = ROOT / "config.json"
GUI_DIR = Path(__file__).resolve().parent
STATIC_DIR = GUI_DIR / "static"
TZ = core.TZ
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HOST_NAME = socket.gethostname()


class AppError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class BusyError(AppError):
    def __init__(self):
        super().__init__("当前有任务正在运行，请等待完成或先停止它。", 409)


def now_local() -> datetime:
    return datetime.now(TZ)


def iso_now() -> str:
    return now_local().isoformat(timespec="seconds")


def split_passengers(value: Any) -> list[str]:
    if isinstance(value, list):
        raw = [str(item) for item in value]
    elif value is None:
        raw = []
    else:
        raw = re.split(r"[,，;；\n]+", str(value))
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        name = item.strip()
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result[:20]


def apply_settings_file(payload: dict[str, Any]) -> dict[str, Any]:
    """把界面设置写回 config.json；不修改其他高级字段。"""
    cfg = core.load_config(CONFIG_PATH)
    today = now_local().date()
    travel_date = payload.get("travel_date") or cfg.get("travel_date")
    try:
        parsed = Date.fromisoformat(str(travel_date))
    except Exception:
        raise AppError("乘车日期格式应为 YYYY-MM-DD。")
    if parsed < today:
        raise AppError(
            f"乘车日期 {parsed.isoformat()} 已经过去（今天是 {today.isoformat()}）。"
        )

    cfg["travel_date"] = parsed.isoformat()
    if "passengers" in payload:
        cfg["passengers"] = split_passengers(payload.get("passengers"))
    if "auto_submit_order" in payload:
        cfg["auto_submit_order"] = bool(payload.get("auto_submit_order"))
    cfg["auto_select_passengers"] = True

    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    return cfg


def compute_sale_info(
    cfg: dict[str, Any],
    sale_times: dict[str, str],
    clock_offset: float,
) -> dict[str, Any]:
    try:
        travel = Date.fromisoformat(str(cfg["travel_date"]))
        clocks = []
        for value in (sale_times or cfg.get("sale_times") or {"长春": "12:00"}).values():
            try:
                hh, mm = str(value).split(":", 1)
                clocks.append((int(hh), int(mm)))
            except Exception:
                continue
        hh, mm = min(clocks) if clocks else (12, 0)
        sale_day = travel - timedelta(days=14)
        sale_dt = datetime(
            sale_day.year, sale_day.month, sale_day.day, hh, mm, 0, tzinfo=TZ
        )
        current = datetime.now(TZ) + timedelta(seconds=clock_offset)
        remaining = int((sale_dt - current).total_seconds())
        return {
            "sale_at": sale_dt.isoformat(timespec="seconds"),
            "sale_text": sale_dt.strftime("%Y-%m-%d %H:%M"),
            "sale_time": f"{hh:02d}:{mm:02d}",
            "on_sale": remaining <= 0,
            "remaining_seconds": max(0, remaining),
            "station_times": sale_times,
        }
    except Exception:
        return {
            "sale_at": None,
            "sale_text": "待计算",
            "sale_time": "",
            "on_sale": False,
            "remaining_seconds": 0,
            "station_times": sale_times,
        }


def find_lan_ips() -> list[str]:
    ips: list[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(1)
        sock.connect(("8.8.8.8", 80))
        ips.append(sock.getsockname()[0])
        sock.close()
    except Exception:
        pass
    try:
        for item in socket.getaddrinfo(HOST_NAME, None, socket.AF_INET):
            ip = item[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.append(ip)
    except Exception:
        pass
    result: list[str] = []
    for ip in ips:
        if ip not in result and not ip.startswith("127."):
            result.append(ip)
    return result


def find_edge() -> str | None:
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def open_app_window(url: str) -> None:
    edge = find_edge()
    try:
        if edge:
            subprocess.Popen(
                [edge, f"--app={url}", "--window-size=1180,940"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            webbrowser.open(url)
    except Exception:
        try:
            webbrowser.open(url)
        except Exception:
            pass


class AppState:
    def __init__(
        self,
        config_path: Path,
        sale_times: dict[str, str],
        clock_offset: float,
    ):
        self.config_path = config_path
        self.sale_times = sale_times
        self.clock_offset = clock_offset
        self.lock = threading.RLock()
        self.action: str | None = None
        self.last_action: str | None = None
        self.status = "idle"
        self.stage = "idle"
        self.message = "待命。先登录，再查询或开始抢票。"
        self.logged_in: bool | None = None
        self.logs: deque[dict[str, Any]] = deque(maxlen=1200)
        self.next_seq = 1
        self.process: subprocess.Popen[str] | None = None
        self.stop_requested = False
        self.query: dict[str, Any] | None = None
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.local_url = ""
        self.lan_urls: list[str] = []
        self._shutdown = False

    # ---------- state helpers ----------
    def set_urls(self, port: int, host: str) -> None:
        self.local_url = f"http://127.0.0.1:{port}/"
        if host in ("0.0.0.0", "::"):
            self.lan_urls = [f"http://{ip}:{port}/" for ip in find_lan_ips()]
        else:
            self.lan_urls = []

    def _infer_level(self, text: str) -> str:
        success_words = (
            "登录成功",
            "发现二等座真实余票",
            "已进入 12306 官方订单确认页",
            "登录态有效",
            "已勾选乘车人",
            "已在确认页选择二等座",
            "查询完成",
        )
        if re.search(r"\bERROR\b", text) or "Traceback" in text:
            return "error"
        if re.search(r"\bWARNING\b", text) or "警告" in text:
            return "warn"
        if any(word in text for word in success_words):
            return "success"
        if "失败" in text or "异常" in text:
            return "error"
        return "info"

    def append_log(self, text: str, level: str | None = None) -> None:
        text = (text or "").rstrip("\r\n")
        if not text:
            return
        now = now_local()
        match = re.match(r"^(\d{1,2}:\d{2}:\d{2})\s+(.*)$", text)
        if match:
            time_text = match.group(1)
        else:
            time_text = now.strftime("%H:%M:%S")
        level = level or self._infer_level(text)
        with self.lock:
            entry = {
                "seq": self.next_seq,
                "time": time_text,
                "level": level,
                "text": text,
            }
            self.next_seq += 1
            self.logs.append(entry)
            self._react_to_log(text)

    def _react_to_log(self, text: str) -> None:
        """根据子进程日志更新界面阶段。只做展示，不改变实际执行逻辑。"""
        if "当前未登录" in text:
            self.logged_in = False
            if self.action == "login":
                self.stage = "waiting_login"
                self.message = "等待在电脑 Edge 中扫码或输入账号密码登录"
        if "登录态有效" in text or "登录成功" in text:
            self.logged_in = True
        if "当前有任务" in text:
            return

        if self.action == "run":
            if "距离开售较远" in text:
                self.stage = "waiting_launch"
                self.message = "等待到点自动启动 Edge（默认开售前 5 分钟）"
            if "距离正式起售还有" in text:
                found = re.search(r"还有\s+(\d{2}:\d{2}:\d{2})", text)
                self.stage = "waiting_sale"
                self.message = (
                    f"已登录，等待开售，倒计时 {found.group(1)}"
                    if found
                    else "已登录，等待正式开售"
                )
            if "已登录，等待" in text:
                self.stage = "waiting_sale"
                if "倒计时" not in self.message:
                    self.message = "登录态有效，等待正式开售"
            if "12306 尚未开放" in text:
                self.stage = "waiting_sale"
                self.message = "12306 尚未开放该日期，继续等待放票"
            if "等待人工登录" in text or "已打开 12306 登录页" in text:
                self.stage = "waiting_login"
                self.message = "请在电脑 Edge 中完成登录，脚本会自动继续"
            if "正在打开 12306 登录页" in text:
                self.stage = "waiting_login"
                self.message = "正在打开登录页"
            if "余票状态变化" in text or "心跳：" in text or "没有符合" in text:
                if self.stage not in ("booking_opened", "found"):
                    self.stage = "polling"
                    self.message = "正在监控二等座余票"
            if "发现二等座真实余票" in text:
                self.stage = "found"
                self.message = "发现二等座余票，正在打开官方预订页"
            if "已进入 12306 官方订单确认页" in text:
                self.stage = "booking_opened"
                self.message = "已打开官方确认页，请在电脑 Edge 中提交订单并支付"

    def _clear_for_action(self, action: str, label: str) -> None:
        self.logs.clear()
        self.query = None
        self.action = action
        self.last_action = action
        self.status = "running"
        self.stage = "starting"
        self.message = label
        self.started_at = iso_now()
        self.finished_at = None
        self.stop_requested = False
        self.append_log(f"=== {label} ===", "system")

    def _read_process(self, process: subprocess.Popen[str]) -> None:
        try:
            if process.stdout is not None:
                for line in process.stdout:
                    self.append_log(line)
            return_code = process.wait()
        except Exception as exc:
            self.append_log(f"读取任务输出失败: {exc}", "error")
            return_code = -1
        with self.lock:
            if self.process is not process:
                return
            self.process = None
            self.finished_at = iso_now()
            action = self.action
            if self.stop_requested:
                self.stop_requested = False
                self.action = None
                self.status = "idle"
                self.stage = "idle"
                self.message = "当前任务已停止。"
                self.append_log("当前任务已停止。", "warn")
                return
            if action == "login":
                self.action = None
                if return_code == 0:
                    if self.logged_in is None:
                        self.logged_in = True
                    self.status = "done"
                    self.stage = "logged_in"
                    self.message = "登录成功，登录态已保存。可以查询余票或开始抢票。"
                else:
                    self.status = "error"
                    self.stage = "error"
                    self.message = "登录流程未完成，请查看日志后重试。"
            elif action == "run":
                self.action = None
                if self.stage == "booking_opened":
                    self.status = "done"
                    self.message = "确认页已打开；若已付款完成，可结束任务。"
                elif return_code == 0:
                    self.status = "done"
                    self.stage = "done"
                    self.message = "抢票任务已结束。"
                else:
                    self.status = "error"
                    self.stage = "error"
                    self.message = "抢票任务退出，请查看下方日志。"
            else:
                self.action = None
                self.status = "idle"

    def _launch_process(self, args: list[str], action: str, title: str) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        command = [sys.executable, str(ROOT / "grab_12306.py"), *args]
        try:
            process = subprocess.Popen(
                command,
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:
            self.action = None
            self.status = "error"
            self.stage = "error"
            self.message = f"启动任务失败：{exc}"
            self.append_log(self.message, "error")
            raise AppError(self.message, 500) from exc
        self.process = process
        threading.Thread(
            target=self._read_process, args=(process,), daemon=True
        ).start()

    # ---------- public actions ----------
    def start_login(self) -> str:
        with self.lock:
            if self.action:
                raise BusyError()
            self.logged_in = None
            self._clear_for_action("login", "登录 12306")
            self.stage = "opening_login"
            self.message = "正在打开电脑上的 Edge 登录窗口..."
            try:
                self._launch_process(["--login-only"], "login", "登录 12306")
            except AppError:
                raise
        return "已打开 Edge 登录窗口；请在电脑上完成登录。"

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if self.action:
                raise BusyError()
            cfg = apply_settings_file(payload)
            self.append_log("设置已保存。", "system")
            return cfg

    def start_query(self, payload: dict[str, Any]) -> str:
        with self.lock:
            if self.action:
                raise BusyError()
            apply_settings_file(payload)
            self._clear_for_action("query", "查询二等座余票")
            self.stage = "querying"
            self.message = "正在向 12306 查询余票..."
            threading.Thread(target=self._query_worker, daemon=True).start()
        return "已开始查询余票。"

    def start_run(self, payload: dict[str, Any]) -> str:
        with self.lock:
            if self.action:
                raise BusyError()
            cfg = apply_settings_file(payload)
            self._clear_for_action("run", "开始抢票")
            self.stage = "starting"
            self.message = "正在启动抢票任务..."
            wait = bool(cfg.get("wait_until_sale", True))
            args = [] if wait else ["--no-wait-sale"]
            try:
                self._launch_process(args, "run", "开始抢票")
            except AppError:
                raise
        return "抢票任务已启动。可以留在这里看进度。"

    def stop(self) -> str:
        with self.lock:
            process = self.process
            if not process or process.poll() is not None:
                raise AppError("当前没有可停止的任务。")
            self.stop_requested = True
            self.stage = "stopping"
            self.message = "正在停止当前任务..."
            self.append_log("收到停止指令，正在结束当前任务。", "warn")
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=15,
                )
            except Exception as exc:
                self.append_log(f"结束进程失败，尝试 terminate：{exc}", "warn")
                try:
                    process.terminate()
                except Exception:
                    pass
        else:
            try:
                process.terminate()
            except Exception:
                pass
        return "已发送停止指令。"

    # ---------- query worker ----------
    def _query_worker(self) -> None:
        result: dict[str, Any]
        try:
            cfg = core.load_config(CONFIG_PATH)
            self.append_log(
                f"目标：{cfg['from']['name']} -> "
                f"{' / '.join(d['name'] for d in cfg['destinations'])}；"
                f"{cfg['earliest_departure']} 以后发车；只查{cfg.get('seat_class', '二等座')}。",
                "system",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    channel=str(cfg.get("browser_channel", "msedge")),
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = browser.new_context(
                    locale="zh-CN", timezone_id="Asia/Shanghai"
                )
                page = context.new_page()
                try:
                    page.goto(
                        core.INIT_URL, wait_until="domcontentloaded", timeout=45000
                    )
                    page.wait_for_timeout(600)
                except Exception as exc:
                    self.append_log(f"初始化查询会话警告：{exc}", "warn")
                seen: dict[tuple[str, str, str, str, str], core.Train] = {}
                not_on_sale = 0
                errors = 0
                for dest in cfg["destinations"]:
                    self.append_log(f"查询 {cfg['from']['name']} -> {dest['name']} ...")
                    response = core.query_once(
                        context,
                        cfg,
                        str(cfg["from"]["query_code"]),
                        str(dest["code"]),
                    )
                    kind = response.get("kind")
                    if kind == "ok":
                        for train in core.parse_trains(
                            response.get("rows", []), response.get("map", {}), cfg
                        ):
                            seen.setdefault(train.key, train)
                    elif kind == "not_on_sale":
                        not_on_sale += 1
                    else:
                        errors += 1
                        self.append_log(
                            f"查询 {dest['name']} 返回 {response}", "warn"
                        )
                browser.close()

            matched = (
                core.matching_trains(list(seen.values()), cfg) if seen else []
            )
            serialized = [self._serialize_train(train) for train in matched]
            available_count = sum(1 for item in serialized if item["available"])
            generated_at = now_local().strftime("%H:%M:%S")
            if seen:
                kind = "ok"
                message = (
                    f"共 {len(serialized)} 趟符合条件，"
                    f"{available_count} 趟二等座可订。"
                )
            elif not_on_sale:
                kind = "not_on_sale"
                message = "该日期尚未起售或超出预售期，12306 暂未返回余票数据。"
            elif errors:
                kind = "error"
                message = "查询请求未返回有效数据，请查看日志后重试。"
            else:
                kind = "ok"
                message = "没有符合条件的目标车次。"

            result = {
                "kind": kind,
                "date": cfg["travel_date"],
                "generated_at": generated_at,
                "message": message,
                "available_count": available_count,
                "trains": serialized,
            }
            if kind == "not_on_sale":
                self.append_log(message, "warn")
            else:
                self.append_log(
                    f"查询完成：{message}",
                    "success" if available_count else "info",
                )
                for line in core.format_train_table(matched).splitlines():
                    self.append_log(line)
        except Exception as exc:
            result = {
                "kind": "error",
                "date": "",
                "generated_at": now_local().strftime("%H:%M:%S"),
                "message": f"查询出错：{exc}",
                "available_count": 0,
                "trains": [],
            }
            self.append_log(f"查询出错：{exc}", "error")
            self.append_log(traceback.format_exc(), "error")
        finally:
            with self.lock:
                self.query = result
                self.action = None
                self.finished_at = iso_now()
                if result["kind"] in ("ok", "not_on_sale"):
                    self.status = "done" if result["kind"] == "ok" else "done"
                    self.stage = "query_done"
                    self.message = result["message"]
                else:
                    self.status = "error"
                    self.stage = "error"
                    self.message = result["message"]

    @staticmethod
    def _serialize_train(train: core.Train) -> dict[str, Any]:
        return {
            "code": train.code,
            "train_no": train.train_no,
            "from_name": train.from_name,
            "to_name": train.to_name,
            "from_code": train.from_code,
            "to_code": train.to_code,
            "depart": train.depart,
            "arrive": train.arrive,
            "duration": train.duration,
            "seat_text": train.second_class_text,
            "available": train.second_class_available,
            "button": train.button,
        }

    # ---------- snapshot ----------
    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self.lock:
            try:
                cfg = core.load_config(CONFIG_PATH)
            except Exception as exc:
                cfg = {
                    "travel_date": "?",
                    "from": {"name": "长春"},
                    "destinations": [],
                    "earliest_departure": "09:00",
                    "seat_class": "二等座",
                    "passengers": [],
                    "auto_submit_order": False,
                    "error": str(exc),
                }
            entries = list(self.logs)
            if since and since > 0:
                new_logs = [item for item in entries if item["seq"] > since]
            else:
                new_logs = entries[-250:]
            sale = compute_sale_info(cfg, self.sale_times, self.clock_offset)
            public_cfg = {
                "travel_date": cfg.get("travel_date"),
                "from": cfg.get("from"),
                "destinations": cfg.get("destinations"),
                "earliest_departure": cfg.get("earliest_departure"),
                "latest_departure": cfg.get("latest_departure"),
                "seat_class": cfg.get("seat_class", "二等座"),
                "passengers": cfg.get("passengers") or [],
                "auto_submit_order": bool(cfg.get("auto_submit_order", False)),
                "auto_select_passengers": bool(
                    cfg.get("auto_select_passengers", True)
                ),
                "poll_interval_seconds": cfg.get("poll_interval_seconds"),
                "wait_until_sale": bool(cfg.get("wait_until_sale", True)),
                "sale_times": cfg.get("sale_times", {}),
            }
            return {
                "action": self.action,
                "last_action": self.last_action,
                "busy": self.action is not None,
                "can_stop": bool(
                    self.process is not None and self.process.poll() is None
                ),
                "status": self.status,
                "stage": self.stage,
                "message": self.message,
                "logged_in": self.logged_in,
                "query": self.query,
                "logs": new_logs,
                "seq": self.next_seq - 1,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "config": public_cfg,
                "sale": sale,
                "urls": {
                    "local": self.local_url,
                    "lan": self.lan_urls,
                },
                "server_time": now_local().strftime("%Y-%m-%d %H:%M:%S"),
                "today": now_local().date().isoformat(),
                "hostname": HOST_NAME,
            }

    def shutdown(self) -> None:
        with self.lock:
            self._shutdown = True
            process = self.process
        if process and process.poll() is None:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=CREATE_NO_WINDOW,
                        timeout=15,
                    )
                except Exception:
                    pass
            else:
                try:
                    process.terminate()
                except Exception:
                    pass


class AppHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], state: AppState):
        self.state = state
        super().__init__(server_address, RequestHandler)


class RequestHandler(BaseHTTPRequestHandler):
    server: AppHTTPServer
    server_version = "TicketDesk/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    # ---------- helpers ----------
    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _ok(self, message: str, **extra: Any) -> None:
        self._send_json(200, {"ok": True, "message": message, **extra})

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise AppError("无效的请求长度。")
        if length > 1024 * 1024:
            raise AppError("请求体过大。", 413)
        raw = self.rfile.read(length) if length else b"{}"
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except Exception:
            raise AppError("请求体不是有效 JSON。")
        if not isinstance(value, dict):
            raise AppError("请求体应为 JSON 对象。")
        return value

    def _serve_static(self, path: str) -> None:
        if path in ("/", "/index.html"):
            relative = "index.html"
        elif path == "/favicon.ico":
            relative = "icon-192.png"
        else:
            relative = unquote(path).lstrip("/")
        file_path = (STATIC_DIR / relative).resolve()
        try:
            file_path.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send_error_json(403, "禁止访问。")
            return
        if not file_path.is_file():
            self._send_error_json(404, "文件不存在。")
            return
        data = file_path.read_bytes()
        content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        if file_path.suffix == ".webmanifest":
            content_type = "application/manifest+json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if file_path.suffix in (".html", ".css", ".js", ".webmanifest"):
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    # ---------- HTTP ----------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            try:
                since = int((parse_qs(parsed.query).get("since") or ["0"])[0])
            except ValueError:
                since = 0
            self._send_json(200, self.server.state.snapshot(since=since))
            return
        if parsed.path == "/api/health":
            self._send_json(200, {"ok": True, "service": "ticket-desk"})
            return
        self._serve_static(parsed.path)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        state = self.server.state
        try:
            if parsed.path == "/api/login":
                self._read_json()
                message = state.start_login()
                self._ok(message)
                return
            if parsed.path == "/api/query":
                payload = self._read_json()
                message = state.start_query(payload)
                self._ok(message)
                return
            if parsed.path == "/api/run":
                payload = self._read_json()
                message = state.start_run(payload)
                self._ok(message)
                return
            if parsed.path == "/api/config":
                payload = self._read_json()
                cfg = state.update_settings(payload)
                self._ok(
                    "设置已保存。",
                    config={
                        "travel_date": cfg.get("travel_date"),
                        "passengers": cfg.get("passengers") or [],
                        "auto_submit_order": bool(cfg.get("auto_submit_order")),
                    },
                )
                return
            if parsed.path == "/api/stop":
                self._read_json()
                message = state.stop()
                self._ok(message)
                return
            self._send_error_json(404, "接口不存在。")
        except BusyError as exc:
            self._send_error_json(exc.status, exc.message)
        except AppError as exc:
            self._send_error_json(exc.status, exc.message)
        except BrokenPipeError:
            return
        except Exception as exc:
            self._send_error_json(500, f"服务器内部错误：{exc}")


def create_server(
    host: str, preferred_port: int, state: AppState
) -> tuple[AppHTTPServer, int]:
    last_error: Exception | None = None
    for port in range(preferred_port, preferred_port + 20):
        try:
            return AppHTTPServer((host, port), state), port
        except OSError as exc:
            last_error = exc
            continue
    raise RuntimeError(f"端口 {preferred_port} 起 20 个端口都被占用：{last_error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="12306 抢票台可视化服务")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址，默认允许同一 Wi-Fi 的手机访问")
    parser.add_argument("--port", type=int, default=8765, help="首选端口")
    parser.add_argument("--open", action="store_true", help="启动后打开 Edge 应用窗口")
    parser.add_argument("--no-open", action="store_true", help="不自动打开窗口")
    args = parser.parse_args(argv)

    import logging

    logger = logging.getLogger("ticketdesk-startup")
    logger.setLevel(logging.WARNING)
    config = core.load_config(CONFIG_PATH)
    sale_times, offset = core.fetch_sale_times_and_offset(config, logger)
    state = AppState(CONFIG_PATH, sale_times, offset)
    server, port = create_server(args.host, args.port, state)
    state.set_urls(port, args.host)
    local_url = state.local_url

    print("=" * 62)
    print("12306 抢票台 已启动")
    print(f"电脑端：{local_url}")
    if state.lan_urls:
        print("手机端（同一 Wi-Fi）：")
        for url in state.lan_urls:
            print(f"  {url}")
    else:
        print("手机端：当前只监听本机，未发现局域网地址")
    print("保持这个窗口开启。按 Ctrl+C 可停止服务。")
    print("=" * 62)

    if args.open and not args.no_open:
        threading.Timer(0.8, lambda: open_app_window(local_url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务...")
    finally:
        state.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
