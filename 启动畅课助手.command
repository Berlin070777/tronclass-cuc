#!/bin/bash
# 双击启动畅课助手：首次会建 .venv、装 Playwright、生成 MCP 配置。
# 只想起后台服务：TRONCLASS_NO_BROWSER=1 bash ./启动畅课助手.command
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    printf '%s\n' '需要 Python 3.10 或更新版本。安装后重新打开此启动脚本。'
    exit 1
fi

# 配置是幂等的：已配好时几秒内返回；缺什么补什么
if [[ "${TRONCLASS_NO_BROWSER:-0}" == "1" ]]; then
    python3 -m tronclass_picker bootstrap --quiet || true
else
    python3 -m tronclass_picker bootstrap || true
fi

if [[ ! -x .venv/bin/python ]]; then
    printf '%s\n' '虚拟环境创建失败，请先手动运行： python3 -m tronclass_picker bootstrap'
    exit 1
fi

# 手动双击时默认打开网页；脚本/Pi 后台拉起时设 TRONCLASS_NO_BROWSER=1 或直接传 --no-browser
if [[ "${TRONCLASS_NO_BROWSER:-0}" == "1" ]]; then
    set -- --no-browser "$@"
fi

exec .venv/bin/python -m tronclass_picker --no-scan "$@"
