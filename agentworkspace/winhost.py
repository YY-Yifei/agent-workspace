"""把窗口放到**人的桌面**上 —— 会话桥（session bridge）。

## 这一层要解决的那件真事

Windows 从 Vista 起把「服务」和「人」切开：服务跑在 **Session 0**，那是一个
**没有显示器**的会话，它的窗口站（window station）`Service-0x0-...` 上
``WSF_VISIBLE`` 永远是 0。窗口可以在那里被创建、``EnumWindows`` 也数得到，
但**永远不可能出现在屏幕上**。

WebView2 比这更严格：Chromium 在非交互窗口站上建不出合成器，
``CreateCoreWebView2ControllerAsync`` 直接返回 ``E_ABORT (0x80004004)``。
于是「pywebview 起不来」这件事，在服务里跑的时候**不是配置问题，是物理问题**。

而这个项目经常就是被服务拉起来的（自动验收、CI、agent 自己）。旧行为是：
窗口白屏 → 12 秒超时 → 回退 ``webbrowser.open`` —— 而浏览器**也开在 session 0**，
人一个像素都看不见，程序却以为自己尽力了。这就是「解决真窗口问题」要拔掉的钉子。

## 桥怎么搭

```
   本进程（SYSTEM / session 0）
        │  WTSQueryUserToken(4)            ← 需要 SeTcbPrivilege
        │  CreateProcessAsUser(..., lpDesktop="winsta0\\default")
        ▼
   子进程（95875 / session 4 / WinSta0\\Default）   ← 人的桌面
        └── pywebview → WebView2 真窗口 → 页面
```

子进程与父进程之间**只有两个文件**（握手 json + 停止标记），不共享管道、不共享
内存：跨会话继承句柄是另一类麻烦，而文件是最容易判断、最容易留痕的东西 ——
窗口起不来的时候，那个 json 就是唯一的现场。

**子进程会看住父进程**：父进程死了（服务被停、宿主被 kill），窗口自己关掉，
不给人留一个关不掉的孤儿窗口。判据只认「确定死亡」（WAIT_OBJECT_0）：
用户进程打不开 SYSTEM 进程的句柄（access denied），那叫「不知道」，不叫「死了」。

## 为什么不是「给窗口站打个可见标记」

``SetUserObjectInformation(UOI_FLAGS, WSF_VISIBLE)`` 只对 WinSta0 有意义；
session 0 的窗口站无论如何都不会被显示。网上那类「把服务的窗口站设成可见」的
做法，改的是自己的想象，不是操作系统的判据。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_LOG = logging.getLogger("agentworkspace.winhost")

TITLE = "我的工作台"
HANDSHAKE_TIMEOUT = 20.0     # 子进程在这段时间里没报「loaded」，就判白屏
CLOSE_GRACE = 5.0            # 请求关窗后等它自己退出的时间
POLL = 0.15
BEAT_EVERY = 2.0             # 父进程每隔这么久摸一下心跳文件
BEAT_STALE = 15.0            # 子进程这么久没见着心跳，就当父进程没了

# 状态词：与 shell.run 的三个返回值同义，外加一个「这张桌子上根本没有桌面」
OK, BLANK, UNAVAILABLE, NOWHERE = "ok", "blank", "unavailable", "nowhere"

_STATE_NAME = {0: "Active", 1: "Connected", 2: "ConnectQuery", 3: "Shadow",
               4: "Disconnected", 5: "Idle", 6: "Listen", 7: "Reset", 8: "Down",
               9: "Init"}

_WTS_CURRENT_SERVER = wt.HANDLE(0)
_WTSUserName, _WTSDomainName, _WTSClientProtocolType = 5, 7, 16

_TOKEN_ADJUST_PRIVILEGES, _TOKEN_QUERY = 0x0020, 0x0008
_SE_PRIVILEGE_ENABLED = 0x0002
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESHOWWINDOW, _SW_SHOWNORMAL = 0x00000001, 1
_STARTF_USESTDHANDLES = 0x00000100
_WAIT_OBJECT_0, _WAIT_TIMEOUT = 0x00000000, 0x00000102
_SYNCHRONIZE, _PROCESS_QUERY_LIMITED = 0x00100000, 0x1000
_WSF_VISIBLE = 0x00000001
_UOI_NAME, _UOI_FLAGS = 2, 1

# 注册表里 WebView2 Runtime 的版本（EdgeUpdate 的固定 GUID）
_WEBVIEW2_KEYS = (
    r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"
    r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
    r"SOFTWARE\Microsoft\EdgeUpdate\Clients"
    r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
)


# ------------------------------------------------------------------ ctypes 形状
class USEROBJECTFLAGS(ctypes.Structure):
    """``GetUserObjectInformationW(UOI_FLAGS)`` 要的是这个结构，不是 DWORD。

    给 4 个字节它会把返回码置 0、``dwFlags`` 读成 -1 —— 那正是「探针在撒谎」的
    形状：看起来查到了，其实是拿到了未初始化的内存。
    """

    _fields_ = [("fInherit", wt.BOOL), ("fReserved", wt.BOOL),
                ("dwFlags", wt.DWORD)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR),
                ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD), ("dwY", wt.DWORD),
                ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD),
                ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
                ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
                ("hStdError", wt.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", wt.DWORD)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wt.DWORD),
                ("Privileges", LUID_AND_ATTRIBUTES * 1)]


class WTS_SESSION_INFO(ctypes.Structure):
    _fields_ = [("SessionId", wt.DWORD), ("pWinStationName", wt.LPWSTR),
                ("State", ctypes.c_int)]


_dlls: dict = {}


def _dll(name: str):
    """惰性加载：非 Windows 上 import 这个模块**不该炸**（它只是没能力可用）。"""
    if name not in _dlls:
        _dlls[name] = ctypes.WinDLL(name, use_last_error=True)
    return _dlls[name]


def _bind() -> None:
    """一次把签名都钉住。不钉的话 64 位下的 HANDLE 会被截成 int32。"""
    if os.name != "nt":
        return
    k32, adv = _dll("kernel32"), _dll("advapi32")
    wts, uenv = _dll("wtsapi32"), _dll("userenv")
    k32.GetCurrentProcess.restype = wt.HANDLE
    k32.GetCurrentProcessId.restype = wt.DWORD
    k32.ProcessIdToSessionId.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.OpenProcess.restype = wt.HANDLE
    k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.WTSGetActiveConsoleSessionId.restype = wt.DWORD

    adv.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    adv.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR,
                                          ctypes.POINTER(LUID)]
    adv.AdjustTokenPrivileges.argtypes = [wt.HANDLE, wt.BOOL,
                                          ctypes.POINTER(TOKEN_PRIVILEGES),
                                          wt.DWORD, ctypes.c_void_p,
                                          ctypes.c_void_p]
    adv.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                        wt.DWORD, ctypes.POINTER(wt.DWORD)]
    adv.CreateProcessAsUserW.argtypes = [
        wt.HANDLE, wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wt.BOOL, wt.DWORD, ctypes.c_void_p, wt.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION)]

    wts.WTSEnumerateSessionsW.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD,
                                          ctypes.POINTER(ctypes.POINTER(
                                              WTS_SESSION_INFO)),
                                          ctypes.POINTER(wt.DWORD)]
    wts.WTSQuerySessionInformationW.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_int,
                                                ctypes.POINTER(ctypes.c_void_p),
                                                ctypes.POINTER(wt.DWORD)]
    wts.WTSQueryUserToken.argtypes = [wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]

    uenv.CreateEnvironmentBlock.argtypes = [ctypes.c_void_p, wt.HANDLE, wt.BOOL]
    uenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]


if os.name == "nt":                       # pragma: no cover - 只在 Windows 上有意义
    _bind()


# ------------------------------------------------------------------ 本进程的事实
def facts() -> dict:
    """本进程在**哪张桌子**上：会话号、窗口站、桌面名、窗口站可见吗。

    ``wsf_visible`` 是这一层唯一真正重要的读数 —— 它决定「我开出来的窗口
    有没有人能看见」，而不是「窗口建没建成」。
    """
    if os.name != "nt":
        return {"session": -1, "station": "", "desktop": "", "wsf_visible": True,
                "pid": os.getpid(), "user": os.environ.get("USERNAME", "")}
    k32, u32 = _dll("kernel32"), _dll("user32")
    sid = wt.DWORD(0xFFFFFFFF)
    k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid))
    h = u32.GetProcessWindowStation()
    name, need = ctypes.create_unicode_buffer(256), wt.DWORD(0)
    u32.GetUserObjectInformationW(h, _UOI_NAME, name, ctypes.sizeof(name),
                                  ctypes.byref(need))
    fl = USEROBJECTFLAGS()
    ok = u32.GetUserObjectInformationW(h, _UOI_FLAGS, ctypes.byref(fl),
                                       ctypes.sizeof(fl), ctypes.byref(need))
    dh = u32.GetThreadDesktop(k32.GetCurrentThreadId())
    dname = ctypes.create_unicode_buffer(256)
    u32.GetUserObjectInformationW(dh, _UOI_NAME, dname, ctypes.sizeof(dname),
                                  ctypes.byref(need))
    return {"session": int(sid.value), "station": name.value or "",
            "desktop": dname.value or "", "wsf_visible": bool(ok and fl.dwFlags & 1),
            "pid": os.getpid(), "user": os.environ.get("USERNAME", "")}


def interactive() -> bool:
    """本进程现在开出来的窗口，**人看得见吗**。

    三条一起才成立：窗口站可见 + 是 ``WinSta0`` + 不在 session 0。
    单看 ``WSF_VISIBLE`` 会在 session 0 的某些配置下被骗（它可以对自建的站设位），
    单看会话号又会在 RDP / 多桌面下误判。

    非 Windows 一律返回 True：那边没有「服务会话与桌面会话隔离」这件事，
    不该拿桥去搅和。
    """
    try:
        f = facts()
    except Exception:                     # 查不到就别乱桥
        return True
    if f["session"] < 0:
        return True
    return bool(f["wsf_visible"] and f["station"].lower() == "winsta0"
                and f["session"] != 0)


# ------------------------------------------------------------------ 会话与权限
def sessions() -> list[dict]:
    """所有会话：谁、什么状态、控制台吗、拿得到 token 吗。

    ``token_ok`` 是**实测**：真的调一次 ``WTSQueryUserToken`` 再关掉。
    查得到用户 ≠ 拿得到 token —— 后者才是桥能不能过的判据。
    """
    if os.name != "nt":
        return []
    wts, k32 = _dll("wtsapi32"), _dll("kernel32")
    pp, n = ctypes.POINTER(WTS_SESSION_INFO)(), wt.DWORD(0)
    if not wts.WTSEnumerateSessionsW(_WTS_CURRENT_SERVER, 0, 1,
                                     ctypes.byref(pp), ctypes.byref(n)):
        return []
    console = int(k32.WTSGetActiveConsoleSessionId())
    out: list[dict] = []
    try:
        arr = ctypes.cast(pp, ctypes.POINTER(WTS_SESSION_INFO * n.value)).contents
        for i in range(n.value):
            s = arr[i]
            user = _qsess(s.SessionId, _WTSUserName) or ""
            dom = _qsess(s.SessionId, _WTSDomainName) or ""
            tok = wt.HANDLE()
            token_ok = bool(wts.WTSQueryUserToken(s.SessionId, ctypes.byref(tok)))
            if token_ok:
                k32.CloseHandle(tok)
            out.append({"id": int(s.SessionId),
                        "state": int(s.State),
                        "state_name": _STATE_NAME.get(int(s.State), "?"),
                        "name": s.pWinStationName or "",
                        "user": user, "domain": dom,
                        "console": int(s.SessionId) == console,
                        "token_ok": token_ok})
    finally:
        wts.WTSFreeMemory(pp)
    return out


def _qsess(sid: int, cls: int) -> str | None:
    wts = _dll("wtsapi32")
    buf, n = ctypes.c_void_p(), wt.DWORD(0)
    if not wts.WTSQuerySessionInformationW(_WTS_CURRENT_SERVER, sid, cls,
                                           ctypes.byref(buf), ctypes.byref(n)):
        return None
    try:
        return ctypes.wstring_at(buf).rstrip("\x00")
    finally:
        wts.WTSFreeMemory(buf)


def pick_session(rows: list[dict], console_id: int) -> tuple[dict | None, str]:
    """从会话表里挑一个「能把窗口放上去」的会话。纯函数 —— 所以它可以被断言。

    判据顺序（先排除，再排序）：
      1. 状态必须 ``Active``：``Disconnected`` 上的窗口人同样看不见，
         那只是「另一个看不见的桌子」。
      2. 必须有用户名：``winlogon`` 那个会话（连登录界面）没有用户 token。
      3. 必须拿得到 token：SYSTEM 之外的身份根本拿不到用户的 token。
      4. 有一个以上时优先**控制台会话**：人真的坐在它前面。
    """
    cands = [r for r in rows
             if r.get("state_name") == "Active" and r.get("user")
             and r.get("token_ok")]
    if not cands:
        why = ("没有 Active 且拿得到 token 的会话"
               if rows else "一个会话都查不到")
        detail = "；".join(
            f"{r['id']} {r['state_name']} {r.get('user') or '(无用户)'}"
            f"{'' if r.get('token_ok') else ' 拿不到token'}"
            for r in rows) if rows else ""
        return None, f"{why}（{detail}）"
    for r in cands:                        # 控制台优先
        if r.get("console") and r["id"] == console_id:
            return r, f"控制台会话 {r['id']}（{r['user']}）"
    r = cands[0]
    return r, f"会话 {r['id']}（{r['user']}，不是控制台但 Active）"


def privileges() -> dict:
    """我们手里这几把钥匙开没开。桥需要 SeTcb，落进程需要另外两把。"""
    names = ("SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege",
             "SeIncreaseQuotaPrivilege", "SeImpersonatePrivilege")
    out = {n: "absent" for n in names}
    if os.name != "nt":
        return out
    adv, k32 = _dll("advapi32"), _dll("kernel32")
    h = wt.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(),
                                _TOKEN_ADJUST_PRIVILEGES | _TOKEN_QUERY,
                                ctypes.byref(h)):
        return out
    try:
        need = wt.DWORD(0)
        adv.GetTokenInformation(h, 3, None, 0, ctypes.byref(need))   # TokenPrivileges
        buf = ctypes.create_string_buffer(max(int(need.value), 16))
        if not adv.GetTokenInformation(h, 3, buf, need, ctypes.byref(need)):
            return out
        count = ctypes.cast(buf, ctypes.POINTER(wt.DWORD)).contents.value
        arr = ctypes.cast(ctypes.addressof(buf) + ctypes.sizeof(wt.DWORD),
                          ctypes.POINTER(LUID_AND_ATTRIBUTES * max(count, 1))).contents
        for i in range(count):
            nm = ctypes.create_unicode_buffer(256)
            ln = wt.DWORD(256)
            adv.LookupPrivilegeNameW(None, ctypes.byref(arr[i].Luid), nm,
                                     ctypes.byref(ln))
            if nm.value in out:
                out[nm.value] = ("enabled"
                                 if arr[i].Attributes & _SE_PRIVILEGE_ENABLED
                                 else "disabled")
    finally:
        k32.CloseHandle(h)
    return out


def _enable(priv: str) -> tuple[bool, int]:
    """把一把钥匙拧开（stdin 里的一份进程 token 上）。已经开着就返回 True。"""
    adv, k32 = _dll("advapi32"), _dll("kernel32")
    h = wt.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(),
                                _TOKEN_ADJUST_PRIVILEGES | _TOKEN_QUERY,
                                ctypes.byref(h)):
        return False, ctypes.get_last_error()
    try:
        luid = LUID()
        if not adv.LookupPrivilegeValueW(None, priv, ctypes.byref(luid)):
            return False, ctypes.get_last_error()
        tp = TOKEN_PRIVILEGES(1, (LUID_AND_ATTRIBUTES * 1)(
            LUID_AND_ATTRIBUTES(luid, _SE_PRIVILEGE_ENABLED)))
        ok = bool(adv.AdjustTokenPrivileges(h, False, ctypes.byref(tp), 0,
                                            None, None))
        err = ctypes.get_last_error()      # ERROR_NOT_ALL_ASSIGNED = 1300 → 没这把钥匙
        return ok and err == 0, err
    finally:
        k32.CloseHandle(h)


def webview2() -> dict:
    """WebView2 Runtime 装没装、什么版本。没装就不要谈窗口 —— 那是另一件事。"""
    out = {"version": "", "where": ""}
    if os.name != "nt":
        return out
    try:
        import winreg
    except Exception:
        return out
    for key in _WEBVIEW2_KEYS:
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, key) as k:
                    v, _ = winreg.QueryValueEx(k, "pv")
                if v:
                    return {"version": str(v), "where": key.split("\\")[1]}
            except OSError:
                continue
    return out


def probe() -> dict:
    """一眼看清「窗口为什么开不出来 / 该开在哪」。**只查，不动。**

    这是这一层对外的说明书：出问题时先跑它，而不是猜。
    """
    me = facts()
    rows = sessions()
    k32 = _dll("kernel32") if os.name == "nt" else None
    console = int(k32.WTSGetActiveConsoleSessionId()) if k32 else -1
    target, target_why = pick_session(rows, console)
    here = interactive()
    if here:
        verdict, advice = "interactive", "本进程就在人的桌面上，直接开窗口即可。"
    elif target:
        verdict = "bridge"
        advice = (f"本进程在会话 {me['session']}（{me['station'] or '无窗口站'}），"
                  f"人看不见；可以把窗口桥到 {target_why} 的桌面上。")
    else:
        verdict = "none"
        advice = ("本进程没有可交互桌面，也没有能把窗口放过去的会话 —— "
                  "这时**连浏览器回退都是假的**（它同样开在看不见的会话里）。")
    return {"platform": sys.platform, "self": me, "interactive": here,
            "sessions": rows, "console_session": console,
            "target": target, "target_why": target_why,
            "privileges": privileges(), "webview2": webview2(),
            "verdict": verdict, "advice": advice}


# ------------------------------------------------------------------ 落进程
def spawn(session_id: int, argv: list[str], cwd: str | None = None,
          log: Path | None = None, timeout: float = 30.0) -> dict:
    """在 ``session_id`` 的桌面上起一个进程。返回 ``{ok, pid, session, why}``。

    三件必须做的事，缺一件就是「起不来 / 起来了也看不见」：
      1. ``WTSQueryUserToken`` —— 拿那个人在那个会话里的 primary token；
      2. 把 SeAssignPrimaryToken / SeIncreaseQuota 拧开（默认是关的）；
      3. ``lpDesktop="winsta0\\default"`` —— 不指定的话进程会落在
         我们自己的（不可见）窗口站上，白起。
    """
    if os.name != "nt":
        return {"ok": False, "why": "不是 Windows，没有会话桥这回事"}
    for priv in ("SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege"):
        ok, err = _enable(priv)
        if not ok:
            _LOG.warning("拧不开 %s（err=%s）—— 桥可能会失败", priv, err)
    wts, adv, k32, uenv = (_dll("wtsapi32"), _dll("advapi32"), _dll("kernel32"),
                           _dll("userenv"))
    tok = wt.HANDLE()
    if not wts.WTSQueryUserToken(session_id, ctypes.byref(tok)):
        err = ctypes.get_last_error()
        return {"ok": False, "why": f"WTSQueryUserToken({session_id}) 失败："
                                    f"{err}（{ctypes.WinError(err).strerror}）"}
    env = ctypes.c_void_p()
    if not uenv.CreateEnvironmentBlock(ctypes.byref(env), tok, False):
        _LOG.warning("CreateEnvironmentBlock 失败（err=%s），用空环境起",
                     ctypes.get_last_error())
        env = ctypes.c_void_p()
    try:
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = "winsta0\\default"
        si.dwFlags = _STARTF_USESHOWWINDOW
        si.wShowWindow = _SW_SHOWNORMAL

        # 子进程的 stdout/stderr 接到日志文件上。
        # 为什么值得为此开继承句柄：它在另一个会话里、又没有控制台，
        # 一旦 python 在 import 阶段就崩了，父进程能看到的只有「进程还在/不在了」。
        # 第 53 轮就是靠这个才发现「日志空着」到底意味着什么。
        keep = None
        inherit = False
        if log is not None:
            try:
                import msvcrt
                log.parent.mkdir(parents=True, exist_ok=True)
                keep = open(log, "ab", buffering=0)      # noqa: SIM115
                h = msvcrt.get_osfhandle(keep.fileno())
                os.set_handle_inheritable(h, True)
                si.dwFlags |= _STARTF_USESTDHANDLES
                si.hStdOutput = wt.HANDLE(h)
                si.hStdError = wt.HANDLE(h)
                inherit = True
            except Exception as exc:                      # noqa: BLE001
                _LOG.debug("接不住子进程输出（%s），继续", exc)

        pi = PROCESS_INFORMATION()
        cmd = ctypes.create_unicode_buffer(_cmdline(argv))
        ok = bool(adv.CreateProcessAsUserW(
            tok, None, cmd, None, None, inherit,
            _CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW,
            env, cwd, ctypes.byref(si), ctypes.byref(pi)))
        if not ok:
            err = ctypes.get_last_error()
            return {"ok": False, "why": f"CreateProcessAsUser 失败：{err}"
                                        f"（{ctypes.WinError(err).strerror}）"}
        sid = wt.DWORD(0)
        k32.ProcessIdToSessionId(pi.dwProcessId, ctypes.byref(sid))
        _LOG.info("已在会话 %s 起进程 pid=%s", sid.value, pi.dwProcessId)
        return {"ok": True, "pid": int(pi.dwProcessId), "session": int(sid.value),
                "handle": int(pi.hProcess or 0), "thread": int(pi.hThread or 0),
                "why": f"会话 {sid.value}"}
    finally:
        if keep is not None:
            keep.close()
        k32.CloseHandle(tok)
        if env:
            uenv.DestroyEnvironmentBlock(env)


def session_sid(session_id: int) -> str:
    """那个会话里登录用户的 SID（``S-1-5-21-...``）。拿不到就是空串。"""
    if os.name != "nt":
        return ""
    wts, adv, k32 = _dll("wtsapi32"), _dll("advapi32"), _dll("kernel32")
    tok = wt.HANDLE()
    if not wts.WTSQueryUserToken(session_id, ctypes.byref(tok)):
        return ""
    try:
        need = wt.DWORD(0)
        adv.GetTokenInformation(tok, 1, None, 0, ctypes.byref(need))   # TokenUser
        buf = ctypes.create_string_buffer(max(int(need.value), 16))
        if not adv.GetTokenInformation(tok, 1, buf, need, ctypes.byref(need)):
            return ""
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        out = ctypes.c_wchar_p()
        if not adv.ConvertSidToStringSidW(ctypes.c_void_p(psid),
                                          ctypes.byref(out)):
            return ""
        try:
            return out.value or ""
        finally:
            k32.LocalFree(out)
    finally:
        k32.CloseHandle(tok)


def grant(path: Path, sid: str) -> tuple[bool, str]:
    """把 ``path`` 授给那个 SID（可继承的 Modify）。

    为什么必须有这一句：我们（SYSTEM）随手建出来的目录，DACL 往往只有
    SYSTEM/Administrators。把它的路径交给**另一个用户**的进程，等于给了它一个
    进不去的门 —— 而它失败的方式是「什么都没写」，看起来像我们这边超时。

    用 SID 而不是用户名：``icacls *S-1-5-21-...`` 与本机语言、改名都无关。
    """
    if not sid:
        return False, "拿不到 SID"
    try:
        cp = subprocess.run(["icacls", str(path), "/grant", f"*{sid}:(OI)(CI)M"],
                            capture_output=True, text=True, encoding="oem",
                            errors="replace")
        return cp.returncode == 0, (cp.stdout or cp.stderr or "").strip()
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _cmdline(argv: list[str]) -> str:
    """Windows 的命令行：自己拼引号。``subprocess.list2cmdline`` 的规则就是规则。"""
    return subprocess.list2cmdline([str(a) for a in argv])


def exit_code(handle: int) -> int | None:
    """进程还在跑就给 None，退了给退出码。"""
    k32 = _dll("kernel32")
    r = k32.WaitForSingleObject(wt.HANDLE(handle), 0)
    if r == _WAIT_TIMEOUT:
        return None
    code = wt.DWORD(0)
    k32.GetExitCodeProcess(wt.HANDLE(handle), ctypes.byref(code))
    return int(code.value)


def alive(pid: int) -> bool | None:
    """这个 pid 还活着吗。**只有确定死亡才返回 False**。

    用户进程打不开 SYSTEM 进程的句柄（access denied）—— 那叫「不知道」。
    把「不知道」当成「死了」，会让桥来的窗口刚开就自己关掉。
    """
    k32 = _dll("kernel32")
    h = k32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED, False, int(pid))
    if not h:
        err = ctypes.get_last_error()
        if err in (87, 1168):        # ERROR_INVALID_PARAMETER / ERROR_NOT_FOUND
            return False             # 「没有这个进程」= 确定死了，不是「不知道」
        return None
    try:
        return k32.WaitForSingleObject(h, 0) != _WAIT_OBJECT_0
    finally:
        k32.CloseHandle(h)


# ------------------------------------------------------------------ 握手
def parse_handshake(text: str) -> dict:
    """读子进程写的握手 json。**坏文件不是异常，是结论。**

    半个 json（写到一半被杀）、不是 json、``ok`` 缺失、``ok`` 不是 bool ——
    每一种都要给出「为什么」，而不是抛出去让上层看不见现场。
    """
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "why": "握手文件是空的"}
    try:
        obj = json.loads(raw)
    except Exception as exc:
        return {"ok": False, "why": f"握手文件不是 json（{type(exc).__name__}: "
                                    f"{exc}）：{raw[:120]!r}"}
    if not isinstance(obj, dict):
        return {"ok": False, "why": f"握手文件不是对象：{raw[:120]!r}"}
    if "ok" not in obj:
        return {"ok": False, "why": f"握手文件里没有 ok：{raw[:120]!r}"}
    if not isinstance(obj["ok"], bool):
        return {"ok": False, "why": f"握手里的 ok 不是布尔：{obj['ok']!r}"}
    out = dict(obj)
    if not out["ok"] and not out.get("why"):
        out["why"] = "子进程说它没成，但没写原因"
    return out


def _pkg_root() -> str:
    """包所在的那一层（``-m agentworkspace.winhost`` 要从这里找得到包）。"""
    return str(Path(__file__).resolve().parent.parent)


def child_argv(python: str, *, url: str, handshake: Path, log: Path, stop: Path,
               beat: Path | None = None, title: str = TITLE, width: int = 1180,
               height: int = 800, storage: Path | None = None,
               cdp: int | None = None, parent_pid: int = 0, debug: bool = False,
               timeout: float = HANDSHAKE_TIMEOUT) -> list[str]:
    """子进程要跑的那串东西。**纯函数** —— 所以「路径带空格会不会拼错」可以断言。"""
    argv = [str(python), "-m", "agentworkspace.winhost", "--child",
            "--url", str(url), "--handshake", str(handshake),
            "--log", str(log), "--stop", str(stop),
            "--title", str(title), "--width", str(int(width)),
            "--height", str(int(height)), "--parent-pid", str(int(parent_pid)),
            "--timeout", f"{float(timeout):g}"]
    if beat is not None:
        argv += ["--beat", str(beat)]
    if storage is not None:
        argv += ["--storage", str(storage)]
    if cdp:
        argv += ["--cdp", str(int(cdp))]
    if debug:
        argv += ["--debug"]
    return argv


class Bridge:
    """一次「桥过去」的会话。``ok`` 之后用它 ``wait()`` / ``close()``。"""

    def __init__(self) -> None:
        self.ok = False
        self.status = NOWHERE
        self.why = ""
        self.pid = 0
        self.session = 0
        self.facts: dict = {}
        self.handshake = Path()
        self.stop = Path()
        self.log = Path()
        self.beat = Path()
        self._handle = 0
        self._thread = 0
        self._closed = False
        self._beat_stop = threading.Event()

    # -- 读 ---------------------------------------------------------
    def tail(self, n: int = 12) -> str:
        """子进程日志的最后几行 —— 现场就靠它。"""
        try:
            lines = self.log.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return ""
        return "\n".join(lines[-n:])

    def report(self) -> str:
        bits = [f"窗口：{self.status}"]
        if self.pid:
            bits.append(f"pid={self.pid} / 会话 {self.session}")
        if self.why:
            bits.append(self.why)
        if self.facts.get("ua"):
            bits.append(f"UA={self.facts['ua'][:60]}")
        return " · ".join(bits)

    # -- 心跳 -------------------------------------------------------
    def _beat(self) -> None:
        """每 2 秒摸一下心跳文件，告诉子进程「父进程还活着」。

        为什么不是「让子进程看住父进程 pid」：用户身份的进程打不开 SYSTEM 进程的
        句柄（access denied），那是**不知道**，而不该被当成**死了**。可桥来的窗口
        也不能因为「不知道」就永远留在人的桌上 —— 服务被 kill 之后，那个人会看到
        一个关不掉的窗口。心跳文件是两边都读得懂、又不需要任何权限的信号。
        """
        while not self._beat_stop.wait(BEAT_EVERY):
            try:
                self.beat.write_text(f"{time.time():.0f}", encoding="utf-8")
            except OSError:
                return

    # -- 等 ---------------------------------------------------------
    def wait(self, timeout: float | None = None) -> int | None:
        """等子进程退出（窗口关了）。返回退出码；``timeout`` 内没退返回 None。

        不能一句 ``WaitForSingleObject(INFINITE)``：那样 Ctrl+C 要等窗口关了才
        被处理。每次最多等 0.5 秒，让 Python 有机会跑信号处理器。
        """
        if not self._handle:
            return None
        t0 = time.time()
        while True:
            code = exit_code(self._handle)
            if code is not None:
                return code
            if timeout is not None and time.time() - t0 >= timeout:
                return None
            time.sleep(0.5)

    def close(self, grace: float = CLOSE_GRACE) -> bool:
        """让它自己关窗；不关就杀。返回「是不是它自己关的」。"""
        if self._closed:
            return True
        self._closed = True
        self._beat_stop.set()                  # 心跳先停：别让子进程以为父进程还在
        self.stop.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.stop.write_text("stop", encoding="utf-8")
        except OSError:
            pass
        if not self._handle:
            return True
        polite = self.wait(timeout=grace) is not None
        if not polite:
            k32 = _dll("kernel32")
            k32.TerminateProcess(wt.HANDLE(self._handle), 1)
            self.wait(timeout=3.0)
        if self._thread:
            k32 = _dll("kernel32")
            k32.CloseHandle(wt.HANDLE(self._thread))
            self._thread = 0
        k32 = _dll("kernel32")
        k32.CloseHandle(wt.HANDLE(self._handle))
        self._handle = 0
        return polite


def open_window(url: str, *, title: str = TITLE, width: int = 1180,
                height: int = 800, storage: Path | None = None,
                cdp: int | None = None, debug: bool = False,
                timeout: float = HANDSHAKE_TIMEOUT,
                workdir: Path | None = None) -> Bridge:
    """在**人的桌面**上开一个真窗口，等到它报 loaded（或说清为什么没有）。

    返回的 ``Bridge`` 一定不抛：失败也是结论（``status`` + ``why`` + ``tail()``）。
    调用方拿到 ``ok`` 之后负责 ``wait()`` 与 ``close()``。
    """
    b = Bridge()
    if os.name != "nt":
        b.status, b.why = UNAVAILABLE, "不是 Windows：没有会话桥这回事"
        return b
    probe_ = probe()
    target = probe_.get("target")
    if not target:
        b.status, b.why = NOWHERE, probe_.get("target_why") or "没有可用的会话"
        return b

    base = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="aw-window-"))
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path(tempfile.mkdtemp(prefix="aw-window-"))
    sid = session_sid(int(target["id"]))
    # 交给另一个用户进程的**每一个**目录都得对他可写。第 53 轮的相位二就是
    # 在 `.shell` 上摔的：window/ 授了权，上层的 profile 目录没有，子进程
    # 一进 webview.start(storage_path=...) 就是 PermissionError —— 而界面上
    # 看起来是「窗口开了但页面没渲染」，一个字的真相都没有。
    for d in ((Path(storage) if storage is not None else None), base):
        if d is None:
            continue
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        ok_grant, grant_why = grant(d, sid)
        if not ok_grant:
            _LOG.warning("没能把 %s 授给会话 %s 的用户：%s —— 子进程可能写不了",
                         d, target["id"], grant_why)
    b.handshake = base / "window.json"
    b.stop = base / "window.stop"
    b.log = base / "window.log"
    b.beat = base / "window.beat"
    for p in (b.handshake, b.stop, b.log, b.beat):   # 上一轮的现场不能冒充这一轮的
        try:
            p.unlink()
        except OSError:
            pass

    argv = child_argv(sys.executable, url=url, handshake=b.handshake, log=b.log,
                      stop=b.stop, beat=b.beat, title=title, width=width,
                      height=height,
                      storage=storage, cdp=cdp, parent_pid=os.getpid(),
                      debug=debug, timeout=timeout)
    _LOG.info("会话桥：%s → 会话 %s", " ".join(argv[:6] + ["…"]), target["id"])
    r = spawn(int(target["id"]), argv, cwd=_pkg_root(), log=b.log)
    if not r.get("ok"):
        b.status = NOWHERE
        b.why = r.get("why") or "起不了子进程"
        return b
    b.pid, b.session = int(r["pid"]), int(r["session"])
    b._handle, b._thread = int(r.get("handle") or 0), int(r.get("thread") or 0)
    threading.Thread(target=b._beat, name="aw-beat", daemon=True).start()

    t0 = time.time()
    while time.time() - t0 < timeout:
        if b.handshake.exists():
            got = parse_handshake(b.handshake.read_text(encoding="utf-8",
                                                        errors="replace"))
            if got.get("ok"):
                b.ok, b.status, b.facts = True, OK, got
                b.why = f"窗口在会话 {b.session} 的桌面上"
            else:
                b.status, b.why = BLANK, got.get("why") or "子进程说没成"
                b.facts = got
            return b
        code = exit_code(b._handle) if b._handle else None
        if code is not None:                       # 死了还没握手 = 起不来
            tail = b.tail()
            b.status = UNAVAILABLE if "webview" in tail.lower() else BLANK
            b.why = (f"子进程退出（code={code}）却没报 loaded"
                     + (f"：{tail.splitlines()[-1]}" if tail else ""))
            return b
        time.sleep(POLL)
    b.status = BLANK
    b.why = f"{timeout:g}s 内没有报 loaded（窗口开了但页面没渲染？）"
    if not b.log.exists() or not b.log.read_text(encoding="utf-8",
                                                 errors="replace").strip():
        # 日志一个字都没有 = 子进程连第一行都没写出来。最常见的原因是
        # **目标用户写不了 workdir**（比如 workdir 在 SYSTEM 的临时目录里）。
        b.why += (f"；而且日志是空的 —— 目标用户可能写不了 {base}"
                  "（workdir 要在两边都写得进的地方）")
    return b


# ------------------------------------------------------------------ 子进程
def _logline(path: Path, text: str) -> None:
    """子进程的日志：它没有控制台（CREATE_NO_WINDOW），这里是唯一的现场。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {text}\n")
    except OSError:
        pass


