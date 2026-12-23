import csv
import io
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from config import DONATION_AMOUNT, IGN_MAX, IGN_MIN, LOA_COOLDOWN_DAYS, LOA_MAX_AHEAD_DAYS, LOA_MAX_DAYS, XP_CAP

SCHEMA = """
CREATE TABLE IF NOT EXISTS guilds (
    guild_id          INTEGER PRIMARY KEY,
    panel_channel_id  INTEGER,
    status_message_id INTEGER,
    officer_role_id   INTEGER,
    member_role_id    INTEGER,
    board_day         TEXT,
    boss_channel_id   INTEGER,
    data_channel_id   INTEGER,
    data_message_ids  TEXT
);
CREATE TABLE IF NOT EXISTS roster (
    guild_id INTEGER NOT NULL,
    ign      TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (guild_id, ign)
);
CREATE TABLE IF NOT EXISTS links (
    guild_id   INTEGER NOT NULL,
    discord_id INTEGER NOT NULL,
    ign        TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (guild_id, discord_id),
    UNIQUE (guild_id, ign)
);
CREATE TABLE IF NOT EXISTS submissions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id          INTEGER NOT NULL,
    discord_id        INTEGER NOT NULL,
    discord_name      TEXT NOT NULL,
    ign               TEXT NOT NULL,
    day_utc           TEXT NOT NULL,
    amount            INTEGER NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('approved','voided')),
    reviewed_by       INTEGER,
    logged_by         INTEGER,
    created_at        TEXT NOT NULL,
    reviewed_at       TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_per_day
    ON submissions (guild_id, discord_id, day_utc) WHERE status = 'approved';
CREATE TABLE IF NOT EXISTS reminders (
    guild_id       INTEGER NOT NULL,
    day_utc        TEXT NOT NULL,
    minutes_before INTEGER NOT NULL,
    sent_at        TEXT NOT NULL,
    PRIMARY KEY (guild_id, day_utc, minutes_before)
);
CREATE TABLE IF NOT EXISTS posts (
    guild_id INTEGER NOT NULL,
    kind     TEXT NOT NULL,
    period   TEXT NOT NULL,
    sent_at  TEXT NOT NULL,
    PRIMARY KEY (guild_id, kind, period)
);
CREATE TABLE IF NOT EXISTS bosses (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    day_utc    TEXT NOT NULL,
    boss_time  TEXT NOT NULL,
    opened_at  TEXT,
    UNIQUE (guild_id, boss_time)
);
CREATE TABLE IF NOT EXISTS attendance (
    boss_id      INTEGER NOT NULL REFERENCES bosses (id),
    discord_id   INTEGER NOT NULL,
    discord_name TEXT NOT NULL,
    ign          TEXT NOT NULL,
    logged_by    INTEGER,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (boss_id, discord_id)
);
CREATE TABLE IF NOT EXISTS xp_logs (
    guild_id   INTEGER NOT NULL,
    discord_id INTEGER NOT NULL,
    day_utc    TEXT NOT NULL,
    total      INTEGER,
    gain       INTEGER,
    logged_by  INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, discord_id, day_utc),
    CHECK ((total IS NULL) != (gain IS NULL))
);
CREATE TABLE IF NOT EXISTS xp_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    discord_id  INTEGER NOT NULL,
    day_utc     TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending','approved','denied')),
    reviewed_by INTEGER,
    created_at  TEXT NOT NULL,
    reviewed_at TEXT,
    UNIQUE (guild_id, discord_id, day_utc)
);
CREATE TABLE IF NOT EXISTS strikes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    discord_id  INTEGER NOT NULL,
    reason      TEXT,
    issued_by   INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS loa (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    discord_id  INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    days        INTEGER NOT NULL,
    start_day   TEXT NOT NULL,
    end_day     TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending','approved','ended','denied','cancelled')),
    deny_reason TEXT,
    reviewed_by INTEGER,
    created_at  TEXT NOT NULL,
    reviewed_at TEXT,
    started_at  TEXT,
    notified_at TEXT
);
CREATE TABLE IF NOT EXISTS raids (
    guild_id   INTEGER NOT NULL,
    discord_id INTEGER NOT NULL,
    count      INTEGER NOT NULL,
    logged_by  INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, discord_id)
);
CREATE TABLE IF NOT EXISTS queue_members (
    guild_id   INTEGER NOT NULL,
    discord_id INTEGER NOT NULL,
    raids      INTEGER NOT NULL DEFAULT 0,
    level      INTEGER NOT NULL DEFAULT 0,
    added_by   INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, discord_id)
);
"""


class AlreadyDonated(Exception):
    pass


class AlreadyLinked(Exception):
    pass


class IgnTaken(Exception):
    pass


class NotInRoster(Exception):
    pass


class AlreadyAttended(Exception):
    pass


class AlreadyRequested(Exception):
    pass


class XpInvalid(Exception):
    """A log that would give some day of the week a gain below 0 or above the cap. args: (day, gain, cap)."""


class LoaInvalid(Exception):
    """A bad LOA form. args: (message for the member,)."""


class LoaBusy(Exception):
    """The member has a pending or running LOA. args: ('pending' or 'active', last day or None)."""


