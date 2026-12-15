#!/usr/bin/env python3
"""存储层：会话（chat_sessions）与消息（chat_messages）。

单一读写源 + 可选在线副本：
  1. 本地 SQLite 是唯一读写源。无论是否启用在线库，所有会话/消息都先落 SQLite；
  2. 在线 MySQL 只是**用户显式开启**的镜像副本：仅当 DB_ONLINE=true 且 MYSQL_* 配齐时才推送；
  3. 每条消息带全局唯一 uid，MySQL 端对 uid 建唯一索引——重复推送不会产生重复行；
  4. 每条记录带 synced 标记，推送失败保持未同步，下次启动/写入时自动重试——不丢失。

设计约束（改动前必读，不要"顺手修掉"）：
  - 在线同步是**选择加入**，不是默认能力。DB_ONLINE=false、MYSQL_* 未配齐、或连接不可用，
    都意味着「只存本地」——这是用户的明确要求，不是缺陷、不需要兜底补推、也不该提示"数据未上传"。
  - 也不做历史回填：离线期间产生、或开启在线之前已有的记录，永远留在本地，不会在下次
    开启在线时被补传（见 _baseline_online_sync / _mark_online_disabled 的 epoch 机制）。
  - 因此「未同步条数 > 0」在离线模式下是正常状态，任何巡检/脚本都不要把它当作异常处理。
"""
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager

import pymysql

from .config import DB_CONFIG, DB_ONLINE, DB_CONFIGURED, SQLITE_DB_PATH
from . import events

# 是否已初始化；_sync_enabled 表示在线 MySQL 同步是否开启（SQLite 始终可用）
_ready = False
_sync_enabled = False


def resolve_backend():
    """初始化本地 SQLite（唯一读写源），并在用户显式开启在线库时同步 MySQL。

    开关判定只有一条：`DB_ONLINE and DB_CONFIGURED`。任一不满足就是「纯本地模式」，
    不做任何推送尝试，也不打印"未上传"之类的告警（见模块 docstring 的设计约束）。

    在线同步采用「开启即取基线」：打开在线的那一次，把当前已有记录标记为已同步、
    记下基线 id/rowid，之后只同步基线之后新增的会话/消息——即只记录「打开在线之后」
    的对话，而不是把历史记录全量上传。

    返回后端名，固定为 'sqlite'（保持既有调用方兼容）。
    """
    global _ready, _sync_enabled
    if _ready:
        return 'sqlite'

    _init_schema_sqlite()
    _ready = True

    if DB_ONLINE and DB_CONFIGURED:
        try:
            with _mysql_conn():
                pass
            _init_schema_mysql()
            _sync_enabled = True
            _baseline_online_sync()
        except Exception as e:
            events.ev_warning(f"在线 MySQL 不可用，仅使用本地 SQLite：{e}", code="mysql_unavailable")
            _sync_enabled = False
    else:
        # 纯本地模式（用户没开 DB_ONLINE 或没写 MySQL 配置）：完全按用户意图执行——
        # 不推送、不回填、不告警。清 epoch 只为下次开启在线时重新取基线。
        _mark_online_disabled()
        _sync_enabled = False

    if _sync_enabled:
        _sync_pending()
    return 'sqlite'


def init_schema():
    """兼容旧入口：同 resolve_backend"""
    return resolve_backend()


def backend_mode():
    """返回当前后端名（固定 'sqlite'）"""
    if not _ready:
        resolve_backend()
    return 'sqlite'


def online_enabled():
    """在线 MySQL 同步是否开启"""
    if not _ready:
        resolve_backend()
    return _sync_enabled


# 合成注入的用户消息角色（skill 名单 / OV profile / OV 召回块 / 交接文档）。
# 只改变落库标识，便于与真实用户输入区分；读取/重放时统一映射回 'user'，
# 因此旧库（role='user'）与既有调用方都不受影响。
INSERT_USER_ROLE = 'insert_user'

