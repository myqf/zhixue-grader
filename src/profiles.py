"""Isolate local sessions, exam configurations, image files and logs by profile."""
from __future__ import annotations
import os
import re
from contextlib import contextmanager
from pathlib import Path
from . import paths

ACCOUNT = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\Z")
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def account_name(value: str) -> str:
    name = value.lower()
    if not ACCOUNT.fullmatch(name) or name in RESERVED:
        raise ValueError("账号别名须为 1–40 位英文字母、数字、下划线或连字符（不能是 Windows 保留名）")
    return name


def profile_paths(platform: str, account: str) -> dict[str, Path]:
    from .platforms import PLATFORMS
    if platform not in PLATFORMS:
        raise ValueError("未知平台")
    name = account_name(account)
    legacy = platform == "zhixue" and name == "default"
    data = paths.DATA if legacy else paths.DATA / "profiles" / platform / name
    logs = paths.LOGS if legacy else paths.LOGS / "profiles" / platform / name
    imgs = paths.IMGS if legacy else paths.IMGS / "profiles" / platform / name
    return {
        "DATA": data, "LOGS": logs, "IMGS": imgs,
        "STATE": data / "state.json", "CONFIG": data / "config.json",
        "EXAM": data / "exam.json", "LAST_URL": data / "last_url.txt",
        "SUBMIT_LOG": logs / "submit_log.csv", "OVER_LOG": logs / "over_submit_log.csv",
        "REVIEW_LOG": logs / "review_log.csv", "BATCH_LOG": logs / "batch_log.csv",
    }


@contextmanager
def profile_scope(platform: str, account: str, cli, api):
    """CLI is single-profile per process. Hold an exclusive local OS lock.

    The OS releases locks on process death; do not delete lock files because
    another process may already hold the same inode.
    """
    account = account_name(account)
    profile = profile_paths(platform, account)
    for key in ("DATA", "LOGS", "IMGS"):
        profile[key].mkdir(parents=True, exist_ok=True)
    with (profile["DATA"] / ".profile.lock").open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"\0"); lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("该账号正在运行另一项任务，请先结束后再重试") from exc
        original = []
        try:
            # Preserve the legacy default and existing library/tests' overrides.
            if (platform, account) != ("zhixue", "default"):
                for module in (cli, api):
                    for key, value in profile.items():
                        if hasattr(module, key):
                            original.append((module, key, getattr(module, key)))
                            setattr(module, key, value)
            api._COOKIE_CACHE = None
            yield profile
        finally:
            for module, key, value in reversed(original):
                setattr(module, key, value)
            # Never carry cookies across a profile boundary.
            api._COOKIE_CACHE = None
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
