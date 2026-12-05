"""收进来的媒体：下到哪、存成什么名、多大就不收。

**这一层的任务是「把对方发来的东西变成可以交给小助理的一份本地文件」**，
两条频道只在「怎么拿到字节」上不同（微信的凭证就是地址参数，钉钉要拿
``downloadCode`` 去换一次性地址），拿到之后的事完全一样：认类型、去重、落盘、
给出路径。

四条判据（都是从「静默少一张图」这件事上长出来的）：

1. **按 magic bytes 认类型，不采信文件名**。对方发一个 ``.png`` 其实是 PDF 很常见，
   而把一个不是图片的东西塞进视觉模型，那一轮会整轮失败 —— 用户看到的却是
   「小助理不理我」。
2. **同名不同内容要能区分**。落盘名用内容哈希的前 16 位，于是同一张图发两次只
   存一份（省空间），而两张不同却同名的图不会互相覆盖（不丢东西）。
3. **边下边量**。上限在下载时生效（见 ``net.get_bytes``），不先读进几 MB 再拒。
4. **失败一定说出来**。每一份没收到的东西都留一句人话，拼进正文一起送进会话 ——
   对发的人来说，「少了一张图」和「发失败了」是同一件事，不说清他只会以为我看不见。
"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import media as mediamod

#: 一条消息最多收几份媒体。与「一轮最多几张图」（``media.MAX_IMAGES_PER_TURN``）
#: 是两条不同的账：这里管**收**，那边管**发**，收多了会在投递时被那边拒掉，
#: 所以这里不该比那边宽太多。
MAX_MEDIA_PER_MESSAGE = 8

#: 收进来的东西往哪儿落。放在工作区根下的 ``assets/``（与页面拖图进同一个地方）。
ASSETS_DIRNAME = "assets"

#: 整个 assets 目录的软上限（512 MB）。超了不再收新图，但**不删旧的** ——
#: 删别人的文件不是这个模块该做的事。
ASSETS_BUDGET_BYTES = 512 << 20

#: 单份媒体的上限。比「一轮图上限」宽一档：文件（PDF / 表格）可以大一点，
#: 而图片在投递时还会被 ``media.prepare`` 再量一次。
MAX_MEDIA_BYTES = 12 << 20

_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def assets_dir(root: Any) -> Path:
    """媒体仓库：``<工作区根>/assets/``。"""
    return Path(root) / ASSETS_DIRNAME


def _lock_for(directory: Path) -> threading.Lock:
    """同一目录一把锁：两条频道线程会同时往里写。"""
    try:
        key = str(Path(directory).resolve())
    except (OSError, RuntimeError, ValueError):
        key = str(directory)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def usage(directory: Path) -> int:
    """这个目录现在占了多少字节（只算写好的，不算半截的 ``.tmp``）。"""
    if not directory.exists():
        return 0
    total = 0
    try:
        entries = list(directory.iterdir())
    except OSError:
        return 0
    for path in entries:
        try:
            if path.is_file() and not path.name.endswith(".tmp"):
                total += path.stat().st_size
        except OSError:
            continue
    return total


def _ext(name: str, data: bytes) -> str:
    """落盘后缀：先按 magic bytes 定（图片），认不出就沿用原名那份后缀。"""
    mime = mediamod.sniff(data)
    if mime:
        return mediamod.EXT.get(mime, "bin")
    suffix = Path(str(name or "")).suffix.lower().lstrip(".")
    if suffix and len(suffix) <= 8 and suffix.isalnum():
        return suffix
    return "bin"


def safe_name(name: str) -> str:
    """对方给的文件名 → 可以显示、可以拼进路径的一段。

    **只留文件名本身**：``../../x`` 这种名字不能让落盘跑出 assets/ 之外。
    """
    base = Path(str(name or "").replace("\\", "/")).name.strip()
    cleaned = "".join(ch for ch in base if ch not in '\r\n\t"<>|*?')
    return cleaned[:80]


def save(directory: Path, data: bytes, name: str = "",
         budget: Optional[int] = None) -> Tuple[str, str]:
    """落一份媒体 → ``(路径, 原因)``；成功时原因为空串。

    **同名同内容只存一份**（名字是内容哈希），所以「同一张图发两次」不会长两份，
    而「两张同名不同图」也不会互相盖掉。
    """
    if not data:
        return "", "1 份媒体未接收（内容是空的）"
    if budget is None:
        budget = ASSETS_BUDGET_BYTES
    stamp = hashlib.sha256(data).hexdigest()[:16]
    shown = safe_name(name)
    ext = _ext(shown, data)
    with _lock_for(directory):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            dest = directory / f"{stamp}.{ext}"
            if not dest.exists():
                if budget and usage(directory) + len(data) > budget:
                    return "", (f"1 份媒体未接收（媒体目录已满：{budget} 字节，"
                                f"要腾空间请手动清理 assets/）")
                tmp = dest.with_name(dest.name + ".tmp")
                tmp.write_bytes(data)
                tmp.replace(dest)
            return str(dest), ""
        except OSError as exc:
            return "", f"1 份媒体未接收（写入失败：{exc}）"


def is_image(data: bytes) -> bool:
    """这份字节是不是一张能进模型的图（按 magic bytes 判，不看后缀）。"""
    return mediamod.sniff(data) is not None


def append_notes(text: str, notes: List[str]) -> str:
    """把几句说明拼到正文后面（空的不留）。"""
    parts = [str(text or "").strip()] + [str(n or "").strip() for n in notes]
    return "\n\n".join(p for p in parts if p).strip()


def collect(specs: List[Any], fetch: Callable[[Any, float], Tuple[Optional[bytes], str]],
            directory: Path, *, deadline: float, timeout: float,
            log: Any = None, max_items: int = MAX_MEDIA_PER_MESSAGE
            ) -> Tuple[List[Dict[str, Any]], List[str]]:
    """逐个下载并落盘 → ``(收下的那些, 说明)``。

    ``fetch(spec, timeout)`` 由频道提供：它只负责「按这一份的凭证把字节拿回来」，
    失败时给一句不带凭证的人话。循环、条数、时间预算都在这里 —— 三条频道共用
    同一条口径，就不存在「微信等 45 秒、钉钉等 5 分钟」那种漂移。

    返回的每份是 ``{"path", "name", "image", "data"}``：``data`` 是原样字节，
    给投递那条路用（``Hub.send_turn(images=…)`` 要字节，不要路径）。
    """
    accepted = list(specs or [])[:max_items]
    got: List[Dict[str, Any]] = []
    notes: List[str] = []
    expire = time.monotonic() + deadline
    for index, spec in enumerate(accepted):
        left = expire - time.monotonic()
        if left <= 0:
            notes.append(f"（还有 {len(accepted) - index} 份媒体未接收：下载超时）")
            break
        data, why = fetch(spec, min(timeout, left))
        if data is None:
            notes.append(why or "（1 份媒体未接收）")
            continue
        name = str((spec or {}).get("name") or "") if isinstance(spec, dict) else ""
        path, why = save(directory, data, name)
        if not path:
            notes.append(why)
            if log is not None:
                log.warning("媒体落盘失败（%d/%d）：%s", index + 1, len(accepted), why)
            continue
        got.append({"path": path, "name": name or Path(path).name,
                    "image": is_image(data), "data": data})
    extra = len(list(specs or [])) - len(accepted)
    if extra > 0:
        notes.append(f"（还有 {extra} 份媒体未接收：一条消息最多收 {max_items} 份）")
    return got, notes


def split_for_model(got: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """收下的那些 → ``(能进模型的图, 只留路径的文件, 说明)``。

    **图与文件走两条不同的路**：图变成真正的一张图交给视觉模型（他能看见），
    其余文件只留一条路径（他要用就去读）。判据是 magic bytes —— 一个改名的 PDF
    当成图塞进模型，那一轮会整轮失败，而用户看到的是「小助理不理我」。

    进模型的图还要过 ``media.prepare`` 那两道账（字节数与像素）。在这里过而不是
    等投递时：那边是「一张不行整批不发」，会把这句话连同图一起丢掉。
    """
    images: List[Dict[str, Any]] = []
    files: List[Dict[str, Any]] = []
    notes: List[str] = []
    for one in got or []:
        name = str(one.get("name") or "附件")
        if not one.get("image"):
            files.append({"name": name, "path": one.get("path") or ""})
            continue
        pics, why = mediamod.prepare([{"name": name, "data": one.get("data") or b""}])
        if not pics:
            # 图太大 / 像素太多 / 头部读不出尺寸：**留成文件**而不是丢掉。
            files.append({"name": name, "path": one.get("path") or ""})
            notes.append(f"（{name} 没进模型：{why}；它已存到 {one.get('path') or '?'}）")
            continue
        pic = pics[0]
        images.append({"name": pic.name, "mime": pic.mime, "data": pic.raw})
    return images, files, notes
