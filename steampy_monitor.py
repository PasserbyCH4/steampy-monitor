#!/usr/bin/env python3
"""SteamPY（steampy.com）CDKey 最低到手价监控 —— 纯标准库，免登录。

用法：
  python steampy_monitor.py add "<steampy 链接或 gameId>" [--name 别名] [--target 100]
  python steampy_monitor.py list
  python steampy_monitor.py once            # 查一次（写库、按需推送）
  python steampy_monitor.py run             # 常驻轮询（默认命令）
  python steampy_monitor.py history [N]     # 看采样与历史低点
  python steampy_monitor.py test-notify     # 测试所有已启用的通知通道
  python steampy_monitor.py remove <gameId 或名称关键字>

数据来源：https://steampy.com/xboot/steamCommon/gameShare?gameId=<id>&area=cn
（站点分享用的公开只读接口，不带任何账号凭据，不涉及下单/支付）
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
LOCAL_CONFIG_FILE = ROOT / "config.local.json"  # 本机私密覆盖（推送地址等），不进 Git
DB_FILE = ROOT / "data" / "prices.db"

API = "https://steampy.com/xboot/steamCommon/gameShare"
DETAIL_URL = "https://steampy.com/cdkDetail?name={area}&gameId={game_id}"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
AREAS = ("cn", "ru", "ar", "tr", "ua", "kz", "br", "in", "id", "vn", "th", "ph", "my", "sg")

DEFAULT_CONFIG = {
    "area": "cn",
    "interval_seconds": 300,
    "jitter_seconds": 20,
    "timeout_seconds": 20,
    "retries": 3,
    "failure_alert_minutes": 30,
    "retention_days": 180,
    "games": [],
    "notify": {
        "desktop": True,
        "sound": True,
        "email": {
            "enabled": False,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "user": "",
            "password": "",
            "to": "",
        },
        "webhook": {"enabled": False, "url": ""},
    },
}


class FetchError(Exception):
    pass


# --------------------------------------------------------------------------- 基础工具


def now_local() -> datetime:
    return datetime.now().astimezone()


def stamp(dt: datetime | None = None) -> str:
    return (dt or now_local()).strftime("%Y-%m-%d %H:%M:%S")


def short_stamp(dt: datetime | None = None) -> str:
    return (dt or now_local()).strftime("%m-%d %H:%M")


def num(v) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def dwidth(s: str) -> int:
    """终端显示宽度（中文/全角按 2 列算）。"""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(s))


def pad(s: str, width: int) -> str:
    s = str(s)
    return s + " " * max(1, width - dwidth(s))


# --------------------------------------------------------------------------- 配置


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(create: bool = True) -> dict:
    if not CONFIG_FILE.exists():
        if create:
            save_config(DEFAULT_CONFIG)
            print(f"[初始化] 已生成配置文件: {CONFIG_FILE}")
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"配置文件解析失败 {CONFIG_FILE}: {exc}")
    if LOCAL_CONFIG_FILE.exists():  # 本机私密覆盖：不进仓库，保留推送地址/邮箱授权码等
        try:
            raw = deep_merge(raw, json.loads(LOCAL_CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception as exc:
            raise SystemExit(f"本机配置解析失败 {LOCAL_CONFIG_FILE}: {exc}")
    return deep_merge(DEFAULT_CONFIG, raw)


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


# --------------------------------------------------------------------------- 行情抓取


def fetch_quote(game_id: str, area: str = "cn", timeout: int = 20, retries: int = 3) -> dict:
    """抓取单个游戏的 CDKey 行情。

    返回: name, price(最低到手价/含手续费), raw_price(卖家裸价), stock(最低价挂单库存),
          listings(在售挂单数), his_price(站点给出的史低参考), avg_price, app_id, game_id
    price 取不到时为 None（无在售）。
    """
    url = f"{API}?{urllib.parse.urlencode({'gameId': game_id, 'area': area})}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Referer": "https://steampy.com/",
            "Accept": "application/json",
        },
    )
    last_err: Exception | None = None
    payload = None
    for attempt in range(max(1, retries)):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as exc:  # 网络问题 / 非 JSON（被重定向等）
            last_err = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    if payload is None:
        raise FetchError(f"请求失败: {last_err}")
    if not payload.get("success"):
        raise FetchError(f"接口返回失败: code={payload.get('code')} {payload.get('message')}")

    result = payload.get("result") or {}
    game = result.get("game") or {}
    page = result.get("pageKey") or {}
    if not game or "id" not in game:
        raise FetchError("接口结构变化：缺少 game 字段")

    offers = []
    for o in page.get("content") or []:
        p, s = num(o.get("keyPrice")), int(o.get("stock") or 0)
        if p is not None and p > 0 and s > 0:
            offers.append((p, s))
    tx_amt = num(game.get("keyTxAmt"))
    if offers:
        # 挂单最低价 = 页面显示且下单实际支付的金额，最实时。
        # keyTxAmt 是站点缓存的聚合值，可能滞后（实测某游戏缓存 17.0，实际最低挂单 18.4）。
        price = min(p for p, _ in offers)
    elif tx_amt is not None and tx_amt > 0:
        price = tx_amt
    else:
        price = None
    stock = None
    if price is not None:
        stock = next((s for p, s in offers if abs(p - price) < 1e-6), None)

    return {
        "game_id": str(game.get("id") or game_id),
        "app_id": str(game.get("appId") or ""),
        "name": game.get("gameNameCn") or game.get("gameName") or str(game_id),
        "price": price,
        "raw_price": num(game.get("keyPrice")),
        "stock": stock,
        "listings": page.get("totalElements", game.get("keySales")),
        "his_price": num(game.get("hisPrice")),
        "avg_price": num(game.get("keyAveAmt")),
        "ori_price": num(game.get("oriPrice")),
        "basic_flag": game.get("basicFlag"),
    }


# --------------------------------------------------------------------------- 存储


def db() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS samples (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               game_id TEXT NOT NULL,
               ts TEXT NOT NULL,
               price REAL,
               raw_price REAL,
               stock INTEGER,
               listings INTEGER
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_samples ON samples(game_id, ts)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS state (
               game_id TEXT PRIMARY KEY,
               name TEXT,
               notified_price REAL,
               last_price REAL,
               lowest_price REAL,
               lowest_ts TEXT,
               last_ts TEXT
           )"""
    )
    conn.commit()
    return conn


