# shell-tool 项目说明

> 涉及 shell-tool 的代码阅读、修改、调试、部署、排查，先读本文件，再按需查看源码。

## 1. 项目定位

基于 DeepSeek / OpenAI 兼容网关的流式命令行 AI 助手：

- 原生工具：系统信息、命令执行、skill 分发、远程 skill 安装、上下文压缩（交接文档）
- 能力扩展全部下沉到 `skill/` 目录脚本（可从远程仓库安装）
- 会话持久化（本地 SQLite 为唯一读写源，MySQL 幂等镜像）
- OpenViking 记忆注入 / 抓取（可选）
- CLI + Flask HTTP API（同步 / SSE 流式）

## 2. 位置与远端

- 本地工作副本：`C:\Users\liuch\Documents\Default Project\shell-tool`
- 用户配置目录（部署后）：`~/.config/shell-tool/` —— `.env`、`data/`、`skill/` 都在这里
  （`SHELL_TOOL_HOME` 可覆盖；未部署时回落到仓库目录，保持旧的开发用法）
- 快捷命令 `ai`：`deploy.py` 生成到 `~/.local/bin`（Windows 为 `ai.cmd`）
- Gitea（内网，日常推送）：`http://192.168.30.181:3000/hollow/shell-tool.git`，remote 名 `gitea`
- GitHub（外网）：`https://github.com/abc12524/shell-tool.git`，remote 名 `origin`
- 分支：`main`；注意 `main` 仍跟踪 `origin/main`，但新提交可能只推了 gitea，GitHub 可能落后
- 许可证：AGPL-3.0，网络提供服务也需提供源码

## 3. 目录与职责

```
shell-tool/
├── dp.py                  # CLI 入口（sys.exit(core.main.main())）
├── deploy.py              # 部署：生成 ai 启动器 + 配置/data/skill 落到 ~/.config/shell-tool
├── core/
│   ├── config.py          # .env 加载、配置目录解析（SHELL_TOOL_HOME）与全局常量
│   ├── db.py              # 会话/消息：SQLite 唯一读写源 + MySQL 幂等同步
│   ├── llm.py             # 双协议流式调用 + 工具循环 + usage 归一化
│   ├── main.py            # 参数解析（Options）、会话选择、记忆注入、system prompt、库入口 run()
│   ├── recall.py          # OpenViking 召回/抓取（与 skill 无关）
│   ├── events.py          # 语义事件（CLI 渲染 / API JSON）
│   ├── billing.py         # 费用/峰谷/余额
│   ├── console.py         # Rich 控制台输出
│   └── tools/
│       ├── __init__.py    # 原生工具 schema（静态）+ 分发器 + 并发执行
│       ├── system_tools.py
│       ├── skill_tool.py  # skill 扫描注册 / 路由 / 执行 / status
│       ├── skill_hub.py   # 远程仓库 list / install / remove
│       └── handoff.py     # compress_context：交接文档落库（下次对话强制新会话并注入）
├── skill/                 # 技能目录（默认空，从远程安装；部署后读取 ~/.config/shell-tool/skill）
├── server/api.py          # Flask：/chat、/chat/stream、/health
├── client/dp_client.py    # SSE 参考客户端
├── data/                  # 仓库内的默认库/缓存（部署后实际使用 ~/.config/shell-tool/data）
├── .env / .env.example
└── requirements.txt
```

## 4. 运行方式

```bash
python deploy.py                      # 部署一次：生成 ~/.local/bin/ai，配置/data/skill 落到 ~/.config/shell-tool
ai "问题"                            # 部署后的快捷命令（等价 python dp.py "问题"）
python dp.py "问题"                  # 默认复用最近活跃会话
python dp.py -n "问题"               # 终结当前会话并新开
python dp.py -s                      # 最近 5 条会话
python dp.py -s <id> "问题"          # 继续指定会话
python dp.py -S                      # 列出 skill 及 status
python dp.py -S <名称> enable|disable
python dp.py -I [名称...]            # 列远程 / 安装（可多个；名称不完整则按前缀搜索）
python dp.py -D <名称...>            # 删除本地 skill 文件夹
python dp.py -k <key> / -m <model>   # 覆盖并写回 .env
python server/api.py                 # 0.0.0.0:8000
```

