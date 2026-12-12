# shell-tool — 命令行 AI 助手

基于 DeepSeek 的流式命令行 AI 助手：支持系统命令执行、脚本编辑、OpenViking 记忆注入与抓取，对话记录持久化到 MySQL（可切换本地 SQLite），并提供 HTTP API 服务（含 SSE 流式输出）。

LLM 接入层只用 `requests` 直接发 HTTP 并自行解析 SSE，**不依赖 openai SDK**，同时支持 DeepSeek 官方 Responses API 与 OpenAI 兼容 Chat Completions 两条协议；最低支持 **Python 3.8**。

## 功能特性

- **系统命令执行** — 跨平台执行 Linux/macOS (bash) 与 Windows (PowerShell/CMD) 命令
- **技能体系（skill）** — 能力以 `skill/` 目录脚本形式扩展；采用文件夹布局（`skill/<名称>/skill.py`+配置/助手模块），按脚本头部标准结构自动注册，新增能力只需新增文件夹，无需改动核心
- **远程技能仓库（skill_hub）** — 从 GitHub / Gitea 仓库（默认 `abc12524/shell-skills`）拉取根索引 `index.json` 查看可装技能（含平台/依赖），按需下载整包到本地 `skill/` 并热注册；CLI `-I` 安装 / `-D` 删除 或原生 `skill_hub` 工具均可
- **脚本增删改查** — 数据源为本地 `file_path`（可写，改后写回原文件）或 http(s) `url`（只读），工具自动探测编码（utf-8/gb18030/big5 等）；read 支持按 `symbol`（单个/数组）/`pattern` 正则批量、按 `start_line~end_line` 取片段（带行号、可 `limit` 分页），或返回带行号的 `outline` 骨架；改/增/删采用精确字符串替换（对齐 edit 工具，唯一匹配、支持 `replace_all`）
- **对话持久化** — 先落本地 SQLite（唯一读写源），再幂等同步到在线 MySQL，支持继续/新建/指定会话
- **上下文压缩（交接文档）** — 上下文过长时模型调用 `compress_context` 把当前工作整理成交接文档落库；下一轮对话自动新开会话并注入 `<history>` 继续，避免历史无限膨胀
- **OpenViking 记忆注入 / 抓取** — 每轮对话前自动检索相关记忆并注入上下文，可将对话写入 OV session 并提交提取记忆
- **流式输出** — 展示思考过程（reasoning）与最终回答
- **多协议接入** — DeepSeek 官方 Responses API（支持服务端内置 `web_search`）与 OpenAI 兼容 Chat Completions 网关（OpenCode Zen / OpenCode Go，含 `deepseek-v4.1-flash` 等模型），两条协议均基于 `requests` 实现，无需 openai SDK
- **HTTP API** — 提供 `/chat`（同步）、`/chat/stream`（SSE 流式）与 `/interject`（中途插话：一轮在跑时把新的一句话递进上下文）接口

## 目录结构

```
shell-tool/
├── dp.py                     # CLI 启动入口
├── deploy.py                 # 部署：生成 ai 启动器，配置/data/skill 落到 ~/.config/shell-tool
├── core/
│   ├── config.py             # 环境变量加载与全局配置
│   ├── db.py                 # 存储层：本地 SQLite 唯一读写源 + 在线 MySQL 幂等同步
│   ├── llm.py                # API 调用层：流式请求 + 工具调用循环（Responses / Chat Completions 双协议）
│   ├── main.py               # CLI 主流程：参数解析、会话管理、记忆注入
│   ├── recall.py             # 记忆召回/抓取（自动注入 + OV 会话上传，独立于 skill）
│   └── tools/
│       ├── system_tools.py   # 系统信息 / 命令执行（原生 tool）
│       ├── ask_user.py       # 向用户提问（原生 tool）
│       ├── skill_tool.py     # skill 注册表：扫描 skill/ 自动注册（文件夹）+ 分发执行
│       ├── skill_hub.py      # 远程技能仓库：查看 / 下载 / 卸载 skill
│       ├── handoff.py        # 上下文压缩：交接文档落库（compress_context）
│       └── __init__.py       # 原生工具 schema（静态）+ 分发器
├── skill/                    # skill 目录：按头部标准结构自动注册（可从远程仓库安装）
├── server/
│   └── api.py                # Flask HTTP API（同步 + SSE 流式）
└── .env.example              # 环境变量模板

### 新增 skill

新增一个文件夹 `skill/<名称>/`，入口为 `skill.py`，助手模块以 `_` 开头，配置写 `config.json`（模板 `config.example.json`）。

入口文件头部按标准结构声明即可自动注册，无需改动核心：

```python
# skill: my_skill
# description: 一句话说明
# status: enable            # 可选：enable（默认）/ disable
# usage:
#   arguments.foo = ...
#   示例: {"foo": "bar"}
def run(arguments: dict) -> str:
    # 返回统一信封字符串（ok()/error()）
    ...
