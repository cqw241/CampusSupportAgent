from __future__ import annotations

import sqlite3
from pathlib import Path

SYNTHETIC_STUDENTS = [
    (
        "stu-01",
        "林清禾",
        "2024010823",
        "计算机学院",
        "本科二年级",
        "站内消息 / linqh@campus.example",
    ),
    (
        "stu-02",
        "周予安",
        "2023021409",
        "建筑与城规学院",
        "本科三年级",
        "短信优先 / zhouya@campus.example",
    ),
    (
        "stu-03",
        "陈思远",
        "2025090312",
        "经济管理学院",
        "硕士一年级",
        "校园邮箱 / chensy@campus.example",
    ),
]

SYNTHETIC_SLOTS = [
    (
        "slot-wed-1920",
        "陈静老师",
        "周三",
        "2026-12-09",
        "19:20",
        "19:50",
        "站内消息初谈",
    ),
    (
        "slot-wed-1950",
        "陈静老师",
        "周三",
        "2026-12-09",
        "19:50",
        "20:20",
        "站内消息初谈",
    ),
    (
        "slot-thu-1430",
        "周明老师",
        "周四",
        "2026-12-10",
        "14:30",
        "15:00",
        "线上文字或语音",
    ),
    (
        "slot-thu-1600",
        "林雅老师",
        "周四",
        "2026-12-10",
        "16:00",
        "16:30",
        "心理中心 302 面谈",
    ),
    (
        "slot-fri-1000",
        "周明老师",
        "周五",
        "2026-12-11",
        "10:00",
        "10:30",
        "站内消息初谈",
    ),
    (
        "slot-fri-1530",
        "林雅老师",
        "周五",
        "2026-12-11",
        "15:30",
        "16:00",
        "线上文字或语音",
    ),
]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS students (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    student_no TEXT NOT NULL,
    department TEXT NOT NULL,
    grade TEXT NOT NULL,
    contact_handle TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    id TEXT PRIMARY KEY,
    counselor_name TEXT NOT NULL,
    day_label TEXT NOT NULL,
    date_str TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    channel TEXT NOT NULL,
    is_booked INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES students(id),
    status TEXT NOT NULL CHECK(status IN ('DRAFTING', 'SUBMITTED', 'HANDED_OFF')),
    draft_json TEXT,
    selected_slot_id TEXT REFERENCES slots(id),
    booking_request_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    source_label TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('student', 'assistant')),
    modality TEXT NOT NULL DEFAULT 'text',
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(case_id, source_label)
);

CREATE TABLE IF NOT EXISTS message_media (
    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    content_type TEXT NOT NULL,
    data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL UNIQUE REFERENCES cases(id) ON DELETE CASCADE,
    student_id TEXT NOT NULL REFERENCES students(id),
    slot_id TEXT NOT NULL UNIQUE REFERENCES slots(id),
    status TEXT NOT NULL DEFAULT 'CONFIRMED',
    confirmed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL UNIQUE REFERENCES cases(id) ON DELETE CASCADE,
    booking_id TEXT NOT NULL REFERENCES bookings(id),
    staff_name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    handed_off_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trace_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""


def open_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_path: Path) -> None:
    conn = open_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("BEGIN")
        conn.executemany(
            """
            INSERT OR IGNORE INTO students (id, name, student_no, department, grade, contact_handle)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            SYNTHETIC_STUDENTS,
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO slots (id, counselor_name, day_label, date_str, start_time, end_time, channel, is_booked)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0)
            """,
            SYNTHETIC_SLOTS,
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