def get_state(conn: sqlite3.Connection, game_id: str) -> dict:
    row = conn.execute("SELECT * FROM state WHERE game_id=?", (game_id,)).fetchone()
    return dict(row) if row else {}


def save_state(conn: sqlite3.Connection, game_id: str, **fields) -> None:
    cur = get_state(conn, game_id)
    fields.setdefault("name", cur.get("name") or "")
    cols = ["game_id", "name", "notified_price", "last_price", "lowest_price", "lowest_ts", "last_ts"]
    merged = {c: fields.get(c, cur.get(c)) for c in cols}
    merged["game_id"] = game_id
    conn.execute(
        """INSERT INTO state (game_id, name, notified_price, last_price, lowest_price, lowest_ts, last_ts)
           VALUES (:game_id, :name, :notified_price, :last_price, :lowest_price, :lowest_ts, :last_ts)
           ON CONFLICT(game_id) DO UPDATE SET
               name=excluded.name, notified_price=excluded.notified_price,
               last_price=excluded.last_price, lowest_price=excluded.lowest_price,
               lowest_ts=excluded.lowest_ts, last_ts=excluded.last_ts""",
        merged,
    )
    conn.commit()


def prune(conn: sqlite3.Connection, days: int) -> None:
    if days and days > 0:
        cutoff = (now_local() - timedelta(days=days)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        conn.commit()


# --------------------------------------------------------------------------- 通知


_TOAST_PS = r"""$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
function Esc($s) { return [System.Security.SecurityElement]::Escape($s) }
$t = Esc $env:STEAMPY_TOAST_TITLE
$m = Esc $env:STEAMPY_TOAST_MSG
$a = ''
if ($env:STEAMPY_TOAST_CLICK) {
  $a = '<actions><action content="' + (Esc $env:STEAMPY_TOAST_LABEL) + '" arguments="' + (Esc $env:STEAMPY_TOAST_CLICK) + '" activationType="protocol"/></actions>'
}
$xml = '<toast><visual><binding template="ToastText02"><text id="1">' + $t + '</text><text id="2">' + $m + '</text></binding></visual>' + $a + '<audio silent="true"/></toast>'
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
"""


def _toast_windows(title: str, message: str, click: str = "") -> None:
    import tempfile

    env = dict(os.environ)
    env["STEAMPY_TOAST_TITLE"] = title[:120]
    env["STEAMPY_TOAST_MSG"] = message[:400]
    env["STEAMPY_TOAST_CLICK"] = click or ""
    env["STEAMPY_TOAST_LABEL"] = "打开 steampy 查看"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    fd, ps_path = tempfile.mkstemp(prefix="steampy_toast_", suffix=".ps1")
    try:
        with os.fdopen(fd, "w", encoding="ascii", errors="replace") as fh:
            fh.write(_TOAST_PS)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", ps_path],
            env=env, capture_output=True, timeout=30, creationflags=flags,
        )
    finally:
        try:
            os.remove(ps_path)
        except OSError:
            pass
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip() or proc.stdout.decode("utf-8", "replace").strip()
        raise RuntimeError(err[:300] or f"powershell exit {proc.returncode}")