# 交接文档（上下文压缩）标记：内容以 <history> 开头、以 </history> 结尾。
# 由原生工具 compress_context 写入（role=insert_user），下一次对话检测到未生效的记录时
# 强制新开会话，并把这段 <history> 注入首轮上下文继续工作。
HANDOFF_OPEN = '<history>'
HANDOFF_CLOSE = '</history>'


def _chat_role(role):
    """DB 角色 → 聊天协议角色：insert_user 在模型看来就是 user。"""
    return 'user' if role == INSERT_USER_ROLE else role


# ============= 连接 =============
@contextmanager
def _mysql_conn():
    """MySQL 连接上下文，退出时显式 close。

    注意 PyMySQL 的 `with conn:` 只做 commit/rollback，**不关闭连接**——同步函数
    每轮对话都会调用，靠 GC 回收会持续泄漏连接，所以这里统一包一层 finally close。
    """
    cfg = dict(DB_CONFIG)
    cfg['cursorclass'] = pymysql.cursors.DictCursor
    cfg['autocommit'] = True
    conn = pymysql.connect(**cfg)
    try:
        yield conn
    finally:
        conn.close()


def _decode_text(raw):
    """SQLite TEXT → str；非法 UTF-8 用替换符兜底，不让单行坏数据拖垮整次查询。

    历史库里可能混入非 UTF-8 的 TEXT（例如把 bytes 绑定到 TEXT 列时被列亲和性
    存成原始字节）。默认 text_factory 遇到这种值会让整条 SELECT 抛
    OperationalError：在线同步每轮都重试失败、警告刷屏，所属会话也无法加载
    （线上真实案例：一条命令输出里有被截断的多字节字符）。这里只替换坏字节，
    其余内容原样返回。
    """
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('utf-8', 'replace')


def _sqlite_conn():
    os.makedirs(os.path.dirname(SQLITE_DB_PATH) or '.', exist_ok=True)
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=30, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.text_factory = _decode_text
    return conn


# ============= 在线同步基线 =============
def _meta_get(conn, key):
    row = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
    return row['value'] if row else None


def _meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))


def _baseline_online_sync():
    """在线同步「开启」时取一次基线：开启之前的历史记录不再回传在线库。

    仅在进入新一轮开启（sync_meta.online_epoch != '1'）时执行：把当前已有的会话/消息
    标记为 synced=1，并记录基线 id/rowid。此后只有基线之后新增的记录才会同步——即
    「打开在线」只记录打开之后的会话，而不是把之前所有记录全量上传。
    """
    with _sqlite_conn() as conn:
        if _meta_get(conn, "online_epoch") == "1":
            return
        msg_max = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM chat_messages").fetchone()['m']
        sess_max = conn.execute("SELECT COALESCE(MAX(rowid), 0) AS m FROM chat_sessions").fetchone()['m']
        conn.execute("UPDATE chat_messages SET synced=1 WHERE id<=?", (msg_max,))
        conn.execute("UPDATE chat_sessions SET synced=1 WHERE rowid<=?", (sess_max,))
        _meta_set(conn, "online_epoch", "1")
        _meta_set(conn, "online_baseline_msg", msg_max)
        _meta_set(conn, "online_baseline_sess", sess_max)
        conn.commit()


def _mark_online_disabled():
    """在线未启用时清除 epoch，使下次开启重新取基线（离线期间记录不回传）。"""
    with _sqlite_conn() as conn:
        if _meta_get(conn, "online_epoch") != "0":
            _meta_set(conn, "online_epoch", "0")
            conn.commit()