配置目录解析顺序：`SHELL_TOOL_HOME` > `~/.config/shell-tool`（存在 `.env` 时）> 仓库目录。
部署后 `.env`、`data/`、`skill/` 都在前者，`ai` 启动器在 `~/.local/bin`（Windows 为 `ai.cmd`，
`deploy.py` 自动写用户 PATH）；`SHELL_TOOL_REPO` / `SHELL_TOOL_PYTHON` 可分别覆盖仓库与解释器。

HTTP：`POST /chat`（同步）、`POST /chat/stream`（SSE）、`GET /health`。请求体可选
`new` / `key` / `model` / `args`；服务端为每次请求启动 `dp.py` 子进程（`DP_API_MODE=1`），
stdout 一行一个 JSON 事件，API 只把 `t` 改名为 `type` 后转发。

### 库入口（进程内调用，不需要子进程）

```python
from core.main import Options, run, run_async

code = run(Options(question="你好"))                       # 复用最近会话，返回退出码
run(Options(question="你好", new=True))                    # 新开会话
run(Options(list_sessions=True))                           # 等价 dp.py -s
run(Options(question="你好"), api_mode=True, stream=buf)   # 事件流写入 buf（一行一 JSON）
await run_async(Options(question="你好"), api_mode=True)   # 已在事件循环里时用这个
```

- `main(argv=None) -> int` / `run() -> int` **不调用 sys.exit**，退出码靠返回值；
  辅助函数的致命错误抛 `core.main.ExitCode(code)`，由 run/run_async 统一转成返回值。
- 输出模式按**调用时**判定：`run(..., api_mode=True, stream=buf)` 只在本调用期间生效
  （内部用 `console.output_mode()` 上下文，退出即恢复）；没显式指定时读环境变量
  `DP_API_MODE`（spawn 老路径不变）。`console.api_mode()` 取代了旧的 `console._API_MODE`
  常量（旧名仍可用，但取到的是实时值）。
- 模式与目标流存在 **contextvar** 里，不占进程全局：同一进程内两个调用重叠也各写自己的流，
  不会串内容。代价是 `run_in_executor` 起的线程不继承它（当前工具事件都在协程里发）。
- 不给 `stream` 时事件写当前 `sys.stdout`（`redirect_stdout` / pytest `capsys` 能捕获）；
  只有 spawn 模式下 `sys.stdout` 已被换成 `_DiagStream` 时才回退到进程原始 stdout。
- 进程内 `api_mode=True` 时 `say()` 直接发 `log` 事件、不打印，避免提示落到服务控制台。
- `run()` 内部用 `asyncio.run()`，不能在已有事件循环里直接调用（用 `run_async()`）。
- 回归测试：`python -m unittest discover -s tests -t . -v`（纯标准库，17 项）。

## 5. 模型可见的工具

| 工具 | 作用 |
|---|---|
| `get_system_info` | OS / 版本 / 架构 |
| `execute_system_command` | 执行系统命令（Windows PowerShell/CMD、Linux/macOS bash）；输出先经 rtk-web 修剪，服务异常回退原文 |
| `skill` | 统一分发：`all=true` 列表；`skill=名称` 看用法；`skill=名称` + `arguments` 执行 |
| `skill_hub` | 远程仓库：`action=list/install/remove` + `name` |
| `compress_context` | 上下文压缩 / 交接文档：`content`（正文）与 `path`（本地文件）至少一个；落库为 `insert_user` 的 `<history>` 消息，下一次对话强制新开会话并注入该文档（见 §7.1） |
| `web_search` | 仅在 `DEEPSEEK_API_TYPE=responses` 且 `LLM_WEB_SEARCH=true` 时追加 |

工具结果统一信封：`{"status":"ok","result":{...}}` / `{"status":"error","error":"...","code":"..."}`
（`core/tools/envelope.py`）。需要会话上下文的工具单独登记在 `TOOL_FUNCTIONS_CTX`
（handler 签名 `(arguments, ctx)`，`ctx={'session_id': ...}`），其余仍是 `TOOL_FUNCTIONS`。

## 6. skill 机制

- 布局：`skill/<名称>/skill.py`（文件夹名 = skill 名）；助手模块以 `_` 开头、用相对导入；配置放同目录 `config.json`（只提交 `config.example.json`）。
- 头部（文件最前连续 `#`）：
  ```python
  # skill: my_skill
  # description: 一句话说明
  # status: enable | disable      # 可选，必须在 usage 之前
  # usage:
  #   ...
  ```