def _beep() -> None:
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


def send_email(ncfg: dict, title: str, body: str) -> None:
    import smtplib
    from email.message import EmailMessage

    user = (ncfg.get("user") or "").strip()
    pwd = (ncfg.get("password") or "").strip()
    to = (ncfg.get("to") or user).strip()
    host = (ncfg.get("smtp_host") or "smtp.qq.com").strip()
    port = int(ncfg.get("smtp_port") or 465)
    if not user or not pwd:
        raise RuntimeError("邮箱 user / password 未配置")
    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = user
    msg["To"] = to
    msg.set_content(body)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=25, context=ssl.create_default_context()) as s:
            s.login(user, pwd)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=25) as s:
            s.ehlo()
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
            s.login(user, pwd)
            s.send_message(msg)


def send_webhook(ncfg: dict, title: str, body: str, click: str = "") -> None:
    url = (ncfg.get("url") or "").strip()
    if not url:
        raise RuntimeError("webhook url 未配置")
    low = url.lower()
    text = f"{title}\n{body}"
    headers = {"User-Agent": USER_AGENT}
    if "qyapi.weixin.qq.com" in low:  # 企业微信机器人
        data = json.dumps({"msgtype": "text", "text": {"content": text}}).encode()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    elif "oapi.dingtalk.com" in low:  # 钉钉机器人
        data = json.dumps({"msgtype": "text", "text": {"content": text}}).encode()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    elif "open.feishu.cn" in low or "open.larksuite.com" in low:  # 飞书机器人
        data = json.dumps({"msg_type": "text", "content": {"text": text}}).encode()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    elif "sctapi.ftqq.com" in low or "sc.ftqq.com" in low:  # Server酱
        form = urllib.parse.urlencode({"title": title, "desp": body + (f"\n\n{click}" if click else "")}).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=form, headers=headers, method="POST")
    elif "pushplus" in low:  # PushPlus（微信推送）
        token = (urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("token") or [""])[0].strip()
        if not token:
            raise RuntimeError("PushPlus 地址请填成 https://www.pushplus.plus/send?token=你的token")
        payload = {"token": token, "title": title, "content": body + (f"\n\n{click}" if click else ""), "template": "txt"}
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            "https://www.pushplus.plus/send",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST",
        )
    elif "api.day.app" in low:  # Bark
        payload = {"title": title, "body": body, "group": "steampy"}
        if click:
            payload["url"] = click
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    elif "ntfy" in low:  # ntfy：把主题拼在 URL 末尾即可，如 https://ntfy.sh/mytopic
        topic = urllib.parse.urlparse(url).path.strip("/").split("/")[-1] or "steampy"
        base = f"{urllib.parse.urlparse(url).scheme}://{urllib.parse.urlparse(url).netloc}/"
        payload = {"topic": topic, "title": title, "message": body, "priority": 4}
        if click:
            payload["click"] = click
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base, data=json.dumps(payload).encode(), headers=headers, method="POST")
    else:  # 通用 JSON Webhook
        payload = {"title": title, "message": body, "content": text, "url": click}
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        status, resp_body = resp.status, resp.read()
    if not (200 <= status < 300):
        raise RuntimeError(f"HTTP {status}")
    if "pushplus" in low and resp_body:
        try:
            j = json.loads(resp_body.decode("utf-8"))
            if isinstance(j, dict) and j.get("code") not in (200, None):
                raise RuntimeError(f"PushPlus 返回: {j.get('msg') or j.get('code')}")
        except ValueError:
            pass
    if ("sctapi.ftqq.com" in low or "sc.ftqq.com" in low) and resp_body:
        try:
            j = json.loads(resp_body.decode("utf-8"))
            if isinstance(j, dict) and j.get("code") not in (0, None):
                raise RuntimeError(f"Server酱返回: {j.get('message') or j.get('code')}")
        except ValueError:
            pass


