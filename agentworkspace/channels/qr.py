"""二维码 →**一个 PNG 字节串**（给设置页的 ``<img>`` 用）。

与参考实现（``openthree/channels/_qr.py``）的差别只有一处，但它是根本的一处：
那边把码画到**终端**（半角方块字符），这边要送到**浏览器**。所以这里不做字符画，
只做 PNG —— 少了 200 行渲染代码，也多了一条更硬的判据：**能扫的码必须是真图**。

两条输入形态都要认（iLink 实测两种都会出现）：
  * `qrcode_img_content` 本身是 **base64 的 PNG** → 原样交出去，一个像素都不重画；
  * 它只是一段 **URL 文本** → 本地编码成模块矩阵（`qrencode.encode_matrix`），
    再按模块矩阵画 PNG。

**为什么要自己编码**：微信给的是「扫码确认页」的 URL，而项目坚持零第三方依赖 ——
「URL → 可扫的码」这一步没有现成轮子可用。编码器在 ``qrencode.py``（纯标准库，
按规范做 byte 模式 + 自适应版本 + 8 种掩码取罚分最小），这里只管出图。
"""

from __future__ import annotations

import base64
import struct
import zlib
from typing import List, Optional, Sequence, Tuple

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def decode_base64(content: str) -> Optional[bytes]:
    """宽松地解 base64（容忍空白、``data:`` 前缀、缺 padding）；不行返回 None。"""
    text = (content or "").strip()
    if not text:
        return None
    if text.lower().startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    text = "".join(text.split())
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text)
    except Exception:                       # noqa: BLE001 - 坏 base64 只是画不出来
        return None


def _chunk(tag: bytes, body: bytes) -> bytes:
    """一个 PNG 数据块：长度 + 类型 + 内容 + CRC32。"""
    return (struct.pack(">I", len(body)) + tag + body
            + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF))


def matrix_to_png(matrix: Sequence[Sequence[bool]], scale: int = 8,
                  quiet: int = 4) -> bytes:
    """模块矩阵 → 8 位灰度 PNG（每模块 ``scale`` 像素，四周留 ``quiet`` 模块白边）。

    留白是规范要求（quiet zone）：不留白边，扫码器可能把相邻的深色图案当成定位符。
    """
    if not matrix:
        return b""
    modules = len(matrix)
    scale = max(1, int(scale))
    quiet = max(0, int(quiet))
    side = (modules + 2 * quiet) * scale
    raw = bytearray()
    for y in range(side):
        raw.append(0)                   # 每行的过滤字节：0 = 不过滤
        row = y // scale - quiet
        for x in range(side):
            col = x // scale - quiet
            dark = 0 <= row < modules and 0 <= col < modules and matrix[row][col]
            raw.append(0 if dark else 255)
    header = struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0)      # 8 位灰度
    return (PNG_MAGIC + _chunk(b"IHDR", header)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _chunk(b"IEND", b""))


def text_to_matrix(text: str, ec: str = "m") -> Optional[List[List[bool]]]:
    """一段文本 → 模块矩阵；装不下（超过版本 15）返回 None。"""
    from . import qrencode
    return qrencode.encode_matrix(str(text or "").strip(), ec=ec)


def content_to_png(content: str) -> Tuple[bytes, str]:
    """服务端给的 ``qrcode_img_content`` → ``(PNG 字节, 来源说明)``。

    来源说明只为**让人看懂屏幕上这是哪来的码**（``"服务端给的图片"`` /
    ``"本地把 URL 编码的"``），不参与任何判断 —— 但它会出现在设置页那一行，
    所以它是给人看的，不能省。
    """
    raw = decode_base64(content)
    if raw and raw.startswith(PNG_MAGIC):
        return raw, "服务端给的图片"
    # 服务端给的是图片、但我们解不出来 → 别拿它的字节去当 URL 编码（那会生成一张
    # 扫不出任何东西的码）。只有当它确实不像图片时才当文本。
    text = str(content or "").strip()
    if text.lower().startswith("data:"):
        return b"", ""
    matrix = text_to_matrix(text) if text else None
    if matrix:
        return matrix_to_png(matrix), "本地把这段内容编码的"
    return b"", ""


def matrix_of(content: str) -> Optional[List[List[bool]]]:
    """→ 模块矩阵（测试与「事后重扫」用）；解不出来返回 None。"""
    raw = decode_base64(content)
    if raw and raw.startswith(PNG_MAGIC):
        return None                     # 是图片：矩阵在 PNG 里，这里不解像素
    return text_to_matrix(content) if str(content or "").strip() else None