- 入口必须定义模块级 `def run(arguments: dict) -> str | dict`；进程内执行；顶层不要有副作用。
- 注册表：`skill_tool._scan()` 扫描目录，按 `(mtime,size)` 缓存到 `data/skill_registry.json`；`reload_registry()` 在安装/卸载后热刷新并清理 `skill.*` 模块缓存。
- `status=disable`：不进入会话 skill 名单（不向模型曝光），但仍保留在注册表，可按名称查看/执行。
- 安装/卸载：`skill_hub.install()` / `remove()`，下载即信任其代码（进程内执行）。

详细规范见 `skill/README.md`；技能来源见 `SHELL-SKILLS.md`。

## 7. 会话与存储

- 本地 SQLite 始终是唯一读写源，默认 `data/shell_tool.db`（`DB_ONLINE` 只控制是否镜像到 MySQL）。
- MySQL 为幂等镜像：消息有全局唯一 `uid` + `synced` 标记，失败下次重试。
- 默认复用最近活跃会话；`-n` 关闭当前活跃会话并新建；`-s <id>` 可继续历史会话。
- system prompt 不入库，每次进程启动重建；会话历史按 `id` 升序加载。

### 7.1 对话交接 / 上下文压缩（compress_context）

- 模型调用 `compress_context`（原生工具，`core/tools/handoff.py`）把当前工作整理成交接文档；
  `content` 正文与 `path` 本地文件至少提供一个（文件按 UTF-8 读取，正文上限 60000 字符，
  超限截断保头并加标记）。
- 落库形态：`chat_messages` 中一条 `role=insert_user` 的消息，内容为
  `<history>\n…\n</history>`（`db.save_handoff`）。同一时刻只保留**一份**待生效文档
  （新提交会把旧的标记为失效）。它随会话入库、默认镜像 MySQL，但 OV 抓取/召回会跳过。
- 生效规则：下一次对话启动时 `db.pending_handoff()` 检测未生效的 `<history>`：
  - 无论用户有没有加 `-n`，都强制**新开会话**（关闭当前活跃会话 → 新建，`resolve_session(force_new=True)`）；
  - 该 `<history>` 作为第一个注入块，与 user_turn / skill 名单 / OV / user_tips 合并进首轮的
    `<system-reminder>`（顺序：user_turn → history → skill 名单 → OV → user_tips）；
  - 注入后 `db.apply_handoff()` 记入 `handoff_applied` 表（`applied_session`），此后不再参与检测；
  - 用户显式 `-s <id>` 时尊重其选择：本轮不注入、文档保持待生效（终端给一行提示）；
  - 没有交接文档时，会话行为与之前完全一致。
- 检测用 `substr(content,1,N)` 前缀匹配（不用 LIKE），与 `has_message_with_prefix` 同风格；
  `handoff_applied` 只存本地 SQLite（不镜像 MySQL），属瞬时状态。

## 8. 前缀缓存设计（重要，改动前必读）

目标：同一会话内，即使安装/删除/改名 skill，也不改变已发送前缀，从而持续命中 DeepSeek 前缀缓存。

- **工具 schema 完全静态**：`core/tools/__init__.py` 的 `TOOLS` 不含任何 skill 名称/说明；
  运行时列表只走 `skill(all=true)`（实时读 `REGISTRY`）。
- **系统提示词静态**：`core/main.py:build_system_prompt()` 只含固定规则，不列 skill。
- **技能名单**：`core/main.py:build_skill_block()` 生成 `<available_skills>` 块，条目格式
  `` - `名称`: 说明 ``；首轮全量、之后只补**新增** skill（删除/禁用不处理）。已声明项由
  `announced_skill_names()` 扫描历史注入消息中的 `<available_skills>` 得出，resume 原样复用。
- **消息顺序**：system（每次进程重建，不入库）→ 用户消息 → 一条合并的上下文注入消息
  （`<system-reminder>` 内依次 user_turn → skill 名单 → OV profile / 召回 → user_tips）。
  所有注入块由 `inject_turn_context()` 合并成**同一条**消息，不再拆成多条；
  OpenViking 内容包 `<available_openviking>`（`core/recall.py:openviking_block`），
  user_tips 包 `<user_tips>`。消息不进入 OpenViking 抓取。
- **user_turn**：每个用户问题之后注入一次「这是第 N 轮对话」（`db.count_user_turns` 计数，
  不含 `insert_user` 合成注入），与其余注入块合并入库。
- **user_tips**：`.env` 的 `user_tips`（`core/config.py:USER_TIPS`），每会话只注入一次，
  通过扫描历史注入消息里的 `<user_tips>` 去重；改内容只影响新会话。
