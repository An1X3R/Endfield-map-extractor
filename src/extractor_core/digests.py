"""Stream the same SHA-256 bytes on Windows and portable Python builds."""
from __future__ import annotations

from collections.abc import Iterable
import ctypes
import hashlib
import os
from pathlib import Path
from typing import BinaryIO


if os.name == "nt":
    # Some embedded Python distributions build OpenSSL without SHA extensions.
    _bcrypt = ctypes.WinDLL("bcrypt")
    _handle = ctypes.c_void_p
    _out = ctypes.POINTER(_handle)
    _size = ctypes.c_ulong
    _bcrypt.BCryptOpenAlgorithmProvider.argtypes = [_out, ctypes.c_wchar_p, ctypes.c_wchar_p, _size]
    _bcrypt.BCryptCreateHash.argtypes = [_handle, _out, _handle, _size, _handle, _size, _size]
    _bcrypt.BCryptHashData.argtypes = [_handle, _handle, _size, _size]
    _bcrypt.BCryptFinishHash.argtypes = [_handle, _handle, _size, _size]
    _bcrypt.BCryptDestroyHash.argtypes = [_handle]
    _bcrypt.BCryptCloseAlgorithmProvider.argtypes = [_handle, _size]


def _check(status: int, operation: str) -> None:
    if status < 0:
        raise OSError(f"Windows SHA-256 {operation} failed: NTSTATUS=0x{status & 0xffffffff:08X}")


def sha256_blocks(blocks: Iterable[bytes]) -> str:
    if os.name != "nt":
        digest = hashlib.sha256()
        for block in blocks:
            digest.update(block)
        return digest.hexdigest()

    algorithm = _handle()
    state = _handle()
    _check(_bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), "SHA256", None, 0), "open")
    try:
        _check(_bcrypt.BCryptCreateHash(algorithm, ctypes.byref(state), None, 0, None, 0, 0), "create")
        try:
            for block in blocks:
                # BCrypt accepts an unsigned 32-bit byte count per update.
                if len(block) <= 0xffffffff:
                    _check(_bcrypt.BCryptHashData(state, block, len(block), 0), "update")
                else:
                    for offset in range(0, len(block), 1024**2):
                        part = block[offset:offset + 1024**2]
                        _check(_bcrypt.BCryptHashData(state, part, len(part), 0), "update")
            output = ctypes.create_string_buffer(32)
            _check(_bcrypt.BCryptFinishHash(state, output, len(output), 0), "finish")
            return output.raw.hex()
        finally:
            _check(_bcrypt.BCryptDestroyHash(state), "destroy")
    finally:
        _check(_bcrypt.BCryptCloseAlgorithmProvider(algorithm, 0), "close")


def sha256_bytes(data: bytes) -> str:
    if len(data) < 4096 or os.name != "nt":
        return hashlib.sha256(data).hexdigest()
    return sha256_blocks((data,))


def sha256_stream(stream: BinaryIO) -> str:
    return sha256_blocks(iter(lambda: stream.read(1024 * 1024), b""))


def sha256_path(path: Path) -> str:
    with path.open("rb") as stream:
        return sha256_stream(stream)
