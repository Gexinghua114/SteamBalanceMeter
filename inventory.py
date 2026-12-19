#!/usr/bin/env python3
"""库存管理（只读）：读取 Steam CS2 库存，并按 Steam 最低卖单估算人民币价值。

参考 AetherSwap 的库存管理口径（GPLv3）：
- 拉取 CS2（appid 730）context 2 / 16 的全部库存资产；
- 解析可出售 / 可交易 / 交易冷却解禁时间；
- 用 Steam 卖单墙最低价估算库存价值，税后价值按 ÷1.15 计算。

约束：只发送 GET 读取请求，不修改库存、不下单、不交易；登录信息只从本地 .secrets 读取。
"""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

import analyzer

CS2_APP_ID = 730
CS2_CONTEXTS = ("2", "16")
INVENTORY_URL = "https://steamcommunity.com/inventory/{steam_id}/{app_id}/{context_id}"
PAGE_SIZE = 75
MAX_PAGES = 40
PRICE_WORKERS = 4
PRICE_TIMEOUT = 15.0


class InventoryAuthError(Exception):
    """Steam 登录失效 / 无权读取库存。"""


class InventoryError(Exception):
    """库存读取失败（非登录问题）。"""


def parse_steam_id(cookie: str) -> str:
    """从 steamLoginSecure / steamLogin Cookie 中解析 Steam ID（64 位数字）。"""
    for part in (cookie or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        if name.strip() not in ("steamLoginSecure", "steamLogin"):
            continue
        raw = unquote(value.strip())
        for sep in ("||", "%7C%7C"):
            if sep in raw.upper():
                raw = re.split(r"\|\||%7C%7C", raw, flags=re.IGNORECASE)[0]
                break
        sid = raw.strip()
        if re.fullmatch(r"\d{6,20}", sid):
            return sid
    return ""


def _safe_iso(ts: float) -> Optional[str]:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _parse_cooldown(owner_descriptions: List[dict]) -> float:
    """解析 Steam 交易冷却解禁时间（unix 秒）；没有冷却返回 0。"""
    for d in owner_descriptions or []:
        if not isinstance(d, dict):
            continue
        val = d.get("value") or ""
        if "trade-protected" not in val:
            continue
        date_match = re.search(r"\[date\](\d+)\[/date\]", val)
        if date_match:
            try:
                return float(date_match.group(1))
            except ValueError:
                return 0.0
        m = re.search(r"until (.+?) GMT", val)
        if not m:
            continue
        raw = m.group(1).replace(" (", " ").replace(")", "")
        try:
            dt = datetime.strptime(raw, "%b %d, %Y %H:%M:%S").replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _inventory_headers(cookie: str, steam_id: str) -> Dict[str, str]:
    return {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://steamcommunity.com/profiles/{steam_id}/inventory/",
        "X-Requested-With": "XMLHttpRequest",
    }


def _fetch_context(
    cookie: str, steam_id: str, context_id: str, proxy: str,
) -> Tuple[List[dict], List[dict], Optional[int]]:
    """分页读取一个 context 的全部资产与描述；返回 (assets, descriptions, total_count)。"""
    all_assets: List[dict] = []
    desc_map: Dict[Tuple[str, str], dict] = {}
    last_assetid: Optional[str] = None
    total_count: Optional[int] = None
    headers = _inventory_headers(cookie, steam_id)
    base = INVENTORY_URL.format(steam_id=steam_id, app_id=CS2_APP_ID, context_id=context_id)
    for page in range(MAX_PAGES):
        params = (
            f"l=schinese&count={PAGE_SIZE}&preserve_bbcode=1&raw_asset_properties=1"
            + (f"&start_assetid={last_assetid}" if last_assetid else "")
        )
        status, text, _ = analyzer.http_request(
            f"{base}?{params}", headers=headers, timeout=20.0, attempts=3, proxy=proxy, backoff=2.0,
        )
        if status == 403:
            raise InventoryAuthError("Steam 登录已过期或无权访问库存")
        if status != 200:
            if status == 0:
                raise InventoryError("读取 Steam 库存遇到网络错误，请检查网络或代理后重试")
            raise InventoryError(f"读取 Steam 库存失败（HTTP {status}）")
        try:
            data = json.loads(text)
        except ValueError:
            if "login" in text[:6000].lower():
                raise InventoryAuthError("Steam 登录已过期，请重新登录")
            raise InventoryError("Steam 库存接口返回内容无法解析")
        if not isinstance(data, dict):
            raise InventoryError("Steam 库存接口返回格式异常")
        if data.get("success") != 1 and data.get("assets") is None and "total_inventory_count" not in data:
            raise InventoryAuthError("Steam 登录已过期，请重新登录")
        if total_count is None and isinstance(data.get("total_inventory_count"), int):
            total_count = data["total_inventory_count"]
        current_assets = data.get("assets") or []
        for d in data.get("descriptions") or []:
            cid = d.get("classid")
            if cid:
                iid = d.get("instanceid", "0") or "0"
                desc_map[(str(cid), str(iid))] = d
        all_assets.extend(current_assets)
        more = data.get("more_items") == 1
        if not more or not current_assets:
            break
        last_assetid = data.get("last_assetid") or str(current_assets[-1].get("assetid") or "")
        if not last_assetid:
            break
        if page + 1 < MAX_PAGES:
            time.sleep(0.4)
    return all_assets, list(desc_map.values()), total_count


def _status_text(item: Dict[str, Any], now: float) -> str:
    cooldown_at = item.get("cooldown_at") or 0
    if cooldown_at and now < cooldown_at:
        return "交易冷却中，解禁后可交易/出售"
    if not item.get("tradable"):
        return "Steam 限制：不可交易"
    if not item.get("marketable"):
        return "不可上架 Steam 市场"
    return ""


def fetch_inventory_items(cookie: str, proxy: str) -> List[Dict[str, Any]]:
    """读取 CS2 库存并整理成界面需要的条目（未含价格）。"""
    steam_id = parse_steam_id(cookie)
    if not steam_id:
        raise InventoryAuthError("登录凭证里找不到 Steam ID，请到「登录助手」页重新登录 Steam")

    all_assets: List[dict] = []
    desc_map: Dict[Tuple[str, str], dict] = {}
    last_error: Optional[Exception] = None
    got_any = False
    for ctx in CS2_CONTEXTS:
        try:
            assets, descs, _total = _fetch_context(cookie, steam_id, ctx, proxy)
        except InventoryAuthError:
            raise
        except InventoryError as exc:
            last_error = exc
            continue
        got_any = True
        all_assets.extend(assets)
        for d in descs:
            cid = d.get("classid")
            if cid:
                iid = str(d.get("instanceid") or "0")
                desc_map[(str(cid), iid)] = d
    if not got_any and last_error:
        raise last_error

    now = time.time()
    items: List[Dict[str, Any]] = []
    for asset in all_assets:
        cid = str(asset.get("classid", ""))
        iid = str(asset.get("instanceid") or "0")
        desc = desc_map.get((cid, iid)) or desc_map.get((cid, "0"))
        if not desc:
            continue
        english_name = desc.get("name") or ""
        display_name = desc.get("market_name") or desc.get("name") or ""
        market_hash_name = desc.get("market_hash_name") or desc.get("market_name") or english_name
        marketable = 1 if int(desc.get("marketable") or 0) == 1 else 0
        tradable = 1 if int(desc.get("tradable") or 0) == 1 else 0
        cooldown_at = _parse_cooldown(desc.get("owner_descriptions") or [])
        can_trade = tradable == 1 and (not cooldown_at or now >= cooldown_at)
        can_sell = marketable == 1 and can_trade
        item = {
            "assetid": str(asset.get("assetid") or ""),
            "name": display_name or english_name,
            "name_en": english_name,
            "name_cn": bool(re.search(r"[\u4e00-\u9fff]", display_name or "")),
            "name_checked": True,
            "market_hash_name": market_hash_name,
            "marketable": marketable,
            "tradable": tradable,
            "can_sell": can_sell,
            "can_trade": can_trade,
            "cooldown_at": cooldown_at or None,
            "cooldown_at_iso": _safe_iso(cooldown_at),
            "lowest_price": None,
        }
        item["status_text"] = _status_text(item, now)
        items.append(item)
    items.sort(key=lambda x: (not x["can_sell"], not x["can_trade"], x["name"].lower()))
    return items


def attach_prices(
    items: List[Dict[str, Any]],
    cookie: str,
    proxy: str,
    progress: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, Any]:
    """给可上架市场的饰品查询 Steam 最低卖单并折算成人民币。"""
    names = sorted({it["market_hash_name"] for it in items if it.get("marketable") and it.get("market_hash_name")})
    prices: Dict[str, Optional[float]] = {}
    total = len(names)
    done = 0
    if total:
        fx = analyzer.fetch_fx_rates(PRICE_TIMEOUT, proxy)
        if progress:
            progress(0, total)

        def _one(name: str) -> Tuple[str, Optional[float]]:
            try:
                time.sleep(0.12)
                res, err = analyzer.fetch_steam_orderbook(
                    name, cookie, PRICE_TIMEOUT, proxy, fx_rates=fx or None,
                )
                if res and res.get("lowest_price"):
                    return name, round(float(res["lowest_price"]), 2)
            except Exception:  # noqa: BLE001
                pass
            return name, None

        with ThreadPoolExecutor(max_workers=PRICE_WORKERS) as pool:
            futures = [pool.submit(_one, name) for name in names]
            for fut in as_completed(futures):
                try:
                    name, price = fut.result()
                except Exception:  # noqa: BLE001
                    continue
                prices[name] = price
                done += 1
                if progress:
                    progress(done, total)
    for it in items:
        it["lowest_price"] = prices.get(it["market_hash_name"]) if it.get("marketable") else None
    return summarize(items)


def summarize(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    total_value = 0.0
    priced = 0
    for it in items:
        price = it.get("lowest_price")
        if isinstance(price, (int, float)) and price > 0:
            total_value += float(price)
            priced += 1
    total_value = round(total_value, 2)
    return {
        "count": len(items),
        "priced": priced,
        "total_value": total_value,
        "tax_value": round(total_value / 1.15, 2),
    }


def refresh_inventory(
    cookie: str,
    proxy: str,
    progress: Optional[Callable[[str, int, int], None]] = None,
) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """完整刷新流程：读取库存（简体中文名称）→ 查询价格。返回 (items, error)；error 为空表示成功。"""
    if progress:
        progress("fetch", 0, 0)
    try:
        items = fetch_inventory_items(cookie, proxy)
    except InventoryAuthError as exc:
        return None, str(exc)
    except InventoryError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, f"读取库存失败：{type(exc).__name__}: {exc}"
    if progress:
        progress("price", 0, 0)

    def _price_progress(cur: int, total: int) -> None:
        if progress:
            progress("price", cur, total)

    try:
        attach_prices(items, cookie, proxy, _price_progress)
    except Exception as exc:  # noqa: BLE001
        return None, f"查询库存价格失败：{type(exc).__name__}: {exc}"
    return items, ""


def save_cache(path: Path, items: List[Dict[str, Any]], fetched_at: str) -> Dict[str, Any]:
    summary = summarize(items)
    payload = {
        "fetched_at": fetched_at,
        "saved_ts": time.time(),
        "summary": summary,
        "items": items,
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return summary