- **运行时警告**：工具轮预算耗尽时的提示由 `core/llm.py:FORCE_FINAL_WARNING` 生成，
  包在 `<system-reminder><user_warning>` 内，正常入库并随历史重放；文案限定「本轮」，
  避免过期指令影响后续轮次。
- **只追加、不重排**：任何新内容只能追加到历史尾部；不要在历史中间插入、不要每轮重算名单。
- 会话内新增 skill 不会自动出现在名单里，模型可用 `skill(all=true)` 获取最新；
  `-S enable/disable` 也只对**新会话**生效。
- 调试：`DEBUG_SEND_SEQ=1` 打印每条输入消息的 `role:md5`；usage 里看
  `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`（`core/llm.py` 归一化）。

### 8.1 会话上下文注入（2026-10 调整）

- 每轮用户消息之后只写**一条** `<system-reminder>`，内部顺序：
  `<user_turn>`（第 N 轮）→（若本轮有新会话交接）`<history>` →
  skill 名单（`<available_skills>`，首轮全量/之后增量）→
  OV（`<available_openviking>`，profile + question 召回）→ `<user_tips>`（每会话一次）。
- 这些消息统一用 `db.INSERT_USER_ROLE`：正常入库、resume 复用，但 OV 抓取与召回 query
  会自动跳过（不污染记忆、不产生检索自反馈）。
- 工具轮耗尽：`<user_warning>` 正常入库并随历史重放（文案限定「本轮」）；终端不再打印该
  警告（`ev_warning(..., silent=True)`），API 模式仍发送 `warning` 事件。
- OV 召回不再附加「自动检索的候选记忆…」边界说明，边界由标签承担；`RECALL_MARKER`
  为 `## 相关记忆`（无图标）。
- step 召回发生在工具轮内部，无法并入开头那条，仍是独立的
  `<system-reminder><available_openviking>` 消息。

## 9. 关键配置（.env）

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 模型接入 |
| `DEEPSEEK_API_TYPE` | `responses`（官方，默认）/ `chat`（OpenAI 兼容网关） |
| `LLM_PROVIDER` | `deepseek` / `opencode-go`，留空按 base_url 推断 |
| `LLM_SESSION_HEADER` / `LLM_USER_AGENT` | 会话头 / UA（OpenCode Go 建议设置） |
| `MAX_TOOL_ROUNDS` | 工具轮预算，默认 12（`0`=不限制） |
| `CONTEXT_WINDOW_TOKENS` | 模型上下文窗口（默认 1,000,000），用于当前占用显示与压缩水位 |
| `CONTEXT_COMPACT_THRESHOLD` | 当前窗口达到该比例时注入 `insert_user` 压缩提醒，默认 0.30；0=关闭 |
| `CONTEXT_COMPACT_REPEAT_STEP` | 未压缩时再涨多少才重复提醒，默认 0.10 |
| `LLM_WEB_SEARCH` | 服务端 web_search（仅 responses） |
| `OUTPUT_TRIM_ENABLED` | 命令输出是否经输出修剪服务修剪，默认 true；失败自动回退原文 |
| `OUTPUT_TRIM_HOST` / `OUTPUT_TRIM_PORT` | 输出修剪服务地址（后端 rtk-web），必须在 .env 配置；留空跳过修剪 |
| `OUTPUT_TRIM_MODE` / `OUTPUT_TRIM_FORMAT` | 压缩模式（auto/chain）/ 请求格式（默认 term） |
| `OUTPUT_TRIM_TIMEOUT` / `OUTPUT_TRIM_RETRY_SECONDS` | 请求超时（默认 10s）/ 失败熔断（默认 60s） |
| `BALANCE_URL` | 余额查询地址：留空用 `DEEPSEEK_API_KEY` 查官方 `/user/balance`（默认）；配置后作为基址自动拼 `/api/balance`（如 `https://192.168.30.181:8083/`，无需 Key；OpenCode Go 不显示余额） |
| `DB_ONLINE` / `SQLITE_DB_PATH` / `MYSQL_*` | 存储 |
| `OPENVIKING_URL/KEY/USER` | 记忆服务 |
| `OV_INJECT` | `off/question/step/both`，自动召回时机 |
| `OV_PROFILE` / `OV_CAPTURE` | 会话档案注入 / 对话抓取 |
| `user_tips` | 自定义提示（每会话一次，合并进每轮 system-reminder 的 `<user_tips>`） |
| `DEBUG_SEND_SEQ` | 打印发送序列 hash |
| `SKILL_HUB_TYPE/BASE/REPO/BRANCH/TOKEN` | 远程技能仓库 |

