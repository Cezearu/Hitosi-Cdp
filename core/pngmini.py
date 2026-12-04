"""极简 PNG 解码（仅 8bit RGB/RGBA、非隔行），用于 FULL 按钮像素亮度判定，零依赖。"""

from __future__ import annotations

import struct
import zlib

__all__ = ["decode_png", "PngError"]


class PngError(ValueError):
    pass


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png(data: bytes, max_row: int | None = None) -> tuple[int, int, bytes]:
    """返回 (width, decoded_height, rgb_bytes)；传入 max_row 时解码到指定行即提前停止。"""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise PngError("not a png")

    pos = 8
    width = height = 0
    color_type = bit_depth = interlace = 0
    idat = bytearray()

    while pos < len(data):
        if pos + 8 > len(data):
            break
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break

    if bit_depth != 8 or interlace != 0:
        raise PngError(f"unsupported png: depth={bit_depth} interlace={interlace}")
    if color_type == 2:
        bpp = 3
    elif color_type == 6:
        bpp = 4
    else:
        raise PngError(f"unsupported color type {color_type}")

    raw = zlib.decompress(bytes(idat))
    stride = width * bpp
    limit = height if max_row is None else min(height, max_row)
    out = bytearray()
    prev = bytearray(stride)
    ptr = 0
    decoded = 0

    for _ in range(limit):
        if ptr >= len(raw):
            break
        ftype = raw[ptr]
        ptr += 1
        row = bytearray(raw[ptr:ptr + stride])
        ptr += stride

        if ftype == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                upleft = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(left, up, upleft)) & 0xFF
        elif ftype != 0:
            raise PngError(f"unknown filter {ftype}")

        prev = row
        if bpp == 4:
            rgb_row = bytearray(row)
            del rgb_row[3::4]
            out += rgb_row
        else:
            out += row
        decoded += 1

    return width, decoded, bytes(out)