def child(argv: list[str] | None = None) -> int:
    """子进程入口：在**它被放进来的那个会话**里开一个真窗口。

    它跑在人的桌面上，所以这里看到的 ``session`` / ``station`` 就是证据本身 ——
    握手 json 里那几个字段不是自夸，是它查自己得来的。
    """
    import argparse

    ap = argparse.ArgumentParser(prog="agentworkspace.winhost --child")
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--url", required=True)
    ap.add_argument("--handshake", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--stop", required=True)
    ap.add_argument("--title", default=TITLE)
    ap.add_argument("--width", type=int, default=1180)
    ap.add_argument("--height", type=int, default=800)
    ap.add_argument("--storage", default=None)
    ap.add_argument("--cdp", type=int, default=0)
    ap.add_argument("--parent-pid", type=int, default=0)
    ap.add_argument("--beat", default=None, help="父进程的心跳文件")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--timeout", type=float, default=HANDSHAKE_TIMEOUT)
    a = ap.parse_args(argv or sys.argv[1:])

    handshake, log = Path(a.handshake), Path(a.log)
    stop = Path(a.stop)
    beat = Path(a.beat) if a.beat else None
    wrote = {"done": False}
    fired = threading.Event()          # loaded 到过没有（超时看门狗用）

    def report(obj: dict) -> None:
        if wrote["done"]:
            return
        wrote["done"] = True
        payload = dict(facts())
        payload.update(obj)
        payload.setdefault("at", time.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            handshake.parent.mkdir(parents=True, exist_ok=True)
            handshake.write_text(json.dumps(payload, ensure_ascii=False),
                                 encoding="utf-8")
        except OSError as exc:
            _logline(log, f"握手写不出去：{exc}")

    _logline(log, f"子进程起来 pid={os.getpid()} 会话={facts()['session']} "
                  f"站={facts()['station']} 可见={facts()['wsf_visible']}")
    if a.cdp:
        # 必须在 import webview **之前**：WebView2 在环境变量里读浏览器参数
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = \
            f"--remote-debugging-port={a.cdp}"
        _logline(log, f"CDP 端口 {a.cdp}")
    try:
        import webview
    except Exception as exc:                   # noqa: BLE001
        _logline(log, f"import webview 失败：{exc}")
        report({"ok": False, "why": f"pywebview 起不来：{type(exc).__name__}: {exc}"})
        return UNAVAILABLE_RC

    try:
        x = y = None
        try:                                    # 装进**这个会话**的工作区
            from .shell import fit
            x, y, w, h = fit(a.width, a.height)
        except Exception:                       # noqa: BLE001
            w, h = a.width, a.height
        kw = {"min_size": (min(760, w), min(520, h)), "background_color": "#f7f6f4"}
        if x is not None:
            kw.update(x=x, y=y)
        try:
            win = webview.create_window(a.title, a.url, width=w, height=h,
                                        text_select=True, **kw)
        except TypeError:                       # 老版本没有 text_select
            win = webview.create_window(a.title, a.url, width=w, height=h, **kw)
        _logline(log, f"create_window 完成 {w}x{h} @ {x},{y}")

        def on_loaded() -> None:                # 页面真的渲染出来了
            fired.set()
            ua = ""
            try:
                ua = str(win.evaluate_js("navigator.userAgent") or "")
            except Exception as exc:            # noqa: BLE001
                _logline(log, f"读 UA 失败：{exc}")
            _logline(log, f"loaded ua={ua[:80]}")
            report({"ok": True, "ua": ua, "url": a.url,
                    "size": [w, h] if x is not None else [a.width, a.height]})

        win.events.loaded += on_loaded

        def watch() -> None:
            """关窗的三个理由：有人要求关、父进程确定死了、心跳过期。

            **每一条都包在 try 里**：这几个文件是别的进程写的，我们可能连 stat
            都不许（PermissionError）。一个「查不到」不该让看门狗线程死掉 ——
            它一死，窗口就再也关不上了（第 53 轮就是这么卡了 40 秒）。
            """
            def _reason() -> str:
                try:
                    if stop.exists():
                        return "收到停止标记"
                except OSError:
                    pass
                if a.parent_pid and alive(a.parent_pid) is False:
                    return "父进程没了"
                if beat is not None:
                    try:
                        age = time.time() - beat.stat().st_mtime
                        if age > BEAT_STALE:
                            return f"父进程心跳停了 {age:.0f}s"
                    except OSError:
                        pass                    # 读不到 ≠ 没心跳
                return ""

            t0 = time.time()
            while time.time() - t0 < 86400:
                why = _reason()
                if why:
                    _logline(log, f"{why} → 关窗")
                    break
                time.sleep(0.4)
            try:
                win.destroy()
            except Exception:                   # noqa: BLE001
                pass

        threading.Thread(target=watch, name="aw-window-watch", daemon=True).start()

        def watchdog() -> None:
            """窗口开了、页面却一直不 loaded —— 这是**另一种失败**，必须自己收场。

            没有这一段的时候，`webview.start()` 会永远挂着（第 53 轮实测：
            非交互会话里窗口建成了、loaded 永不到来，进程活到被强杀为止）。
            父进程那边看到的是「超时」，而这个子进程自己一句解释都没留下。
            """
            if fired.wait(a.timeout):
                return
            _logline(log, f"{a.timeout:g}s 内页面没 loaded → 关窗")
            report({"ok": False,
                    "why": f"{a.timeout:g}s 内页面没 loaded（窗口开了但不渲染）"})
            try:
                win.destroy()
            except Exception:                   # noqa: BLE001
                pass

        threading.Thread(target=watchdog, name="aw-window-timeout",
                         daemon=True).start()
        kw2 = {"debug": bool(a.debug)}
        if a.storage:
            try:
                Path(a.storage).mkdir(parents=True, exist_ok=True)
                kw2.update(private_mode=False, storage_path=str(a.storage))
            except OSError as exc:
                # profile 放哪是**装潢**，窗口能不能开是**功能**。
                # 装潢失败不许把功能一起带走 —— 记一行，用 pywebview 的临时 profile。
                _logline(log, f"profile 目录用不了（{exc}）→ 改用默认临时 profile")
        webview.start(**kw2)                    # 阻塞到窗口关闭
        _logline(log, "窗口已关闭")
        return 0
    except Exception as exc:                    # noqa: BLE001
        _logline(log, f"开窗失败：{type(exc).__name__}: {exc}")
        report({"ok": False, "why": f"开窗失败：{type(exc).__name__}: {exc}"})
        return 1


UNAVAILABLE_RC = 3


def _print_probe(p: dict) -> None:
    s = p["self"]
    print(f"本进程：会话 {s['session']} · 窗口站 {s['station'] or '(无)'}"
          f"（可见={'是' if s['wsf_visible'] else '否'}）· 桌面 {s['desktop'] or '(无)'}")
    print(f"可交互：{'是' if p['interactive'] else '否'} · 控制台会话 {p['console_session']}")
    print("会话表：")
    for r in p["sessions"]:
        print(f"  {r['id']:>2} {r['state_name']:<12} {r['name'] or '':<24}"
              f" {r['domain']}\\{r['user']:<10} token={r['token_ok']}"
              f"{'  ← 控制台' if r['console'] else ''}")
    print(f"目标：{p['target']['id'] if p['target'] else '（没有）'} "
          f"· {p['target_why']}")
    print("权限：" + "，".join(f"{k}={v}" for k, v in p["privileges"].items()))
    print(f"WebView2：{p['webview2']['version'] or '（没装）'}"
          f" {p['webview2']['where']}")
    print(f"判据：{p['verdict']} —— {p['advice']}")


def main(argv: list[str] | None = None) -> int:
    import argparse

    args = list(argv if argv is not None else sys.argv[1:])
    if "--child" in args:              # 子进程那条路不跟父进程共用一套参数语义
        return child(args)

    ap = argparse.ArgumentParser(prog="agentworkspace.winhost",
                                 description="会话桥：把窗口放到人的桌面上")
    ap.add_argument("--probe", action="store_true", help="查清窗口能开在哪（只查不动）")
    ap.add_argument("--json", action="store_true", help="probe 用 json 输出")
    ap.add_argument("--open", dest="open_url", default=None,
                    help="开一个真窗口（阻塞到窗口关闭）")
    ap.add_argument("--title", default=TITLE)
    ap.add_argument("--cdp", type=int, default=0, help="给窗口开一个 CDP 端口（验收用）")
    a, rest = ap.parse_known_args(argv)

    if a.open_url:
        b = open_window(a.open_url, title=a.title, cdp=a.cdp or None)
        print(b.report(), flush=True)
        if not b.ok:
            if t := b.tail():
                print(t, flush=True)
            return 1
        try:
            b.wait()
        except KeyboardInterrupt:
            pass
        finally:
            b.close()
        return 0
    p = probe()
    if a.json:
        print(json.dumps(p, ensure_ascii=False, indent=2))
    else:
        _print_probe(p)
    return 0 if p["verdict"] == "interactive" else (
        0 if p["verdict"] == "bridge" else 2)


def __main__(argv: list[str] | None = None) -> int:
    """命令行入口。"""
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(__main__())
