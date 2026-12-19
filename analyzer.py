#!/usr/bin/env python3
"""余额差分仪 · Steam 余额差深度校验器（只读分析工具）。

在 SteamDT 公共榜单候选的基础上，逐件做三项实时校验：
1. Buff 实时最低价（公开卖单接口，可选携带本地登录信息）
2. Steam 卖单墙厚度 / 卖压（Steam 市场 orderbook 接口）
3. Steam 30 天历史成交稳定性（CV / R² / 趋势，需要 Steam 登录信息）

约束：
- 不登录 Steam 交易、不访问 Buff 下单/锁单接口、不发送任何写请求。
- 登录信息只从本地 .secrets 文件读取，不写入日志/报告/JSON。
- 仅依赖 Python 标准库。
- 部分算法与请求格式参考 AetherSwap（GPLv3）；稳定性模型沿用其 30 天分析口径。

免责声明：仅为数据整理与学习研究，不构成投资建议；饰品价格波动和平台风控风险自负。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import html
import json
import math
import os
import random
import re
import socket
import sqlite3
import statistics
import sys
import time
import webbrowser
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

import secret_store

ROOT = Path(__file__).resolve().parent
SECRETS = ROOT / ".secrets"
DEFAULT_OUT = ROOT / "output"

STEAMDT_API = "https://www.steamdt.com/api/user/ranking/v1/hanging-knife"
BUFF_SELL_API = "https://buff.163.com/api/market/goods/sell_order"
STEAM_ORDERBOOK_API = "https://steamcommunity.com/market/orderbook"
STEAM_HISTORY_API = "https://steamcommunity.com/market/pricehistory/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
STEAM_FEE_FACTOR = 1.15  # Steam 成交后到手余额 ≈ 售价 / 1.15
USD_TO_CNY = 7.2

# Steam 订单簿返回的 eCurrency 代码 → 币种代码（不同地区/代理出口可能返回不同币种）
STEAM_CURRENCY_CODES = {
    1: "USD", 2: "GBP", 3: "EUR", 4: "CHF", 5: "RUB", 6: "PLN", 7: "BRL", 8: "JPY",
    9: "NOK", 10: "IDR", 11: "MYR", 12: "PHP", 13: "SGD", 14: "THB", 15: "VND",
    16: "KRW", 17: "TRY", 18: "UAH", 19: "MXN", 20: "CAD", 21: "AUD", 22: "NZD",
    23: "CNY", 24: "INR", 25: "CLP", 26: "PEN", 27: "COP", 28: "ZAR", 29: "HKD",
    30: "TWD", 31: "SAR", 32: "AED",
}
# 离线兜底汇率（1 单位外币 ≈ 多少人民币）；联网成功时优先使用实时汇率
FALLBACK_CNY_RATES = {
    "CNY": 1.0, "USD": 7.2, "GBP": 9.1, "EUR": 7.8, "CHF": 8.1, "RUB": 0.09,
    "PLN": 1.8, "BRL": 1.3, "JPY": 0.048, "NOK": 0.66, "IDR": 0.00045, "MYR": 1.62,
    "PHP": 0.125, "SGD": 5.6, "THB": 0.21, "VND": 0.00028, "KRW": 0.0052,
    "TRY": 0.21, "UAH": 0.17, "MXN": 0.39, "CAD": 5.2, "AUD": 4.7, "NZD": 4.1,
    "INR": 0.086, "CLP": 0.0076, "PEN": 1.95, "COP": 0.0018, "ZAR": 0.4,
    "SAR": 1.92, "AED": 1.96,
}

# 稳定性模型默认值（沿用 AetherSwap analysis/stability.py）
CV_STABLE = 0.05
MIN_TRADES = 5
MIN_DAILY_TRADES = 5
TRIM_RATIO = 0.1
SLOPE_DAYS = 7
SLOPE_DOWN_THRESHOLD = -0.5
R2_TREND_THRESHOLD = 0.6
STATUS_STABLE, STATUS_RISING, STATUS_FALLING, STATUS_CHAOS, STATUS_UNKNOWN = (
    "STABLE", "RISING", "FALLING", "CHAOS", "UNKNOWN",
)

# 综合评分参数（0-100 分，权重合计 100）
SCORE_ROI_FULL = 35.0      # 预计利润率达到 35% 时利润率得分满分
SCORE_CV_BEST = 0.02       # CV <= 0.02 时价格稳定性得分满分
SCORE_CV_WORST = 0.20      # CV >= 0.20 时价格稳定性得分零分
SCORE_VOL_MIN = 30         # 月成交量 <= 30 笔时成交量得分零分
SCORE_VOL_FULL = 1000      # 月成交量 >= 1000 笔时成交量得分满分
GRADE_LABELS = {
    "S": "S级·优先关注",
    "A": "A级·值得关注",
    "B": "B级·可以看看",
    "C": "C级·谨慎考虑",
    "D": "D级·暂不建议",
    "—": "数据不足",
}
STATUS_CN = {
    "STABLE": "稳定", "RISING": "上涨", "FALLING": "下跌", "CHAOS": "震荡", "UNKNOWN": "未知",
}


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------

def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _make_timestamp() -> str:
    raw = str(int(time.time() * 1000))
    truncated = raw[:12]
    check_digit = sum(int(d) for d in truncated) % 10
    return truncated + str(check_digit)


def _proxy_reachable(port: int = 7897) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.8):
            return True
    except OSError:
        return False


def _resolve_proxy(raw: str, no_proxy: bool) -> str:
    if no_proxy:
        return ""
    if raw:
        return raw.strip()
    if _proxy_reachable(7897):
        return "http://127.0.0.1:7897"
    env_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    return env_proxy.strip()


def _load_cookie(path: Path) -> str:
    """读取本地登录凭证；自动兼容 DPAPI 加密文件与旧版明文文件。"""
    try:
        if path.exists():
            text = secret_store.read_secret(path)
            return text if "=" in text else ""
    except Exception:  # noqa: BLE001
        pass
    return ""


def _cookie_names(cookie: str) -> List[str]:
    return [p.split("=", 1)[0].strip() for p in cookie.split("; ") if "=" in p]


def _read_gzip_or_text(resp) -> str:
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    try:
        if "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            raw = zlib.decompress(raw)
    except (OSError, zlib.error):
        pass
    charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def http_request(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    method: str = "GET",
    timeout: float = 20.0,
    attempts: int = 3,
    proxy: str = "",
    retry_codes: Tuple[int, ...] = (429, 500, 502, 503, 504),
    backoff: float = 2.0,
) -> Tuple[int, str, Dict[str, str]]:
    """Return (status, text, headers). status=0 means network failure."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers:
        hdrs.update(headers)
    opener = (
        build_opener(ProxyHandler({"http": proxy, "https": proxy}))
        if proxy
        else build_opener()
    )
    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            req = Request(url, data=data, headers=hdrs, method=method)
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, _read_gzip_or_text(resp), dict(resp.headers)
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            last_error = f"HTTP {exc.code}"
            if exc.code in retry_codes and attempt < attempts:
                wait = backoff * attempt + random.uniform(0, 0.5)
                print(f"    [重试] {last_error}，{wait:.1f} 秒后重试（{attempt}/{attempts}）")
                time.sleep(wait)
                continue
            return exc.code, body, dict(exc.headers or {})
        except (URLError, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < attempts:
                wait = backoff * attempt + random.uniform(0, 0.5)
                print(f"    [重试] {last_error[:80]}，{wait:.1f} 秒后重试（{attempt}/{attempts}）")
                time.sleep(wait)
                continue
    return 0, "", {"error": last_error or "网络请求失败"}


# --------------------------------------------------------------------------
# 一、SteamDT 公共榜单候选
# --------------------------------------------------------------------------

def fetch_steamdt_page(
    page: int, page_size: int, *, min_price: float, max_price: float,
    min_volume: int, timeout: float, proxy: str,
) -> List[Dict[str, Any]]:
    opener = (
        build_opener(ProxyHandler({"http": proxy, "https": proxy}))
        if proxy
        else build_opener()
    )
    last_error = ""
    for attempt in range(1, 4):
        timestamp = _make_timestamp()
        payload = {
            "page": page,
            "pageSize": page_size,
            "type": "swap",
            "wantToGet": "STEAM_BALANCE",
            "purchasePlan": "",
            "salePlan": "STEAM_SELL_PRICE",
            "minSellPrice": str(min_price),
            "maxSellPrice": int(max_price),
            "minTransactionCount": str(min_volume),
            "platformList": ["BUFF"],
            "timestamp": timestamp,
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Language": "zh_CN",
            "X-App-Version": "1.0.0",
            "X-Currency": "CNY",
            "X-Device": "1",
            "Origin": "https://www.steamdt.com",
            "Referer": "https://www.steamdt.com/hanging",
            "User-Agent": USER_AGENT,
            "Access-Token": "undefined",
        }
        req = Request(f"{STEAMDT_API}?timestamp={timestamp}", data=body, headers=headers, method="POST")
        try:
            resp = opener.open(req, timeout=timeout)
            with resp:
                result = json.loads(_read_gzip_or_text(resp))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            result = {"success": False}
        if result.get("success"):
            data = result.get("data")
            return data if isinstance(data, list) else []
        error_code = result.get("errorCode")
        last_error = last_error or result.get("errorMsg") or result.get("message") or "SteamDT 返回失败"
        if attempt == 3 or error_code not in {100, 108}:
            break
        time.sleep(1.0 * attempt + random.uniform(0, 0.4))
    raise RuntimeError(f"SteamDT 请求失败: {last_error}")


def parse_items(raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for item in raw_items:
        platforms = item.get("platformList") or []
        buff = next((p for p in platforms if p.get("platformEnum") == "BUFF"), None)
        if buff:
            cost = _to_float(buff.get("price", item.get("platformPrice")))
            link = buff.get("linkUrl", "") or ""
            sell_ratio = _to_float(buff.get("sellRate"))
        else:
            cost = _to_float(item.get("platformPrice"))
            link = ""
            sell_ratio = 0.0
        if sell_ratio <= 0:
            sell_ratio = _to_float(item.get("sellRate"))
        steam_price = _to_float(item.get("steamPrice"))
        volume = _to_int(item.get("transactionCount"))
        name_cn = str(item.get("name") or item.get("marketHashName") or "").strip()
        market_hash_name = str(item.get("marketHashName") or name_cn).strip()
        if not name_cn or cost <= 1e-9 or sell_ratio <= 1e-9:
            continue
        net_balance = cost / sell_ratio
        profit = net_balance - cost
        roi = profit / cost if cost > 0 else 0.0
        m = re.search(r"/goods/(\d+)", link or "")
        goods_id = int(m.group(1)) if m else 0
        rows.append({
            "name": name_cn,
            "market_hash_name": market_hash_name,
            "cost_cny": round(cost, 2),
            "steam_price_cny": round(steam_price, 2),
            "net_balance_cny": round(net_balance, 2),
            "balance_ratio": round(sell_ratio, 4),
            "discount_pct": round((1.0 - sell_ratio) * 100, 2),
            "profit_cny": round(profit, 2),
            "roi_pct": round(roi * 100, 2),
            "volume": volume,
            "goods_id": goods_id,
            "buff_link": link,
            "steam_link": str(item.get("steamLink") or ""),
            "update_time": str(item.get("updateTime", "")),
        })
    return rows


def deduplicate(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for row in rows:
        key = row["market_hash_name"].casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def apply_filters(
    rows: List[Dict[str, Any]], *, max_ratio: float, min_volume: int,
    min_price: float, max_price: float, exclude_keywords: List[str], sort_by: str,
    weight_profit: float = 40.0, weight_cv: float = 35.0, weight_volume: float = 25.0,
) -> List[Dict[str, Any]]:
    keywords = [k.strip().lower() for k in exclude_keywords if k.strip()]
    out = []
    for row in rows:
        if row["balance_ratio"] > max_ratio:
            continue
        if row["volume"] < min_volume:
            continue
        if row["cost_cny"] < min_price or row["cost_cny"] > max_price:
            continue
        haystack = (row["name"] + " " + row["market_hash_name"]).lower()
        if any(k in haystack for k in keywords):
            continue
        # 深度校验名额有限，先用榜单数据算一个“粗评分”决定校验顺序：
        # 利润率按榜单余额比估算，成交量取榜单 30 天成交量；CV 要实时查，粗排阶段不参与。
        rough_roi = (1.0 / row["balance_ratio"] - 1.0) * 100.0 if row["balance_ratio"] > 0 else 0.0
        p = score_profit_component(rough_roi) or 0.0
        v = score_volume_component(row["volume"]) or 0.0
        denom = weight_profit + weight_volume if (weight_profit + weight_volume) > 0 else 60.0
        row["rough_score"] = round((p * weight_profit + v * weight_volume) / denom, 1)
        out.append(row)
    if sort_by == "profit":
        out.sort(key=lambda r: (r["profit_cny"], r["volume"]), reverse=True)
    elif sort_by == "roi":
        out.sort(key=lambda r: (r["roi_pct"], r["volume"]), reverse=True)
    elif sort_by == "volume":
        out.sort(key=lambda r: (r["volume"], -r["balance_ratio"]), reverse=True)
    elif sort_by == "ratio":
        out.sort(key=lambda r: (r["balance_ratio"], -r["volume"]))
    else:  # rough：按利润率+成交量粗评分排序
        out.sort(key=lambda r: (r.get("rough_score", 0), r["volume"]), reverse=True)
    return out


# --------------------------------------------------------------------------
# 二、Buff 实时最低价
# --------------------------------------------------------------------------

def fetch_buff_live(goods_id: int, cookie: str, timeout: float, proxy: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if goods_id <= 0:
        return None, "缺少 Buff goods_id"
    query = urlencode({
        "game": "csgo",
        "goods_id": goods_id,
        "page_num": 1,
        "page_size": 10,
        "sort_by": "default",
    })
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": f"https://buff.163.com/goods/{goods_id}?from=market",
        "User-Agent": USER_AGENT,
    }
    if cookie:
        headers["Cookie"] = cookie
    status, text, _ = http_request(
        f"{BUFF_SELL_API}?{query}", headers=headers, timeout=timeout,
        attempts=2, proxy=proxy, backoff=1.5,
    )
    if status != 200:
        return None, f"Buff 接口 HTTP {status}" if status else "Buff 网络请求失败"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "Buff 返回非 JSON（可能触发风控）"
    if str(data.get("code")) != "OK":
        msg = data.get("error") or data.get("msg") or data.get("message") or "未知错误"
        return None, f"Buff 接口返回失败: {msg}"
    payload = data.get("data") or {}
    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        return None, "Buff 当前没有在售卖单"
    prices: List[float] = []
    for it in items:
        price = _to_float((it or {}).get("price"))
        if price > 0:
            prices.append(price)
    if not prices:
        return None, "Buff 卖单价格无法解析"
    lowest = min(prices)
    lowest_count = sum(1 for p in prices if abs(p - lowest) < 1e-9)
    level_count: Dict[float, int] = defaultdict(int)
    for p in prices:
        level_count[round(p, 2)] += 1
    top_levels = [
        {"price": p, "count": c}
        for p, c in sorted(level_count.items())[:5]
    ]
    return {
        "lowest_price": round(lowest, 2),
        "lowest_count_page": lowest_count,
        "total_listings": _to_int(payload.get("total_count"), len(items)),
        "page_items": len(items),
        "top_levels": top_levels,
    }, None


# --------------------------------------------------------------------------
# 三、Steam 卖单墙（订单簿）
# --------------------------------------------------------------------------

def _find_orderbook(obj: Any) -> Optional[Dict[str, Any]]:
    if isinstance(obj, dict):
        if "rgCompactSellOrders" in obj or "amtMinSellOrder" in obj:
            return obj
        for value in obj.values():
            found = _find_orderbook(value)
            if found is not None:
                return found
    return None


def fetch_fx_rates(timeout: float, proxy: str) -> Dict[str, float]:
    """联网获取以人民币为基准的汇率（1 单位外币 ≈ 多少人民币）；失败返回空字典，改用离线兜底汇率。"""
    url = "https://open.er-api.com/v6/latest/CNY"
    try:
        status, text, _ = http_request(
            url, headers={"Accept": "application/json"},
            timeout=min(timeout, 10.0), attempts=1, proxy=proxy, backoff=1.0,
        )
        if status != 200:
            return {}
        data = json.loads(text)
        out: Dict[str, float] = {}
        for code, val in (data.get("rates") or {}).items():
            try:
                v = float(val)
            except (TypeError, ValueError):
                continue
            if v > 0:
                out[str(code).upper()] = 1.0 / v
        return out
    except Exception:
        return {}


def fetch_steam_orderbook(
    market_hash_name: str, cookie: str, timeout: float, proxy: str,
    usd_to_cny: float = USD_TO_CNY, fx_rates: Optional[Dict[str, float]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    qp = json.dumps([730, market_hash_name], ensure_ascii=False, separators=(",", ":"))
    url = f"{STEAM_ORDERBOOK_API}?{urlencode({'q': 'Load', 'qp': qp})}"
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://steamcommunity.com/market/listings/730/" + quote(market_hash_name, safe=""),
        "X-Requested-With": "XMLHttpRequest",
        "x-valve-request-type": "queryAction",
        "User-Agent": USER_AGENT,
    }
    if cookie:
        headers["Cookie"] = cookie
    status, text, _ = http_request(
        url, headers=headers, timeout=timeout, attempts=3, proxy=proxy, backoff=2.0,
    )
    if status == 429:
        return None, "Steam 限流（HTTP 429），请稍后再试"
    if status != 200:
        return None, f"Steam 订单簿接口 HTTP {status}" if status else "Steam 订单簿网络请求失败"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "Steam 订单簿返回非 JSON"
    orderbook = _find_orderbook(data)
    if not orderbook:
        return None, "Steam 订单簿数据缺失（可能被风控或暂无寄售）"
    currency = _to_int(orderbook.get("eCurrency"), 0)
    code = STEAM_CURRENCY_CODES.get(currency)
    if not code:
        return None, f"Steam 账户币种暂不支持（eCurrency={currency}）"
    if code == "CNY":
        rate = 1.0
    elif code == "USD":
        rate = (fx_rates or {}).get("USD") or usd_to_cny
    else:
        rate = (fx_rates or {}).get(code) or FALLBACK_CNY_RATES.get(code)
    if not rate:
        return None, f"Steam 账户币种暂不支持（eCurrency={currency} / {code}）"
    raw = orderbook.get("rgCompactSellOrders") or []
    orders: List[Tuple[float, int]] = []
    if isinstance(raw, list):
        for i in range(0, len(raw) - 1, 2):
            try:
                cents = int(raw[i])
                vol = int(raw[i + 1])
            except (ValueError, TypeError):
                continue
            price = (cents / 100.0) * rate
            if price > 0 and vol > 0:
                orders.append((round(price, 2), vol))
    orders.sort(key=lambda x: x[0])
    if not orders:
        return None, "Steam 卖单图为空（当前无寄售或返回不完整）"
    lowest = orders[0][0]
    raw_lowest = orderbook.get("amtMinSellOrder")
    if raw_lowest is not None:
        try:
            converted = (int(raw_lowest) / 100.0) * rate
            if converted > 0:
                lowest = round(converted, 2)
        except (ValueError, TypeError):
            pass
    return {"orders": orders, "lowest_price": lowest, "currency": code}, None


def _dynamic_thresholds(price: float) -> Tuple[float, float]:
    """断层判定阈值：绝对金额与相对比例取较大值（沿用 AetherSwap）。"""
    if price < 5.0:
        return 0.10, 0.08
    if price < 20.0:
        return 0.30, 0.05
    if price < 100.0:
        return 1.0, 0.03
    if price < 500.0:
        return 5.0, 0.02
    return 10.0, 0.015


def compute_smart_list_price(
    sell_orders: List[Tuple[float, int]], *,
    wall_volume_threshold: int = 20, max_ignore_volume: int = 4,
    min_lowest_tier_volume: int = 3, min_step: float = 0.01, min_floor_price: float = 0.03,
) -> Tuple[Optional[float], str]:
    """智能挂单价：跳过极小首档，找到累计量达到墙阈值的位置，遇断层则跳档（沿用 AetherSwap）。"""
    if not sell_orders:
        return None, "无卖单数据"
    orders = sorted(sell_orders, key=lambda x: x[0])
    lowest_price = orders[0][0]
    # 最多跳过前几档极小挂单，但至少保留 5 档，避免薄订单簿被全部剥光。
    while len(orders) > 5 and orders[0][1] <= min_lowest_tier_volume:
        orders = orders[1:]
    if not orders:
        return None, "无卖单数据"
    wall_index = len(orders) - 1
    cumulative = 0
    for i, (_price, count) in enumerate(orders):
        cumulative += count
        if cumulative >= wall_volume_threshold:
            wall_index = i
            break
    scope = orders[: wall_index + 1]
    if len(scope) < 2:
        final = max(min_floor_price, scope[0][0] - min_step)
        return round(final, 2), "单档无断层"
    final_price = scope[0][0] - min_step
    reason = "常规压价"
    current_ignore_vol = 0
    for i in range(len(scope) - 1):
        p_curr, c_curr = scope[i]
        p_next, _ = scope[i + 1]
        current_ignore_vol += c_curr
        if current_ignore_vol > max_ignore_volume:
            reason = "阻挡量超阈值停"
            break
        gap_abs, gap_rel = _dynamic_thresholds(p_curr)
        if (p_next - p_curr) > max(gap_abs, p_curr * gap_rel):
            final_price = p_next - min_step
            reason = f"断层跳跃({p_curr:.2f}→{p_next:.2f})"
    final = max(min_floor_price, final_price)
    if lowest_price > 0 and final > lowest_price * 1.5:
        return round(lowest_price, 2), "薄订单簿回退最低售价"
    return round(final, 2), reason


def compute_sell_pressure_from_orders(
    sell_orders: List[Tuple[float, int]], reference_volume: int, n_orders: int = 5,
) -> Optional[float]:
    """卖压 = 最低 n 档挂单总量 / 参考成交量；若前几档之后有明显断层且墙量不大则打折（沿用 AetherSwap）。"""
    if reference_volume <= 0 or not sell_orders:
        return None
    target = sorted(sell_orders, key=lambda x: x[0])[:n_orders]
    total_vol = sum(vol for _, vol in target)
    base_pressure = total_vol / reference_volume
    if len(target) < 2:
        return round(base_pressure, 4)
    current_vol = 0
    wall_vol = 0
    for i in range(len(target) - 1):
        p_curr, c_curr = target[i]
        p_next, _ = target[i + 1]
        current_vol += c_curr
        gap_abs, gap_rel = _dynamic_thresholds(p_curr)
        if (p_next - p_curr) > max(gap_abs, p_curr * gap_rel):
            wall_vol = current_vol
            break
    if wall_vol > 0 and wall_vol <= max(3, reference_volume * 0.15):
        return round(base_pressure * 0.4, 4)
    return round(base_pressure, 4)


def summarize_orderbook(
    orders: List[Tuple[float, int]], reference_volume: int, wall_volume: int,
) -> Dict[str, Any]:
    sorted_orders = sorted(orders, key=lambda x: x[0])
    total_volume = sum(v for _, v in sorted_orders)
    top5 = sorted_orders[:5]
    top5_volume = sum(v for _, v in top5)
    cum = 0
    wall_price = sorted_orders[-1][0]
    wall_cum = total_volume
    wall_tiers = len(sorted_orders)
    wall_reached = False
    for i, (price, vol) in enumerate(sorted_orders):
        cum += vol
        if cum >= wall_volume:
            wall_price, wall_cum, wall_tiers, wall_reached = price, cum, i + 1, True
            break
    smart_price, smart_reason = compute_smart_list_price(
        sorted_orders, wall_volume_threshold=wall_volume, max_ignore_volume=4,
    )
    pressure = compute_sell_pressure_from_orders(sorted_orders, reference_volume, 5)
    return {
        "tiers": len(sorted_orders),
        "total_volume": total_volume,
        "top5_volume": top5_volume,
        "top5_share_pct": round(top5_volume / total_volume * 100, 1) if total_volume else None,
        "sell_pressure": pressure,
        "wall_price": round(wall_price, 2),
        "wall_cum_volume": wall_cum,
        "wall_tiers": wall_tiers,
        "wall_reached": wall_reached,
        "smart_price": smart_price,
        "smart_price_reason": smart_reason,
        "best_sell_price": round(sorted_orders[0][0], 2),
    }


# --------------------------------------------------------------------------
# 四、30 天历史稳定性（CV / R²）
# --------------------------------------------------------------------------

_STEAM_HISTORY_RE = re.compile(
    r"^\s*(?P<stamp>[A-Za-z]{3}\s+\d{1,2}\s+\d{4}\s+\d{1,2})(?:\s*:\s*(?P<offset>[+-]\d{1,4}))?\s*$"
)
_STEAM_HISTORY_FMT = "%b %d %Y %H"


def _parse_offset(raw: Optional[str]) -> timezone:
    if not raw:
        return timezone.utc
    sign = 1 if raw[0] == "+" else -1
    digits = raw[1:]
    try:
        if len(digits) <= 2:
            hours, minutes = int(digits), 0
        elif len(digits) in (3, 4):
            hours, minutes = int(digits[:-2]), int(digits[-2:])
        else:
            return timezone.utc
    except ValueError:
        return timezone.utc
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def parse_steam_history_date(date_str: Any) -> Optional[datetime]:
    try:
        m = _STEAM_HISTORY_RE.fullmatch(str(date_str))
        if not m:
            return None
        tz = _parse_offset(m.group("offset"))
        parsed = datetime.strptime(m.group("stamp"), _STEAM_HISTORY_FMT)
        return parsed.replace(tzinfo=tz).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _percentile(sorted_arr: List[float], p: float) -> float:
    n = len(sorted_arr)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_arr[0]
    pos = (n - 1) * p / 100.0
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_arr[lo] * (1 - frac) + sorted_arr[hi] * frac


def _iqr_bounds(prices: List[float]) -> Tuple[float, float]:
    if not prices or len(prices) < 3:
        return float("-inf"), float("inf")
    sp = sorted(prices)
    q1 = _percentile(sp, 25)
    q3 = _percentile(sp, 75)
    iqr = q3 - q1
    mean_p = statistics.mean(sp)
    effective_iqr = max(iqr, max(0.5, mean_p * 0.05))
    return q1 - 1.5 * effective_iqr, q3 + 1.5 * effective_iqr


def clean_prices_iqr(prices: List[float]) -> List[float]:
    if not prices or len(prices) < 3:
        return list(prices)
    sp = sorted(prices)
    lower, upper = _iqr_bounds(prices)
    clean = [p for p in sp if lower <= p <= upper]
    if not clean:
        trim = max(1, int(len(sp) * TRIM_RATIO))
        return sp[trim: len(sp) - trim] if trim * 2 < len(sp) else sp
    return clean


def _vwap_iqr(prices: List[float], volumes: List[int]) -> Optional[float]:
    if not prices or len(prices) != len(volumes):
        return None
    lower, upper = _iqr_bounds(prices)
    sum_pv, sum_v = 0.0, 0
    for p, v in zip(prices, volumes):
        if v > 0 and lower <= p <= upper:
            sum_pv += p * v
            sum_v += v
    return sum_pv / sum_v if sum_v > 0 else None


def _linear_slope(ys: List[float]) -> Optional[float]:
    n = len(ys)
    if n < 2:
        return None
    xs = list(range(n))
    sum_x, sum_y = sum(xs), sum(ys)
    sum_xy = sum(x * y for x, y in zip(xs, ys))
    sum_x2 = sum(x * x for x in xs)
    denom = n * sum_x2 - sum_x * sum_x
    return (n * sum_xy - sum_x * sum_y) / denom if denom else None


def _linear_r2(ys: List[float]) -> Optional[float]:
    n = len(ys)
    if n < 2:
        return None
    slope = _linear_slope(ys)
    if slope is None:
        return None
    xs = list(range(n))
    mean_x, mean_y = statistics.mean(xs), statistics.mean(ys)
    intercept = mean_y - slope * mean_x
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    if ss_tot == 0:
        return 0.0
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    return 1.0 - ss_res / ss_tot


def _ema(values: List[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    ema = values[0]
    for v in values[1:]:
        ema = v * alpha + ema * (1.0 - alpha)
    return ema


def _daily_avg_prices(dt_prices: List[Tuple[datetime, float]], n: int) -> List[float]:
    by_day: Dict[Any, List[float]] = defaultdict(list)
    for dt, price in dt_prices:
        by_day[dt.date()].append(price)
    daily = [statistics.mean(ps) for _, ps in sorted(by_day.items())]
    return daily[-n:] if len(daily) > n else daily


def analyze_stability(
    history: Optional[list], *, days: int = 30, cv_threshold: float = CV_STABLE,
    min_daily_trades: float = MIN_DAILY_TRADES, r2_threshold: float = R2_TREND_THRESHOLD,
    currency: str = "CNY", usd_to_cny: float = USD_TO_CNY,
    cv_cap_high: float = 0.04, min_total_trades: int = 0,
) -> Dict[str, Any]:
    if not history:
        return {"valid": False, "msg": "无历史数据"}
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    dt_prices: List[Tuple[datetime, float]] = []
    volumes: List[int] = []
    for item in history:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        dt = parse_steam_history_date(item[0])
        if dt is None or dt < cutoff:
            continue
        try:
            price = float(item[1])
        except (ValueError, TypeError):
            continue
        if price <= 0:
            continue
        dt_prices.append((dt, price))
        volumes.append(_to_int(item[2]) if len(item) > 2 else 0)
    if not dt_prices:
        return {"valid": False, "msg": "无有效价格数据"}
    raw_prices = [p for _, p in dt_prices]
    rate = 1.0 if (currency or "CNY").upper() == "CNY" else (usd_to_cny if (currency or "").upper() == "USD" else 1.0)
    prices = [p * rate for p in raw_prices]
    dt_prices_cny = [(dt_prices[i][0], prices[i]) for i in range(len(dt_prices))]
    count = len(prices)
    if count < MIN_TRADES:
        return {"valid": False, "msg": f"最近 {days} 天内成交过少 ({count} 单)"}
    clean = clean_prices_iqr(prices)
    last_price = max(dt_prices_cny, key=lambda x: x[0])[1]
    current_price = last_price
    avg = statistics.mean(clean)
    vwap = _vwap_iqr(prices, volumes)
    ref_price = vwap if vwap is not None else avg
    stdev = statistics.stdev(clean) if len(clean) > 1 else 0.0
    cv = stdev / avg if avg > 0 else 0.0
    total_volume = sum(volumes)
    daily_last = _daily_avg_prices(dt_prices_cny, SLOPE_DAYS)
    daily_30 = _daily_avg_prices(dt_prices_cny, min(30, days))
    ma7 = _ema(daily_last, SLOPE_DAYS) if daily_last else 0.0
    ma30 = _ema(daily_30, min(30, days)) if daily_30 else 0.0
    bb_stdev = statistics.stdev(daily_30) if len(daily_30) > 1 else 0.0
    min_band = ma30 * 0.02
    bb_upper = ma30 + max(2 * bb_stdev, min_band)
    bb_lower = ma30 - max(2 * bb_stdev, min_band)
    slope = _linear_slope(daily_last) or 0.0
    r_squared = _linear_r2(daily_last) or 0.0

    cv_filter_enabled = cv_threshold < 1
    actual_cv_threshold = cv_threshold
    ref_for_cv = current_price
    if cv_filter_enabled and ref_for_cv > 0:
        if ref_for_cv <= 15.0:
            actual_cv_threshold = max(cv_threshold, 0.08)
        elif ref_for_cv >= 100.0:
            actual_cv_threshold = cv_cap_high
        else:
            ratio = (ref_for_cv - 15.0) / 85.0
            actual_cv_threshold = 0.08 + (cv_cap_high - 0.08) * ratio

    reasons: List[str] = []
    if len(daily_last) < 5:
        status = STATUS_UNKNOWN
        is_stable = False
        reasons.append(f"近{SLOPE_DAYS}天均价点仅{len(daily_last)}个(需>=5)")
    else:
        if r_squared > r2_threshold:
            status = STATUS_RISING if slope > 0 else STATUS_FALLING
        else:
            status = STATUS_STABLE
        if min_total_trades > 0:
            required_trades = min_total_trades
            base_ok = count >= required_trades
            trade_rule = f">={required_trades:g}"
        else:
            required_trades = days * min_daily_trades
            base_ok = count > required_trades
            trade_rule = f">{required_trades:g}"
        if not base_ok:
            reasons.append(f"总成交数{count}过低(要求{trade_rule})")
        if status == STATUS_STABLE:
            is_stable = base_ok and slope >= -0.005 and (not cv_filter_enabled or cv <= actual_cv_threshold)
            if not is_stable:
                if slope < -0.005:
                    reasons.append(f"趋势下跌(斜率{slope:.4f}<-0.005)")
                if cv_filter_enabled and cv > actual_cv_threshold:
                    reasons.append(f"波动过大(CV={cv:.4f}>{actual_cv_threshold:.4f})")
        elif status == STATUS_RISING:
            slope_pct = (slope / ref_price) if ref_price > 0 else 1.0
            is_stable = (
                base_ok and r_squared > 0.8 and slope_pct <= 0.01
                and (not cv_filter_enabled or cv <= actual_cv_threshold)
            )
            if not is_stable:
                if r_squared <= 0.8:
                    reasons.append(f"上涨趋势分散(R²={r_squared:.4f}<=0.8)")
                if slope_pct > 0.01:
                    reasons.append(f"暴涨风险(斜率占比={slope_pct:.4f}>0.01)")
                if cv_filter_enabled and cv > actual_cv_threshold:
                    reasons.append(f"波动过大(CV={cv:.4f}>{actual_cv_threshold:.4f})")
        else:
            is_stable = False
            reasons.append(f"趋势异常({status})")

    price_min, price_max = min(clean), max(clean)
    percentile_ceil = 0.5 if status == STATUS_RISING else 0.8
    price_percentile: Optional[float] = None
    if price_max > price_min:
        price_percentile = (current_price - price_min) / (price_max - price_min)
        if percentile_ceil < 1 and price_percentile > percentile_ceil:
            is_stable = False
            reasons.append(f"当前价处于历史高位(分位={price_percentile:.2f}>{percentile_ceil})")
    elif price_max == price_min:
        price_percentile = 0.5

    recent_percentile: Optional[float] = None
    cutoff_14 = datetime.now(timezone.utc) - timedelta(days=14)
    recent_prices = [p for dt, p in dt_prices_cny if dt >= cutoff_14]
    if recent_prices:
        recent_clean = clean_prices_iqr(recent_prices)
        if recent_clean:
            r_min, r_max = min(recent_clean), max(recent_clean)
            if r_max > r_min:
                recent_percentile = (current_price - r_min) / (r_max - r_min)
                if percentile_ceil < 1 and recent_percentile > percentile_ceil:
                    is_stable = False
                    reasons.append(f"当前价处于近14天高位(分位={recent_percentile:.2f}>{percentile_ceil})")

    if ma30 > 0 and ma7 > bb_upper:
        is_stable = False
        reasons.append(f"近期均线暴涨(EMA7={ma7:.2f}>BB+={bb_upper:.2f})")
    if ma30 > 0 and (last_price > bb_upper or last_price < bb_lower):
        is_stable = False
        if last_price > bb_upper:
            reasons.append(f"最后成交价偏高({last_price:.2f}>BB+={bb_upper:.2f})")
        else:
            reasons.append(f"最后成交价偏低({last_price:.2f}<BB-={bb_lower:.2f})")

    trend = "up" if slope > 0 else ("down" if slope < SLOPE_DOWN_THRESHOLD else "sideways")
    return {
        "valid": True,
        "days": days,
        "count": count,
        "total_volume": total_volume,
        "avg_daily_volume": round(total_volume / days, 1),
        "avg": round(avg, 2),
        "median": round(statistics.median(clean), 2),
        "min": round(min(clean), 2),
        "max": round(max(clean), 2),
        "cv": round(cv, 4),
        "slope": round(slope, 4),
        "r_squared": round(r_squared, 4),
        "trend": trend,
        "status": status,
        "is_stable": bool(is_stable),
        "msg": "验证通过" if is_stable else (" | ".join(reasons) or "未满足基础指标"),
        "price_percentile": round(price_percentile, 4) if price_percentile is not None else None,
        "recent_percentile": round(recent_percentile, 4) if recent_percentile is not None else None,
        "ma7": round(ma7, 2),
        "ma30": round(ma30, 2),
        "last_price": round(last_price, 2),
        "vwap": round(vwap, 2) if vwap is not None else None,
        "bb_upper": round(bb_upper, 2),
        "bb_lower": round(bb_lower, 2),
        "percentile_ceil": percentile_ceil,
        "cv_threshold_effective": round(actual_cv_threshold, 4),
        "currency": "CNY",
    }


def fetch_steam_history(
    market_hash_name: str, cookie: str, timeout: float, proxy: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not cookie:
        return None, "未提供 Steam 登录信息（无法读取 30 天历史成交）"
    query = urlencode({"appid": 730, "market_hash_name": market_hash_name})
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://steamcommunity.com/market/listings/730/" + quote(market_hash_name, safe=""),
        "Accept-Encoding": "gzip, deflate",
        "Cookie": cookie,
    }
    status, text, _ = http_request(
        f"{STEAM_HISTORY_API}?{query}", headers=headers, timeout=timeout,
        attempts=2, proxy=proxy, backoff=3.0,
    )
    if status == 429:
        return None, "Steam 历史接口限流（HTTP 429）"
    if status == 400:
        return None, "Steam 历史接口返回 400（登录信息可能已失效，请重新运行登录助手）"
    if status != 200:
        return None, f"Steam 历史接口 HTTP {status}" if status else "Steam 历史接口网络请求失败"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "Steam 历史接口返回非 JSON"
    if not isinstance(data, dict) or data.get("success") not in (True, 1):
        return None, "Steam 历史接口返回失败（可能登录信息失效）"
    prices = data.get("prices")
    if not isinstance(prices, list):
        return None, "Steam 历史接口没有价格数据"
    prefix = str(data.get("price_prefix") or "") + str(data.get("price_suffix") or "")
    currency = "USD" if ("$" in prefix or "USD" in prefix.upper()) else "CNY"
    return {"prices": prices, "currency": currency}, None


# --------------------------------------------------------------------------
# 五、逐件深度校验
# --------------------------------------------------------------------------

def _clamp_score(value: float) -> float:
    return max(0.0, min(100.0, value))


def score_profit_component(roi_pct: Optional[float]) -> Optional[float]:
    """利润率得分：0% 记 0 分，>=35% 记满分。"""
    if roi_pct is None:
        return None
    return round(_clamp_score(float(roi_pct) / SCORE_ROI_FULL * 100.0), 1)


def score_cv_component(cv: Optional[float]) -> Optional[float]:
    """价格稳定性得分：CV <= 0.02 满分，>= 0.20 零分，中间线性。"""
    if cv is None:
        return None
    return round(_clamp_score((SCORE_CV_WORST - float(cv)) / (SCORE_CV_WORST - SCORE_CV_BEST) * 100.0), 1)


def score_volume_component(monthly_trades: Optional[int]) -> Optional[float]:
    """月成交量得分：30 笔及以下 0 分，1000 笔及以上满分，按对数增长。"""
    if monthly_trades is None:
        return None
    vol = float(monthly_trades)
    if vol <= SCORE_VOL_MIN:
        return 0.0
    if vol >= SCORE_VOL_FULL:
        return 100.0
    lo, hi = math.log10(SCORE_VOL_MIN), math.log10(SCORE_VOL_FULL)
    return round(_clamp_score((math.log10(vol) - lo) / (hi - lo) * 100.0), 1)


def estimate_sell_days(total_listings: Optional[int], monthly_trades: Optional[int]) -> Optional[float]:
    """粗略估算售出天数 = Steam 当前卖单总件数 ÷ 日均成交量（近 30 天成交笔数 ÷ 30）。

    假设挂最低价成交、成交速度与最近 30 天一致；不是成交承诺，只用于比较“卖出去要等多久”。
    """
    try:
        listings = float(total_listings or 0)
        trades = float(monthly_trades or 0)
    except (TypeError, ValueError):
        return None
    if listings <= 0 or trades <= 0:
        return None
    return round(listings / (trades / 30.0), 1)


def grade_for_score(score: Optional[float]) -> Tuple[str, str]:
    if score is None:
        return "—", GRADE_LABELS["—"]
    if score >= 80:
        return "S", GRADE_LABELS["S"]
    if score >= 70:
        return "A", GRADE_LABELS["A"]
    if score >= 60:
        return "B", GRADE_LABELS["B"]
    if score >= 50:
        return "C", GRADE_LABELS["C"]
    return "D", GRADE_LABELS["D"]


def compute_composite_score(
    row: Dict[str, Any], *, weight_profit: float = 40.0, weight_cv: float = 35.0,
    weight_volume: float = 25.0,
) -> Dict[str, Any]:
    """把利润率、30 天 CV、月成交量合成一个 0-100 的连续评分。

    三项子分都是越高越好：
    - 利润率得分：预计利润率越高越好（0% -> 0，>=35% -> 100）
    - 价格稳定性得分：CV 越低越好（<=0.02 -> 100，>=0.20 -> 0）
    - 月成交量得分：30 天成交笔数越多越好（<=30 -> 0，>=1000 -> 100，对数刻度）
    总分 = 加权平均，不会因为任何单项不达标就把饰品直接剔除。
    """
    hist = row.get("history") or {}
    roi = row.get("live_roi_pct")
    cv = hist.get("cv") if hist.get("valid") else None
    monthly_trades = hist.get("count") if hist.get("valid") else row.get("volume")
    missing = []
    if roi is None:
        missing.append("预计利润率")
    if cv is None:
        missing.append("30天CV")
    if monthly_trades is None:
        missing.append("月成交量")
    if missing:
        return {
            "composite_score": None, "score_grade": "—", "score_label": GRADE_LABELS["—"],
            "profit_score": None, "cv_score": None, "volume_score": None,
            "monthly_trades": monthly_trades,
            "score_note": "缺少数据（" + "、".join(missing) + "），暂不评分",
        }
    p = score_profit_component(roi)
    c = score_cv_component(cv)
    v = score_volume_component(monthly_trades)
    total_weight = weight_profit + weight_cv + weight_volume
    if total_weight <= 0:
        total_weight = 100.0
    total = (p * weight_profit + c * weight_cv + v * weight_volume) / total_weight
    total = round(total, 1)
    grade, label = grade_for_score(total)
    note = (
        f"利润率 {roi:.1f}% → {p:.1f} 分×{weight_profit:g}%；"
        f"CV {cv:.4f} → {c:.1f} 分×{weight_cv:g}%；"
        f"月成交 {int(monthly_trades)} 笔 → {v:.1f} 分×{weight_volume:g}%；"
        f"综合 {total:.1f} 分"
    )
    return {
        "composite_score": total, "score_grade": grade, "score_label": label,
        "profit_score": p, "cv_score": c, "volume_score": v,
        "monthly_trades": monthly_trades, "score_note": note,
    }


def verify_item(
    row: Dict[str, Any], *, cfg: argparse.Namespace, proxy: str,
    steam_cookie: str, buff_cookie: str,
) -> Dict[str, Any]:
    out: Dict[str, Any] = dict(row)
    reasons: List[str] = []
    checks = {"buff_price_ok": False, "steam_wall_ok": False, "stability_ok": False}

    # 1) Buff 实时最低价
    buff, buff_err = fetch_buff_live(row["goods_id"], buff_cookie, cfg.timeout, proxy)
    buff_ok = False
    if buff:
        live_cost = buff["lowest_price"]
        out["buff_live_price"] = live_cost
        out["buff_price_diff"] = round(live_cost - row["cost_cny"], 2)
        out["buff_total_listings"] = buff["total_listings"]
        out["buff_lowest_count_page"] = buff["lowest_count_page"]
        out["buff_price_ok"] = bool(out["buff_price_diff"] <= cfg.buff_tolerance)
        buff_ok = out["buff_price_ok"]
        if not buff_ok:
            reasons.append(
                f"Buff 实时价 {live_cost:.2f} 比榜单价 {row['cost_cny']:.2f} 高 "
                f"{out['buff_price_diff']:.2f} 元，榜单价可能滞后"
            )
    else:
        out["buff_live_price"] = None
        out["buff_price_diff"] = None
        out["buff_price_ok"] = False
        reasons.append(f"Buff 实时价获取失败: {buff_err}")
    checks["buff_price_ok"] = buff_ok

    # 2) Steam 卖单墙
    orderbook, steam_err = fetch_steam_orderbook(
        row["market_hash_name"], steam_cookie, cfg.timeout, proxy, cfg.usd_to_cny,
        getattr(cfg, "fx_rates", None),
    )
    wall_ok = False
    if orderbook:
        summary = summarize_orderbook(orderbook["orders"], row["volume"], cfg.wall_volume)
        smart_price = summary.get("smart_price")
        out.update({
            "steam_lowest_price": orderbook["lowest_price"],
            "steam_smart_price": smart_price,
            "steam_smart_reason": summary.get("smart_price_reason"),
            "steam_tiers": summary["tiers"],
            "steam_total_volume": summary["total_volume"],
            "steam_top5_volume": summary["top5_volume"],
            "steam_top5_share_pct": summary["top5_share_pct"],
            "sell_pressure": summary["sell_pressure"],
            "wall_price": summary["wall_price"],
            "wall_cum_volume": summary["wall_cum_volume"],
            "wall_tiers": summary["wall_tiers"],
            "wall_reached": summary["wall_reached"],
        })
        pressure = summary["sell_pressure"]
        # 实时余额口径：保守按 Steam 最低售价折算到手余额（智能挂单价仅作参考展示）。
        lowest_sell = orderbook["lowest_price"]
        if lowest_sell and lowest_sell > 0:
            live_net = lowest_sell / STEAM_FEE_FACTOR
            out["live_net_balance_cny"] = round(live_net, 2)
            if out.get("buff_live_price") is not None:
                live_ratio = out["buff_live_price"] / live_net if live_net > 0 else None
                out["live_balance_ratio"] = round(live_ratio, 4) if live_ratio is not None else None
                out["live_profit_cny"] = round(live_net - out["buff_live_price"], 2)
                out["live_roi_pct"] = (
                    round((live_net - out["buff_live_price"]) / out["buff_live_price"] * 100, 2)
                    if out["buff_live_price"] > 0 else None
                )
        if pressure is None:
            reasons.append("无法计算卖压（参考成交量为 0）")
        elif pressure > cfg.max_sell_pressure:
            reasons.append(f"卖压 {pressure:.2f} 偏高（挂单量相对成交量较大）")
        else:
            wall_ok = True
    else:
        out["steam_smart_price"] = None
        out["sell_pressure"] = None
        reasons.append(f"Steam 订单簿获取失败: {steam_err}")
    out["steam_wall_ok"] = wall_ok
    checks["steam_wall_ok"] = wall_ok

    # 3) 30 天历史数据：即使 Buff 价差或卖压触发提示，也照常获取，用于综合评分
    history_block: Dict[str, Any] = {"valid": False, "msg": "未执行"}
    stability_ok = False
    verified = False
    if not steam_cookie:
        history_block = {"valid": False, "msg": "未提供 Steam 登录信息，无法计算 30 天 CV"}
    else:
        raw, hist_err = fetch_steam_history(row["market_hash_name"], steam_cookie, cfg.timeout, proxy)
        if raw:
            history_block = analyze_stability(
                raw["prices"], days=cfg.days, cv_threshold=cfg.cv_threshold,
                min_daily_trades=cfg.min_daily_trades, r2_threshold=cfg.r2_threshold,
                currency=raw["currency"], usd_to_cny=cfg.usd_to_cny,
                cv_cap_high=cfg.cv_cap_high, min_total_trades=cfg.min_total_trades,
            )
            verified = True
        else:
            history_block = {"valid": False, "msg": f"历史数据获取失败: {hist_err}"}
    out["history"] = history_block
    if history_block.get("valid"):
        stability_ok = bool(history_block.get("is_stable"))
        h_status = history_block.get("status")
        if h_status == STATUS_FALLING:
            reasons.append("近30天趋势下跌")
        elif h_status == STATUS_RISING:
            reasons.append("近30天趋势上涨")
        h_cv = history_block.get("cv")
        if h_cv is not None and h_cv > 0.12:
            reasons.append(f"价格波动偏大(CV={h_cv:.3f})")
        h_pct = history_block.get("price_percentile")
        if h_pct is not None and h_pct > 0.8:
            reasons.append(f"当前价接近30天高位(分位{h_pct:.2f})")
        h_count = history_block.get("count")
        if h_count is not None and h_count < 100:
            reasons.append(f"30天成交仅{h_count}笔，流动性偏弱")
    out["stability_ok"] = stability_ok
    out["stability_verified"] = verified
    checks["stability_ok"] = stability_ok

    # 4) 综合评分：不再用任何单项门槛直接淘汰，所有实测数据进入同一把 0-100 的尺子
    out.update(compute_composite_score(
        out, weight_profit=cfg.weight_profit, weight_cv=cfg.weight_cv,
        weight_volume=cfg.weight_volume,
    ))
    # 预计售出天数：Steam 卖单总件数 ÷ 日均成交量（不参与评分，仅作卖出难度参考）
    out["sell_days"] = estimate_sell_days(out.get("steam_total_volume"), out.get("monthly_trades"))
    out["verdict"] = out["score_label"]
    out["checks"] = checks
    out["reasons"] = reasons
    out["risk_note"] = "；".join(reasons) if reasons else "无明显风险提示"
    out["reason_text"] = out["risk_note"]
    return out


# --------------------------------------------------------------------------
# 六、输出
# --------------------------------------------------------------------------

CSV_FIELDS = [
    "rank", "composite_score", "score_grade", "verdict",
    "profit_score", "cv_score", "volume_score", "monthly_trades", "sell_days",
    "name", "market_hash_name", "buff_live_price", "steamdt_cost",
    "buff_price_diff", "buff_price_ok", "buff_total_listings", "steam_lowest_price",
    "steam_smart_price", "live_net_balance_cny", "live_balance_ratio", "live_profit_cny",
    "live_roi_pct", "steam_tiers", "steam_total_volume", "steam_top5_volume",
    "sell_pressure", "wall_price", "wall_cum_volume", "wall_reached",
    "cv", "r_squared", "slope", "trend", "stability_status", "is_stable",
    "stability_msg", "volume", "reason_text", "score_note", "goods_id", "buff_link",
]

# CSV 第一行使用通俗中文表头，方便直接在 Excel 里看懂。
CSV_HEADERS_CN = {
    "rank": "排名",
    "composite_score": "综合评分(满分100)",
    "score_grade": "评级等级",
    "verdict": "综合评级",
    "profit_score": "利润率得分(满分100)",
    "cv_score": "价格稳定性得分(满分100)",
    "volume_score": "月成交量得分(满分100)",
    "monthly_trades": "月成交量(笔)",
    "sell_days": "预计售出天数(约)",
    "name": "饰品名称",
    "market_hash_name": "Steam英文名称",
    "buff_live_price": "Buff实时最低价(元)",
    "steamdt_cost": "榜单参考成本价(元)",
    "buff_price_diff": "Buff价高于榜单(元)",
    "buff_price_ok": "Buff价是否正常",
    "buff_total_listings": "Buff在售数量",
    "steam_lowest_price": "Steam最低卖价(元)",
    "steam_smart_price": "Steam智能参考价(元)",
    "live_net_balance_cny": "预计Steam到手余额(元)",
    "live_balance_ratio": "实时余额比(越低越划算)",
    "live_profit_cny": "预计单件毛利(元)",
    "live_roi_pct": "预计利润率(%)",
    "steam_tiers": "Steam卖单档位数",
    "steam_total_volume": "Steam卖单总件数",
    "steam_top5_volume": "Steam最低5档卖单件数",
    "sell_pressure": "卖压(越低越容易卖出)",
    "wall_price": "卖单墙价格(元)",
    "wall_cum_volume": "卖单墙累计件数",
    "wall_reached": "是否达到卖单墙件数",
    "cv": "30天价格波动CV(越小越稳)",
    "r_squared": "30天趋势强度R²(越小越稳)",
    "slope": "30天价格斜率",
    "trend": "价格趋势",
    "stability_status": "稳定性状态",
    "is_stable": "30天是否稳定",
    "stability_msg": "稳定性说明",
    "volume": "榜单30天成交量",
    "reason_text": "风险提示",
    "score_note": "评分计算说明",
    "goods_id": "Buff商品编号",
    "buff_link": "Buff商品链接",
}


def flatten_row(row: Dict[str, Any], rank: int) -> Dict[str, Any]:
    hist = row.get("history") or {}
    return {
        "rank": rank,
        "composite_score": row.get("composite_score"),
        "score_grade": row.get("score_grade"),
        "verdict": row.get("verdict"),
        "profit_score": row.get("profit_score"),
        "cv_score": row.get("cv_score"),
        "volume_score": row.get("volume_score"),
        "monthly_trades": row.get("monthly_trades"),
        "sell_days": row.get("sell_days"),
        "name": row.get("name"),
        "market_hash_name": row.get("market_hash_name"),
        "buff_live_price": row.get("buff_live_price"),
        "steamdt_cost": row.get("cost_cny"),
        "buff_price_diff": row.get("buff_price_diff"),
        "buff_price_ok": row.get("buff_price_ok"),
        "buff_total_listings": row.get("buff_total_listings"),
        "steam_lowest_price": row.get("steam_lowest_price"),
        "steam_smart_price": row.get("steam_smart_price"),
        "live_net_balance_cny": row.get("live_net_balance_cny"),
        "live_balance_ratio": row.get("live_balance_ratio"),
        "live_profit_cny": row.get("live_profit_cny"),
        "live_roi_pct": row.get("live_roi_pct"),
        "steam_tiers": row.get("steam_tiers"),
        "steam_total_volume": row.get("steam_total_volume"),
        "steam_top5_volume": row.get("steam_top5_volume"),
        "sell_pressure": row.get("sell_pressure"),
        "wall_price": row.get("wall_price"),
        "wall_cum_volume": row.get("wall_cum_volume"),
        "wall_reached": row.get("wall_reached"),
        "cv": hist.get("cv"),
        "r_squared": hist.get("r_squared"),
        "slope": hist.get("slope"),
        "trend": hist.get("trend"),
        "stability_status": hist.get("status"),
        "is_stable": hist.get("is_stable"),
        "stability_msg": hist.get("msg"),
        "volume": row.get("volume"),
        "reason_text": row.get("risk_note") or row.get("reason_text"),
        "score_note": row.get("score_note"),
        "goods_id": row.get("goods_id"),
        "buff_link": row.get("buff_link"),
    }


def write_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([CSV_HEADERS_CN[k] for k in CSV_FIELDS])
        for rank, row in enumerate(rows, 1):
            flat = flatten_row(row, rank)
            writer.writerow([flat.get(k, "") for k in CSV_FIELDS])


def write_json(path: Path, summary: Dict[str, Any], rows: List[Dict[str, Any]]) -> None:
    payload = {"summary": summary, "items": rows}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def _write_history_db(path: Path, summary: Dict[str, Any], rows: List[Dict[str, Any]], verified_rows: List[Dict[str, Any]]) -> int:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scans ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, generated_at TEXT, summary_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS items ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, scan_id INTEGER, market_hash_name TEXT, "
            "name TEXT, verdict TEXT, live_balance_ratio REAL, payload_json TEXT)"
        )
        cur = conn.execute(
            "INSERT INTO scans (generated_at, summary_json) VALUES (?, ?)",
            (summary["generated_at"], json.dumps(summary, ensure_ascii=False)),
        )
        scan_id = cur.lastrowid
        for row in verified_rows:
            conn.execute(
                "INSERT INTO items (scan_id, market_hash_name, name, verdict, live_balance_ratio, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    scan_id, row.get("market_hash_name"), row.get("name"), row.get("verdict"),
                    row.get("live_balance_ratio"), json.dumps(row, ensure_ascii=False),
                ),
            )
        conn.commit()
        return scan_id
    finally:
        conn.close()


def write_html(path: Path, summary: Dict[str, Any], rows: List[Dict[str, Any]], top_n: int) -> None:
    shown = rows[:top_n]

    def fmt_money(v: Any) -> str:
        return f"¥{v:.2f}" if isinstance(v, (int, float)) else "—"

    def fmt_pct(v: Any) -> str:
        return f"{v:.1f}%" if isinstance(v, (int, float)) else "—"

    def fmt_num(v: Any, spec: str = ".4f") -> str:
        return format(v, spec) if isinstance(v, (int, float)) else "—"

    top_score_txt = f"{summary['top_score']:.1f}" if summary.get("top_score") is not None else "—"
    avg_score_txt = f"{summary['avg_score']:.1f}" if summary.get("avg_score") is not None else "—"
    cards = [
        ("候选数量", f"{summary['eligible']}", f"原始抓取 {summary['fetched']} 条"),
        ("已深度校验", f"{summary['verified']}", f"完成评分 {summary.get('scored', 0)} 条 / 数据不足 {summary.get('unscored', 0)} 条"),
        ("最高综合评分", top_score_txt, f"{summary.get('top_score_item') or '暂无'}（{summary.get('top_grade') or '—'}级）"),
        ("平均综合评分", avg_score_txt, f"历史验证 {summary['history_verified_count']}/{summary['verified']} 条"),
    ]
    cards_html = "\n".join(
        f'<div class="card"><div class="label">{html.escape(label)}</div>'
        f'<div class="value">{html.escape(value)}</div>'
        f'<div class="sub">{html.escape(sub)}</div></div>'
        for label, value, sub in cards
    )

    trend_cn = {"up": "上涨", "down": "下跌", "sideways": "平稳"}
    table_rows = []
    for rank, r in enumerate(shown, 1):
        score = r.get("composite_score")
        grade = r.get("score_grade") or "—"
        grade_label = r.get("verdict") or "数据不足"
        grade_cls = {"S": "s", "A": "good", "B": "mid", "C": "warn", "D": "bad"}.get(grade, "")
        link = html.escape(r.get("buff_link") or "", quote=True)
        name = html.escape(r.get("name") or "")
        name_html = f'<a href="{link}" target="_blank" rel="noopener noreferrer">{name}</a>' if link else name
        hist = r.get("history") or {}
        lowest_sell = r.get("steam_lowest_price")
        live_ratio = r.get("live_balance_ratio")
        ratio_cls = ""
        if live_ratio is not None:
            ratio_cls = "good" if live_ratio < 0.7 else ("mid" if live_ratio < 0.85 else "bad")
        breakdown = r.get("score_note") or ""
        risk = r.get("risk_note") or r.get("reason_text") or "无明显风险提示"
        trend_value = hist.get("trend") or r.get("trend")
        trend_text = trend_cn.get(str(trend_value or ""), str(trend_value or "—"))
        status_cn = STATUS_CN.get(str(hist.get("status") or ""), str(hist.get("status") or "—"))
        # 预计售出天数：7 天内绿色、30 天内常规、90 天内提醒、更久标红
        sell_days = r.get("sell_days")
        if isinstance(sell_days, (int, float)):
            sd_txt = f"{sell_days:.1f} 天"
            sd_cls = "good" if sell_days <= 7 else ("" if sell_days <= 30 else ("mid" if sell_days <= 90 else "bad"))
        else:
            sd_txt, sd_cls = "—", ""
        table_rows.append(
            f'<tr data-grade="{html.escape(grade, quote=True)}" data-verdict="{html.escape(grade_label, quote=True)}">'
            f'<td data-v="{rank}">{rank}</td>'
            f'<td data-v="{score if score is not None else -1}" class="{grade_cls}"><b>{f"{score:.1f}" if score is not None else "—"}</b></td>'
            f'<td data-v="{html.escape(grade, quote=True)}"><span class="badge {grade_cls}">{html.escape(grade_label)}</span></td>'
            f'<td class="name">{name_html}<div class="mini">{html.escape(breakdown)}</div></td>'
            f'<td data-v="{r.get("buff_live_price") if r.get("buff_live_price") is not None else -1}">{fmt_money(r.get("buff_live_price"))}</td>'
            f'<td data-v="{lowest_sell if lowest_sell is not None else -1}">{fmt_money(lowest_sell)}</td>'
            f'<td data-v="{live_ratio if live_ratio is not None else -1}" class="{ratio_cls}">{f"{live_ratio:.3f}" if live_ratio is not None else "—"}</td>'
            f'<td data-v="{r.get("live_roi_pct") if r.get("live_roi_pct") is not None else -999}">{fmt_pct(r.get("live_roi_pct"))}</td>'
            f'<td data-v="{r.get("live_profit_cny") if r.get("live_profit_cny") is not None else -999}">{fmt_money(r.get("live_profit_cny"))}</td>'
            f'<td data-v="{hist.get("cv") if hist.get("cv") is not None else -1}">{fmt_num(hist.get("cv"))}</td>'
            f'<td data-v="{r.get("monthly_trades") if r.get("monthly_trades") is not None else -1}">{r.get("monthly_trades", "—")}</td>'
            f'<td data-v="{sell_days if sell_days is not None else 99999}" class="{sd_cls}">{sd_txt}</td>'
            f'<td data-v="{r.get("sell_pressure") if r.get("sell_pressure") is not None else -1}">{f"{r.get("sell_pressure"):.2f}" if r.get("sell_pressure") is not None else "—"}</td>'
            f'<td data-v="{r.get("wall_cum_volume") if r.get("wall_cum_volume") is not None else -1}">{f"¥{r.get("wall_price"):.2f} / {r.get("wall_cum_volume")}件" if r.get("wall_price") is not None else "—"}</td>'
            f'<td data-v="{hist.get("r_squared") if hist.get("r_squared") is not None else -1}">{fmt_num(hist.get("r_squared"), ".3f")}</td>'
            f'<td data-v="{html.escape(str(hist.get("status") or ""), quote=True)}">{html.escape(status_cn)}</td>'
            f'<td class="risk">{html.escape(risk)}</td>'
            f'</tr>'
        )
    table_html = "\n".join(table_rows) if table_rows else '<tr><td colspan="17" class="empty">没有待校验的候选。</td></tr>'

    generated = html.escape(summary["generated_at"])
    if summary.get("steam_cookie_present"):
        if (summary.get("history_verified_count") or 0) > 0:
            cookie_text = "Steam 已登录（历史验证可用）"
        else:
            cookie_text = "Steam 登录凭证已读取，但 30 天历史未读取成功（可能登录已过期或被限流）"
    else:
        cookie_text = "Steam 未登录（无法计算 30 天 CV，相关饰品暂不评分）"
    if summary.get("buff_cookie_present"):
        cookie_text += "，Buff 已登录"
    f = summary.get("filters") or {}
    wp = f.get("weight_profit", 40)
    wc = f.get("weight_cv", 35)
    wv = f.get("weight_volume", 25)
    price_range = f.get("price_range") or [0, 0]
    filters_text = (
        f"Buff 成本 {price_range[0]:g}–{price_range[1]:g} 元；候选池榜单成交量 ≥ {f.get('min_volume', 30)}；"
        f"深度校验 {f.get('verify_top', 0)} 条；评分权重 利润率 {wp:g}% / CV {wc:g}% / 月成交量 {wv:g}%"
    )
    formula_text = (
        f"综合评分 = 利润率得分×{wp:g}% + 价格稳定性(CV)得分×{wc:g}% + 月成交量得分×{wv:g}%（满分 100）。"
        "利润率得分：预计利润率 0% 记 0 分，≥35% 记 100 分；CV 得分：≤0.02 记 100 分，≥0.20 记 0 分；"
        "月成交量得分：30 笔及以下记 0 分，≥1000 笔记 100 分，按对数增长。分数只是排序参考，不会因任何单项直接淘汰。"
        "预计售出天数 = Steam 当前卖单总件数 ÷ 日均成交量（月成交量 ÷ 30），假设按最低价成交、成交速度与近 30 天一致，仅作卖出难度参考，不参与评分。"
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>余额差分仪 · Steam 余额差深度评分报告</title>
<style>
:root {{ color-scheme: light dark; --bg:#f4f5f7; --card:#ffffff; --text:#17202a; --muted:#667085; --border:#e4e7ec; --accent:#1f6feb; --good:#067647; --mid:#b54708; --warn:#9a6700; --bad:#b42318; --s:#6f42c1; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0f141a; --card:#161d26; --text:#e6edf3; --muted:#8b949e; --border:#2a3441; --accent:#58a6ff; --good:#3fb950; --mid:#d29922; --warn:#e3b341; --bad:#f85149; --s:#bc8cff; }} }}
* {{ box-sizing: border-box; }}
body {{ margin:0; padding:28px; background:var(--bg); color:var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; }}
.wrap {{ max-width: 1600px; margin: 0 auto; }}
h1 {{ font-size: 24px; margin: 0 0 6px; }}
.meta {{ color: var(--muted); font-size: 13px; margin-bottom: 20px; line-height: 1.8; }}
.cards {{ display:grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: 12px; margin-bottom: 20px; }}
.card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; }}
.card .label {{ color:var(--muted); font-size:12px; }}
.card .value {{ font-size:24px; font-weight:600; margin:6px 0 2px; }}
.card .sub {{ color:var(--muted); font-size:12px; }}
.toolbar {{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }}
input[type=search] {{ flex:1; min-width:220px; padding:10px 12px; border-radius:8px; border:1px solid var(--border); background:var(--card); color:var(--text); font-size:14px; }}
.btns button {{ padding:8px 12px; border-radius:8px; border:1px solid var(--border); background:var(--card); color:var(--text); cursor:pointer; font-size:13px; margin-right:6px; }}
.btns button.active {{ border-color:var(--accent); color:var(--accent); font-weight:600; }}
.table-wrap {{ background:var(--card); border:1px solid var(--border); border-radius:12px; overflow:auto; max-height: 72vh; }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th, td {{ padding:10px 12px; text-align:right; border-bottom:1px solid var(--border); white-space:nowrap; }}
th {{ position:sticky; top:0; background:var(--card); cursor:pointer; user-select:none; color:var(--muted); font-weight:600; z-index:2; }}
th:hover {{ color:var(--text); }}
th:after {{ content:" ⇅"; opacity:.45; }}
td.name, th.name {{ text-align:left; white-space:normal; min-width:300px; }}
td.risk, th.risk {{ text-align:left; white-space:normal; min-width:240px; max-width:360px; color:var(--muted); font-size:12px; line-height:1.6; }}
td.name a {{ color:var(--accent); text-decoration:none; }}
td.name a:hover {{ text-decoration:underline; }}
.mini {{ color:var(--muted); font-size:11px; margin-top:4px; white-space:normal; line-height:1.5; }}
.badge {{ display:inline-block; padding:2px 8px; border-radius:999px; border:1px solid currentColor; font-size:12px; font-weight:600; }}
tbody tr:hover {{ background: rgba(127,127,127,.08); }}
.good {{ color:var(--good); font-weight:600; }}
.s {{ color:var(--s); font-weight:700; }}
.mid {{ color:var(--mid); }}
.warn {{ color:var(--warn); }}
.bad {{ color:var(--bad); }}
.empty {{ text-align:center; color:var(--muted); padding:32px; }}
.note {{ color:var(--muted); font-size:12px; line-height:1.8; margin-top:16px; }}
@media (max-width: 760px) {{ body {{ padding:14px; }} .cards {{ grid-template-columns: repeat(2, minmax(0,1fr)); }} }}
</style>
</head>
<body>
<div class="wrap">
  <h1>余额差分仪 · Steam 余额差深度评分报告</h1>
  <div class="meta">生成时间：{generated}　|　{html.escape(cookie_text)}<br>
  口径：实时余额比 = Buff 实时最低价 ÷ Steam 最低卖价折算到手余额（÷1.15）；预计利润率 = 预计毛利 ÷ Buff 实时价；月成交量 = Steam 近 30 天成交笔数。<br>
  {html.escape(formula_text)}<br>
  当前设置：{html.escape(filters_text)}</div>
  <div class="cards">{cards_html}</div>
  <div class="toolbar">
    <input type="search" id="q" placeholder="搜索饰品名称…">
    <div class="btns">
      <button data-filter="" class="active">全部</button>
      <button data-filter="S">S级</button>
      <button data-filter="A">A级</button>
      <button data-filter="B">B级</button>
      <button data-filter="C">C级</button>
      <button data-filter="D">D级</button>
      <button data-filter="—">数据不足</button>
    </div>
  </div>
  <div class="table-wrap">
    <table id="t">
      <thead><tr>
        <th>#</th><th>综合评分</th><th>评级</th><th class="name">饰品 / 评分计算</th><th>Buff实时价</th><th>Steam最低价</th>
        <th>实时余额比</th><th>预计利润率</th><th>预计毛利</th><th>30天CV</th><th>月成交量</th><th>预计售出</th><th>卖压</th>
        <th>卖单墙</th><th>R²</th><th>30天状态</th><th class="risk">风险提示</th>
      </tr></thead>
      <tbody>{table_html}</tbody>
    </table>
  </div>
  <p class="note">只读分析报告：不登录 Steam 交易、不访问 Buff 下单/锁单接口。综合评分只用于排序参考，分数高不代表一定成交或一定盈利；预计售出天数按当前 Steam 卖单总量与近 30 天成交量粗略估算，行情变化会让实际等待时间明显不同。Steam 卖单墙与历史数据来自 Steam 市场接口，Buff 价格为公开卖单页最低价；数据随时间变化，下单前请在平台人工复核。本报告不构成投资建议。</p>
</div>
<script>
const q = document.getElementById('q');
const tbody = document.querySelector('#t tbody');
const filterBtns = document.querySelectorAll('.btns button');
let activeFilter = '';
function applyFilters() {{
  const kw = q.value.trim().toLowerCase();
  [...tbody.rows].forEach(tr => {{
    const name = (tr.querySelector('td.name')?.textContent || '').toLowerCase();
    const grade = tr.dataset.grade || '';
    const show = (!kw || name.includes(kw)) && (!activeFilter || grade === activeFilter);
    tr.style.display = show ? '' : 'none';
  }});
}}
q.addEventListener('input', applyFilters);
filterBtns.forEach(btn => {{
  btn.addEventListener('click', () => {{
    filterBtns.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    activeFilter = btn.dataset.filter || '';
    applyFilters();
  }});
}});
document.querySelectorAll('#t th').forEach((th, idx) => {{
  th.addEventListener('click', () => {{
    const rows = [...tbody.rows].filter(tr => tr.cells.length > 1);
    const asc = th.dataset.dir !== 'asc';
    document.querySelectorAll('#t th').forEach(h => delete h.dataset.dir);
    th.dataset.dir = asc ? 'asc' : 'desc';
    rows.sort((a, b) => {{
      const av = a.cells[idx].dataset.v ?? a.cells[idx].textContent;
      const bv = b.cells[idx].dataset.v ?? b.cells[idx].textContent;
      const na = parseFloat(av), nb = parseFloat(bv);
      if (!Number.isNaN(na) && !Number.isNaN(nb)) return asc ? na - nb : nb - na;
      return asc ? String(av).localeCompare(String(bv), 'zh-CN') : String(bv).localeCompare(String(av), 'zh-CN');
    }});
    rows.forEach(r => tbody.appendChild(r));
  }});
}});
</script>
</body>
</html>
"""
    path.write_text(doc, encoding="utf-8")


def print_table(rows: List[Dict[str, Any]], top_n: int) -> None:
    print(f"\n{'#':>3}  {'评分':>5} {'评级':<14} {'饰品':<28} {'Buff价':>8} {'到手余额':>9} {'利润率%':>7} {'CV':>7} {'月成交':>6}")
    print("-" * 112)
    for i, r in enumerate(rows[:top_n], 1):
        name = r.get("name", "")
        if len(name) > 26:
            name = name[:25] + "…"
        hist = r.get("history") or {}
        def f(v: Any, spec: str = ".2f") -> str:
            return format(v, spec) if isinstance(v, (int, float)) else "—"
        print(
            f"{i:>3}  {f(r.get('composite_score'), '.1f'):>5} {str(r.get('verdict') or '数据不足'):<14} {name:<28} "
            f"{f(r.get('buff_live_price')):>8} {f(r.get('live_net_balance_cny')):>9} "
            f"{f(r.get('live_roi_pct'), '.1f'):>7} {f(hist.get('cv'), '.4f'):>7} {str(r.get('monthly_trades') or '—'):>6}"
        )


# --------------------------------------------------------------------------
# 七、主流程
# --------------------------------------------------------------------------

def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="余额差分仪 · Steam 余额差深度校验器（只读分析）")
    p.add_argument("--pages", type=int, default=3, help="SteamDT 最多抓取页数，默认 3")
    p.add_argument("--page-size", type=int, default=200, help="每页条数，默认 200")
    p.add_argument("--min-price", type=float, default=2.0, help="Buff 最低成本，默认 2")
    p.add_argument("--max-price", type=float, default=5000.0, help="Buff 最高成本，默认 5000")
    p.add_argument("--min-volume", type=int, default=30, help="候选池最低榜单成交量，默认 30（只用于控制校验数量，不参与淘汰）")
    p.add_argument("--max-ratio", type=float, default=1.0, help="候选池最高榜单余额比，默认 1.0（只保留榜单上不亏的）")
    p.add_argument("--weight-profit", type=float, default=40.0, help="综合评分中利润率权重，默认 40")
    p.add_argument("--weight-cv", type=float, default=35.0, help="综合评分中价格稳定性(CV)权重，默认 35")
    p.add_argument("--weight-volume", type=float, default=25.0, help="综合评分中月成交量权重，默认 25")
    p.add_argument("--exclude", default="", help="排除关键词，逗号分隔")
    p.add_argument("--sort", choices=["rough", "ratio", "profit", "roi", "volume"], default="rough",
                   help="候选进入深度校验的排序方式，默认 rough（按榜单利润率+成交量粗评分）")
    p.add_argument("--top", type=int, default=15, help="报告/控制台展示条数，默认 15")
    p.add_argument("--verify-top", type=int, default=12, help="深度校验候选数量，默认 12")
    p.add_argument("--buff-tolerance", type=float, default=0.5, help="Buff 实时价较榜单价容忍上浮，默认 0.5")
    p.add_argument("--max-sell-pressure", type=float, default=2.0, help="卖压上限，默认 2.0")
    p.add_argument("--wall-volume", type=int, default=20, help="卖单墙累计件数阈值，默认 20")
    p.add_argument("--days", type=int, default=30, help="稳定性观察天数，默认 30")
    p.add_argument("--cv-threshold", type=float, default=0.05, help="稳定性提示用 CV 阈值，默认 0.05（不参与评分和淘汰）")
    p.add_argument("--r2-threshold", type=float, default=0.6, help="稳定性提示用 R² 阈值，默认 0.6（不参与评分和淘汰）")
    p.add_argument("--min-daily-trades", type=float, default=5.0, help="日均最低成交笔数，默认 5")
    p.add_argument("--min-total-trades", type=int, default=0, help="稳定性提示用 30 天最低成交笔数（不参与评分和淘汰）")
    p.add_argument("--cv-cap-high", type=float, default=0.04, help="100 元及以上饰品的 CV 上限，默认 0.04")
    p.add_argument("--usd-to-cny", type=float, default=USD_TO_CNY)
    p.add_argument("--request-interval", type=float, default=1.5, help="每件校验间隔秒数，默认 1.5")
    p.add_argument("--timeout", type=float, default=20.0)
    p.add_argument("--proxy", default="", help="HTTP 代理；默认自动检测环境变量与 127.0.0.1:7897")
    p.add_argument("--no-proxy", action="store_true", help="禁用代理")
    p.add_argument("--out-dir", default=str(DEFAULT_OUT))
    p.add_argument("--steam-cookie-file", default=str(SECRETS / "steam_cookie.txt"))
    p.add_argument("--buff-cookie-file", default=str(SECRETS / "buff_cookie.txt"))
    p.add_argument("--open-report", action="store_true", help="生成后自动在浏览器打开报告")
    return p.parse_args(argv)


def build_summary(
    *, fetched: int, eligible: int, rows: List[Dict[str, Any]], filters: Dict[str, Any],
    steam_cookie_present: bool, buff_cookie_present: bool,
) -> Dict[str, Any]:
    scored = [r for r in rows if r.get("composite_score") is not None]
    unscored = [r for r in rows if r.get("composite_score") is None]
    top = max(scored, key=lambda r: r["composite_score"]) if scored else None
    avg_score = round(sum(r["composite_score"] for r in scored) / len(scored), 1) if scored else None
    grade_counts = dict(Counter(r.get("score_grade") or "—" for r in rows))
    history_verified = [r for r in rows if (r.get("history") or {}).get("valid")]
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "fetched": fetched,
        "eligible": eligible,
        "verified": len(rows),
        "scored": len(scored),
        "unscored": len(unscored),
        "avg_score": avg_score,
        "top_score": top["composite_score"] if top else None,
        "top_score_item": top["name"] if top else None,
        "top_grade": top.get("score_grade") if top else None,
        "grade_counts": grade_counts,
        "history_verified_count": len(history_verified),
        "steam_cookie_present": steam_cookie_present,
        "buff_cookie_present": buff_cookie_present,
        "filters": filters,
    }


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    proxy = _resolve_proxy(args.proxy, args.no_proxy)
    steam_cookie = _load_cookie(Path(args.steam_cookie_file))
    buff_cookie = _load_cookie(Path(args.buff_cookie_file))
    steam_logged_in = any(n in ("steamLoginSecure", "steamLogin") for n in _cookie_names(steam_cookie))

    print("=" * 66)
    print("  余额差分仪 · Steam 余额差深度校验器（只读分析）")
    print("=" * 66)
    print(f"代理: {proxy or '未使用'}")
    args.fx_rates = fetch_fx_rates(args.timeout, proxy)
    print("汇率: " + ("已获取实时汇率" if args.fx_rates else "实时汇率获取失败，使用离线参考汇率"))
    print(f"Steam 登录信息: {'已读取（历史稳定性可用）' if steam_logged_in else '未检测到（稳定性将标记为未验证）'}")
    print(f"Buff 登录信息: {'已读取' if buff_cookie else '未读取（使用匿名公开接口）'}")
    print()

    raw_all: List[Dict[str, Any]] = []
    for page in range(1, max(1, args.pages) + 1):
        raw = fetch_steamdt_page(
            page, args.page_size, min_price=args.min_price, max_price=args.max_price,
            min_volume=args.min_volume, timeout=args.timeout, proxy=proxy,
        )
        raw_all.extend(raw)
        print(f"SteamDT 第 {page} 页: {len(raw)} 条")
        if len(raw) < args.page_size:
            break

    parsed = deduplicate(parse_items(raw_all))
    exclude = [k.strip() for k in args.exclude.split(",") if k.strip()]
    candidates = apply_filters(
        parsed, max_ratio=args.max_ratio, min_volume=args.min_volume,
        min_price=args.min_price, max_price=args.max_price,
        exclude_keywords=exclude, sort_by=args.sort,
        weight_profit=args.weight_profit, weight_cv=args.weight_cv,
        weight_volume=args.weight_volume,
    )
    print(f"解析有效 {len(parsed)} 条，筛选后 {len(candidates)} 条；开始深度校验前 {min(args.verify_top, len(candidates))} 条…\n")

    to_verify = candidates[: max(0, args.verify_top)]
    verified_rows: List[Dict[str, Any]] = []
    for idx, row in enumerate(to_verify):
        if idx > 0 and args.request_interval > 0:
            time.sleep(args.request_interval + random.uniform(0, 0.3))
        short = row["name"] if len(row["name"]) <= 26 else row["name"][:25] + "…"
        print(f"[{idx + 1}/{len(to_verify)}] {short}  (榜单余额比 {row['balance_ratio']:.3f}，粗评 {row.get('rough_score', 0):.1f})")
        try:
            result = verify_item(
                row, cfg=args, proxy=proxy,
                steam_cookie=steam_cookie if steam_logged_in else "",
                buff_cookie=buff_cookie,
            )
        except KeyboardInterrupt:
            print("\n已手动中断，保存已完成部分。")
            break
        except Exception as exc:
            result = dict(row)
            result.update({
                "verdict": "数据不足", "composite_score": None, "score_grade": "—",
                "score_label": "数据不足", "profit_score": None, "cv_score": None,
                "volume_score": None, "monthly_trades": row.get("volume"),
                "score_note": "校验异常，暂不评分",
                "reasons": [f"校验异常: {type(exc).__name__}: {str(exc)[:100]}"],
                "risk_note": f"校验异常: {type(exc).__name__}", "reason_text": f"校验异常: {type(exc).__name__}",
                "history": {},
                "checks": {"buff_price_ok": False, "steam_wall_ok": False, "stability_ok": False},
            })
        verified_rows.append(result)
        hist = result.get("history") or {}
        score_txt = f"{result.get('composite_score'):.1f}" if result.get("composite_score") is not None else "—"
        print(
            f"    → 综合 {score_txt} 分（{result.get('verdict')}） | Buff {result.get('buff_live_price')} | "
            f"Steam最低 {result.get('steam_lowest_price')} | "
            f"利润率 {result.get('live_roi_pct')}% | 月成交 {result.get('monthly_trades')} 笔 | "
            f"CV {hist.get('cv')} | 卖压 {result.get('sell_pressure')}"
        )
        if result.get("risk_note") and result.get("risk_note") != "无明显风险提示":
            print(f"    提示: {result.get('risk_note')}")

    # 排序：按综合评分从高到低；数据不足的排在最后，同分按实时余额比升序
    verified_rows.sort(key=lambda r: (
        r.get("composite_score") is None,
        -(r.get("composite_score") or 0.0),
        r.get("live_balance_ratio") if r.get("live_balance_ratio") is not None else 9.99,
        r.get("balance_ratio") or 9.99,
    ))

    filters = {
        "max_ratio": args.max_ratio, "min_volume": args.min_volume,
        "price_range": [args.min_price, args.max_price], "exclude": exclude,
        "sort": args.sort, "verify_top": args.verify_top,
        "buff_tolerance": args.buff_tolerance, "max_sell_pressure": args.max_sell_pressure,
        "wall_volume": args.wall_volume, "days": args.days,
        "cv_threshold": args.cv_threshold, "r2_threshold": args.r2_threshold,
        "min_daily_trades": args.min_daily_trades, "min_total_trades": args.min_total_trades,
        "cv_cap_high": args.cv_cap_high,
        "weight_profit": args.weight_profit, "weight_cv": args.weight_cv,
        "weight_volume": args.weight_volume,
        "score_roi_full": SCORE_ROI_FULL, "score_cv_best": SCORE_CV_BEST,
        "score_cv_worst": SCORE_CV_WORST, "score_vol_min": SCORE_VOL_MIN,
        "score_vol_full": SCORE_VOL_FULL,
    }
    summary = build_summary(
        fetched=len(raw_all), eligible=len(candidates), rows=verified_rows, filters=filters,
        steam_cookie_present=bool(steam_logged_in), buff_cookie_present=bool(buff_cookie),
    )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(out_dir / "top_items.csv", verified_rows)
    write_json(out_dir / "latest.json", summary, verified_rows)
    write_html(out_dir / "report.html", summary, verified_rows, args.top)
    scan_id = _write_history_db(out_dir / "history.db", summary, verified_rows, verified_rows)

    print(f"\n原始数据 {len(raw_all)} 条，筛选后 {len(candidates)} 条，深度校验 {len(verified_rows)} 条")
    print(
        f"完成综合评分 {summary['scored']} 条，数据不足 {summary['unscored']} 条；"
        f"平均 {summary['avg_score'] if summary['avg_score'] is not None else '—'} 分"
    )
    if summary["top_score"] is not None:
        print(f"最高综合评分: {summary['top_score']:.1f} 分（{summary['top_score_item']}，{summary['top_grade']}级）")
    print("评级分布: " + " / ".join(f"{k} {v}条" for k, v in sorted(summary["grade_counts"].items())))
    print_table(verified_rows, args.top)
    print(f"\n报告已生成（扫描记录 #{scan_id}）:\n- {out_dir / 'report.html'}\n- {out_dir / 'top_items.csv'}\n- {out_dir / 'latest.json'}\n- {out_dir / 'history.db'}")
    if args.open_report:
        try:
            webbrowser.open((out_dir / "report.html").resolve().as_uri())
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1)
