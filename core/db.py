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
HANDOFF_OPEN = '<history>'
HANDOFF_CLOSE = '</history>'

# ===== 工作状态（线程 / todo / 摘要版本）=====
TODO_STATUSES = ('pending', 'in_progress', 'done', 'cancelled')
TODO_STATUS_LABELS = {
    'pending': '待处理',
    'in_progress': '进行中',
    'done': '已完成',
    'cancelled': '已取消',
}
# 摘要版本来源
SOURCE_MODEL_COMPRESS = 'model_compress'
SOURCE_MODEL_EDIT = 'model_edit'
SOURCE_USER_EDIT = 'user_edit'
SOURCE_LEGACY_IMPORT = 'legacy_import'

# 单份摘要硬上限（字符）：超限拒绝保存，不静默截断正式版本
SUMMARY_MAX_CHARS = 60000
# todo 存储上限（防止无限增长）
TODO_MAX_CONTENT_CHARS = 4000
TODO_MAX_ITEMS = 500
# 摘要旧版本保留份数（被 session_work 引用的版本始终保留）
SUMMARY_KEEP_VERSIONS = 20


class WorkStateError(Exception):
    """工作状态（todo / 摘要）操作错误，带稳定错误 code 与附加字段。"""

    def __init__(self, message, code='error', **extra):
        super().__init__(message)
        self.message = str(message)
        self.code = code
        self.extra = {k: v for k, v in extra.items() if v is not None}


class VersionConflict(WorkStateError):
    def __init__(self, current_version, expected_version=None):
        msg = '版本冲突：当前版本为 %s' % current_version
        if expected_version is not None:
            msg += '，提交基于版本 %s' % expected_version
        super().__init__(msg, code='version_conflict',
                         current_version=current_version)
        self.current_version = current_version
        self.expected_version = expected_version


def _chat_role(role):
    """DB 角色 → 聊天协议角色：insert_user 在模型看来就是 user。"""
    return 'user' if role == INSERT_USER_ROLE else role


