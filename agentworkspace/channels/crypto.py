"""频道要的那几个密码学原语：**AES-256-CBC 解密 + 两种验签**，零第三方依赖。

为什么自己写 AES（而不是拉 ``cryptography`` / ``pycryptodome``）：

    * 内核只在这一处需要对称解密，且**只需要解、不需要加**（钉钉/企业微信推送的
      密文进来，明文回执出去 —— 被动回复允许明文）；
    * ``pyproject`` 里两条默认依赖都够格当默认（零运行时依赖、几十 KB），
      而 AES 在一个桌面包里多背一个 30MB 的 wheel，只为解十条 JSON，不值；
    * 装卸这条依赖会多一种失败形态（Windows 上 ``cryptography`` 的 wheel 偶尔
      装不上），而频道是**可选**能力 —— 可选能力不该给默认路径添一种装不上的可能。

**这不是通用密码学库**：只有 ``cbc_decrypt``，没有加密、没有 GCM、没有 padding 之外
的任何东西。用它做别的事是错的。正确性由 FIPS-197 附录 C 的官方向量把关
（``selftest [14d]`` 里真跑一次 AES-256 那一组）。

两个签名原语分别对应两家的算法 —— **它们不一样，别互相套用**：

    wecom_sign(token, ts, nonce, *parts)   sha1(字典序拼接) → hex      （企业微信）
    hmac_sha256_b64(secret, msg)           base64(HmacSHA256)          （钉钉）
"""

from __future__ import annotations

import base64
import hashlib
import hmac

# ---------------------------------------------------------------- AES 表
# S-box（FIPS-197 图 7）。逆 S-box 由它反查得出 —— 手抄两张表就有两处抄错的机会。
_SBOX = bytes((
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
))
_INV_SBOX = bytearray(256)
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_INV_SBOX = bytes(_INV_SBOX)


def _xtime(a: int) -> int:
    a <<= 1
    return (a ^ 0x1B) & 0xFF if a & 0x100 else a


def _mul(a: int, b: int) -> int:
    """GF(2^8) 乘法（AES 的多项式 0x11B）。"""
    out = 0
    while b:
        if b & 1:
            out ^= a
        a = _xtime(a)
        b >>= 1
    return out & 0xFF


# 乘法表：逆 MixColumns 只用到这四行。预先摊平成 256 项，省掉每字节的循环。
_M9 = bytes(_mul(a, 9) for a in range(256))
_M11 = bytes(_mul(a, 11) for a in range(256))
_M13 = bytes(_mul(a, 13) for a in range(256))
_M14 = bytes(_mul(a, 14) for a in range(256))


