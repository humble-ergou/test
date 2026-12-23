#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""12306 直达二等座余票监控 / 打开官方预订页。

目标（config.json 可改）：
  - 长春（含长春西） -> 白沟 或 雄安
  - 发车时间 >= 09:00
  - 只接受二等座有真实余票，不把候补当成余票
  - 使用本机 Edge 的持久化登录态；登录、验证码、提交订单、支付在官方页面完成
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
# 某些 Windows 环境会给 Playwright 的系统临时目录写权限不足；
# 把本次脚本及其启动的 Edge/Node 临时文件固定到项目内，避免 mkdtemp EPERM。
PROJECT_TMP = ROOT / ".tmp"
PROJECT_TMP.mkdir(parents=True, exist_ok=True)
os.environ["TEMP"] = str(PROJECT_TMP)
os.environ["TMP"] = str(PROJECT_TMP)
tempfile.tempdir = str(PROJECT_TMP)

try:
    import winsound
except ImportError:  # 非 Windows
    winsound = None

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

TZ = ZoneInfo("Asia/Shanghai")
INIT_URL = "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc"
LOGIN_URL = "https://kyfw.12306.cn/otn/resources/login.html"
QUERY_URL = "https://kyfw.12306.cn/otn/leftTicket/queryG"
QSS_URL = "https://kyfw.12306.cn/otn/resources/js/query/qss.js"
CHECK_USER_URL = "https://kyfw.12306.cn/otn/login/checkUser"

REQUEST_HEADERS = {
    "Referer": INIT_URL,
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Cache-Control": "no-cache",
}


@dataclass(frozen=True)
class Train:
    train_no: str
    code: str
    from_code: str
    from_name: str
    to_code: str
    to_name: str
    depart: str
    arrive: str
    duration: str
    train_date: str
    button: str
    second_class_text: str
    second_class_available: bool
    start_code: str
    end_code: str

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return (
            self.train_no,
            self.from_code,
            self.to_code,
            self.depart,
            self.arrive,
        )

    @property
    def route(self) -> str:
        return f"{self.from_name}->{self.to_name}"


class LoggerFactory:
    @staticmethod
    def create(config: dict[str, Any]) -> logging.Logger:
        log_dir = ROOT / str(config.get("log_dir", "logs"))
        log_dir.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("grab12306")
        logger.setLevel(logging.INFO)
        logger.handlers.clear()
        logger.propagate = False

        fmt = logging.Formatter(
            "%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"
        )
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        logger.addHandler(console)

        file_handler = logging.FileHandler(
            log_dir / f"run-{datetime.now(TZ):%Y%m%d-%H%M%S}.log",
            encoding="utf-8",
        )
        file_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-7s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logger.addHandler(file_handler)
        return logger


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as fh:
        config = json.load(fh)
    required = [
        "travel_date",
        "from",
        "destinations",
        "earliest_departure",
        "seat_field_index",
    ]
    missing = [key for key in required if key not in config]
    if missing:
        raise ValueError(f"config.json 缺少字段: {', '.join(missing)}")
    return config