def _json_ts(value):
    """SQLite TIMESTAMP（可能被 detect_types 转成 datetime）→ JSON 可序列化字符串。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        return value.strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return str(value)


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

    新增的工作状态表（work_threads / session_work / todo_items / summary_versions /
    thread_handoffs）各自也取一次基线：旧版本已经开启在线时 upgrade 后的第一次启动，
    会把新表里迁移/现存的行计入基线，而不是一启动就全量上传。
    """
    with _sqlite_conn() as conn:
        epoch = _meta_get(conn, "online_epoch")
        epoch_transition = epoch != "1"
        if epoch_transition:
            msg_max = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM chat_messages").fetchone()['m']
            sess_max = conn.execute("SELECT COALESCE(MAX(rowid), 0) AS m FROM chat_sessions").fetchone()['m']
            conn.execute("UPDATE chat_messages SET synced=1 WHERE id<=?", (msg_max,))
            conn.execute("UPDATE chat_sessions SET synced=1 WHERE rowid<=?", (sess_max,))
            _meta_set(conn, "online_epoch", "1")
            _meta_set(conn, "online_baseline_msg", msg_max)
            _meta_set(conn, "online_baseline_sess", sess_max)
        # 每次重新开启在线（epoch 0→1）或升级后首次遇到新表，都把启动时现存的
        # 工作状态行计入基线，避免把离线期间/升级前的数据全量上传。
        if epoch_transition or _meta_get(conn, "online_baseline_work_v1") != "1":
            for table in ("work_threads", "session_work", "todo_items",
                          "summary_versions", "thread_handoffs"):
                conn.execute("UPDATE %s SET synced=1" % table)
            _meta_set(conn, "online_baseline_work_v1", "1")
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
CREATE TABLE IF NOT EXISTS work_threads (
    thread_id   TEXT PRIMARY KEY,
    todo_version INTEGER NOT NULL DEFAULT 0,
    rev         INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    synced      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS session_work (
    session_id             TEXT PRIMARY KEY,
    thread_id              TEXT NOT NULL,
    pinned_summary_version INTEGER NULL,
    pinned_at              TIMESTAMP NULL,
    rev                    INTEGER NOT NULL DEFAULT 1,
    synced                 INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS todo_items (
    uid          TEXT PRIMARY KEY,
    thread_id    TEXT NOT NULL,
    number       INTEGER NOT NULL,
    content      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    position     INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP NULL,
    deleted_at   TIMESTAMP NULL,
    rev          INTEGER NOT NULL DEFAULT 1,
    synced       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (thread_id, number)
);
CREATE INDEX IF NOT EXISTS idx_todo_thread ON todo_items (thread_id, deleted_at, number);
CREATE TABLE IF NOT EXISTS summary_versions (
    uid        TEXT PRIMARY KEY,
    thread_id  TEXT NOT NULL,
    version    INTEGER NOT NULL,
    content    TEXT NOT NULL,
    source     TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    synced     INTEGER NOT NULL DEFAULT 0,
    UNIQUE (thread_id, version)
);
CREATE INDEX IF NOT EXISTS idx_summary_thread ON summary_versions (thread_id, version);
CREATE TABLE IF NOT EXISTS thread_handoffs (
    uid             TEXT PRIMARY KEY,
    thread_id       TEXT NOT NULL,
    session_id      TEXT NOT NULL DEFAULT '',
    applied         INTEGER NOT NULL DEFAULT 0,
    applied_session TEXT NOT NULL DEFAULT '',
    applied_at      TIMESTAMP NULL,
    reason          TEXT NOT NULL DEFAULT '',
    rev             INTEGER NOT NULL DEFAULT 1,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    synced          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_handoff_pending ON thread_handoffs (applied, rev);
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
        _migrate_legacy_handoffs_conn(conn)
        conn.commit()


def _init_schema_mysql():
    """MySQL 建表 + 旧表迁移（幂等，可重复调用）。

    在线 MySQL 只是 SQLite 的镜像副本，表结构必须与 _SQLITE_SCHEMA /
    _sync_pending() 的列保持同步；新增同步表时三处一起改。
    """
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
        id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        uid               VARCHAR(64) NULL,
        session_id        VARCHAR(64) NOT NULL,
        role              VARCHAR(20) NOT NULL,
        content           MEDIUMTEXT NULL,
        tool_calls_json   TEXT NULL,
        tool_call_id      VARCHAR(64) NULL,
        reasoning_content MEDIUMTEXT NULL,
        output_items_json TEXT NULL,
        created_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY idx_session_id (session_id, id),
        UNIQUE KEY uidx_msg_uid (uid)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    sql_work = ["""
    CREATE TABLE IF NOT EXISTS work_threads (
        thread_id    VARCHAR(128) NOT NULL PRIMARY KEY,
        todo_version BIGINT NOT NULL DEFAULT 0,
        rev          BIGINT NOT NULL DEFAULT 0,
        created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """, """
    CREATE TABLE IF NOT EXISTS session_work (
        session_id             VARCHAR(64) NOT NULL PRIMARY KEY,
        thread_id              VARCHAR(128) NOT NULL,
        pinned_summary_version BIGINT NULL,
        pinned_at              DATETIME NULL,
        rev                    BIGINT NOT NULL DEFAULT 1,
        KEY idx_session_work_thread (thread_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """, """
    CREATE TABLE IF NOT EXISTS todo_items (
        uid          VARCHAR(64) NOT NULL PRIMARY KEY,
        thread_id    VARCHAR(128) NOT NULL,
        number       INT NOT NULL,
        content      TEXT NOT NULL,
        status       VARCHAR(20) NOT NULL DEFAULT 'pending',
        position     INT NOT NULL DEFAULT 0,
        created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        completed_at DATETIME NULL,
        deleted_at   DATETIME NULL,
        rev          BIGINT NOT NULL DEFAULT 1,
        UNIQUE KEY uidx_todo_thread_number (thread_id, number),
        KEY idx_todo_thread (thread_id, deleted_at, number)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """, """
    CREATE TABLE IF NOT EXISTS summary_versions (
        uid        VARCHAR(64) NOT NULL PRIMARY KEY,
        thread_id  VARCHAR(128) NOT NULL,
        version    BIGINT NOT NULL,
        content    MEDIUMTEXT NOT NULL,
        source     VARCHAR(32) NOT NULL,
        session_id VARCHAR(64) NOT NULL DEFAULT '',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uidx_summary_thread_version (thread_id, version),
        KEY idx_summary_thread (thread_id, version)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """, """
    CREATE TABLE IF NOT EXISTS thread_handoffs (
        uid             VARCHAR(64) NOT NULL PRIMARY KEY,
        thread_id       VARCHAR(128) NOT NULL,
        session_id      VARCHAR(64) NOT NULL DEFAULT '',
        applied         TINYINT NOT NULL DEFAULT 0,
        applied_session VARCHAR(64) NOT NULL DEFAULT '',
        applied_at      DATETIME NULL,
        reason          VARCHAR(64) NOT NULL DEFAULT '',
        rev             BIGINT NOT NULL DEFAULT 1,
        created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY idx_handoff_pending (applied, rev)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """]
    with _mysql_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql_sessions)
            cur.execute(sql_messages)
            for ddl in sql_work:
                cur.execute(ddl)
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


def _strip_history_tags(content):
    text = (content or '').strip()
    if text.startswith(HANDOFF_OPEN):
        text = text[len(HANDOFF_OPEN):].strip()
    if text.endswith(HANDOFF_CLOSE):
        text = text[:-len(HANDOFF_CLOSE)].rstrip()
    return text


def _insert_summary_version_conn(conn, thread_id, content, source, session_id=''):
    """在已有连接的事务内写入新摘要版本，返回 (uid, version)。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM summary_versions WHERE thread_id=?",
        (thread_id,)).fetchone()
    version = int(row['v']) + 1
    uid = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO summary_versions (uid, thread_id, version, content, source, session_id, synced) "
        "VALUES (?,?,?,?,?,?,0)",
        (uid, thread_id, version, content, source, session_id or ''))
    return uid, version


def _ensure_thread_conn(conn, thread_id=None):
    if not thread_id:
        thread_id = uuid.uuid4().hex
    row = conn.execute("SELECT thread_id FROM work_threads WHERE thread_id=?", (thread_id,)).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO work_threads (thread_id, todo_version, rev, synced) VALUES (?,0,0,0)",
            (thread_id,))
    return thread_id


def _ensure_session_work_conn(conn, session_id, thread_id=None,
                              pinned_summary_version=None):
    row = conn.execute(
        "SELECT * FROM session_work WHERE session_id=?", (session_id,)).fetchone()
    if row:
        return dict(row)
    thread_id = _ensure_thread_conn(conn, thread_id)
    conn.execute(
        "INSERT INTO session_work (session_id, thread_id, pinned_summary_version, pinned_at, rev, synced) "
        "VALUES (?,?,?,CASE WHEN ? IS NULL THEN NULL ELSE CURRENT_TIMESTAMP END,1,0)",
        (session_id, thread_id, pinned_summary_version, pinned_summary_version))
    return dict(conn.execute(
        "SELECT * FROM session_work WHERE session_id=?", (session_id,)).fetchone())


def _migrate_legacy_handoffs_conn(conn):
    """旧库迁移：把旧实现留在 chat_messages 里的 <history> 导入摘要版本/交接记录。

    - 旧待生效 <history>（无 handoff_applied 记录）：导入为 legacy_import 摘要版本 +
      一条待接走交接记录；
    - 旧已生效 <history>：只导入摘要版本并建立会话关联/版本引用，不再重新注入；
    - 只执行一次（sync_meta.legacy_work_state_migrated='1'），不改写旧消息文本。
    """
    rows = conn.execute(
        "SELECT id, uid, session_id, content FROM chat_messages "
        "WHERE role=? AND substr(content, 1, ?) = ? ORDER BY id",
        (INSERT_USER_ROLE, len(HANDOFF_OPEN), HANDOFF_OPEN)).fetchall()
    applied_map = {}
    for r in conn.execute("SELECT uid, applied_session FROM handoff_applied").fetchall():
        applied_map[r['uid']] = r['applied_session']

    if not rows:
        return
    pending_by_thread = {}
    imported_any = False
    for row in rows:
        old_uid = row['uid']
        if old_uid and _meta_get(conn, "legacy_msg_imported:" + str(old_uid)) == "1":
            continue
        imported_any = True
        text = _strip_history_tags(row['content'])
        if not text:
            continue
        source_session = row['session_id']
        sw = conn.execute(
            "SELECT thread_id FROM session_work WHERE session_id=?",
            (source_session,)).fetchone()
        if sw:
            thread_id = sw['thread_id']
        else:
            thread_id = _ensure_thread_conn(conn, None)
            _ensure_session_work_conn(conn, source_session, thread_id=thread_id)
        uid, version = _insert_summary_version_conn(
            conn, thread_id, text, SOURCE_LEGACY_IMPORT, source_session)
        if row['uid'] in applied_map:
            target = applied_map.get(row['uid']) or source_session
            if target and target != source_session:
                conn.execute(
                    "INSERT INTO chat_sessions (id, synced) VALUES (?, 0) "
                    "ON CONFLICT(id) DO NOTHING", (target,))
                _ensure_session_work_conn(conn, target, thread_id=thread_id,
                                          pinned_summary_version=version)
                conn.execute(
                    "UPDATE session_work SET pinned_summary_version=?, pinned_at=CURRENT_TIMESTAMP, "
                    "rev=rev+1, synced=0 WHERE session_id=?",
                    (version, target))
            elif target == source_session:
                conn.execute(
                    "UPDATE session_work SET pinned_summary_version=?, pinned_at=CURRENT_TIMESTAMP, "
                    "rev=rev+1, synced=0 WHERE session_id=?",
                    (version, source_session))
            conn.execute(
                "INSERT OR IGNORE INTO thread_handoffs "
                "(uid, thread_id, session_id, applied, applied_session, applied_at, reason, rev, synced) "
                "VALUES (?,?,?,1,?,CURRENT_TIMESTAMP,?,1,0)",
                (uid, thread_id, source_session, target, 'legacy_import'))
        else:
            # 同一线程只保留最新一条待生效交接
            pending_by_thread[thread_id] = source_session
        if old_uid:
            _meta_set(conn, "legacy_msg_imported:" + str(old_uid), "1")

    for thread_id, source_session in pending_by_thread.items():
        # 若该线程已经有待接走交接（例如上一进程已导入），不重复创建
        exists = conn.execute(
            "SELECT 1 FROM thread_handoffs WHERE thread_id=? AND applied=0 LIMIT 1",
            (thread_id,)).fetchone()
        if exists:
            continue
        conn.execute(
            "INSERT INTO thread_handoffs "
            "(uid, thread_id, session_id, applied, applied_session, reason, rev, synced) "
            "VALUES (?,?,?,0,'',?,1,0)",
            (uuid.uuid4().hex, thread_id, source_session, 'legacy_import'))
    if imported_any:
        _meta_set(conn, "legacy_work_state_migrated", "1")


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


def create_session(session_id, thread_id=None, pinned_summary_version=None):
    """新建会话；若 id 已存在则重新激活。

    普通新会话会创建一个新线程并写入 session_work；交接触发的新会话随后通过
    claim_handoff 把 session_work 切换到原线程并固定当时的摘要版本。
    """
    with _sqlite_conn() as conn:
        conn.execute(
            "INSERT INTO chat_sessions (id, synced) VALUES (?, 0) "
            "ON CONFLICT(id) DO UPDATE SET status='active', updated_at=CURRENT_TIMESTAMP, synced=0",
            (session_id,))
        _ensure_session_work_conn(conn, session_id, thread_id=thread_id,
                                  pinned_summary_version=pinned_summary_version)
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


# ============= 工作线程 / 会话关联 =============
@contextmanager
def _work_tx():
    """工作状态写事务：BEGIN IMMEDIATE 串行化版本检查，异常回滚。"""
    conn = _sqlite_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _session_work_dict(row):
    return dict(row) if row else None


def ensure_session_work(session_id, thread_id=None, pinned_summary_version=None):
    """取会话的线程关联；没有则创建新线程（或关联到指定 thread_id）。"""
    if not session_id:
        return None
    with _work_tx() as conn:
        row = conn.execute(
            "SELECT * FROM session_work WHERE session_id=?", (session_id,)).fetchone()
        if row:
            return dict(row)
        return _ensure_session_work_conn(
            conn, session_id, thread_id=thread_id,
            pinned_summary_version=pinned_summary_version)


def get_session_work(session_id):
    if not session_id:
        return None
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT * FROM session_work WHERE session_id=?", (session_id,)).fetchone()
    return _session_work_dict(row)


def get_thread_id_for_session(session_id, create=True):
    work = get_session_work(session_id)
    if work:
        return work['thread_id']
    if not create:
        return None
    work = ensure_session_work(session_id)
    return work['thread_id'] if work else None


def set_session_pinned_summary(session_id, version):
    """更新会话固定的摘要版本（供压缩/迁移等显式场景使用）。"""
    if not session_id:
        return
    with _work_tx() as conn:
        conn.execute(
            "UPDATE session_work SET pinned_summary_version=?, pinned_at=CURRENT_TIMESTAMP, "
            "rev=rev+1, synced=0 WHERE session_id=?",
            (version, session_id))
    _sync_pending()


# ============= Todo =============
def _todo_item_dict(row):
    if not row:
        return None
    d = dict(row)
    return d


def get_thread(thread_id):
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT * FROM work_threads WHERE thread_id=?", (thread_id,)).fetchone()
    return dict(row) if row else None


def get_todo_version(thread_id):
    row = get_thread(thread_id)
    return int(row['todo_version']) if row else 0


def _todo_lookup(conn, thread_id, identifier):
    """按短编号（3 / #3）或 uid 找线程内未删除的 todo。"""
    ident = str(identifier if identifier is not None else '').strip()
    if not ident:
        return None
    if ident.startswith('#'):
        ident_num = ident[1:]
    else:
        ident_num = ident
    row = None
    if ident_num.isdigit():
        row = conn.execute(
            "SELECT * FROM todo_items WHERE thread_id=? AND number=? AND deleted_at IS NULL",
            (thread_id, int(ident_num))).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM todo_items WHERE thread_id=? AND uid=? AND deleted_at IS NULL",
            (thread_id, ident)).fetchone()
    return row


def _todo_counts_conn(conn, thread_id):
    counts = {s: 0 for s in TODO_STATUSES}
    total = 0
    for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM todo_items "
            "WHERE thread_id=? AND deleted_at IS NULL GROUP BY status", (thread_id,)).fetchall():
        if row['status'] in counts:
            counts[row['status']] = int(row['n'])
        total += int(row['n'])
    counts['total'] = total
    counts['active'] = counts.get('pending', 0) + counts.get('in_progress', 0)
    return counts


