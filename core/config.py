#!/usr/bin/env python3
"""全局配置：环境变量加载 + 常量"""
import os
import shutil

from dotenv import load_dotenv

# core/ 目录（本文件所在目录）
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 项目根目录（core 的上一级，用于定位代码、模板与文档）
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)

# ===== 用户配置目录（.env / data/ / skill/ 的落点）=====
# 优先级：SHELL_TOOL_HOME 环境变量 > ~/.config/shell-tool（deploy.py 部署后存在 .env）
#         > 项目根目录（未部署，或直接在仓库里开发）
DEFAULT_USER_HOME = os.path.join(os.path.expanduser('~'), '.config', 'shell-tool')


def _resolve_config_home():
    override = (os.environ.get('SHELL_TOOL_HOME', '') or '').strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if os.path.isfile(os.path.join(DEFAULT_USER_HOME, '.env')):
        return DEFAULT_USER_HOME
    return PROJECT_ROOT


CONFIG_HOME = _resolve_config_home()
# .env 文件路径（-k/-m 等运行时覆盖写回此处）；缺失时从模板复制
ENV_PATH = os.path.join(CONFIG_HOME, '.env')
ENV_EXAMPLE_PATH = os.path.join(PROJECT_ROOT, '.env.example')
# 可变数据目录（SQLite 库、skill 注册表缓存）
DATA_DIR = os.path.join(CONFIG_HOME, 'data')
# skill 目录；SKILL_BASE 是 skill 包的导入根（import skill.<名称>.skill）
SKILL_DIR = os.path.join(CONFIG_HOME, 'skill')
SKILL_BASE = CONFIG_HOME
# 需要会话上下文的 skill：只有这些会收到保留参数 `_ctx`（SKILL_CTX_SKILLS，逗号分隔，
# 默认 nohup_run）。其余技能拿到的 arguments 与模型发来的完全一致——严格校验参数名
# 的技能（如 edit）不会被多出来的键判成未知参数。
SKILL_CTX_SKILLS = tuple(
    s.strip()
    for s in (os.environ.get('SKILL_CTX_SKILLS') or 'nohup_run').split(',')
    if s.strip()
)
for _dir in (CONFIG_HOME, DATA_DIR, SKILL_DIR):
    try:
        os.makedirs(_dir, exist_ok=True)
    except OSError:
        pass
if not os.path.exists(ENV_PATH) and os.path.exists(ENV_EXAMPLE_PATH):
    shutil.copyfile(ENV_EXAMPLE_PATH, ENV_PATH)

load_dotenv(ENV_PATH)

# ===== LLM =====
DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DEEPSEEK_BASE_URL = os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')
DEEPSEEK_MODEL = os.environ.get('DEEPSEEK_MODEL', 'deepseek-v4-flash')

# 接入方式（协议）：
#   responses = DeepSeek 官方 Responses API（默认；支持服务端内置 web_search）
#   chat      = OpenAI 兼容 Chat Completions API（OpenCode Zen / OpenCode Go 等网关）
DEEPSEEK_API_TYPE = (os.environ.get('DEEPSEEK_API_TYPE', '') or 'responses').strip().lower()


def _infer_provider(base_url):
    """按 base_url 推断服务商：
    OpenCode Go（/zen/go/v1）→ opencode-go；Command Code 代理（api.commandcode.ai/provider）→ commandcode；其余 → deepseek"""
    u = (base_url or '').lower()
    if 'opencode.ai' in u and '/go' in u:
        return 'opencode-go'
    if 'commandcode.ai' in u:
        return 'commandcode'
    return 'deepseek'


# 服务商标识（用于计费/峰谷/余额策略、会话头默认值）：deepseek / opencode-go / commandcode；
# 留空按 base_url 自动推断
LLM_PROVIDER = ((os.environ.get('LLM_PROVIDER', '') or '').strip().lower()
                or _infer_provider(DEEPSEEK_BASE_URL))
if LLM_PROVIDER == 'command-code':
    LLM_PROVIDER = 'commandcode'