class LoaCooldown(Exception):
    """The member must wait. args: (first day they may apply again,)."""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_utc():
    return datetime.now(timezone.utc).date().isoformat()


def yesterday_utc():
    return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(guilds)")}
    for column, kind in (("boss_channel_id", "INTEGER"), ("data_channel_id", "INTEGER"),
                         ("data_message_ids", "TEXT"), ("attend_channel_id", "INTEGER"),
                         ("attend_message_id", "INTEGER"), ("attend_data_channel_id", "INTEGER"),
                         ("attend_data_message_ids", "TEXT"),
                         ("staff_channel_id", "INTEGER"),
                         ("welcome_channel_id", "INTEGER"), ("xp_channel_id", "INTEGER"),
                         ("xp_message_id", "INTEGER"), ("xp_review_channel_id", "INTEGER"),
                         ("loa_channel_id", "INTEGER"), ("loa_review_channel_id", "INTEGER"),
                         ("loa_role_id", "INTEGER"), ("loa_message_id", "INTEGER"),
                         ("strike_channel_id", "INTEGER"), ("extra_staff_role_id", "INTEGER"),
                         ("raids_channel_id", "INTEGER"), ("raids_message_id", "INTEGER"),
                         ("queue_channel_id", "INTEGER"), ("queue_role_id", "INTEGER"),
                         ("queue_level_channel_id", "INTEGER"),
                         ("queue_raids_message_id", "INTEGER"),
                         ("queue_level_message_id", "INTEGER")):  # columns added after the first release
        if column not in have:
            conn.execute(f"ALTER TABLE guilds ADD COLUMN {column} {kind}")
    return conn


# --- guild config ---

GUILD_FIELDS = {"panel_channel_id", "status_message_id", "officer_role_id",
                "member_role_id", "board_day", "boss_channel_id",
                "data_channel_id", "data_message_ids", "attend_channel_id",
                "attend_message_id", "attend_data_channel_id", "attend_data_message_ids", "staff_channel_id",
                "welcome_channel_id", "xp_channel_id", "xp_message_id", "xp_review_channel_id",
                "loa_channel_id", "loa_review_channel_id", "loa_role_id", "loa_message_id", "strike_channel_id",
                "extra_staff_role_id", "raids_channel_id", "raids_message_id",
                "queue_channel_id", "queue_role_id", "queue_level_channel_id",
                "queue_raids_message_id", "queue_level_message_id"}
                


def save_guild(conn, guild_id, **fields):
    bad = fields.keys() - GUILD_FIELDS
    if bad:
        raise ValueError(f"Unknown guild fields: {sorted(bad)}")
    cols = ", ".join(["guild_id", *fields])
    marks = ", ".join("?" * (len(fields) + 1))
    updates = ", ".join(f"{c} = excluded.{c}" for c in fields)
    with conn:
        conn.execute(
            f"INSERT INTO guilds ({cols}) VALUES ({marks}) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {updates}", (guild_id, *fields.values()))


def get_guild(conn, guild_id):
    return conn.execute("SELECT * FROM guilds WHERE guild_id = ?", (guild_id,)).fetchone()


# --- boss attendance: one boss row per boss time, added at its first ping ---

def add_boss(conn, guild_id, boss_time):
    """boss_time = ISO 8601 UTC. Day = its UTC date. A second add for the same time is ignored."""
    with conn:
        conn.execute("INSERT OR IGNORE INTO bosses (guild_id, day_utc, boss_time) VALUES (?, ?, ?)",
                     (guild_id, boss_time[:10], boss_time))


def started_boss(conn, guild_id, now):
    """Newest boss whose time is at or before `now` (ISO 8601 UTC). The next boss is added at its
    ping, 10 minutes early, so the newest row can still be ahead while the last one's window is open."""
    return conn.execute("SELECT * FROM bosses WHERE guild_id = ? AND boss_time <= ? "
                        "ORDER BY boss_time DESC LIMIT 1", (guild_id, now)).fetchone()


def next_boss(conn, guild_id, now):
    """The first boss after `now` (ISO 8601 UTC). It exists from its ping, 10 minutes before. None if none yet."""
    return conn.execute("SELECT * FROM bosses WHERE guild_id = ? AND boss_time > ? ORDER BY boss_time LIMIT 1",
                        (guild_id, now)).fetchone()


def bosses_for_day(conn, guild_id, day):
    return conn.execute("SELECT * FROM bosses WHERE guild_id = ? AND day_utc = ? ORDER BY boss_time",
                        (guild_id, day)).fetchall()


def get_boss(conn, guild_id, boss_time):
    return conn.execute("SELECT * FROM bosses WHERE guild_id = ? AND boss_time = ?",
                        (guild_id, boss_time)).fetchone()


def claim_boss_open(conn, boss_id):
    """Claim the 'logging open' ping. True only the first time, so a restart never double-pings."""
    with conn:
        return conn.execute("UPDATE bosses SET opened_at = ? WHERE id = ? AND opened_at IS NULL",
                            (now_iso(), boss_id)).rowcount == 1


