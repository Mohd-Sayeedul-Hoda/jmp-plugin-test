"""Keeps the pairing secret out of plain text where the platform allows it.

Windows: DPAPI (CryptProtectData), the per-user encryption Windows itself uses for
saved passwords. Only the same Windows user on the same machine can decrypt it, no
password prompt, no extra package. Stored as "dpapi:" + base64.

Elsewhere (macOS, Linux for development): "plain:" + the secret, in a file only the
owner can read (pairing.save_pairing sets 0600).

unprotect() returns None for anything it cannot read back (another user's or another
machine's DPAPI blob, an unknown scheme), so the caller asks for a new token.
"""

from __future__ import annotations

import base64
import sys

_ENTROPY = b"com.tymeline.jmp pairing"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def protect(secret: str) -> str:
    if sys.platform == "win32":
        try:
            return "dpapi:" + base64.b64encode(_dpapi_protect(secret.encode("utf-8"))).decode("ascii")
        except OSError:
            pass  # DPAPI unavailable (rare): fall back to the owner-only file
    return "plain:" + secret


def unprotect(stored: str) -> str | None:
    scheme, _, body = (stored or "").partition(":")
    if scheme == "plain":
        return body or None
    if scheme == "dpapi":
        try:
            return _dpapi_unprotect(base64.b64decode(body)).decode("utf-8") or None
        except (OSError, ValueError, AttributeError):
            return None
    return None


def is_encrypted(stored: str) -> bool:
    return (stored or "").startswith("dpapi:")


# ── Windows DPAPI through ctypes ──────────────────────────────────────────────


def _dpapi_protect(data: bytes) -> bytes:
    return _dpapi(data, protect=True)


def _dpapi_unprotect(data: bytes) -> bytes:
    return _dpapi(data, protect=False)


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> tuple[Blob, object]:
        buf = ctypes.create_string_buffer(raw, len(raw))
        return Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(Blob), ctypes.c_void_p if not protect else wintypes.LPCWSTR,
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    ]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    data_in, _keep_in = blob(data)
    entropy, _keep_entropy = blob(_ENTROPY)
    out = Blob()
    if not fn(ctypes.byref(data_in), None, ctypes.byref(entropy), None, None,
              _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        raise OSError(f"DPAPI {'protect' if protect else 'unprotect'} failed (error {ctypes.GetLastError()})")  # type: ignore[attr-defined]
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