`.env` 含密钥且已在 `.gitignore`，严禁提交。

## 10. 开发约定与雷区

- 全局规则：不要自行编译、不要运行测试，除非用户明确要求。
- 改缓存相关逻辑时，先确认三件事：工具 schema 不含动态文本、system prompt 不含动态文本、历史只追加。
- skill 脚本是进程内执行，安装来源必须可信；不要提交真实 `config.json`。
- 推送默认 gitea；推 GitHub 前先问用户（当前 `origin` 可能落后）。
- 工具调用是并发无屏障（`asyncio` + `to_thread`），处理器必须可重入、不要依赖调用顺序。
- API 模式下 stdout 是模型正文/事件，诊断输出应走 stderr。

## 11. 性能审计与优化方案（2026-12）

> 基于真实代码、真实 SQLite、真实网关往返和 Windows 运行环境。结论不是“Python 算得慢”，
> 而是模型轮次、上下文重放、进程模型和外部固定延迟共同支配端到端体验。

### 11.1 结论先行

- **全局端到端 100 倍不可达**：当前模型/网关下，单轮简单问答最短约 1.0–1.7s，
  生产“工具结果 → 下一轮 assistant”中位数 4s、P90 11s。当前简单 SSE 约 2.9s，
  把所有本地开销清零也只能到 2–3 倍，不能到 100 倍。
- **局部 100 倍可达**：真实 user 消息中约 42.4% 是固定简单意图（hello / 当前时间 /
  温湿度 / 天气 / 系统版本 / 测试回复）。这些请求可走确定性快路径，不必进 LLM。
- **长会话 20–50 倍 token 降幅可达**：最大真实会话 91 次 assistant 调用、105 个工具结果，
  最终上下文约 392KB，但累计发送输入约 19.16M 字符，放大 48.9 倍。
- **真正的 100 倍只能来自少调用模型**：确定性技能/工作流、上下文外置、减少工具轮次；
  单纯 Python 微优化无法达成。

### 11.2 实测基线（本机 / 当前网关）

| 项 | 实测 |
|---|---:|
| `python dp.py -h` | 410–430ms |
| `python -c pass` | 40–50ms |
| `import core.main` | 约 370ms |
| SQLite 单查询 | 0.01ms 级 |
| 加载 204 条最大会话消息 | 7.2ms |
| skill 扫描 16 个 | 0.75ms |
| 同样一句 OK，完整工具 schema | 1,636 input tokens，1.55s 首事件 / 1.91s 总 |
| 同样一句 OK，无工具 | 39 input tokens，1.05s 总 |
| 压缩工具 description、保留全部参数 | 1,225 input tokens（−25%） |
| 最大会话一次完整请求 | 78,573 input tokens、288,864 字符、7.04s 响应头 |
| 生产 `tool_result → next assistant` | 中位 4s、P90 11s、最大 54s（280 样本） |
| OV question 召回 | 440–690ms |
| OV 用完整历史做 query | 1.10–1.30s |
| 余额查询 | 223–363ms |
| `execute_system_command("echo hi")` | 339–454ms |
| 纯 `powershell -Command` | 239–259ms |
| 4MiB 管道 `read(1)` vs `read(64KiB)` | 3,504ms vs 40ms（约 87 倍） |
| 4 路并发 `/chat/stream` | 单路 2.94s，4 路墙钟 5.06s（约 2.3 倍吞吐） |

真实 SSE 账本（一次简单请求）：

```text
start 12ms → 子进程/DB 371ms → OV 召回 844ms → 首 token 2,134ms
→ 余额 2,424ms → done 2,470ms → 连接关闭 2,942ms
```

### 11.3 根因

1. `server/api.py` 每请求 `Popen` 一个 `dp.py`，固定付 0.37s 导入成本；
   正常结束后还可能走 `taskkill` 回收，实测已退出子进程仍需 170–190ms。