def attend(conn, boss_id, discord_id, discord_name, ign, logged_by=None):
    """Raises AlreadyAttended if the member is already logged for that boss."""
    try:
        with conn:
            conn.execute("INSERT INTO attendance VALUES (?, ?, ?, ?, ?, ?)",
                         (boss_id, discord_id, discord_name, ign, logged_by, now_iso()))
    except sqlite3.IntegrityError:
        raise AlreadyAttended from None


def unattend(conn, boss_id, discord_id):
    with conn:
        return conn.execute("DELETE FROM attendance WHERE boss_id = ? AND discord_id = ?",
                            (boss_id, discord_id)).rowcount == 1


def attend_counts(conn, guild_id, first_day, last_day, now):
    """Bosses from first_day to last_day that started by `now` (ISO 8601 UTC).
    Returns (boss count, {discord_id: bosses attended})."""
    where = "guild_id = ? AND day_utc BETWEEN ? AND ? AND boss_time <= ?"
    args = (guild_id, first_day, last_day, now)
    total = conn.execute(f"SELECT COUNT(*) FROM bosses WHERE {where}", args).fetchone()[0]
    counts = {r[0]: r[1] for r in conn.execute(
        f"SELECT discord_id, COUNT(*) FROM attendance WHERE boss_id IN (SELECT id FROM bosses WHERE {where}) "
        "GROUP BY discord_id", args)}
    return total, counts


def recent_bosses(conn, guild_id, now, count):
    """Ids of the newest `count` bosses that started by `now` (ISO 8601 UTC)."""
    return [r["id"] for r in conn.execute(
        "SELECT id FROM bosses WHERE guild_id = ? AND boss_time <= ? ORDER BY boss_time DESC LIMIT ?",
        (guild_id, now, count))]


def started_bosses(conn, guild_id, now):
    """Bosses that started by `now` (ISO 8601 UTC), newest first."""
    return conn.execute("SELECT * FROM bosses WHERE guild_id = ? AND boss_time <= ? ORDER BY boss_time DESC",
                        (guild_id, now)).fetchall()


def attended_bosses(conn, guild_id):
    """{discord_id: set of boss ids attended}."""
    out = {}
    for r in conn.execute("SELECT a.discord_id, a.boss_id FROM attendance a JOIN bosses b ON b.id = a.boss_id "
                          "WHERE b.guild_id = ?", (guild_id,)):
        out.setdefault(r[0], set()).add(r[1])
    return out


def attendance_for_boss(conn, boss_id):
    """Newest first."""
    return conn.execute("SELECT * FROM attendance WHERE boss_id = ? ORDER BY created_at DESC, rowid DESC",
                        (boss_id,)).fetchall()


# --- reminders ---

def mark_reminder(conn, guild_id, day, minutes_before):
    """Claim a reminder slot. True only the first time, so a restart never double-sends."""
    with conn:
        return conn.execute(
            "INSERT OR IGNORE INTO reminders VALUES (?, ?, ?, ?)",
            (guild_id, day, minutes_before, now_iso())).rowcount == 1


def claim_post(conn, guild_id, kind, period):
    """Claim a scheduled post (e.g. kind 'weekly', period '2026-10-19'). True only the first time."""
    with conn:
        return conn.execute("INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?)",
                            (guild_id, kind, period, now_iso())).rowcount == 1


# --- roster: the in-game names staff can pick in /link_member ---

def parse_names(text):
    """Split on commas or new lines. Returns (valid names, names with a bad length), no duplicates."""
    seen, good, bad = set(), [], []
    for raw in re.split(r"[,\n]", text):
        name = raw.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            (good if IGN_MIN <= len(name) <= IGN_MAX else bad).append(name)
    return good, bad


def roster_add(conn, guild_id, names):
    """Returns how many names were new."""
    with conn:
        return conn.executemany("INSERT OR IGNORE INTO roster VALUES (?, ?)",
                                [(guild_id, n) for n in names]).rowcount


def roster_remove(conn, guild_id, ign):
    with conn:
        return conn.execute("DELETE FROM roster WHERE guild_id = ? AND ign = ?",
                            (guild_id, ign.strip())).rowcount == 1


def roster_names(conn, guild_id, text="", only_free=False, limit=-1):
    """Roster names containing `text` (any case), sorted. only_free hides names already linked."""
    like = "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"  # ! escapes wildcards
    sql = "SELECT ign FROM roster WHERE guild_id = ? AND ign LIKE ? ESCAPE '!'"
    if only_free:
        sql += " AND ign NOT IN (SELECT ign FROM links WHERE guild_id = ?)"
    sql += " ORDER BY ign LIMIT ?"
    args = (guild_id, like, *((guild_id,) if only_free else ()), limit)
    return [r["ign"] for r in conn.execute(sql, args)]


# --- links ---

def link(conn, guild_id, discord_id, ign):
    """Link a member to a name from the roster (the roster's spelling is stored)."""
    row = conn.execute("SELECT ign FROM roster WHERE guild_id = ? AND ign = ?",
                       (guild_id, ign.strip())).fetchone()
    if not row:
        raise NotInRoster
    ign = row["ign"]
    if get_ign(conn, guild_id, discord_id):
        raise AlreadyLinked
    try:
        with conn:
            conn.execute("INSERT INTO links VALUES (?, ?, ?)", (guild_id, discord_id, ign))
    except sqlite3.IntegrityError:
        raise IgnTaken from None
    return ign