def notify_all(cfg: dict, title: str, body: str, click: str = "") -> tuple[bool, list[str]]:
    """依次尝试已启用的通道。返回 (是否至少一路成功, 错误列表)。"""
    n = cfg.get("notify") or {}
    ok = False
    errors: list[str] = []

    if n.get("desktop") and sys.platform == "win32":
        try:
            _toast_windows(title, body, click)
            ok = True
        except Exception as exc:
            errors.append(f"桌面通知失败: {exc}")
            print(f"   ! 桌面通知失败: {exc}")
        if n.get("sound", True):
            _beep()

    e = n.get("email") or {}
    if e.get("enabled"):
        try:
            send_email(e, title, body + (f"\n\n{click}" if click else ""))
            ok = True
            print("   · 邮件已发送")
        except Exception as exc:
            errors.append(f"邮件失败: {exc}")
            print(f"   ! 邮件失败: {exc}")

    w = dict(n.get("webhook") or {})
    env_url = (os.environ.get("STEAMPY_WEBHOOK_URL") or "").strip()
    if env_url:  # 云端定时任务（如 GitHub Actions）可用环境变量注入推送地址，不写进仓库
        w = {"enabled": True, "url": env_url}
    if w.get("enabled"):
        try:
            send_webhook(w, title, body, click)
            ok = True
            print("   · Webhook 已发送")
        except Exception as exc:
            errors.append(f"Webhook 失败: {exc}")
            print(f"   ! Webhook 失败: {exc}")

    return ok, errors


# --------------------------------------------------------------------------- 提醒判定


def decide(price: float | None, target: float | None, notified: float | None) -> tuple[bool, float | None]:
    """跌破目标价提醒一次；之后只有更低价才再提醒；回到目标价以上后重置。"""
    if price is None or target is None or price > target:
        return False, None
    if notified is None or price < notified:
        return True, price
    return False, notified


# --------------------------------------------------------------------------- 核心检查