# ============= 建表 =============
# uid 允许为空是为了兼容旧库（旧行补 'legacy-<id>' 后再建唯一索引）
_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_sessions (
    id         TEXT PRIMARY KEY,
    status     TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    synced     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    uid               TEXT NULL,
    session_id        TEXT NOT NULL,
    role              TEXT NOT NULL,
    content           TEXT NULL,
    tool_calls_json   TEXT NULL,
    tool_call_id      TEXT NULL,
    reasoning_content TEXT NULL,
    output_items_json TEXT NULL,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    synced            INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sync_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS handoff_applied (
    uid             TEXT PRIMARY KEY,
    applied_session TEXT NOT NULL DEFAULT '',
    applied_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _init_schema_sqlite():
    """SQLite 建表 + 旧库迁移（幂等，可重复调用）"""
    with _sqlite_conn() as conn:
        conn.executescript(_SQLITE_SCHEMA)

        cols = [row['name'] for row in conn.execute("PRAGMA table_info(chat_messages)")]
        if 'reasoning_content' not in cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN reasoning_content TEXT")
        if 'output_items_json' not in cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN output_items_json TEXT")
        if 'uid' not in cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN uid TEXT")
        if 'synced' not in cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN synced INTEGER NOT NULL DEFAULT 0")

        s_cols = [row['name'] for row in conn.execute("PRAGMA table_info(chat_sessions)")]
        if 'synced' not in s_cols:
            conn.execute("ALTER TABLE chat_sessions ADD COLUMN synced INTEGER NOT NULL DEFAULT 0")

        # 旧数据补 uid（uid 唯一是幂等同步的去重键）
        conn.execute("UPDATE chat_messages SET uid = 'legacy-' || id WHERE uid IS NULL OR uid = ''")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_msg_uid ON chat_messages (uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_session_id ON chat_messages (session_id, id)")
        conn.commit()


def _init_schema_mysql():
    """MySQL 建表 + 旧表迁移（幂等，可重复调用）"""
    sql_sessions = """
    CREATE TABLE IF NOT EXISTS chat_sessions (
        id         VARCHAR(64) NOT NULL PRIMARY KEY,
        status     ENUM('active','closed') NOT NULL DEFAULT 'active',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    sql_messages = """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        uid            VARCHAR(64) NULL,
        session_id     VARCHAR(64) NOT NULL,
        role           VARCHAR(20) NOT NULL,
        content        MEDIUMTEXT NULL,
        tool_calls_json TEXT NULL,
        tool_call_id   VARCHAR(64) NULL,
        reasoning_content MEDIUMTEXT NULL,
        output_items_json TEXT NULL,
        created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY idx_session_id (session_id, id),
        UNIQUE KEY uidx_msg_uid (uid)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    with _mysql_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql_sessions)
            cur.execute(sql_messages)
            # 兼容旧表：缺列则补
            cur.execute("SELECT COUNT(*) AS n FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='chat_messages' AND COLUMN_NAME='reasoning_content'")
            if cur.fetchone()['n'] == 0:
                cur.execute("ALTER TABLE chat_messages ADD COLUMN reasoning_content MEDIUMTEXT NULL AFTER tool_call_id")
            cur.execute("SELECT COUNT(*) AS n FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='chat_messages' AND COLUMN_NAME='output_items_json'")
            if cur.fetchone()['n'] == 0:
                cur.execute("ALTER TABLE chat_messages ADD COLUMN output_items_json TEXT NULL AFTER reasoning_content")
            cur.execute("SELECT COUNT(*) AS n FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='chat_messages' AND COLUMN_NAME='uid'")
            if cur.fetchone()['n'] == 0:
                cur.execute("ALTER TABLE chat_messages ADD COLUMN uid VARCHAR(64) NULL AFTER id")
            # uid 唯一索引（幂等同步去重键；旧行 uid 为 NULL 不冲突）
            cur.execute("SELECT COUNT(*) AS n FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='chat_messages' AND INDEX_NAME='uidx_msg_uid'")
            if cur.fetchone()['n'] == 0:
                cur.execute("CREATE UNIQUE INDEX uidx_msg_uid ON chat_messages (uid)")
        conn.commit()


# ============= 会话 =============
def get_active_session_id():
    """取最近有活动的活跃会话；无则返回 None"""
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT id FROM chat_sessions WHERE status='active' ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    return row['id'] if row else None


def session_exists(session_id):
    with _sqlite_conn() as conn:
        row = conn.execute("SELECT id FROM chat_sessions WHERE id=?", (session_id,)).fetchone()
    return row is not None


def create_session(session_id):
    """新建会话；若 id 已存在则重新激活"""
    with _sqlite_conn() as conn:
        conn.execute(
            "INSERT INTO chat_sessions (id, synced) VALUES (?, 0) "
            "ON CONFLICT(id) DO UPDATE SET status='active', updated_at=CURRENT_TIMESTAMP, synced=0",
            (session_id,))
        conn.commit()
    _sync_pending()
    return session_id


def close_session(session_id):
    """终结指定会话"""
    with _sqlite_conn() as conn:
        conn.execute("UPDATE chat_sessions SET status='closed', synced=0 WHERE id=?", (session_id,))
        conn.commit()
    _sync_pending()


def close_all_active_sessions():
    """终结当前所有活跃会话（用于 -n 新开对话）"""
    with _sqlite_conn() as conn:
        conn.execute("UPDATE chat_sessions SET status='closed', synced=0 WHERE status='active'")
        conn.commit()
    _sync_pending()


def get_session_info(session_id):
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT id, status, created_at, updated_at FROM chat_sessions WHERE id=?", (session_id,)
        ).fetchone()
    return dict(row) if row else None


def count_messages(session_id):
    with _sqlite_conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM chat_messages WHERE session_id=?", (session_id,)).fetchone()
    return row['n']


def count_user_turns(session_id):
    """统计会话内真实用户提问条数（不含 insert_user 合成注入），用于轮次提示。"""
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_messages WHERE session_id=? AND role='user'",
            (session_id,)).fetchone()
    return row['n']


