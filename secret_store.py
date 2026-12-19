#!/usr/bin/env python3
"""本机登录凭证的加密存取（Windows DPAPI）。

- Windows 下用当前 Windows 用户的 DPAPI 密钥加密后写入 `.secrets/*.txt`，落盘格式为
  `DPAPI1:<base64>`；换一个 Windows 账户或换一台电脑都无法解密，降低文件被顺手拷走 /
  同步网盘 / 被打包上传时的泄露风险。
- 兼容旧版本留下的明文 Cookie：读取时自动识别，下次保存（登录助手保存 / 启动时迁移）自动升级为加密格式。
- 非 Windows 平台或 DPAPI 调用失败时退回明文（仅供开发调试，正式分发面向 Windows）。
- 本模块不联网、不打印凭证内容。
"""
from __future__ import annotations

import base64
import os
import sys
from pathlib import Path
from typing import Iterable

MAGIC = "DPAPI1:"
_IS_WIN = sys.platform == "win32"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _dpapi(data: bytes, protect: bool) -> bytes:
    """调用 Windows DPAPI 加/解密（仅当前用户可解密）。"""
    import ctypes
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    if not data:
        return b""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _DATA_BLOB()
    in_blob.cbData = len(data)
    in_blob.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    out_blob = _DATA_BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    fn.restype = wintypes.BOOL
    ok = fn(ctypes.byref(in_blob), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob))
    if not ok:
        raise OSError(ctypes.get_last_error(), "DPAPI 操作失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def is_protected_raw(raw: str) -> bool:
    return (raw or "").strip().startswith(MAGIC)


def protect_text(text: str) -> str:
    """明文 → 落盘字符串（Windows 下加密；失败或非 Windows 时原样返回）。"""
    raw = text or ""
    if not raw or not _IS_WIN:
        return raw
    try:
        enc = _dpapi(raw.encode("utf-8"), True)
        return MAGIC + base64.b64encode(enc).decode("ascii")
    except Exception:  # noqa: BLE001
        return raw


def unprotect_text(raw: str) -> str:
    """落盘字符串 → 明文；旧明文原样返回；加密内容无法解密时返回空字符串。"""
    text = (raw or "").strip()
    if not text.startswith(MAGIC):
        return text
    if not _IS_WIN:
        return ""
    try:
        dec = _dpapi(base64.b64decode(text[len(MAGIC):]), False)
        return dec.decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""


def read_secret(path: Path) -> str:
    """读取凭证文件，自动识别加密 / 旧明文；不存在或无法读取返回空字符串。"""
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    return unprotect_text(raw).strip()


def write_secret(path: Path, text: str) -> None:
    """加密并原子写入凭证文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = protect_text(text or "")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def is_encrypted_file(path: Path) -> bool:
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return is_protected_raw(raw)


def migrate_plaintext(paths: Iterable[Path]) -> int:
    """把旧的明文凭证文件原地升级为加密格式；返回升级数量。"""
    count = 0
    for p in paths:
        p = Path(p)
        try:
            if not p.exists():
                continue
            raw = p.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not raw or is_protected_raw(raw) or not _IS_WIN:
            continue
        if "=" not in raw:
            continue
        try:
            write_secret(p, raw)
            count += 1
        except OSError:
            continue
    return count
