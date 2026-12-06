"""极小 HTTP 客户端（只用标准库）—— 只为两条频道的协议调用。

为什么不引入 requests / httpx：频道是「把工作台接到聊天软件上」的入口，多一个依赖
就多一处装不上的可能；而这里要的东西只有三样：

    get_json(url, params)        拿二维码、查扫码状态
    post_json(url, payload)      换 Stream 接入点、发消息
    post_json_status(...)        **不抛**非 2xx，把状态码与正文交回去
    get_bytes(url, max_bytes)    下载二进制（收到的图 / 文件），**边收边量**
    post_bytes(url, data)        上传二进制（微信 CDN），要读响应头

第三条是钉钉的 `sessionWebhook` 要的：42001 表示「webhook 过期」，那是一个**要处理**
的返回值，不是异常 —— 抛出来调用方只会记一句「发送失败」，而人想知道的是「它过期了」。

失败一律抛 :class:`HttpError`（带状态码与正文前 300 字）。渠道 API 的错误几乎总藏在
正文里，光看 400 没法排查。
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional
from urllib.parse import urlencode, urlparse

USER_AGENT = "agentworkspace-channel/1.0"


class HttpError(RuntimeError):
    """HTTP 调用失败：非 2xx，或响应不是 JSON。"""

    def __init__(self, message: str, *, status: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _url(url: str, params: Optional[Dict[str, Any]]) -> str:
    if not params:
        return url
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f"{url}{'&' if '?' in url else '?'}{query}"


def request_json(url: str, *, method: str = "POST",
                 payload: Optional[Dict[str, Any]] = None,
                 params: Optional[Dict[str, Any]] = None,
                 headers: Optional[Dict[str, str]] = None,
                 timeout: float = 15.0) -> Any:
    """发一个请求并把响应解析成 JSON；2xx 之外抛 `HttpError`。"""
    url = _url(url, params)
    body: Optional[bytes] = None
    hdrs: Dict[str, str] = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)

    req = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:                       # noqa: BLE001
            pass
        raise HttpError(f"HTTP {exc.code} {url}: {detail[:300]}",
                        status=exc.code, body=detail) from exc
    except urllib.error.URLError as exc:
        raise HttpError(f"连接 {url} 失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise HttpError(f"{url} 超时（{timeout}s）") from exc
    except (OSError, http.client.HTTPException) as exc:
        # 读到一半断连（ConnectionResetError / IncompleteRead / SSLError）不上面那几条
        # 之列。本模块的承诺是「失败一律抛 HttpError」—— 漏出去的那一个会让整条消息
        # 连同正文一起被丢掉（调用方只捕 HttpError）。
        raise HttpError(f"{url} 读取响应失败：{type(exc).__name__}: {exc}") from exc

    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HttpError(f"{url} 返回的不是 JSON：{text[:300]}",
                        status=status, body=text) from exc


def get_json(url: str, **kwargs: Any) -> Any:
    return request_json(url, method="GET", **kwargs)


def post_json(url: str, payload: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
    return request_json(url, method="POST",
                        payload=payload if payload is not None else {}, **kwargs)


def post_json_status(url: str, payload: Optional[Dict[str, Any]] = None,
                     *, timeout: float = 15.0,
                     headers: Optional[Dict[str, str]] = None,
                     method: str = "POST") -> tuple[int, str]:
    """POST 一个 JSON，返回 `(状态码, 正文)` —— **非 2xx 不抛**。

    钉钉的 `sessionWebhook` 用状态码表达业务结果（过期 = 400 / 410，正文里通常带
    errcode 310000），所以这条路必须能把「失败」当返回值交回来。连接层失败仍然
    返回 `(0, 原因)`：调用方判 `status == 200` 就够了，不需要区分「连不上」和「被拒」。

    ``headers`` 是给开放平台那几条接口倒的：卡片接口认
    ``x-acs-dingtalk-access-token``，而不是 URL 上的 ticket。

    动词由 ``method`` 决定：钉钉卡片那两条接口一条 POST（投放）、一条 PUT（流式
    收尾），而 urllib 的动词只是 ``Request`` 的一个参数 —— 让业务代码各自去拼字符串，
    等于把「这一步用哪个动词」散到第二、第三处，迟早点会漂。
    """
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    hdrs: Dict[str, str] = {"Content-Type": "application/json",
                            "Accept": "application/json",
                            "User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception:                       # noqa: BLE001
            return exc.code, ""
    except urllib.error.URLError as exc:
        return 0, str(exc.reason)
    except TimeoutError:
        return 0, "timeout"


def put_json_status(url: str, payload: Optional[Dict[str, Any]] = None,
                    *, timeout: float = 15.0,
                    headers: Optional[Dict[str, str]] = None) -> tuple[int, str]:
    """PUT 一个 JSON，语义与 :func:`post_json_status` **逐字相同**。

    单独开一个入口，而不是让调用方传 ``method``：卡片那条「收尾」接口只有 PUT 这
    一种写法，而它的失败判据与投放一模一样 —— 非 2xx **不抛**，失败当返回值交回来。
    """
    return post_json_status(url, payload, timeout=timeout, headers=headers,
                            method="PUT")


def _read_capped(resp, max_bytes: int) -> bytes:
    """从响应里读字节，**边收边量**：超限就当场停，不为一份会被拒的内容先读进内存。

    ``max_bytes <= 0`` 表示不设上限（调用方自己担保）。分块读而不是 ``resp.read()``：
    后者会把整份内容一次性放进内存，而「它有多大」恰恰是我们要先知道的事。
    """
    if max_bytes <= 0:
        return resp.read()
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(min(65536, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HttpError(f"内容超过上限 {max_bytes} 字节", status=0)
        chunks.append(chunk)
    return b"".join(chunks)


def get_bytes(url: str, *, timeout: float = 15.0, max_bytes: int = 0,
              headers: Optional[Dict[str, str]] = None) -> bytes:
    """GET 一段二进制；2xx 之外抛 :class:`HttpError`。

    两条频道的收媒体都走这里（微信 CDN / 钉钉换出来的 downloadUrl）。失败原因里
    **不带 URL** —— 它含下载凭证，而那句话会进正文 → 模型上下文 → 可能原样回给
    对方。详情留给调用方的日志。
    """
    hdrs: Dict[str, str] = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _read_capped(resp, max_bytes)
    except urllib.error.HTTPError as exc:
        raise HttpError(f"HTTP {exc.code}（{_host(url)}）", status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise HttpError(f"连接 {_host(url)} 失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise HttpError(f"{_host(url)} 超时（{timeout}s）") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise HttpError(f"{_host(url)} 读取失败：{type(exc).__name__}: {exc}") from exc


def post_bytes(url: str, data: bytes, *, headers: Optional[Dict[str, str]] = None,
               timeout: float = 60.0) -> tuple[int, Dict[str, str], bytes]:
    """POST 一段二进制，返回 ``(状态码, 响应头（小写键）, 正文)``；非 2xx 抛。

    为什么要读**响应头**：微信 CDN 上传成功后把落点放在 ``x-encrypted-param`` 里，
    正文可能是空的 —— 只看正文会以为「传了个寂寞」。
    """
    hdrs: Dict[str, str] = {"User-Agent": USER_AGENT,
                            "Content-Type": "application/octet-stream"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            got = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return status, got, resp.read()
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read() or b""
        except Exception:                       # noqa: BLE001
            pass
        raise HttpError(f"HTTP {exc.code}（{_host(url)}）：{body[:200]!r}",
                        status=exc.code, body=body.decode("utf-8", "replace")) from exc
    except urllib.error.URLError as exc:
        raise HttpError(f"连接 {_host(url)} 失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise HttpError(f"{_host(url)} 超时（{timeout}s）") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise HttpError(f"{_host(url)} 读取失败：{type(exc).__name__}: {exc}") from exc


def _host(url: str) -> str:
    """地址的主机名 —— 错误文案里可以出现它，但不能出现整条地址（带凭证）。"""
    try:
        return urlparse(url).hostname or "远端"
    except ValueError:
        return "远端"