def _todo_public(row):
    return {
        'uid': row['uid'],
        'id': '#%d' % int(row['number']),
        'number': int(row['number']),
        'content': row['content'],
        'status': row['status'],
        'position': int(row['position'] or 0),
        'created_at': _json_ts(row['created_at']),
        'updated_at': _json_ts(row['updated_at']),
        'completed_at': _json_ts(row['completed_at']),
    }


def list_todo_items(thread_id, include_deleted=False):
    with _sqlite_conn() as conn:
        if include_deleted:
            rows = conn.execute(
                "SELECT * FROM todo_items WHERE thread_id=? ORDER BY position, number",
                (thread_id,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM todo_items WHERE thread_id=? AND deleted_at IS NULL "
                "ORDER BY position, number", (thread_id,)).fetchall()
        counts = _todo_counts_conn(conn, thread_id)
        version = conn.execute(
            "SELECT todo_version FROM work_threads WHERE thread_id=?",
            (thread_id,)).fetchone()
    items = []
    for r in rows:
        item = _todo_public(r)
        if include_deleted:
            item['deleted_at'] = _json_ts(r['deleted_at'])
        items.append(item)
    return {
        'kind': 'todo',
        'thread_id': thread_id,
        'version': int(version['todo_version']) if version else 0,
        'items': items,
        'counts': counts,
    }


def add_todo_items(thread_id, contents, base_version=None):
    """批量增加 todo：单事务递增线程版本，每个新项 rev=新版本。"""
    if isinstance(contents, dict) or isinstance(contents, str):
        contents = [contents]
    normalized = []
    for c in contents or []:
        if isinstance(c, dict):
            text = c.get('content')
        else:
            text = c
        text = (text or '').strip() if isinstance(text, str) else ''
        if not text:
            raise WorkStateError('待办内容不能为空', code='empty')
        if len(text) > TODO_MAX_CONTENT_CHARS:
            raise WorkStateError(
                '单条待办内容超过上限 %d 字符' % TODO_MAX_CONTENT_CHARS,
                code='too_long', limit=TODO_MAX_CONTENT_CHARS)
        normalized.append(text)
    if not normalized:
        raise WorkStateError('items 不能为空（每项需包含 content）', code='empty')

    with _work_tx() as conn:
        _ensure_thread_conn(conn, thread_id)
        trow = conn.execute(
            "SELECT todo_version FROM work_threads WHERE thread_id=?", (thread_id,)).fetchone()
        current = int(trow['todo_version'])
        if base_version is not None and int(base_version) != current:
            raise VersionConflict(current, base_version)
        active_count = conn.execute(
            "SELECT COUNT(*) AS n FROM todo_items WHERE thread_id=? AND deleted_at IS NULL",
            (thread_id,)).fetchone()['n']
        if active_count + len(normalized) > TODO_MAX_ITEMS:
            raise WorkStateError(
                '线程 todo 条目数超过上限 %d' % TODO_MAX_ITEMS,
                code='too_many', limit=TODO_MAX_ITEMS)
        new_version = current + 1
        max_num = conn.execute(
            "SELECT COALESCE(MAX(number), 0) AS n FROM todo_items WHERE thread_id=?",
            (thread_id,)).fetchone()['n']
        max_pos = conn.execute(
            "SELECT COALESCE(MAX(position), 0) AS p FROM todo_items WHERE thread_id=?",
            (thread_id,)).fetchone()['p']
        changes = []
        for idx, text in enumerate(normalized):
            number = int(max_num) + idx + 1
            position = int(max_pos) + idx + 1
            uid = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO todo_items "
                "(uid, thread_id, number, content, status, position, rev, synced) "
                "VALUES (?,?,?,?,?,?,?,0)",
                (uid, thread_id, number, text, 'pending', position, new_version))
            changes.append({'id': '#%d' % number, 'number': number, 'uid': uid,
                            'content': text, 'status': 'pending'})
        conn.execute(
            "UPDATE work_threads SET todo_version=?, rev=?, updated_at=CURRENT_TIMESTAMP, "
            "synced=0 WHERE thread_id=?",
            (new_version, new_version, thread_id))
        counts = _todo_counts_conn(conn, thread_id)
    _sync_pending()
    return {'kind': 'todo', 'thread_id': thread_id, 'version': new_version,
            'changes': changes, 'counts': counts}