def fetch_sale_times_and_offset(
    config: dict[str, Any], logger: logging.Logger
) -> tuple[dict[str, str], float]:
    """读取官方 qss.js 的起售时间，并用 HTTP Date 估算本机与 12306 的时钟差。"""
    fallback = {
        str(k): str(v)
        for k, v in (config.get("sale_times") or {}).items()
    }
    try:
        req = urllib.request.Request(
            QSS_URL,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read().decode("utf-8-sig", errors="ignore")
            date_header = response.headers.get("Date")
    except Exception as exc:  # 离线时使用 config.json 的备用时刻
        logger.warning("读取官方起售时间失败，使用 config.json 备用值: %s", exc)
        return fallback, 0.0

    official = dict(
        (str(name), str(clock))
        for name, clock in re.findall(r'"([^"]+)"\s*:\s*"(\d{1,2}:\d{2})"', raw)
    )
    wanted_names = [
        str(config["from"].get("name", "")),
        *[str(x) for x in config["from"].get("boarding_names", [])],
    ]
    times = {name: official[name] for name in wanted_names if name in official}
    if not times:
        times = fallback

    offset = 0.0
    if date_header:
        try:
            from email.utils import parsedate_to_datetime

            server_dt = parsedate_to_datetime(date_header).astimezone(TZ)
            offset = (server_dt - datetime.now(TZ)).total_seconds()
        except Exception:
            offset = 0.0
    return times, offset


def parse_hhmm(value: str) -> tuple[int, int]:
    hh, mm = value.strip().split(":", 1)
    return int(hh), int(mm)


def compute_sale_datetime(
    travel_date: Date,
    config: dict[str, Any],
    sale_times: dict[str, str],
    logger: logging.Logger,
) -> datetime:
    """
    官方预售期 15 天（含乘车当天）：乘车日 - 14 天开售。
    长春站/长春西站当前均为 12:00，脚本取涉及车站中最早的时刻作为保守起点。
    """
    clocks = list(sale_times.values()) or list(
        (config.get("sale_times") or {"长春": "12:00"}).values()
    )
    parsed = []
    for clock in clocks:
        try:
            parsed.append(parse_hhmm(str(clock)))
        except Exception:
            continue
    if not parsed:
        parsed = [(12, 0)]
    hh, mm = min(parsed)
    sale_day = travel_date - timedelta(days=14)
    sale_dt = datetime(
        sale_day.year, sale_day.month, sale_day.day, hh, mm, 0, tzinfo=TZ
    )
    logger.info(
        "乘车日 %s；官方起售时间 %s；推算开售 %s（15 天预售期，含当天）",
        travel_date.isoformat(),
        ", ".join(f"{k} {v}" for k, v in sale_times.items()) or f"{hh:02d}:{mm:02d}",
        sale_dt.strftime("%Y-%m-%d %H:%M:%S"),
    )
    return sale_dt


def server_now(offset_seconds: float) -> datetime:
    return datetime.now(TZ) + timedelta(seconds=offset_seconds)


def sleep_until(
    target: datetime,
    offset_seconds: float,
    logger: logging.Logger,
    what: str,
) -> None:
    last_log = 0.0
    while True:
        now = server_now(offset_seconds)
        remaining = (target - now).total_seconds()
        if remaining <= 0:
            return
        if time.time() - last_log >= 300:
            hours, rem = divmod(int(remaining), 3600)
            minutes, seconds = divmod(rem, 60)
            logger.info(
                "距离%s还有 %02d:%02d:%02d，目标时间 %s",
                what,
                hours,
                minutes,
                seconds,
                target.strftime("%Y-%m-%d %H:%M:%S"),
            )
            last_log = time.time()
        time.sleep(min(15.0, remaining))


def is_seat_available(value: str) -> bool:
    """二等座字段只有“有”或 >0 的数字才算真实余票；候补/无/-- 一律不算。"""
    text = (value or "").strip()
    if not text:
        return False
    if text == "有":
        return True
    if any(token in text for token in ("候补", "无", "停运", "起售", "调整", "--")):
        return False
    match = re.search(r"\d+", text)
    return bool(match and int(match.group(0)) > 0)


def parse_trains(
    raw_rows: list[str],
    station_map: dict[str, str],
    config: dict[str, Any],
) -> list[Train]:
    seat_index = int(config.get("seat_field_index", 30))
    known_names = dict(station_map)
    known_names.update(
        {str(dest["code"]): str(dest["name"]) for dest in config["destinations"]}
    )
    for code, name in zip(
        config["from"].get("boarding_codes", []),
        config["from"].get("boarding_names", []),
    ):
        known_names[str(code)] = str(name)

    trains: list[Train] = []
    for row in raw_rows:
        parts = str(row).split("|")
        if len(parts) <= seat_index or not parts[3] or not parts[8]:
            continue
        from_code = parts[6]
        to_code = parts[7]
        seat_text = parts[seat_index]
        trains.append(
            Train(
                train_no=parts[2],
                code=parts[3],
                from_code=from_code,
                from_name=known_names.get(from_code, from_code),
                to_code=to_code,
                to_name=known_names.get(to_code, to_code),
                depart=parts[8],
                arrive=parts[9],
                duration=parts[10],
                train_date=parts[13] if len(parts) > 13 else "",
                button=parts[1],
                second_class_text=seat_text,
                second_class_available=is_seat_available(seat_text),
                start_code=parts[4],
                end_code=parts[5],
            )
        )
    return trains


def query_once(
    context: Any,
    config: dict[str, Any],
    from_code: str,
    to_code: str,
) -> dict[str, Any]:
    query = urlencode(
        {
            "leftTicketDTO.train_date": config["travel_date"],
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": "ADULT",
        }
    )
    url = f"{QUERY_URL}?{query}"
    try:
        response = context.request.get(
            url, headers=REQUEST_HEADERS, timeout=15000
        )
    except Exception as exc:
        return {"kind": "network_error", "message": str(exc)}

    status = int(response.status)
    if status == 429:
        retry_after = 0
        try:
            retry_after = int(float(response.headers.get("retry-after", "0")))
        except Exception:
            retry_after = 0
        return {"kind": "rate_limited", "retry_after": retry_after}

    try:
        text = response.text()
    except Exception as exc:
        return {"kind": "network_error", "message": str(exc)}

    if status in (401, 403):
        return {"kind": "blocked", "status": status, "message": text[:160]}

    try:
        payload = json.loads(text.lstrip("\ufeff"))
    except Exception:
        # 未到预售期 / 日期未开放时，12306 经常返回 200 的 HTML 错误页。
        if (
            "error" in text.lower()
            or "网络可能" in text
            or "mormhweb" in response.url
            or status == 200
        ):
            return {"kind": "not_on_sale", "status": status}
        return {"kind": "http_error", "status": status}

    data = payload.get("data")
    if isinstance(data, dict):
        return {
            "kind": "ok",
            "rows": list(data.get("result") or []),
            "map": dict(data.get("map") or {}),
        }

    messages = payload.get("messages") or []
    joined = " ".join(str(item) for item in messages)
    if "登录" in joined:
        return {"kind": "auth_required", "message": joined}
    if not payload.get("status") and joined:
        return {"kind": "api_error", "message": joined}
    return {"kind": "ok", "rows": [], "map": {}}


def matching_trains(trains: list[Train], config: dict[str, Any]) -> list[Train]:
    earliest = str(config.get("earliest_departure", "09:00"))
    latest = str(config.get("latest_departure", "23:59"))
    boarding_codes = {str(x) for x in config["from"].get("boarding_codes", [])}
    allowed_destinations = {
        str(dest["code"]): str(dest["name"])
        for dest in config["destinations"]
    }
    deduped: dict[tuple[str, str, str, str, str], Train] = {}
    for train in trains:
        if train.from_code not in boarding_codes:
            continue
        if train.to_code not in allowed_destinations:
            continue
        if train.to_name != allowed_destinations[train.to_code]:
            continue
        if not (earliest <= train.depart <= latest):
            continue
        if "停运" in train.button:
            continue
        deduped.setdefault(train.key, train)
    return sorted(
        deduped.values(),
        key=lambda t: (t.depart, t.to_name, t.code, t.arrive),
    )


def format_train_table(trains: list[Train]) -> str:
    if not trains:
        return "（没有符合时间、车站和席别要求的车次）"
    header = "车次   出发站   到达站   发车    到达    历时    二等座    状态"
    lines = [header]
    for t in trains:
        status = "可订" if t.second_class_available else "-"
        lines.append(
            f"{t.code:<6} {t.from_name:<7} {t.to_name:<7} "
            f"{t.depart:<7} {t.arrive:<7} {t.duration:<7} "
            f"{t.second_class_text or '-':<8} {status}"
        )
    return "\n".join(lines)


def check_logged_in(context: Any) -> bool:
    try:
        response = context.request.post(
            CHECK_USER_URL,
            form={"_json_att": ""},
            headers={
                "Referer": INIT_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=10000,
        )
        if response.status != 200:
            return False
        payload = response.json()
        return bool((payload.get("data") or {}).get("flag"))
    except Exception:
        return False


def ensure_logged_in(
    context: Any,
    page: Any,
    config: dict[str, Any],
    logger: logging.Logger,
) -> None:
    try:
        if page.is_closed():
            page = context.new_page()
        page.goto(INIT_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(800)
    except PlaywrightError as exc:
        logger.warning("打开 12306 查询页失败: %s", exc)

    if check_logged_in(context):
        logger.info("12306 登录态有效")
        return

    logger.info(
        "当前未登录。已打开 12306 登录页：请扫码或输入账号密码完成登录。"
        "不要关闭终端，脚本每 3 秒检查一次，登录成功后自动继续。"
    )
    login_page = None
    try:
        login_page = context.new_page()
        login_page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
    except PlaywrightError as exc:
        logger.warning("打开登录页失败: %s", exc)

    deadline = time.time() + float(config.get("login_timeout_seconds", 600))
    last_notice = 0.0
    while time.time() < deadline:
        if check_logged_in(context):
            logger.info("登录成功，登录态已写入持久化 Edge 配置目录")
            try:
                page.goto(INIT_URL, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(800)
            except PlaywrightError:
                pass
            if login_page and not login_page.is_closed():
                # 保留登录页会干扰后续操作，登录后关掉它。
                try:
                    login_page.close()
                except PlaywrightError:
                    pass
            return
        if time.time() - last_notice >= 15:
            remain = max(0, int(deadline - time.time()))
            logger.info("等待人工登录中，剩余 %d 秒...", remain)
            last_notice = time.time()
        time.sleep(3)
    raise RuntimeError("等待登录超时，请先运行 --login-only 完成登录。")


def launch_persistent(
    playwright: Any,
    config: dict[str, Any],
    headless: bool,
) -> Any:
    profile_dir = (ROOT / str(config.get("profile_dir", ".edge-profile"))).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "channel": str(config.get("browser_channel", "msedge")),
        "headless": headless,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--start-maximized",
        ],
    }
    if headless:
        kwargs["viewport"] = {"width": 1440, "height": 1000}
    else:
        kwargs["no_viewport"] = True
    return playwright.chromium.launch_persistent_context(**kwargs)


def first_page(context: Any) -> Any:
    return context.pages[0] if context.pages else context.new_page()


def save_screenshot(page: Any, config: dict[str, Any], name: str) -> None:
    try:
        folder = ROOT / str(config.get("log_dir", "logs")) / "screens"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}-{datetime.now(TZ):%Y%m%d-%H%M%S}.png"
        page.screenshot(path=str(path), full_page=False)
        return path
    except Exception:
        return None


def beep(times: int = 2) -> None:
    if winsound is None:
        return
    try:
        for _ in range(times):
            winsound.Beep(1180, 260)
            time.sleep(0.12)
    except Exception:
        pass


def write_alert(
    config: dict[str, Any],
    prefix: str,
    lines: list[str],
) -> Path:
    alert_dir = ROOT / str(config.get("alert_dir", "alerts"))
    alert_dir.mkdir(parents=True, exist_ok=True)
    path = alert_dir / f"{prefix}-{datetime.now(TZ):%Y%m%d-%H%M%S}.txt"
    body = [
        f"生成时间：{datetime.now(TZ):%Y-%m-%d %H:%M:%S}",
        *lines,
    ]
    path.write_text("\n".join(body) + "\n", encoding="utf-8-sig")
    return path


def search_rows_for_destination(
    page: Any,
    config: dict[str, Any],
    destination_code: str,
    destination_name: str,
) -> int:
    page.goto(INIT_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector("#fromStation", state="attached", timeout=15000)
    page.wait_for_timeout(600)
    page.evaluate(
        """([fromCode, fromName, toCode, toName, travelDate]) => {
            const from = document.querySelector('#fromStation');
            const fromText = document.querySelector('#fromStationText');
            const to = document.querySelector('#toStation');
            const toText = document.querySelector('#toStationText');
            const date = document.querySelector('input#train_date');
            if (!from || !fromText || !to || !toText || !date) {
                throw new Error('12306 搜索表单字段缺失');
            }
            from.value = fromCode;
            fromText.value = fromName;
            to.value = toCode;
            toText.value = toName;
            date.value = travelDate;
            date.dispatchEvent(new Event('input', {bubbles: true}));
            date.dispatchEvent(new Event('change', {bubbles: true}));
        }""",
        [
            str(config["from"]["query_code"]),
            str(config["from"]["name"]),
            destination_code,
            destination_name,
            str(config["travel_date"]),
        ],
    )
    page.locator("#query_ticket").click()
    try:
        page.wait_for_selector(
            "#queryLeftTable tr[id^='ticket_']", timeout=15000
        )
    except PlaywrightTimeoutError:
        return 0
    page.wait_for_timeout(500)
    return page.locator("#queryLeftTable tr[id^='ticket_']").count()


def open_booking_page(
    page: Any,
    context: Any,
    config: dict[str, Any],
    winner: Train,
    logger: logging.Logger,
) -> str:
    """在官方页面重新搜索并点击该车次的“预订”。只做二等座、直达。"""
    logger.info(
        "开始在 12306 官方页面定位 %s %s %s->%s 二等座(%s)...",
        winner.code,
        winner.depart,
        winner.from_name,
        winner.to_name,
        winner.second_class_text,
    )
    try:
        count = search_rows_for_destination(
            page,
            config,
            winner.to_code,
            winner.to_name,
        )
    except Exception as exc:
        logger.error("打开官方搜索结果失败: %s", exc)
        return "error"

    if count == 0:
        if not check_logged_in(context):
            return "login_required"
        logger.warning("官方搜索结果为空，可能余票已被抢完或搜索页异常")
        save_screenshot(page, config, "search-empty")
        return "not_found"

    rows = page.locator("#queryLeftTable tr[id^='ticket_']")
    target_row = None
    for index in range(rows.count()):
        row = rows.nth(index)
        try:
            code = row.locator(".number").first.inner_text().strip()
            departure = row.locator(".cds .start-t").first.inner_text().strip()
            from_name = row.locator(".cdz strong").nth(0).inner_text().strip()
            to_name = row.locator(".cdz strong").nth(1).inner_text().strip()
        except Exception:
            continue
        if (
            code == winner.code
            and departure == winner.depart
            and from_name == winner.from_name
            and to_name == winner.to_name
        ):
            target_row = row
            break

    if target_row is None:
        logger.warning(
            "官方页面没有找到完全匹配的车次 %s %s %s->%s，继续轮询",
            winner.code,
            winner.depart,
            winner.from_name,
            winner.to_name,
        )
        save_screenshot(page, config, "train-row-not-found")
        return "not_found"

    try:
        seat_text = (
            target_row.locator("td[id^='ZE_']").first.inner_text().strip()
        )
    except Exception:
        seat_text = ""
    if not is_seat_available(seat_text):
        logger.warning(
            "页面二等座已变为“%s”，不点击，继续轮询",
            seat_text or "空",
        )
        return "seat_gone"

    book_button = target_row.locator("a.btn72").first
    if book_button.count() == 0:
        logger.warning("该车次没有“预订”按钮，继续轮询")
        return "not_found"

    dialogs: list[str] = []

    def handle_dialog(dialog: Any) -> None:
        dialogs.append(dialog.message)
        logger.warning("12306 弹窗：%s", dialog.message)
        try:
            dialog.accept()
        except Exception:
            pass

    page.once("dialog", handle_dialog)
    logger.info(
        "点击预订：%s %s %s->%s 二等座=%s",
        winner.code,
        winner.depart,
        winner.from_name,
        winner.to_name,
        seat_text,
    )
    try:
        book_button.click()
    except PlaywrightError as exc:
        logger.warning("点击预订按钮失败: %s", exc)
        return "error"

    try:
        page.wait_for_url(
            re.compile(r"confirmPassenger/init|confirmPassenger/initDc"),
            timeout=30000,
        )
        page.wait_for_load_state("domcontentloaded", timeout=20000)
    except PlaywrightTimeoutError:
        if not check_logged_in(context):
            return "login_required"
        logger.warning(
            "点击预订后没有进入确认页。弹窗=%s；当前 URL=%s",
            dialogs[-1] if dialogs else "无",
            page.url,
        )
        save_screenshot(page, config, "after-book-click")
        return "not_found"
    except PlaywrightError as exc:
        logger.warning("等待确认页失败: %s", exc)
        return "error"

    return "opened"


def select_second_class(page: Any) -> str | None:
    """在订单确认页明确点击“二等座”席别。返回选中的说明。"""
    try:
        result = page.evaluate(
            """() => {
                const normalized = (s) => (s || '').replace(/\\s+/g, '');
                const isSecond = (label) =>
                    normalized(label.textContent).startsWith('二等座');
                const labels = [...document.querySelectorAll('label')];
                const prefer = labels.find((label) =>
                    isSecond(label) && (
                        (label.htmlFor || '').startsWith('seatType') ||
                        label.closest('[id*="seatType"]') ||
                        label.querySelector('input[type="radio"]')
                    )
                );
                const fallback = labels.find(isSecond);
                const label = prefer || fallback;
                if (label) {
                    label.click();
                    return 'label:' + label.textContent.trim();
                }
                const radio = document.querySelector('input[type="radio"][value="O"]');
                if (radio) {
                    radio.click();
                    return 'radio:O';
                }
                return null;
            }"""
        )
        return result
    except Exception:
        return None


def auto_select_passengers(page: Any, names: list[str]) -> list[str]:
    try:
        return list(
            page.evaluate(
                """(wanted) => {
                    const result = [];
                    const boxes = [...document.querySelectorAll(
                        '#normal_passenger_id input[type="checkbox"], input[id^="normalPassenger_"]'
                    )];
                    for (const box of boxes) {
                        let name = '';
                        if (box.id) {
                            const label = document.querySelector(
                                'label[for="' + box.id + '"]'
                            );
                            if (label) name = label.textContent.trim();
                        }
                        if (!name) {
                            const holder = box.closest('li');
                            const label = holder ? holder.querySelector('label') : null;
                            if (label) name = label.textContent.trim();
                        }
                        if (!name) continue;
                        const match = wanted.some((w) =>
                            name === w || name.startsWith(w + '(') || name.startsWith(w + '（')
                        );
                        if (match) {
                            if (!box.checked) box.click();
                            result.push(name);
                        }
                    }
                    return result;
                }""",
                names,
            )
        )
    except Exception:
        return []


def prepare_confirm_page(
    page: Any,
    config: dict[str, Any],
    logger: logging.Logger,
) -> dict[str, Any]:
    """在确认页勾选配置的乘车人并明确选择二等座；是否提交订单由配置决定。"""
    outcome: dict[str, Any] = {
        "passengers_selected": [],
        "seat_selected": None,
        "submitted": False,
    }
    try:
        page.wait_for_selector("#normal_passenger_id", timeout=20000)
    except PlaywrightTimeoutError:
        logger.warning("确认页未出现乘车人列表，保留人工操作")
        return outcome

    configured_names = [str(x).strip() for x in config.get("passengers") or [] if str(x).strip()]
    if config.get("auto_select_passengers", True) and configured_names:
        selected = auto_select_passengers(page, configured_names)
        outcome["passengers_selected"] = selected
        if selected:
            logger.info("已勾选乘车人：%s", "、".join(selected))
        else:
            logger.warning(
                "没有在账号乘车人列表里匹配到 config.json 的 passengers=%s；"
                "请手动勾选，脚本不会替你提交。",
                configured_names,
            )
    else:
        logger.info(
            "未配置 passengers（或关闭自动勾选）；请在确认页手动选择乘车人。"
        )

    seat_selected = select_second_class(page)
    outcome["seat_selected"] = seat_selected
    if seat_selected:
        logger.info("已在确认页选择二等座（%s）", seat_selected)
    else:
        logger.warning("没有自动找到二等座席别控件，请在确认页手动确认二等座")

    if (
        config.get("auto_submit_order", False)
        and outcome["passengers_selected"]
        and seat_selected
    ):
        try:
            submit = page.locator("#submitOrder_id").first
            if submit.count():
                submit.click()
                outcome["submitted"] = True
                logger.info("已点击“提交订单”；后续验证码、排队、支付由你完成")
            else:
                logger.warning("未找到 #submitOrder_id，未提交订单")
        except Exception as exc:
            logger.warning("自动点击提交订单失败，请手动提交: %s", exc)
    return outcome


def query_and_print_once(
    playwright: Any,
    config: dict[str, Any],
    logger: logging.Logger,
) -> int:
    """不下单，只拉一次余票并打印目标车次。"""
    browser = playwright.chromium.launch(
        channel=str(config.get("browser_channel", "msedge")),
        headless=True,
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai")
    page = first_page(context)
    try:
        page.goto(INIT_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(800)
    except PlaywrightError as exc:
        logger.warning("初始化查询会话失败: %s", exc)

    seen: dict[tuple[str, str, str, str, str], Train] = {}
    not_on_sale = False
    for dest in config["destinations"]:
        result = query_once(
            context,
            config,
            str(config["from"]["query_code"]),
            str(dest["code"]),
        )
        if result["kind"] == "ok":
            for train in parse_trains(
                result.get("rows", []), result.get("map", {}), config
            ):
                seen.setdefault(train.key, train)
        elif result["kind"] == "not_on_sale":
            not_on_sale = True
        else:
            logger.warning("查询 %s 返回 %s", dest["code"], result)

    matched = matching_trains(list(seen.values()), config)
    if not_on_sale and not seen:
        logger.info("该日期当前尚未开放/超出预售期，12306 尚未返回余票数据。")
        return 3
    logger.info("当前符合条件的车次（仅 %s，%s 以后发车）：", config.get("seat_class", "二等座"), config["earliest_departure"])
    print(format_train_table(matched))
    available = [train for train in matched if train.second_class_available]
    if available:
        print("\n二等座当前可订：")
        for train in available:
            print(
                f"  {train.code} {train.depart} {train.from_name}->{train.to_name} "
                f"二等座={train.second_class_text}"
            )
        return 0
    print("\n当前没有可订的二等座余票（候补不算余票）。")
    return 1


def run_login_only(config: dict[str, Any], logger: logging.Logger) -> int:
    with sync_playwright() as playwright:
        context = launch_persistent(playwright, config, headless=False)
        page = first_page(context)
        try:
            ensure_logged_in(context, page, config, logger)
            logger.info("登录态已保存；以后可直接运行抢票脚本。")
            return 0
        finally:
            try:
                context.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="12306 直达二等座余票监控")
    parser.add_argument("--config", default=str(ROOT / "config.json"), help="配置文件路径")
    parser.add_argument("--date", help="乘车日期 YYYY-MM-DD，覆盖 config.json")
    parser.add_argument(
        "--query-only", action="store_true", help="只查询一次并打印，不等待、不打开预订页"
    )
    parser.add_argument(
        "--login-only", action="store_true", help="只打开浏览器让你完成登录并保存登录态"
    )
    parser.add_argument(
        "--no-wait-sale", action="store_true", help="未到起售时间时不等待，立即退出"
    )
    parser.add_argument("--interval", type=float, help="轮询间隔秒数")
    parser.add_argument("--headless", action="store_true", help="调试用；正式抢票请保持有界面")
    parser.add_argument("--no-auto-select", action="store_true", help="不在确认页自动勾选乘车人")
    parser.add_argument("--auto-submit", action="store_true", help="自动勾选乘车人后点击提交订单")
    parser.add_argument(
        "--profile", help="覆盖持久化浏览器配置目录（可填绝对路径或相对脚本目录）"
    )
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = (ROOT / config_path).resolve()
    config = load_config(config_path)
    if args.date:
        config["travel_date"] = args.date
    if args.interval is not None:
        config["poll_interval_seconds"] = args.interval
    if args.profile:
        config["profile_dir"] = args.profile
    if args.no_auto_select:
        config["auto_select_passengers"] = False
    if args.auto_submit:
        config["auto_submit_order"] = True
    if args.no_wait_sale:
        config["wait_until_sale"] = False

    logger = LoggerFactory.create(config)

    try:
        travel_date = Date.fromisoformat(str(config["travel_date"]))
    except Exception:
        logger.error("travel_date 必须是 YYYY-MM-DD：%r", config.get("travel_date"))
        return 2

    today = datetime.now(TZ).date()
    if travel_date < today:
        logger.error(
            "乘车日期 %s 已经过去（当前日期 %s）。请把 config.json 的 travel_date 改成有效日期。",
            travel_date.isoformat(),
            today.isoformat(),
        )
        return 2

    sale_times, clock_offset = fetch_sale_times_and_offset(config, logger)
    sale_dt = compute_sale_datetime(travel_date, config, sale_times, logger)
    logger.info(
        "当前时间 %s；12306 时钟估算偏差 %+.1f 秒；目标配置：%s %s 以后发车，只抢%s。",
        server_now(clock_offset).strftime("%Y-%m-%d %H:%M:%S"),
        clock_offset,
        " / ".join(
            f"{config['from']['name']}->{dest['name']}" for dest in config["destinations"]
        ),
        config["earliest_departure"],
        config.get("seat_class", "二等座"),
    )

    if args.query_only:
        with sync_playwright() as playwright:
            return query_and_print_once(playwright, config, logger)

    if args.login_only:
        try:
            return run_login_only(config, logger)
        except Exception as exc:
            logger.error("登录流程失败: %s", exc)
            return 4

    now = server_now(clock_offset)
    if config.get("wait_until_sale", True) and now < sale_dt:
        prelaunch = sale_dt - timedelta(
            seconds=float(config.get("prelaunch_seconds", 300))
        )
        if now < prelaunch:
            logger.info(
                "距离开售较远，先不占用浏览器；将在 %s 启动 Edge 并等待登录。",
                prelaunch.strftime("%Y-%m-%d %H:%M:%S"),
            )
            sleep_until(prelaunch, clock_offset, logger, "启动浏览器")
    elif not config.get("wait_until_sale", True) and now < sale_dt:
        logger.error(
            "尚未到推算起售时间 %s；你使用了 --no-wait-sale，直接退出。",
            sale_dt.strftime("%Y-%m-%d %H:%M:%S"),
        )
        return 3

    with sync_playwright() as playwright:
        headless = bool(args.headless)
        context = launch_persistent(playwright, config, headless=headless)
        page = first_page(context)
        try:
            ensure_logged_in(context, page, config, logger)

            now = server_now(clock_offset)
            if now < sale_dt:
                logger.info(
                    "已登录，等待 %s 正式起售。等待期间保持浏览器打开。",
                    sale_dt.strftime("%H:%M:%S"),
                )
                # 在浏览器内等待，避免先抢跑；临近 2 秒前结束等待进入轮询。
                sleep_until(
                    sale_dt - timedelta(seconds=2),
                    clock_offset,
                    logger,
                    "正式起售",
                )

            targets = [
                (str(config["from"]["query_code"]), str(dest["code"]))
                for dest in config["destinations"]
            ]
            if not targets:
                logger.error("config.json 里没有 destinations")
                return 2

            # 清空旧数据，避免把上次查询结果当本轮命中。
            seen: dict[tuple[str, str, str, str, str], Train] = {}
            rotate_index = 0
            all_each_cycle = bool(config.get("query_all_targets_each_cycle", False))
            interval = float(config.get("poll_interval_seconds", 1.4))
            max_backoff = float(config.get("max_backoff_seconds", 30))
            backoff_step = 0
            last_signature: Any = None
            last_rate_log = 0.0
            last_sale_log = 0.0
            last_error_log = 0.0
            last_status_log = 0.0
            cycles = 0
            pending_sleep = 0.0

            while True:
                cycles += 1
                batch: list[tuple[str, str]] = []
                if all_each_cycle:
                    batch = list(targets)
                else:
                    batch = [targets[rotate_index % len(targets)]]
                    rotate_index += 1

                got_ok = False
                got_rate_limit = False
                got_not_on_sale = False
                rate_retry_after = 0
                for from_code, to_code in batch:
                    result = query_once(context, config, from_code, to_code)
                    kind = result["kind"]
                    if kind == "ok":
                        got_ok = True
                        backoff_step = 0
                        for train in parse_trains(
                            result.get("rows", []),
                            result.get("map", {}),
                            config,
                        ):
                            seen.setdefault(train.key, train)
                    elif kind == "rate_limited":
                        got_rate_limit = True
                        rate_retry_after = max(
                            rate_retry_after, int(result.get("retry_after", 0) or 0)
                        )
                        now_ts = time.time()
                        if now_ts - last_rate_log >= 5:
                            logger.warning(
                                "12306 返回 429 限流，将退避重试（当前轮询间隔 %.1fs）",
                                interval,
                            )
                            last_rate_log = now_ts
                    elif kind == "not_on_sale":
                        got_not_on_sale = True
                        now_ts = time.time()
                        if now_ts - last_sale_log >= 30:
                            logger.info(
                                "12306 尚未开放该日期/尚未放票，继续等待（每 30 秒提示一次）"
                            )
                            last_sale_log = now_ts
                    elif kind == "auth_required":
                        logger.warning("查询返回需要登录，重新打开登录流程")
                        ensure_logged_in(context, page, config, logger)
                    else:
                        now_ts = time.time()
                        if now_ts - last_error_log >= 15:
                            logger.warning("查询异常：%s", result)
                            last_error_log = now_ts

                if got_rate_limit:
                    pending_sleep = min(
                        max_backoff,
                        float(
                            [1.5, 3.0, 6.0, 12.0, 24.0, max_backoff][
                                min(backoff_step, 5)
                            ]
                        ),
                    )
                    pending_sleep = max(pending_sleep, float(rate_retry_after))
                    backoff_step += 1
                else:
                    pending_sleep = interval * random.uniform(0.85, 1.15)

                if seen:
                    matched = matching_trains(list(seen.values()), config)
                    signature = tuple(
                        (t.key, t.second_class_text, t.second_class_available)
                        for t in matched
                    )
                    now_ts = time.time()
                    if signature != last_signature:
                        logger.info(
                            "余票状态变化 | 符合条件的 %s 车次：",
                            config.get("seat_class", "二等座"),
                        )
                        for line in format_train_table(matched).splitlines():
                            logger.info("  %s", line)
                        last_signature = signature
                    elif now_ts - last_status_log >= 30:
                        logger.info(
                            "心跳：已轮询 %d 轮；当前没有符合“%s、%s 以后发车”的可订二等座。",
                            cycles,
                            "/".join(d["name"] for d in config["destinations"]),
                            config["earliest_departure"],
                        )
                        last_status_log = now_ts

                    available = [
                        train for train in matched if train.second_class_available
                    ]
                    if available:
                        winner = available[0]
                        logger.info(
                            "发现二等座真实余票：%s %s %s->%s 二等座=%s",
                            winner.code,
                            winner.depart,
                            winner.from_name,
                            winner.to_name,
                            winner.second_class_text,
                        )
                        beep(2)
                        write_alert(
                            config,
                            "SEAT-FOUND",
                            [
                                "状态：查询接口返回二等座真实余票，尚未下单",
                                f"车次：{winner.code}",
                                f"区间：{winner.from_name} -> {winner.to_name}",
                                f"时间：{winner.depart} - {winner.arrive}",
                                f"二等座：{winner.second_class_text}",
                                "下一步：在浏览器中打开官方预订页并人工核对/提交/支付",
                            ],
                        )

                        if not config.get("open_booking_page", True):
                            logger.info(
                                "open_booking_page=false，按配置不打开预订页。"
                            )
                            return 0

                        if not check_logged_in(context):
                            ensure_logged_in(context, page, config, logger)

                        outcome = open_booking_page(
                            page, context, config, winner, logger
                        )
                        if outcome == "opened":
                            logger.info(
                                "已进入 12306 官方订单确认页（尚未生成订单号）。"
                            )
                            outcome_info = prepare_confirm_page(page, config, logger)
                            save_screenshot(page, config, "booking-confirm")
                            beep(5)
                            alert_path = write_alert(
                                config,
                                "BOOKING-OPENED",
                                [
                                    "状态：已打开 12306 官方订单确认页（这不是购票成功，也没有订单号）",
                                    f"车次：{winner.code}",
                                    f"区间：{winner.from_name} -> {winner.to_name}",
                                    f"时间：{winner.depart} - {winner.arrive}",
                                    f"二等座：{winner.second_class_text}",
                                    f"已勾选乘车人：{'、'.join(outcome_info['passengers_selected']) or '未自动勾选'}",
                                    f"已选择席别：{outcome_info['seat_selected'] or '未自动确认'}",
                                    f"是否自动点提交：{'是' if outcome_info['submitted'] else '否'}",
                                    "下一步：在浏览器中核对信息，完成验证码/排队/提交/支付。",
                                    "只有 12306 返回真实订单号并付款成功，才算抢到票。",
                                ],
                            )
                            logger.info("提示文件：%s", alert_path)
                            logger.info(
                                "接下来请在浏览器里完成验证码、提交订单和支付。"
                                "浏览器会保持打开；确认处理完后可在终端按 Enter 退出脚本。"
                            )
                            if config.get("keep_browser_open", True):
                                try:
                                    input("按 Enter 退出脚本（浏览器请保持打开直到付款完成）...")
                                except EOFError:
                                    time.sleep(3600)
                            return 0
                        if outcome in ("not_found", "seat_gone"):
                            logger.info("预订页未打开，余票可能已变；立刻回到轮询。")
                            pending_sleep = interval
                            continue
                        if outcome == "login_required":
                            logger.warning("登录态失效，重新登录后继续抢。")
                            ensure_logged_in(context, page, config, logger)
                            continue
                        logger.warning("打开预订页失败，继续轮询。")
                        pending_sleep = 2.0

                if got_not_on_sale and not seen:
                    pending_sleep = max(pending_sleep, min(interval, 2.0))

                time.sleep(pending_sleep)
        except KeyboardInterrupt:
            logger.info("收到 Ctrl+C，退出。")
            return 130
        except Exception as exc:
            logger.exception("运行出错：%s", exc)
            return 5
        finally:
            try:
                if args.headless:
                    context.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
