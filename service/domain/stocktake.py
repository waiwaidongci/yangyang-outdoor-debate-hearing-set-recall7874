"""Recount missing machines per zone, bound the venue-wide loss, and hold or lend spares."""
import re

from ..codec import payload_hash
from ..errors import ServiceError
from . import inventory as inputs

SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._?-]{0,39}\Z")
RECORD = ("zone", "serial", "complete", "recorded_at")
OUTCOMES = ("recorded", "upgraded", "superseded", "replayed")
STATUSES = ("available", "held", "lent")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS stocktake_records (
            zone TEXT NOT NULL, serial TEXT NOT NULL, complete INTEGER NOT NULL,
            recorded_at INTEGER NOT NULL, PRIMARY KEY(zone, serial)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spare_machines (
            serial TEXT PRIMARY KEY, status TEXT NOT NULL, registered_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spare_loans (
            receipt TEXT PRIMARY KEY, borrower TEXT NOT NULL, lent_at INTEGER NOT NULL, digest TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spare_loan_items (
            receipt TEXT NOT NULL REFERENCES spare_loans(receipt),
            serial TEXT NOT NULL REFERENCES spare_machines(serial), PRIMARY KEY(receipt, serial)
        )
    """)


def serial(value, name="serial"):
    if not isinstance(value, str) or SERIAL.fullmatch(value) is None:
        raise ValueError(f"{name} needs a 1–40 character machine number")
    return value


def machine(value, name="serial"):
    parsed = serial(value, name)
    if "?" in parsed:
        raise ValueError(f"{name} needs a complete machine number without ?")
    return parsed


def totals(db):
    # 每区一机一单：完整机号全场去重；残缺机号可能跨区重合，至少按值去重、至多按单计数。
    complete, values, records = db.execute("""
        SELECT COUNT(DISTINCT CASE WHEN complete=1 THEN serial END),
               COUNT(DISTINCT CASE WHEN complete=0 THEN serial END),
               COUNT(CASE WHEN complete=0 THEN 1 END) FROM stocktake_records
    """).fetchone()
    return {"min_missing": complete + values, "max_missing": complete + records,
            "actual_missing": complete if records == 0 else None}


def pool_status(db):
    rows = dict(db.execute("SELECT status, COUNT(*) FROM spare_machines GROUP BY status"))
    available, held, lent = (rows.get(name, 0) for name in STATUSES)
    return {"available": available, "held": held, "lent": lent, "total": available + held + lent}


def adjust_hold(db, target):
    # 已借出的照单有效：只动 available 与 held，不触碰 lent。
    held = [row["serial"] for row in db.execute(
        "SELECT serial FROM spare_machines WHERE status='held' ORDER BY serial")]
    released, promoted = [], []
    if len(held) > target:
        released = held[target:]
        held = held[:target]
        db.executemany("UPDATE spare_machines SET status='available' WHERE serial=?",
                       [(value,) for value in released])
    if len(held) < target:
        promoted = [row["serial"] for row in db.execute(
            "SELECT serial FROM spare_machines WHERE status='available' ORDER BY serial LIMIT ?",
            (target - len(held),))]
        db.executemany("UPDATE spare_machines SET status='held' WHERE serial=?",
                       [(value,) for value in promoted])
        held += promoted
    return held, released, promoted


def apply_item(db, item):
    zone, value, complete = item["zone"], item["serial"], item["complete"]
    existing = db.execute("SELECT complete FROM stocktake_records WHERE zone=? AND serial=?",
                          (zone, value)).fetchone()
    supersedes = item["supersedes"]
    if supersedes is None or supersedes == value:
        if existing is None:
            db.execute("INSERT INTO stocktake_records VALUES (?, ?, ?, ?)",
                       (zone, value, int(complete), item["recorded_at"]))
            return "recorded"
        if bool(existing["complete"]) == complete:
            return "replayed"
        if complete:
            db.execute("UPDATE stocktake_records SET complete=1, recorded_at=? WHERE zone=? AND serial=?",
                       (item["recorded_at"], zone, value))
            return "upgraded"
        raise ServiceError(409, "record_conflict", "A complete record is already on file for this machine")
    source = db.execute("SELECT complete FROM stocktake_records WHERE zone=? AND serial=?",
                        (zone, supersedes)).fetchone()
    if source is None or source["complete"]:
        if existing is not None and existing["complete"]:
            return "replayed"  # 这条补录此前已经落账
        code = "supersede_unknown" if source is None else "supersede_complete"
        raise ServiceError(409, code, f"Superseded machine number {supersedes} is not an open incomplete record")
    db.execute("DELETE FROM stocktake_records WHERE zone=? AND serial=?", (zone, supersedes))
    if existing is None:
        db.execute("INSERT INTO stocktake_records VALUES (?, ?, 1, ?)", (zone, value, item["recorded_at"]))
    elif not existing["complete"]:
        db.execute("UPDATE stocktake_records SET complete=1, recorded_at=? WHERE zone=? AND serial=?",
                   (item["recorded_at"], zone, value))
    return "superseded"


def record(db, data):
    inputs.fields(data, ("records",))
    rows = data["records"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("records must be an array of 1–100 entries")
    items, quarantined = [], []
    for offset, raw in enumerate(rows, 1):
        try:
            inputs.fields(raw, RECORD, ("supersedes",))
            item = {"zone": inputs.token(raw["zone"], "zone"), "line": offset,
                    "serial": serial(raw["serial"]), "complete": inputs.boolean(raw["complete"], "complete"),
                    "recorded_at": inputs.timestamp(raw["recorded_at"], "recorded_at"),
                    "supersedes": raw.get("supersedes")}
            if item["complete"]:
                machine(item["serial"])
            if item["supersedes"] is not None:
                item["supersedes"] = serial(item["supersedes"], "supersedes")
                if not item["complete"]:
                    raise ValueError("A supplementary record must carry the complete machine number")
            items.append(item)
        except (KeyError, TypeError, ValueError) as exc:
            quarantined.append({"line": offset, "reason": str(exc)})
    if not items:
        raise ServiceError(422, "empty_batch", "All stocktake rows were quarantined")
    seen, replaced = set(), set()
    for item in items:
        key = (item["zone"], item["serial"])
        if key in seen:
            raise ServiceError(422, "duplicate_record", f"Batch repeats machine number {item['serial']} in {item['zone']}")
        seen.add(key)
        supersedes = item["supersedes"]
        if supersedes is not None and supersedes != item["serial"]:
            source = (item["zone"], supersedes)
            if source in replaced or source in seen:
                raise ServiceError(422, "supersede_cycle", f"Batch handles {supersedes} in {item['zone']} twice")
            replaced.add(source)
    had_incomplete = db.execute("SELECT 1 FROM stocktake_records WHERE complete=0 LIMIT 1").fetchone()
    counts = dict.fromkeys(OUTCOMES, 0)
    for item in items:
        counts[apply_item(db, item)] += 1
    result = totals(db)
    hold_adjusted = False
    if had_incomplete and result["actual_missing"] is not None:
        # 晚到的完整机号认清实缺：其余备用机按实缺留机。
        adjust_hold(db, result["actual_missing"])
        hold_adjusted = True
    return {**counts, "quarantined": quarantined, **result,
            "hold_adjusted": hold_adjusted, "spares": pool_status(db)}


def query(db, data):
    inputs.fields(data, (), ("zone", "limit", "offset"))
    zone = data.get("zone")
    if zone is not None:
        zone = inputs.token(zone, "zone")
    limit = inputs.number(data.get("limit", 25), "limit", 1, 100)
    offset = inputs.number(data.get("offset", 0), "offset", 0, 2**62)
    where, params = ("WHERE zone=?", (zone,)) if zone is not None else ("", ())
    page = [dict(row) | {"complete": bool(row["complete"])} for row in db.execute(
        f"SELECT zone, serial, complete, recorded_at FROM stocktake_records {where} "
        "ORDER BY zone, serial LIMIT ? OFFSET ?", (*params, limit, offset))]
    filtered = db.execute(f"SELECT COUNT(*) FROM stocktake_records {where}", params).fetchone()[0]
    zones = [dict(row) for row in db.execute("""
        SELECT zone, COUNT(*) AS records, SUM(complete=0) AS incomplete
        FROM stocktake_records GROUP BY zone ORDER BY zone
    """)]
    # 换页两数照旧、只看一区也不少一台：min/max 始终按全场记录计算。
    result = totals(db)
    result.update({"zones": zones, "total_records": sum(row["records"] for row in zones),
                   "filtered_records": filtered, "limit": limit, "offset": offset, "records": page})
    return result


def register(db, data):
    inputs.fields(data, ("registered_at", "serials"))
    at = inputs.timestamp(data["registered_at"], "registered_at")
    values = data["serials"]
    if not isinstance(values, list) or not 1 <= len(values) <= 100:
        raise ValueError("serials must be an array of 1–100 machine numbers")
    machines = [machine(value) for value in values]
    if len(set(machines)) != len(machines):
        raise ValueError("serials must be distinct")
    recorded = 0
    for value in machines:
        cursor = db.execute("INSERT OR IGNORE INTO spare_machines VALUES (?, 'available', ?)", (value, at))
        recorded += cursor.rowcount
    return {"registered": recorded, "replayed": len(machines) - recorded, "spares": pool_status(db)}


def reserve(db, data):
    inputs.fields(data, ("count",))
    target = inputs.number(data["count"], "count", 0, 100000)
    held, released, promoted = adjust_hold(db, target)
    result = totals(db)
    result.update({"requested": target, "held": len(held), "released": released, "promoted": promoted,
                   "guarantees_coverage": len(held) >= result["max_missing"], "spares": pool_status(db)})
    return result


def loan_detail(db, row):
    serials = [item["serial"] for item in db.execute(
        "SELECT serial FROM spare_loan_items WHERE receipt=? ORDER BY serial", (row["receipt"],))]
    return {"receipt": row["receipt"], "borrower": row["borrower"], "lent_at": row["lent_at"],
            "serials": serials, "count": len(serials), "status": "lent", "valid": True}


def checkout(db, data):
    inputs.fields(data, ("receipt", "borrower", "lent_at"), ("serials", "count"))
    receipt = inputs.token(data["receipt"], "receipt")
    borrower = inputs.token(data["borrower"], "borrower")
    at = inputs.timestamp(data["lent_at"], "lent_at")
    want_serials, want_count = data.get("serials"), data.get("count")
    if (want_serials is None) == (want_count is None):
        raise ValueError("Supply exactly one of serials or count")
    if want_serials is not None:
        if not isinstance(want_serials, list) or not 1 <= len(want_serials) <= 100:
            raise ValueError("serials must be an array of 1–100 machine numbers")
        picked = [machine(value) for value in want_serials]
        if len(set(picked)) != len(picked):
            raise ValueError("serials must be distinct")
        want_count = None
    else:
        want_count = inputs.number(want_count, "count", 1, 1000)
        picked = None
    digest = payload_hash({"receipt": receipt, "borrower": borrower, "lent_at": at,
                           "serials": picked, "count": want_count})
    existing = db.execute("SELECT * FROM spare_loans WHERE receipt=?", (receipt,)).fetchone()
    if existing:
        if existing["digest"] != digest:
            raise ServiceError(409, "receipt_conflict", "Receipt identifier already names another loan")
        return loan_detail(db, existing)
    if picked is None:
        picked = [row["serial"] for row in db.execute(
            "SELECT serial FROM spare_machines WHERE status='available' ORDER BY serial LIMIT ?", (want_count,))]
        if len(picked) < want_count:
            raise ServiceError(409, "spare_shortage", f"Only {len(picked)} machines are borrowable")
    else:
        marks = ",".join("?" * len(picked))
        known = {row["serial"]: row["status"] for row in db.execute(
            f"SELECT serial, status FROM spare_machines WHERE serial IN ({marks})", picked)}
        blocked = [value for value in picked if known.get(value) != "available"]
        if blocked:
            raise ServiceError(409, "machine_unavailable", f"Not borrowable: {', '.join(sorted(blocked))}")
    db.execute("INSERT INTO spare_loans VALUES (?, ?, ?, ?)", (receipt, borrower, at, digest))
    db.executemany("INSERT INTO spare_loan_items VALUES (?, ?)", [(receipt, value) for value in picked])
    db.executemany("UPDATE spare_machines SET status='lent' WHERE serial=?", [(value,) for value in picked])
    row = db.execute("SELECT * FROM spare_loans WHERE receipt=?", (receipt,)).fetchone()
    return loan_detail(db, row)


def coverage(db, data):
    inputs.fields(data, (), ())
    result = totals(db)
    spares = pool_status(db)
    needed = result["actual_missing"] if result["actual_missing"] is not None else result["max_missing"]
    result.update({"needed": needed, "spares": spares, "borrowable": spares["available"],
                   "shortfall": max(0, needed - spares["held"]), "covered": spares["held"] >= needed})
    return result


def inspect_loan(db, data):
    inputs.fields(data, ("receipt",))
    row = db.execute("SELECT * FROM spare_loans WHERE receipt=?",
                     (inputs.token(data["receipt"], "receipt"),)).fetchone()
    if row is None:
        raise ServiceError(404, "loan_unknown", "No spare loan with this receipt")
    return loan_detail(db, row)


ACTIONS = {
    "record-missing-machines": record,
    "query-missing-machines": query,
    "register-spare-machines": register,
    "reserve-spare-machines": reserve,
    "checkout-spare-machines": checkout,
    "query-spare-coverage": coverage,
    "inspect-spare-loan": inspect_loan,
}

REPLAY_ACTIONS = {"record-missing-machines", "register-spare-machines", "reserve-spare-machines",
                  "checkout-spare-machines"}