def list_recent_sessions(limit=5):
    """列出最近活动的会话（含消息条数），用于 -s 查看"""
    with _sqlite_conn() as conn:
        rows = conn.execute(
            "SELECT s.id AS id, s.status AS status, s.created_at AS created_at, "
            "s.updated_at AS updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.id) AS n "
            "FROM chat_sessions s ORDER BY s.updated_at DESC, s.id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# ============= 消息 =============
def append_messages(session_id, messages):
    """批量追加消息（字典格式：role/content/tool_calls/tool_call_id/output_items）

    每条消息生成全局唯一 uid 作为同步去重键；先落 SQLite，再幂等同步到 MySQL。
    """
    if not messages:
        return
    with _sqlite_conn() as conn:
        for m in messages:
            tool_calls = m.get('tool_calls')
            output_items = m.get('output_items')
            content = m.get('content')
            if isinstance(content, (bytes, bytearray)):
                # bytes 绑定到 TEXT 列会被列亲和性原样存成非法 UTF-8 文本，读出来直接
                # 报错（详见 _decode_text）。这里统一转成 str，坏字节用替换符。
                content = bytes(content).decode('utf-8', 'replace')
            conn.execute(
                "INSERT INTO chat_messages (uid, session_id, role, content, tool_calls_json, tool_call_id, reasoning_content, output_items_json, synced) "
                "VALUES (?,?,?,?,?,?,?,?,0)",
                (m.get('uid') or uuid.uuid4().hex,
                 session_id,
                 m.get('role'),
                 content,
                 json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
                 m.get('tool_call_id'),
                 m.get('reasoning_content'),
                 json.dumps(output_items, ensure_ascii=False) if output_items else None))
        # 触碰会话更新时间，保证"默认同一对话"能找到最近会话；并标记需同步
        conn.execute("UPDATE chat_sessions SET updated_at=CURRENT_TIMESTAMP, synced=0 WHERE id=?", (session_id,))
        conn.commit()
    _sync_pending()


def load_messages(session_id):
    with _sqlite_conn() as conn:
        rows = conn.execute(
            "SELECT role, content, tool_calls_json, tool_call_id, reasoning_content, output_items_json FROM chat_messages "
            "WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
    return _build_msgs(rows)


def has_message_with_prefix(session_id, prefix):
    """会话中是否已有以 prefix 开头的内容（用于一次性注入的上下文消息去重）。

    用 substr 做精确前缀匹配，避免 LIKE 通配符转义问题。
    """
    if not prefix:
        return False
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM chat_messages WHERE session_id=? AND substr(content, 1, ?) = ? LIMIT 1",
            (session_id, len(prefix), prefix)).fetchone()
    return row is not None


def load_injected_contents(session_id, prefixes):
    """按 id 升序返回会话内以任一 prefix 开头的消息内容（用于增量注入的已声明状态）。"""
    prefixes = [p for p in (prefixes or []) if p]
    if not prefixes:
        return []
    cond = " OR ".join("substr(content, 1, ?) = ?" for _ in prefixes)
    params = [session_id]
    for p in prefixes:
        params.extend([len(p), p])
    with _sqlite_conn() as conn:
        rows = conn.execute(
            f"SELECT content FROM chat_messages WHERE session_id=? AND ({cond}) ORDER BY id",
            params).fetchall()
    return [r['content'] or '' for r in rows]


# ============= 上下文交接（压缩） =============
def _supersede_pending_handoffs():
    """把当前所有未生效的交接文档标记为失效（applied_session=''）。

    同一时刻只需要一份待生效文档：模型在一轮里重复提交时，旧文档不应再被注入；
    记录本身仍保留在 chat_messages 中（作为该会话的历史，可按会话继续查看）。
    """
    with _sqlite_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO handoff_applied (uid, applied_session) "
            "SELECT uid, '' FROM chat_messages WHERE role=? AND substr(content, 1, ?) = ?",
            (INSERT_USER_ROLE, len(HANDOFF_OPEN), HANDOFF_OPEN))
        conn.commit()