def check_game(conn: sqlite3.Connection, cfg: dict, game: dict, dry_run: bool, now: datetime) -> dict:
    """检查单个游戏：取价 → 入库 → 判定 → 推送 → 更新状态。返回摘要。"""
    game_id = str(game["gameId"])
    area = game.get("area") or cfg.get("area") or "cn"
    target = game.get("target")
    display = game.get("name") or game_id
    out = {"name": display, "ok": False, "price": None, "alerted": False, "error": None}

    try:
        q = fetch_quote(
            game_id, area,
            timeout=int(cfg.get("timeout_seconds", 20)),
            retries=int(cfg.get("retries", 3)),
        )
    except Exception as exc:
        out["error"] = str(exc)
        print(f"[{now.strftime('%H:%M:%S')}] {display}: 取价失败 - {exc}")
        return out

    out["ok"] = True
    price: float | None = q["price"]
    name = q["name"] or display
    out["name"] = name
    out["price"] = price
    prev = get_state(conn, game_id)
    prev_price = prev.get("last_price")

    price_txt = "无在售" if price is None else f"¥{price:.2f}"
    delta_txt = ""
    if price is not None and prev_price is not None:
        d = price - float(prev_price)
        if abs(d) >= 0.005:
            delta_txt = f"  {'↑' if d > 0 else '↓'}{abs(d):.2f}"
    target_txt = "未设目标价" if target is None else f"目标 ≤ ¥{float(target):.2f}"
    stock_txt = f"库存 {q['stock']}" if q.get("stock") is not None else "库存 ?"
    hit = price is not None and target is not None and price <= float(target)
    print(
        f"[{now.strftime('%H:%M:%S')}] {name}: {price_txt}{delta_txt}  "
        f"（{stock_txt} / 挂单 {q.get('listings') or '?'}）  {target_txt}"
        f"{'  ✓ 已到价' if hit else ''}"
    )

    should, new_notified = decide(price, float(target) if target is not None else None, prev.get("notified_price"))
    notified = prev.get("notified_price")
    alerted = False
    notify_ok = True

    if not dry_run:
        conn.execute(
            "INSERT INTO samples (game_id, ts, price, raw_price, stock, listings) VALUES (?,?,?,?,?,?)",
            (game_id, now.isoformat(timespec="seconds"), price, q.get("raw_price"), q.get("stock"), q.get("listings")),
        )
        conn.commit()

        if should:
            link = DETAIL_URL.format(area=area, game_id=game_id)
            his = f" · Steam 史低 ¥{q['his_price']:.2f}" if q.get("his_price") else ""
            body = (
                f"{name} 国区 CDKey 最低到手价 ¥{price:.2f}，已到目标价 ¥{float(target):.2f}\n"
                f"库存 {q.get('stock') if q.get('stock') is not None else '?'} · 在售挂单 {q.get('listings') or '?'}{his}\n"
                f"{stamp(now)}"
            )
            ok, errors = notify_all(cfg, f"【到价】{name} ¥{price:.2f}", body, link)
            notify_ok = ok
            if ok:
                notified = new_notified
                alerted = True
                print(f"   → 已触发到价提醒（¥{price:.2f} ≤ ¥{float(target):.2f}）")
            else:
                print("   → 提醒未送达，下次检查会重试")
        else:
            notified = new_notified

        lowest, lowest_ts = prev.get("lowest_price"), prev.get("lowest_ts")
        if price is not None and (lowest is None or price < float(lowest)):
            lowest, lowest_ts = price, now.isoformat(timespec="seconds")
        save_state(
            conn, game_id, name=name, notified_price=notified, last_price=price,
            lowest_price=lowest, lowest_ts=lowest_ts, last_ts=now.isoformat(timespec="seconds"),
        )

    out["alerted"] = alerted
    out["notify_ok"] = notify_ok
    out["name"] = name
    return out


def run_checks(cfg: dict, dry_run: bool = False, on_cycle=None) -> int:
    games = cfg.get("games") or []
    if not games:
        print("还没有监控任何游戏。先运行：\n  python steampy_monitor.py add \"<steampy 游戏 CDKey 页面链接>\" --target 100")
        return 2

    conn = db()
    try:
        if not dry_run:
            prune(conn, int(cfg.get("retention_days", 180)))
        now = now_local()
        failures = []
        for g in games:
            r = check_game(conn, cfg, g, dry_run, now)
            if not r["ok"]:
                failures.append(f"{r['name']}: {r['error']}")
        if failures:
            print(f"[异常] 本轮 {len(failures)}/{len(games)} 个游戏取价失败")
        if on_cycle:
            on_cycle(cfg, failures)
        return 1 if failures and len(failures) == len(games) else 0
    finally:
        conn.close()


# --------------------------------------------------------------------------- 命令实现