def unlink(conn, guild_id, discord_id):
    with conn:
        return conn.execute(
            "DELETE FROM links WHERE guild_id = ? AND discord_id = ?", (guild_id, discord_id)
        ).rowcount == 1


def get_ign(conn, guild_id, discord_id):
    row = conn.execute(
        "SELECT ign FROM links WHERE guild_id = ? AND discord_id = ?", (guild_id, discord_id)
    ).fetchone()
    return row["ign"] if row else None


# --- submissions ---

def record(conn, guild_id, discord_id, discord_name, ign, day, logged_by=None):
    """Insert an approved donation. Raises AlreadyDonated if one exists for that day."""
    try:
        with conn:
            return conn.execute(
                """INSERT INTO submissions (guild_id, discord_id, discord_name, ign, day_utc,
                       amount, status, logged_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'approved', ?, ?)""",
                (guild_id, discord_id, discord_name, ign, day, DONATION_AMOUNT, logged_by, now_iso()),
            ).lastrowid
    except sqlite3.IntegrityError:
        raise AlreadyDonated from None


def get_approved(conn, guild_id, discord_id, day):
    return conn.execute(
        "SELECT * FROM submissions WHERE guild_id = ? AND discord_id = ? AND day_utc = ? "
        "AND status = 'approved'", (guild_id, discord_id, day)).fetchone()


def void(conn, guild_id, submission_id, staff_id):
    """approved -> voided. Returns False if the row is not an approved row of this guild."""
    with conn:
        return conn.execute(
            "UPDATE submissions SET status = 'voided', reviewed_by = ?, reviewed_at = ? "
            "WHERE id = ? AND guild_id = ? AND status = 'approved'",
            (staff_id, now_iso(), submission_id, guild_id)
        ).rowcount == 1


def get_submission(conn, guild_id, submission_id):
    return conn.execute("SELECT * FROM submissions WHERE id = ? AND guild_id = ?",
                        (submission_id, guild_id)).fetchone()


def approved_for_day(conn, guild_id, day, limit=-1):
    """Approved donations for a day, newest first."""
    return conn.execute(
        "SELECT * FROM submissions WHERE guild_id = ? AND day_utc = ? AND status = 'approved' "
        "ORDER BY id DESC LIMIT ?", (guild_id, day, limit)).fetchall()


def day_totals(conn, guild_id, day):
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM submissions "
        "WHERE guild_id = ? AND day_utc = ? AND status = 'approved'", (guild_id, day)).fetchone()
    return row[0], row[1]


def donation_days(conn, guild_id):
    """{discord_id: set of UTC days with an approved donation}."""
    days = {}
    for r in conn.execute("SELECT discord_id, day_utc FROM submissions WHERE guild_id = ? AND status = 'approved'",
                          (guild_id,)):
        days.setdefault(r["discord_id"], set()).add(r["day_utc"])
    return days


def get_igns(conn, guild_id):
    return {r["discord_id"]: r["ign"] for r in
            conn.execute("SELECT discord_id, ign FROM links WHERE guild_id = ?", (guild_id,))}


def history(conn, guild_id, discord_id):
    return conn.execute(
        "SELECT * FROM submissions WHERE guild_id = ? AND discord_id = ? "
        "ORDER BY id DESC", (guild_id, discord_id)).fetchall()


_CSV_COLUMNS = ("id", "day_utc", "discord_id", "discord_name", "ign", "amount", "status",
                "logged_by", "reviewed_by", "created_at", "reviewed_at")


def safe_cell(value):
    # a leading = + - @ makes Excel and Sheets run the cell as a formula
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_csv(conn, guild_id):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(_CSV_COLUMNS)
    for row in conn.execute("SELECT * FROM submissions WHERE guild_id = ? ORDER BY id", (guild_id,)):
        writer.writerow([safe_cell(row[c]) for c in _CSV_COLUMNS])
    return out.getvalue()


# --- XP: officers log each member's weekly running total (weeks start Monday 00:00 UTC at 0).
# An approved "I hit cap" request stores a gain of XP_CAP instead of a total. ---

def week_start(day):
    """Monday (ISO date) of the week holding `day` (ISO date)."""
    d = datetime.strptime(day, "%Y-%m-%d").date()
    return (d - timedelta(days=d.weekday())).isoformat()


def xp_week_days(rows, monday):
    """rows: the member's xp_logs rows in the week. Returns 7 dicts Monday first: day, gain, total, cap,
    logged_by. gain/total are None on a day with no log. A total log's gain is the rise since the last logged
    day, so a missed day's XP lands on the next log. cap = XP_CAP times the days since the last log."""
    by_day = {r["day_utc"]: r for r in rows}
    start = datetime.strptime(monday, "%Y-%m-%d").date()
    out, last, last_k = [], 0, -1
    for k in range(7):
        day = (start + timedelta(days=k)).isoformat()
        r = by_day.get(day)
        if not r:
            out.append({"day": day, "gain": None, "total": None, "cap": None, "logged_by": None})
            continue
        gain = r["gain"] if r["total"] is None else r["total"] - last
        last += gain
        out.append({"day": day, "gain": gain, "total": last, "cap": XP_CAP * (k - last_k), "logged_by": r["logged_by"]})
        last_k = k
    return out


