"""Durable evidence ledger. Reads use independent read-only SQLite connections."""

from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from urllib.parse import quote
import base64
import json
import sqlite3
import time

from .protocol import PRIMARY_ECU, SIGNALS
from .vehicles import PROFILES, VIN, identity


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY, mode TEXT NOT NULL, source TEXT NOT NULL, profile TEXT NOT NULL,
    name TEXT NOT NULL, started REAL NOT NULL, ended REAL
);
CREATE TABLE IF NOT EXISTS segments(
    id INTEGER PRIMARY KEY, session INTEGER NOT NULL REFERENCES sessions(id),
    name TEXT NOT NULL, started REAL NOT NULL, ended REAL
);
CREATE TABLE IF NOT EXISTS scans(
    id INTEGER PRIMARY KEY, session INTEGER NOT NULL REFERENCES sessions(id),
    segment INTEGER NOT NULL REFERENCES segments(id), started REAL NOT NULL,
    ended REAL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exchanges(
    id INTEGER PRIMARY KEY, session INTEGER NOT NULL REFERENCES sessions(id),
    segment INTEGER NOT NULL REFERENCES segments(id), scan INTEGER REFERENCES scans(id),
    sent REAL NOT NULL, received REAL NOT NULL, duration_ms REAL NOT NULL, command TEXT NOT NULL,
    raw BLOB NOT NULL, status TEXT NOT NULL, detail TEXT
);
CREATE TABLE IF NOT EXISTS items(
    id INTEGER PRIMARY KEY, exchange INTEGER NOT NULL REFERENCES exchanges(id),
    session INTEGER NOT NULL REFERENCES sessions(id), segment INTEGER NOT NULL REFERENCES segments(id),
    ts REAL NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, ecu TEXT NOT NULL,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, session INTEGER NOT NULL REFERENCES sessions(id),
    segment INTEGER NOT NULL REFERENCES segments(id), ts REAL NOT NULL,
    kind TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports(
    session INTEGER PRIMARY KEY REFERENCES sessions(id), filename TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE, pdf BLOB NOT NULL, pages TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS exchange_session ON exchanges(session,id);
CREATE INDEX IF NOT EXISTS exchange_scan ON exchanges(scan,id);
CREATE INDEX IF NOT EXISTS item_exchange ON items(exchange);
CREATE INDEX IF NOT EXISTS item_live ON items(session,ecu,kind,key,ts DESC,id DESC);
CREATE INDEX IF NOT EXISTS item_segment ON items(segment,kind,ecu,key,id DESC);
CREATE INDEX IF NOT EXISTS item_vehicle_info ON items(session,kind,key,ecu);
CREATE INDEX IF NOT EXISTS events_session ON events(session,id);
CREATE INDEX IF NOT EXISTS scans_session ON scans(session,id DESC);
CREATE INDEX IF NOT EXISTS segments_session ON segments(session,id);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def decode_row(row, key):
    value = dict(row)
    value[key] = json.loads(value[key])
    return value


def raw_row(row):
    value = dict(row)
    data = value.pop("raw")
    value["raw_base64"] = base64.b64encode(data).decode("ascii")
    value["raw_text"] = data.decode("ascii", errors="replace")
    return value


class Evidence:
    def __init__(self, path):
        self.path = Path(path).resolve()

    @contextmanager
    def read(self):
        connection = sqlite3.connect(f"file:{quote(str(self.path))}?mode=ro", uri=True, timeout=3)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only=ON")
            yield connection
        finally:
            connection.close()

    def sessions(self, limit=30):
        with self.read() as db:
            return [dict(row) for row in db.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,))]

    def session(self, session):
        with self.read() as db:
            row = db.execute("SELECT * FROM sessions WHERE id=?", (session,)).fetchone()
            if row is None:
                raise ValueError("No such session")
            result = dict(row)
            result["engine_ecu"] = self.engine(db, session)
            seen = db.execute("""
                SELECT DISTINCT ecu, json_extract(value,'$[0]') AS vin FROM items
                 WHERE session=? AND kind='info' AND key='VIN' ORDER BY ecu,vin
                """, (session,))
            observations = [dict(item) for item in seen
                            if isinstance(item["vin"], str) and VIN.fullmatch(item["vin"])]
            lookup = db.execute("""
                SELECT body FROM events WHERE session=? AND kind='vehicle_lookup' ORDER BY id DESC LIMIT 1
                """, (session,)).fetchone()
            result["vehicle"] = identity(result["profile"], observations, json.loads(lookup[0]) if lookup else None)
            detection = db.execute("""
                SELECT body FROM events WHERE session=? AND kind='pid_discovery' ORDER BY id DESC LIMIT 1
                """, (session,)).fetchone()
            result["discovery"] = json.loads(detection[0]) if detection else None
            result["segments"] = [dict(r) for r in db.execute(
                "SELECT * FROM segments WHERE session=? ORDER BY id", (session,)
            )]
            result["scans"] = [dict(r) for r in db.execute(
                "SELECT * FROM scans WHERE session=? ORDER BY id DESC LIMIT 100", (session,)
            )]
            result["event_count"] = db.execute(
                "SELECT count(*) FROM events WHERE session=?", (session,)
            ).fetchone()[0]
            return result

    def events_of(self, session, kind, limit=40):
        with self.read() as db:
            return [decode_row(r, "body") for r in db.execute(
                "SELECT * FROM events WHERE session=? AND kind=? ORDER BY id DESC LIMIT ?", (session, kind, limit)
            )]

    def events_kind(self, kind, limit=40):
        """Newest events of one kind across every recording (read-only)."""
        with self.read() as db:
            return [decode_row(r, "body") for r in db.execute(
                "SELECT * FROM events WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit))]

    def signal_summary(self, session, keys, segment=None, ecu=None):
        """Count, min, max and mean per catalog signal for one responder (read-only)."""
        if not keys or len(keys) > 12 or any(key not in SIGNALS for key in keys):
            raise ValueError("Select one to twelve catalog signals")
        with self.read() as db:
            ecu = ecu or self.engine(db, session, segment) or PRIMARY_ECU
            placeholders = ",".join("?" for _ in keys)
            rows = db.execute(f"""
                SELECT key, count(*) n, min(CAST(value AS REAL)) lo, max(CAST(value AS REAL)) hi,
                       avg(CAST(value AS REAL)) mean, min(ts) first, max(ts) last
                  FROM items WHERE session=? AND ecu=? AND kind='sample' AND key IN ({placeholders})
                   AND segment=COALESCE(?,segment) AND json_type(value) IN ('integer','real')
                 GROUP BY key""", (session, ecu, *keys, segment)).fetchall()
            return {"ecu": ecu, "signals": {r["key"]: {"unit": SIGNALS[r["key"]].unit, "samples": r["n"],
                                                       "min": r["lo"], "max": r["hi"],
                                                       "mean": round(r["mean"], 3) if r["mean"] is not None else None,
                                                       "first_ts": r["first"], "last_ts": r["last"]}
                                            for r in rows}}

    @staticmethod
    def engine(db, session, segment=None):
        row = db.execute("""
            SELECT json_extract(body, '$.engine_ecu') FROM events WHERE session=? AND kind='pid_discovery'
               AND (? IS NULL OR segment<=?)
             ORDER BY id DESC LIMIT 1
            """, (session, segment, segment)).fetchone()
        return row[0] if row else None

    def latest(self, session, segment, ecu=None):
        with self.read() as db:
            ecu = ecu or self.engine(db, session, segment) or PRIMARY_ECU
            rows = db.execute("""
                SELECT i.key,i.ecu,i.ts,i.exchange,i.value
                  FROM items i
                 WHERE i.id IN (
                     SELECT (SELECT id FROM items WHERE segment=? AND session=? AND kind='sample'
                                AND ecu=? AND key=json_each.value ORDER BY id DESC LIMIT 1)
                       FROM json_each(?)
                 )
                """, (segment, session, ecu, encode(list(SIGNALS))))
            return {r["key"]: decode_row(r, "value") for r in rows}

    def scans(self, session, scan=None, kind=None, after=0, limit=500):
        with self.read() as db:
            row = db.execute(
                "SELECT * FROM scans WHERE session=? AND id=COALESCE(?,id) ORDER BY id DESC LIMIT 1",
                (session, scan),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            items = db.execute("""
                SELECT i.id,i.exchange,i.ts,i.kind,i.key,i.ecu,i.value
                  FROM exchanges e JOIN items i ON i.exchange=e.id
                 WHERE e.scan=? AND i.id>? AND i.kind=COALESCE(?,i.kind)
                 ORDER BY i.id LIMIT ?
                """, (row["id"], after, kind, limit+1)).fetchall()
            result["items"] = [decode_row(r, "value") for r in items[:limit]]
            result["next_after"] = items[limit-1]["id"] if len(items) > limit else None
            # Replies in this snapshot that were incomplete, garbled, refused or errored (never silently "normal").
            result["problem_exchanges"] = [dict(r) for r in db.execute(
                "SELECT id,command,status FROM exchanges WHERE scan=? AND status IN "
                "('incomplete','unparsed','link_error','adapter_error','negative','partial') ORDER BY id LIMIT 200",
                (row["id"],))]
            return result

    def timeline(self, session, after=0, limit=100):
        with self.read() as db:
            return [decode_row(r, "body") for r in db.execute(
                "SELECT * FROM events WHERE session=? AND id>? ORDER BY id LIMIT ?", (session, after, limit)
            )]

    def recent_events(self, session, limit=100):
        with self.read() as db:
            return [decode_row(r, "body") for r in db.execute(
                "SELECT * FROM events WHERE session=? ORDER BY id DESC LIMIT ?", (session, limit)
            )]

    def raw(self, session, after=None, limit=24, status=None):
        sql = "SELECT * FROM exchanges WHERE session=?"
        values = [session]
        if status:
            sql += " AND status=?"
            values.append(status)
        if after is not None:
            sql += " AND id>? ORDER BY id"
            values.append(after)
        else:
            sql += " ORDER BY id DESC"
        with self.read() as db:
            return [raw_row(r) for r in db.execute(sql+" LIMIT ?", (*values, limit))]

    def exchange(self, exchange):
        with self.read() as db:
            entry = db.execute("SELECT * FROM exchanges WHERE id=?", (exchange,)).fetchone()
            if entry is None:
                raise ValueError("No such exchange")
            result = raw_row(entry)
            result["items"] = [decode_row(r, "value") for r in db.execute(
                "SELECT * FROM items WHERE exchange=? ORDER BY id", (exchange,)
            )]
            return result

    def series(self, session, keys, seconds=120, segment=None, start=None, end=None, buckets=280,
               ecu=None):
        if not keys or len(keys) > 8 or any(key not in SIGNALS for key in keys):
            raise ValueError("Select one to eight catalog signals")
        with self.read() as db:
            info = db.execute("SELECT * FROM sessions WHERE id=?", (session,)).fetchone()
            if info is None:
                raise ValueError("No such session")
            ecu = ecu or self.engine(db, session, segment) or PRIMARY_ECU
            beginning = info["started"]
            finish = info["ended"] or time.time()
            if segment is not None:
                part = db.execute("SELECT * FROM segments WHERE id=? AND session=?", (segment, session)).fetchone()
                if part is None:
                    raise ValueError("Segment does not belong to the session")
                beginning, finish = part["started"], part["ended"] or finish
            lower = max(beginning, finish-seconds) if start is None else beginning+start
            upper = finish if end is None else min(finish, beginning+end)
            if upper < lower:
                lower = upper
            step = max(.002, (upper-lower)/max(1,buckets))
            placeholders = ",".join("?" for _ in keys)
            result = {key: [] for key in keys}
            # Select bucket extrema per signal and ignition segment so short spikes
            # survive decimation. Exact (unbucketed) samples remain in the export.
            rows = db.execute(f"""
                WITH selection AS (
                    SELECT id,key,ts,exchange,segment,CAST(value AS REAL) y,
                           CAST((ts-?)/? AS INTEGER) slot
                      FROM items
                     WHERE session=? AND ecu=? AND kind='sample'
                       AND key IN ({placeholders}) AND ts BETWEEN ? AND ?
                       AND segment=COALESCE(?,segment)
                       AND json_type(value) IN ('integer','real')
                ), extrema AS (
                    SELECT *,
                           ROW_NUMBER() OVER(PARTITION BY key,slot,segment ORDER BY y,id) low,
                           ROW_NUMBER() OVER(PARTITION BY key,slot,segment ORDER BY y DESC,id DESC) high
                      FROM selection
                )
                SELECT * FROM extrema WHERE low=1 OR high=1 ORDER BY ts,id
                """, (lower, step, session, ecu, *keys, lower, upper, segment))
            for row in rows:
                result[row["key"]].append([
                    round(row["ts"]-beginning, 3), row["y"], row["exchange"], row["segment"]
                ])
            return {"origin": beginning, "start": lower-beginning, "end": upper-beginning,
                    "ecu": ecu, "series": result}

    def export(self, session, cutoff):
        with self.read() as db:
            db.execute("BEGIN")
            header = db.execute("SELECT * FROM sessions WHERE id=?", (session,)).fetchone()
            if not header:
                raise ValueError("No such session")
            yield {"type": "header", "format": "openobd.ndjson.v1", "exported": time.time(),
                   "cutoff": cutoff, "session": dict(header), "catalog": [s.public() for s in SIGNALS.values()]}
            for table in ("segments", "scans", "events", "exchanges", "items"):
                when = {"segments": "started", "scans": "started", "events": "ts",
                        "exchanges": "received", "items": "ts"}[table]
                for row in db.execute(
                    f"SELECT * FROM {table} WHERE session=? AND {when}<=? ORDER BY id", (session, cutoff)
                ):
                    if table == "exchanges":
                        value = raw_row(row)
                    elif table in ("events", "items"):
                        value = decode_row(row, "body" if table == "events" else "value")
                    else:
                        value = dict(row)
                    yield {"type": table, "data": value}


class Store(Evidence):
    def __init__(self, path):
        super().__init__(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = RLock()
        self.writer = sqlite3.connect(self.path, check_same_thread=False, timeout=4)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("PRAGMA synchronous=FULL")
        self.writer.executescript(SCHEMA)
        self.recover()

    def recover(self):
        # After an unclean shutdown close captures at the last persisted event,
        # not at the next application launch.
        with self.lock, self.writer as db:
            for (session, started) in db.execute("SELECT id,started FROM sessions WHERE ended IS NULL").fetchall():
                last = db.execute("""
                    SELECT max(ts) FROM (SELECT max(received) ts FROM exchanges WHERE session=?
                                  UNION ALL SELECT max(ts) FROM events WHERE session=?
                                  UNION ALL SELECT max(started) FROM segments WHERE session=?)
                    """, (session, session, session)).fetchone()[0] or started
                db.execute("UPDATE sessions SET ended=? WHERE id=?", (last, session))
                db.execute("UPDATE segments SET ended=? WHERE session=? AND ended IS NULL", (last, session))
                db.execute("UPDATE scans SET ended=?,status='interrupted' WHERE session=? AND ended IS NULL",
                           (last, session))

    def close(self):
        with self.lock:
            self.writer.close()

    def start(self, mode, source, profile, name, resume=None):
        now = time.time()
        with self.lock, self.writer as db:
            if resume is not None:
                row = db.execute("SELECT mode,source,profile FROM sessions WHERE id=?", (resume,)).fetchone()
                if row != (mode, source, profile):
                    raise ValueError("Resume requires the same capture source, connection and vehicle profile")
                db.execute("UPDATE sessions SET ended=NULL WHERE id=?", (resume,))
                session = resume
            else:
                session = db.execute("""
                    INSERT INTO sessions(mode,source,profile,name,started) VALUES(?,?,?,?,?)
                    """, (mode, source, profile, name, now)).lastrowid
            segment = db.execute(
                "INSERT INTO segments(session,name,started) VALUES(?,?,?)",
                (session, "Reconnected" if resume is not None else "Initial capture", now),
            ).lastrowid
        return session, segment

    def segment(self, session, name):
        now = time.time()
        with self.lock, self.writer as db:
            db.execute("UPDATE segments SET ended=? WHERE session=? AND ended IS NULL", (now, session))
            return db.execute("INSERT INTO segments(session,name,started) VALUES(?,?,?)",
                              (session, name, now)).lastrowid

    def set_profile(self, session, label):
        """Relabel a session's vehicle profile. The change is kept as a timeline event."""
        with self.lock, self.writer as db:
            row = db.execute("SELECT profile FROM sessions WHERE id=?", (session,)).fetchone()
            if row is None:
                raise ValueError("No such session")
            if row[0] == label:
                return
            segment = db.execute("SELECT id FROM segments WHERE session=? ORDER BY id DESC LIMIT 1",
                                 (session,)).fetchone()
            if segment is None:
                raise ValueError("No capture segment exists")
            db.execute("UPDATE sessions SET profile=? WHERE id=?", (label, session))
            db.execute("INSERT INTO events(session,segment,ts,kind,body) VALUES(?,?,?,?,?)",
                       (session, segment[0], time.time(), "profile_changed",
                        encode({"from": row[0], "to": label})))

    def finish(self, session):
        now = time.time()
        with self.lock, self.writer as db:
            db.execute("UPDATE segments SET ended=? WHERE session=? AND ended IS NULL", (now, session))
            db.execute("UPDATE sessions SET ended=? WHERE id=?", (now, session))
            db.execute("UPDATE scans SET ended=?,status='interrupted' WHERE session=? AND ended IS NULL",
                       (now, session))

    def start_scan(self, session, segment):
        with self.lock, self.writer as db:
            return db.execute("""
                INSERT INTO scans(session,segment,started,status) VALUES(?,?,?,'collecting')
                """, (session, segment, time.time())).lastrowid

    def finish_scan(self, scan, status):
        with self.lock, self.writer as db:
            db.execute("UPDATE scans SET ended=?,status=? WHERE id=?", (time.time(), status, scan))

    def event(self, session, segment, kind, body):
        with self.lock, self.writer as db:
            return db.execute("INSERT INTO events(session,segment,ts,kind,body) VALUES(?,?,?,?,?)",
                              (session, segment, time.time(), kind, encode(body))).lastrowid

    def record(self, session, segment, scan, reply, status, detail, items):
        with self.lock, self.writer as db:
            exchange = db.execute("""
                INSERT INTO exchanges(session,segment,scan,sent,received,duration_ms,command,raw,status,detail)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (session, segment, scan, reply.sent, reply.received, reply.duration_ms,
                      reply.command, reply.raw, status, detail)).lastrowid
            db.executemany("""
                INSERT INTO items(exchange,session,segment,ts,kind,key,ecu,value) VALUES(?,?,?,?,?,?,?,?)
                """, ((exchange, session, segment, reply.received, kind, key, ecu, encode(value))
                      for kind, key, ecu, value in items))
            return exchange