# 会话标识请求头：OpenCode Go 建议每个会话稳定携带（提升路由与前缀缓存命中）；
# Command Code Provider API 要求携带（2026-12-23 起缺这个头会被 400 session_id_required）。
# 发送的是会话 id 的哈希令牌（core/llm.py._session_token），不暴露日期时间原值。
# 留空则：OpenCode 系自动启用 x-opencode-session，Command Code 自动启用
# CommandCode-Session-Id，其它服务商不发送。
# 值为 none / off / - 时关闭该头（即使服务商有默认值）。
_session_header_env = (os.environ.get('LLM_SESSION_HEADER', '') or '').strip()
if _session_header_env.lower() in ('none', 'off', '-'):
    LLM_SESSION_HEADER = ''
elif _session_header_env:
    LLM_SESSION_HEADER = _session_header_env
elif LLM_PROVIDER.startswith('opencode'):
    LLM_SESSION_HEADER = 'x-opencode-session'
elif LLM_PROVIDER == 'commandcode':
    LLM_SESSION_HEADER = 'CommandCode-Session-Id'
else:
    LLM_SESSION_HEADER = ''

# 客户端 User-Agent：OpenCode Go 建议使用自有客户端名而非通用 SDK 名；留空用 SDK 默认
LLM_USER_AGENT = (os.environ.get('LLM_USER_AGENT', '') or '').strip()


def _parse_headers(text):
    """'k=v,k2=v2' → {'k': 'v', 'k2': 'v2'}；空值表示删除该请求头。

    值里出现 {session} 时按当前会话 id 的哈希令牌替换（用于把路由/缓存亲和头配在这里）。
    """
    out = {}
    for part in (text or '').replace(';', ',').split(','):
        part = part.strip()
        if not part or '=' not in part:
            continue
        key, value = part.split('=', 1)
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


# 固定请求头（任意 k=v，含 x-*）：网关路由 / 归因 / 灰度等按需附加。
# 显式写在 LLM_EXTRA_HEADERS 里的键优先于 LLM_SESSION_HEADER 自动带出的会话头。
LLM_EXTRA_HEADERS = _parse_headers(os.environ.get('LLM_EXTRA_HEADERS', ''))

# ===== 工具调用 =====
# 工具调用最大轮数：对话开始批量并行执行模型请求的工具，结果一次性回传后给出最终回答；
# 若模型在最终轮仍请求工具，在预算内可再执行，超出则强制基于已有结果作答。
# 0 = 不限制：模型可一直调用工具，直到自己决定给出最终回答（不做强制终结）。
MAX_TOOL_ROUNDS = int(os.environ.get('MAX_TOOL_ROUNDS', '12'))

# 工具轮数软提醒阈值：提醒「工具用得过度」，主要给 MAX_TOOL_ROUNDS=0（不限轮数）的
# 超长任务用——到点提示模型可先总结，之后每满该轮数再提醒一次；仅提醒，不限制、
# 不强制终结对话。0 = 关闭。
# 设了预算（MAX_TOOL_ROUNDS>0）时，预算本身会强制收尾，阈值不低于预算就自然不触发，
# 不需要另外压；想让有预算的会话也提前提醒，把它配成小于预算的值即可。
TOOL_ROUNDS_HINT = int(os.environ.get('TOOL_ROUNDS_HINT', '60'))

# ===== 上下文窗口水位 =====
# 模型上下文窗口（不是累计 token，也不是输出上限）。不同模型不同，按实际 max_input_tokens 配。
CONTEXT_WINDOW_TOKENS = int(os.environ.get('CONTEXT_WINDOW_TOKENS', '1000000') or '1000000')
if CONTEXT_WINDOW_TOKENS <= 0:
    CONTEXT_WINDOW_TOKENS = 1_000_000

# 水位达到该比例时向模型注入压缩提醒；0 = 关闭。
CONTEXT_COMPACT_THRESHOLD = float(
    os.environ.get('CONTEXT_COMPACT_THRESHOLD', '0.30') or '0.30')
if CONTEXT_COMPACT_THRESHOLD < 0 or CONTEXT_COMPACT_THRESHOLD >= 1:
    CONTEXT_COMPACT_THRESHOLD = 0.30