def xp_week(conn, guild_id, discord_id, day):
    """The 7 days (see xp_week_days) of the week holding `day`."""
    monday = week_start(day)
    sunday = (datetime.strptime(monday, "%Y-%m-%d").date() + timedelta(days=6)).isoformat()
    rows = conn.execute("SELECT * FROM xp_logs WHERE guild_id = ? AND discord_id = ? AND day_utc BETWEEN ? AND ?",
                        (guild_id, discord_id, monday, sunday)).fetchall()
    return xp_week_days(rows, monday)


def xp_set(conn, guild_id, discord_id, day, logged_by, total=None, gain=None):
    """Save one day's log (replaces that day's log). Pass total (weekly running total) or gain.
    Raises XpInvalid, and saves nothing, if any day of the week would end up below 0 or above its cap."""
    with conn:
        conn.execute("INSERT OR REPLACE INTO xp_logs VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (guild_id, discord_id, day, total, gain, logged_by, now_iso()))
        for d in xp_week(conn, guild_id, discord_id, day):
            if d["gain"] is not None and not 0 <= d["gain"] <= d["cap"]:
                raise XpInvalid(d["day"], d["gain"], d["cap"])  # rolls the insert back


def xp_delete(conn, guild_id, discord_id, day):
    with conn:
        return conn.execute("DELETE FROM xp_logs WHERE guild_id = ? AND discord_id = ? AND day_utc = ?",
                            (guild_id, discord_id, day)).rowcount == 1


def xp_gains(conn, guild_id, day):
    """{discord_id: that day's gain} for every member logged on `day`."""
    ids = [r[0] for r in conn.execute("SELECT discord_id FROM xp_logs WHERE guild_id = ? AND day_utc = ?",
                                      (guild_id, day))]
    return {i: next(d["gain"] for d in xp_week(conn, guild_id, i, day) if d["day"] == day) for i in ids}


def xp_request(conn, guild_id, discord_id, day):
    """Open an "I hit cap" request. Raises AlreadyRequested if the member has one for that day."""
    try:
        with conn:
            return conn.execute("INSERT INTO xp_requests (guild_id, discord_id, day_utc, status, created_at) "
                                "VALUES (?, ?, ?, 'pending', ?)", (guild_id, discord_id, day, now_iso())).lastrowid
    except sqlite3.IntegrityError:
        raise AlreadyRequested from None


def delete_xp_request(conn, guild_id, request_id):
    """For a request whose card could not be posted, so the member can try again."""
    with conn:
        conn.execute("DELETE FROM xp_requests WHERE id = ? AND guild_id = ?", (request_id, guild_id))


def get_xp_request(conn, guild_id, request_id):
    return conn.execute("SELECT * FROM xp_requests WHERE id = ? AND guild_id = ?",
                        (request_id, guild_id)).fetchone()


def close_xp_request(conn, guild_id, request_id, status, staff_id):
    """pending -> approved/denied. False if already closed."""
    with conn:
        return conn.execute("UPDATE xp_requests SET status = ?, reviewed_by = ?, reviewed_at = ? "
                            "WHERE id = ? AND guild_id = ? AND status = 'pending'",
                            (status, staff_id, now_iso(), request_id, guild_id)).rowcount == 1


def xp_pending(conn, guild_id, day=None):
    """Discord ids with a pending request, on `day` or on any day."""
    sql = "SELECT discord_id FROM xp_requests WHERE guild_id = ? AND status = 'pending'"
    return {r[0] for r in conn.execute(sql + (" AND day_utc = ?" if day else ""), (guild_id, *([day] if day else [])))}


def xp_cap_days(conn, guild_id, discord_id):
    """Every UTC day the member gained at least XP_CAP."""
    weeks = {week_start(r[0]) for r in conn.execute("SELECT day_utc FROM xp_logs WHERE guild_id = ? AND discord_id = ?",
                                                    (guild_id, discord_id))}
    return {d["day"] for w in weeks for d in xp_week(conn, guild_id, discord_id, w)
            if d["gain"] is not None and d["gain"] >= XP_CAP}


# --- LOA (leave of absence): whole UTC days. start_day and end_day are both LOA days; end_day = start_day + days ---

def add_days(day, n):
    return (datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=n)).isoformat()


