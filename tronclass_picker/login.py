"""登录：用真实浏览器抓取 Cookie，或手动粘贴。

畅课的登录由学校统一身份认证完成（多数带多因子），脚本不模拟账密，
只复用浏览器里已经登录成功的会话。优先驱动系统已装的 Chrome / Edge，
避免额外下载 Playwright 自带的 Chromium。
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import time
from pathlib import Path

from .api import PROFILE_PATHS, account_of, profile_of
from .client import parse_cookie_input
from .config import DEFAULT_BASE_URL, Config

log = logging.getLogger("login")

OK, NO_AUTH, NO_CONFIG = 0, 2, 3
_browser_lock = threading.Lock()
_config_lock = threading.Lock()


class _NoBrowserError(Exception):
    """所有浏览器通道都启动失败。"""


def run(cfg: Config, config_path: Path, paste: bool = False, wait=None) -> int:
    """CLI 和网页都等浏览器完成实际登录。"""
    if paste:
        return _paste(cfg, config_path)
    with _browser_lock:
        return _browser(cfg, config_path, wait or wait_for_login)


def renew(cfg: Config, config_path: Path, expected_account: str) -> bool:
    """用助手已有的 Chrome 资料尝试正常续期，需要交互时交还给用户。"""
    if cfg.base_url != DEFAULT_BASE_URL or not (cfg.output_dir / ".browser").is_dir():
        return False
    if not _browser_lock.acquire(blocking=False):
        return False
    try:
        from playwright.sync_api import Error, sync_playwright
        with sync_playwright() as pw:
            context = _open_browser(pw, cfg, headless=True)
            try:
                profile = _browser_profile(context, cfg.base_url, timeout=3, poll=False)
                if not profile:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(
                        f"{cfg.base_url}/login?next=/user/index",
                        wait_until="domcontentloaded",
                        timeout=12000,
                    )
                    profile = _browser_profile(context, cfg.base_url, timeout=5)
                _, account = account_of(profile)
                if not account or (expected_account and expected_account != account):
                    return False
                cookie_str = _todo_cookie(context, cfg.base_url)
                return bool(cookie_str) and persist_cookie(
                    config_path, cookie_str, expected_cookie=cfg.auth.cookie
                )
            finally:
                context.close()
    except (ImportError, OSError, _NoBrowserError):
        log.warning("无法打开已有浏览器资料进行续期")
        return False
    except Error:
        log.warning("浏览器未能完成静默续期")
        return False
    finally:
        _browser_lock.release()


# --------------------------------------------------------------------------
# 浏览器
# --------------------------------------------------------------------------
def _browser(cfg: Config, config_path: Path, wait) -> int:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError:
        print("自动登录需要 Playwright（只装库，不用下浏览器）：")
        print("    pip install playwright")
        print()
        print("不想装也行，手动方式同样有效：")
        print(f"  1) 浏览器打开 {cfg.base_url}/user/index 并完成登录")
        print("  2) F12 → Network → 任选一个请求 → 复制请求头里的 Cookie 整行")
        print("  3) 执行  python -m tronclass_picker login --paste")
        print()
        return NO_CONFIG

    print(f"正在启动浏览器：{cfg.base_url}")
    with sync_playwright() as pw:
        try:
            context = _open_browser(pw, cfg)
        except _NoBrowserError as exc:
            print()
            print("没能启动浏览器。依次尝试了：")
            print(str(exc))
            print()
            print("任选一条路走：")
            print("  · 装一个 Chrome 或 Edge（本机已有就直接可用，不用下载浏览器内核）")
            print("  · 或者执行  playwright install chromium  下载 130MB 内核")
            print("  · 或者改用  python -m tronclass_picker login --paste")
            return NO_CONFIG

        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(60000)
            response = page.goto(f"{cfg.base_url}/user/index", wait_until="domcontentloaded")
            if response is not None and response.status in (404, 405):
                page.goto(cfg.base_url, wait_until="domcontentloaded")
            print("请在浏览器窗口完成学校统一身份认证。")
            if not wait(context, cfg.base_url):
                print("没有取得有效的畅课登录状态。")
                return NO_AUTH
            cookie_str = _todo_cookie(context, cfg.base_url)
        finally:
            context.close()

    if not cookie_str:
        print("没有捕获到任何 Cookie，可能是登录没有完成。")
        return NO_AUTH

    persist_cookie(config_path, cookie_str)
    print("已在本机保存畅课会话。")
    print("接着执行  python -m tronclass_picker check  验证会话。")
    return OK


def _todo_cookie(context, base_url: str) -> str:
    cookies = context.cookies(f"{base_url}/api/todos")
    return "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in cookies)


def _open_browser(pw, cfg: Config, *, headless: bool = False):
    """按 chrome → edge → Playwright 自带内核的顺序挑一个能用的。"""
    profile_dir = cfg.output_dir / ".browser"
    profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    errors: list[str] = []
    for channel in ("chrome", "msedge", None):
        label = channel or "Playwright 自带内核"
        kwargs: dict = {
            "headless": headless,
            "no_viewport": True,
        }
        if headless:
            kwargs["timeout"] = 12000
        else:
            kwargs["args"] = ["--start-maximized"]
        if channel:
            kwargs["channel"] = channel
        try:
            return pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)
        except Exception as exc:  # 缺内核、端口占用、权限等
            first_line = str(exc).splitlines()[0][:110]
            log.debug("浏览器通道 %s 启动失败：%s", label, exc)
            errors.append(f"  · {label}：{first_line}")
    raise _NoBrowserError("\n".join(errors))


def wait_for_login(context, base_url: str, timeout: int = 300) -> bool:
    """只在畅课自身的个人资料接口返回账号信息后确认登录。"""
    return bool(_browser_profile(context, base_url, timeout=timeout))


def _browser_profile(context, base_url: str, *, timeout: int, poll: bool = True) -> dict:
    deadline = time.monotonic() + timeout
    paths = list(PROFILE_PATHS)
    while context.pages and time.monotonic() < deadline:
        for path in paths[:]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {}
            try:
                response = context.request.get(
                    base_url + path,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    max_redirects=0,
                    timeout=max(1, min(5000, int(remaining * 1000))),
                )
                try:
                    if response.status in (404, 405):
                        paths.remove(path)
                    elif response.ok:
                        profile = profile_of(response.json())
                        if profile:
                            return profile
                finally:
                    response.dispose()
            except Exception:  # 认证跳转、窗口关闭或临时网络异常
                continue
        if not poll or not paths:
            break
        time.sleep(max(0.0, min(3, deadline - time.monotonic())))
    return {}


# --------------------------------------------------------------------------
# 手动粘贴
# --------------------------------------------------------------------------
def _paste(cfg: Config, config_path: Path) -> int:
    print("把浏览器请求头中的 Cookie 整行粘贴到下面，回车结束：")
    raw = sys.stdin.readline()
    cookie_str = parse_cookie_input(raw)
    if not cookie_str:
        print("输入为空，已取消。")
        return NO_AUTH

    persist_cookie(config_path, cookie_str)
    print(f"已写入 {config_path}")
    return OK


def persist_cookie(
    config_path: Path, cookie_str: str, *, expected_cookie: str | None = None
) -> bool:
    """只改 auth.cookie，其余配置原样保留。"""
    with _config_lock:
        return _write_cookie(config_path, cookie_str, expected_cookie)


def _write_cookie(config_path: Path, cookie_str: str, expected_cookie: str | None) -> bool:
    data: dict = {}
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("base_url", DEFAULT_BASE_URL)
    if not isinstance(data.get("auth"), dict):
        data["auth"] = {}
    old_cookie = data["auth"].get("cookie", "")
    if expected_cookie is not None and old_cookie != expected_cookie:
        return False
    if old_cookie == cookie_str:
        return True
    data["auth"]["cookie"] = cookie_str
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=config_path.parent, prefix=".login-", delete=False
    ) as temp:
        temp_path = Path(temp.name)
        try:
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.close()
            temp_path.replace(config_path)
        finally:
            temp_path.unlink(missing_ok=True)
    return True