# 模型未压缩时，水位再涨这么多才重复提醒一次，避免每轮刷屏。
CONTEXT_COMPACT_REPEAT_STEP = float(
    os.environ.get('CONTEXT_COMPACT_REPEAT_STEP', '0.10') or '0.10')
if CONTEXT_COMPACT_REPEAT_STEP <= 0 or CONTEXT_COMPACT_REPEAT_STEP >= 1:
    CONTEXT_COMPACT_REPEAT_STEP = 0.10

# 自动上下文压缩（硬水位）：达到该比例时先向主对话注入 compress_context 指令，
# 由主模型在当前轮内调用 compress_context 重建内存 messages；同一水位带只提醒一次，
# 模型仍未配合则回退确定性本地摘要/截断兜底。默认开启、默认硬水位 0.50。
# 注意与上面的软提醒水位（0.30）相互独立。
CONTEXT_AUTO_COMPRESS = os.environ.get('CONTEXT_AUTO_COMPRESS', 'true') in (
    '1', 'true', 'True', 'yes')
CONTEXT_HARD_PERCENT = float(
    os.environ.get('CONTEXT_HARD_PERCENT', '0.50') or '0.50')
if CONTEXT_HARD_PERCENT < 0 or CONTEXT_HARD_PERCENT > 1:
    CONTEXT_HARD_PERCENT = 0.50
# 压缩后在内存中保留的最近消息单元数（一个 assistant tool_calls + 其 tool 结果算一个单元）
CONTEXT_KEEP_MESSAGES = int(
    os.environ.get('CONTEXT_KEEP_MESSAGES', '8') or '8')
if CONTEXT_KEEP_MESSAGES < 0:
    CONTEXT_KEEP_MESSAGES = 8
# 保留的最近工具结果单条字符上限（防止一条超大输出拖垮压缩后的上下文）
CONTEXT_KEEP_TOOL_CHARS = int(
    os.environ.get('CONTEXT_KEEP_TOOL_CHARS', '4000') or '4000')
if CONTEXT_KEEP_TOOL_CHARS < 200:
    CONTEXT_KEEP_TOOL_CHARS = 4000
# 截断工具结果时保留尾部的字符数（优先保留报错/结论尾部）；< 0 回落 800
CONTEXT_KEEP_TOOL_TAIL_CHARS = int(
    os.environ.get('CONTEXT_KEEP_TOOL_TAIL_CHARS', '800') or '800')
if CONTEXT_KEEP_TOOL_TAIL_CHARS < 0:
    CONTEXT_KEEP_TOOL_TAIL_CHARS = 800
# 硬水位时先确定性裁剪超长工具结果，若降到硬水位以下则跳过提醒/本地兜底
CONTEXT_PRUNE_TOOL_ON_HARD = os.environ.get(
    'CONTEXT_PRUNE_TOOL_ON_HARD', 'true') in ('1', 'true', 'True', 'yes')
# 本地兜底压缩最多次数（0 = 不限制；< 0 回落 1）
CONTEXT_LOCAL_COMPRESS_MAX_RETRIES = int(
    os.environ.get('CONTEXT_LOCAL_COMPRESS_MAX_RETRIES', '1') or '1')
if CONTEXT_LOCAL_COMPRESS_MAX_RETRIES < 0:
    CONTEXT_LOCAL_COMPRESS_MAX_RETRIES = 1

# ===== Todo 注入预算（独立于摘要预算）=====
# 默认注入块最多列出的条目数与字符预算（正式存储不受影响，完整内容走工具查看）
TODO_INJECT_MAX_ITEMS = int(
    os.environ.get('TODO_INJECT_MAX_ITEMS', '20') or '20')
if TODO_INJECT_MAX_ITEMS < 1:
    TODO_INJECT_MAX_ITEMS = 20
TODO_INJECT_MAX_CHARS = int(
    os.environ.get('TODO_INJECT_MAX_CHARS', '2000') or '2000')
if TODO_INJECT_MAX_CHARS < 100:
    TODO_INJECT_MAX_CHARS = 2000
# 摘要查看接口默认每页字符数
SUMMARY_PAGE_CHARS = int(
    os.environ.get('SUMMARY_PAGE_CHARS', '4000') or '4000')
