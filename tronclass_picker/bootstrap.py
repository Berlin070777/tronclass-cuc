"""一键配置：在任意电脑上把畅课助手和 AI agent 的接入都准备好。

    python -m tronclass_picker bootstrap

做四件事（都可单独关掉）：

1. 在项目内建 `.venv`（缺的话），装 Playwright；
2. 缺 `config.json` 时从 `config.example.json` 复制一份；
3. 生成项目级 `.pi/mcp.json`，让 Pi / 其他 MCP 客户端按实际路径加载；
4. 生成 `hermes-mcp.yaml`，并把这一段合并进 `~/.hermes/config.yaml`
   （文件存在时先备份；已经有 tronclass 配置就跳过）。

Windows 双击 `run.bat`、macOS 双击 `启动畅课助手.command` 都会先跑这一步。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .config import ConfigError, load

ROOT = Path(__file__).resolve().parent.parent
SERVER_NAME = "tronclass"
HERMES_SNIPPET = "hermes-mcp.yaml"
MARKER = "tronclass-picker bootstrap"


def venv_dir(root: Path = ROOT) -> Path:
    return Path(root) / ".venv"


def venv_python(root: Path = ROOT) -> Path:
    return venv_dir(root) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _quote(value: str | Path) -> str:
    """JSON 转义同时也是合法的 YAML 双引号转义。"""
    return json.dumps(str(value), ensure_ascii=False)


def _say(message: str, quiet: bool = False) -> None:
    if not quiet:
        print(message, flush=True)


def _run(cmd: list[str], cwd: Path | None = None, timeout: float = 600) -> bool:
    try:
        return subprocess.run(cmd, cwd=str(cwd) if cwd else None, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# --------------------------------------------------------------------------
# 1. Python 环境
# --------------------------------------------------------------------------


def ensure_venv(root: Path = ROOT, base_python: str | None = None, quiet: bool = False) -> Path | None:
    """准备好 `.venv`，返回里面的解释器路径；失败返回 None。"""
    python = venv_python(root)
    if python.exists():
        return python
    _say("首次配置：正在创建虚拟环境 .venv …", quiet)
    candidates = [base_python or sys.executable]
    if os.name == "nt":
        candidates += ["py -3", "python"]
    else:
        candidates += ["python3", "python"]
    for candidate in candidates:
        cmd = candidate.split() if isinstance(candidate, str) else [candidate]
        try:
            subprocess.run(cmd + ["-m", "venv", str(venv_dir(root))], check=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            continue
        if python.exists():
            return python
    return None


def has_playwright(python: Path) -> bool:
    return _run([str(python), "-c", "import playwright.sync_api"], timeout=60)


def ensure_playwright(python: Path, quiet: bool = False) -> bool:
    """装登录用的 Playwright；失败不致命（面板和查询仍可用）。"""
    if has_playwright(python):
        return True
    _say("正在安装浏览器登录组件 Playwright（只需一次，联网）…", quiet)
    for extra in (["-i", "https://pypi.tuna.tsinghua.edu.cn/simple"], []):
        if _run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check",
             "--timeout", "20", "--retries", "2", "playwright", *extra]
        ) and has_playwright(python):
            return True
    _say("Playwright 安装失败：面板和 MCP 查询仍可用，但「登录中传」需要它。联网后重跑本脚本即可。", quiet)
    return False


def install_chromium(python: Path, quiet: bool = False) -> bool:
    _say("正在下载 Playwright 自带浏览器内核（联网，约 150MB）…", quiet)
    return _run([str(python), "-m", "playwright", "install", "chromium"])


# --------------------------------------------------------------------------
# 2. 配置文件
# --------------------------------------------------------------------------


def ensure_config(root: Path = ROOT, quiet: bool = False) -> tuple[Path, bool]:
    """准备 config.json，返回 (路径, 是否新建)。"""
    target = Path(root) / "config.json"
    if target.is_file():
        return target, False
    example = Path(root) / "config.example.json"
    if example.is_file():
        target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        target.write_text("{}\n", encoding="utf-8")
    _say(f"已生成配置文件 {target.name}", quiet)
    return target, True


# --------------------------------------------------------------------------
# 3. MCP 配置（Pi / Hermes）
# --------------------------------------------------------------------------


def mcp_server_entry(python: Path, root: Path = ROOT) -> dict:
    return {
        "command": str(python),
        "args": ["-m", "tronclass_picker.mcp_server"],
        "cwd": str(Path(root).resolve()),
        "exposure": "direct",
        "description": "只读查询中国传媒大学畅课待办与作业说明",
    }


def pi_mcp_config(python: Path, root: Path = ROOT) -> dict:
    return {"mcpServers": {SERVER_NAME: mcp_server_entry(python, root)}}


def write_pi_config(python: Path, root: Path = ROOT, quiet: bool = False) -> Path:
    """写项目级 .pi/mcp.json；Pi 在这个目录启动时会自动加载。"""
    target = Path(root) / ".pi" / "mcp.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(pi_mcp_config(python, root), ensure_ascii=False, indent=2) + "\n"
    old = target.read_text(encoding="utf-8") if target.is_file() else ""
    if old != text:
        target.write_text(text, encoding="utf-8")
        _say(f"已写入 {target.relative_to(root)}", quiet)
    return target


def hermes_yaml_block(python: Path, root: Path = ROOT, indent: str = "  ") -> str:
    """Hermes config.yaml 里 mcp_servers 下的一段（含缩进）。"""
    args = ", ".join(_quote(arg) for arg in ("-m", "tronclass_picker.mcp_server"))
    lines = [
        f"{indent}{SERVER_NAME}:",
        f"{indent}  command: {_quote(python)}",
        f"{indent}  args: [{args}]",
        f"{indent}  cwd: {_quote(Path(root).resolve())}",
    ]
    return "\n".join(lines)


def merge_hermes_text(text: str, python: Path, root: Path = ROOT) -> tuple[str, str]:
    """把 tronclass 合并进 Hermes 的 config.yaml 文本。

    返回 (新文本, 动作)，动作是 added / skipped。
    """
    if re.search(rf"(?m)^\s*{SERVER_NAME}\s*:", text):
        return text, "skipped"

    block = hermes_yaml_block(python, root)
    block_lines = block.split("\n")
    lines = text.splitlines()

    for index, line in enumerate(lines):
        if re.match(r"^mcp_servers\s*:\s*(#.*)?$", line):
            end = len(lines)
            for offset in range(index + 1, len(lines)):
                candidate = lines[offset]
                if candidate.strip() and not candidate.startswith((" ", "\t", "#")):
                    end = offset
                    break
            while end > index + 1 and not lines[end - 1].strip():
                end -= 1
            merged = lines[:end] + block_lines + lines[end:]
            return "\n".join(merged) + "\n", "added"

    header = "" if not lines else "\n"
    return text.rstrip("\n") + header + "mcp_servers:\n" + block + "\n", "added"


def write_hermes(python: Path, root: Path = ROOT, path: Path | None = None,
                 quiet: bool = False) -> tuple[Path, str]:
    """写 hermes-mcp.yaml 片段，并尽量合并进 Hermes 的配置。

    返回 (目标路径, 动作)：added / skipped / snippet-only / no-hermes。
    """
    snippet = Path(root) / HERMES_SNIPPET
    snippet.write_text(
        f"# {MARKER} 生成；路径取自本机，换机器请重跑 bootstrap\n"
        f"# 已有 mcp_servers: 就把 mcp_servers 下面 4 行原样贴进去；\n"
        f"# 没有 mcp_servers: 就整段追加到 config.yaml 末尾。\n"
        f"mcp_servers:\n{hermes_yaml_block(python, root)}\n",
        encoding="utf-8",
    )

    if path is None:
        hermes_dir = Path.home() / ".hermes"
        if not hermes_dir.is_dir():
            return snippet, "no-hermes"
        target = hermes_dir / "config.yaml"
        if not target.is_file():
            target.write_text(
                f"# {MARKER} 生成\nmcp_servers:\n{hermes_yaml_block(python, root)}\n",
                encoding="utf-8",
            )
            return target, "added"
    else:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file():
            target.write_text(
                f"# {MARKER} 生成\nmcp_servers:\n{hermes_yaml_block(python, root)}\n",
                encoding="utf-8",
            )
            return target, "added"

    try:
        original = target.read_text(encoding="utf-8")
    except OSError:
        return snippet, "snippet-only"

    merged, action = merge_hermes_text(original, python, root)
    if action == "added":
        try:
            target.with_suffix(target.suffix + ".bak").write_text(original, encoding="utf-8")
            target.write_text(merged, encoding="utf-8")
        except OSError:
            return snippet, "snippet-only"
    return target, action


# --------------------------------------------------------------------------
# 4. Pi 的查询入口
# --------------------------------------------------------------------------


PI_HELPER = '''#!/usr/bin/env python3
"""{marker}：{root} 的只读查询入口。