def update_todo_items(thread_id, updates, base_version=None, require_base=False):
    """批量更新 todo 内容/状态：检查线程版本，全部成功才递增版本。"""
    if not updates:
        raise WorkStateError('items 不能为空', code='empty')
    if require_base and base_version is None:
        raise WorkStateError('缺少 base_version，无法校验并发修改', code='missing_base_version')
    with _work_tx() as conn:
        _ensure_thread_conn(conn, thread_id)
        trow = conn.execute(
            "SELECT todo_version FROM work_threads WHERE thread_id=?", (thread_id,)).fetchone()
        current = int(trow['todo_version'])
        if base_version is not None and int(base_version) != current:
            raise VersionConflict(current, base_version)

        resolved = []
        for u in updates:
            if not isinstance(u, dict):
                raise WorkStateError('items 每一项必须是对象', code='bad_request')
            ident = u.get('id', u.get('number', u.get('uid')))
            row = _todo_lookup(conn, thread_id, ident)
            if row is None:
                raise WorkStateError('todo 不存在：%s' % ident, code='not_found', id=ident)
            has_content = 'content' in u and u.get('content') is not None
            has_status = 'status' in u and u.get('status') is not None
            if not has_content and not has_status:
                raise WorkStateError('需要提供 content 或 status 才能更新', code='bad_request')
            content = row['content']
            status = row['status']
            if has_content:
                content = str(u.get('content') or '').strip()
                if not content:
                    raise WorkStateError('待办内容不能为空', code='empty')
                if len(content) > TODO_MAX_CONTENT_CHARS:
                    raise WorkStateError(
                        '单条待办内容超过上限 %d 字符' % TODO_MAX_CONTENT_CHARS,
                        code='too_long', limit=TODO_MAX_CONTENT_CHARS)
            if has_status:
                status = str(u.get('status') or '').strip()
                if status not in TODO_STATUSES:
                    raise WorkStateError(
                        '非法状态：%s（可选 %s）' % (status, '/'.join(TODO_STATUSES)),
                        code='invalid_status', status=status)
            resolved.append((row, content, status))

        changed_rows = []
        for row, content, status in resolved:
            if content == row['content'] and status == row['status']:
                continue
            changed_rows.append((row, content, status))

        new_version = current
        changes = []
        if changed_rows:
            new_version = current + 1
            for row, content, status in changed_rows:
                if status == 'done' and row['status'] != 'done':
                    completed_expr = 'CURRENT_TIMESTAMP'
                elif status != 'done':
                    completed_expr = 'NULL'
                else:
                    completed_expr = None
                if completed_expr is None:
                    conn.execute(
                        "UPDATE todo_items SET content=?, status=?, updated_at=CURRENT_TIMESTAMP, "
                        "rev=?, synced=0 WHERE uid=?",
                        (content, status, new_version, row['uid']))
                else:
                    conn.execute(
                        "UPDATE todo_items SET content=?, status=?, updated_at=CURRENT_TIMESTAMP, "
                        "completed_at=%s, rev=?, synced=0 WHERE uid=?" % completed_expr,
                        (content, status, new_version, row['uid']))
                changes.append({'id': '#%d' % int(row['number']),
                                'number': int(row['number']), 'uid': row['uid'],
                                'content': content, 'status': status})
            conn.execute(
                "UPDATE work_threads SET todo_version=?, rev=?, updated_at=CURRENT_TIMESTAMP, "
                "synced=0 WHERE thread_id=?",
                (new_version, new_version, thread_id))
        counts = _todo_counts_conn(conn, thread_id)
    if changed_rows:
        _sync_pending()
    return {'kind': 'todo', 'thread_id': thread_id, 'version': new_version,
            'changes': changes, 'counts': counts}


