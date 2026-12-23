"""极简 PNG 解码（仅 8bit RGB/RGBA、非隔行），用于 FULL 按钮像素亮度判定，零依赖。"""

from __future__ import annotations

import struct
import zlib

__all__ = ["decode_png", "png_rect_average_rgb", "PngError"]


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


def _parse_png_ihdr_idat(data: bytes) -> tuple[int, int, int, bytes]:
    """解析 PNG 的 IHDR 与拼接 IDAT，返回 (width, height, bpp, idat_bytes)。"""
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
    return width, height, bpp, bytes(idat)


def png_rect_average_rgb(
    data: bytes,
    left: int,
    top: int,
    right: int,
    bottom: int,
) -> tuple[tuple[int, int, int], int]:
    """计算 PNG 指定矩形 [left, right) × [top, bottom) 的平均 (R, G, B) 与亮度。

    PNG 的 5 种滤波（None/Sub/Up/Average/Paeth）均只依赖当前像素左侧与上方数据，
    因此仅增量解压到 bottom 行、每行仅反滤波到 right 列即可精确还原目标区域，
    避免无 clip 整屏截图时的全图解码开销与 GIL 卡顿。
    """
    width, height, bpp, idat = _parse_png_ihdr_idat(data)
    x0 = max(0, min(width, int(left)))
    x1 = max(0, min(width, int(right)))
    y0 = max(0, min(height, int(top)))
    y1 = max(0, min(height, int(bottom)))
    if x0 >= x1 or y0 >= y1:
        return (0, 0, 0), 0

    stride = width * bpp
    row_bytes = stride + 1
    need_bytes = y1 * row_bytes

    decomp = zlib.decompressobj()
    raw = bytearray(decomp.decompress(idat, need_bytes))
    while len(raw) < need_bytes and decomp.unconsumed_tail:
        chunk = decomp.decompress(decomp.unconsumed_tail, need_bytes - len(raw))
        if not chunk:
            break
        raw += chunk

    limit_bytes = x1 * bpp
    x0_b = x0 * bpp
    prev = bytearray(limit_bytes)
    tot_r = tot_g = tot_b = 0
    n = 0
    row_pixels = x1 - x0
    ptr = 0

    for y in range(y1):
        if ptr + 1 + limit_bytes > len(raw):
            break
        ftype = raw[ptr]
        row = bytearray(raw[ptr + 1:ptr + 1 + limit_bytes])
        ptr += row_bytes

        if ftype == 1:
            for i in range(bpp, limit_bytes):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(limit_bytes):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(min(bpp, limit_bytes)):
                row[i] = (row[i] + (prev[i] >> 1)) & 0xFF
            for i in range(bpp, limit_bytes):
                row[i] = (row[i] + ((row[i - bpp] + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(min(bpp, limit_bytes)):
                row[i] = (row[i] + prev[i]) & 0xFF
            for i in range(bpp, limit_bytes):
                a = row[i - bpp]
                b = prev[i]
                c = prev[i - bpp]
                p = a + b - c
                pa = p - a if p >= a else a - p
                pb = p - b if p >= b else b - p
                pc = p - c if p >= c else c - p
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                row[i] = (row[i] + pr) & 0xFF
        elif ftype != 0:
            raise PngError(f"unknown filter {ftype}")

        prev = row
        if y >= y0:
            tot_r += sum(row[x0_b:limit_bytes:bpp])
            tot_g += sum(row[x0_b + 1:limit_bytes:bpp])
            tot_b += sum(row[x0_b + 2:limit_bytes:bpp])
            n += row_pixels

    if n <= 0:
        return (0, 0, 0), 0
    avg = (round(tot_r / n), round(tot_g / n), round(tot_b / n))
    return avg, round(sum(avg) / 3)