```

模型侧只暴露一个 `skill` 工具：`all=true` 列出全部 skill，传 `skill=<名称>` 查看用法，
传 `skill=<名称>` + `arguments={...}` 执行。未声明 `# skill:` 的脚本不会被注册。

`# status: disable` 的 skill 不进入会话上下文中的 skill 名单（即不对 LLM 披露），
但仍可按名称查看用法 / 执行，执行逻辑不变。该名单只在新建会话时注入一次并持久化，
`skill` 工具 schema 与系统提示词保持静态，因此会话内增删 skill 不会击穿前缀缓存。

### 从远程仓库安装 skill

远程仓库（如 [abc12524/shell-skills](https://github.com/abc12524/shell-skills)）根目录放
`index.json`（技能名 + 说明 + 平台 + 依赖索引），每个技能一个文件夹（入口 `skill.py` 与
`config.example.json` 同目录）。shell-tool 据此查看与下载：

```bash
python dp.py -I            # 列出远程可装 skill（含平台 / 依赖 / 是否已装）
python dp.py -I <名称>     # 下载 <名称> 到本地 skill/<名称> 并热注册
python dp.py -U            # 按远程仓库更新全部已安装 skill（保留本地 config.json）
python dp.py -U <名称...>   # 只更新指定 skill（可多个；名称错误只报该条，其余照常更新）
```

安装/更新会在技能目录写入 `.hub.json`（版本、来源仓库/分支、每个文件的 blob SHA）。
`-U` 先比版本，版本相同再按 Contents API 的目录列表比对文件 SHA，未变化直接跳过、
不下载内容；本地文件被手改过会提示将覆盖。老安装没有 `.hub.json` 时更新一次并补记录。

模型侧亦可通过原生 `skill_hub` 工具（`action=list|install|remove`, `name=<名称>`）操作。
安装时若技能含 `config.example.json` 且本地无 `config.json`，会复制一份待填（`config.json`
已被 `.gitignore` 排除）。**注意：下载即在进程内导入执行其代码，仅从可信来源安装。**

仓库类型由 `.env` 控制：`SKILL_HUB_TYPE` 取 `github` / `gitea`，留空时若配置了 Gitea 基址
`SKILL_HUB_BASE` 则自动按 gitea 处理。例如指向自建 Gitea：

```bash
SKILL_HUB_BASE=http://192.168.30.181:3000
SKILL_HUB_REPO=hollow/shell-skills
SKILL_HUB_BRANCH=main
```

## 安装与部署（推荐）

```bash
git clone git@github.com:abc12524/shell-tool.git
cd shell-tool
python deploy.py
```

`deploy.py` 可重复运行（只补缺失、不覆盖已有配置），一次做完：

1. 检查 Python 环境：优先用系统 `python3` 在 `~/.venv` 创建虚拟环境，并按 `requirements.txt`
   安装依赖；已有且依赖齐全就复用（`--no-venv` 跳过建环境，`--venv <目录>` 自定义位置）；
2. 在 `~/.local/bin` 生成 `ai` 启动器（Windows 为 `ai.cmd`），固定使用上面的 Python，并把该目录加入 PATH（`--no-path` 跳过）；
3. Windows 下在 PowerShell 7 / Windows PowerShell 5.1 的 profile 中写入或刷新受管理的 `ai` 函数
   （`--no-ps-profile` 跳过；`--ps-profile` 自定义路径；重复部署不会重复追加）；
4. 给 `dp.py` 加执行权限（POSIX）；
5. 用 `.env.example` 在 `~/.config/shell-tool/.env` 创建配置（仓库里已有 `.env` 时沿用其内容，避免丢 Key）；
6. 把 `data/`（SQLite、skill 注册表）与 `skill/` 放到 `~/.config/shell-tool/`，并迁移仓库里已有的数据与技能。

新开终端即可：

```bash
ai "你好"          # 等价于 python dp.py "你好"
ai -h              # 查看全部选项
ai -I              # 列出远程可装 skill；ai -I <名称> 安装
ai -D <名称>       # 删除本地已装 skill
ai -U [名称...]    # 更新已装 skill（不带名称更新全部）
ai -u              # 到 shell-tool 仓库目录 git pull 拉取最新代码（也可 --update）
ai -s              # 最近 5 条会话；ai -S 列出本地 skill
```

Windows 下 `deploy.py` 会自动在 PowerShell profile 中维护 `ai` 函数：用 `$args` 收集并
透传参数，避免 `param(ValueFromRemainingArguments)` 导致 PowerShell 把 `-I`/`-D` 当成
`-InformationAction`/`-Debug` 等公共参数吃掉。该函数不带参数时进入交互模式，支持
`:new`、`:sessions`、`:skills`、`:install`、`:delete`、`:key`、`:model`、`:update`、`:help`、`:q`
（`help`/`?`/`q`/`quit`/`exit` 不带冒号也认；冒号打错会提示未知命令，不会当成问题发给模型）。
帮助文本只有 `core/main.py` 的 USAGE 一份，profile 里的 `ai` 函数直接把 `-h` 交给
`dp.py` 打印，所以 `ai -h` 永远和当前代码的选项一致。
若你自己维护 profile，可设置 `SHELL_TOOL_PS_PROFILE` 指向要写入的文件（分号分隔多个）。

配置目录优先级：`SHELL_TOOL_HOME` 环境变量 > `~/.config/shell-tool`（存在 `.env` 时）> 仓库目录。
可用环境变量覆盖：`SHELL_TOOL_REPO`（仓库位置）、`SHELL_TOOL_PYTHON`（强制指定解释器，优先于虚拟环境）、
`SHELL_TOOL_VENV`（虚拟环境目录）、`SHELL_TOOL_PS_PROFILE`（PowerShell profile 路径）。

运行要求：**Python 3.8+**，无需 openai SDK（接入层是原生 `requests`）。部署时自动建虚拟环境的
系统解释器优先取 `python3`；若机器没有 `python3`，回退 `python` / `py -3` / 当前解释器。

### 手动安装（不部署）

```bash
pip install -r requirements.txt
cp .env.example .env
python dp.py "你好"
```

这种方式下 `.env`、`data/`、`skill/` 都留在仓库目录。

### 环境变量

| 变量 | 说明 |
|------|------|
| `DEEPSEEK_API_KEY` | DeepSeek API Key（接入 OpenCode 时填 OpenCode 的 Key） |
| `DEEPSEEK_BASE_URL` | API 地址（默认 `https://api.deepseek.com`） |
| `DEEPSEEK_MODEL` | 模型名（默认 `deepseek-v4-flash`） |
| `DEEPSEEK_API_TYPE` | 接入协议：`responses`=DeepSeek 官方 Responses API（默认）；`chat`=OpenAI 兼容 Chat Completions（OpenCode 等网关） |
| `LLM_PROVIDER` | 服务商（决定计费/峰谷/余额）：`deepseek` / `opencode-go`；留空按 `DEEPSEEK_BASE_URL` 自动推断 |
| `LLM_SESSION_HEADER` | 会话标识请求头名：OpenCode Go 建议 `x-opencode-session`；留空时 OpenCode 系自动启用 |
| `LLM_USER_AGENT` | 客户端 User-Agent 标识（OpenCode Go 建议用自有客户端名）；留空则不发该请求头 |
| `MAX_TOOL_ROUNDS` | 工具调用最大轮数（默认 12；`0`=不限制，正数超出后强制基于已有结果作答） |
| `TOOL_ROUNDS_HINT` | 工具轮数软提醒阈值（默认 60，配 `MAX_TOOL_ROUNDS=0` 的不限轮数场景用）：到点提示模型工具用得够多了、可先总结，不限制调用、不强制终结；`0`=关闭。设了预算且阈值不低于预算时不触发（预算自己收尾），想提前提醒就配小一点 |
| `CONTEXT_WINDOW_TOKENS` | 模型上下文窗口大小（默认 `1000000`，不是累计 token）；用于末尾显示当前窗口占用和压缩水位判断 |
| `CONTEXT_COMPACT_THRESHOLD` | 当前窗口达到该比例时注入 `insert_user` 压缩提醒，提示模型调用 `compress_context`（默认 `0.30`；`0`=关闭） |
| `CONTEXT_COMPACT_REPEAT_STEP` | 模型未压缩时，水位再上涨多少才重复提醒一次（默认 `0.10`） |
| `MAX_API_ATTEMPTS` | LLM 请求遇到可重试错误（429 / 5xx / 网络中断）时的最大尝试次数（默认 4） |
| `LLM_WEB_SEARCH` | LLM 内置联网搜索（DeepSeek Responses API 自带 web_search）开关：`false`=关闭（默认），`true`=开启 |
| `OUTPUT_TRIM_ENABLED` | `execute_system_command` 输出是否经输出修剪服务（后端 rtk-web）修剪（默认 `true`；服务异常自动回退原文） |
| `OUTPUT_TRIM_MODE` | 压缩模式：`auto`（默认，按内容类型重写，省得多）/ `chain`（固定链，可预期）。实际模式由 `OUTPUT_TRIM_ROUTE` 按内容二次分配 |
| `OUTPUT_TRIM_ROUTE` | 分流（仅 `MODE=auto` 时生效）：`chain_whitelist`（默认）让 diff / JSON / 源码 / 表格 / 文件列表 / 日志 / 配置等「重写即丢结论」的内容走 `chain`，其余仍用 `auto`；`off` 关闭分流 |
| `OUTPUT_TRIM_FORMAT` | 请求格式（默认 `term`） |
| `OUTPUT_TRIM_TIMEOUT` / `OUTPUT_TRIM_RETRY_SECONDS` | 请求超时秒数（默认 10）/ 失败后熔断秒数（默认 60） |
| `OUTPUT_TRIM_MAX_CHARS` | 交给服务的字符预算（默认 6000）：服务端按预算裁，保首行 / 报错行 / 尾段，其余等间隔采样 |
| `DP_RAW_ECHO` | 终端流式渲染的「先原文、后渲染」开关（默认 `true`）：先按纯文本即时跟打，块完成后再渲染成 Markdown；设 `0` 退回边收边渲染（结算机制保留，仍不会重复刷屏） |
| `DP_RAW_IDLE_SECONDS` | 静默多久把当前块结算成渲染结果（默认 `0.45` 秒）：模型停顿时及时定格，不必等下一个 token |
| `BALANCE_URL` | 余额查询地址：留空用 `DEEPSEEK_API_KEY` 查官方 `/user/balance`；配置后作为基址自动拼 `/api/balance`（如 `https://192.168.30.181:8083/`，无需 Key） |
| `API_ACCESS_KEY` | HTTP 服务端访问验证码（至少 8 位）：留空=不校验；配置后除 `/health` 外都要求 `Authorization: Bearer <key>` |
| `DB_ONLINE` | 在线 MySQL 同步开关：`true`=开启同步（默认 true；未配置或连接失败则仅用 SQLite），`false`=关闭 |
| `SQLITE_DB_PATH` | 本地 SQLite 文件路径（唯一读写源）；留空默认 `~/.config/shell-tool/data/shell_tool.db`（未部署时 `data/shell_tool.db`），相对路径按配置目录解析 |
| `MYSQL_HOST/PORT/USER/PASSWORD/DB` | 在线 MySQL（同步副本）连接信息 |
| `OPENVIKING_URL/KEY/USER` | OpenViking 外置记忆服务 |
| `user_tips` | 用户自定义提示，每会话注入一次（包在 `<system-reminder><user_tips>` 内）；双引号内可用 `\n` 换行 |

### 接入 OpenCode Go（deepseek-v4.1-flash）

OpenCode Go 通过 OpenAI 兼容的 Chat Completions 接口提供 `deepseek-v4.1-flash`（模型 ID 即 `deepseek-v4.1-flash`），
与 DeepSeek 官方 Responses API 协议不同，需切换 `DEEPSEEK_API_TYPE=chat` 并指向 OpenCode Go 的 base_url。
在 OpenCode Console 订阅 Go 并获取 API Key 后，`.env` 配置如下：

```dotenv
DEEPSEEK_API_KEY=<OpenCode API Key>
DEEPSEEK_BASE_URL=https://opencode.ai/zen/go/v1
DEEPSEEK_MODEL=deepseek-v4.1-flash
DEEPSEEK_API_TYPE=chat
LLM_PROVIDER=opencode-go
LLM_SESSION_HEADER=x-opencode-session
LLM_USER_AGENT=shell-tool/1.0
```

- `DEEPSEEK_API_TYPE`：`chat` 走 Chat Completions（OpenAI 兼容网关）；`responses`（默认）走 DeepSeek 官方 Responses API。
  Chat 模式下服务端内置 `web_search`（`LLM_WEB_SEARCH`）不生效。
- `LLM_PROVIDER=opencode-go`：启用 OpenCode Go 计费口径（美元、UTC 峰谷 01:00-04:00 / 06:00-10:00），
  且不显示余额（余额统一走 `BALANCE_URL`，仅非 OpenCode Go 查询）。留空时按 `DEEPSEEK_BASE_URL` 自动推断。
- `LLM_SESSION_HEADER` / `LLM_USER_AGENT`：OpenCode Go 建议客户端以自有 UA 标识、并按会话稳定携带 session 头，
  以优化路由与前缀缓存；留空时 OpenCode 系会自动发送 `x-opencode-session`。

### 数据库存储

- **本地 SQLite（唯一读写源）**：无论是否启用在线库，会话/消息都先写入本地 `data/shell_tool.db`（部署后为 `~/.config/shell-tool/data/shell_tool.db`）；读写均以本地库为准。
- **在线 MySQL（同步副本）**：配置 `MYSQL_*` 且 `DB_ONLINE=true` 时，本地落库成功后把未同步的行幂等推送（upsert）到 MySQL。
  - **不重复**：每条消息带全局唯一 `uid`，MySQL 端对 `uid` 建唯一索引，重复推送不会产生重复行。
  - **不丢失**：每条记录带 `synced` 标记，推送失败保持未同步，下次启动/写入时自动重试。
  - MySQL 未配置 / `DB_ONLINE=false` / 连接失败 → 仅用本地 SQLite，功能不受影响。
- 默认持续同一对话（复用最近活跃会话），`-n` 才新开；`-s <id>` 可继续任意历史会话。

## 使用

### CLI

```bash
# 直接提问 → 默认复用最近活跃会话
python dp.py "今天北京天气怎么样？"

# 新开对话
python dp.py -n "帮我写一个 Python 脚本"

# 指定历史会话继续
python dp.py -s 20260811_101500 "继续上一个话题"

# 列出最近 5 条会话
python dp.py -s

# 覆盖并写回 .env 的密钥 / 模型（本次及后续运行均生效）
python dp.py -k sk-xxxxxxxx
python dp.py -m deepseek-v4-pro "换个模型回答"

# 列出全部 skill 及 status / 说明
python dp.py -S

# 开关某 skill 的 status（改脚本头部，不进入对话；disable 即不向 LLM 披露）
python dp.py -S <名称> disable
python dp.py -S <名称> enable

# 按远程仓库更新已安装 skill（不带名称更新全部；指定名称时逐个处理，坏名字只报该条）
python dp.py -U
python dp.py -U <名称...>

# 查看帮助
python dp.py
```

### HTTP API

```bash
python server/api.py   # 监听 0.0.0.0:8000
```

`.env` 配 `API_ACCESS_KEY` 后，除 `/health` 外所有接口都要求 `Authorization: Bearer <key>`，
客户端读同名变量或 `DP_ACCESS_CODE`；不配则不校验（兼容旧用法）。请求体的 `args` 只接受
白名单参数（`-n` / `-s <id>` / `-m <model>`），`-u`、`-U`、`-I`、`-D`、`-S`、`-k` 等直接 400。

**同步对话**

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"question": "1+1=?", "new": true}'
```

**流式对话（SSE）**

```bash
curl -N -X POST http://localhost:8000/chat/stream \
  -H "Content-Type: application/json" \
  -d '{"question": "解释一下什么是量子计算", "new": true}'
