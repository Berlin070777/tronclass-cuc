# 中传畅课助手

基于 [tronclass-picker](https://github.com/Ava051213/tronclass-picker) 的 macOS / Windows 适配版，默认连接中国传媒大学 [白杨课堂](https://courses.cuc.edu.cn/)。

- 启动后直接打开作业待办。可按作业名或课程名搜索，查看截止时间、剩余时间和作业说明，也能点击「打开作业」回到学校平台。
- 后台每 5 分钟同步一次。待交作业进入截止前 24 小时和 2 小时的区间后各提醒一次，重启后不重复提醒。
- 在「课件」页仍可手动扫描课程、下载开放下载的课件、查看课程公告。
- 只读的 MCP 接口可以给 Pi、Hermes 等 AI agent 直接查询待办和作业说明。

## 装到另一台电脑

```bash
git clone https://github.com/Berlin070777/tronclass-cuc.git
cd tronclass-cuc
python -m tronclass_picker bootstrap      # 建 .venv、装依赖、生成配置和 MCP
```

想省事就直接下载 ZIP 解压，然后双击 `run.bat`（Windows）/ `启动畅课助手.command`（macOS）：
两个启动脚本第一次跑都会自动完成上面这一步。

## 30 秒上手（换到任何一台电脑都适用）

需要 Python 3.10 或更新版本，以及 Google Chrome 或 Microsoft Edge。首次启动要联网（装 Playwright 用）。

**Windows**

1. 安装 Python 3.10+，安装界面勾选 *Add python.exe to PATH*。
2. 把项目放到任意目录（例如 `D:\畅课`），双击 **`run.bat`**。
   首次会自动建 `.venv`、装 Playwright、生成 `config.json` 和 MCP 配置，然后起服务。
3. 浏览器打开 <http://127.0.0.1:8765/>，点「登录中传」，在弹出窗口里完成学校统一身份认证。窗口会自动关闭，待办随后加载。
4. 保持 `run.bat` 的窗口开着。关掉窗口，同步和提醒就停了。

**macOS**

双击 **`启动畅课助手.command`**，后续步骤同上（会弹浏览器）。

**命令行等价写法**（两个平台一样，在项目目录里跑）：

```bash
python -m tronclass_picker bootstrap          # 只做配置：.venv / Playwright / config.json / MCP
python -m tronclass_picker bootstrap --check  # 自检环境，逐项打勾
```

`bootstrap` 是幂等的：已经配好的部分一秒跳过，缺什么补什么。常用开关：

| 开关 | 作用 |
| --- | --- |
| `--no-playwright` | 跳过 Playwright（只查询待办时够用，「登录中传」不可用） |
| `--chromium` | 额外下载 Playwright 自带浏览器内核（机器上没有 Chrome/Edge 时用） |
| `--no-venv` | 不建 `.venv`，直接用当前 Python |
| `--no-pi` / `--no-hermes` | 不碰对应的 MCP 配置 |
| `--hermes PATH` | 把 MCP 配置合并进指定的 Hermes `config.yaml` |
| `--quiet` | 少打印，后台拉起时用 |

macOS 想只起后台服务（给 Pi / MCP 查询用）：

```bash
TRONCLASS_NO_BROWSER=1 bash ./启动畅课助手.command
```

Pi 侧的 `~/.pi/agent/bin/tronclass-mcp.py --ensure` 也会自己用 `.venv` 里的解释器后台拉起服务（日志写 `output/service.log`），不弹终端、不跳浏览器；这样拉起的服务默认 **30 分钟没请求就自动退出**，可用 `TRONCLASS_IDLE_MINUTES` 调整。手动双击启动的实例不设空闲退出。

默认地址 `http://127.0.0.1:8765/`。端口被占用时启动日志会写实际端口；也可改 `config.json` 的 `server.port`。不同浏览器的学校会话互相独立，初次点「打开作业」时可能要在该浏览器里登录一次。

## 换电脑 / 迁移

- `config.json` 里有你的登录凭据，`.venv` 里有平台相关的二进制：**这两个都不要跨机器拷**。
- 拷项目时排除 `.venv/`、`config.json`、`output/`，新机器上跑一次 `python -m tronclass_picker bootstrap`（或直接双击启动脚本），再登录一次即可。
- `bootstrap` 会按本机路径重写这些生成物，所以换目录、换盘符也不会失效：
  - `.pi/mcp.json`（Pi 项目级 MCP）
  - `hermes-mcp.yaml`（Hermes 片段）
  - `~/.pi/agent/bin/tronclass-mcp.py`（命令行快捷入口）
  - 已有的 `~/.hermes/config.yaml`（只在缺 `tronclass` 时合并，原文件备份为 `.bak`）

## 命令行查询（给 AI agent / 脚本）

只依赖标准库，任何 Python 3.10+ 都能跑：

```bash
python -m tronclass_picker todos              # 待办列表，自动确保助手在跑
python -m tronclass_picker todos --raw        # 原始 JSON
python -m tronclass_picker todos 1261761 1260933   # 读指定条目 ID 的作业说明
python -m tronclass_picker todos --no-ensure  # 助手没跑就直接报错
python -m tronclass_picker check              # 只验证会话是否有效
```

HTTP 接口同样只读：`GET http://127.0.0.1:8765/api/todos`、`GET /api/todos/<id>`。401 表示需要重新登录，502 表示上游读取失败。

## 接入 Pi

- 在项目目录启动 Pi，接受该项目的信任提示后，Pi 会加载 `.pi/mcp.json` 里的 `tronclass`（bootstrap 已按本机路径写好，命令指向 `.venv` 里的解释器）。
- 全局指令里常用的 `~/.pi/agent/bin/tronclass-mcp.py` 也是 bootstrap 生成的，等价于：

  ```bash
  ~/.pi/agent/bin/tronclass-mcp.py --ensure
  ~/.pi/agent/bin/tronclass-mcp.py <id> [<id> ...]
  ```

- 已在运行的 Pi 会话可以用 `/reload` 重新读取配置。

## 接入 Hermes

`bootstrap` 会生成 `hermes-mcp.yaml`，并在 `~/.hermes/config.yaml` 存在时自动把这一段合并进去（先备份 `.bak`；已有 `tronclass` 就跳过）。合并后重启 Hermes 即可，然后问「我这周还有哪些待交作业？按截止时间排」。

Windows 上生成的结果类似：

```yaml
mcp_servers:
  tronclass:
    command: "D:\\畅课\\.venv\\Scripts\\python.exe"
    args: ["-m", "tronclass_picker.mcp_server"]
    cwd: "D:\\畅课"
```

如果 Hermes 装在别的机器上，只想手动配：把 `command` 改成那台机器能用的 Python（或留 `python3`），`cwd` 改成那台机器上的项目目录，然后重启 Hermes。MCP 默认连运行它的机器上的 `127.0.0.1:8765`；助手必须和 Hermes 在同一台机器，或者用私有 SSH 隧道把端口转发过去。自定义本地端口时，在 MCP 配置的 `env` 里设 `TRONCLASS_PORT`。

MCP 只提供 `list_todos` / `get_todo_detail` 两个只读工具，登录和提醒仍由畅课助手负责。查询结果会进入调用它的 agent 对话。

## 通知与提醒

- macOS 走通知中心，Windows 走系统 Toast（通过 PowerShell 弹，通知来源显示为 Windows PowerShell）。
- 面板顶部的同步状态会显示「登录已失效」；看到后在面板里重新登录即可。
- 会话更新后会写回 `config.json`；会话失效时助手会用原来的独立浏览器资料在后台自动续期一次，之后至少间隔 30 分钟才会再试。
- 测试通知：

  ```bash
  python -m tronclass_picker --test-notification     # macOS / Windows
  ```

配置在首次运行时生成到 `config.json`，改完提醒设置需要重启服务。

| 设置 | 默认值 | 用途 |
| --- | --- | --- |
| `reminders.enabled` | `true` | 启用截止提醒 |
| `reminders.hours` | `[24, 2]` | 提前几小时进入提醒区间 |
| `reminders.poll_minutes` | `5` | 自动同步间隔（分钟） |
| `server.port` | `8765` | 本地服务端口（MCP 也读它） |

畅课会话保存在本机 `config.json`（仅当前用户可读）。独立浏览器资料目录是 `output/.browser/`，提醒去重记录在 `output/.reminders.json`，后台服务日志在 `output/service.log`。

## 开发

```bash
python -m unittest discover -s tests     # 全部离线单测，不联网
python -m tronclass_picker bootstrap --check
```

目录：`tronclass_picker/` 是主程序（`server.py` 本地服务、`mcp_server.py` MCP、`agent.py` 命令行查询、`bootstrap.py` 一键配置），`tests/` 是单测，`run.bat` / `启动畅课助手.command` 是两个平台的入口。

上游源码基于 [提交 1844c101](https://github.com/Ava051213/tronclass-picker/tree/1844c101d39dfd36554caf0dd34d9b3b21f8a9a6)，沿用 [MIT 许可证](./LICENSE)。