def parse_game_ref(ref: str) -> tuple[str, str | None]:
    """从 steampy 链接或纯 gameId 中解析出 (gameId, area)。"""
    ref = ref.strip().strip('"').strip("'")
    if ref.startswith("http"):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(ref).query)
        gid = (q.get("gameId") or q.get("id") or [""])[0]
        area = (q.get("name") or q.get("area") or [""])[0] or None
        if not gid:
            raise SystemExit("链接里没找到 gameId 参数，请复制游戏 CDKey 页面地址栏的完整链接")
        return gid, (area if area in AREAS else None)
    if ref.isdigit() and len(ref) >= 8:
        return ref, None
    raise SystemExit(
        "无法识别的输入。请粘贴 steampy 游戏 CDKey 页面链接（形如 https://steampy.com/cdkDetail?name=cn&gameId=...），"
        "或直接给出 gameId"
    )


def cmd_add(args) -> int:
    cfg = load_config()
    gid, area = parse_game_ref(args.ref)
    print(f"[查询] gameId={gid} area={args.area or area or cfg.get('area', 'cn')} ...")
    q = fetch_quote(gid, args.area or area or cfg.get("area", "cn"))
    print(f"  游戏: {q['name']}（appId {q['app_id']}）")
    price_txt = "无在售" if q["price"] is None else f"¥{q['price']:.2f}"
    print(f"  当前最低到手价: {price_txt}")
    if q.get("stock") is not None:
        print(f"  最低价库存: {q['stock']} · 在售挂单: {q.get('listings')}")
    target = args.target
    if target is None:
        target = q["price"]
        if target is not None:
            target = round(target * 0.95, 2)
            print(f"  未指定 --target，默认按当前价的 95% 设为 ¥{target:.2f}（可稍后用 --target 重设）")
    games = cfg.setdefault("games", [])
    for g in games:
        if str(g.get("gameId")) == str(gid):
            g["name"] = args.name or q["name"]
            if target is not None:
                g["target"] = target
            save_config(cfg)
            print(f"[更新] 已在监控列表中，目标价 ¥{g.get('target')}")
            return 0
    entry = {"name": args.name or q["name"], "gameId": str(gid)}
    if target is not None:
        entry["target"] = target
    games.append(entry)
    save_config(cfg)
    print(f"[添加] {entry['name']} 目标价 ¥{entry.get('target')}，已写入 {CONFIG_FILE.name}")
    print("现在可以运行:  python steampy_monitor.py once   或   python steampy_monitor.py run")
    return 0


def cmd_list(args) -> int:
    cfg = load_config(create=False)
    games = cfg.get("games") or []
    if not games:
        print("（监控列表为空）")
        return 0
    conn = db()
    try:
        print(pad("名称", 26) + pad("gameId", 26) + pad("目标价", 10) + pad("最新价", 10) + pad("历史最低", 10) + "最近检查")
        for g in games:
            gid = str(g["gameId"])
            st = get_state(conn, gid)
            tgt = f"¥{float(g['target']):.2f}" if g.get("target") is not None else "—"
            last = f"¥{st['last_price']:.2f}" if st.get("last_price") is not None else "—"
            low = f"¥{st['lowest_price']:.2f}" if st.get("lowest_price") is not None else "—"
            lt = (st.get("last_ts") or "")[:16].replace("T", " ") or "未检查"
            print(pad(g.get("name", gid), 26) + pad(gid, 26) + pad(tgt, 10) + pad(last, 10) + pad(low, 10) + lt)
    finally:
        conn.close()
    return 0


def cmd_remove(args) -> int:
    cfg = load_config(create=False)
    key = args.key.strip()
    games = cfg.get("games") or []
    kept = [g for g in games if str(g.get("gameId")) != key and key.lower() not in str(g.get("name", "")).lower()]
    if len(kept) == len(games):
        print(f"没找到匹配 '{key}' 的监控项")
        return 1
    cfg["games"] = kept
    save_config(cfg)
    print(f"已移除 {len(games) - len(kept)} 项")
    return 0


