"""智学网阅卷接口封装（逆向自前端真实请求）。

特性：
- 作用域内直连国内智学网与静态图床，不篡改全局 `socket` 或 `urllib` 状态
- 遇 Clash Fake-IP（`198.18.*`）自动走物理网卡直连国内 DNS（223.5.5.5 / 119.29.29.29）动态解析真 IP
- 复用 HTTP/1.1 Keep-Alive 长连接 + 断线自动重连重试
- 自动清洗官方富文本答案（提取全部 `<img data-latex="...">` 并去除 HTML 干扰标签）
"""

from __future__ import annotations

import html
import http.client
import json
import re
import socket
import ssl
import struct
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlencode, urljoin, urlsplit

from .paths import CONFIG, IMGS, STATE

HOST = "https://pt-ali-bj.zhixue.com"
MARKING_HOSTS = (HOST, "https://pt-ali-bj-re.zhixue.com")
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

_FALLBACK_IPS = {
    "pt-ali-bj.zhixue.com": "203.107.36.37",
    "www.zhixue.com": "203.107.36.37",
}
_DNS_CACHE: dict[str, tuple[str, float]] = {}
_DNS_LOCK = threading.Lock()
_DNS_TTL = 300.0

_COOKIE_CACHE: tuple[tuple[int, str, str], str] | None = None
_COOKIE_LOCK = threading.Lock()


class AuthExpired(RuntimeError):
    """登录态失效（服务器返回登录页或鉴权失败）。"""


_PHYSICAL_IP_CACHE: str | None = None
_PHYSICAL_IP_CHECKED = False


def _candidate_local_ips() -> list[str]:
    try:
        return [
            ip for ip in socket.gethostbyname_ex(socket.gethostname())[2]
            if not ip.startswith(("198.18.", "198.19.", "127.", "169.254."))
        ]
    except Exception:  # noqa: BLE001
        return []


def _get_physical_ip() -> str | None:
    global _PHYSICAL_IP_CACHE, _PHYSICAL_IP_CHECKED
    if _PHYSICAL_IP_CHECKED:
        return _PHYSICAL_IP_CACHE
    candidates = _candidate_local_ips()
    if len(candidates) == 1:
        _PHYSICAL_IP_CACHE = candidates[0]
        _PHYSICAL_IP_CHECKED = True
        return _PHYSICAL_IP_CACHE
    # 多网卡时过滤掉 WSL / VirtualBox / Docker 等无外网路由的虚拟网卡
    for ip in candidates:
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(1.2)
            s.bind((ip, 0))
            s.sendto(b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x03www\x06zhixue\x03com\x00\x00\x01\x00\x01", ("223.5.5.5", 53))
            s.recvfrom(512)
            _PHYSICAL_IP_CACHE = ip
            _PHYSICAL_IP_CHECKED = True
            return ip
        except OSError:
            continue
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
    _PHYSICAL_IP_CACHE = candidates[0] if candidates else None
    _PHYSICAL_IP_CHECKED = True
    return _PHYSICAL_IP_CACHE


def _is_fake_ip(ip: str) -> bool:
    return ip.startswith(("198.18.", "198.19."))


def _skip_dns_name(data: bytes, pos: int) -> int:
    while pos < len(data):
        length = data[pos]
        if length == 0:
            return pos + 1
        if (length & 0xC0) == 0xC0:
            return pos + 2
        pos += 1 + length
    return pos


def _query_public_dns(host: str, src_ip: str | None = None) -> str | None:
    """直接向国内公共 DNS 发 UDP A 记录查询，绕开本机 Fake-IP。"""
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in host.split(".") if p) + b"\x00"
    packet = struct.pack("!HHHHHH", 0x5A12, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)

    for dns_ip in ("223.5.5.5", "119.29.29.29", "114.114.114.114"):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            if src_ip:
                try:
                    sock.bind((src_ip, 0))
                except OSError:
                    pass
            sock.sendto(packet, (dns_ip, 53))
            data, _ = sock.recvfrom(1024)
            if len(data) < 12:
                continue
            ancount = struct.unpack("!H", data[6:8])[0]
            pos = 12 + len(qname) + 4
            for _ in range(ancount):
                if pos >= len(data):
                    break
                pos = _skip_dns_name(data, pos)
                if pos + 10 > len(data):
                    break
                rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", data[pos:pos + 10])
                pos += 10
                if rtype == 1 and rdlen == 4 and pos + 4 <= len(data):
                    ip = ".".join(map(str, data[pos:pos + 4]))
                    if not _is_fake_ip(ip):
                        return ip
                pos += rdlen
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return _FALLBACK_IPS.get(host)


