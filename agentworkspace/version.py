"""工作台自己的版本号：**唯一真源是 ``pyproject.toml``**，这里只负责把它读出来。

为什么要有这一层，而不是在界面或服务端写一个 ``"1.2.3"``：

* 版本号一写成常量就是第二份真源。发版那天改了 pyproject、忘了改常量，界面会
  一直诚实地报一个**假的**旧版本 —— 而它看起来比报错更可信（人拿它去填 issue）。
* 界面上的号还得分清「你在跑什么」：装好的包（site-packages 里那堆字节）与
  源码检出（手边这份可能带着没提交的改动）可以是同一个号、不同的行为。所以
  这里回的不是一个字符串，而是 ``{version, source}`` —— 让人自己看得见差别。

三种来源，按「我到底跑的是哪份代码」排序：

``checkout``   包目录旁边就有一份 ``pyproject.toml`` → 跑的是源码，读它
``installed``  没有源码 → 读安装元数据（``importlib.metadata``，也就是 pyproject
               被构建时写进 dist 的那份号）
``unknown``    两样都读不到 → **空串 + unknown**，由调用方去说「未知」，
               不编一个常量顶上
"""

from __future__ import annotations

from importlib import metadata
from pathlib import Path

#: 分发的名字（**不是** import 名）：``pip install open-agent-workspace``
DIST = "open-agent-workspace"

_HERE = Path(__file__).resolve().parent          # <root>/agentworkspace
_LOCAL = _HERE.parent / "pyproject.toml"         # 源码检出时它就在包目录隔壁

_done: dict | None = None       # 一个进程里版本不会变，读过一次就够（不是缓存过期问题）


def _from_toml(text: str) -> str:
    """在 ``[project]`` 段里找 ``version``；找不到返回空串。

    只认这一段：``[tool.*]`` 里出现同名键不算 —— 那不是分发的版本。
    自己扫而不是 ``tomllib``：``requires-python`` 是 3.10，而 ``tomllib`` 3.11 才有。
    这条手写的路有门看着（selftest 里拿真解析器对账），不是「差不多就行」。
    """
    section = ""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "project":
            continue
        key, _, val = line.partition("=")
        if key.strip() != "version":
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        return val.strip()
    return ""


def info() -> dict:
    """``{"version": str, "source": "checkout"|"installed"|"unknown"}`` —— 给界面看。

    读不到就回空版本 + ``unknown``：**宁可说不知道，也不报一个假的号**。
    """
    global _done
    if _done is None:
        _done = _read()
    return dict(_done)


def version() -> str:
    """只是一个号（读不到就是空串）。日志 / 上报用。"""
    return info()["version"]


def _read() -> dict:
    try:
        if _LOCAL.is_file():
            v = _from_toml(_LOCAL.read_text(encoding="utf-8", errors="replace"))
            if v:
                return {"version": v, "source": "checkout"}
    except OSError:
        pass                        # 读不到就当没有：下面还有两条路
    try:
        return {"version": metadata.version(DIST), "source": "installed"}
    except metadata.PackageNotFoundError:
        pass                        # 没装、也没有源码：那就诚实地说不知道
    except Exception:               # 元数据坏了（残缺的 dist-info）也只值一个「不知道」
        pass
    return {"version": "", "source": "unknown"}
