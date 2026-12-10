PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS account (
    id            INTEGER PRIMARY KEY,
    wxid_hash     TEXT UNIQUE NOT NULL,
    display_name  TEXT,
    is_disposable INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat (
    id           INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES account(id),
    chat_key     TEXT NOT NULL UNIQUE,
    type         TEXT NOT NULL DEFAULT 'group',
    name         TEXT,
    owner_key    TEXT,
    member_count INTEGER,
    is_archived  INTEGER NOT NULL DEFAULT 0,
    last_sync_at INTEGER,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS participant (
    id           INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES account(id),
    wxid_hash    TEXT NOT NULL,
    display_name TEXT,
    remark       TEXT,
    alias_json   TEXT,
    first_seen   INTEGER,
    last_seen    INTEGER,
    nick_name    TEXT NOT NULL DEFAULT '',
    pinyin       TEXT NOT NULL DEFAULT '',
    role         TEXT NOT NULL DEFAULT '',
    merged_into  INTEGER,
    UNIQUE(account_id, wxid_hash)
);

-- 群成员关系。消息只能证明"谁说过话"，通讯录要知道"谁在群里"，
-- 沉默成员只能从微信的群名册里来，所以必须单独存一张表。
CREATE TABLE IF NOT EXISTS chat_member (
    chat_id        INTEGER NOT NULL REFERENCES chat(id),
    participant_id INTEGER NOT NULL REFERENCES participant(id),
    group_nick     TEXT NOT NULL DEFAULT '',
    is_owner       INTEGER NOT NULL DEFAULT 0,
    last_seen      INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(chat_id, participant_id)
);

CREATE TABLE IF NOT EXISTS message (
    id             INTEGER PRIMARY KEY,
    chat_id        INTEGER NOT NULL REFERENCES chat(id),
    participant_id INTEGER REFERENCES participant(id),
    server_id      TEXT,
    sent_at        INTEGER NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'text',
    text           TEXT NOT NULL DEFAULT '',
    tokens         TEXT NOT NULL DEFAULT '',
    raw            TEXT,
    status         TEXT NOT NULL DEFAULT 'normal',
    source         TEXT NOT NULL DEFAULT '',
    is_noise       INTEGER NOT NULL DEFAULT 0,
    suspected_dup  INTEGER NOT NULL DEFAULT 0,
    time_suspect   INTEGER NOT NULL DEFAULT 0,
    dedupe_key     TEXT NOT NULL,
    dup_key2       TEXT,
    created_at     TEXT NOT NULL,
    UNIQUE(chat_id, dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_msg_chat_time ON message(chat_id, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_msg_time      ON message(sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_msg_sender    ON message(participant_id, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_msg_dup2      ON message(chat_id, dup_key2);
CREATE INDEX IF NOT EXISTS idx_msg_kind      ON message(kind);
-- 成员列表要显示"这个人在哪几个群"，按 participant_id 反查 chat_member。
-- 这张表的主键是 (chat_id, participant_id)，反查没有索引，300 行列表会全表扫。
CREATE INDEX IF NOT EXISTS idx_cm_ppl        ON chat_member(participant_id);

CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
    tokens,
    content='message',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS message_ai AFTER INSERT ON message BEGIN
    INSERT INTO message_fts(rowid, tokens) VALUES (new.id, new.tokens);
END;

CREATE TRIGGER IF NOT EXISTS message_ad AFTER DELETE ON message BEGIN
    INSERT INTO message_fts(message_fts, rowid, tokens) VALUES ('delete', old.id, old.tokens);
END;

CREATE TRIGGER IF NOT EXISTS message_au AFTER UPDATE OF tokens ON message BEGIN
    INSERT INTO message_fts(message_fts, rowid, tokens) VALUES ('delete', old.id, old.tokens);
    INSERT INTO message_fts(rowid, tokens) VALUES (new.id, new.tokens);
END;

CREATE TABLE IF NOT EXISTS attachment (
    id         INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES message(id) ON DELETE CASCADE,
    type       TEXT,
    filename   TEXT,
    size       INTEGER,
    md5        TEXT,
    local_path TEXT,
    is_expired INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_att_md5 ON attachment(md5);
CREATE INDEX IF NOT EXISTS idx_att_msg ON attachment(message_id);

-- 附件的内容分类：名单 / 报名表 / 证明 / 通知 / 流程 / 课程 / 活动 / 剧本。
-- 和扩展名分类分开：扩展名是"格式"，这个是"用途"。单独一张表而不是给
-- attachment 加列，是因为它随时可能整表重算（改词表），而 attachment 是
-- 归档结果，重算不该碰它。
CREATE TABLE IF NOT EXISTS file_topic (
    att_id INTEGER PRIMARY KEY REFERENCES attachment(id) ON DELETE CASCADE,
    topic  TEXT NOT NULL DEFAULT '',
    score  INTEGER NOT NULL DEFAULT 0,
    hits   TEXT,
    at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ftopic_topic ON file_topic(topic);

-- 分类类型。内置那 9 类由 filetopic 的自动分类器产出，这里也落一份，
-- 是为了让用户能改名、调顺序；自定义分类是用户自己加的，自动分类器不认，
-- 只能靠手动指定（attachment.cat_override）。
-- key 一旦定下就不改——attachment.cat_override 和 file_folder.cat 都按它引用。
CREATE TABLE IF NOT EXISTS file_cat (
    key     TEXT PRIMARY KEY,
    label   TEXT NOT NULL,
    sort    INTEGER NOT NULL DEFAULT 100,
    builtin INTEGER NOT NULL DEFAULT 0,
    at      TEXT NOT NULL
);

-- 分类下的文件夹。用户要"像资源管理器那样建文件夹"，
-- 所以是真目录（rel 是相对资料库根的路径），不是虚拟分组——
-- 打开资料库目录时能看见，自己用资源管理器也能进出。
-- 只做一层：分类 → 文件夹 → 文件。再往下嵌套对"按分类归集"没意义，
-- 反而让"这个文件在哪个分类"变得难答。
CREATE TABLE IF NOT EXISTS file_folder (
    id   INTEGER PRIMARY KEY,
    cat  TEXT NOT NULL,
    name TEXT NOT NULL,
    rel  TEXT NOT NULL,
    at   TEXT NOT NULL,
    UNIQUE(cat, name)
);

CREATE INDEX IF NOT EXISTS idx_ffolder_cat ON file_folder(cat);

CREATE TABLE IF NOT EXISTS cursor (
    source    TEXT NOT NULL,
    chat_key  TEXT NOT NULL DEFAULT '',
    last_seq  TEXT,
    last_ts   INTEGER,
    extra     TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source, chat_key)
);

-- 迁移版本。老库升级时新增的抽取功能要靠它触发一次全量重扫：
-- 消息的 enriched=1 表示"整理过了"，但新功能上线前整理过的消息
-- 并没有被新规则看过，不重扫就永远是空的。
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tag (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    grp  TEXT
);

CREATE TABLE IF NOT EXISTS msg_tag (
    message_id INTEGER NOT NULL REFERENCES message(id) ON DELETE CASCADE,
    tag_id     INTEGER NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
    source     TEXT NOT NULL DEFAULT 'human',
    PRIMARY KEY (message_id, tag_id)
);

CREATE TABLE IF NOT EXISTS digest (
    id          INTEGER PRIMARY KEY,
    scope       TEXT NOT NULL,
    range_start INTEGER,
    range_end   INTEGER,
    content     TEXT,
    model       TEXT,
    human_edit  TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_log (
    id         INTEGER PRIMARY KEY,
    source     TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at   TEXT,
    pulled     INTEGER NOT NULL DEFAULT 0,
    inserted   INTEGER NOT NULL DEFAULT 0,
    merged     INTEGER NOT NULL DEFAULT 0,
    error      TEXT
);

-- 待办：从消息里抽出来的"要做的事"。
-- 与消息是弱引用（ON DELETE SET NULL）：消息被清掉，待办还在，用户已经看过它了。
CREATE TABLE IF NOT EXISTS todo (
    id         INTEGER PRIMARY KEY,
    chat_id    INTEGER NOT NULL REFERENCES chat(id),
    message_id INTEGER REFERENCES message(id) ON DELETE SET NULL,
    text       TEXT NOT NULL,
    owner      TEXT,
    due_at     INTEGER,
    priority   TEXT NOT NULL DEFAULT 'normal',
    status     TEXT NOT NULL DEFAULT 'open',
    dedupe     TEXT NOT NULL,
    evidence   TEXT,
    created_at TEXT NOT NULL,
    done_at    TEXT,
    manual     INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, dedupe)
);

CREATE INDEX IF NOT EXISTS idx_todo_status ON todo(status, due_at);
CREATE INDEX IF NOT EXISTS idx_todo_chat   ON todo(chat_id, status);
CREATE INDEX IF NOT EXISTS idx_todo_msg    ON todo(message_id);

-- 日程：从消息里抽出来的"某天某时有事"。
-- 与待办分开存：待办是"我要做的"，日程是"什么时候发生什么"，
-- 一条课表通知不是我的待办，但必须出现在日程里。
CREATE TABLE IF NOT EXISTS event (
    id         INTEGER PRIMARY KEY,
    chat_id    INTEGER NOT NULL REFERENCES chat(id),
    message_id INTEGER REFERENCES message(id) ON DELETE SET NULL,
    kind       TEXT NOT NULL DEFAULT 'other',
    title      TEXT NOT NULL,
    start_at   INTEGER NOT NULL,
    end_at     INTEGER,
    all_day    INTEGER NOT NULL DEFAULT 0,
    place      TEXT,
    repeat     TEXT NOT NULL DEFAULT '',
    weekday    INTEGER,
    dedupe     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    -- 1 = 用户自己加的。自动抽的删了会被重扫回来，所以只有手动的能删。
    manual     INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, dedupe)
);

CREATE INDEX IF NOT EXISTS idx_event_start ON event(start_at);
CREATE INDEX IF NOT EXISTS idx_event_kind  ON event(kind, start_at);

-- 接龙 / 报名。
--
-- 微信的接龙有一个反直觉的地方：**每有人加一行，整份名单就重发一遍**。
-- 所以"聚合"不是把多条消息的条目相加（那会把张三算 8 次），
-- 而是把所有快照里的条目取并集——某人最后一条快照里没出现，
-- 不代表他没报名，可能只是他那次发送时并发、漏了后来的人。
--
-- 存下来而不是每次现算，是因为状态要持久：报名结束了、某人补报了，
-- 这些是用户的判断，重扫不能覆盖掉。
CREATE TABLE IF NOT EXISTS relay (
    id         INTEGER PRIMARY KEY,
    chat_id    INTEGER NOT NULL REFERENCES chat(id),
    dedupe     TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL DEFAULT 'relay',   -- relay 接龙 | signup 报名
    first_at   INTEGER NOT NULL DEFAULT 0,
    last_at    INTEGER NOT NULL DEFAULT 0,
    msgs       INTEGER NOT NULL DEFAULT 0,      -- 收到过几版快照
    entries    TEXT NOT NULL DEFAULT '[]',      -- [{idx,name,note,at}]
    extra      TEXT NOT NULL DEFAULT '[]',      -- 手工补的条目（代报、线下报的）
    status     TEXT NOT NULL DEFAULT 'open',    -- open | closed
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(chat_id, dedupe)
);
CREATE INDEX IF NOT EXISTS idx_relay_time ON relay(last_at DESC);
CREATE INDEX IF NOT EXISTS idx_relay_status ON relay(status, last_at DESC);

-- 学期。周次编号的起点。
--
-- 以前 term_start() 是"库里最早一条日程所在的那一周"——只要有一条
-- 随手记的日程在开学前，整个学期的周次就全错一位。所以给一个能改的起点，
-- 算不出来时才退回推算值。
CREATE TABLE IF NOT EXISTS term (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    start_at   INTEGER NOT NULL,
    weeks      INTEGER NOT NULL DEFAULT 20,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 删除墓碑：用户删掉的日程，重扫时不再抽回来。
-- 记录的是事件抽取时的 dedupe 键（不含手工的随机串），
-- 这样"删了这条自动日程"在下次整理时不会又冒出来。
CREATE TABLE IF NOT EXISTS event_tomb (
    dedupe     TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);


-- AI 助手：每次执行的留痕。
-- 提示词也存下来：出了问题能原样复现，而不是靠"当时它说了什么"去猜。
CREATE TABLE IF NOT EXISTS agent_run (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT 'todo',      -- todo | rule
    ref_id      INTEGER,                           -- 待办 id 或规则 id
    title       TEXT NOT NULL DEFAULT '',
    prompt      TEXT NOT NULL DEFAULT '',
    output      TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'running',   -- running | done | error
    error       TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_run ON agent_run(created_at DESC);

-- 自动化：什么时候、拿哪些待办、让模型做什么。
-- 刻意不做 cron 表达式：用户要的是"每天早八点"，不是"0 8 * * *"。
CREATE TABLE IF NOT EXISTS agent_rule (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    prompt      TEXT NOT NULL,
    trigger     TEXT NOT NULL DEFAULT 'daily',     -- daily | new_todo | manual
    at_hour     INTEGER NOT NULL DEFAULT 8,
    scope       TEXT NOT NULL DEFAULT 'today',     -- today | week | open
    enabled     INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    created_at  TEXT NOT NULL
);

-- 对话。一次会话一串消息，跟 agent_run 分开：run 是"一次任务留痕"，
-- 这里是"能接着聊"的上下文，两者的生命周期和读取方式都不一样。
CREATE TABLE IF NOT EXISTS agent_chat (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_chat ON agent_chat(updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_chat_msg (
    id          INTEGER PRIMARY KEY,
    chat_id     INTEGER NOT NULL REFERENCES agent_chat(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,                     -- user | assistant
    content     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'done',      -- running | done | error
    error       TEXT NOT NULL DEFAULT '',
    -- 这一轮查/读过哪些资料库文件，JSON 数组。给界面显示"参考了什么"，
    -- 也让人能核对模型到底看过什么，而不是只信它的话。
    refs        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_chat_msg ON agent_chat_msg(chat_id, id);

-- 图库。群里的图片在 message 里只有一句 `[图片]`，正文是空的，
-- 所以单独建一张索引表：来源信息、同一时段群聊、OCR 文字都收在这里，
-- 图库页的列表/搜索/筛选和问答里的"图1"都只查这一张表。
CREATE TABLE IF NOT EXISTS gallery_img (
    id        INTEGER PRIMARY KEY,
    source    TEXT NOT NULL DEFAULT 'msg',      -- msg 群消息 | lib 资料库 | file 收件箱 | wx 微信缓存
    ref_id    INTEGER NOT NULL DEFAULT 0,       -- message.id / attachment.id
    chat_id   INTEGER,
    chat_key  TEXT NOT NULL DEFAULT '',
    chat_name TEXT NOT NULL DEFAULT '',
    sender    TEXT NOT NULL DEFAULT '',
    sent_at   INTEGER NOT NULL DEFAULT 0,
    path      TEXT NOT NULL DEFAULT '',         -- 原图/解密源文件；空 = 微信没落盘
    filename  TEXT NOT NULL DEFAULT '',
    bytes     INTEGER NOT NULL DEFAULT 0,
    md5       TEXT NOT NULL DEFAULT '',
    ocr_text  TEXT NOT NULL DEFAULT '',
    ocr_state TEXT NOT NULL DEFAULT '',         -- '' 待识别 | done | none | err | off
    note      TEXT NOT NULL DEFAULT '',
    at        TEXT NOT NULL DEFAULT '',
    fmt       TEXT NOT NULL DEFAULT '',         -- jpeg/png/gif/wxgf（微信 .dat 解出来的格式）
    w         INTEGER NOT NULL DEFAULT 0,
    h         INTEGER NOT NULL DEFAULT 0,
    wx_kind   TEXT NOT NULL DEFAULT ''          -- '' 普通文件 | orig 原图 | high 高清 | thumb 缩略图
);
CREATE INDEX IF NOT EXISTS idx_gal_time ON gallery_img(sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_gal_chat ON gallery_img(chat_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_gal_ref
    ON gallery_img(source, ref_id) WHERE source NOT IN ('file', 'wx');
CREATE UNIQUE INDEX IF NOT EXISTS uq_gal_path
    ON gallery_img(path) WHERE source = 'file';
CREATE UNIQUE INDEX IF NOT EXISTS uq_gal_wx
    ON gallery_img(path) WHERE source = 'wx';