def delete_todo_item(thread_id, identifier, base_version=None):
    """用户删除 todo：写删除墓碑（不物理删行），递增线程版本。"""
    with _work_tx() as conn:
        _ensure_thread_conn(conn, thread_id)
        trow = conn.execute(
            "SELECT todo_version FROM work_threads WHERE thread_id=?", (thread_id,)).fetchone()
        current = int(trow['todo_version'])
        if base_version is not None and int(base_version) != current:
            raise VersionConflict(current, base_version)
        row = _todo_lookup(conn, thread_id, identifier)
        if row is None:
            raise WorkStateError('todo 不存在：%s' % identifier, code='not_found', id=identifier)
        new_version = current + 1
        conn.execute(
            "UPDATE todo_items SET deleted_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP, "
            "rev=?, synced=0 WHERE uid=?", (new_version, row['uid']))
        conn.execute(
            "UPDATE work_threads SET todo_version=?, rev=?, updated_at=CURRENT_TIMESTAMP, "
            "synced=0 WHERE thread_id=?", (new_version, new_version, thread_id))
        counts = _todo_counts_conn(conn, thread_id)
    _sync_pending()
    return {'kind': 'todo', 'thread_id': thread_id, 'version': new_version,
            'deleted': {'id': '#%d' % int(row['number']), 'number': int(row['number']),
                        'uid': row['uid']},
            'changes': [{'id': '#%d' % int(row['number']),
                         'number': int(row['number']), 'uid': row['uid'],
                         'deleted': True}],
            'counts': counts}


# ============= 摘要版本 =============
def _summary_dict(row):
    if not row:
        return None
    d = dict(row)
    if 'content' in d:
        d['length'] = len(d.get('content') or '')
    d['version'] = int(d.get('version') or 0)
    for key in ('created_at', 'applied_at', 'updated_at'):
        if key in d:
            d[key] = _json_ts(d[key])
    return d


def get_current_summary_version(thread_id):
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM summary_versions WHERE thread_id=?",
            (thread_id,)).fetchone()
    return int(row['v'])


def get_current_summary(thread_id):
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT * FROM summary_versions WHERE thread_id=? ORDER BY version DESC LIMIT 1",
            (thread_id,)).fetchone()
    return _summary_dict(row)


def get_summary_version(thread_id, version):
    try:
        version = int(version)
    except (TypeError, ValueError):
        return None
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT * FROM summary_versions WHERE thread_id=? AND version=?",
            (thread_id, version)).fetchone()
    return _summary_dict(row)


def list_summary_versions(thread_id):
    with _sqlite_conn() as conn:
        rows = conn.execute(
            "SELECT uid, thread_id, version, source, session_id, created_at, "
            "LENGTH(content) AS length FROM summary_versions WHERE thread_id=? "
            "ORDER BY version DESC", (thread_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['created_at'] = _json_ts(d.get('created_at'))
        out.append(d)
    return out


def _validate_summary_content(content):
    if not isinstance(content, str):
        raise WorkStateError('摘要内容必须是字符串', code='bad_request')
    text = content.strip()
    if not text:
        raise WorkStateError('摘要内容不能为空', code='empty')
    if len(text) > SUMMARY_MAX_CHARS:
        raise WorkStateError(
            '摘要超过单份上限 %d 字符（当前 %d），已拒绝保存；请精简内容或分次提交'
            % (SUMMARY_MAX_CHARS, len(text)),
            code='too_long', limit=SUMMARY_MAX_CHARS, length=len(text))
    return text


def save_summary(thread_id, content, source=SOURCE_USER_EDIT, session_id='',
                 expected_version=None):
    """保存不可变摘要新版本；expected_version 不符时抛 VersionConflict 不覆盖。"""
    text = _validate_summary_content(content)
    with _work_tx() as conn:
        _ensure_thread_conn(conn, thread_id)
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM summary_versions WHERE thread_id=?",
            (thread_id,)).fetchone()
        current = int(row['v'])
        if expected_version is not None and int(expected_version) != current:
            raise VersionConflict(current, expected_version)
        version = current + 1
        uid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO summary_versions (uid, thread_id, version, content, source, session_id, synced) "
            "VALUES (?,?,?,?,?,?,0)",
            (uid, thread_id, version, text, source or SOURCE_USER_EDIT, session_id or ''))
        created = conn.execute(
            "SELECT created_at FROM summary_versions WHERE uid=?", (uid,)).fetchone()['created_at']
    _sync_pending()
    result = {'uid': uid, 'thread_id': thread_id, 'version': version,
              'content': text, 'length': len(text),
              'source': source or SOURCE_USER_EDIT,
              'session_id': session_id or '', 'created_at': _json_ts(created)}
    _prune_summary_versions_after_save(thread_id)
    return result


