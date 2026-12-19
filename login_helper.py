#!/usr/bin/env python3
"""登录助手：打开专用浏览器窗口，手动登录后把凭证保存到本机 .secrets。

两种用法：
1. 独立运行（双击 登录助手.bat / 登录助手.py）：
   打开浏览器，登录完成后在黑色窗口按回车保存。
2. 图形界面模式（--gui，由「余额差分仪」的「登录助手」页面启动）：
   打开浏览器后持续检测登录状态并自动保存，界面点“完成”时关闭浏览器。

只保存登录凭证到本机，不读取/保存密码，不发送任何交易请求。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path

import secret_store

ROOT = Path(__file__).resolve().parent
SECRETS = ROOT / ".secrets"
PROFILE = SECRETS / "browser_profile"

STEAM_LOGIN_COOKIES = ("steamLoginSecure", "steamLogin")
BUFF_LOGIN_COOKIES = ("session", "csrf_token")
STEAM_LOGIN_URL = "https://steamcommunity.com/login/home/?goto=market%2F"
BUFF_LOGIN_URL = "https://buff.163.com/"
# "both" 先开 Buff 再开 Steam，让 Steam 标签页最后打开并处于前台
TARGET_SITES = {"steam": ["steam"], "buff": ["buff"], "both": ["buff", "steam"]}
SITE_URLS = {"steam": STEAM_LOGIN_URL, "buff": BUFF_LOGIN_URL}


def _site_of(url: str) -> str:
    u = (url or "").lower()
    if "buff.163.com" in u:
        return "buff"
    if "steamcommunity.com" in u or "steampowered.com" in u:
        return "steam"
    return ""


def _open_target(context, target: str, *, headless: bool, pages_state: list) -> list:
    """在登录浏览器里打开指定登录页：steam / buff / both；已打开的直接切到前台。"""
    sites = TARGET_SITES.get(target) or TARGET_SITES["both"]
    for site in sites:
        if headless and site in pages_state:
            continue
        url = SITE_URLS[site]
        page = None
        try:
            for pg in context.pages:
                try:
                    if not pg.is_closed() and _site_of(pg.url) == site:
                        page = pg
                        break
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            page = None
        if page is not None:
            try:
                page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            if site not in pages_state:
                pages_state.append(site)
            continue
        try:
            blank = None
            for pg in context.pages:
                try:
                    if not pg.is_closed() and (pg.url or "") in ("about:blank", ""):
                        blank = pg
                        break
                except Exception:  # noqa: BLE001
                    continue
            page = blank or context.new_page()
            if not headless:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                except Exception:  # noqa: BLE001
                    pass
                if site == "buff":
                    # Buff 首页的登录弹窗由页面脚本控制，加载后尝试自动弹出
                    try:
                        page.wait_for_timeout(900)
                        page.evaluate(
                            "() => { try { if (window.loginModule && window.loginModule.showLogin) window.loginModule.showLogin(); } catch (e) {} }"
                        )
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    page.bring_to_front()
                except Exception:  # noqa: BLE001
                    pass
            if site not in pages_state:
                pages_state.append(site)
        except Exception:  # noqa: BLE001
            continue
    return pages_state


def _proxy_alive(port: int = 7897) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


def _format_cookies(cookies: list) -> str:
    parts = []
    for c in cookies:
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "").strip()
        if name and value:
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def _collect(context):
    """读取当前浏览器 Cookie，返回 (steam_cookies, buff_cookies, steam_ok, buff_ok)；浏览器已关闭时返回 None。"""
    try:
        cookies = context.cookies()
    except Exception:  # noqa: BLE001
        return None
    steam = [c for c in cookies if "steamcommunity.com" in str(c.get("domain", ""))]
    buff = [c for c in cookies if "buff.163.com" in str(c.get("domain", ""))]
    steam_ok = any(c.get("name") in STEAM_LOGIN_COOKIES for c in steam)
    buff_ok = any(c.get("name") in BUFF_LOGIN_COOKIES for c in buff)
    return steam, buff, steam_ok, buff_ok


def _save(secrets: Path, kind: str, cookies: list) -> None:
    if not cookies:
        return
    secrets.mkdir(parents=True, exist_ok=True)
    target = secrets / ("steam_cookie.txt" if kind == "steam" else "buff_cookie.txt")
    text = _format_cookies(cookies)
    # 内容没变就不重复写盘（避免界面侧因为文件变化反复重新检测登录状态）
    try:
        if target.exists() and secret_store.read_secret(target) == text:
            return
    except Exception:  # noqa: BLE001
        pass
    # Windows 下用当前用户 DPAPI 加密后写入，落盘文件不是明文
    secret_store.write_secret(target, text)


def _cleanup_profile(secrets: Path) -> None:
    """清掉登录浏览器留下的临时配置目录（里面可能残留登录态）。"""
    profile = secrets / "browser_profile"
    for _ in range(6):
        if not profile.exists():
            return
        shutil.rmtree(profile, ignore_errors=True)
        if not profile.exists():
            return
        time.sleep(0.4)


def _write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _save_cookies(secrets: Path, steam, buff, steam_ok: bool, buff_ok: bool, saved: dict) -> None:
    if steam_ok:
        _save(secrets, "steam", steam)
        saved["steam"] = True
    if buff_ok:
        _save(secrets, "buff", buff)
        saved["buff"] = True


def run_standalone(secrets: Path) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        print("启动失败：找不到浏览器组件。")
        print(f"详细信息：{type(exc).__name__}: {exc}")
        print("请把这段文字发给 AI 助手处理。")
        return 1

    secrets.mkdir(parents=True, exist_ok=True)
    profile = secrets / "browser_profile"
    use_proxy = _proxy_alive()
    print("=" * 56)
    print("  Steam / Buff 登录助手")
    print("=" * 56)
    print("接下来会弹出一个浏览器窗口，并同时打开 Steam 和 Buff 的登录页。")
    print("1. 在 Steam 标签页登录你的 Steam 账号（扫码或账号密码都可以）。")
    print("2. 想顺便保存 Buff 登录的话，切到 Buff 标签页登录一下（可跳过）。")
    print("3. 登录好了，回到这个黑色窗口，按一下【回车键】。")
    print("提示：登录信息只保存在你自己电脑的这个文件夹里，不会上传。")
    print("     不需要填密码给任何人，登录完成后可以直接关闭这个窗口。")
    print("-" * 56)
    if not use_proxy:
        print("提示：没有检测到本机代理（127.0.0.1:7897），将直接连接。")
        print("      如果网页打不开，请先启动 Clash Verge 再重新双击本文件。")
    print()

    launch_kwargs = {
        "headless": False,
        "viewport": {"width": 1280, "height": 860},
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if use_proxy:
        launch_kwargs["proxy"] = {"server": "http://127.0.0.1:7897"}

    saved = {"steam": False, "buff": False}
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(str(profile), **launch_kwargs)
        _open_target(context, "both", headless=False, pages_state=[])
        print("浏览器窗口已经打开（Steam 标签页在前，Buff 标签页在旁），请去窗口里操作。")
        input("登录完成后，请在这里按一下【回车键】... ")

        col = _collect(context)
        if col:
            steam, buff, steam_ok, buff_ok = col
            _save_cookies(secrets, steam, buff, steam_ok, buff_ok, saved)

        if saved["steam"]:
            print("[成功] Steam 登录信息已保存。")
        else:
            stale = secrets / "steam_cookie.txt"
            if stale.exists():
                try:
                    stale.unlink()
                except OSError:
                    pass
            print("[未检测到] 还没有登录 Steam。可以先不登录：只做 Buff 实时价和 Steam 卖单墙也能用。")
        if saved["buff"]:
            print("[成功] Buff 登录信息已保存。")
        else:
            print("[提示] 没有保存 Buff 登录信息（这项是可选的，不影响基础功能）。")
        try:
            context.close()
        except Exception:  # noqa: BLE001
            pass
        _cleanup_profile(secrets)

    if saved["steam"] or saved["buff"]:
        print("\n全部搞定！现在可以关掉这个黑色窗口，然后告诉 AI 助手：已经登录好了。")
    else:
        print("\n没有检测到任何登录信息。可以重新双击本文件再试一次。")
    return 0


def run_gui(
    secrets: Path, state_file: Path, done_file: Path, headless: bool = False,
    target: str = "both", cmd_file: Path | None = None,
) -> int:
    """图形界面模式：打开浏览器窗口（默认同时打开 Steam 与 Buff 登录页），
    持续检测并自动保存凭证；界面可以发命令再打开某个/两个登录页，点完成后关闭。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        _write_json(state_file, {"stage": "error", "error": f"找不到浏览器组件（Playwright）：{type(exc).__name__}"})
        return 1

    secrets.mkdir(parents=True, exist_ok=True)
    profile = secrets / "browser_profile"
    use_proxy = _proxy_alive()
    saved = {"steam": False, "buff": False}
    pages_state: list = []
    started = time.time()
    closed = False
    target = target if target in TARGET_SITES else "both"

    def report(stage: str, **extra) -> None:
        data = {
            "stage": stage,
            "proxy": use_proxy,
            "steam": bool(extra.pop("steam", False)),
            "buff": bool(extra.pop("buff", False)),
            "saved": dict(saved),
            "elapsed": int(time.time() - started),
            "pages": list(pages_state),
        }
        data.update(extra)
        _write_json(state_file, data)

    def read_cmd() -> tuple:
        if cmd_file is None:
            return 0, ""
        try:
            data = json.loads(cmd_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return 0, ""
        if not isinstance(data, dict):
            return 0, ""
        try:
            seq = int(data.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        return seq, str(data.get("target") or "")

    report("opening")
    try:
        with sync_playwright() as p:
            kwargs = {
                "headless": headless,
                "viewport": {"width": 1280, "height": 860},
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if use_proxy:
                kwargs["proxy"] = {"server": "http://127.0.0.1:7897"}
            context = p.chromium.launch_persistent_context(str(profile), **kwargs)
            _open_target(context, target, headless=headless, pages_state=pages_state)
            report("waiting", pages=pages_state, last_target=target)
            cmd_seq = 0
            last_target = target
            while True:
                if done_file.exists():
                    break
                if time.time() - started > 1500:  # 25 分钟无操作自动结束
                    break
                col = _collect(context)
                if col is None:
                    closed = True
                    break
                steam, buff, steam_ok, buff_ok = col
                _save_cookies(secrets, steam, buff, steam_ok, buff_ok, saved)
                seq, want = read_cmd()
                if seq > cmd_seq and want in TARGET_SITES:
                    cmd_seq = seq
                    last_target = want
                    _open_target(context, want, headless=headless, pages_state=pages_state)
                report(
                    "waiting", steam=steam_ok, buff=buff_ok, pages=pages_state,
                    last_cmd_seq=cmd_seq, last_target=last_target,
                )
                time.sleep(0.8)
            # 关闭浏览器前尽量再保存一次
            if not closed:
                col = _collect(context)
                if col:
                    steam, buff, steam_ok, buff_ok = col
                    _save_cookies(secrets, steam, buff, steam_ok, buff_ok, saved)
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
            _cleanup_profile(secrets)
    except Exception as exc:  # noqa: BLE001
        _write_json(state_file, {"stage": "error", "error": f"{type(exc).__name__}: {exc}", "saved": dict(saved)})
        return 1

    report(
        "done" if saved["steam"] else "closed",
        steam=saved["steam"],
        buff=saved["buff"],
        closed=closed,
    )
    return 0 if saved["steam"] else 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Steam / Buff 登录助手")
    ap.add_argument("--gui", action="store_true", help="图形界面模式（由应用启动）")
    ap.add_argument("--secrets-dir", default="", help="凭证目录（默认同目录 .secrets）")
    ap.add_argument("--state-file", default="", help="界面模式的状态文件")
    ap.add_argument("--done-file", default="", help="界面模式的完成信号文件")
    ap.add_argument("--target", choices=["steam", "buff", "both"], default="both", help="打开哪些登录页（默认 both）")
    ap.add_argument("--cmd-file", default="", help="界面模式附加命令文件（用于再打开指定登录页）")
    ap.add_argument("--headless", action="store_true", help="仅用于自动化测试")
    args = ap.parse_args(argv)

    secrets = Path(args.secrets_dir).resolve() if args.secrets_dir else SECRETS
    if args.gui:
        if not args.state_file:
            return 2
        state_file = Path(args.state_file)
        done_file = Path(args.done_file) if args.done_file else secrets / "login_done.flag"
        cmd_file = Path(args.cmd_file) if args.cmd_file else None
        return run_gui(
            secrets, state_file, done_file, headless=args.headless,
            target=args.target, cmd_file=cmd_file,
        )
    return run_standalone(secrets)


if __name__ == "__main__":
    raise SystemExit(main())
