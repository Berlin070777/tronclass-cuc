"""本地服务：一个页面 + 六个接口，默认在 127.0.0.1:8765 上。

网页只读 /api/state 这一份快照，动作靠 POST 触发，后台线程干活。

给外部程序留了一个口子：GET /api/todos，每次都现拉平台接口（约 1 秒），
不依赖扫描是否跑过，也不用等那套几十个请求的流程。
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

from . import download, login
from .api import Api, account_of
from .client import AuthExpired, HttpClient, TronClassError
from .collect import Store, scan
from .config import Config, dump_default, load
from .reminders import ReminderHistory, notify, supported as notifications_supported

log = logging.getLogger("server")

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "WARNING": 30, "ERROR": 40}

# 页面数据超过这个时长，下一次有人打开页面（轮询 /api/state）就补一次扫描。
# 事件驱动：没人看页面就不会发生，不占常驻资源。
_AUTOSCAN_MAX_AGE = 6 * 3600
_SESSION_RENEW_COOLDOWN = 30 * 60

# 最近一次 HTTP 请求的时间，给「空闲自动退出」用（后台同步自己发的请求不算）
_LAST_REQUEST = [time.monotonic()]

INDEX = Path(__file__).parent / "web" / "index.html"


class State:
    """全部可变状态集中在这里，读写都过锁。"""

    def __init__(self, cfg: Config, config_path: Path, *, auto_scan: bool = True) -> None:
        self.cfg = cfg
        self.config_path = config_path
        self.auto_scan = auto_scan
        self.lock = threading.Lock()

        # 建连接和拉待办各自一条锁：外部接口会并发打进来，
        # 不能两个线程同时去登录态里摸 HttpClient。
        self._connect_lock = threading.RLock()
        self._todos_lock = threading.Lock()
        self._todos_cache: list[dict] = []
        self._todos_at = 0.0
        self._todo_refresh = threading.Event()
        self._next_session_renewal = 0.0
        self._auth_alert_sent = False

        # 公告正文按 id 缓存：公告基本不变，命中就不再一条条向平台要
        self._notice_bodies: dict[str, str] = {}

        # 待办详情按 activity id 缓存，有界
        self._todo_details: dict[str, dict] = {}

        # 最近一次扫描的记账时间（含失败），自动重扫看它
        self._last_scan_ts = 0.0

        # 快照序列化缓存：页面轮询 /api/state 很勤，状态没变（rev 不动）就复用上次的字节
        self._rev = 0
        self._snapshot_cache: tuple[int, bytes] | None = None

        # 日志缓冲：最多保留 500 条，旧的丢掉
        self._logs: list[dict] = []
        self._log_lock = threading.Lock()
        self._max_logs = 500

        self.http: HttpClient | None = None
        self.api: Api | None = None
        self.store = Store(cfg.state_file)

        self.user = ""
        self.account_id = ""
        self.courses: list[dict] = []
        self.files: list[dict] = []
        self.todos: list[dict] = []
        self.todos_synced = ""
        self.todo_error = ""
        self.notices: list[dict] = []
        self.scope = "current"

        self.busy = False
        # 结构化状态：idle / scanning / downloading / logging_in / done / auth_expired / error。
        # 前端只拿它判断样式，status 文案随便改都不会弄坏界面状态。
        self.phase = "idle"
        self.status = "准备中…"
        self.done = 0
        self.total = 0
        self.current = ""
        self.synced = ""

    # ---- 日志 --------------------------------------------------------

    def add_log(self, level: str, message: str) -> None:
        """往环形缓冲里塞一条日志。"""
        ts = datetime.now().strftime("%H:%M:%S")
        entry = {
            "ts": ts,
            "level": _LEVELS.get(level.upper(), 20),
            "name": level.upper(),
            "message": message,
            "text": f"{ts} {message}",
        }
        with self._log_lock:
            self._logs.append(entry)
            if len(self._logs) > self._max_logs:
                self._logs = self._logs[-self._max_logs :]
        with self.lock:
            self._bump()

    def get_logs(self) -> list[dict]:
        with self._log_lock:
            return list(self._logs)

    def clear_logs(self) -> None:
        with self._log_lock:
            self._logs.clear()
        with self.lock:
            self._bump()

    # ---- 快照 --------------------------------------------------------
    def snapshot(self) -> dict:
        with self.lock:
            return self._build_snapshot()

    def snapshot_bytes(self) -> bytes:
        """/api/state 走这份：状态没动（rev 不变）就复用上次的序列化结果，
        空闲轮询从「每拍全量序列化」降为一次字节复用。"""
        with self.lock:
            if self._snapshot_cache is not None and self._snapshot_cache[0] == self._rev:
                return self._snapshot_cache[1]
            data = json.dumps(self._build_snapshot(), ensure_ascii=False).encode("utf-8")
            self._snapshot_cache = (self._rev, data)
            return data

    def _build_snapshot(self) -> dict:
        return {
            "user": self.user,
            "courses": len(self.courses),
            "courseCount": len(self.courses),
            "files": list(self.files),
            "todos": list(self.todos),
            "todosSynced": self.todos_synced,
            "todoError": self.todo_error,
            "notices": list(self.notices),
            "busy": self.busy,
            "phase": self.phase,
            "status": self.status,
            "progress": {"done": self.done, "total": self.total},
            "current": self.current,
            "synced": self.synced,
            "scope": self.scope,
            "downloaded": [f["key"] for f in self.files if f.get("done")],
            "logs": self.get_logs(),
        }

    def _bump(self) -> None:
        """状态变了，快照缓存作废。"""
        self._rev += 1
        self._snapshot_cache = None

    def set(self, **kw) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            self._bump()

    # ---- 连接 --------------------------------------------------------
    def connect(self) -> None:
        """建 HttpClient 并验证会话；已有连接就直接复用。"""
        with self._connect_lock:
            if self.api is not None:
                return
            http = HttpClient(self.cfg)
            if not http.cookie_count:
                raise AuthExpired("尚未登录畅课")
            api = Api(http)
            profile = api.profile()
            if not profile:
                raise AuthExpired("会话无效")
            name, account = account_of(profile)
            with self.lock:
                self.http = http
                self.api = api
                self.user = name
                self.account_id = account

    def reload(self) -> None:
        """重读 config.json 并丢掉旧连接。

        登录只把新 Cookie 写进文件，内存里那份是旧的；外部接口掉登录后
        重新读一次，就能接上刚登录的会话。
        """
        try:
            cfg = load(self.config_path)
        except Exception as exc:
            log.warning("重读配置失败：%s", exc)
            return
        with self._connect_lock:
            self.cfg = cfg
            self.http = None
            self.api = None

    # ---- 待办接口 ----------------------------------------------------
    def live_todos(self, ttl: float = 3.0) -> list[dict]:
        """给外部程序用：现拉待办，不走整轮扫描。

        ttl 秒内重复调用直接给上次结果，防止小助手高频轮询把账号刷进风控。
        """
        with self._todos_lock:
            if self._todos_at and time.monotonic() - self._todos_at < ttl:
                return list(self._todos_cache)
            try:
                try:
                    todos = self._fetch_todos()
                except AuthExpired:
                    todos = self._recover_todos()
            except AuthExpired:
                with self.lock:
                    self.todo_error = (
                        "登录已失效，请点右上角重新登录"
                        if self.todos_synced or self.cfg.auth.cookie or self.cfg.auth.cookie_file
                        else "请点右上角登录，完成学校统一认证"
                    )
                    if not self.busy:
                        self.phase, self.status = "auth_expired", "需要登录"
                    self._bump()
                raise
            except TronClassError:
                self.set(todo_error="暂时无法同步作业，请稍后刷新")
                raise
            self._todos_cache, self._todos_at = list(todos), time.monotonic()
            with self.lock:
                self.todos = todos
                self.todos_synced = datetime.now().strftime("%H:%M")
                self.todo_error = ""
                self._auth_alert_sent = False
                if not self.busy and self.phase in ("idle", "auth_expired"):
                    self.phase, self.status = "done", "作业待办已同步"
                self._bump()
            return todos

    def poll_todos(self, stop: threading.Event) -> None:
        history = (
            ReminderHistory(self.cfg.output_dir / ".reminders.json")
            if notifications_supported() else None
        )
        while not stop.is_set():
            self._todo_refresh.clear()
            try:
                todos = self.live_todos()
                settings = self.cfg.reminders
                if history is not None and settings.enabled and not stop.is_set():
                    account = f"{self.cfg.base_url}|{self.account_id}"
                    history.check(todos, account, settings.hours)
            except AuthExpired:
                if history is not None and self.cfg.reminders.enabled and not stop.is_set():
                    self._alert_expired_session()
            except TronClassError as exc:
                log.warning("待办后台同步失败：%s", exc)
            except Exception:
                log.exception("待办后台同步异常")
            self._todo_refresh.wait(self.cfg.reminders.poll_minutes * 60)

    def _recover_todos(self) -> list[dict]:
        """兼容在终端更新会话，登录仍失效时再复用现有浏览器资料。"""
        self.reload()
        try:
            return self._fetch_todos()
        except AuthExpired:
            now = time.monotonic()
            with self.lock:
                if self.phase == "logging_in" or now < self._next_session_renewal:
                    raise
                self._next_session_renewal = now + _SESSION_RENEW_COOLDOWN
                account = self.account_id
            if not login.renew(self.cfg, self.config_path, account):
                raise
        self.reload()
        todos = self._fetch_todos()
        self.add_log("INFO", "已用已有浏览器会话恢复作业同步")
        return todos

    def _alert_expired_session(self) -> None:
        with self.lock:
            if (
                self._auth_alert_sent or self.phase == "logging_in" or not self.todo_error
                or not (self.todos_synced or self.cfg.auth.cookie or self.cfg.auth.cookie_file)
            ):
                return
        try:
            notify("打开畅课助手并点击「登录中传」，恢复作业截止提醒。", "登录已失效")
        except (OSError, subprocess.SubprocessError):
            log.warning("无法发送登录失效通知")
            return
        with self.lock:
            if self.todo_error:
                self._auth_alert_sent = True

    def _fetch_todos(self) -> list[dict]:
        http = None
        try:
            with self._connect_lock:
                self.connect()
                api, http = self.api, self.http
                assert api is not None and http is not None
            todos = api.todos(strict=True)
            self._save_rotated_cookie(http)
            self.add_log("INFO", f"获取到 {len(todos)} 条待办")
            return todos
        except AuthExpired:
            with self._connect_lock:
                if self.http is http:
                    self.http = None
                    self.api = None
            raise

    def _save_rotated_cookie(self, http: HttpClient) -> None:
        with self._connect_lock:
            old = self.cfg.auth.cookie
            if self.http is not http or not old:
                return
            new = http.todo_cookie_header()
            if not new or new == old:
                return
            try:
                if login.persist_cookie(self.config_path, new, expected_cookie=old):
                    self.cfg.auth.cookie = new
            except OSError:
                log.warning("无法保存续期后的畅课会话")

    # ---- 自动重扫 ----------------------------------------------------
    def maybe_autoscan(self) -> None:
        """有人在看页面（轮询 /api/state）且数据过旧才补扫；没有定时器。"""
        if self.busy or self._last_scan_ts == 0.0:
            return
        if time.monotonic() - self._last_scan_ts < _AUTOSCAN_MAX_AGE:
            return
        self.start_scan()

    # ---- 待办详情 / 对账 ----------------------------------------------
    def todo_detail(self, todo_id: str) -> dict:
        """待办展开的详情（作业说明、附件），按 id 缓存、有界。"""
        cached = self._todo_details.get(todo_id)
        if cached is not None:
            return cached
        with self._connect_lock:
            if self.api is None:
                self.connect()
            api = self.api
            assert api is not None
        try:
            detail = api.activity_detail(todo_id)
        except AuthExpired:
            with self._connect_lock:
                self.http = None
                self.api = None
            raise
        if detail.get("body"):
            detail["body"] = _plain(detail["body"])[:4000]
        detail = {
            "id": todo_id,
            "title": detail.get("title") or "",
            "body": detail.get("body") or "",
            "end": detail.get("end") or "",
            "attachments": detail.get("attachments") or [],
        }
        if len(self._todo_details) > 200:
            for k in list(self._todo_details)[:100]:
                self._todo_details.pop(k, None)
        self._todo_details[todo_id] = detail
        return detail

    def audit(self) -> dict:
        """对账：磁盘上的文件 vs 下载记账。只读本地盘，按需跑，零常驻。"""
        root = self.cfg.documents_dir
        tracked: set[str] = set()
        for rec in self.store.done.values():
            p = rec.get("path")
            if p:
                tracked.add(str(Path(p).resolve()).lower())
        orphans: list[dict] = []
        disk_count = 0
        disk_bytes = 0
        if root.is_dir():
            for f in root.rglob("*"):
                if not f.is_file():
                    continue
                st = f.stat()
                disk_count += 1
                disk_bytes += st.st_size
                if str(f.resolve()).lower() not in tracked:
                    orphans.append({
                        "course": f.parent.name,
                        "name": f.name,
                        "size": st.st_size,
                    })
        missing = [
            {"key": key, "path": rec.get("path") or ""}
            for key, rec in self.store.done.items()
            if rec.get("path") and not Path(rec["path"]).is_file()
        ]
        orphans.sort(key=lambda o: (o["course"], o["name"]))
        return {
            "ok": True,
            "checked_at": datetime.now().strftime("%H:%M:%S"),
            "root": str(root),
            "disk_files": disk_count,
            "disk_mb": round(disk_bytes / 1048576, 1),
            "tracked": len(self.store.done),
            "orphans": orphans,
            "orphan_mb": round(sum(o["size"] for o in orphans) / 1048576, 1),
            "missing": missing,
        }

    def _fill_notice_bodies(self, api: Api, notices: list[dict]) -> None:
        """给公告补正文。记过的直接用缓存，不再一条条向平台要（限速下 0.5s/条）。"""
        for n in notices:
            body = self._notice_bodies.get(n["id"])
            if body is None:
                body = _plain(api.notice_body(n))[:400]
                self._notice_bodies[n["id"]] = body
            n["body"] = body
        if len(self._notice_bodies) > 500:
            # 兜底：按插入序丢掉最老的一半，缓存别随年月无界涨
            for k in list(self._notice_bodies)[:250]:
                self._notice_bodies.pop(k, None)

    # ---- 动作 --------------------------------------------------------
    def start_scan(self, scope: str | None = None) -> None:
        if self.busy:
            return
        if scope in ("current", "all"):
            self.scope = scope
        self.set(busy=True, phase="scanning", status="正在读取课程…", done=0, total=0, current="")
        threading.Thread(target=self._scan, daemon=True).start()

    def _scan(self) -> None:
        try:
            self.add_log("INFO", "开始扫描课程")
            if self.api is None:
                self.connect()
            api = self.api
            assert api is not None

            try:
                self.live_todos()
            except TronClassError:
                pass  # 课件扫描与待办同步分别报告结果。
            courses = api.courses()
            self.set(courses=courses, status=f"正在扫描 {len(courses)} 门课…")
            self.add_log("INFO", f"获取到 {len(courses)} 门课程")

            def tick(i: int, n: int, name: str) -> None:
                self.set(done=i, total=n, current=name, status=f"正在扫描：{name}")
                self.add_log("INFO", f"正在扫描：{name}")

            scan_courses = scope_courses(courses, self.scope)
            _, files = scan(api, self.store, scan_courses, progress=tick)
            self.add_log("INFO", f"扫描到 {len(files)} 个文件")
            self.set(status="正在读取公告…", done=0, total=0, current="")

            notices = api.notices(scan_courses)
            self._fill_notice_bodies(api, notices)

            self.store.mark_known([f["key"] for f in files])
            self.store.save()

            self.set(
                files=files,
                notices=notices,
                busy=False,
                phase="done",
                status="扫描完成",
                current="",
                synced=datetime.now().strftime("%H:%M 同步"),
            )
            self.add_log("INFO", f"扫描完成：{len(files)} 文件 / {len(notices)} 公告")
            log.info("扫描完成：%d 文件 / %d 公告", len(files), len(notices))
        except AuthExpired:
            self.set(busy=False, phase="auth_expired", status="登录已失效，点右上角登录", current="")
            self.add_log("ERROR", "登录已失效，点右上角登录")
        except Exception as exc:
            log.exception("扫描失败")
            self.set(busy=False, phase="error", status=f"扫描失败：{exc}", current="")
            self.add_log("ERROR", f"扫描失败：{exc}")
        finally:
            # 无论成败都记账：失败也算「试过了」，别让自动重扫连环触发
            self._last_scan_ts = time.monotonic()

    def start_notices(self) -> None:
        if self.busy:
            return
        self.set(busy=True, phase="scanning", status="正在读取公告…", done=0, total=0, current="")
        threading.Thread(target=self._notices, daemon=True).start()

    def _notices(self) -> None:
        try:
            if self.api is None:
                self.connect()
            api = self.api
            assert api is not None
            courses = self.courses or api.courses()
            targets = scope_courses(courses, self.scope)
            notices = api.notices(targets)
            self._fill_notice_bodies(api, notices)
            self.set(notices=notices, busy=False, phase="done", status=f"公告已更新（{len(notices)} 条）")
            self.add_log("INFO", f"公告已更新：{len(notices)} 条")
        except AuthExpired:
            self.set(busy=False, phase="auth_expired", status="登录已失效，点右上角登录")
            self.add_log("ERROR", "登录已失效，点右上角登录")
        except Exception as exc:
            log.exception("公告读取失败")
            self.set(busy=False, phase="error", status=f"公告读取失败：{exc}")
            self.add_log("ERROR", f"公告读取失败：{exc}")

    def start_download(self, keys: list[str]) -> None:
        if self.busy:
            return
        selected = set(keys)
        with self.lock:
            picked = [f for f in self.files if f["key"] in selected and not f.get("restricted")]
        if not picked:
            self.add_log("INFO", "没有需要下载的文件")
            return
        self.set(busy=True, phase="downloading", status="准备下载…", done=0, total=len(picked), current="")
        threading.Thread(target=self._download, args=(picked,), daemon=True).start()
        self.add_log("INFO", f"准备下载 {len(picked)} 个文件")

    def _download(self, picked: list[dict]) -> None:
        try:
            if self.api is None:
                self.connect()
            api = self.api
            http = self.http
            assert api is not None and http is not None

            def log_callback(level: str, message: str) -> None:
                self.add_log(level, message)

            result = download.run(
                api,
                http,
                self.cfg.documents_dir,
                picked,
                self.store,
                concurrency=self.cfg.documents.concurrency,
                max_mb=self.cfg.documents.max_size_mb,
                progress=lambda i, n, name: self.set(done=i, total=n, current=name),
                log=log_callback,
            )
            tail = (
                f"完成 {result['downloaded']}，跳过 {result['skipped']}，"
                f"失败 {len(result['failed'])}（{result['bytes'] / 1048576:.1f} MB）"
            )
            if result["failed"]:
                tail += "　首个失败：" + result["failed"][0][1][:60]

            bad = set(result.get("failed_keys") or [])
            done_keys = {f["key"] for f in picked} - bad
            with self.lock:
                for f in self.files:
                    if f["key"] in done_keys:
                        f["done"] = True
            self.set(busy=False, phase="done", status=tail, current="", done=len(picked), total=len(picked))
            self.add_log("INFO", f"下载完成：{tail}")
        except AuthExpired:
            self.set(busy=False, phase="auth_expired", status="登录已失效，点右上角登录", current="")
            self.add_log("ERROR", "登录已失效，点右上角登录")
        except Exception as exc:
            log.exception("下载失败")
            self.set(busy=False, phase="error", status=f"下载失败：{exc}", current="")
            self.add_log("ERROR", f"下载失败：{exc}")

    def start_login(self) -> None:
        with self.lock:
            if self.busy:
                return
            self.busy, self.phase = True, "logging_in"
            self.status = "正在打开浏览器，请完成统一认证…"
            self.done, self.total, self.current = 0, 0, ""
            self._bump()
        threading.Thread(target=self._login, daemon=True).start()
        self.add_log("INFO", "已打开浏览器，请完成统一认证…")

    def _login(self) -> None:
        try:
            self.add_log("INFO", "开始登录")
            code = login.run(self.cfg, self.config_path)
        except Exception as exc:
            log.exception("登录失败")
            self.set(busy=False, phase="error", status=f"登录失败：{exc}")
            self.add_log("ERROR", f"登录失败：{exc}")
            return
        if code != 0:
            message = (
                "浏览器登录组件不可用，请从 macOS 启动脚本打开"
                if code == login.NO_CONFIG else "登录没有完成，可以再试一次"
            )
            self.set(busy=False, phase="idle", status=message, todo_error=message)
            self.add_log("WARN", message)
            return
        with self._todos_lock:
            self.reload()
            self._todos_at = 0.0
            self._next_session_renewal = 0.0
            self._todos_cache.clear()
            self._todo_details.clear()
            self.set(
                busy=False, phase="idle", status="登录成功，正在同步作业…",
                user="", account_id="", todos=[], todos_synced="", todo_error="",
                files=[], courses=[], notices=[],
            )
        self._todo_refresh.set()
        if self.auto_scan:
            self.start_scan()


def scope_courses(courses: list[dict], scope: str | None) -> list[dict]:
    """按 scope 过滤课程：all 返回全部，current 只取最近学期，None 默认 current。"""
    if scope == "all":
        return courses
    return _current_term(courses)


_YEAR_RE = re.compile(r"(20\d{2})")
_TERM_RE = re.compile(r"(\d+)\s*学期")


def _sem_key(name: str) -> tuple:
    """学期排序键：解析出 (年份, 第几学期, 原串)，解析不出退回原串比较。"""
    ym = _YEAR_RE.search(name)
    tm = _TERM_RE.search(name)
    year = int(ym.group(1)) if ym else 0
    term = int(tm.group(1)) if tm else 0
    return (year, term, name)


def _current_term(courses: list[dict]) -> list[dict]:
    """只取最近一个学期的课。公告按课程请求，扫历史课纯属白跑。

    按 (年份, 学期号) 排而不是直接比字符串：real_name 和 code 拼出来的
    格式混在一起时，「2025-2026 第2学期」会被「…学年 第1学期」比下去。
    """
    names = [c["semester"] for c in courses if c.get("semester")]
    if not names:
        return courses
    latest = max(names, key=_sem_key)
    return [c for c in courses if c.get("semester") == latest] or courses


def _plain(html: str) -> str:
    """粗洗公告正文：去标签、压空行，够看清内容就行。"""
    if not html:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?s)<br\s*/?>|</p>|</div>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = (
        text.replace("&nbsp;", " ").replace("&amp;", "&")
        .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    )
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]{2,}", " ", text)).strip()


def decorate(todos: list[dict], now: datetime | None = None) -> list[dict]:
    """给外部调用方补上剩余小时数和过期标记，省得对面自己算时间。"""
    now = now or datetime.now()
    out = []
    for item in todos:
        row = dict(item)
        when = None
        if item.get("due_ts"):
            try:
                when = datetime.strptime(item["due_ts"], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                when = None
        if when is None:
            row["hours_left"] = None
            row["overdue"] = False
        else:
            row["hours_left"] = round((when - now).total_seconds() / 3600, 1)
            row["overdue"] = when < now
        out.append(row)
    return out


class Handler(BaseHTTPRequestHandler):
    state: State

    def log_message(self, *args) -> None:
        pass

    def _cors_ok(self) -> bool:
        """浏览器跨域才带 Origin：curl / 外部程序不带，WebView 的 file:// 页面是 null。

        只放行本机来源。JSON POST 必走预检，拿不到 ACAO 头浏览器直接拦——
        别的网页就读不到待办、也触发不了下载了。
        """
        origin = self.headers.get("Origin")
        if origin in (None, "null"):
            return True
        return (urlsplit(origin).hostname or "") in ("127.0.0.1", "localhost")

    def _send(self, body: bytes, ctype: str, code: int = 200, extra_cache: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if extra_cache:
            # 有的 WebView 无视 no-store，静态文件把防缓存头拉满
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        else:
            self.send_header("Cache-Control", "no-store")
        # 外部程序多半跑在浏览器/WebView 里，跨域这几行要给，但只给本机来源
        if self._cors_ok():
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict, code: int = 200) -> None:
        self._send(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            code,
        )

    def do_OPTIONS(self) -> None:
        _LAST_REQUEST[0] = time.monotonic()
        self._send(b"", "text/plain; charset=utf-8", 204)

    def do_GET(self) -> None:
        _LAST_REQUEST[0] = time.monotonic()
        path = urlsplit(self.path).path

        # 静态资源
        if path.startswith("/static/"):
            root = (Path(__file__).resolve().parent / "static").resolve()
            target = (root / path[len("/static/"):]).resolve()
            if not target.is_relative_to(root):
                self._send(b"forbidden", "text/plain; charset=utf-8", 403)
                return
            if target.is_file():
                self._send(target.read_bytes(), self._mime_type(target), 200,
                           extra_cache=True)
                return
            self._send(f"静态文件缺失：{path}".encode(), "text/plain; charset=utf-8", 404)
            return

        if path in ("/", "/index.html"):
            try:
                html = INDEX.read_text(encoding="utf-8")
            except OSError as exc:
                self._send(f"页面缺失：{exc}".encode(), "text/plain; charset=utf-8", 500)
                return
            self._send(html.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            self.state.maybe_autoscan()
            self._send(self.state.snapshot_bytes(), "application/json; charset=utf-8")
        elif path == "/api/todos":
            self._todos()
        elif path.startswith("/api/todos/") and len(path) > len("/api/todos/"):
            self._todo_detail(path[len("/api/todos/"):].strip("/"))
        elif path == "/api/audit":
            self._json(self.state.audit())
        elif path == "/api/logs":
            self._logs()
        elif path in ("/api/health", "/health"):
            self._json({"ok": True, "service": "tronclass-picker", "todos": "/api/todos"})
        else:
            self._json({"error": "not found"}, 404)

    def _mime_type(self, path: Path) -> str:
        suffix = path.suffix.lower()
        if suffix in (".html", ".htm"):
            return "text/html; charset=utf-8"
        if suffix in (".css"):
            return "text/css; charset=utf-8"
        if suffix in (".js"):
            return "application/javascript; charset=utf-8"
        if suffix in (".json"):
            return "application/json; charset=utf-8"
        return "application/octet-stream"

    def _logs(self) -> None:
        self._json({"ok": True, "logs": self.state.get_logs()}, 200)

    def _todo_detail(self, todo_id: str) -> None:
        try:
            detail = self.state.todo_detail(todo_id)
        except AuthExpired as exc:
            self._json({"ok": False, "error": "auth_expired", "message": str(exc)}, 401)
            return
        except TronClassError as exc:
            self._json({"ok": False, "error": "upstream", "message": str(exc)}, 502)
            return
        except Exception as exc:
            log.exception("待办详情异常")
            self._json({"ok": False, "error": "internal", "message": str(exc)}, 500)
            return
        self._json({"ok": True, "detail": detail})

    def _todos(self) -> None:
        """外部程序要的就是这一个：现拉一次，返回最新待办。"""
        try:
            todos = self.state.live_todos()
        except AuthExpired as exc:
            self._json(
                {
                    "ok": False,
                    "error": "auth_expired",
                    "message": f"{exc}；打开网页点右上角登录",
                },
                401,
            )
            return
        except TronClassError as exc:
            self._json({"ok": False, "error": "upstream", "message": str(exc)}, 502)
            return
        except Exception as exc:  # 兜底，别让外部调用方等到超时
            log.exception("待办接口异常")
            self._json({"ok": False, "error": "internal", "message": str(exc)}, 500)
            return
        items = decorate(todos)
        self._json({
            "ok": True,
            "count": len(items),
            "fetched_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "todos": items,
        })

    def do_POST(self) -> None:
        _LAST_REQUEST[0] = time.monotonic()
        path = urlsplit(self.path).path
        if not self._cors_ok() or self.headers.get_content_type() != "application/json":
            self._json({"error": "请从本地页面发出 JSON 请求"}, 403)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "bad json"}, 400)
            return

        if path == "/api/scan":
            self.state.start_scan()
            self._json({"ok": True})
        elif path == "/api/reload":
            scope = payload.get("scope")
            self.state.start_scan(scope if scope in ("current", "all") else None)
            self._json({"ok": True})
        elif path == "/api/notices":
            self.state.start_notices()
            self._json({"ok": True})
        elif path == "/api/login":
            self.state.start_login()
            self._json({"ok": True})
        elif path == "/api/download":
            keys = payload.get("keys") or []
            if not isinstance(keys, list):
                self._json({"error": "keys 必须是数组"}, 400)
                return
            self.state.start_download([str(k) for k in keys])
            self._json({"ok": True})
        elif path == "/api/logs/clear":
            self.state.clear_logs()
            self._json({"ok": True})
        else:
            self._json({"error": "not found"}, 404)


def _already_running(host: str, port: int) -> bool:
    """端口上已经有本工具在跑就别起第二个。

    否则第二个实例会漂到随机端口，外部程序按 8765 找过来就断了。
    显式绕过系统代理——这台机器挂着 Clash，走代理会把本机请求送出去。
    """
    if not port:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/health", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return False
    return isinstance(data, dict) and data.get("service") == "tronclass-picker"


def _idle_watchdog(
    server: ThreadingHTTPServer,
    state: State,
    idle_minutes: float,
    stop: threading.Event,
) -> None:
    """长时间没人请求就自己退出，不把后台进程一直挂着。

    有页面开着（浏览器轮询 /api/state）或正在扫描/登录时算“在用”，不退出。
    """
    limit = idle_minutes * 60
    interval = max(0.5, min(30.0, limit / 4))
    while not stop.wait(interval):
        idle = time.monotonic() - _LAST_REQUEST[0]
        if idle < limit or state.busy:
            continue
        span = f"{idle / 60:.0f} 分钟" if idle >= 60 else f"{idle:.0f} 秒"
        log.info("空闲 %s，助手自动退出", span)
        print(f"\n  空闲 {span}没有请求，助手自动退出（下次查询会自动重新启动）")
        server.shutdown()
        return


def serve(
    config_path: str | Path | None = None,
    *,
    open_browser: bool = True,
    port: int | None = None,
    auto_scan: bool = True,
    log_path: str | Path | None = None,
    idle_exit_minutes: float | None = None,
) -> int:
    if log_path:
        target = Path(log_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        # 常驻服务的日志要封顶：2MB 滚一个备份，最多留两个，别让 service.log 无限涨
        handler = RotatingFileHandler(
            target, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        logging.basicConfig(level=logging.INFO, handlers=[handler])

    p = Path(config_path or "config.json")
    if not p.exists():
        dump_default(p)
        print(f"已生成配置模板：{p}")

    cfg = load(p)
    state = State(cfg, p, auto_scan=auto_scan)
    Handler.state = state

    host = cfg.server.host or "127.0.0.1"
    want = int(port or cfg.server.port or 0)
    if _already_running(host, want):
        print(f"  {host}:{want} 上已经有一个在跑了，不再重复启动")
        print(f"  页面      http://{host}:{want}/")
        print(f"  待办接口  http://{host}:{want}/api/todos")
        if open_browser:
            webbrowser.open(f"http://{host}:{want}/")
        return 0
    try:
        server = ThreadingHTTPServer((host, want), Handler)
    except OSError as exc:
        # 固定端口被占了不能让外部程序找不到，先明确喊一声再退到随机端口
        print(f"  端口 {want} 起不来（{exc}），改用随机端口")
        server = ThreadingHTTPServer((host, 0), Handler)

    bound = server.server_address[1]
    url = f"http://{host}:{bound}/"
    log.info("服务已启动 %s", url)

    print()
    print("  中传畅课助手已启动")
    print(f"  页面      {url}")
    print(f"  待办接口  {url}api/todos")
    print("  关掉这个窗口就停止")
    print()

    stop = threading.Event()
    threading.Thread(target=state.poll_todos, args=(stop,), daemon=True).start()
    if auto_scan:
        threading.Timer(0.5, state.start_scan).start()
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    if idle_exit_minutes and idle_exit_minutes > 0:
        _LAST_REQUEST[0] = time.monotonic()
        print(f"  {idle_exit_minutes:g} 分钟没有请求就自动退出")
        threading.Thread(
            target=_idle_watchdog,
            args=(server, state, idle_exit_minutes, stop),
            daemon=True,
        ).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("已停止")
    finally:
        stop.set()
        state._todo_refresh.set()
        server.server_close()
    return 0
