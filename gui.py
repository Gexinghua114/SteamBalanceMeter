#!/usr/bin/env python3
"""余额差分仪 · 本地图形界面（只读分析工具的桌面外壳）。

- 用 Python 标准库起一个只监听 127.0.0.1 的本地小服务，打开 Edge「应用窗口」展示界面。
- 界面里改价格区间、成交量、权重等参数，点“开始分析”后在本进程里调用 analyzer.main()，
  实时把输出转发到界面日志里；跑完自动切到报告页。
- 不联网上传任何东西；登录信息只从程序目录的 .secrets 读取；全程只读，不下单。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import auth_check
import inventory
import secret_store

APP_TITLE = "余额差分仪"
APP_VERSION = "1.1.1"
IS_FROZEN = bool(getattr(sys, "frozen", False))


def _app_dir() -> Path:
    if IS_FROZEN:
        return Path(sys.executable).resolve().parent
    env = os.environ.get("SBA_APP_DIR", "").strip()
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent


def _res_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


APP_DIR = _app_dir()
SECRETS_DIR = APP_DIR / ".secrets"
OUT_DIR = APP_DIR / "output"
REPORTS_DIR = OUT_DIR / "reports"
SHARE_DIR = OUT_DIR / "分享"

_HB = {"last": 0.0, "seen": False, "shutdown": False}
_STOP: Dict[str, bool] = {"stop": False, "fired": False}
_LOCK = threading.Lock()
JOB: Dict[str, Any] = {
    "seq": 0,
    "running": False,
    "done": False,
    "success": False,
    "stopped": False,
    "error": "",
    "lines": [],
    "started_at": 0.0,
    "finished_at": 0.0,
    "progress": {"stage": "idle", "current": 0, "total": 0},
    "report_id": None,
}
_RE_ITEM = re.compile(r"^\[(\d+)/(\d+)\]\s+(.*)$")

# ---------------------------------------------------------------------------
# 运行任务
# ---------------------------------------------------------------------------


class _LogWriter:
    """把 analyzer 的 print 输出转成界面日志行，并解析进度。"""

    def __init__(self, seq: int) -> None:
        self.seq = seq
        self._buf = ""

    def reconfigure(self, **kwargs: Any) -> None:  # analyzer 会调用 sys.stdout.reconfigure(...)
        pass

    def isatty(self) -> bool:
        return False

    def write(self, s: str) -> int:
        if not s:
            return 0
        with _LOCK:
            if _STOP["stop"] and not _STOP["fired"]:
                _STOP["fired"] = True
                raise KeyboardInterrupt
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._emit(line.rstrip("\r"))
        return len(s)

    def flush(self) -> None:
        pass

    def _emit(self, line: str) -> None:
        if JOB["seq"] != self.seq:
            return
        JOB["lines"].append(line)
        if len(JOB["lines"]) > 6000:
            del JOB["lines"][:2000]
        prog = JOB["progress"]
        m = _RE_ITEM.match(line.strip())
        if m:
            cur, total = int(m.group(1)), int(m.group(2))
            prog.update(stage="verify", current=cur - 1, total=total)
            return
        stripped = line.strip()
        if stripped.startswith("SteamDT 第"):
            prog.update(stage="fetch", current=0, total=0)
        elif stripped.startswith("解析有效"):
            prog.update(stage="filter", current=0, total=0)
        elif stripped.startswith("原始数据"):
            prog.update(stage="write", current=prog.get("total", 0), total=prog.get("total", 0))
        elif "→ 综合" in line and prog.get("total"):
            prog["current"] = min(prog.get("current", 0) + 1, int(prog["total"]))
        elif stripped.startswith("报告已生成"):
            prog.update(stage="write", current=prog.get("total", 0), total=prog.get("total", 0))
        elif stripped.startswith("done:"):
            prog.update(stage="done", current=prog.get("total", 0), total=prog.get("total", 0))


def _fmt_num(v: float) -> str:
    return f"{float(v):g}"


def _build_argv(p: Dict[str, Any]) -> List[str]:
    return [
        "--min-price", _fmt_num(p["min_price"]),
        "--max-price", _fmt_num(p["max_price"]),
        "--min-volume", str(int(p["min_volume"])),
        "--weight-profit", _fmt_num(p["weight_profit"]),
        "--weight-cv", _fmt_num(p["weight_cv"]),
        "--weight-volume", _fmt_num(p["weight_volume"]),
        "--verify-top", str(int(p["verify_top"])),
        "--top", str(int(p["top"])),
        "--out-dir", str(OUT_DIR),
        "--steam-cookie-file", str(SECRETS_DIR / "steam_cookie.txt"),
        "--buff-cookie-file", str(SECRETS_DIR / "buff_cookie.txt"),
    ]


def _run_job(seq: int, params: Dict[str, Any]) -> None:
    writer = _LogWriter(seq)
    ok = False
    err = ""
    try:
        import analyzer  # 延迟导入，避免影响界面启动速度

        with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
            try:
                rc = analyzer.main(_build_argv(params))
            except SystemExit as exc:  # argparse 参数错误等
                code = exc.code if isinstance(exc.code, int) else 1
                ok = False
                if code == 2:
                    err = "参数校验失败，请检查填写内容"
                else:
                    err = f"分析器提前退出（代码 {code}），请查看日志"
            else:
                ok = rc == 0
                if not ok:
                    err = f"分析器返回错误码 {rc}"
    except KeyboardInterrupt:
        err = "已停止"
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        with _LOCK:
            JOB["lines"].append("")
            JOB["lines"].append(f"[错误] {err}")
            for tb_line in traceback.format_exc().splitlines()[-6:]:
                JOB["lines"].append(tb_line)
    finally:
        report_id = None
        if ok:
            try:
                report_id = _archive_report()
            except Exception:  # noqa: BLE001
                report_id = None
        with _LOCK:
            JOB["running"] = False
            JOB["done"] = True
            JOB["success"] = bool(ok)
            JOB["error"] = "" if ok else (err or "未知错误")
            JOB["stopped"] = bool(_STOP["stop"] and not ok)
            JOB["finished_at"] = time.time()
            JOB["report_id"] = report_id
            if ok:
                JOB["progress"].update(stage="done", current=JOB["progress"].get("total", 0))


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------


class _BadInput(Exception):
    pass


def _num(body: Dict[str, Any], key: str, label: str, *, integer: bool = False) -> float:
    raw = body.get(key)
    if isinstance(raw, bool) or raw is None or raw == "":
        raise _BadInput(f"请填写「{label}」")
    try:
        v = float(raw)
    except (TypeError, ValueError):
        raise _BadInput(f"「{label}」必须是数字") from None
    if v != v or v in (float("inf"), float("-inf")):
        raise _BadInput(f"「{label}」必须是有效数字")
    if integer and abs(v - round(v)) > 1e-9:
        raise _BadInput(f"「{label}」必须是整数")
    return v


def _validate(body: Dict[str, Any]) -> Dict[str, Any]:
    min_price = _num(body, "min_price", "最低价")
    max_price = _num(body, "max_price", "最高价")
    if min_price < 0:
        raise _BadInput("最低价不能小于 0")
    if max_price <= min_price:
        raise _BadInput("最高价必须大于最低价")
    if max_price > 1_000_000:
        raise _BadInput("价格区间过大，请填写不超过 1000000 元的值")

    min_volume = _num(body, "min_volume", "最低成交量", integer=True)
    if min_volume < 0 or min_volume > 1_000_000:
        raise _BadInput("最低成交量需在 0–1000000 之间")

    weights = {}
    for key, label in (
        ("weight_profit", "利润率权重"),
        ("weight_cv", "稳定性权重"),
        ("weight_volume", "月成交量权重"),
    ):
        w = _num(body, key, label)
        if w < 0 or w > 1000:
            raise _BadInput(f"「{label}」需在 0–1000 之间")
        weights[key] = w
    if sum(weights.values()) <= 0:
        raise _BadInput("三个权重不能全部为 0，至少给一项正数")

    verify_top = _num(body, "verify_top", "深度校验件数", integer=True)
    if verify_top < 1 or verify_top > 120:
        raise _BadInput("深度校验件数需在 1–120 之间")
    top = _num(body, "top", "报告展示条数", integer=True)
    if top < 1 or top > 120:
        raise _BadInput("报告展示条数需在 1–120 之间")

    return {
        "min_price": min_price,
        "max_price": max_price,
        "min_volume": int(min_volume),
        "weight_profit": weights["weight_profit"],
        "weight_cv": weights["weight_cv"],
        "weight_volume": weights["weight_volume"],
        "verify_top": int(verify_top),
        "top": int(top),
    }


# ---------------------------------------------------------------------------
# 状态读取
# ---------------------------------------------------------------------------


def _cookie_names_text(text: str) -> List[str]:
    names = []
    for part in (text or "").split(";"):
        if "=" in part:
            name = part.split("=", 1)[0].strip()
            if name:
                names.append(name)
    return names


def _cookie_names(path: Path) -> List[str]:
    try:
        text = secret_store.read_secret(path)
    except Exception:  # noqa: BLE001
        return []
    names = []
    for part in text.split(";"):
        name = part.split("=", 1)[0].strip()
        if name:
            names.append(name)
    return names


# ---------------------------------------------------------------------------
# 登录状态实时检测（Steam / Buff，带短期缓存）
# ---------------------------------------------------------------------------

_AUTH_LOCK = threading.Lock()
_AUTH_REFRESH_LOCK = threading.Lock()  # 同一时间只跑一轮联网检测，避免重复请求
_AUTH_TTL = 45.0
_AUTH_CACHE: Dict[str, Any] = {
    "steam": None,
    "buff": None,
    "sig_steam": None,
    "sig_buff": None,
}


def _file_sig(path: Path) -> Optional[Tuple[int, int]]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _public_svc(res: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not res:
        return {
            "state": "checking", "logged_in": False, "text": "检查中…",
            "detail": "正在检测登录状态…", "checked_at": "", "account_name": "",
        }
    return {k: res.get(k) for k in ("state", "logged_in", "text", "detail", "checked_at", "account_name")}


def _auth_payload() -> Dict[str, Any]:
    steam = _public_svc(_AUTH_CACHE.get("steam"))
    buff = _public_svc(_AUTH_CACHE.get("buff"))
    times = [t for t in (steam.get("checked_at"), buff.get("checked_at")) if t]
    return {"steam": steam, "buff": buff, "checked_at": max(times) if times else ""}


def _safe_auth_probe(fn, cookie: str, proxy: str) -> Dict[str, Any]:
    """调用单个登录检测函数；任何异常都转成标准结果，保证接口一定返回 JSON。"""
    try:
        res = fn(cookie, proxy=proxy)
        if isinstance(res, dict) and res.get("state"):
            return res
    except Exception as exc:  # noqa: BLE001
        return auth_check._result(
            "error", False, "检查失败", f"登录检测异常（{type(exc).__name__}），请检查网络后重试",
        )
    return auth_check._result("error", False, "检查失败", "登录检测返回了异常结果，请稍后重试")


def _auth_status(force: bool = False) -> Dict[str, Any]:
    """实时检测 Steam / Buff 登录是否有效（默认缓存 45 秒；cookie 变化时自动重检）。

    注意：联网探测不持有 _AUTH_LOCK（只锁缓存读写），且 Steam 与 Buff 并行检测，
    避免一次刷新（网络慢时可达十几秒）把 /api/status 等其它请求全部堵住。
    """
    started = time.time()
    steam_path = SECRETS_DIR / "steam_cookie.txt"
    buff_path = SECRETS_DIR / "buff_cookie.txt"
    sig_s = _file_sig(steam_path)
    sig_b = _file_sig(buff_path)

    def _stale(cur: Optional[Dict[str, Any]], sig: Optional[Tuple[int, int]], kind: str, now: float) -> bool:
        if cur is None:
            return True
        if sig != _AUTH_CACHE.get("sig_" + kind):
            return True
        ts = float(cur.get("_ts") or 0)
        if now - ts > _AUTH_TTL:
            return True
        if force and ts < started:  # 强制刷新；若等待期间另一请求已刷新过，则直接复用
            return True
        return False

    with _AUTH_LOCK:
        now = time.time()
        if not _stale(_AUTH_CACHE.get("steam"), sig_s, "steam", now) and not _stale(_AUTH_CACHE.get("buff"), sig_b, "buff", now):
            return _auth_payload()

    with _AUTH_REFRESH_LOCK:
        now = time.time()
        with _AUTH_LOCK:
            need_s = _stale(_AUTH_CACHE.get("steam"), sig_s, "steam", now)
            need_b = _stale(_AUTH_CACHE.get("buff"), sig_b, "buff", now)
        if need_s or need_b:
            proxy = ""
            try:
                import analyzer as _analyzer

                proxy = _analyzer._resolve_proxy("", False)
            except Exception:  # noqa: BLE001
                proxy = ""
            results: Dict[str, Dict[str, Any]] = {}

            def _run(kind: str, fn, cookie: str) -> None:
                results[kind] = _safe_auth_probe(fn, cookie, proxy)

            workers: List[threading.Thread] = []
            if need_s:
                t = threading.Thread(target=_run, args=("steam", auth_check.check_steam, _load_cookie_text(steam_path)), daemon=True)
                t.start()
                workers.append(t)
            if need_b:
                t = threading.Thread(target=_run, args=("buff", auth_check.check_buff, _load_cookie_text(buff_path)), daemon=True)
                t.start()
                workers.append(t)
            for t in workers:
                t.join(timeout=30.0)
            with _AUTH_LOCK:
                ts = time.time()
                if "steam" in results:
                    _AUTH_CACHE["steam"] = dict(results["steam"], _ts=ts)
                    _AUTH_CACHE["sig_steam"] = sig_s
                if "buff" in results:
                    _AUTH_CACHE["buff"] = dict(results["buff"], _ts=ts)
                    _AUTH_CACHE["sig_buff"] = sig_b
    with _AUTH_LOCK:
        return _auth_payload()


def _status() -> Dict[str, Any]:
    auth = _auth_status()
    reports = _list_reports()
    newest = reports[0] if reports else None
    return {
        "app": APP_TITLE,
        "app_version": APP_VERSION,
        "auth": auth,
        "steam_logged_in": bool(auth["steam"].get("logged_in")),
        "buff_logged_in": bool(auth["buff"].get("logged_in")),
        "login_helper_exists": (APP_DIR / "login_helper.py").exists(),
        "reports_count": len(reports),
        "latest_report_id": newest["id"] if newest else None,
        "last": newest["summary"] if newest else None,
        "running": bool(JOB["running"]),
        "done": bool(JOB["done"]),
    }


def _load_last_summary() -> Optional[Dict[str, Any]]:
    p = OUT_DIR / "latest.json"
    data = _read_json(p)
    if data and isinstance(data.get("summary"), dict):
        return _slim_summary(data.get("summary"))
    return None


def _slim_summary(summary: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(summary, dict):
        return None
    slim = {k: summary.get(k) for k in (
        "generated_at", "fetched", "eligible", "verified", "scored", "unscored",
        "avg_score", "top_score", "top_score_item", "top_grade", "grade_counts",
    )}
    filters = summary.get("filters") or {}
    slim["filters"] = {
        k: filters.get(k) for k in (
            "price_range", "min_volume", "weight_profit", "weight_cv", "weight_volume", "verify_top",
        )
    }
    return slim


# ---------------------------------------------------------------------------
# 分析报告历史：多份报告 列表 / 二级详情 / 重命名 / 分享 / 删除
# ---------------------------------------------------------------------------

_REPORT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REPORTS_INIT = ".initialized"


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _report_dir(rid: Any) -> Optional[Path]:
    if not isinstance(rid, str) or not _REPORT_ID_RE.match(rid):
        return None
    base = REPORTS_DIR.resolve()
    p = (base / rid).resolve()
    try:
        p.relative_to(base)
    except ValueError:
        return None
    return p


def _ensure_reports_initialized() -> None:
    """首次使用报告库时，把旧版 output/report.html 导入为一份历史报告（只做一次）。"""
    marker = REPORTS_DIR / _REPORTS_INIT
    if marker.exists():
        return
    try:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    legacy = OUT_DIR / "report.html"
    if legacy.exists():
        try:
            d = REPORTS_DIR / "r-legacy"
            n = 2
            while d.exists():
                d = REPORTS_DIR / f"r-legacy-{n}"
                n += 1
            d.mkdir(parents=True)
            shutil.copy2(legacy, d / "report.html")
            csv_src = OUT_DIR / "top_items.csv"
            if csv_src.exists():
                shutil.copy2(csv_src, d / "top_items.csv")
            ts = legacy.stat().st_mtime
            created = datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
            name = "上次分析报告 · " + datetime.fromtimestamp(ts).strftime("%m月%d日 %H:%M")
            _write_json_atomic(d / "meta.json", {
                "id": d.name, "name": name, "created_at": created, "created_ts": ts,
                "summary": _load_last_summary(),
            })
        except Exception:  # noqa: BLE001
            pass
    try:
        marker.write_text("ok", encoding="utf-8")
    except OSError:
        pass


def _list_reports() -> List[Dict[str, Any]]:
    _ensure_reports_initialized()
    out: List[Dict[str, Any]] = []
    try:
        children = list(REPORTS_DIR.iterdir())
    except OSError:
        return out
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        meta = _read_json(child / "meta.json")
        if not meta or not (child / "report.html").exists():
            continue
        try:
            ts = float(meta.get("created_ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        bt = meta.get("backtest") if isinstance(meta.get("backtest"), dict) else None
        if bt is not None and not bt.get("n"):
            bt = None
        out.append({
            "id": child.name,
            "name": str(meta.get("name") or child.name),
            "created_at": str(meta.get("created_at") or ""),
            "created_ts": ts,
            "summary": meta.get("summary"),
            "backtest": bt,
        })
    out.sort(key=lambda r: (r["created_ts"], r["created_at"]), reverse=True)
    return out


# ---------------------------------------------------------------------------
# 推荐后价格回看（本地回测）：用当前 Steam 最低价对比报告归档时的价格
# ---------------------------------------------------------------------------

_BT_TOP_ITEMS = 10
_BT_CACHE_TTL = 6 * 3600.0  # 同一份报告 6 小时内重复点击直接用缓存，force=True 才强制重查


def _bt_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


def _bt_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


def _bt_bucket(days: float) -> Tuple[str, str]:
    if days < 3:
        return "b0", "3 天内"
    if days < 11:
        return "b7", "约 7 天"
    if days < 21:
        return "b14", "约 14 天"
    if days < 45:
        return "b30", "约 30 天"
    return "b45", "45 天以上"


def _report_items_for_backtest(d: Path, limit: int = _BT_TOP_ITEMS) -> List[Dict[str, Any]]:
    """从报告的 top_items.csv 取出前若干件带 Steam 价格的推荐饰品。"""
    csv_path = d / "top_items.csv"
    if not csv_path.exists():
        return []
    try:
        import csv

        import analyzer as _analyzer

        cn_to_key = {v: k for k, v in _analyzer.CSV_HEADERS_CN.items()}
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
    except Exception:  # noqa: BLE001
        return []
    items: List[Dict[str, Any]] = []
    for row in rows:
        norm = {cn_to_key.get(str(k), str(k)): str(v or "").strip() for k, v in row.items() if k is not None}
        name_en = norm.get("market_hash_name") or ""
        then = _bt_float(norm.get("steam_lowest_price"))
        if not name_en or then <= 0:
            continue
        items.append({
            "rank": _bt_int(norm.get("rank"), len(items) + 1),
            "name": norm.get("name") or name_en,
            "market_hash_name": name_en,
            "then_price": then,
        })
        if len(items) >= limit:
            break
    return items


def _backtest_report(rid: Any, force: bool = False) -> Dict[str, Any]:
    """回看一份报告里的推荐饰品：报告归档时的 Steam 最低价 vs 当前 Steam 最低价。"""
    d = _report_dir(rid)
    if not d or not d.exists() or not (d / "report.html").exists():
        return {"error": "报告不存在或已被删除"}
    meta = _read_json(d / "meta.json") or {"id": d.name}
    now_ts = time.time()
    bt = meta.get("backtest") if isinstance(meta.get("backtest"), dict) else None
    if bt and not force:
        updated = _bt_float(bt.get("updated_ts"))
        if updated and now_ts - updated < _BT_CACHE_TTL:
            return {"ok": True, "cached": True, "backtest": bt}
    items = _report_items_for_backtest(d)
    if not items:
        return {"error": "这份报告里没有可回看的推荐饰品（旧版报告可能没有 Steam 价格）"}
    try:
        import analyzer as _analyzer

        proxy = _analyzer._resolve_proxy("", False)
        cookie = _load_cookie_text(SECRETS_DIR / "steam_cookie.txt")
        fx_rates = _analyzer.fetch_fx_rates(10.0, proxy) or {}
    except Exception:  # noqa: BLE001
        return {"error": "回看前准备请求失败，请稍后再试"}

    def fetch_one(item: Dict[str, Any]) -> Tuple[Optional[float], str]:
        try:
            ob, err = _analyzer.fetch_steam_orderbook(
                item["market_hash_name"], cookie, 12.0, proxy,
                _analyzer.USD_TO_CNY, fx_rates,
            )
        except Exception as exc:  # noqa: BLE001
            return None, f"{type(exc).__name__}: {exc}"
        if ob and ob.get("lowest_price"):
            return float(ob["lowest_price"]), ""
        return None, str(err or "获取失败")

    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=3) as pool:
            fetched = list(pool.map(fetch_one, items))
    except Exception as exc:  # noqa: BLE001
        return {"error": f"回看失败：{type(exc).__name__}: {exc}"}

    results: List[Dict[str, Any]] = []
    errors: List[str] = []
    for item, (now_price, err) in zip(items, fetched):
        if now_price is None or now_price <= 0:
            errors.append(f"{item['name']}：{err or '获取失败'}")
            continue
        then = float(item["then_price"])
        change = (now_price - then) / then * 100.0
        results.append({
            "rank": item["rank"],
            "name": item["name"],
            "market_hash_name": item["market_hash_name"],
            "then_price": round(then, 2),
            "now_price": round(now_price, 2),
            "change_pct": round(change, 2),
        })
    if not results:
        detail = "；".join(errors[:3])
        return {"error": "当前价格都没能获取到（可能 Steam 限流或网络异常）" + (f"：{detail}" if detail else "")}

    created_ts = _bt_float(meta.get("created_ts"))
    if created_ts <= 0:
        try:
            created_ts = d.stat().st_mtime
        except OSError:
            created_ts = now_ts
    days_elapsed = max(0.0, (now_ts - created_ts) / 86400.0)
    changes = [x["change_pct"] for x in results]
    bucket_key, bucket_label = _bt_bucket(days_elapsed)
    bt_data: Dict[str, Any] = {
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "updated_ts": now_ts,
        "days_elapsed": round(days_elapsed, 1),
        "bucket": bucket_key,
        "bucket_label": bucket_label,
        "n": len(results),
        "up_count": sum(1 for c in changes if c > 0),
        "down_count": sum(1 for c in changes if c < 0),
        "avg_change_pct": round(sum(changes) / len(changes), 2),
        "failed_count": len(errors),
        "errors": errors[:5],
        "items": results,
        "note": "用报告归档时的 Steam 最低价对比当前 Steam 最低价，样本为报告前列可估值的饰品；不含手续费与成交差异，仅作参考，不构成收益承诺。",
    }
    meta["backtest"] = bt_data
    try:
        _write_json_atomic(d / "meta.json", meta)
    except OSError as exc:
        return {"error": f"保存回看结果失败：{exc}"}
    return {"ok": True, "backtest": bt_data}


def _backtest_stats(reports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """汇总各时间档（约 7 / 14 / 30 天）的回看平均表现。"""
    groups: Dict[str, Dict[str, Any]] = {}
    for r in reports:
        bt = r.get("backtest")
        if not isinstance(bt, dict) or not bt.get("n"):
            continue
        key = str(bt.get("bucket") or "b0")
        g = groups.setdefault(key, {
            "key": key, "label": str(bt.get("bucket_label") or key),
            "reports": 0, "items": 0, "up": 0, "down": 0, "_sum": 0.0,
        })
        n = _bt_int(bt.get("n"))
        g["reports"] += 1
        g["items"] += n
        g["_sum"] += _bt_float(bt.get("avg_change_pct")) * n
        g["up"] += _bt_int(bt.get("up_count"))
        g["down"] += _bt_int(bt.get("down_count"))
    order = ["b0", "b7", "b14", "b30", "b45"]
    out: List[Dict[str, Any]] = []
    for key in order:
        g = groups.get(key)
        if not g:
            continue
        items = g.pop("items")
        total = g.pop("_sum")
        g["items"] = items
        g["avg_change_pct"] = round(total / items, 2) if items else None
        out.append(g)
    return out


def _archive_report() -> Optional[str]:
    """分析成功后，把 output 里的报告文件归档为一份新的历史报告。"""
    src = OUT_DIR / "report.html"
    if not src.exists():
        return None
    latest = _read_json(OUT_DIR / "latest.json") or {}
    summary = _slim_summary(latest.get("summary"))
    now = datetime.now().astimezone()
    base = "r-" + now.strftime("%Y%m%d-%H%M%S")
    try:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    rid = base
    n = 2
    while (REPORTS_DIR / rid).exists():
        rid = f"{base}-{n}"
        n += 1
    d = REPORTS_DIR / rid
    try:
        d.mkdir(parents=True)
        shutil.copy2(src, d / "report.html")
        csv_src = OUT_DIR / "top_items.csv"
        if csv_src.exists():
            shutil.copy2(csv_src, d / "top_items.csv")
    except Exception:  # noqa: BLE001
        shutil.rmtree(d, ignore_errors=True)
        return None
    filters = (summary or {}).get("filters") or {}
    pr = filters.get("price_range") if isinstance(filters, dict) else None
    stamp = now.strftime("%m月%d日 %H:%M")
    if isinstance(pr, list) and len(pr) == 2:
        name = f"{_fmt_num(pr[0])}–{_fmt_num(pr[1])} 元 · {stamp}"
    else:
        name = f"分析报告 · {stamp}"
    created_at = str((summary or {}).get("generated_at") or now.isoformat(timespec="seconds"))
    meta = {"id": rid, "name": name, "created_at": created_at, "created_ts": time.time(), "summary": summary}
    try:
        _write_json_atomic(d / "meta.json", meta)
        marker = REPORTS_DIR / _REPORTS_INIT
        if not marker.exists():
            marker.write_text("ok", encoding="utf-8")
    except OSError:
        pass
    return rid


def _rename_report(rid: Any, name: Any) -> Dict[str, Any]:
    d = _report_dir(rid)
    if not d or not d.exists() or not (d / "report.html").exists():
        return {"error": "报告不存在或已被删除"}
    new_name = re.sub(r"[\r\n\t]+", " ", str(name or "")).strip()
    if not new_name:
        return {"error": "报告名称不能为空"}
    if len(new_name) > 60:
        return {"error": "报告名称不能超过 60 个字"}
    meta = _read_json(d / "meta.json") or {"id": d.name}
    meta["id"] = d.name
    meta["name"] = new_name
    meta["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        _write_json_atomic(d / "meta.json", meta)
    except OSError as exc:
        return {"error": f"保存失败：{exc}"}
    return {"ok": True, "report": {"id": d.name, "name": new_name}}


def _safe_filename(name: str, fallback: str = "分析报告") -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or ""))
    s = s.strip(" .")[:80].strip(" .")
    return s or fallback


def _share_report(rid: Any) -> Dict[str, Any]:
    d = _report_dir(rid)
    if not d or not d.exists() or not (d / "report.html").exists():
        return {"error": "报告不存在或已被删除"}
    meta = _read_json(d / "meta.json") or {}
    name = str(meta.get("name") or d.name)
    try:
        SHARE_DIR.mkdir(parents=True, exist_ok=True)
        fname = _safe_filename(name) + ".html"
        target = SHARE_DIR / fname
        shutil.copy2(d / "report.html", target)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"生成分享文件失败：{type(exc).__name__}: {exc}"}
    try:
        display = str(target.relative_to(APP_DIR))
    except ValueError:
        display = str(target)
    return {"ok": True, "path": str(target), "name": fname, "display_path": display}


def _delete_report(rid: Any) -> Dict[str, Any]:
    d = _report_dir(rid)
    if not d or not d.exists():
        return {"error": "报告不存在或已被删除"}
    try:
        shutil.rmtree(d)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"删除失败：{type(exc).__name__}: {exc}"}
    return {"ok": True}


# ---------------------------------------------------------------------------
# 库存管理（页面 2）：读取 Steam CS2 库存 + 用最低卖单估算价值
# ---------------------------------------------------------------------------

_INV_LOCK = threading.Lock()
_INV_FILE = OUT_DIR / "inventory.json"
_INV: Dict[str, Any] = {
    "loaded": False,
    "running": False,
    "stage": "",
    "current": 0,
    "total": 0,
    "error": "",
    "items": [],
    "fetched_at": "",
    "saved_ts": 0.0,
}


def _load_cookie_text(path: Path) -> str:
    try:
        text = secret_store.read_secret(path)
        return text if "=" in text else ""
    except Exception:  # noqa: BLE001
        return ""


def _clear_credentials() -> Dict[str, Any]:
    """清除本机保存的登录凭证与登录浏览器临时配置；不动分析报告与库存缓存。"""
    try:
        _stop_login()
    except Exception:  # noqa: BLE001
        pass
    removed: List[str] = []
    try:
        SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    for name in ("steam_cookie.txt", "buff_cookie.txt", "login_state.json", "login_cmd.json", "login_done.flag"):
        p = SECRETS_DIR / name
        try:
            if p.exists():
                p.unlink()
                removed.append(name)
        except OSError:
            pass
    profile = SECRETS_DIR / "browser_profile"
    if profile.exists():
        for _ in range(6):
            shutil.rmtree(profile, ignore_errors=True)
            if not profile.exists():
                break
            time.sleep(0.3)
        if not profile.exists():
            removed.append("browser_profile")
    with _AUTH_LOCK:
        _AUTH_CACHE.update({"steam": None, "buff": None, "sig_steam": None, "sig_buff": None})
    auth = _auth_status(True)
    return {"ok": True, "removed": removed, "auth": auth}


def _inv_load_cache() -> None:
    """进程内首次访问库存接口时，载入上次保存的缓存（只尝试一次）。"""
    with _INV_LOCK:
        if _INV["loaded"]:
            return
        _INV["loaded"] = True
    if not _INV_FILE.exists():
        return
    try:
        data = json.loads(_INV_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return
    with _INV_LOCK:
        _INV["items"] = [it for it in items if isinstance(it, dict)]
        _INV["fetched_at"] = str(data.get("fetched_at") or "")
        try:
            _INV["saved_ts"] = float(data.get("saved_ts") or 0.0)
        except (TypeError, ValueError):
            _INV["saved_ts"] = 0.0


def _inventory_snapshot() -> Dict[str, Any]:
    _inv_load_cache()
    with _INV_LOCK:
        items = list(_INV["items"])
        payload: Dict[str, Any] = {
            "running": _INV["running"],
            "stage": _INV["stage"],
            "current": _INV["current"],
            "total": _INV["total"],
            "error": _INV["error"],
            "fetched_at": _INV["fetched_at"],
            "items": items,
        }
    summary = inventory.summarize(items) if items else {"count": 0, "priced": 0, "total_value": 0.0, "tax_value": 0.0}
    payload.update(summary)
    marketable = [it for it in items if it.get("marketable")]
    payload["names_localized"] = bool(items) and all(bool(it.get("name_checked")) for it in marketable)
    return payload


def _run_inventory_refresh() -> None:
    cookie = _load_cookie_text(SECRETS_DIR / "steam_cookie.txt")
    try:
        import analyzer as _analyzer

        proxy = _analyzer._resolve_proxy("", False)
    except Exception:  # noqa: BLE001
        proxy = ""

    def progress(stage: str, cur: int, total: int) -> None:
        with _INV_LOCK:
            _INV["stage"] = stage
            _INV["current"] = cur
            _INV["total"] = total

    items: Optional[List[Dict[str, Any]]] = None
    err = ""
    try:
        items, err = inventory.refresh_inventory(cookie, proxy, progress)
    except Exception as exc:  # noqa: BLE001
        err = f"刷新库存出错：{type(exc).__name__}: {exc}"
    if items is None:
        with _INV_LOCK:
            _INV.update(running=False, stage="error", error=err or "刷新库存失败")
        return
    fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        inventory.save_cache(_INV_FILE, items, fetched_at)
    except Exception:  # noqa: BLE001
        pass
    with _INV_LOCK:
        _INV.update(running=False, stage="done", error="", items=items, fetched_at=fetched_at, saved_ts=time.time())


def _start_inventory_refresh() -> Dict[str, Any]:
    with _INV_LOCK:
        if _INV["running"]:
            return {"ok": True, "already": True}
    steam = _auth_status(False)["steam"]
    if not steam.get("logged_in"):
        if steam.get("state") == "expired":
            return {"error": "Steam 登录已过期，请先到「登录助手」页重新登录 Steam"}
        if steam.get("state") == "error":
            return {"error": "暂时无法确认 Steam 登录状态（网络异常），请稍后刷新重试"}
        return {"error": "未检测到 Steam 登录，请先到「登录助手」页登录 Steam"}
    with _INV_LOCK:
        _INV.update(running=True, stage="fetch", current=0, total=0, error="")
    threading.Thread(target=_run_inventory_refresh, daemon=True).start()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 登录助手（页面 2）：启动 login_helper.py --gui，读写状态文件
# ---------------------------------------------------------------------------

_LOGIN: Dict[str, Any] = {"proc": None, "started_at": 0.0, "cmd_seq": 0, "target": "both"}
_LOGIN_TARGETS = ("steam", "buff", "both")


def _helper_python() -> Optional[List[str]]:
    """寻找能运行 Playwright 的 Python；找不到返回 None。"""
    cands: List[List[str]] = []
    env = os.environ.get("SBA_PYTHON", "").strip()
    if env:
        cands.append([env])
    if not IS_FROZEN:
        cands.append([sys.executable])
    for rel in ("../AetherSwap/.venv/Scripts/python.exe", "../.venv/Scripts/python.exe", ".venv/Scripts/python.exe"):
        try:
            p = (APP_DIR / rel).resolve()
        except OSError:
            continue
        if p.exists():
            cands.append([str(p)])
    for exe in ("python", "py"):
        w = shutil.which(exe)
        if w:
            cands.append([w] + (["-3"] if exe == "py" else []))
    for c in cands:
        try:
            if Path(c[0]).exists():
                return c
        except OSError:
            continue
    return None


def _login_paths() -> Tuple[Path, Path, Path]:
    return SECRETS_DIR / "login_state.json", SECRETS_DIR / "login_done.flag", SECRETS_DIR / "login_helper.log"


def _login_cmd_path() -> Path:
    return SECRETS_DIR / "login_cmd.json"


def _login_running() -> bool:
    p = _LOGIN.get("proc")
    return p is not None and p.poll() is None


def _login_status() -> Dict[str, Any]:
    state_path, _, _ = _login_paths()
    st: Optional[Dict[str, Any]] = None
    try:
        if state_path.exists():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                st = data
    except Exception:  # noqa: BLE001
        st = None
    p = _LOGIN.get("proc")
    rc = p.returncode if (p is not None and p.poll() is not None) else None
    auth = _auth_status(False)
    return {
        "running": _login_running(),
        "state": st,
        "returncode": rc,
        "pages": (st or {}).get("pages") or [],
        "last_target": (st or {}).get("last_target") or _LOGIN.get("target") or "",
        "auth": auth,
        "steam_logged_in": bool(auth["steam"].get("logged_in")),
        "buff_logged_in": bool(auth["buff"].get("logged_in")),
        "helper_python": _helper_python() is not None,
        "helper_exists": (APP_DIR / "login_helper.py").exists(),
    }


def _request_login_finish() -> None:
    """通知登录助手保存并关闭浏览器；若 8 秒后仍未退出则强制结束进程。"""
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    _, done_path, _ = _login_paths()
    try:
        done_path.write_text("done", encoding="utf-8")
    except OSError:
        pass
    proc = _LOGIN.get("proc")
    if proc is not None and proc.poll() is None:
        def _watchdog() -> None:
            for _ in range(16):
                time.sleep(0.5)
                if proc.poll() is not None:
                    return
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_watchdog, daemon=True).start()


def _stop_login() -> None:
    proc = _LOGIN.get("proc")
    if proc is None or proc.poll() is not None:
        return
    _request_login_finish()
    for _ in range(12):
        if proc.poll() is not None:
            return
        time.sleep(0.25)
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001
        pass


def _send_login_cmd(target: str) -> None:
    """给正在运行的登录助手发命令：再打开 steam / buff / both 登录页。"""
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    seq = int(_LOGIN.get("cmd_seq") or 0) + 1
    _LOGIN["cmd_seq"] = seq
    _write_json_atomic(_login_cmd_path(), {"seq": seq, "target": target, "ts": time.time()})


def _start_login(target: str = "both") -> Dict[str, Any]:
    if target not in _LOGIN_TARGETS:
        target = "both"
    if _login_running():
        _send_login_cmd(target)
        return {"ok": True, "already": True}
    py = _helper_python()
    helper = APP_DIR / "login_helper.py"
    if not py:
        return {"error": "找不到可用的 Python 环境，无法启动登录浏览器。可以点击「改用备用登录方式」。"}
    if not helper.exists():
        return {"error": "应用目录缺少 login_helper.py，请重新解压分享包"}
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    state_path, done_path, log_path = _login_paths()
    for f in (state_path, done_path, _login_cmd_path()):
        try:
            f.unlink()
        except OSError:
            pass
    cmd = list(py) + [
        str(helper), "--gui",
        "--secrets-dir", str(SECRETS_DIR),
        "--state-file", str(state_path),
        "--done-file", str(done_path),
        "--target", target,
        "--cmd-file", str(_login_cmd_path()),
    ]
    if os.environ.get("SBA_HELPER_HEADLESS") == "1":
        cmd.append("--headless")
    popen_kwargs: Dict[str, Any] = {
        "cwd": str(APP_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": None,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW，不弹黑色控制台
    try:
        with open(log_path, "wb") as logf:
            popen_kwargs["stdout"] = logf
            proc = subprocess.Popen(cmd, **popen_kwargs)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"启动登录助手失败：{type(exc).__name__}: {exc}"}
    _LOGIN["proc"] = proc
    _LOGIN["started_at"] = time.time()
    _LOGIN["cmd_seq"] = 0
    _LOGIN["target"] = target
    return {"ok": True}


def _open_login_pages(target: str) -> Dict[str, Any]:
    if target not in _LOGIN_TARGETS:
        return {"error": f"未知的登录页目标：{target}"}
    return _start_login(target)


# ---------------------------------------------------------------------------
# 本地 HTTP 服务
# ---------------------------------------------------------------------------

_CT_HTML = "text/html; charset=utf-8"
_CT_JSON = "application/json; charset=utf-8"


class Handler(BaseHTTPRequestHandler):
    server_version = f"SteamBalanceMeter/{APP_VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默日志
        pass

    # ---- helpers ----
    def _send(self, code: int, ctype: str, body: bytes, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, obj: Dict[str, Any]) -> None:
        self._send(code, _CT_JSON, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_json(self) -> Dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _origin_ok(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True  # 本机脚本/调试请求
        port = self.server.server_port
        return origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802
        self._touch_activity()
        try:
            self._route_get()
        except Exception as exc:  # noqa: BLE001
            self._internal_error(exc)

    def _touch_activity(self) -> None:
        # 任何请求都说明页面还活着：刷新心跳，避免浏览器在后台把计时器降频时被误判为已关闭
        _HB["last"] = time.time()
        _HB["seen"] = True

    def _internal_error(self, exc: BaseException) -> None:
        # 未预期异常也返回 JSON 错误，而不是直接断开连接让前端只看到 “Failed to fetch”
        try:
            self._json(500, {"error": f"服务内部错误：{type(exc).__name__}: {exc}"})
        except Exception:  # noqa: BLE001
            pass

    def _route_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            ui = _res_dir() / "ui.html"
            if not ui.exists():
                self._send(500, _CT_HTML, "<h1>ui.html missing</h1>".encode("utf-8"))
                return
            self._send(200, _CT_HTML, ui.read_bytes())
            return
        if path == "/favicon.ico":
            icon = _res_dir() / "icon.ico"
            if icon.exists():
                self._send(200, "image/x-icon", icon.read_bytes())
            else:
                self._send(204, "image/x-icon", b"")
            return
        if path == "/api/status":
            self._send(200, _CT_JSON, json.dumps(_status(), ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/job":
            qs = parse_qs(parsed.query)
            try:
                after = max(0, int((qs.get("after") or ["0"])[0]))
            except ValueError:
                after = 0
            with _LOCK:
                lines = JOB["lines"]
                total = len(lines)
                chunk = lines[after:] if after < total else []
                payload = {
                    "seq": JOB["seq"],
                    "running": JOB["running"],
                    "done": JOB["done"],
                    "success": JOB["success"],
                    "stopped": JOB["stopped"],
                    "error": JOB["error"],
                    "progress": dict(JOB["progress"]),
                    "lines": chunk,
                    "next": total,
                    "started_at": JOB["started_at"],
                    "report_id": JOB.get("report_id"),
                }
            self._json(200, payload)
            return
        if path == "/api/result":
            qs = parse_qs(parsed.query)
            rid = (qs.get("id") or [""])[0]
            if rid:
                d = _report_dir(rid)
                meta = _read_json(d / "meta.json") if d else None
                if not meta:
                    self._json(404, {"error": "报告不存在或已被删除"})
                    return
                self._json(200, {"summary": meta.get("summary"), "name": meta.get("name")})
                return
            summary = _load_last_summary()
            if not summary:
                self._json(404, {"error": "还没有生成报告"})
                return
            self._json(200, {"summary": summary})
            return
        if path == "/api/inventory":
            self._json(200, _inventory_snapshot())
            return
        if path == "/api/login/status":
            self._json(200, _login_status())
            return
        if path == "/api/auth/status":
            qs = parse_qs(parsed.query)
            force = (qs.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
            self._json(200, {"auth": _auth_status(force)})
            return
        if path == "/api/reports":
            reports = _list_reports()
            self._json(200, {"reports": reports, "backtest_stats": _backtest_stats(reports)})
            return
        if path == "/report" or path.startswith("/report/"):
            rid = path[len("/report/"):] if path.startswith("/report/") else ""
            report_file: Optional[Path] = None
            if rid:
                d = _report_dir(rid)
                if d:
                    report_file = d / "report.html"
            else:
                reports = _list_reports()
                if reports:
                    report_file = REPORTS_DIR / reports[0]["id"] / "report.html"
            if report_file is None or not report_file.exists():
                self._send(404, _CT_HTML, "<meta charset='utf-8'><p>还没有报告。</p>".encode("utf-8"))
                return
            self._send(200, _CT_HTML, report_file.read_bytes())
            return
        self._json(404, {"error": "not found"})

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        self._touch_activity()
        try:
            self._route_post()
        except Exception as exc:  # noqa: BLE001
            self._internal_error(exc)

    def _route_post(self) -> None:
        path = urlparse(self.path).path
        if not self._origin_ok():
            self._json(403, {"error": "forbidden"})
            return
        if path == "/api/heartbeat":
            _HB["last"] = time.time()
            _HB["seen"] = True
            self._json(200, {"ok": True})
            return
        if path == "/api/close":
            _HB["shutdown"] = True
            self._json(200, {"ok": True})
            return
        if path == "/api/run":
            if JOB["running"]:
                self._json(409, {"error": "已有分析正在进行，请稍候"})
                return
            body = self._read_json()
            try:
                params = _validate(body)
            except _BadInput as exc:
                self._json(400, {"error": str(exc)})
                return
            with _LOCK:
                global _JOB_THREAD
                JOB["seq"] += 1
                seq = JOB["seq"]
                JOB.update({
                    "running": True, "done": False, "success": False, "stopped": False,
                    "error": "", "lines": [], "started_at": time.time(), "finished_at": 0.0,
                    "progress": {"stage": "starting", "current": 0, "total": 0},
                    "report_id": None,
                })
                _STOP["stop"] = False
                _STOP["fired"] = False
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            _JOB_THREAD = threading.Thread(target=_run_job, args=(seq, params), daemon=True)
            _JOB_THREAD.start()
            self._json(200, {"ok": True, "seq": seq})
            return
        if path == "/api/inventory/refresh":
            res = _start_inventory_refresh()
            if res.get("error"):
                self._json(400, res)
            else:
                self._json(200, res)
            return
        if path == "/api/login/start":
            body = self._read_json()
            target = str(body.get("target") or "both").strip().lower()
            if target not in _LOGIN_TARGETS:
                target = "both"
            res = _start_login(target)
            if res.get("error"):
                self._json(400, res)
            else:
                self._json(200, res)
            return
        if path == "/api/login/open":
            body = self._read_json()
            target = str(body.get("target") or "both").strip().lower()
            if target not in _LOGIN_TARGETS:
                self._json(400, {"error": "target 只能是 steam / buff / both"})
                return
            res = _open_login_pages(target)
            if res.get("error"):
                self._json(400, res)
            else:
                self._json(200, res)
            return
        if path == "/api/login/finish":
            _request_login_finish()
            self._json(200, {"ok": True})
            return
        if path == "/api/auth/clear":
            self._json(200, _clear_credentials())
            return
        if path == "/api/reports/backtest":
            body = self._read_json()
            res = _backtest_report(body.get("id"), force=bool(body.get("force")))
            self._json(400 if res.get("error") else 200, res)
            return
        if path == "/api/reports/rename":
            body = self._read_json()
            res = _rename_report(body.get("id"), body.get("name"))
            self._json(400 if res.get("error") else 200, res)
            return
        if path == "/api/reports/delete":
            body = self._read_json()
            res = _delete_report(body.get("id"))
            self._json(400 if res.get("error") else 200, res)
            return
        if path == "/api/reports/share":
            body = self._read_json()
            res = _share_report(body.get("id"))
            self._json(400 if res.get("error") else 200, res)
            return
        if path == "/api/stop":
            if JOB["running"]:
                _STOP["stop"] = True
                self._json(200, {"ok": True, "message": "正在停止…"})
            else:
                self._json(200, {"ok": True, "message": "当前没有进行中的分析"})
            return
        if path == "/api/open":
            body = self._read_json()
            target = str(body.get("target") or "")
            rid = body.get("report_id")
            try:
                if target in ("csv", "browser", "folder"):
                    base = OUT_DIR
                    if rid:
                        d = _report_dir(rid)
                        if not d or not d.exists():
                            self._json(404, {"error": "报告不存在或已被删除"})
                            return
                        base = d
                    if target == "csv":
                        f = base / "top_items.csv"
                        if not f.exists():
                            self._json(404, {"error": "还没有 top_items.csv"})
                            return
                        os.startfile(str(f))  # type: ignore[attr-defined]
                    elif target == "folder":
                        base.mkdir(parents=True, exist_ok=True)
                        os.startfile(str(base))  # type: ignore[attr-defined]
                    else:
                        f = base / "report.html"
                        if not f.exists():
                            self._json(404, {"error": "还没有报告"})
                            return
                        webbrowser.open(f.resolve().as_uri())
                elif target in ("share_file", "share_folder"):
                    raw = str(body.get("path") or "").strip()
                    if not raw:
                        self._json(400, {"error": "缺少分享文件路径"})
                        return
                    p = Path(raw).resolve()
                    share_root = SHARE_DIR.resolve()
                    try:
                        p.relative_to(share_root)
                    except ValueError:
                        self._json(403, {"error": "只能打开分享目录里的文件"})
                        return
                    if target == "share_file":
                        if not p.is_file():
                            self._json(404, {"error": "分享文件不存在"})
                            return
                        os.startfile(str(p))  # type: ignore[attr-defined]
                    else:
                        folder = p if p.is_dir() else p.parent
                        if not folder.exists():
                            self._json(404, {"error": "分享文件夹不存在"})
                            return
                        os.startfile(str(folder))  # type: ignore[attr-defined]
                elif target == "login":
                    bat = APP_DIR / "登录助手.bat"
                    if not bat.exists():
                        self._json(404, {"error": "没有找到 登录助手.bat"})
                        return
                    subprocess.Popen(["cmd", "/c", "start", "", str(bat)], cwd=str(APP_DIR))
                else:
                    self._json(400, {"error": "unknown target"})
                    return
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "not found"})


# ---------------------------------------------------------------------------
# 打开窗口
# ---------------------------------------------------------------------------

_BROWSERS = [
    (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
    (os.environ.get("ProgramFiles", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
    (os.environ.get("LocalAppData", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    (os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
    (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
    (os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
]


def _find_browser() -> Optional[str]:
    for base, *parts in _BROWSERS:
        if not base:
            continue
        p = Path(base).joinpath(*parts)
        if p.exists():
            return str(p)
    return None


def _open_window(url: str) -> None:
    if os.environ.get("SBA_NO_OPEN"):
        return
    exe = _find_browser()
    if exe:
        try:
            subprocess.Popen(
                [
                    exe,
                    f"--app={url}",
                    "--window-size=1180,860",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-features=msEdgeSidebarV2",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass


def _serve() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # 旧版本留下的明文 Cookie 在启动时原地升级为 DPAPI 加密格式（失败则保持原样，读取逻辑仍兼容明文）
    try:
        secret_store.migrate_plaintext([SECRETS_DIR / "steam_cookie.txt", SECRETS_DIR / "buff_cookie.txt"])
    except Exception:  # noqa: BLE001
        pass
    server = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("SBA_PORT") or 0)), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    _open_window(url)
    started = time.time()
    try:
        while True:
            time.sleep(0.35)
            now = time.time()
            if _HB["shutdown"]:
                break
            # 页面开着时会持续发心跳；但浏览器在窗口最小化/被完全遮挡时会把计时器降频，
            # 因此只在长时间（10 分钟）完全没有任何心跳和请求时才兜底退出。
            # 正常关闭窗口由 pagehide 的 /api/close 立即触发退出，不受此超时影响。
            if _HB["seen"]:
                if now - _HB["last"] > 600:
                    break
            elif now - started > 1800:
                break
    except KeyboardInterrupt:
        pass
    finally:
        try:
            _stop_login()
        except Exception:  # noqa: BLE001
            pass
        try:
            server.shutdown()
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0


def main() -> int:
    if "--cli" in sys.argv:
        # 命令行直通：余额差分仪.exe --cli --min-price 5 ...（方便调试或脚本调用）
        idx = sys.argv.index("--cli")
        try:
            import analyzer

            return int(analyzer.main(sys.argv[idx + 1:]) or 0)
        except Exception as exc:  # noqa: BLE001
            try:
                print(f"错误: {exc}", file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass
            return 1
    return _serve()


if __name__ == "__main__":
    raise SystemExit(main())