def cmd_history(args) -> int:
    cfg = load_config(create=False)
    conn = db()
    try:
        games = cfg.get("games") or []
        if not games:
            print("（监控列表为空）")
            return 0
        limit = max(1, args.limit)
        for g in games:
            gid = str(g["gameId"])
            st = get_state(conn, gid)
            agg = conn.execute(
                "SELECT COUNT(price) n, MIN(price) lo, MAX(price) hi FROM samples WHERE game_id=? AND price IS NOT NULL",
                (gid,),
            ).fetchone()
            print(f"\n{g.get('name', gid)}  ({gid})")
            if not agg or not agg["n"]:
                print("  暂无采样")
                continue
            latest = f"¥{st['last_price']:.2f}" if st.get("last_price") is not None else "—"
            print(f"  样本 {agg['n']} 条 | 历史最低 ¥{agg['lo']:.2f} | 最高 ¥{agg['hi']:.2f} | 最新 {latest}")
            rows = conn.execute(
                "SELECT ts, price, stock FROM samples WHERE game_id=? ORDER BY id DESC LIMIT ?", (gid, limit)
            ).fetchall()
            for r in reversed(rows):
                p = f"¥{r['price']:.2f}" if r["price"] is not None else "无在售"
                s = f"库存 {r['stock']}" if r["stock"] is not None else ""
                print(f"    {r['ts'][:16].replace('T', ' ')}   {p:<9} {s}")
    finally:
        conn.close()
    return 0


def cmd_test_notify(args) -> int:
    cfg = load_config(create=False)
    n = cfg.get("notify") or {}
    enabled = []
    if n.get("desktop"):
        enabled.append("桌面通知")
    if (n.get("email") or {}).get("enabled"):
        enabled.append("邮件")
    if (n.get("webhook") or {}).get("enabled"):
        enabled.append("Webhook")
    print("已启用通道: " + ("、".join(enabled) if enabled else "无（仅控制台输出）"))
    ok, errors = notify_all(cfg, "SteamPY 价格监控 · 测试通知", "如果你看到这条消息，说明通知通道工作正常。")
    print("结果:", "成功" if ok else "失败")
    if errors:
        for e in errors:
            print("  -", e)
    return 0 if ok else 1