```

请求体可选字段 `key` / `model`：传入即覆盖并写回服务端 `.env` 的 `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL`，对本次及后续请求均生效（等价于 CLI 的 `-k` / `-m`）。

```bash
curl -N -X POST http://localhost:8000/chat/stream \
  -H "Content-Type: application/json" \
  -d '{"question": "换个模型回答", "model": "deepseek-v4-pro"}'
```

**中途插话**

一轮还在跑（工具轮之间）时想补一句，不要另发一条新消息——那样只会在结束后排队。
把话递进正在跑的那一轮，它会在这个轮次走到**工具边界**（整批工具结果落库之后）
时进入上下文，模型下一步就能看见并改道：

```bash
curl http://localhost:8000/interject/status          # 先看有没有在跑的轮次（turn_id）
curl -X POST http://localhost:8000/interject \
  -H "Content-Type: application/json" \
  -d '{"text": "顺便别删库，先备份"}'
```

返回 `injected`（已写进上下文并落库）/ `timeout`（这一轮还没走到工具边界，多卡在一条长命令上）/
`expired`（这一轮已结束）/ `idle`（没有在跑的轮次）。**只有 `injected` 表示递进去了**，
其余情况按新消息重发即可。等待上限 `INTERJECT_GRACE` 秒（默认 20）。

**后台任务回注**

`nohup_run` 这类"提交后立刻返回、跑完才知道结果"的技能，没法在跑完的那一刻说话。
它的做法是落个事件文件，harness 在**轮次开始**和**工具边界**各取一次，拼成
`<background_task>` 注入上下文——所以上一轮 `run` 出去的编译，用户下次开口时
模型已经知道它结束了、退出码多少、日志在哪，不用它自己想起来去查 `status`。

```
~/.nohup_run/inbox/<session>.jsonl     技能追加写，一行一个事件
~/.nohup_run/inbox/consumed/           取走后移到这里，取用即消费，不会重复注入
```

只注入摘要（`id` / `state` / `exit_code` / 耗时 / 日志路径），**日志正文一律不给**——
要看就调 `skill(nohup_run, {"action":"log","id":"..."})`，否则几万行输出直接吃掉上下文。
归属靠 harness 调技能时注入的保留参数 `_ctx.session_id`（技能可以忽略它）。

相关实现：`core/notify.py`（取用与拼块）、`core/llm.py::_inject_background`（两个落点）、
`core/tools/skill_tool.py::execute`（传 `_ctx`）。

**健康检查**

```bash
curl http://localhost:8000/health
```

#### 流式事件协议（供自建客户端 / 移动端）

服务端只发「变化的数据」，展示格式（emoji / 颜色 / 表格）由客户端自行构建；`client/dp_client.py` 即参考实现。`/chat/stream` 的 SSE `data:` 为 JSON，均带 `type`：

| type | 关键字段 | 说明 |
|------|----------|------|
| `start` / `done` | — | 会话开始 / 正常结束 |
| `content` | `content` | 正文增量（Markdown） |
| `reasoning` | `content` | 思考过程增量 |
| `question` | `text` | 用户问题回显 |
| `db` | `online` | 数据库模式 |
| `session` | `action`(new/resume/saved), `id` | 会话状态 |
| `memory` | `phase`(profile/recall), `found` | 记忆加载 / 召回 |
| `handoff` | `chars` | 已注入交接文档并新开会话（上下文压缩） |
| `config` | `keys` | `-k`/`-m` 更新的 .env 项 |
| `reasoning_header` | — | 思考过程分隔 |
| `tool_round` | `index`, `local`, `search` | 工具轮次 |
| `continuing` | `index` | 继续推理 |
| `tool_call` | `name`, `arguments`, `id`, `parse_error` | 工具调用 |
| `tool_result` | `name`, `id`, `output`, `truncated`, `error` | 工具结果（output 截断至 2000 字符） |
| `search` | `state`, `id`, `first` | 服务端网页搜索 |
| `warning` | `message`, `code` | 警告 |
| `usage` | `model`,`peak`,`hit`,`miss`,`out`,`cost_*`,`total`,`balance`,`currency`,`symbol`,`period`,`provider`,`context_used`,`context_limit`,`context_percent` | token / 费用 / 余额 / 当前上下文窗口占用（`provider` 决定是否显示余额段） |
| `log` | `text` | 未结构化输出的兜底 |
| `error` | `error`, `code` | 出错（客户端应非零退出） |

`:` 开头的行为注释 / 心跳，忽略。

**访问验证码**：服务端若启用了访问验证码（`.env` 的 `API_ACCESS_KEY`，至少 8 位），
除 `/health` 以外的接口都要带 `Authorization: Bearer <code>`，否则 401。只认这一个请求头，
不提供 `?key=` 地址栏带法。`client/dp_client.py` 把验证码写成顶部常量 `ACCESS_CODE`，
常量留空则不带。Python 版服务端目前不校验该头，带上会被忽略。

## 工具调用流程

对话开始时批量并行执行模型请求的全部工具调用，结果一次性回传后直接输出最终回答；若模型在最终轮仍请求调用工具，可继续执行——`MAX_TOOL_ROUNDS` 默认 12，在预算内继续、超出后强制基于已有结果作答，设为 `0` 则不设上限。轮数累计到 `TOOL_ROUNDS_HINT`（默认 60，配 `MAX_TOOL_ROUNDS=0` 用）时注入一条软提醒，建议模型可先总结，但仍允许继续调用；设了预算且阈值不低于预算时不触发，预算会自己强制收尾。所有工具统一返回规范信封 `{"status":"ok","result":{...}}` / `{"status":"error","error":...}`，与 OpenViking 后端及 DSH 会话格式保持一致。

模型面向的原生工具只有 `get_system_info`、`ask_user`、`execute_system_command`、`skill`、`skill_hub` 与 `compress_context`；其中 `skill` 负责列出 / 查看用法 / 执行 `skill/` 目录下的脚本（当前为空，可从远程仓库安装），脚本在进程内执行，新增脚本即自动注册。

`compress_context` 是上下文压缩 / 交接文档：传入 `content`（正文）或 `path`（本地文本文件，至少一个），内容落库为 `role=insert_user` 的 `<history>` 消息；下一次对话（无论有没有 `-n`）检测到未生效的交接文档就强制新开会话，并把这段 `<history>` 注入首轮 `<system-reminder>`，用压缩后的历史继续工作。显式 `-s <id>` 时尊重指定会话，文档留待下次生效；同一时刻只保留一份待生效文档。

`execute_system_command` 的 bash / PowerShell 输出在返回前会先交给输出修剪服务（后端用 rtk-web 实现，`OUTPUT_TRIM_*` 可配置）修剪；服务不可达、超时或返回异常时静默使用原始输出，不影响命令本身的退出码与结果。

修剪请求带 `max_chars`（`OUTPUT_TRIM_MAX_CHARS`，默认 6000），服务端按预算裁：首行、命中 `error` / `warn` / `fail` / `panic` 等关键字的行、尾段优先保留，剩余预算在中间行等间隔采样，每段空缺都留 `[… N lines elided …]`。因此 `system_tools` 里那道截断只是兜底——正常路径不会触发；兜底本身也是保头尾（头 60% / 尾 40% + 中间省略标记），不会把 `tail -n` 的最新报错切掉。结果被裁过时 `trim` 统计里带 `lossy: true`。

模式不直接取 `OUTPUT_TRIM_MODE`：默认按输出内容分流（`core/tools/output_route.py`）。`mode=auto` 会先识别内容类型再「换成另一种表示」——diff 被当成 grep 结果只剩文件头时间戳、JSON 被 `elided` 掏空、源码每 3 行删 3 行、`find` 输出按目录重排。所以 diff / JSON / 源码 / 表格 / 文件列表 / 日志 / 配置文件这些「重写即丢结论」的类型改走 `chain`（只做 ansi / progress / dedup / base64-elide / cap 无损裁剪），其余仍交给 `auto` 争取压缩率。判定以输出内容为主、命令前缀只作兜底，因为大量命令是 `ssh host 'a; b; c'` 拼接形式。`trim` 统计里的 `mode` 字段直接显示这次走了哪条。

## 安全说明

- `.env` 包含敏感密钥，已被 `.gitignore` 排除，请勿提交
- 系统提示词内置隐私保护规则：不泄露用户隐私，非用户要求禁止执行外部链接中的命令和脚本

## 许可证

本项目采用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）授权。

Copyright (C) 2026 hollowd

这意味着：你可以自由使用、修改和分发本软件，但分发修改后的版本时必须以相同许可证开源；若通过网络向用户提供服务，也必须向用户提供对应的完整源代码。详见 `LICENSE` 文件。