if SUMMARY_PAGE_CHARS < 100:
    SUMMARY_PAGE_CHARS = 4000

# ===== LLM 内置工具（服务端执行，非本地 function 工具）=====
# DeepSeek Responses API 内置 web_search 工具的开关。
# false=关闭，模型不再触发服务端网页搜索（默认）；true=向模型提供内置联网搜索。
LLM_WEB_SEARCH = os.environ.get('LLM_WEB_SEARCH', 'false') in ('1', 'true', 'True', 'yes')

# ===== 命令输出简化（trim）=====
# 命令仍由本进程执行，只把文本结果交给「简化技能」加工后取回；本进程只做调用与降级：
# 技能未安装 / 抛异常 / 压缩后不更短时静默回退原始输出。
# 服务地址等运行配置归技能自身（skill/<名>/config.json 的 RTK_WEB_HOST），这里不重复配。
OUTPUT_TRIM_ENABLED = os.environ.get('OUTPUT_TRIM_ENABLED', 'true') in ('1', 'true', 'True', 'yes')
# 提供 trim() 扩展函数的技能名（skill/ 目录下已安装者）；没装就不裁剪
OUTPUT_TRIM_SKILL = (os.environ.get('OUTPUT_TRIM_SKILL', 'rtk_web') or 'rtk_web').strip()
# auto=激进有损（默认，省得多）/ chain=固定链（可预期）
OUTPUT_TRIM_MODE = (os.environ.get('OUTPUT_TRIM_MODE', 'auto') or 'auto').strip().lower()
if OUTPUT_TRIM_MODE not in ('auto', 'chain'):
    OUTPUT_TRIM_MODE = 'auto'
# 分流：仅在 OUTPUT_TRIM_MODE=auto 时生效（见 core/tools/output_route.py）。
#   chain_whitelist（默认）= diff/JSON/源码/表格/文件列表/日志/配置等「重写即丢结论」
#                            的内容走 chain 保真，其余交给 auto 争取压缩率
#   off                    = 不分流，全部用 OUTPUT_TRIM_MODE
# 起因：auto 会识别内容类型后重写——diff 只剩文件头时间戳、JSON 被 elided 掏空、
# 源码每 3 行删 3 行。这些都是把结论本身删掉，不是「压得狠」。
OUTPUT_TRIM_ROUTE = (os.environ.get('OUTPUT_TRIM_ROUTE', 'chain_whitelist') or '').strip().lower()
if OUTPUT_TRIM_ROUTE not in ('chain_whitelist', 'off'):
    OUTPUT_TRIM_ROUTE = 'chain_whitelist'
# term / json / web / matches / lockfile / auto
OUTPUT_TRIM_FORMAT = (os.environ.get('OUTPUT_TRIM_FORMAT', 'term') or 'term').strip().lower()
if OUTPUT_TRIM_FORMAT not in ('term', 'json', 'web', 'matches', 'lockfile', 'auto'):
    OUTPUT_TRIM_FORMAT = 'term'
OUTPUT_TRIM_TIMEOUT = max(0.5, float(os.environ.get('OUTPUT_TRIM_TIMEOUT', '10') or '10'))
# 请求失败后暂停调用多少秒，避免服务宕机时每条命令都等超时
OUTPUT_TRIM_RETRY_SECONDS = max(0.0, float(os.environ.get('OUTPUT_TRIM_RETRY_SECONDS', '60') or '60'))
# 交给简化服务的字符预算：与 execute_system_command 的 6000 截断对齐。
# 服务端按预算裁 —— 保首行 / 报错行 / 尾段，剩余预算等间隔采样中间行，
# 因此宿主那道截断退化为兜底，正常路径不会触发（也就不会砍掉尾部报错）。
OUTPUT_TRIM_MAX_CHARS = int(os.environ.get('OUTPUT_TRIM_MAX_CHARS', '6000') or '6000')
if OUTPUT_TRIM_MAX_CHARS < 200:
    OUTPUT_TRIM_MAX_CHARS = 6000