def parse_loa(days_text, start_text, today):
    """Check the LOA form. Returns (days, start_day). Raises LoaInvalid with a message for the member."""
    try:
        days = int(days_text.strip())
    except ValueError:
        raise LoaInvalid("Days must be a whole number.") from None
    if not 1 <= days <= LOA_MAX_DAYS:
        raise LoaInvalid(f"Days must be from 1 to {LOA_MAX_DAYS}.")
    if not start_text.strip():
        return days, today
    try:
        start = datetime.strptime(start_text.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise LoaInvalid("Start date must look like 2026-10-28, or stay empty for today.") from None
    if not today <= start <= add_days(today, LOA_MAX_AHEAD_DAYS):
        raise LoaInvalid(f"Start date must be today or at most {LOA_MAX_AHEAD_DAYS} days ahead.")
    return days, start


def loa_check(conn, guild_id, discord_id, today, cooldown=True):
    """Raises LoaBusy if the member has an LOA pending or still running, LoaCooldown if the last one ended
    less than LOA_COOLDOWN_DAYS ago (unless cooldown is False)."""
    busy = conn.execute("SELECT status, end_day FROM loa WHERE guild_id = ? AND discord_id = ? AND "
                        "(status = 'pending' OR (status = 'approved' AND end_day >= ?))",
                        (guild_id, discord_id, today)).fetchone()
    if busy:
        raise LoaBusy(*(("pending", None) if busy["status"] == "pending" else ("active", busy["end_day"])))
    last = conn.execute("SELECT MAX(end_day) FROM loa WHERE guild_id = ? AND discord_id = ? "
                        "AND status IN ('approved','ended')", (guild_id, discord_id)).fetchone()[0]
    if cooldown and last and today < add_days(last, 1 + LOA_COOLDOWN_DAYS):
        raise LoaCooldown(add_days(last, 1 + LOA_COOLDOWN_DAYS))


def loa_request(conn, guild_id, discord_id, reason, days, start_day, today):
    """Open a pending LOA. Raises what loa_check raises."""
    loa_check(conn, guild_id, discord_id, today)
    with conn:
        return conn.execute("INSERT INTO loa (guild_id, discord_id, reason, days, start_day, end_day, status, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                            (guild_id, discord_id, reason, days, start_day, add_days(start_day, days),
                             now_iso())).lastrowid


def delete_loa_request(conn, guild_id, loa_id):
    """For a request whose card could not be posted, so the member can try again."""
    with conn:
        conn.execute("DELETE FROM loa WHERE id = ? AND guild_id = ? AND status = 'pending'", (loa_id, guild_id))


def get_loa(conn, guild_id, loa_id):
    return conn.execute("SELECT * FROM loa WHERE id = ? AND guild_id = ?", (loa_id, guild_id)).fetchone()


def approve_loa(conn, guild_id, loa_id, staff_id, today):
    """pending -> approved. The leave starts on its start day, or today if that day has passed.
    Returns the row, or None if it was already closed."""
    row = get_loa(conn, guild_id, loa_id)
    if not row or row["status"] != "pending":
        return None
    start = max(row["start_day"], today)
    with conn:
        conn.execute("UPDATE loa SET status = 'approved', start_day = ?, end_day = ?, reviewed_by = ?, reviewed_at = ? "
                     "WHERE id = ? AND guild_id = ?",
                     (start, add_days(start, row["days"]), staff_id, now_iso(), loa_id, guild_id))
    return get_loa(conn, guild_id, loa_id)


def deny_loa(conn, guild_id, loa_id, staff_id, reason):
    """pending -> denied. False if already closed."""
    with conn:
        return conn.execute("UPDATE loa SET status = 'denied', deny_reason = ?, reviewed_by = ?, reviewed_at = ? "
                            "WHERE id = ? AND guild_id = ? AND status = 'pending'",
                            (reason, staff_id, now_iso(), loa_id, guild_id)).rowcount == 1


def loa_active_on(conn, guild_id, day):
    """{discord_id: last LOA day} for every member on approved leave on `day`."""
    return {r[0]: r[1] for r in conn.execute(
        "SELECT discord_id, end_day FROM loa WHERE guild_id = ? AND status IN ('approved','ended') "
        "AND start_day <= ? AND end_day >= ?", (guild_id, day, day))}


def loa_due_start(conn, guild_id, today):
    """Approved leaves that run today and have not had their role swap yet."""
    return conn.execute("SELECT * FROM loa WHERE guild_id = ? AND status = 'approved' AND started_at IS NULL "
                        "AND start_day <= ? AND end_day >= ? ORDER BY id", (guild_id, today, today)).fetchall()


def claim_loa_start(conn, loa_id):
    """True only the first time, so a restart never swaps the role twice."""
    with conn:
        return conn.execute("UPDATE loa SET started_at = ? WHERE id = ? AND started_at IS NULL",
                            (now_iso(), loa_id)).rowcount == 1


def loa_due_end(conn, guild_id, today):
    """Approved leaves whose last day is before `today` and whose end ping is not sent yet."""
    return conn.execute("SELECT * FROM loa WHERE guild_id = ? AND status = 'approved' AND end_day < ? "
                        "AND notified_at IS NULL ORDER BY id", (guild_id, today)).fetchall()


def claim_loa_end(conn, loa_id):
    """approved -> ended. True only the first time, so a restart never double-pings."""
    with conn:
        return conn.execute("UPDATE loa SET status = 'ended', notified_at = ? WHERE id = ? "
                            "AND status = 'approved' AND notified_at IS NULL", (now_iso(), loa_id)).rowcount == 1