用法：
  tronclass-mcp.py                  # 列出全部待办（助手没跑会自动后台拉起）
  tronclass-mcp.py 1261761 1260933  # 读取指定条目 ID 的作业说明
  tronclass-mcp.py --raw            # 输出原始 JSON
"""

import subprocess
import sys

PYTHON = {python!r}
PROJECT = {root!r}

if __name__ == "__main__":
    raise SystemExit(
        subprocess.run(
            [PYTHON, "-m", "tronclass_picker", "todos", *sys.argv[1:]], cwd=PROJECT
        ).returncode
    )
'''


def install_pi_helper(python: Path, root: Path = ROOT, quiet: bool = False) -> Path | None:
    """在 ~/.pi/agent/bin 放一个按实际路径生成的小脚本。"""
    home = Path.home() / ".pi" / "agent" / "bin"
    if not home.parent.parent.is_dir():
        return None
    target = home / "tronclass-mcp.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        PI_HELPER.format(marker=MARKER, root=str(Path(root).resolve()),
                         python=str(python)),
        encoding="utf-8",
    )
    if os.name != "nt":
        target.chmod(0o755)
    _say(f"已更新 {target}", quiet)
    return target


# --------------------------------------------------------------------------
# 5. 自检
# --------------------------------------------------------------------------


def check(root: Path = ROOT) -> int:
    """打印环境自检结果，全部就绪返回 0。"""
    from . import agent

    root = Path(root)
    python = venv_python(root)
    ok = True

    def line(state: str, text: str) -> None:
        nonlocal ok
        if state == "x":
            ok = False
        print(f"  [{state}] {text}")

    print("畅课助手自检：")
    line("v" if sys.version_info >= (3, 10) else "x",
         f"系统 Python {sys.version.split()[0]}（需要 3.10+）")
    line("v" if python.exists() else "x",
         f"虚拟环境 {python if python.exists() else '缺失，先跑 bootstrap'}")
    if python.exists():
        line("v" if has_playwright(python) else "!", "Playwright（登录用；缺了可再装）")
    config = root / "config.json"
    state, detail = "x", "缺失"
    if config.is_file():
        try:
            cfg = load(config)
            state, detail = "v", f"端口 {cfg.server.port}"
        except ConfigError as exc:
            detail = f"不合法：{exc}"
    line(state, f"config.json {detail}")
    port = agent.port_of(root)
    line("v" if agent.alive(port) else "-",
         f"助手服务 127.0.0.1:{port}" + ("（运行中）" if agent.alive(port) else "（未运行）"))
    pi_config = root / ".pi" / "mcp.json"
    line("v" if pi_config.is_file() else "-", f"Pi MCP 配置 {pi_config.name}")
    hermes = Path.home() / ".hermes" / "config.yaml"
    if hermes.is_file():
        text = hermes.read_text(encoding="utf-8", errors="ignore")
        line("v" if f"{SERVER_NAME}:" in text else "-", "Hermes 配置里已有 tronclass")
    else:
        line("-", "未发现 ~/.hermes/config.yaml（还没装 Hermes？）")
    return 0 if ok else 1


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tronclass_picker bootstrap",
        description="在当前这台电脑上一次性配好畅课助手与 AI agent 接入",
    )
    parser.add_argument("--no-venv", action="store_true", help="不用 .venv，直接用系统 Python")
    parser.add_argument("--no-playwright", action="store_true", help="跳过 Playwright 安装")
    parser.add_argument("--chromium", action="store_true", help="额外下载 Playwright 自带浏览器")
    parser.add_argument("--no-pi", action="store_true", help="不写 .pi/mcp.json 和 Pi 查询脚本")
    parser.add_argument("--no-hermes", action="store_true", help="不动 Hermes 配置")
    parser.add_argument("--hermes", metavar="PATH", default=None,
                        help="合并到这个 Hermes config.yaml（默认 ~/.hermes/config.yaml）")
    parser.add_argument("--check", action="store_true", help="只做自检，不改任何文件")
    parser.add_argument("--quiet", action="store_true", help="少打印")
    args = parser.parse_args(argv)

    if args.check:
        return check()

    quiet = args.quiet

    if args.no_venv:
        python = Path(sys.executable)
    else:
        resolved = ensure_venv(base_python=sys.executable, quiet=quiet)
        if resolved is None:
            print("创建 .venv 失败：请确认已安装 Python 3.10+，或改用 --no-venv。",
                  file=sys.stderr)
            return 1
        python = resolved

    if not args.no_playwright:
        if not ensure_playwright(python, quiet):
            _say("（继续：登录按钮会在装好 Playwright 后可用）", quiet)
        elif args.chromium:
            install_chromium(python, quiet)

    config, _ = ensure_config(quiet=quiet)
    try:
        port = load(config).server.port
    except ConfigError as exc:
        print(f"config.json 有问题：{exc}", file=sys.stderr)
        return 1

    if not args.no_pi:
        write_pi_config(python, quiet=quiet)
        install_pi_helper(python, quiet=quiet)
    if not args.no_hermes:
        try:
            path, action = write_hermes(python, path=args.hermes, quiet=quiet)
            labels = {
                "added": f"已合并进 {path}（原文件备份为 .bak）",
                "skipped": f"{path} 里已有 tronclass，未改动",
                "no-hermes": f"未发现 ~/.hermes，MCP 片段已写到 {HERMES_SNIPPET}，装好 Hermes 后粘进去",
                "snippet-only": f"无法写入 {path}，片段见 {HERMES_SNIPPET}",
            }
            _say(labels[action], quiet)
        except OSError as exc:
            _say(f"Hermes 配置没写成（{exc}），片段见 {HERMES_SNIPPET}", quiet)

    _say("", quiet)
    _say("配置完成。下一步：", quiet)
    _say(f"  1. 双击 {'run.bat' if os.name == 'nt' else '启动畅课助手.command'} 启动助手", quiet)
    _say("  2. 在网页里点「登录中传」完成学校统一认证", quiet)
    _say("  3. 查询待办： python -m tronclass_picker todos   （在项目目录里）", quiet)
    _say(f"  4. 自检：     python -m tronclass_picker bootstrap --check", quiet)
    _say(f"  MCP 端口 {port}；Pi 会读 .pi/mcp.json，Hermes 读 ~/.hermes/config.yaml", quiet)
    return 0