def resolve_direct_ip(host: str) -> tuple[str | None, str | None]:
    """返回 `(target_ip, physical_src_ip)`。若命中 Fake-IP 则动态获取国内真实 IP。"""
    src_ip = _get_physical_ip()
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        ips = [info[4][0] for info in infos]
    except OSError:
        ips = []

    real_ips = [ip for ip in ips if not _is_fake_ip(ip)]
    if real_ips:
        # 即使系统 DNS 返回真 IP，如存在 TUN 仍可用 src_ip 直出；回环地址不绑定 src_ip
        return real_ips[0], (None if real_ips[0].startswith("127.") else src_ip)

    now = time.monotonic()
    with _DNS_LOCK:
        cached = _DNS_CACHE.get(host)
        if cached and cached[1] > now:
            return cached[0], src_ip

    resolved = _query_public_dns(host, src_ip=src_ip)
    if resolved:
        with _DNS_LOCK:
            _DNS_CACHE[host] = (resolved, now + _DNS_TTL)
        return resolved, src_ip

    return None, src_ip


def _create_direct_socket(host: str, port: int, timeout: float) -> socket.socket:
    target_ip, src_ip = resolve_direct_ip(host)
    dest_host = target_ip or host
    if src_ip:
        try:
            return socket.create_connection((dest_host, port), timeout=timeout, source_address=(src_ip, 0))
        except OSError:
            pass
    return socket.create_connection((dest_host, port), timeout=timeout)


class _DirectHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = _create_direct_socket(self.host, self.port, self.timeout or 30.0)


class _DirectHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int | None = None, timeout: float = 30.0, context=None) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context or ssl.create_default_context())

    def connect(self) -> None:
        raw_sock = _create_direct_socket(self.host, self.port, self.timeout or 30.0)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise


class _ConnectionPool:
    """按 `(scheme, host, port)` 复用 Keep-Alive 连接（线程隔离）。"""

    def __init__(self) -> None:
        self._local = threading.local()

    def _store(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        return conns

    def get(self, scheme: str, host: str, port: int, timeout: float = 30.0) -> http.client.HTTPConnection:
        key = (scheme, host, port)
        conns = self._store()
        conn = conns.get(key)
        if conn is not None:
            conn.timeout = timeout
            return conn
        if scheme == "https":
            conn = _DirectHTTPSConnection(host, port=port, timeout=timeout)
        else:
            conn = _DirectHTTPConnection(host, port=port, timeout=timeout)
        conns[key] = conn
        return conn

    def drop(self, scheme: str, host: str, port: int) -> None:
        conn = self._store().pop((scheme, host, port), None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


_POOL = _ConnectionPool()


def _request_raw(
    url: str,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    retries: int = 3,
    max_redirects: int = 3,
) -> tuple[int, dict[str, str], bytes]:
    current_url = url
    req_method = method
    req_body = body

    for _ in range(max_redirects + 1):
        parts = urlsplit(current_url)
        scheme = (parts.scheme or "https").lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"

        req_headers = {"User-Agent": _UA, "Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)

        last_exc: Exception | None = None
        for attempt in range(retries):
            conn = _POOL.get(scheme, host, port, timeout=timeout)
            try:
                conn.request(req_method, target, body=req_body, headers=req_headers)
                resp = conn.getresponse()
                data = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                if resp_headers.get("connection", "").lower() == "close" or resp.will_close:
                    _POOL.drop(scheme, host, port)
                if resp.status in (301, 302, 303, 307, 308) and "location" in resp_headers:
                    current_url = urljoin(current_url, resp_headers["location"])
                    if resp.status in (301, 302, 303) and req_method != "GET":
                        req_method = "GET"
                        req_body = None
                    break
                return resp.status, resp_headers, data
            except (
                http.client.HTTPException,
                ConnectionResetError,
                BrokenPipeError,
                TimeoutError,
                ssl.SSLError,
                OSError,
            ) as exc:
                _POOL.drop(scheme, host, port)
                last_exc = exc
                if attempt == retries - 1:
                    raise RuntimeError(f"连接 {host}{target} 失败：{exc}") from exc
                time.sleep(0.3 * (2 ** attempt))
        else:
            if last_exc:
                raise RuntimeError(f"连接 {host}{target} 失败：{last_exc}") from last_exc

    raise RuntimeError(f"重定向次数过多: {url}")


def config() -> dict:
    if not CONFIG.exists():
        return {}
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def paper_id() -> str:
    pid = (config().get("markingPaperId") or "").strip()
    if not pid:
        raise AuthExpired("还没有试卷信息，请先运行：zx.cmd login")
    return pid


def topic_default() -> str:
    cfg = config()
    if cfg.get("default_topic"):
        return cfg["default_topic"]
    topics = cfg.get("topics") or []
    return topics[0]["topic"] if topics else "12,-1"


def marking_origin() -> str:
    origin = config().get("marking_origin", HOST)
    if origin not in MARKING_HOSTS:
        raise ValueError("阅卷服务地址无效，请重新运行：zx.cmd login")
    return origin


def cookie_header(origin: str | None = None, path: str = "/marking/") -> str:
    global _COOKIE_CACHE
    if not STATE.exists():
        raise AuthExpired("找不到 data/state.json，请先运行：zx.cmd login")

    host = urlsplit(origin or marking_origin()).hostname or ""
    cache_key = (STATE.stat().st_mtime_ns, host, path)
    with _COOKIE_LOCK:
        if _COOKIE_CACHE and _COOKIE_CACHE[0] == cache_key:
            return _COOKIE_CACHE[1]

    data = json.loads(STATE.read_text(encoding="utf-8"))
    matching = []
    for cookie in data.get("cookies", []):
        domain = cookie.get("domain", "").lower()
        if not (domain == host or domain.startswith(".") and (host == domain[1:] or host.endswith(domain))):
            continue
        cookie_path = cookie.get("path") or "/"
        if path != cookie_path and not path.startswith(cookie_path.rstrip("/") + "/"):
            continue
        matching.append(cookie)

    cookie_map: dict[str, str] = {}
    for cookie in sorted(matching, key=lambda c: (len(c.get("path") or "/"), not c["domain"].startswith("."))):
        cookie_map[cookie["name"]] = cookie["value"]

    header = "; ".join(f"{k}={v}" for k, v in cookie_map.items())
    with _COOKIE_LOCK:
        _COOKIE_CACHE = (cache_key, header)
    return header


def post(path: str, form: dict) -> dict:
    origin = marking_origin()
    try:
        status, resp_headers, data = _request_raw(
            origin + path,
            method="POST",
            body=urlencode(form).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Cookie": cookie_header(origin, path),
                "Referer": "https://www.zhixue.com/",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=30.0,
            retries=3,
        )
    except RuntimeError as exc:
        raise RuntimeError(f"接口 {path} {exc}") from exc

    if resp_headers.get("sessionstatus", "").lower() == "timeout":
        raise AuthExpired("登录态已失效（sessionstatus=timeout）。请运行：zx.cmd login")
    if status in (401, 403):
        raise AuthExpired(f"接口 {path} 返回 HTTP {status}，请重新登录：zx.cmd login")
    if status >= 400:
        raise RuntimeError(f"接口 {path} 返回 HTTP {status}")

    raw = data.decode("utf-8", "replace")
    if not raw.strip():
        raise AuthExpired("登录态已失效（服务器返回空响应）。请运行：zx.cmd login")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise AuthExpired(
            "登录态已失效（返回的不是 JSON，多半是登录页）。请运行：zx.cmd login"
        ) from None

    if isinstance(parsed, dict):
        code = parsed.get("code")
        msg = str(parsed.get("msg") or parsed.get("message") or "")
        if code in (401, 403) or any(k in msg for k in ("未登录", "请先登录", "登录超时", "会话已失效")):
            raise AuthExpired(f"登录态已失效（{msg or code}）。请运行：zx.cmd login")
    return parsed


# ---------------------------------------------------------------- 大题 / 答卷


def set_topic(topic: str) -> dict:
    """切换大题，同时拿到该大题的官方标准答案（paperTopics）及队列概览。"""
    res = post(
        "/marking/marking/personal/scanrecorddetail/",
        {
            "markingPaperId": paper_id(),
            "isSpecify": "true",
            "topicNumStr": topic,
            "isArbitration": "false",
            "isContinueMarkButton": "false",
            "withOutPreLoad": "true",
        },
    )
    return res.get("data") or {}


def next_paper(topic: str) -> dict:
    """队列里的下一份未批卷（提交后才会推进）。"""
    res = post(
        "/marking/marking/personal/preLoadScanrecorddetail/",
        {
            "markingPaperId": paper_id(),
            "isSpecify": "true",
            "topicNumStr": topic,
            "isArbitration": "false",
            "entranceType": "0",
        },
    )
    return (res.get("data") or {}).get("nextTopicInfo") or {}


def back(topic: str, direction: int = -1) -> dict:
    """往回翻已批卷（回评池）。"""
    res = post(
        "/marking/marking/personal/markingBack/",
        {
            "markingPaperId": paper_id(),
            "direction": str(direction),
            "topicNumStr": topic,
            "isArbitration": "false",
            "markBackCount": "1",
        },
    )
    return (res.get("data") or {}).get("topicInfo") or {}


def commit(topic_scores: dict[str, int], item_id: str, keep: bool = False) -> dict:
    """提交分数。topic_scores 形如 {'12,-1': 13}。"""
    js_obj = "{" + ",".join(f"'{k}':{v}" for k, v in topic_scores.items()) + "}"
    return post(
        "/marking/marking/commitTopic/",
        {
            "markingPaperId": paper_id(),
            "id": json.dumps([item_id], separators=(",", ":")),
            "markingScores": js_obj,
            "isBack": "false",
            "keep": "true" if keep else "false",
            "superiority": "normal0",
            "markContent": "[]",
            "isArbitration": "false",
            "exceptionType": "0",
            "preScores": "",
        },
    )


def marking_message(topic: str) -> str:
    res = post(
        "/marking/marking/loadmarkingmessage",
        {
            "markingPaperId": paper_id(),
            "topicNumStr": topic,
            "remainCount": "1",
            "isFixOrTriple": "false",
        },
    )
    return res.get("message") or ""


def progress(topic: str, topic_sort: str) -> dict:
    res = post(
        "/marking/marking/personal/searchProgress/",
        {
            "markingPaperId": paper_id(),
            "topicSorts": f'["{topic_sort}"]',
            "topicNumStr": topic,
            "pageIndex": "0",
            "avgSort": f"{{'{topic}':'{topic_sort}'}}",
        },
    )
    row = (res.get("pageList") or [{}])[0]
    avg = (res.get("avgPageList") or [{}])[0]
    return {
        "done": row.get("completeCount"),
        "total": row.get("allCount"),
        "rate": row.get("comleteRate"),
        "my_avg": avg.get("avgScoreTeacher"),
        "school_avg": avg.get("avgScore"),
    }


def download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    status, resp_headers, data = _request_raw(url, method="GET", timeout=30.0, retries=3)
    if status >= 400:
        raise RuntimeError(f"下载答卷图返回 HTTP {status}: {url}")
    ctype = resp_headers.get("content-type", "").lower()
    if "html" in ctype or data.lstrip()[:20].lower().startswith((b"<!doctype", b"<html")):
        raise AuthExpired("下载答卷图返回 HTML 页面（可能登录已失效），请重新登录：zx.cmd login")
    if len(data) < 100:
        raise RuntimeError(f"下载答卷图内容异常（仅 {len(data)} 字节）: {url}")
    dest.write_bytes(data)
    return dest


def item_id_of(item: dict) -> str:
    raw = item.get("id") or item.get("itemId") or ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            return str(parsed[0])
        return str(parsed)
    except Exception:  # noqa: BLE001
        return str(raw)


_IMG_LATEX_RE = re.compile(r'<img\b[^>]*?data-latex=["\']([^"\']+)["\'][^>]*?/?>', re.IGNORECASE)
_BR_RE = re.compile(r'<(?:br\s*/?|/p|/div|/li)\b[^>]*>', re.IGNORECASE)
_TAG_RE = re.compile(r'<[^>]+>')


def clean_html_answer(raw_html: str) -> str:
    """把智学网富文本答案里的公式图转为 LaTeX 并清理 HTML 标签。"""
    text = (raw_html or "").strip()
    if not text:
        return ""
    text = _IMG_LATEX_RE.sub(lambda m: f" {unquote(m.group(1))} ", text)
    text = _BR_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def official_questions(data: dict) -> list[dict]:
    """把接口返回的 paperTopics 转成判分用的题目结构（优先用官方答案）。"""
    out: list[dict] = []
    for t in data.get("paperTopics") or []:
        title = str(t.get("dispTitle") or "").strip()
        try:
            num = int(title)
        except ValueError:
            continue
        ans = clean_html_answer(t.get("standardAnswer") or "")
        out.append(
            {
                "number": num,
                "max_score": int(float(t.get("standardScore") or 5)),
                "prompt": f"第{num}题（{t.get('subCategory') or ''}）",
                "standard_answer": ans,
                "scoring_points": [],
                "topic_key": f"{num},-1",
            }
        )
    return out


def existing_score(topic_info: dict, qnum: set[int]) -> float | None:
    for s in topic_info.get("markingScores") or []:
        if s.get("topicNum") in qnum and s.get("subTopicNum") == -1:
            return s.get("score")
    return None