def save_handoff(session_id, body):
    """把交接文档写入当前会话（role=insert_user，内容包在 <history> 内）。

    返回 (uid, 正文字符数)，uid 用于之后标记该文档已在哪个会话中生效。
    """
    text = (body or '').strip()
    if not text:
        raise ValueError('交接文档内容为空')
    content = f"{HANDOFF_OPEN}\n{text}\n{HANDOFF_CLOSE}"
    uid = uuid.uuid4().hex
    _supersede_pending_handoffs()
    append_messages(session_id, [{"role": INSERT_USER_ROLE, "content": content, "uid": uid}])
    return uid, len(text)


def pending_handoff():
    """取最近一条未生效的交接文档；无则返回 None。

    返回 dict：uid / session_id（提交它的会话）/ content（含 <history> 包裹）/ created_at。
    """
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT m.uid, m.session_id, m.content, m.created_at FROM chat_messages m "
            "WHERE m.role=? AND substr(m.content, 1, ?) = ? "
            "AND NOT EXISTS (SELECT 1 FROM handoff_applied a WHERE a.uid = m.uid) "
            "ORDER BY m.id DESC LIMIT 1",
            (INSERT_USER_ROLE, len(HANDOFF_OPEN), HANDOFF_OPEN)).fetchone()
    return dict(row) if row else None


def apply_handoff(uid, session_id):
    """标记交接文档已在 session_id 生效（此后不再参与新会话检测）。"""
    if not uid:
        return
    with _sqlite_conn() as conn:
        conn.execute(
            "INSERT INTO handoff_applied (uid, applied_session) VALUES (?, ?) "
            "ON CONFLICT(uid) DO UPDATE SET applied_session=excluded.applied_session, "
            "applied_at=CURRENT_TIMESTAMP",
            (uid, session_id or ''))
        conn.commit()


def get_message_content(uid):
    """按 uid 取单条消息内容（供当前轮内生效的交接文档回读摘要）。"""
    if not uid:
        return None
    try:
        with _sqlite_conn() as conn:
            row = conn.execute(
                "SELECT content FROM chat_messages WHERE uid=?", (uid,)).fetchone()
    except sqlite3.Error:
        return None
    return row['content'] if row else None