# ===== 账户余额查询 =====
# 留空 = 用 DEEPSEEK_API_KEY 查官方 /user/balance；
# 配置后改用自建网关（此地址作为基址，自动拼 /api/balance，无需 Key）
# 示例：BALANCE_URL=https://192.168.30.181:8083/
BALANCE_URL = (os.environ.get('BALANCE_URL', '') or '').strip()

# ===== HTTP 服务端（server/api.py）=====
# 访问验证码：留空=不校验（保持旧用法）；配置后除 /health 外都要求
# Authorization: Bearer <API_ACCESS_KEY>，防止 8000 端口变成任意 CLI 入口。
# 客户端侧同名变量 DP_ACCESS_CODE 也读这个值。
API_ACCESS_KEY = (os.environ.get('API_ACCESS_KEY', '') or '').strip()

# ===== 调试 =====
# 打印每轮发送给 API 的消息序列 hash（role:md5），默认关闭
DEBUG_SEND_SEQ = os.environ.get('DEBUG_SEND_SEQ', '0') in ('1', 'true', 'True')

# ===== 用户自定义提示 =====
# .env 变量名 user_tips：每会话注入一次，包在 <system-reminder><user_tips> 内。
# 双引号包裹可用 \n 表示换行（python-dotenv 会解析）。
USER_TIPS = (os.environ.get('user_tips') or os.environ.get('USER_TIPS') or '').strip()

# ===== OpenViking 记忆检索 =====
# find 接口（纯向量语义搜索）：默认阈值 0.4，默认返回 3 条。
# 自动注入（openviking_load_context）也使用 find 接口，故复用本组配置。
OV_FIND_THRESHOLD = float(os.environ.get('OV_FIND_THRESHOLD', '0.4'))
OV_FIND_LIMIT = int(os.environ.get('OV_FIND_LIMIT', '3'))

# ===== OpenViking 集成开关（按行为正交拆分）=====
# —— 读取：注入 ——
# 注入时机（一个开关决定「何时把检索结果注入上下文」）：
#   off      = 不自动注入
#   question = 每轮以用户问题为 query 检索注入（默认）
#   step     = 每个工具轮后以整批消息为 query 检索注入
#   both     = 两者都开
OV_INJECT = (os.environ.get('OV_INJECT', 'question') or 'question').strip().lower()
if OV_INJECT not in ('off', 'question', 'step', 'both'):
    OV_INJECT = 'question'
# 便捷派生：是否有任一自动注入开启
OV_INJECT_ENABLED = OV_INJECT != 'off'
# 会话开始是否注入记忆索引（profile）
OV_PROFILE = os.environ.get('OV_PROFILE', 'false') in ('1', 'true', 'True', 'yes')

# —— 写入：抓取 ——
# true=把对话写入 OV session 并在结束时 commit 触发记忆提取
OV_CAPTURE = os.environ.get('OV_CAPTURE', 'false') in ('1', 'true', 'True', 'yes')
# 抓取时的选择策略（对齐官方 openviking 插件）
OV_CAPTURE_ASSISTANT_TURNS = os.environ.get('OV_CAPTURE_ASSISTANT_TURNS', 'true') in ('1', 'true', 'True', 'yes')
OV_CAPTURE_MAX_LENGTH = int(os.environ.get('OV_CAPTURE_MAX_LENGTH', '24000') or '24000')
# 工具输出按原文上传，服务端 tool_output_externalization 负责截断（阈值默认 20000）
OV_CAPTURE_TOOL_MAX_CHARS = int(os.environ.get('OV_CAPTURE_TOOL_MAX_CHARS', '1000000') or '1000000')

# —— 读取：检索调参 ——
# 召回 query 最小长度，过短则跳过
OV_MIN_QUERY_LENGTH = int(os.environ.get('OV_MIN_QUERY_LENGTH', '3'))
# 跨轮去重轮数（对齐官方 dedup_turns）：最近 N 轮已注入过的记忆 URI 不再召回，避免同一份记忆反复注入刷屏；0=关闭
OV_RECALL_DEDUP_TURNS = int(os.environ.get('OV_RECALL_DEDUP_TURNS', '5'))
# 会话开始记忆索引块字符预算
OV_PROFILE_TOKEN_BUDGET = int(os.environ.get('OV_PROFILE_TOKEN_BUDGET', '1000'))

