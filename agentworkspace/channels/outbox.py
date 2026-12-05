"""发出去的文件：**谁说了要发、能发哪几个、大到多少就不发**。

**这一次的协议是「正文里的 markdown 引用」**，不是另开一个按钮。判据：

  * 这条路的两端（小助理 ↔ 频道）之间只有一段文字 —— ``turn.completed`` 里没有
    附件这个字段（那是协议层的事，不该为了发一张图去改它）；
  * 模型本来就会用 markdown 表达「这里有一张图」（``![图表](图.png)``），
    让合同顺着它已有的习惯，比新教它一个语法更可靠；
  * 而它是**可判定的**：本地路径、文件真在、根目录之内、大小有上限 —— 四条都能
    写成门，而不是「大概是想发吧」。

**只认本地文件**：``http(s)`` 链接原样留在正文里（那本来就是一句话），
只有**真在盘上、且在工作区之内**的路径才变成附件。这一条是安全边界：
一句话不能让进程把 ``C:\\Users\\…\\.ssh\\id_rsa`` 发到聊天软件里。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: 一条答复最多发几个文件。多到这个数，多半是「把目录里的东西全倒出来」，
#: 而那既不是回答也不礼貌。
MAX_FILES = 5

#: 单个文件的上限 / 一份答复合计的上限。
MAX_ONE_BYTES = 10 << 20
MAX_TOTAL_BYTES = 20 << 20

#: ``![alt](path)`` / ``[名字](path)``。只认**不含换行**的那一类 —— 跨行的
#: markdown 是排版，不是引用，硬认会把两段话之间的括号配成一对。
_REF = re.compile(r"(!?)\[([^\]\n]{0,120})\]\(\s*<?([^)<>\s]+)>?\s*\)")

#: 这些前缀的「路径」是网址 / 数据 URI / 协议相对地址，**不是文件**，原样不动。
_URLISH = ("http://", "https://", "//", "data:", "mailto:", "ftp://")


def _looks_local(target: str) -> bool:
    return bool(target) and not target.lower().startswith(_URLISH)


def _shown(alt: str, raw: str) -> str:
    """给人看的那个名字：优先用 markdown 里的字，没有就用文件名。"""
    name = (alt or "").strip()
    if name.startswith("!") or name.startswith("["):   # 防御：alt 里又套了一层
        name = name.strip("![]() ")
    return name or Path(raw).name or "附件"


def parse(text: str) -> Tuple[str, List[Dict[str, str]]]:
    """正文 → ``(去掉引用后的正文, [引用])``。**纯函数**。

    引用里已经写着「路径 + 给人看的名 + 是不是图片语法」。去不去得成、发不发得出去，
    由 :func:`screen` 判 —— 这里不做任何文件系统判断，好让它能被门直接钉住。
    """
    body = str(text or "")
    refs: List[Dict[str, str]] = []

    def _sub(match: "re.Match[str]") -> str:
        bang, alt, target = match.group(1), match.group(2), match.group(3)
        if not _looks_local(target):
            return match.group(0)          # 网址：原样留着，那是正文的一部分
        refs.append({"path": target, "name": _shown(alt, target),
                     "image": bang == "!"})
        # 正文里留一个人看得懂的记号：真要发出去，它就到了；没发出去，
        # 总管会在后面补一句「为什么没有」。
        return f"〔{'图片' if bang == '!' else '文件'} {_shown(alt, target)}〕"

    return _REF.sub(_sub, body), refs


def _inside(path: Path, roots: List[Path]) -> bool:
    """这个路径是不是**真的**落在某个允许的根目录里（解析符号链接之后）。"""
    for root in roots:
        try:
            if path == root or root in path.parents:
                return True
        except (OSError, ValueError):
            continue
    return False


def screen(raw: str, roots: List[Path], base: Path,
           max_bytes: int = MAX_ONE_BYTES) -> Tuple[Optional[Path], int, str]:
    """一条引用 → ``(能发的那个路径, 字节数, 不能发的原因)``。

    能被发出去的每一份都过了四道闸：**在允许的根目录之内**、**是普通文件**、
    **不是隐藏文件**、**不超过单份上限**。四道都过才返回路径，否则返回一句人话
    ——「少发了一个文件」必须说清原因，静默少发会让人以为生成失败了。
    """
    target = str(raw or "").strip()
    if not target:
        return None, 0, "引用里没写路径"
    path = Path(target).expanduser()
    if not path.is_absolute():
        path = base / path
    try:
        path = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None, 0, "路径解析不了"
    if not _inside(path, roots):
        return None, 0, "不在允许发送的目录里（只发工作区里的文件）"
    try:
        if not path.is_file():
            return None, 0, "这个文件不存在"
        size = path.stat().st_size
    except OSError as exc:
        return None, 0, f"读不到这个文件（{type(exc).__name__}）"
    if path.name.startswith("."):
        return None, 0, "隐藏文件不发"
    if size <= 0:
        return None, 0, "这是个空文件"
    if max_bytes and size > max_bytes:
        return None, 0, f"有 {size / (1 << 20):.1f} MB，超过单份上限 {max_bytes >> 20} MB"
    return path, size, ""


def plan(refs: List[Dict[str, str]], roots: List[Path], base: Path,
         *, max_files: int = MAX_FILES, max_total: int = MAX_TOTAL_BYTES,
         max_one: int = MAX_ONE_BYTES) -> Tuple[List[Dict[str, Any]], List[str]]:
    """全部引用 → ``(要发的那些, 说明)``。

    条数与合计预算是**一份答复**的账，所以必须在这里一起算 —— 单份都合法、
    加起来 80 MB 的五份照发，对面要等很久，而这期间他看到的是「小助理不说话」。
    """
    out: List[Dict[str, Any]] = []
    notes: List[str] = []
    total = 0
    seen: set = set()
    for ref in refs or []:
        name = str((ref or {}).get("name") or "").strip() or "附件"
        path, size, why = screen(str((ref or {}).get("path") or ""), roots, base,
                                 max_bytes=max_one)
        if path is None:
            notes.append(f"（{name} 没有发送：{why}）")
            continue
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if len(out) >= max_files:
            notes.append(f"（{name} 没有发送：一条答复最多发 {max_files} 个文件）")
            continue
        if total + size > max_total:
            notes.append(f"（{name} 没有发送：附件合计超过 {max_total >> 20} MB）")
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            notes.append(f"（{name} 没有发送：读不出来（{type(exc).__name__}））")
            continue
        out.append({"path": str(path), "name": path.name, "data": data})
        total += size
    return out, notes