# ============= 在线同步（SQLite → MySQL，幂等；仅在显式开启时生效） =============
def _sync_pending():
    """把 SQLite 中 synced=0 的会话/消息推送到在线 MySQL。

    - 开启条件：只有 resolve_backend 判定 `DB_ONLINE and DB_CONFIGURED` 才置 _sync_enabled；
      否则本函数直接返回——纯本地模式不推送是设计行为，不要改成"配置齐了自动补推"。
    - 幂等：会话按主键 id upsert，消息按唯一索引 uid 去重，重复推送不产生重复行；
    - 不丢失：仅当 MySQL 提交成功后才回写 synced=1，失败保持 0 待下次重试。
    """
    if not _sync_enabled:
        return
    try:
        with _sqlite_conn() as conn:
            sessions = conn.execute(
                "SELECT id, status, created_at, updated_at FROM chat_sessions WHERE synced=0"
            ).fetchall()
            messages = conn.execute(
                "SELECT id, uid, session_id, role, content, tool_calls_json, tool_call_id, "
                "reasoning_content, output_items_json, created_at FROM chat_messages "
                "WHERE synced=0 ORDER BY id"
            ).fetchall()

        if not sessions and not messages:
            return

        with _mysql_conn() as mconn:
            with mconn.cursor() as cur:
                for s in sessions:
                    cur.execute(
                        "INSERT INTO chat_sessions (id, status, created_at, updated_at) VALUES (%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE status=VALUES(status), updated_at=VALUES(updated_at)",
                        (s['id'], s['status'], s['created_at'], s['updated_at']))
                for m in messages:
                    cur.execute(
                        "INSERT INTO chat_messages (uid, session_id, role, content, tool_calls_json, tool_call_id, reasoning_content, output_items_json, created_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE session_id=VALUES(session_id)",
                        (m['uid'], m['session_id'], m['role'], m['content'], m['tool_calls_json'],
                         m['tool_call_id'], m['reasoning_content'], m['output_items_json'], m['created_at']))
            mconn.commit()

        # MySQL 提交成功后才标记已同步（失败则保留待重试）
        with _sqlite_conn() as conn:
            conn.executemany("UPDATE chat_sessions SET synced=1 WHERE id=?",
                             [(s['id'],) for s in sessions])
            conn.executemany("UPDATE chat_messages SET synced=1 WHERE id=?",
                             [(m['id'],) for m in messages])
            conn.commit()
    except Exception as e:
        events.ev_warning(f"同步到在线 MySQL 失败（数据已安全保存于本地 SQLite，将在下次启动/写入时重试）：{e}",
                          code="mysql_sync_failed")


# ============= 工具调用配对（历史合法性） =============
# 协议硬约束：assistant 的每个 tool_calls 后面必须紧跟对应的 tool 消息，
# 否则整条请求直接 400 且不可重试。以下三个函数负责让"落库"和"重放"两侧都满足它。
def _tool_call_id(tc):
    """取工具调用 id：兼容 dict 与服务端对象两种承载。"""
    if isinstance(tc, dict):
        return tc.get('id')
    return getattr(tc, 'id', None)


def _is_function_call_item(item):
    """responses 协议 output_items 里的函数调用条目（回传时会变成 function_call）。"""
    return isinstance(item, dict) and item.get('type') == 'function_call'


def strip_tool_calls(msg):
    """摘掉单条 assistant 消息里的工具调用（含 output_items 中的 function_call 条目）。

    用于"工具预算耗尽、模型仍要求调用工具"的场景：这些调用不会再被执行，若原样落库，
    下一轮把它当历史重放时必然 400，且该会话之后每一轮都会失败（一次性污染、永久报废）。
    同时要摘 output_items 里的 function_call——responses 协议优先透传 output_items，
    只清 tool_calls 等于没清。

    返回新 dict；无需改动时返回原对象（调用方可用 `is` 判断是否发生了剥离）。
    """
    if not isinstance(msg, dict):
        return msg
    calls = msg.get('tool_calls') or []
    items = msg.get('output_items') or []
    orphan_items = [it for it in items if _is_function_call_item(it)]
    if not calls and not orphan_items:
        return msg

    out = dict(msg)
    if calls:
        out.pop('tool_calls', None)
    if items:
        kept = [it for it in items if not _is_function_call_item(it)]
        if kept:
            out['output_items'] = kept
        else:
            out.pop('output_items', None)
    return out


