"""Platform registry and conservative, read-only browser session verification.

Platform names identify supported session-management targets, not online grading
implementations. Only Zhixue has an existing online grading adapter.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Platform:
    title: str
    domains: tuple[str, ...]
    online_grading: bool = False

    def allows(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            return (
                parts.scheme == "https" and not parts.username and not parts.password
                and parts.port in (None, 443)
                and any(host == d or host.endswith("." + d) for d in self.domains)
            )
        except ValueError:
            return False


PLATFORMS = {
    "zhixue": Platform("智学网", ("zhixue.com",), True),
    "qitian": Platform("七天网络", ("7net.cc", "qt7.net", "qt7.cn")),
    "haofenshu": Platform("好分数", ("haofenshu.com",)),
    "wuyue": Platform("五岳阅卷", ("wylkyj.com",)),
    "yuexiaoer": Platform("阅小二", ("haoyuejuan.com",)),
    "huahan": Platform("华翰云", ("yunyuejuan.net",)),
    "guangda": Platform("光大阅卷", ("iyxx.cn",)),
}


def require_url(platform: str, url: str) -> str:
    if not PLATFORMS[platform].allows(url):
        raise ValueError("请使用对应平台的 HTTPS 官方页面地址（不含账号密码）")
    return url


def _origin(url: str) -> tuple[str, str, int]:
    p = urlsplit(url)
    return p.scheme, p.hostname or "", p.port or 443


def page_status(platform: str, page, target: str, selector: str) -> str:
    """Conservative check, no cookies-as-proof and no credential inspection."""
    if not PLATFORMS[platform].allows(page.url):
        return "unknown"
    parts = urlsplit(page.url)
    route = f"{parts.path}/{parts.fragment}".lower()
    if re.search(r"(?:^|[/#])(?:login|signin|sign-in|passport)(?:$|[/?.#])", route):
        return "login_required"
    try:
        if any(x.is_visible() for x in page.locator("input[type=password]").all()):
            return "login_required"
        if _origin(page.url) != _origin(target):
            return "unknown"
        # A unique, visible protected-page marker must be selected by the operator.
        matches = page.locator(selector)
        if matches.count() == 1 and matches.first.is_visible():
            return "verified"
    except Exception:
        return "unknown"
    return "unknown"


def _write_json(path: Path, value: dict) -> None:
    tmp = path.with_suffix(".tmp")
    # State is a sensitive local bearer credential; never log or sync it.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def browse_session(platform: str, state: Path, config: Path, *, url: str = "",
                   selector: str = "", wait: int = 300, interactive: bool = False) -> str:
    """Manual login, or headless read-only recheck of a previously verified page.

    A generic protected-page selector is supplied by the operator: a login-only
    account marker or a unique teacher-workbench control, never generic body text.
    """
    if config.exists():
        saved = json.loads(config.read_text(encoding="utf-8"))
        url = url or saved.get("login_url", "")
        selector = selector or saved.get("success_selector", "")
    require_url(platform, url)
    if not selector.strip() or selector.strip().lower() in ("*", "body", "html", "div", "span", "a"):
        raise ValueError("需要 --success-selector：登录后才出现的唯一教师工作台元素")
    if not interactive and not state.exists():
        return "not_configured"
    if wait <= 0:
        raise ValueError("等待时间必须大于 0")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ValueError("请先运行 setup.ps1 安装 Playwright") from None
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not interactive)
            try:
                context = browser.new_context(**({"storage_state": str(state)} if state.exists() else {}))
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                if interactive:
                    print("请在浏览器中自行完成登录，并进入指定的教师页面。", flush=True)
                deadline = time.monotonic() + wait
                result = "unknown"
                while time.monotonic() < deadline:
                    result = page_status(platform, page, url, selector)
                    if result == "verified":
                        if interactive:
                            _write_json(state, context.storage_state())
                            _write_json(config, {"login_url": url, "success_selector": selector})
                        return result
                    if not interactive and result == "login_required":
                        return result
                    page.wait_for_timeout(500)
                return result
            finally:
                browser.close()
    except Exception:
        # No URL, token, cookie or DOM content in logs.
        return "unknown"