def save_summary_and_handoff(thread_id, content, source=SOURCE_MODEL_COMPRESS,
                             session_id='', reason='compress'):
    """压缩工具：同事务写不可变摘要版本 + 待接走交接记录。"""
    text = _validate_summary_content(content)
    handoff_uid = uuid.uuid4().hex
    with _work_tx() as conn:
        _ensure_thread_conn(conn, thread_id)
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM summary_versions WHERE thread_id=?",
            (thread_id,)).fetchone()
        version = int(row['v']) + 1
        uid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO summary_versions (uid, thread_id, version, content, source, session_id, synced) "
            "VALUES (?,?,?,?,?,?,0)",
            (uid, thread_id, version, text, source or SOURCE_MODEL_COMPRESS, session_id or ''))
        # 同一线程只保留一份待生效交接：旧的标记已失效（保留记录）
        conn.execute(
            "UPDATE thread_handoffs SET applied=1, applied_session='', applied_at=CURRENT_TIMESTAMP, "
            "rev=rev+1, updated_at=CURRENT_TIMESTAMP, synced=0 "
            "WHERE thread_id=? AND applied=0", (thread_id,))
        conn.execute(
            "INSERT INTO thread_handoffs "
            "(uid, thread_id, session_id, applied, applied_session, reason, rev, synced) "
            "VALUES (?,?,?,0,'',?,1,0)",
            (handoff_uid, thread_id, session_id or '', reason or 'compress'))
        created = conn.execute(
            "SELECT created_at FROM summary_versions WHERE uid=?", (uid,)).fetchone()['created_at']
    _sync_pending()
    summary = {'uid': uid, 'thread_id': thread_id, 'version': version,
               'content': text, 'length': len(text),
               'source': source or SOURCE_MODEL_COMPRESS,
               'session_id': session_id or '', 'created_at': _json_ts(created)}
    handoff = {'uid': handoff_uid, 'thread_id': thread_id,
               'session_id': session_id or '', 'reason': reason or 'compress'}
    _prune_summary_versions_after_save(thread_id)
    return {'summary': summary, 'handoff': handoff}


def prune_summary_versions(thread_id, keep=None):
    """公开的摘要版本清理入口（保留最新若干版本 + 被 session_work 引用的版本）。"""
    return _prune_summary_versions_after_save(thread_id, keep=keep)


def _prune_summary_versions_after_save(thread_id, keep=None):
    """只保留最新若干版本以及被 session_work 引用的版本（不影响当前摘要）。"""
    keep = SUMMARY_KEEP_VERSIONS if keep is None else int(keep)
    if keep < 1:
        keep = 1
    try:
        with _sqlite_conn() as conn:
            versions = conn.execute(
                "SELECT version FROM summary_versions WHERE thread_id=? ORDER BY version DESC",
                (thread_id,)).fetchall()
            if len(versions) <= keep:
                return
            pinned = set()
            for r in conn.execute(
                    "SELECT sw.pinned_summary_version AS v FROM session_work sw "
                    "WHERE sw.thread_id=? AND sw.pinned_summary_version IS NOT NULL",
                    (thread_id,)).fetchall():
                pinned.add(int(r['v']))
            keep_versions = set(int(r['version']) for r in versions[:keep])
            keep_versions |= pinned
            drop = [int(r['version']) for r in versions if int(r['version']) not in keep_versions]
            for v in drop:
                conn.execute(
                    "DELETE FROM summary_versions WHERE thread_id=? AND version=?",
                    (thread_id, v))
            conn.commit()
    except sqlite3.Error:
        pass


# ============= 交接记录 =============
def pending_handoff(include_content=True):
    """取最近一条未接走的交接记录；不固定版本，按需返回当时最新摘要。

    顺带惰性导入升级后仍可能出现的旧实现 `<history>` 待生效记录（每个旧 uid 只导入一次）。
    """
    try:
        with _work_tx() as mconn:
            _migrate_legacy_handoffs_conn(mconn)
    except sqlite3.Error:
        pass
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT * FROM thread_handoffs WHERE applied=0 ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        for key in ('created_at', 'updated_at', 'applied_at'):
            if key in result:
                result[key] = _json_ts(result[key])
        vrow = conn.execute(
            "SELECT version FROM summary_versions WHERE thread_id=? "
            "ORDER BY version DESC LIMIT 1", (row['thread_id'],)).fetchone()
        version = int(vrow['version']) if vrow else 0
        result['summary_version'] = version
        if include_content and version:
            crow = conn.execute(
                "SELECT content FROM summary_versions WHERE thread_id=? AND version=?",
                (row['thread_id'], version)).fetchone()
            result['content'] = crow['content'] if crow else ''
        return result


def claim_handoff(handoff_uid, session_id, pinned_summary_version='latest'):
    """接走交接记录：创建/选定会话，继承线程，固定当时的摘要版本并标记已接走。"""
    with _work_tx() as conn:
        row = conn.execute(
            "SELECT * FROM thread_handoffs WHERE uid=?", (handoff_uid,)).fetchone()
        if row is None:
            return None
        if int(row['applied'] or 0):
            latest = conn.execute(
                "SELECT COALESCE(MAX(version),0) AS v FROM summary_versions WHERE thread_id=?",
                (row['thread_id'],)).fetchone()['v']
            return {'uid': row['uid'], 'thread_id': row['thread_id'],
                    'session_id': row['session_id'], 'applied_session': row['applied_session'],
                    'summary_version': int(latest), 'already_applied': True}
        thread_id = row['thread_id']
        _ensure_thread_conn(conn, thread_id)
        conn.execute(
            "INSERT INTO chat_sessions (id, synced) VALUES (?, 0) "
            "ON CONFLICT(id) DO UPDATE SET status='active', updated_at=CURRENT_TIMESTAMP, synced=0",
            (session_id,))
        if pinned_summary_version == 'latest' or pinned_summary_version is None:
            vrow = conn.execute(
                "SELECT COALESCE(MAX(version),0) AS v FROM summary_versions WHERE thread_id=?",
                (thread_id,)).fetchone()
            version = int(vrow['v'])
        else:
            version = int(pinned_summary_version)
        pinned = version if version > 0 else None
        existing = conn.execute(
            "SELECT session_id FROM session_work WHERE session_id=?", (session_id,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE session_work SET thread_id=?, pinned_summary_version=?, "
                "pinned_at=CASE WHEN ? IS NULL THEN NULL ELSE CURRENT_TIMESTAMP END, "
                "rev=rev+1, synced=0 WHERE session_id=?",
                (thread_id, pinned, pinned, session_id))
        else:
            conn.execute(
                "INSERT INTO session_work (session_id, thread_id, pinned_summary_version, "
                "pinned_at, rev, synced) VALUES (?,?,?,CASE WHEN ? IS NULL THEN NULL "
                "ELSE CURRENT_TIMESTAMP END,1,0)",
                (session_id, thread_id, pinned, pinned))
        conn.execute(
            "UPDATE thread_handoffs SET applied=1, applied_session=?, applied_at=CURRENT_TIMESTAMP, "
            "rev=rev+1, updated_at=CURRENT_TIMESTAMP, synced=0 WHERE uid=?",
            (session_id, handoff_uid))
    _sync_pending()
    return {'uid': handoff_uid, 'thread_id': thread_id, 'session_id': session_id,
            'summary_version': version, 'pinned_summary_version': pinned,
            'already_applied': False}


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


# ============= 上下文交接（兼容旧入口） =============
def _supersede_pending_handoffs():
    """旧版兼容：标记旧的 chat_messages 待生效交接为已失效（新逻辑用 thread_handoffs）。"""
    with _sqlite_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO handoff_applied (uid, applied_session) "
            "SELECT uid, '' FROM chat_messages WHERE role=? AND substr(content, 1, ?) = ?",
            (INSERT_USER_ROLE, len(HANDOFF_OPEN), HANDOFF_OPEN))
        conn.commit()