def sanitize_tool_pairs(msgs):
    """把消息序列配平：摘掉"无人应答的调用"与"无对应调用的工具结果"。

    这是历史数据的自愈层——旧版本曾在预算耗尽时把未执行的 tool_calls 落库，
    这类会话重放时会 400；读出来时在此剔除，会话即可继续使用，不需要人工改库。

    - 调用被保留 ⇔ 存在同 call_id 的 tool 结果
    - 工具结果被保留 ⇔ 它应答的调用仍在（否则协议同样报错）
    - 调用与正文都被摘光、只剩空壳的 assistant 消息整条丢弃（无信息量）
    """
    declared = set()
    answered = set()
    for m in msgs:
        role = m.get('role')
        if role == 'assistant':
            for tc in (m.get('tool_calls') or []):
                cid = _tool_call_id(tc)
                if cid:
                    declared.add(cid)
            for it in (m.get('output_items') or []):
                if _is_function_call_item(it) and it.get('call_id'):
                    declared.add(it['call_id'])
        elif role == 'tool':
            cid = m.get('tool_call_id')
            if cid:
                answered.add(cid)

    paired = declared & answered
    out = []
    for m in msgs:
        role = m.get('role')
        if role == 'tool':
            if m.get('tool_call_id') in paired:
                out.append(m)
            continue
        if role != 'assistant':
            out.append(m)
            continue

        calls = [tc for tc in (m.get('tool_calls') or [])
                 if _tool_call_id(tc) in paired]
        items = [it for it in (m.get('output_items') or [])
                 if not _is_function_call_item(it) or it.get('call_id') in paired]
        # 只剩 message/reasoning/web_search_call 等非调用条目时，它们本身是有内容的
        has_payload = any(not _is_function_call_item(it) for it in items)
        if not calls and not has_payload and not (m.get('content') or '').strip():
            continue

        new = dict(m)
        if calls:
            new['tool_calls'] = calls
        else:
            new.pop('tool_calls', None)
        if items:
            new['output_items'] = items
        else:
            new.pop('output_items', None)
        out.append(new)
    return out


# ============= 消息序列构建 =============
def _build_msgs(rows):
    msgs = []
    for row in rows:
        # 注入消息（skill 名单 / OV 块）落库为 insert_user，这里映射回 user，
        # 保证重放给模型的序列与旧库（role='user'）完全一致。
        role = _chat_role(row['role'])
        if role == 'assistant' and row['tool_calls_json']:
            m = {
                'role': 'assistant',
                'content': row['content'] or '',
                'tool_calls': json.loads(row['tool_calls_json']),
            }
            if row['reasoning_content']:
                m['reasoning_content'] = row['reasoning_content']
            if row['output_items_json']:
                m['output_items'] = json.loads(row['output_items_json'])
            msgs.append(m)
        else:
            m = {'role': role, 'content': row['content'] or ''}
            if role == 'tool' and row['tool_call_id']:
                m['tool_call_id'] = row['tool_call_id']
            if role == 'assistant' and row['reasoning_content']:
                m['reasoning_content'] = row['reasoning_content']
            if role == 'assistant' and row['output_items_json']:
                m['output_items'] = json.loads(row['output_items_json'])
            msgs.append(m)

    # 配平工具调用：历史里若残留"未执行的 tool_calls"（旧版本预算耗尽时落库的），
    # 在此剔除；否则重放时协议会 400 且该会话永久不可用。
    msgs = sanitize_tool_pairs(msgs)

    # 兜底：开头不能是孤立的 tool 结果或未配对的 tool_calls
    while msgs and (
        msgs[0].get('role') == 'tool'
        or (msgs[0].get('role') == 'assistant' and msgs[0].get('tool_calls'))
    ):
        msgs.pop(0)
    return msgs
