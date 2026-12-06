"""在 macOS 通知中心提示即将截止的作业。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .api import HOMEWORK_TYPES

log = logging.getLogger("reminders")

_NOTIFICATION_SCRIPT = """function run(argv) {
    const app = Application.currentApplication();
    app.includeStandardAdditions = true;
    app.displayNotification(argv[0], {
        withTitle: "中传畅课助手",
        subtitle: argv[1],
    });
}"""


def supported() -> bool:
    """当前系统能不能发桌面通知。"""
    return sys.platform == "darwin" or os.name == "nt"


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


_WINDOWS_TOAST = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] > $null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>{title}</text><text>{message}</text></binding></visual></toast>')
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
$app = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""


def notify(message: str, subtitle: str) -> None:
    """macOS 用通知中心，Windows 用系统 Toast；其他平台写入日志。"""
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _NOTIFICATION_SCRIPT,
             "--", message, subtitle],
            check=True, timeout=10, capture_output=True,
        )
        return
    if os.name == "nt":
        script = _WINDOWS_TOAST.format(
            title=_xml_escape(subtitle or "中传畅课助手"), message=_xml_escape(message)
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=True, timeout=20, capture_output=True,
        )
        return
    log.info("通知：%s %s", subtitle, message)


class ReminderHistory:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: dict[str, float] = {}
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(entries, dict):
                self.sent = {k: v for k, v in entries.items() if type(v) in (int, float)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("提醒历史读取失败")

    def check(
        self, todos: list[dict], account: str, hours: list[int], now: datetime | None = None
    ) -> None:
        now = now or datetime.now()
        self.sent = {k: v for k, v in self.sent.items() if v > now.timestamp()}
        for todo in todos:
            if todo.get("type") not in HOMEWORK_TYPES or not todo.get("id"):
                continue
            due_text = todo.get("due_ts")
            if not due_text:
                continue
            try:
                due = datetime.fromisoformat(due_text)
            except (TypeError, ValueError):
                continue
            left = due - now
            if left <= timedelta(0):
                continue
            reached = sorted({hour for hour in hours if left <= timedelta(hours=hour)})
            if not reached:
                continue

            identity = json.dumps((account, todo.get("course_id"), todo["id"], due_text))
            prefix = hashlib.sha256(identity.encode()).hexdigest()
            if f"{prefix}:{reached[0]}" in self.sent:
                continue
            try:
                course = todo.get("course") or "畅课作业"
                notify(
                    f"{todo.get('title') or '未命名作业'} · {due:%m-%d %H:%M} 截止",
                    f"{course} · {reached[0]} 小时内截止",
                )
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("无法发送截止通知：%s", exc)
                return
            for hour in reached:
                self.sent[f"{prefix}:{hour}"] = due.timestamp()
            self._save()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, prefix=".reminders-", delete=False
            ) as temp:
                path = Path(temp.name)
                try:
                    json.dump(self.sent, temp)
                    temp.close()
                    path.replace(self.path)
                finally:
                    path.unlink(missing_ok=True)
        except OSError:
            log.warning("提醒历史写入失败")
