"""极简 PNG 编解码（仅标准库）。

仅支持：8 位位深、RGB(color type 2) / RGBA(color type 6)、非隔行。
解码时校验签名、块 CRC、滤波类型；编码时逐行使用滤波类型 0。
"""
import binascii
import struct
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"


class PNGError(ValueError):
    """PNG 数据不合法或超出支持范围。"""


def _iter_chunks(data):
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(PNG_SIG):
        raise PNGError("不是 PNG 文件（签名不符）")
    pos = len(PNG_SIG)
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        ctype = bytes(data[pos + 4:pos + 8])
        body = bytes(data[pos + 8:pos + 8 + length])
        crc_raw = data[pos + 8 + length:pos + 12 + length]
        if len(body) != length or len(crc_raw) != 4:
            raise PNGError("PNG 数据截断")
        (crc_expected,) = struct.unpack(">I", crc_raw)
        crc_actual = binascii.crc32(ctype + body) & 0xFFFFFFFF
        if crc_actual != crc_expected:
            raise PNGError(f"块 {ctype.decode('latin1')} CRC 校验失败")
        yield ctype, body
        pos += 12 + length
        if ctype == b"IEND":
            return


def decode(data):
    """解码 PNG，返回 (width, height, channels, raw)。channels: 3=RGB, 4=RGBA。"""
    ihdr = None
    idat = bytearray()
    seen_iend = False
    for ctype, body in _iter_chunks(data):
        if ctype == b"IHDR":
            if ihdr is not None:
                raise PNGError("重复的 IHDR 块")
            ihdr = body
        elif ctype == b"IDAT":
            idat += body
        elif ctype == b"IEND":
            seen_iend = True
            break
    if ihdr is None:
        raise PNGError("缺少 IHDR 块")
    if not seen_iend:
        raise PNGError("缺少 IEND 块")
    if len(ihdr) != 13:
        raise PNGError("IHDR 块长度非法")
    width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", ihdr)
    if width < 1 or height < 1:
        raise PNGError("图像尺寸非法")
    if bit_depth != 8:
        raise PNGError("仅支持 8 位位深")
    if color_type == 2:
        channels = 3
    elif color_type == 6:
        channels = 4
    else:
        raise PNGError("仅支持 RGB(color type 2) 或 RGBA(color type 6)")
    if comp != 0 or filt != 0:
        raise PNGError("不支持的压缩/滤波方式")
    if interlace != 0:
        raise PNGError("不支持隔行扫描")
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as e:
        raise PNGError(f"像素数据解压失败: {e}")
    stride = width * channels
    if len(raw) != (stride + 1) * height:
        raise PNGError("像素数据长度与尺寸不符")

    out = bytearray(width * height * channels)
    prev = bytearray(stride)
    pos = 0
    bpp = channels
    for y in range(height):
        ftype = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        if ftype == 0:    # None
            pass
        elif ftype == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        else:
            raise PNGError(f"未知滤波类型 {ftype}")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return width, height, channels, bytes(out)


def encode(width, height, channels, raw):
    """把 raw（width*height*channels 字节）编码为 PNG（逐行滤波类型 0）。"""
    if channels == 3:
        color_type = 2
    elif channels == 4:
        color_type = 6
    else:
        raise ValueError("channels 须为 3 或 4")
    if width < 1 or height < 1:
        raise ValueError("图像尺寸非法")
    stride = width * channels
    if len(raw) != stride * height:
        raise ValueError("像素数据长度与尺寸不符")

    payload = bytearray()
    for y in range(height):
        payload.append(0)
        payload += raw[y * stride:(y + 1) * stride]

    def chunk(ctype, body):
        return (struct.pack(">I", len(body)) + ctype + body
                + struct.pack(">I", binascii.crc32(ctype + body) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (PNG_SIG + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(payload)))
            + chunk(b"IEND", b""))
