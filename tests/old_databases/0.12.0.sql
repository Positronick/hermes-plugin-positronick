BEGIN TRANSACTION;
CREATE TABLE account_moves (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    profile   TEXT    NOT NULL,
    provider  TEXT    NOT NULL,
    from_id   TEXT    NOT NULL,
    to_id     TEXT,
    why       TEXT    NOT NULL,
    back_at   INTEGER,
    at        INTEGER NOT NULL,
    undone_at INTEGER
);
INSERT INTO "account_moves" VALUES(1,'scout','claude-example','aaaaaaaaaaaaaaaa',NULL,'used_up',NULL,1798210450531,NULL);
CREATE TABLE account_rules (
    scope         TEXT PRIMARY KEY,
    tickets       INTEGER,
    early_percent INTEGER,
    notify        INTEGER,
    updated_at    INTEGER NOT NULL,
    updated_by    TEXT
);
INSERT INTO "account_rules" VALUES('bot:scout',1,NULL,0,1798210450531,'tester');
CREATE TABLE app_chats (
    session_id  TEXT PRIMARY KEY,
    marked_at   REAL NOT NULL,
    app_version TEXT
);
INSERT INTO "app_chats" VALUES('chat-a',1798210450.5335591,'1.2.3');
CREATE TABLE card_events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    bot          TEXT    NOT NULL,
    card         TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    revision     INTEGER NOT NULL,
    at           INTEGER NOT NULL,
    data_json    TEXT    NOT NULL,
    delivered_at INTEGER,
    heard_at     INTEGER
);
INSERT INTO "card_events" VALUES(1,'scout','c1','offer',1,1798210450531,'{}',NULL,NULL);
CREATE TABLE card_messages (
    seq  INTEGER PRIMARY KEY AUTOINCREMENT,
    bot  TEXT    NOT NULL,
    card TEXT    NOT NULL,
    who  TEXT    NOT NULL CHECK (who IN ('person', 'bot', 'app')),
    text TEXT    NOT NULL,
    at   INTEGER NOT NULL
);
INSERT INTO "card_messages" VALUES(1,'scout','c1','person','Hello',1798210450531);
CREATE TABLE cards (
    bot          TEXT    NOT NULL,
    id           TEXT    NOT NULL,
    revision     INTEGER NOT NULL,
    title        TEXT    NOT NULL,
    body         TEXT    NOT NULL,
    actions_json TEXT    NOT NULL,
    origin_json  TEXT    NOT NULL,
    task_json    TEXT,
    expires_at   INTEGER,
    state        TEXT    NOT NULL CHECK (state IN ('open', 'answered', 'withdrawn', 'expired', 'read')),
    project_cwd  TEXT,
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    PRIMARY KEY (bot, id)
);
INSERT INTO "cards" VALUES('scout','c1',1,'A title','A body','[]','{}',NULL,NULL,'open',NULL,1798210450531,1798210450531);
CREATE TABLE memory_review_claim (
    profile    TEXT PRIMARY KEY,
    claimed_at REAL NOT NULL
);
INSERT INTO "memory_review_claim" VALUES('scout',2.5);
CREATE TABLE memory_review_log (
    decision_id  TEXT PRIMARY KEY,
    profile      TEXT    NOT NULL,
    pending_id   TEXT    NOT NULL,
    target       TEXT    NOT NULL,
    created_at   REAL,
    decided_at   REAL    NOT NULL,
    verdict      TEXT    NOT NULL CHECK (verdict IN ('applied', 'rejected', 'failed')),
    rule         TEXT,
    reason       TEXT,
    payload_json TEXT    NOT NULL,
    before_json  TEXT,
    after_json   TEXT,
    undone_at    REAL,
    hold_hash    TEXT
);
INSERT INTO "memory_review_log" VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','scout','p1','memory',NULL,1.5,'failed',NULL,NULL,'{"a": 1}','["before"]',NULL,NULL,'hash');
CREATE TABLE pin_keep (
    chat        TEXT PRIMARY KEY,
    set_by_us   INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
INSERT INTO "pin_keep" VALUES('chat-a',1,1798210450531);
CREATE TABLE pin_seq_floor (
    id  INTEGER PRIMARY KEY CHECK (id = 1),
    seq INTEGER NOT NULL
);
INSERT INTO "pin_seq_floor" VALUES(1,7);
CREATE TABLE pins (
    id          TEXT PRIMARY KEY,
    scope       TEXT    NOT NULL,
    bot         TEXT    NOT NULL,
    chat        TEXT    NOT NULL,
    message_uid TEXT    NOT NULL,
    row_id      INTEGER,
    role        TEXT    NOT NULL,
    snapshot    TEXT    NOT NULL,
    snippet     TEXT    NOT NULL,
    msg_at      INTEGER,
    note        TEXT,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    deleted_at  INTEGER,
    seq         INTEGER NOT NULL,
    updated_by  TEXT
);
INSERT INTO "pins" VALUES('01AAAAAAAAAAAAAAAAAAAAAAAA','chat','scout','chat-a','m1',NULL,'assistant','The whole text','The text',NULL,'keep',1798210450528,1798210450528,NULL,1,'app');
INSERT INTO "pins" VALUES('01BBBBBBBBBBBBBBBBBBBBBBBB','chat','scout','chat-a','m2',NULL,'assistant','The whole text','The text',NULL,NULL,1798210450529,1798210450530,1798210450530,3,'app');
CREATE TABLE plan_mode (
    session_id TEXT PRIMARY KEY,
    "on"       INTEGER NOT NULL,
    since      REAL
);
INSERT INTO "plan_mode" VALUES('chat-a',1,1798210450.5345762);
INSERT INTO "plan_mode" VALUES('chat-b',1,1798210450.5345762);
CREATE TABLE plan_mode_links (
    old_id TEXT NOT NULL,
    new_id TEXT NOT NULL,
    PRIMARY KEY (old_id, new_id)
);
INSERT INTO "plan_mode_links" VALUES('chat-a','chat-b');
CREATE TABLE proxy_runtime (
    pid        INTEGER PRIMARY KEY,
    role       TEXT    NOT NULL,
    hermes     TEXT,
    started_at INTEGER NOT NULL,
    applied    TEXT    NOT NULL,
    skipped    TEXT    NOT NULL
);
INSERT INTO "proxy_runtime" VALUES(4242,'gateway','1.0.8',1,'[]','[]');
CREATE TABLE proxy_settings (
    scope             TEXT PRIMARY KEY,
    enabled           INTEGER,
    base_url          TEXT,
    backoff_seconds   INTEGER,
    prefer_remembered INTEGER,
    updated_at        INTEGER NOT NULL,
    updated_by        TEXT
);
INSERT INTO "proxy_settings" VALUES('global',1,'http://127.0.0.1:3456',NULL,NULL,1798210450532,'app');
INSERT INTO "proxy_settings" VALUES('bot:scout',0,NULL,NULL,NULL,1798210450532,'app');
CREATE TABLE quota_seen (
    profile       TEXT NOT NULL,
    provider      TEXT NOT NULL,
    account       TEXT NOT NULL,
    windows       TEXT,
    as_of         INTEGER,
    blocked_until INTEGER,
    PRIMARY KEY (profile, provider, account)
);
INSERT INTO "quota_seen" VALUES('scout','claude-example','aaaaaaaaaaaaaaaa','[]',1798210450531,NULL);
CREATE TABLE schema_version (v INTEGER NOT NULL);
INSERT INTO "schema_version" VALUES(1);
INSERT INTO "schema_version" VALUES(2);
INSERT INTO "schema_version" VALUES(3);
INSERT INTO "schema_version" VALUES(4);
INSERT INTO "schema_version" VALUES(5);
INSERT INTO "schema_version" VALUES(6);
INSERT INTO "schema_version" VALUES(7);
CREATE TABLE ticket_meta (
    board      TEXT    NOT NULL,
    task_id    TEXT    NOT NULL,
    size       TEXT,
    due        TEXT,
    milestone  INTEGER,
    updated_at INTEGER NOT NULL,
    updated_by TEXT,
    PRIMARY KEY (board, task_id)
);
INSERT INTO "ticket_meta" VALUES('web','t_one','M','2027-01-31',1,1798210450525,'scout');
INSERT INTO "ticket_meta" VALUES('web','t_two','',NULL,NULL,1798210450527,'app');
CREATE INDEX pins_chat_seq ON pins (chat, seq);
CREATE INDEX pins_seq ON pins (seq);
CREATE UNIQUE INDEX pins_live_unique
    ON pins (scope, chat, message_uid) WHERE deleted_at IS NULL;
CREATE INDEX memory_review_log_profile ON memory_review_log (profile, decided_at);
CREATE INDEX plan_mode_links_new ON plan_mode_links (new_id);
CREATE INDEX card_messages_card ON card_messages (bot, card, seq);
CREATE INDEX card_events_card ON card_events (bot, card, seq);
CREATE INDEX card_events_rate ON card_events (bot, kind, at);
CREATE INDEX account_moves_profile ON account_moves (profile, id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('card_messages',1);
INSERT INTO "sqlite_sequence" VALUES('card_events',1);
INSERT INTO "sqlite_sequence" VALUES('account_moves',1);
COMMIT;