# —— peer 隔离 ——
# 按项目目录派生 peer（ws-<hash>），使不同项目记忆读写隔离
OV_WORKSPACE_PEER = os.environ.get('OV_WORKSPACE_PEER', 'false') in ('1', 'true', 'True', 'yes')
# 显式指定 peer（优先级最高，覆盖上面项）
OV_PEER_ID = os.environ.get('OV_PEER_ID', '')

# ===== skill 远程仓库（skill_hub 下载源）=====
# 仓库类型：github / gitea；留空时按是否配置 SKILL_HUB_BASE 自动推断
SKILL_HUB_TYPE = (os.environ.get('SKILL_HUB_TYPE', '') or '').strip().lower()
# Gitea 服务基址（如 http://192.168.30.181:3000）；配置后默认按 gitea 处理
SKILL_HUB_BASE = (os.environ.get('SKILL_HUB_BASE', '') or '').strip().rstrip('/')
# 远程技能仓库（owner/repo）与分支；skill_hub 据此拉取 index.json 与技能包。
SKILL_HUB_REPO = (os.environ.get('SKILL_HUB_REPO', '') or 'abc12524/shell-skills').strip().strip('/')
SKILL_HUB_BRANCH = (os.environ.get('SKILL_HUB_BRANCH', '') or 'main').strip() or 'main'
# 私有仓库访问令牌（GitHub / Gitea 通用；GitHub 也可用 GITHUB_TOKEN）
SKILL_HUB_TOKEN = (os.environ.get('SKILL_HUB_TOKEN', '') or '').strip()

# ===== 数据库存储 =====
# DB_ONLINE: 在线 MySQL 的显式开关（默认 false，需要时显式设 true 且配齐 MYSQL_*）。
# false = 只存本地 SQLite，不推送、不回填、不告警；这是用户可以主动选择的模式。
DB_ONLINE = os.environ.get('DB_ONLINE', 'false') in ('1', 'true', 'True', 'yes')
# 本地 SQLite 文件路径（DB_ONLINE=false 或 MySQL 不可用时使用）
# 注意：.env 中留空时必须回退默认值，否则 sqlite3.connect('') 会打开内存库导致表丢失
# 相对路径按配置目录解析，避免启动器从任意工作目录运行时把库建到别处
SQLITE_DB_PATH = os.environ.get('SQLITE_DB_PATH') or os.path.join('data', 'shell_tool.db')
if not os.path.isabs(SQLITE_DB_PATH):
    SQLITE_DB_PATH = os.path.join(CONFIG_HOME, SQLITE_DB_PATH)

# ===== MySQL 在线存储 =====
DB_CONFIG = {
    'host': os.environ.get('MYSQL_HOST', ''),
    'user': os.environ.get('MYSQL_USER', ''),
    'password': os.environ.get('MYSQL_PASSWORD', ''),
    'database': os.environ.get('MYSQL_DB', ''),
    'port': int(os.environ.get('MYSQL_PORT', '3306') or '3306'),
    'charset': 'utf8mb4',
}

# 是否已配置 MySQL 连接信息（host/user/database 任一为空视为未配置）
DB_CONFIGURED = bool(DB_CONFIG['host'] and DB_CONFIG['user'] and DB_CONFIG['database'])


def update_env(**updates):
    """把配置写回 .env（已有则替换该行，否则追加），并同步 os.environ 与内存配置。

    供 CLI -k/-m 使用：不仅本次进程立即生效，后续进程（含 8000 端口调用）也读取新值。
    """
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding='utf-8') as f:
            lines = f.read().splitlines()

    pending = {k: str(v) for k, v in updates.items()}
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith('#') or '=' not in line:
            continue
        key = line.split('=', 1)[0].strip()
        if key in pending:
            lines[i] = f"{key}={pending.pop(key)}"

    for key, value in pending.items():
        lines.append(f"{key}={value}")

    with open(ENV_PATH, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')

    for key, value in updates.items():
        os.environ[key] = str(value)
        if key in globals():
            globals()[key] = value