def loa_days(conn, guild_id):
    """{discord_id: set of UTC days on approved leave}."""
    days = {}
    for r in conn.execute("SELECT discord_id, start_day, end_day FROM loa WHERE guild_id = ? "
                          "AND status IN ('approved','ended')", (guild_id,)):
        length = (datetime.strptime(r["end_day"], "%Y-%m-%d") - datetime.strptime(r["start_day"], "%Y-%m-%d")).days
        days.setdefault(r["discord_id"], set()).update(add_days(r["start_day"], k) for k in range(length + 1))
    return days


def boss_day(conn, boss_id):
    return conn.execute("SELECT day_utc FROM bosses WHERE id = ?", (boss_id,)).fetchone()[0]


def loa_current(conn, guild_id, discord_id, today):
    """The member's approved LOA that is running or still to start, else None."""
    return conn.execute("SELECT * FROM loa WHERE guild_id = ? AND discord_id = ? AND status = 'approved' "
                        "AND end_day >= ? ORDER BY id DESC LIMIT 1", (guild_id, discord_id, today)).fetchone()


def loa_list(conn, guild_id, today):
    """Pending requests and approved LOAs that are running or still to start, soonest first."""
    return conn.execute("SELECT * FROM loa WHERE guild_id = ? AND (status = 'pending' OR (status = 'approved' "
                        "AND end_day >= ?)) ORDER BY start_day, id", (guild_id, today)).fetchall()


def end_loa(conn, guild_id, loa_id, today):
    """Staff end an approved LOA that has not finished. One that has not started is cancelled. Otherwise its last
    day becomes yesterday and the end ping is marked as sent, because the caller sends it.
    Returns the new row, or None if there is no such LOA."""
    row = get_loa(conn, guild_id, loa_id)
    if not row or row["status"] != "approved" or row["end_day"] < today:
        return None
    with conn:
        if row["start_day"] > today:
            conn.execute("UPDATE loa SET status = 'cancelled' WHERE id = ?", (loa_id,))
        else:
            conn.execute("UPDATE loa SET status = 'ended', end_day = ?, notified_at = ? WHERE id = ?",
                         (add_days(today, -1), now_iso(), loa_id))
    return get_loa(conn, guild_id, loa_id)


def extend_loa(conn, guild_id, loa_id, extra, today):
    """Add `extra` days to an approved LOA that has not finished. Raises LoaInvalid past LOA_MAX_DAYS in all.
    Returns the new row, or None if there is no such LOA."""
    row = get_loa(conn, guild_id, loa_id)
    if not row or row["status"] != "approved" or row["end_day"] < today:
        return None
    have = (datetime.strptime(row["end_day"], "%Y-%m-%d") - datetime.strptime(row["start_day"], "%Y-%m-%d")).days
    if extra < 1 or have + extra > LOA_MAX_DAYS:
        raise LoaInvalid(f"An LOA lasts at most {LOA_MAX_DAYS} days in all. This one has {have}, "
                         f"so you can add at most {LOA_MAX_DAYS - have}.")
    with conn:
        conn.execute("UPDATE loa SET end_day = ?, days = ? WHERE id = ?",
                     (add_days(row["end_day"], extra), have + extra, loa_id))
    return get_loa(conn, guild_id, loa_id)


def grant_loa(conn, guild_id, discord_id, reason, days, today, staff_id):
    """Staff start an LOA today: no form, no approval, no cooldown. Raises LoaInvalid for days outside
    1 to LOA_MAX_DAYS, LoaBusy if the member has one pending or running."""
    if not 1 <= days <= LOA_MAX_DAYS:
        raise LoaInvalid(f"Days must be from 1 to {LOA_MAX_DAYS}.")
    loa_check(conn, guild_id, discord_id, today, cooldown=False)
    with conn:
        return conn.execute("INSERT INTO loa (guild_id, discord_id, reason, days, start_day, end_day, status, "
                            "reviewed_by, created_at, reviewed_at) VALUES (?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?)",
                            (guild_id, discord_id, reason, days, today, add_days(today, days), staff_id,
                             now_iso(), now_iso())).lastrowid


def leave_loa(conn, guild_id, discord_id, today):
    """The member left the server: cancel their pending request and end their LOA. True if there was one."""
    with conn:
        cancelled = conn.execute("UPDATE loa SET status = 'cancelled' WHERE guild_id = ? AND discord_id = ? "
                                 "AND status = 'pending'", (guild_id, discord_id)).rowcount
    current = loa_current(conn, guild_id, discord_id, today)
    return bool(cancelled or (current and end_loa(conn, guild_id, current["id"], today)))

def add_strike(conn, guild_id, discord_id, reason, issued_by):
    with conn:
        return conn.execute(
            "INSERT INTO strikes (guild_id, discord_id, reason, issued_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, discord_id, reason, issued_by, now_iso())
        ).lastrowid

def get_strikes(conn, guild_id, discord_id=None):
    if discord_id:
        return conn.execute(
            "SELECT * FROM strikes WHERE guild_id = ? AND discord_id = ? ORDER BY created_at DESC",
            (guild_id, discord_id)
        ).fetchall()
    return conn.execute(
        "SELECT * FROM strikes WHERE guild_id = ? ORDER BY created_at DESC",
        (guild_id,)
    ).fetchall()

