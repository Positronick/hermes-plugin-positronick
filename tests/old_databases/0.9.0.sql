BEGIN TRANSACTION;
CREATE TABLE app_chats (
    session_id  TEXT PRIMARY KEY,
    marked_at   REAL NOT NULL,
    app_version TEXT
);
INSERT INTO "app_chats" VALUES('chat-a',1798210450.2858329,'1.2.3');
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
INSERT INTO "pin_keep" VALUES('chat-a',1,1798210450283);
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
INSERT INTO "pins" VALUES('01AAAAAAAAAAAAAAAAAAAAAAAA','chat','scout','chat-a','m1',NULL,'assistant','The whole text','The text',NULL,'keep',1798210450280,1798210450280,NULL,1,'app');
INSERT INTO "pins" VALUES('01BBBBBBBBBBBBBBBBBBBBBBBB','chat','scout','chat-a','m2',NULL,'assistant','The whole text','The text',NULL,NULL,1798210450281,1798210450282,1798210450282,3,'app');
CREATE TABLE plan_mode (
    session_id TEXT PRIMARY KEY,
    "on"       INTEGER NOT NULL,
    since      REAL
);
INSERT INTO "plan_mode" VALUES('chat-a',1,1798210450.2868841);
INSERT INTO "plan_mode" VALUES('chat-b',1,1798210450.2868841);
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
INSERT INTO "proxy_settings" VALUES('global',1,'http://127.0.0.1:3456',NULL,NULL,1798210450284,'app');
INSERT INTO "proxy_settings" VALUES('bot:scout',0,NULL,NULL,NULL,1798210450285,'app');
CREATE TABLE schema_version (v INTEGER NOT NULL);
INSERT INTO "schema_version" VALUES(1);
INSERT INTO "schema_version" VALUES(2);
INSERT INTO "schema_version" VALUES(3);
INSERT INTO "schema_version" VALUES(4);
INSERT INTO "schema_version" VALUES(5);
INSERT INTO "schema_version" VALUES(6);
CREATE TABLE step_settings (
    scope            TEXT PRIMARY KEY,
    digest           INTEGER,
    journal          INTEGER,
    cap              INTEGER,
    cap_steps        INTEGER,
    board            TEXT,
    handoff_mode     TEXT,
    handoff_assignee TEXT,
    updated_at       INTEGER NOT NULL,
    updated_by       TEXT
);
INSERT INTO "step_settings" VALUES('bot:scout',NULL,NULL,1,9,'web',NULL,NULL,1798210450289,'app');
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
INSERT INTO "ticket_meta" VALUES('web','t_one','M','2027-01-31',1,1798210450277,'scout');
INSERT INTO "ticket_meta" VALUES('web','t_two','',NULL,NULL,1798210450279,'app');
CREATE INDEX pins_chat_seq ON pins (chat, seq);
CREATE INDEX pins_seq ON pins (seq);
CREATE UNIQUE INDEX pins_live_unique
    ON pins (scope, chat, message_uid) WHERE deleted_at IS NULL;
CREATE INDEX memory_review_log_profile ON memory_review_log (profile, decided_at);
CREATE INDEX plan_mode_links_new ON plan_mode_links (new_id);
COMMIT;