def _expand_key(key: bytes) -> list[bytes]:
    """密钥扩展 → 每轮一个 16 字节 round key（列主序，与 state 的排布一致）。"""
    nk = len(key) // 4
    if nk not in (4, 6, 8):
        raise ValueError(f"AES 密钥只能是 16/24/32 字节，收到 {len(key)}")
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif nk > 6 and i % nk == 4:
            t = [_SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return [bytes(b for word in w[4 * r:4 * r + 4] for b in word) for r in range(nr + 1)]


def _decrypt_block(block: bytes, rks: list[bytes]) -> bytes:
    """单块解密（FIPS-197 §5.3 的逆流程）。state 用列主序：s[r + 4c]。"""
    nr = len(rks) - 1
    s = list(block)

    def add(rk: bytes) -> None:
        for i in range(16):
            s[i] ^= rk[i]

    def inv_shift_rows() -> None:
        # 第 r 行整体循环右移 r 位
        for r in range(1, 4):
            row = [s[r + 4 * c] for c in range(4)]
            row = row[-r:] + row[:-r]
            for c in range(4):
                s[r + 4 * c] = row[c]

    def inv_mix_columns() -> None:
        for c in range(4):
            b = s[4 * c:4 * c + 4]
            s[4 * c + 0] = _M14[b[0]] ^ _M11[b[1]] ^ _M13[b[2]] ^ _M9[b[3]]
            s[4 * c + 1] = _M9[b[0]] ^ _M14[b[1]] ^ _M11[b[2]] ^ _M13[b[3]]
            s[4 * c + 2] = _M13[b[0]] ^ _M9[b[1]] ^ _M14[b[2]] ^ _M11[b[3]]
            s[4 * c + 3] = _M11[b[0]] ^ _M13[b[1]] ^ _M9[b[2]] ^ _M14[b[3]]

    add(rks[nr])
    for rnd in range(nr - 1, 0, -1):
        inv_shift_rows()
        for i in range(16):
            s[i] = _INV_SBOX[s[i]]
        add(rks[rnd])
        inv_mix_columns()
    inv_shift_rows()
    for i in range(16):
        s[i] = _INV_SBOX[s[i]]
    add(rks[0])
    return bytes(s)


def cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-CBC 解密（**不**去 PKCS#7 补位；去补位用 ``pkcs7_unpad``）。"""
    if len(iv) != 16:
        raise ValueError(f"IV 必须 16 字节，收到 {len(iv)}")
    if len(data) % 16:
        raise ValueError(f"密文长度必须是 16 的倍数，收到 {len(data)}")
    rks = _expand_key(key)
    out = bytearray()
    prev = iv
    for off in range(0, len(data), 16):
        blk = data[off:off + 16]
        plain = _decrypt_block(blk, rks)
        out += bytes(a ^ b for a, b in zip(plain, prev))
        prev = blk
    return bytes(out)


def pkcs7_unpad(data: bytes, block: int = 16) -> bytes:
    """去掉 PKCS#7 补位。补位不合法就抛 ``ValueError`` —— 那是「这不是我们的密文」。"""
    if not data:
        raise ValueError("空明文")
    n = data[-1]
    if n < 1 or n > block or n > len(data):
        raise ValueError(f"PKCS#7 补位不合法（末尾 {n}）")
    if data[-n:] != bytes([n]) * n:
        raise ValueError("PKCS#7 补位不合法（内容对不上）")
    return data[:-n]


# ---------------------------------------------------------------- 两家的签名
def wecom_sign(token: str, timestamp: str, nonce: str, *parts: str) -> str:
    """企业微信/公众号的回调签名：``sha1(sorted([token, ts, nonce, *parts]))``。

    ``parts`` 里放的是密文（``encrypt``）或 ``echostr``。**排序是字典序**，
    不是拼接顺序 —— 这是官方算法里最容易抄错的一处。
    """
    items = [str(token or ""), str(timestamp or ""), str(nonce or ""), *map(str, parts)]
    return hashlib.sha1("".join(sorted(items)).encode("utf-8")).hexdigest()


def hmac_sha256_b64(secret: str, msg: str) -> str:
    """钉钉回调的签名：``base64(HmacSHA256(secret, msg))``（不带 padding 差异，标准 base64）。"""
    mac = hmac.new(str(secret).encode("utf-8"), str(msg).encode("utf-8"), hashlib.sha256)
    return base64.b64encode(mac.digest()).decode("ascii")


def aes_key_43(s: str, what: str = "AES Key") -> bytes:
    """43 位 base64（没有 ``=``）→ 32 字节密钥。钉钉与企微用的是同一种。

    为什么单独一个函数：它是两家**唯一**共用的密钥格式，写错的表现是
    「解出来是乱码」而不是报错 —— 所以校验要严（长度必须是 32）。
    """
    raw_s = str(s or "").strip()
    try:
        raw = base64.b64decode(raw_s + "=" * (-len(raw_s) % 4), validate=False)
    except Exception as exc:
        raise ValueError(f"{what} 不是合法 base64：{exc}") from None
    if len(raw) != 32:
        raise ValueError(f"{what} 解出来 {len(raw)} 字节，应该是 32（43 位 base64）")
    return raw


def safe_eq(a: str, b: str) -> bool:
    """比较两个签名 —— 用 ``compare_digest`` 而不是 ``==``。"""
    return hmac.compare_digest(str(a or ""), str(b or ""))