2. `server/api.py` 的 `pump_stdout` 使用 `os.read(fd, 1)`，吞吐基准差 87 倍。
3. 工具 schema 约 3,800 字符，`ask_user` 单项约 1,879 字符；极短问题也被抬到 1,636 input tokens。
4. 全量重放 + 长工具链使累计输入呈 O(n²)：最大会话累计 19.16M 字符，最终上下文只有 392KB。
5. OV 余额、PowerShell 启动是同步固定尾延迟；`OV_INJECT=step/both` 用全历史查询还会每轮多 1s+。
6. 工具轮次以单调用为主：304 个工具轮中 212 轮只发 1 个调用；411 次调用里 57 次是重复调用。
7. `ai` 实际解析到 `C:\Windows\System32\ai.bat`，执行的是 Desktop 副本而非 Documents 工作副本；
   优化前必须统一执行路径，否则基准不可信。

### 11.4 优化路线与收益评估

| 优先级 | 方案 | 预计收益 | 风险控制 |
|---|---|---|---|
| P0 | 统一 `ai` 执行路径；usage/阶段耗时落日志 | 可验证性 | 先修部署漂移，再做 A/B |
| P1 | 余额并发预取 + TTL 缓存；OV 超时/精简 query；`requests.Session` | 每轮省 0.4–0.8s | 显示延迟不影响回答；召回质量 A/B |
| P1 | API chunked 读取、正常退出不 taskkill、worker 池替代每请求进程 | 简单请求 2.9s→1.8–2.1s；吞吐 1.5–2x | 保留进程隔离和超时杀树 |
| P2 | 确定性快路径 + 常驻 daemon：hello/时间/温湿度/天气/系统版本 | 约 42.4% 请求 10–60ms，局部 50–290x | 只做精确/别名匹配，歧义回退 LLM |
| P2 | 工具 description 压缩，保留全部参数结构 | input tokens −25% | 选工具准确率 A/B |
| P2 | 增量派发工具：function_call 参数完整即执行 | 单工具轮可提前约 310ms | 依赖工具仍串行 |
| P3 | 工具结果 artifact 外置 + 自动交接 + 旧 reasoning/调用参数裁剪 | 长会话累计 token 20–50x，墙钟 2–4x | 原文永久可检索，A/B 任务成功率 |
| P3 | 受控持久 PowerShell / runspace | 每条命令 340ms→10–30ms（10–30x） | 状态隔离、超时、并发单独验证 |

### 11.5 验证方法

- 正确性：现有 74 项单测全过；新增双协议 golden payload、工具 schema 等价、
  快路径精确匹配/回退、artifact 取回一致性、OV/trim/MySQL 故障降级测试。
- 回放：录制真实 Responses SSE + 工具结果 + OV/余额响应，用 fake gateway 重放，
  区分代码收益与网关波动。
- 性能：每项优化单独 A/B ≥30 次，报告 p50/p95 首 token、总墙钟、
  input/output/cached tokens、工具轮数、fallback 率、并发 1/4/16 吞吐、worker RSS/CPU。
- 验收：固定意图精确集 100% 正确；长会话任务成功率不低于 baseline；
  任何无法证明“不牺牲功能/正确性”的优化不得合入。

### 11.6 已落地：上下文水位与压缩提醒（2026-12）

- `core/context_window.py`：统一计算当前窗口 `prompt_tokens + completion_tokens
  + 未发送新增消息估算`，提供展示格式、阈值判断、提醒文本。
- `core/config.py` / `.env.example`：新增 `CONTEXT_WINDOW_TOKENS`（默认 1,000,000）、
  `CONTEXT_COMPACT_THRESHOLD`（默认 0.30）、`CONTEXT_COMPACT_REPEAT_STEP`（默认 0.10）。
- `core/llm.py`：每次模型响应后更新最新窗口水位；达到阈值时复用现有
  `db.INSERT_USER_ROLE` / `<system-reminder><context_budget>` 注入提醒，
  提示模型调用 `compress_context`；同一水位带只提醒一次，再涨 10% 才重复。
- `core/main.py` / `core/events.py` / `client/dp_client.py`：usage 事件新增
  `context_used`、`context_limit`、`context_percent`，终端用量尾部显示
  `📚 上下文 123,456 / 1,000,000 (12.3%)`。
- 测试：`tests/test_context_window.py` 覆盖快照、格式化、阈值滞回、
  最新请求口径与 `insert_user` 落库；完整测试 74 项通过。

### 11.7 明确不做

- 不把 JSON/DB/事件渲染微优化当主线（实测都是 0.01–7ms 量级）。
- 不为省 schema 直接删除 `ask_user` 等现有功能；只压缩文案并做准确率 A/B。
- 不承诺全局 100 倍；只在可测指标上承诺局部收益。
- 不在没有 artifact/原文可追溯机制时做激进摘要。

