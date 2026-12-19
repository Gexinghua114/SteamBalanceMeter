#!/usr/bin/env python3
"""登录状态实时检测（只读）。

只发轻量的 GET 请求确认凭证是否仍然有效，不做任何交易 / 修改操作：
- Steam：请求公开的 chat clientjstoken（返回 logged_in / 账号名），
  再选一个高流动性饰品探测 30 天历史接口是否可用（用于区分“登录过期”和“历史接口限流”）；
- Buff：请求当前登录用户信息接口（/account/api/user/info/v2），user_info 非空即已登录。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List

import analyzer

STEAM_TOKEN_URL = "https://steamcommunity.com/chat/clientjstoken"
STEAM_HISTORY_URL = "https://steamcommunity.com/market/pricehistory/"
STEAM_HISTORY_PROBE_ITEM = "Name Tag"
BUFF_USER_INFO_URL = "https://buff.163.com/account/api/user/info/v2"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _cookie_names(cookie: str) -> List[str]:
    return [p.split("=", 1)[0].strip() for p in (cookie or "").split(";") if "=" in p]


def _result(state: str, logged_in: bool, text: str, detail: str, **extra: Any) -> Dict[str, Any]:
    data = {
        "state": state,          # ok / limited / expired / missing / error
        "logged_in": bool(logged_in),
        "text": text,
        "detail": detail,
        "checked_at": _now_iso(),
    }
    data.update(extra)
    return data


def check_steam(cookie: str, proxy: str = "", timeout: float = 12.0) -> Dict[str, Any]:
    """检测 Steam 登录是否仍然有效。"""
    cookie = (cookie or "").strip()
    names = _cookie_names(cookie)
    if not cookie or not any(n in ("steamLoginSecure", "steamLogin") for n in names):
        return _result("missing", False, "未登录", "未检测到 Steam 登录凭证，点击打开 Steam 登录页")
    headers = {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://steamcommunity.com/",
    }
    status, text, _ = analyzer.http_request(
        STEAM_TOKEN_URL, headers=headers, timeout=min(timeout, 12.0), attempts=1, proxy=proxy,
    )
    if status == 0:
        return _result("error", False, "检查失败", "无法连接 Steam，请检查网络或代理后刷新登录状态")
    if status != 200:
        return _result("error", False, "检查失败", f"Steam 登录检测接口返回 HTTP {status}，请稍后重试")
    try:
        data = json.loads(text)
    except ValueError:
        return _result("error", False, "检查失败", "Steam 登录检测接口返回异常内容，请稍后重试")
    if not isinstance(data, dict):
        return _result("error", False, "检查失败", "Steam 登录检测接口返回格式异常")
    logged_in = bool(data.get("logged_in")) and bool(data.get("steamid") or data.get("accountid"))
    if not logged_in:
        return _result("expired", False, "登录已过期", "Steam 登录凭证已过期，点击打开 Steam 登录页重新登录")
    account = str(data.get("account_name") or "").strip()
    detail = "Steam 登录有效" + (f"（{account}）" if account else "")
    return _result("ok", True, "已登录", detail, account_name=account, steamid=str(data.get("steamid") or ""))


def probe_history(cookie: str, proxy: str = "", timeout: float = 10.0) -> Dict[str, Any]:
    """探测 30 天历史接口是否可用；返回 {ok: True/False/None, reason}。"""
    query = "appid=730&market_hash_name=Name+Tag&country=CN&currency=1"
    headers = {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://steamcommunity.com/market/listings/730/" + STEAM_HISTORY_PROBE_ITEM.replace(" ", "%20"),
        "Accept-Encoding": "gzip, deflate",
    }
    status, text, _ = analyzer.http_request(
        f"{STEAM_HISTORY_URL}?{query}",
        headers=headers, timeout=min(timeout, 10.0), attempts=1, proxy=proxy,
    )
    if status == 0:
        return {"ok": None, "reason": "网络异常"}
    if status == 429:
        return {"ok": False, "reason": "Steam 历史接口限流（HTTP 429）"}
    if status == 400:
        return {"ok": False, "reason": "Steam 历史接口拒绝请求（HTTP 400，可能被限流或凭证不完整）"}
    if status != 200:
        return {"ok": False, "reason": f"Steam 历史接口返回 HTTP {status}"}
    try:
        data = json.loads(text)
    except ValueError:
        return {"ok": False, "reason": "Steam 历史接口返回非 JSON"}
    if not isinstance(data, dict) or data.get("success") not in (True, 1) or not isinstance(data.get("prices"), list):
        return {"ok": False, "reason": "Steam 历史接口返回失败（可能被限流）"}
    return {"ok": True, "reason": ""}


def check_buff(cookie: str, proxy: str = "", timeout: float = 10.0) -> Dict[str, Any]:
    """检测 Buff 登录是否仍然有效。"""
    cookie = (cookie or "").strip()
    names = _cookie_names(cookie)
    if not cookie or "session" not in names:
        return _result("missing", False, "未登录", "未检测到 Buff 登录凭证（可选），点击打开 Buff 登录页")
    headers = {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://buff.163.com/",
    }
    status, text, _ = analyzer.http_request(
        f"{BUFF_USER_INFO_URL}?meta_list=buy_order_state",
        headers=headers, timeout=min(timeout, 10.0), attempts=1, proxy=proxy,
    )
    if status == 0:
        return _result("error", False, "检查失败", "无法连接 Buff，请检查网络或代理后刷新登录状态")
    if status != 200:
        return _result("error", False, "检查失败", f"Buff 登录检测接口返回 HTTP {status}，请稍后重试")
    try:
        data = json.loads(text)
    except ValueError:
        return _result("expired", False, "登录已过期", "Buff 返回了登录页面，登录凭证已过期，点击打开 Buff 登录页")
    if not isinstance(data, dict):
        return _result("expired", False, "登录已过期", "Buff 登录凭证已失效，点击打开 Buff 登录页")
    user_info = (data.get("data") or {}).get("user_info") if isinstance(data.get("data"), dict) else None
    if str(data.get("code")) == "OK" and isinstance(user_info, dict) and user_info:
        nickname = str(user_info.get("nickname") or "").strip()
        detail = "Buff 登录有效" + (f"（{nickname}）" if nickname else "") + "；Buff 登录为可选项，不影响基础分析"
        return _result("ok", True, "已登录", detail, account_name=nickname)
    return _result("expired", False, "登录已过期", "Buff 登录凭证已过期，点击打开 Buff 登录页重新登录（可选）")