def strike_counts(conn, guild_id):
    return {r[0]: r[1] for r in conn.execute(
        "SELECT discord_id, COUNT(*) FROM strikes WHERE guild_id = ? GROUP BY discord_id",
        (guild_id,)
    )}
def get_strike(conn, guild_id, strike_id):
    return conn.execute(
        "SELECT * FROM strikes WHERE id = ? AND guild_id = ?",
        (strike_id, guild_id)
    ).fetchone()

def remove_strike(conn, guild_id, strike_id):
    with conn:
        return conn.execute(
            "DELETE FROM strikes WHERE id = ? AND guild_id = ?",
            (strike_id, guild_id)
        ).rowcount == 1


# --- raids: each member's total completed raids, as shown in the game. A new log replaces the old count ---

def raids_set(conn, guild_id, counts, logged_by):
    """counts = {discord_id: total raids}."""
    with conn:
        conn.executemany(
            "INSERT INTO raids (guild_id, discord_id, count, logged_by, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (guild_id, discord_id) DO UPDATE SET count = excluded.count, "
            "logged_by = excluded.logged_by, updated_at = excluded.updated_at",
            [(guild_id, i, n, logged_by, now_iso()) for i, n in counts.items()])


def raids_counts(conn, guild_id):
    return {r["discord_id"]: r["count"] for r in
            conn.execute("SELECT discord_id, count FROM raids WHERE guild_id = ?", (guild_id,))}


# --- queue leaderboard: applicants waiting to join the guild ---

def queue_upsert(conn, guild_id, discord_id, raids, level, added_by):
    """Add or update a member in the queue leaderboard."""
    with conn:
        conn.execute(
            "INSERT INTO queue_members (guild_id, discord_id, raids, level, added_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (guild_id, discord_id) DO UPDATE SET raids = excluded.raids, "
            "level = excluded.level, added_by = excluded.added_by, updated_at = excluded.updated_at",
            (guild_id, discord_id, raids, level, added_by, now_iso()))


def queue_remove(conn, guild_id, discord_id):
    """Remove a member from the queue leaderboard. Returns True if a row was deleted."""
    with conn:
        return conn.execute(
            "DELETE FROM queue_members WHERE guild_id = ? AND discord_id = ?",
            (guild_id, discord_id)).rowcount == 1


def queue_get(conn, guild_id, discord_id):
    return conn.execute(
        "SELECT discord_id, raids, level, added_by, updated_at FROM queue_members "
        "WHERE guild_id = ? AND discord_id = ?",
        (guild_id, discord_id)).fetchone()


def queue_list(conn, guild_id):
    return conn.execute(
        "SELECT discord_id, raids, level, added_by, updated_at FROM queue_members "
        "WHERE guild_id = ?",
        (guild_id,)).fetchall()


def queue_update_member(conn, guild_id, discord_id, raids=None, level=None, by=None):
    """Update raids and/or level for an existing queue member. Returns True if updated."""
    row = queue_get(conn, guild_id, discord_id)
    if not row:
        return False
    new_raids = row["raids"] if raids is None else raids
    new_level = row["level"] if level is None else level
    new_by = row["added_by"] if by is None else by
    with conn:
        conn.execute(
            "UPDATE queue_members SET raids = ?, level = ?, added_by = ?, updated_at = ? "
            "WHERE guild_id = ? AND discord_id = ?",
            (new_raids, new_level, new_by, now_iso(), guild_id, discord_id))
    return True


def queue_set_level_if_present(conn, guild_id, discord_id, level, by):
    """Update a queue member's Discord level only if they are on the queue board and the level changed.
    Returns (changed, old_level)."""
    row = queue_get(conn, guild_id, discord_id)
    if not row:
        return False, None
    old_level = row["level"]
    if old_level == level:
        return False, old_level
    with conn:
        conn.execute(
            "UPDATE queue_members SET level = ?, added_by = ?, updated_at = ? "
            "WHERE guild_id = ? AND discord_id = ?",
            (level, by, now_iso(), guild_id, discord_id))
    return True, old_level


def queue_bulk_upsert(conn, guild_id, entries, by):
    """entries = [(discord_id, raids, level)]. Inserts or updates all in one transaction."""
    now = now_iso()
    with conn:
        conn.executemany(
            "INSERT INTO queue_members (guild_id, discord_id, raids, level, added_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (guild_id, discord_id) DO UPDATE SET raids = excluded.raids, "
            "level = excluded.level, added_by = excluded.added_by, updated_at = excluded.updated_at",
            [(guild_id, did, raids, level, by, now) for did, raids, level in entries])


def queue_add_missing(conn, guild_id, discord_ids, by):
    """Add any discord_ids not yet in queue_members with raids=0, level=0.
    Never overwrites existing members. Returns the number of newly added members."""
    now = now_iso()
    before = conn.total_changes
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO queue_members (guild_id, discord_id, raids, level, added_by, updated_at) "
            "VALUES (?, ?, 0, 0, ?, ?)",
            [(guild_id, did, by, now) for did in discord_ids])
    return conn.total_changes - before