def save_webhook_local(enabled: bool, url: str) -> None:
    """推送地址写进 config.local.json（不进 Git），避免密钥/主题被提交到仓库。"""
    data = {}
    if LOCAL_CONFIG_FILE.exists():
        try:
            data = json.loads(LOCAL_CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data.setdefault("notify", {})["webhook"] = {"enabled": enabled, "url": url}
    LOCAL_CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cmd_set_push(args) -> int:
    cfg = load_config()
    n = cfg.setdefault("notify", {}).setdefault("webhook", {})
    if args.off:
        n["enabled"], n["url"] = False, ""
        save_webhook_local(False, "")
        print("已关闭 Webhook 推送")
        return 0
    url = (args.url or "").strip()
    if not url.startswith("http"):
        raise SystemExit("请提供推送地址，例如：\n  Bark(iOS):        https://api.day.app/你的key\n  PushPlus(微信):   https://www.pushplus.plus/send?token=你的token\n  企业微信机器人:   https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx\n  钉钉机器人:       https://oapi.dingtalk.com/robot/send?access_token=xxx\n  飞书机器人:       https://open.feishu.cn/open-apis/bot/v2/hook/xxx\n  ntfy:             https://ntfy.sh/你的主题")
    n["enabled"], n["url"] = True, url
    save_webhook_local(True, url)
    print(f"已配置 Webhook 推送: {url[:48]}{'...' if len(url) > 48 else ''}")
    print("正在发送测试消息 ...")
    try:
        send_webhook(n, "SteamPY 价格监控 · 测试通知", "如果你在手机上看到这条消息，说明推送已打通。")
        print("测试推送成功，手机上应该已经收到。")
        return 0
    except Exception as exc:
        print(f"测试推送失败: {exc}")
        print("请检查地址是否完整/正确，修好后可再跑一次 test-notify。")
        return 1


def cmd_once(args) -> int:
    cfg = load_config()
    return run_checks(cfg, dry_run=args.dry_run)


def cmd_run(args) -> int:
    cfg = load_config()
    if args.dry_run:
        return run_checks(cfg, dry_run=True)
    interval = max(5, int(args.interval or cfg.get("interval_seconds") or 300))
    jitter = max(0, int(cfg.get("jitter_seconds") or 0))
    print(f"[启动] 共 {len(cfg.get('games') or [])} 个游戏，轮询间隔 {interval}s（±{jitter}s）。Ctrl+C 退出。")
    failure_since: datetime | None = None
    failure_alerted = False

    def after_cycle(c: dict, failures: list[str]):
        nonlocal failure_since, failure_alerted
        if failures:
            if failure_since is None:
                failure_since = now_local()
            limit = timedelta(minutes=float(c.get("failure_alert_minutes") or 30))
            if not failure_alerted and now_local() - failure_since >= limit:
                ok, _ = notify_all(c, "SteamPY 监控异常", "连续取价失败：\n" + "\n".join(failures))
                if ok:
                    failure_alerted = True
        elif failure_since is not None:
            if failure_alerted:
                notify_all(c, "SteamPY 监控已恢复", "取价恢复正常。")
            failure_since = None
            failure_alerted = False

    try:
        done = 0
        while True:
            run_checks(cfg, dry_run=False, on_cycle=after_cycle)
            done += 1
            if args.cycles and done >= args.cycles:
                print(f"[结束] 已完成 {done} 轮检查")
                return 0
            cfg = load_config(create=False)  # 每轮重读配置，改目标价/加减游戏无需重启
            wait = interval + (random.uniform(-jitter, jitter) if jitter else 0)
            print(f"[等待] 下一轮约 {int(max(5, wait))} 秒后 ...")
            time.sleep(max(5, wait))
    except KeyboardInterrupt:
        print("\n[退出] 已停止监控")
        return 0


# --------------------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="steampy_monitor",
        description="SteamPY CDKey 最低到手价监控（免登录，纯标准库）",
    )
    sub = p.add_subparsers(dest="cmd")

    a = sub.add_parser("add", help="添加/更新一个监控游戏")
    a.add_argument("ref", help="steampy 游戏 CDKey 页面链接，或 gameId")
    a.add_argument("--name", help="备注名（默认取接口返回的中文名）")
    a.add_argument("--target", type=float, help="目标价：最低到手价 ≤ 该值时提醒")
    a.add_argument("--area", choices=AREAS, help="区域，默认 cn")
    a.set_defaults(func=cmd_add)

    l = sub.add_parser("list", help="查看监控列表与最新状态")
    l.set_defaults(func=cmd_list)

    r = sub.add_parser("remove", help="移除监控项")
    r.add_argument("key", help="gameId 或名称关键字")
    r.set_defaults(func=cmd_remove)

    o = sub.add_parser("once", help="检查一次")
    o.add_argument("--dry-run", action="store_true", help="只看价，不写库不推送")
    o.set_defaults(func=cmd_once)

    run = sub.add_parser("run", help="常驻轮询（默认）")
    run.add_argument("--interval", type=int, help="轮询间隔秒数（覆盖配置）")
    run.add_argument("--cycles", type=int, default=0, help="只跑 N 轮后退出（0 = 一直运行）")
    run.add_argument("--dry-run", action="store_true", help="只看价，不写库不推送")
    run.set_defaults(func=cmd_run)

    h = sub.add_parser("history", help="查看价格历史")
    h.add_argument("limit", nargs="?", type=int, default=12, help="每个游戏显示最近多少条")
    h.set_defaults(func=cmd_history)

    t = sub.add_parser("test-notify", help="测试通知通道")
    t.set_defaults(func=cmd_test_notify)

    sp = sub.add_parser("set-push", help="一键配置手机推送（Bark / PushPlus / 企业微信 / 钉钉 / 飞书 / Server酱 / ntfy）")
    sp.add_argument("url", nargs="?", default="", help="推送地址（Bark、PushPlus 等）")
    sp.add_argument("--off", action="store_true", help="关闭 Webhook 推送")
    sp.set_defaults(func=cmd_set_push)
    return p


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args()
    if not getattr(args, "func", None):
        args = parser.parse_args(["run"])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
