"""跨平台的命令行查询：确保本地助手在跑，然后列出待办或读取作业说明。

给 AI agent（Pi / Hermes / 其他）当只读数据源用，只依赖标准库：

    python -m tronclass_picker todos            # 全部待办
    python -m tronclass_picker todos --raw      # 原始 JSON
    python -m tronclass_picker todos 1261761    # 指定条目 ID 的作业说明
    python -m tronclass_picker todos --no-ensure  # 助手没跑就直接报错

助手没在跑时会自己后台拉起（不弹终端、不跳浏览器，日志写进
output/service.log），空闲 `TRONCLASS_IDLE_MINUTES` 分钟（默认 30）后退出。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .mcp_server import ToolError, list_todos, todo_detail

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PORT = 8765
DEFAULT_IDLE_MINUTES = 30.0


def port_of(root: Path = ROOT) -> int:
    """读 config.json 里的 server.port，读不到就用默认值。"""
    try:
        raw = json.loads((Path(root) / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_PORT
    port = (raw.get("server") or {}).get("port") if isinstance(raw, dict) else None
    return port if type(port) is int and 1 <= port <= 65535 else DEFAULT_PORT


def alive(port: int, timeout: float = 2.0) -> bool:
    """本地服务是否在监听（只读探一下 /api/state）。"""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/api/state")
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _spawn(python: str, root: Path, port: int, idle_minutes: float) -> subprocess.Popen | None:
    """后台起服务：无窗口、无浏览器，日志写到 output/service.log。"""
    log_path = Path(root) / "output" / "service.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        out = open(log_path, "ab", buffering=0)
    except OSError:
        out = subprocess.DEVNULL
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(
            [
                python,
                "-m",
                "tronclass_picker",
                "--no-scan",
                "--no-browser",
                "--port",
                str(port),
                "--log",
                str(log_path),
                "--idle-exit-minutes",
                str(idle_minutes),
            ],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            **kwargs,
        )
    except OSError:
        return None


def _wait(port: int, deadline: float, proc: subprocess.Popen | None = None) -> bool:
    while time.time() < deadline:
        if alive(port, 1.0):
            return True
        if proc is not None and proc.poll() is not None and not alive(port, 1.0):
            return False
        time.sleep(1.5)
    return alive(port, 1.0)


def ensure(
    port: int = DEFAULT_PORT,
    wait_seconds: float = 90.0,
    idle_minutes: float = DEFAULT_IDLE_MINUTES,
    python: str | None = None,
    root: Path = ROOT,
) -> bool:
    """确保助手在运行；起不来时返回 False。"""
    if alive(port):
        return True

    print("[畅课助手未运行，正在后台启动 …]", file=sys.stderr)
    proc = _spawn(python or sys.executable, Path(root), port, idle_minutes)
    if proc is not None and _wait(port, time.time() + min(wait_seconds, 20), proc):
        print("[畅课助手已就绪]", file=sys.stderr)
        return True

    launcher = Path(root) / ("run.bat" if os.name == "nt" else "启动畅课助手.command")
    print(f"[后台启动未成功，请双击 {launcher}]", file=sys.stderr)
    if not alive(port) and launcher.is_file():
        if os.name == "nt":
            subprocess.Popen(["cmd", "/c", "start", "", str(launcher)], cwd=str(root))
        elif sys.platform == "darwin":
            subprocess.run(["open", str(launcher)], check=False)
        if _wait(port, time.time() + wait_seconds):
            print("[畅课助手已就绪]", file=sys.stderr)
            return True
    print("[等待超时：请手动启动畅课助手]", file=sys.stderr)
    return False


def _format(payload: dict) -> str:
    lines: list[str] = []
    if "todos" in payload:
        lines.append(f"共 {payload.get('count')} 条待办（同步于 {payload.get('fetched_at')}）")
        for todo in payload["todos"]:
            flag = "已逾期" if todo.get("overdue") else f"剩 {todo.get('hours_left')}h"
            lines.append(
                f"- [{todo['id']}] {todo['title']} | {todo['course']} | 截止 {todo['due']} ({flag})"
            )
    elif "detail" in payload:
        detail = payload["detail"]
        lines.append(f"[{detail.get('id')}] {detail.get('title')} | 截止 {detail.get('end')}")
        body = (detail.get("body") or "").strip()
        lines.append(body if body else "(无说明正文)")
        for attachment in detail.get("attachments") or []:
            lines.append(f"  附件: {attachment.get('name')} ({attachment.get('size')}B)")
    else:
        lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
    return "\n".join(lines)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="tronclass_picker todos",
        description="读取本机畅课助手的待办与作业说明（只读）",
    )
    parser.add_argument("ids", nargs="*", help="要展开的作业条目 ID（不填则只列待办）")
    parser.add_argument("--raw", action="store_true", help="输出原始 JSON")
    parser.add_argument("--ensure", dest="ensure", action="store_true", default=True,
                        help="助手没跑时自动后台拉起（默认）")
    parser.add_argument("--no-ensure", dest="ensure", action="store_false",
                        help="助手没跑就直接报错")
    parser.add_argument("--port", type=int, default=None, help="助手端口，默认取 config.json")
    parser.add_argument("--wait", type=float, default=90.0, help="等待启动的秒数")
    parser.add_argument("--idle-exit-minutes", type=float, default=DEFAULT_IDLE_MINUTES,
                        help="自动拉起的服务空闲多少分钟后退出")
    args = parser.parse_args(argv)

    ids = [value for value in args.ids if value.isdigit()]
    if len(ids) != len(args.ids):
        parser.error("作业 ID 必须是数字")

    port = args.port or port_of()
    if not (alive(port) or args.ensure):
        print("畅课助手未运行：先启动 run.bat（Windows）或 启动畅课助手.command（macOS）。",
              file=sys.stderr)
        return 2
    if args.ensure and not ensure(port, args.wait, args.idle_exit_minutes):
        return 2

    try:
        payloads = (
            [todo_detail(port, activity_id) for activity_id in ids]
            if ids else [list_todos(port)]
        )
    except ToolError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    for payload in payloads:
        print(json.dumps(payload, ensure_ascii=False) if args.raw else _format(payload))
        if not args.raw and len(payloads) > 1:
            print("-" * 60)
    return 0