def save_handoff(session_id, body):
    """旧接口兼容（仅本地确定性压缩兜底会调用）。

    正式摘要版本由 compress_context -> save_summary_and_handoff 写 summary_versions；
    本地兜底摘要只作为当前内存上下文的压缩结果，**不得**生成摘要版本、写 chat_messages
    或创建交接记录。这里保留签名与返回值供旧调用方/测试使用。
    """
    text = (body or '').strip()
    if not text:
        raise ValueError('交接文档内容为空')
    return uuid.uuid4().hex, len(text)


def apply_handoff(uid, session_id):
    """兼容旧接口：标记交接记录已在 session_id 生效。"""
    if not uid:
        return
    with _work_tx() as conn:
        row = conn.execute(
            "SELECT uid FROM thread_handoffs WHERE uid=?", (uid,)).fetchone()
        if row:
            conn.execute(
                "UPDATE thread_handoffs SET applied=1, applied_session=?, "
                "applied_at=CURRENT_TIMESTAMP, rev=rev+1, updated_at=CURRENT_TIMESTAMP, "
                "synced=0 WHERE uid=?", (session_id or '', uid))
        else:
            conn.execute(
                "INSERT INTO handoff_applied (uid, applied_session) VALUES (?, ?) "
                "ON CONFLICT(uid) DO UPDATE SET applied_session=excluded.applied_session, "
                "applied_at=CURRENT_TIMESTAMP", (uid, session_id or ''))
    _sync_pending()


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
    """把 SQLite 中 synced=0 的会话/消息/工作状态推送到在线 MySQL。

    - 开启条件：只有 resolve_backend 判定 `DB_ONLINE and DB_CONFIGURED` 才置 _sync_enabled；
      否则本函数直接返回——纯本地模式不推送是设计行为，不要改成"配置齐了自动补推"。
    - 幂等：会话按主键 id upsert，消息按唯一索引 uid 去重，摘要版本按 uid 只增不改；
    - Todo 带单调 rev，MySQL 仅在传入 rev 更大时更新；删除走墓碑，不物理删远端行，
      较晚到达的旧更新不会把已删项写回来；
    - 线程 todo 版本与交接记录同样按 rev 比较，旧推送不覆盖新状态；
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
            threads = conn.execute(
                "SELECT thread_id, todo_version, rev, created_at, updated_at "
                "FROM work_threads WHERE synced=0"
            ).fetchall()
            session_work = conn.execute(
                "SELECT session_id, thread_id, pinned_summary_version, pinned_at, rev "
                "FROM session_work WHERE synced=0"
            ).fetchall()
            todos = conn.execute(
                "SELECT uid, thread_id, number, content, status, position, created_at, "
                "updated_at, completed_at, deleted_at, rev FROM todo_items "
                "WHERE synced=0 ORDER BY rowid"
            ).fetchall()
            summaries = conn.execute(
                "SELECT uid, thread_id, version, content, source, session_id, created_at "
                "FROM summary_versions WHERE synced=0 ORDER BY rowid"
            ).fetchall()
            handoffs = conn.execute(
                "SELECT uid, thread_id, session_id, applied, applied_session, applied_at, "
                "reason, rev, created_at, updated_at FROM thread_handoffs WHERE synced=0"
            ).fetchall()

        if not any((sessions, messages, threads, session_work, todos, summaries, handoffs)):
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
                for t in threads:
                    cur.execute(
                        "INSERT INTO work_threads (thread_id, todo_version, rev, created_at, updated_at) "
                        "VALUES (%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE "
                        "todo_version=IF(VALUES(rev) > rev, VALUES(todo_version), todo_version), "
                        "updated_at=IF(VALUES(rev) > rev, VALUES(updated_at), updated_at), "
                        "rev=GREATEST(rev, VALUES(rev))",
                        (t['thread_id'], t['todo_version'], t['rev'],
                         t['created_at'], t['updated_at']))
                for sw in session_work:
                    cur.execute(
                        "INSERT INTO session_work (session_id, thread_id, pinned_summary_version, pinned_at, rev) "
                        "VALUES (%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE "
                        "thread_id=IF(VALUES(rev) > rev, VALUES(thread_id), thread_id), "
                        "pinned_summary_version=IF(VALUES(rev) > rev, VALUES(pinned_summary_version), pinned_summary_version), "
                        "pinned_at=IF(VALUES(rev) > rev, VALUES(pinned_at), pinned_at), "
                        "rev=GREATEST(rev, VALUES(rev))",
                        (sw['session_id'], sw['thread_id'], sw['pinned_summary_version'],
                         sw['pinned_at'], sw['rev']))
                for td in todos:
                    cur.execute(
                        "INSERT INTO todo_items (uid, thread_id, number, content, status, position, "
                        "created_at, updated_at, completed_at, deleted_at, rev) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE "
                        "thread_id=IF(VALUES(rev) > rev, VALUES(thread_id), thread_id), "
                        "number=IF(VALUES(rev) > rev, VALUES(number), number), "
                        "content=IF(VALUES(rev) > rev, VALUES(content), content), "
                        "status=IF(VALUES(rev) > rev, VALUES(status), status), "
                        "position=IF(VALUES(rev) > rev, VALUES(position), position), "
                        "updated_at=IF(VALUES(rev) > rev, VALUES(updated_at), updated_at), "
                        "completed_at=IF(VALUES(rev) > rev, VALUES(completed_at), completed_at), "
                        "deleted_at=IF(VALUES(rev) > rev, VALUES(deleted_at), deleted_at), "
                        "rev=GREATEST(rev, VALUES(rev))",
                        (td['uid'], td['thread_id'], td['number'], td['content'], td['status'],
                         td['position'], td['created_at'], td['updated_at'], td['completed_at'],
                         td['deleted_at'], td['rev']))
                for sm in summaries:
                    cur.execute(
                        "INSERT INTO summary_versions (uid, thread_id, version, content, source, session_id, created_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE uid=VALUES(uid)",
                        (sm['uid'], sm['thread_id'], sm['version'], sm['content'],
                         sm['source'], sm['session_id'], sm['created_at']))
                for h in handoffs:
                    cur.execute(
                        "INSERT INTO thread_handoffs (uid, thread_id, session_id, applied, "
                        "applied_session, applied_at, reason, rev, created_at, updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE "
                        "thread_id=IF(VALUES(rev) > rev, VALUES(thread_id), thread_id), "
                        "session_id=IF(VALUES(rev) > rev, VALUES(session_id), session_id), "
                        "applied=IF(VALUES(rev) > rev, VALUES(applied), applied), "
                        "applied_session=IF(VALUES(rev) > rev, VALUES(applied_session), applied_session), "
                        "applied_at=IF(VALUES(rev) > rev, VALUES(applied_at), applied_at), "
                        "reason=IF(VALUES(rev) > rev, VALUES(reason), reason), "
                        "updated_at=IF(VALUES(rev) > rev, VALUES(updated_at), updated_at), "
                        "rev=GREATEST(rev, VALUES(rev))",
                        (h['uid'], h['thread_id'], h['session_id'], h['applied'],
                         h['applied_session'], h['applied_at'], h['reason'], h['rev'],
                         h['created_at'], h['updated_at']))
            mconn.commit()

        # MySQL 提交成功后才标记已同步（失败则保留待重试）；
        # 带 rev 的表只标记本次推送的 rev，避免同步期间产生的新版本被误标已同步。
        with _sqlite_conn() as conn:
            if sessions:
                conn.executemany("UPDATE chat_sessions SET synced=1 WHERE id=?",
                                 [(s['id'],) for s in sessions])
            if messages:
                conn.executemany("UPDATE chat_messages SET synced=1 WHERE id=?",
                                 [(m['id'],) for m in messages])
            if threads:
                conn.executemany(
                    "UPDATE work_threads SET synced=1 WHERE thread_id=? AND rev=?",
                    [(t['thread_id'], t['rev']) for t in threads])
            if session_work:
                conn.executemany(
                    "UPDATE session_work SET synced=1 WHERE session_id=? AND rev=?",
                    [(sw['session_id'], sw['rev']) for sw in session_work])
            if todos:
                conn.executemany(
                    "UPDATE todo_items SET synced=1 WHERE uid=? AND rev=?",
                    [(td['uid'], td['rev']) for td in todos])
            if summaries:
                conn.executemany(
                    "UPDATE summary_versions SET synced=1 WHERE uid=?",
                    [(sm['uid'],) for sm in summaries])
            if handoffs:
                conn.executemany(
                    "UPDATE thread_handoffs SET synced=1 WHERE uid=? AND rev=?",
                    [(h['uid'], h['rev']) for h in handoffs])
            conn.commit()
    except Exception as e:
        events.ev_warning(f"同步到在线 MySQL 失败（数据已安全保存于本地 SQLite，将在下次启动/写入时重试）：{e}",
                          code="mysql_sync_failed")


# ============= 工具调用配对（历史合法性） =============
# 协议硬约束：assistant 的每个 tool_calls 后面必须紧跟对应的 tool 消息，
# 否则整条请求直接 400 且不可重试。以下函数负责让"落库"和"重放"两侧都满足它。
def sanitize_tool_arguments(raw):
    """把工具调用 arguments 规整为合法 JSON 字符串。

    模型偶尔会生成损坏的工具参数（例如复杂 anyOf schema 下漏/多转义引号）。
    执行侧会把这类调用按"参数不合法"回传错误让模型自纠；但原始坏串若随
    tool_calls / output_items 回放，严格网关会在下一轮直接 400，整会话报废。
    所以落库和发送前统一兜底：合法字符串原样保留，dict/list 序列化，其它
    非法值替换为 "{}"。这里只保证协议可重放，不改变本次工具执行语义。
    """
    if isinstance(raw, str):
        try:
            json.loads(raw)
            return raw
        except (ValueError, TypeError):
            return "{}"
    if isinstance(raw, (dict, list)):
        try:
            return json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):
            return "{}"
    return "{}"


def _sanitize_tool_call_dict(tc):
    """返回参数已清洗的工具调用副本；非 dict 或无需改动时原样返回。"""
    if not isinstance(tc, dict):
        return tc
    fn = tc.get('function')
    if not isinstance(fn, dict):
        return tc
    clean = sanitize_tool_arguments(fn.get('arguments'))
    if clean == fn.get('arguments'):
        return tc
    out = dict(tc)
    nfn = dict(fn)
    nfn['arguments'] = clean
    out['function'] = nfn
    return out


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

        calls = []
        for tc in (m.get('tool_calls') or []):
            if _tool_call_id(tc) not in paired:
                continue
            calls.append(_sanitize_tool_call_dict(tc))
        items = []
        for it in (m.get('output_items') or []):
            if _is_function_call_item(it):
                if it.get('call_id') not in paired:
                    continue
                clean = sanitize_tool_arguments(it.get('arguments'))
                if clean != it.get('arguments'):
                    it = dict(it)
                    it['arguments'] = clean
            items.append(it)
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
        # <todo version=...> 块保留 insert_user 角色，供重放时按角色+内容识别。
        role = _chat_role(row['role'])
        content = row['content'] or ''
        if (row['role'] == INSERT_USER_ROLE
                and content.startswith('<todo version=')):
            role = INSERT_USER_ROLE
        if role == 'assistant' and row['tool_calls_json']:
            m = {
                'role': 'assistant',
                'content': content,
                'tool_calls': json.loads(row['tool_calls_json']),
            }
            if row['reasoning_content']:
                m['reasoning_content'] = row['reasoning_content']
            if row['output_items_json']:
                m['output_items'] = json.loads(row['output_items_json'])
            msgs.append(m)
        else:
            m = {'role': role, 'content': content}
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
