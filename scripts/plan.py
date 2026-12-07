#!/usr/bin/env python3
"""Read-only lecture title/folder planner; all mutations belong to Voice Memos UI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


APPLE_UNIX_OFFSET = 978_307_200
SCHEDULE_PATH = Path(__file__).resolve().parents[1] / "schedule.json"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

VOICE_DB = Path.home() / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings/CloudRecordings.db"
CACHE = Path(tempfile.gettempdir()) / f"lecture-recording-organizer-{os.getuid()}" / "state.json"

@dataclass(frozen=True)
class Schedule:
    start_date: date
    end_date: date
    timezone: ZoneInfo
    min_duration_seconds: int
    early_start: timedelta
    excluded_dates: frozenset[date]
    courses: dict[str, str]
    slots: dict[int, list[tuple[time, time, str]]]
    digest: str


def emit(payload: dict, exit_code: int = 0) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    raise SystemExit(exit_code)


def ro_connect(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def normalized_title(value: str | None) -> str:
    text = unicodedata.normalize("NFC", value or "").strip()
    text = re.sub(r"\.m4a$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<=\d)[:：](?=\d)", "/", text, count=1)
    return re.sub(r"\s+", " ", text).strip()


def canonical_title(value: str) -> str:
    text = normalized_title(value)
    text = re.sub(r"^(\d+)/(\d+) ", r"\1월 \2일 ", text)
    return re.sub(r" (\d+)/(\d+)$", r" \1-\2", text)


def rounded_seconds(value: float | int) -> int:
    return int(float(value) + 0.5)


def parse_duration(value: object) -> int:
    if isinstance(value, (int, float)):
        return rounded_seconds(value)
    text = str(value or "").strip().replace(" ", "")
    if not text:
        raise ValueError("empty duration")
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return rounded_seconds(float(text))
    clock = re.fullmatch(r"(?:(\d+):)?(\d+):(\d+)", text)
    if clock:
        hours = int(clock.group(1) or 0)
        return hours * 3600 + int(clock.group(2)) * 60 + int(clock.group(3))
    hours = re.search(r"(\d+)시간", text)
    minutes = re.search(r"(\d+)분", text)
    seconds = re.search(r"(\d+)초", text)
    if not any((hours, minutes, seconds)):
        raise ValueError(f"unsupported duration: {value}")
    return int(hours.group(1) if hours else 0) * 3600 + int(minutes.group(1) if minutes else 0) * 60 + int(seconds.group(1) if seconds else 0)


def parse_hhmm(value: str) -> time:
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        raise ValueError("class times must use HH:MM")
    return time.fromisoformat(value)


def parse_date(value: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("schedule dates must use YYYY-MM-DD")
    return date.fromisoformat(value)


def unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate schedule key")
        result[key] = value
    return result


def load_schedule(path: Path | None = None) -> Schedule:
    path = SCHEDULE_PATH if path is None else path
    try:
        raw = path.read_bytes()
        data = json.loads(raw, object_pairs_hook=unique_keys)
        start, end = parse_date(data["start_date"]), parse_date(data["end_date"])
        if start > end:
            raise ValueError("start_date must be on or before end_date")
        zone = ZoneInfo(data["timezone"])
        minimum, early = data["min_duration_seconds"], data["early_start_minutes"]
        if type(minimum) is not int or minimum < 0:
            raise ValueError("min_duration_seconds must be a nonnegative integer")
        if type(early) is not int or not 0 <= early < 24 * 60:
            raise ValueError("early_start_minutes must be an integer between 0 and 1439")
        dates = data.get("excluded_dates", [])
        if not isinstance(dates, list):
            raise ValueError("excluded_dates must be an array")
        excluded = frozenset(parse_date(value) for value in dates)
        if any(not start <= value <= end for value in excluded):
            raise ValueError("excluded_dates must fall within the semester")
        courses = data["courses"]
        if not isinstance(courses, dict) or not courses:
            raise ValueError("courses must map course names to folder names")
        if any(not course.strip() or not isinstance(folder, str) or not folder.strip()
               for course, folder in courses.items()):
            raise ValueError("course and folder names must be nonempty strings")
        if len({normalized_title(course) for course in courses}) != len(courses):
            raise ValueError("course names must be unique after normalization")
        schedule = data["schedule"]
        if not isinstance(schedule, dict) or not schedule:
            raise ValueError("schedule must map weekdays to class slots")
        slots = {}
        for day, classes in schedule.items():
            if day not in WEEKDAYS or not isinstance(classes, list):
                raise ValueError("schedule must map mon–sun to arrays of class slots")
            day_slots = slots[WEEKDAYS.index(day)] = []
            for slot in classes:
                begins, ends = parse_hhmm(slot["start"]), parse_hhmm(slot["end"])
                course = slot["course"]
                if begins >= ends or course not in courses:
                    raise ValueError("each class needs start < end and a configured course")
                day_slots.append((begins, ends, course))
        if not any(slots.values()):
            raise ValueError("schedule must contain a class")
        return Schedule(start, end, zone, minimum, timedelta(minutes=early), excluded,
                        courses, slots, hashlib.sha256(raw).hexdigest())
    except (OSError, ValueError, KeyError, TypeError, ZoneInfoNotFoundError) as error:
        raise ValueError(f"{path.name}: {error}") from error


def classify(started: datetime, duration_seconds: float, schedule: Schedule) -> tuple[str, str | None]:
    started = started.astimezone(schedule.timezone)
    day = started.date()
    if day in schedule.excluded_dates:
        return "no_overlap", None
    start_seconds = started.timestamp()
    finish_seconds = start_seconds + duration_seconds
    overlaps = {}
    for start, end, course in schedule.slots.get(day.weekday(), []):
        begins = datetime.combine(day, start, schedule.timezone).timestamp()
        ends = datetime.combine(day, end, schedule.timezone).timestamp()
        if begins - schedule.early_start.total_seconds() <= start_seconds < ends:
            overlap = min(finish_seconds, ends) - max(start_seconds, begins)
            if overlap > 0:
                overlaps[course] = max(overlap, overlaps.get(course, 0))
    if not overlaps:
        return "no_overlap", None
    longest = max(overlaps.values())
    matches = [course for course, overlap in overlaps.items() if overlap == longest]
    return ("matched", matches[0]) if len(matches) == 1 else ("ambiguous", None)


def load_voice_rows(path: Path, today: date, schedule: Schedule, folders: dict[str, list[int]]) -> tuple[list[dict], Counter[tuple[str, int]]]:
    with ro_connect(path) as db:
        cols = {row["name"] for row in db.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
        eviction = ", ZEVICTIONDATE" if "ZEVICTIONDATE" in cols else ""
        rows = db.execute(
            f"""
            SELECT Z_PK, ZUNIQUEID, ZCUSTOMLABELFORSORTING, ZPATH, ZDATE, ZDURATION, ZFOLDER{eviction}
            FROM ZCLOUDRECORDING
            ORDER BY ZDATE
            """
        ).fetchall()
    return voice_candidates(rows, today, schedule, folders)


def voice_candidates(rows: list, today: date, schedule: Schedule, folders: dict[str, list[int]]) -> tuple[list[dict], Counter[tuple[str, int]]]:
    result = []
    ignored: Counter[tuple[str, int]] = Counter()
    course_folders = {normalized_title(folder) for folder in schedule.courses.values()}
    personal_ids = {pk for name, ids in folders.items() if name not in course_folders for pk in ids}
    known_ids = {pk for ids in folders.values() for pk in ids}
    upper = min(today, schedule.end_date)
    for row in rows:
        # Recently Deleted rows can still have ZPATH but are absent from All Recordings.
        if "ZEVICTIONDATE" in row.keys() and row["ZEVICTIONDATE"] is not None:
            continue
        title = row["ZCUSTOMLABELFORSORTING"] or ""
        duration = float(row["ZDURATION"] or 0)
        seconds = rounded_seconds(duration)
        key = (normalized_title(title), seconds)
        folder_pk = row["ZFOLDER"]
        if folder_pk in personal_ids or duration <= schedule.min_duration_seconds:
            ignored[key] += 1
            continue
        started = datetime.fromtimestamp(float(row["ZDATE"]) + APPLE_UNIX_OFFSET, timezone.utc).astimezone(schedule.timezone)
        if not schedule.start_date <= started.date() <= upper:
            ignored[key] += 1
            continue
        classification, course = classify(started, duration, schedule)
        if classification == "no_overlap":
            ignored[key] += 1
            continue
        if folder_pk is not None and folder_pk not in known_ids:
            hold = "source_folder_unverified"
        elif not row["ZPATH"]:
            hold = "recording_path_unverified"
        elif classification == "ambiguous":
            hold = "timetable_ambiguous"
        else:
            hold = None
        result.append(
            {
                "z_pk": int(row["Z_PK"]),
                "folder_pk": folder_pk,
                "unique_id": row["ZUNIQUEID"],
                "current_title": title,
                "started": started,
                "seconds": seconds,
                "course": course,
                "hold": hold,
            }
        )
    return result, ignored


def folder_index(rows) -> dict[str, list[int]]:
    folders = defaultdict(list)
    for row in rows:
        folders[normalized_title(row["ZENCRYPTEDNAME"])].append(int(row["Z_PK"]))
    return dict(folders)


def load_folders(path: Path) -> dict[str, list[int]]:
    with ro_connect(path) as db:
        return folder_index(db.execute("SELECT Z_PK, ZENCRYPTEDNAME FROM ZFOLDER"))


def load_visible(raw: str) -> tuple[int, list[dict]]:
    payload = json.load(sys.stdin) if raw == "-" else json.loads(raw)
    rows = payload["rows"]
    total = int(payload["total_count"])
    visible = []
    for row in rows:
        title = row.get("title") or row.get("description") or ""
        duration = row.get("duration_seconds", row.get("duration"))
        visible.append(
            {
                "title": title,
                "normalized_title": normalized_title(title),
                "seconds": parse_duration(duration),
            }
        )
    return total, visible


def base_title(row: dict) -> str:
    started = row["started"]
    return f"{started.month}월 {started.day}일 {row['course']}"


def existing_title_slot(current: str, base: str, count: int) -> int | None:
    # Normalize legacy date/part separators for slot matching; assignment writes canonical_title.
    current_norm, base_norm = canonical_title(current), normalized_title(base)
    current_norm, base_norm = current_norm.replace(" ", ""), base_norm.replace(" ", "")
    if current_norm == base_norm:
        return 1
    match = re.fullmatch(re.escape(base_norm) + r"(\d+)-(\d+)", current_norm)
    if not match:
        return None
    position, total = map(int, match.groups())
    if count == 1 and 1 <= position <= total:
        return 1  # Do not renumber an already named historical fragment.
    return position if total == count and 1 <= position <= count else None


def assign_titles(group: list[dict], preserve_single_part: bool = True) -> None:
    count = len(group)
    if count == 1 and not preserve_single_part and re.search(r"\d+-\d+$", canonical_title(group[0]["current_title"])):
        group[0]["desired_title"] = base_title(group[0])
        return
    used: set[int] = set()
    for row in group:
        base = base_title(row)
        slot = existing_title_slot(row["current_title"], base, count)
        if slot is not None and slot not in used:
            row["desired_title"] = canonical_title(row["current_title"])
            used.add(slot)
        else:
            row["desired_title"] = None
    for chronological_index, row in enumerate(group, 1):
        if row["desired_title"] is not None:
            continue
        base = base_title(row)
        if count == 1:
            row["desired_title"] = base
            continue
        position = chronological_index
        if position in used:
            position = next(number for number in range(1, count + 1) if number not in used)
        used.add(position)
        row["desired_title"] = f"{base} {position}-{count}"


def serialize_row(row: dict) -> dict:
    return {
        "z_pk": row["z_pk"],
        "unique_id": row["unique_id"],
        "started_local": row["started"].isoformat(timespec="seconds"),
        "course": row["course"],
        "folder_pk": row["folder_pk"],
        "current_title": row["current_title"],
        "desired_title": row.get("desired_title"),
        "duration_seconds": row["seconds"],
    }


def build_plan(voice_db: Path, today: date, visible_raw: str, schedule: Schedule | None = None) -> dict:
    schedule = schedule or load_schedule()
    if visible_raw == "-":
        visible_raw = sys.stdin.read()
    total_count, visible = load_visible(visible_raw)
    if total_count != len(visible):
        return {"status": "fatal", "reason": "incomplete_all_recordings_ax", "expected_rows": total_count, "received_rows": len(visible), "actions": []}

    folders = load_folders(voice_db)
    voice_rows, ignored_counts = load_voice_rows(voice_db, today, schedule, folders)
    voice_by_key: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for row in voice_rows:
        voice_by_key[(normalized_title(row["current_title"]), row["seconds"])].append(row)
    visible_counts = Counter((row["normalized_title"], row["seconds"]) for row in visible)

    verified, reports = [], []
    for item in visible:
        key = (item["normalized_title"], item["seconds"])
        matches = voice_by_key.get(key, [])
        # Skip only a uniquely identified excluded row. Mixed or duplicate
        # identities must stop edits and prevent a false completion cache.
        if not matches and ignored_counts[key] == 1 and visible_counts[key] == 1:
            continue
        if len(matches) == 1 and ignored_counts[key] == 0 and visible_counts[key] == 1:
            row = dict(matches[0])
            verified.append(row)
            continue
        reports.append({"type": "list_unverified", "title": item["title"], "duration_seconds": item["seconds"]})

    if reports:
        return {"status": "fatal", "reason": "voice_memos_identity_mismatch", "actions": [], "reports": reports}

    # The UI excludes deleted rows and may temporarily omit a live sync item.
    # Do not guess which one it is: visible work can proceed, but an unseen
    # eligible DB row must never be included in a completed snapshot.
    verified_ids = {row["z_pk"] for row in verified}
    reports.extend({"type": "db_candidate_not_visible", **serialize_row(row)}
                   for row in voice_rows if row["z_pk"] not in verified_ids)

    timetable_rows = []
    for row in verified:
        if row["hold"]:
            reports.append({"type": row["hold"], "z_pk": row["z_pk"]})
        else:
            timetable_rows.append(row)

    grouped: dict[tuple[date, str], list[dict]] = defaultdict(list)
    for row in timetable_rows:
        grouped[(row["started"].date(), row["course"])].append(row)
    for group in grouped.values():
        group.sort(key=lambda row: row["started"])
        assign_titles(group, preserve_single_part=group[0]["started"].date() < today)

    payload = json.loads(visible_raw)
    visible_folders = Counter(normalized_title(name) for name in payload["folders"])
    actions, completed = [], 0
    for row in sorted(timetable_rows, key=lambda item: item["started"]):
        course = row["course"]
        destination = schedule.courses[course]
        folder_key = normalized_title(destination)
        ids = folders.get(folder_key, [])
        if len(ids) != 1 or visible_folders[folder_key] != 1:
            reports.append({
                "type": "folder_missing_or_duplicate",
                "course": course,
                "db_count": len(ids),
                "ui_count": visible_folders[folder_key],
                "z_pk": row["z_pk"],
            })
            continue
        rename = normalized_title(row["current_title"]) != normalized_title(row["desired_title"])
        move = row["folder_pk"] != ids[0]
        if rename or move:
            actions.append({
                **serialize_row(row),
                "rename_to": row["desired_title"] if rename else None,
                "move_to": destination if move else None,
                "destination_folder": destination,
                "desired_folder_pk": ids[0],
            })
        else:
            completed += 1

    return {
        "status": "ok",
        "all_recordings_count": total_count,
        "verified_candidates": len(verified),
        "actions": actions,
        "reports": reports,
        "summary": {
            "rename": sum(bool(action["rename_to"]) for action in actions),
            "move": sum(bool(action["move_to"]) for action in actions),
            "completed": completed,
            "reports": len(reports),
        },
    }


def verify(voice_db: Path, raw: str) -> dict:
    """Check the same recording identities after UI edits."""
    expected = json.loads(sys.stdin.read() if raw == "-" else raw)
    failures = []
    with ro_connect(voice_db) as db:
        cols = {row["name"] for row in db.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
        active = " AND ZEVICTIONDATE IS NULL" if "ZEVICTIONDATE" in cols else ""
        for item in expected:
            row = db.execute(
                "SELECT ZCUSTOMLABELFORSORTING, ZFOLDER, ZDURATION, ZUNIQUEID "
                f"FROM ZCLOUDRECORDING WHERE Z_PK=? AND ZPATH IS NOT NULL{active}",
                (item["z_pk"],),
            ).fetchone()
            if (row is None
                or row["ZUNIQUEID"] != item["unique_id"]
                or normalized_title(row["ZCUSTOMLABELFORSORTING"]) != normalized_title(item["title"])
                or row["ZFOLDER"] != item["folder_pk"]
                or rounded_seconds(row["ZDURATION"] or 0) != item["duration_seconds"]):
                failures.append(item["z_pk"])
    return {"status": "ok" if not failures else "failed", "checked": len(expected), "failed_ids": failures}


# These fields affect playback preferences or Core Data bookkeeping only.
# Keep deletion flags and unknown fields: an undocumented state change must
# still invalidate the cache rather than hide a new/restored/deleted recording.
IGNORED_CACHE_FIELDS = {
    "ZCLOUDRECORDING": {"Z_OPT", "ZPLAYBACKPOSITION", "ZPLAYBACKRATE", "ZPLAYBACKSPEED",
                        "ZSTUDIOMIXENABLED", "ZSTUDIOMIXLEVEL",
                        "ZSILENCEREMOVERENABLED", "ZSKIPSILENCEENABLED"},
    "ZFOLDER": {"Z_OPT", "ZRANK"},
}


def fingerprint(voice_db: Path, today: date, schedule: Schedule | None = None) -> str:
    schedule = schedule or load_schedule()
    with ro_connect(voice_db) as db:
        db.execute("BEGIN")
        state = {
            table: [{key: row[key] for key in row.keys() if key not in IGNORED_CACHE_FIELDS[table]}
                    for row in db.execute(f"SELECT * FROM {table} ORDER BY Z_PK")]
            for table in ("ZCLOUDRECORDING", "ZFOLDER")
        }
    eligible, _ = voice_candidates(state["ZCLOUDRECORDING"], today, schedule, folder_index(state["ZFOLDER"]))
    state["eligible_ids"] = [row["z_pk"] for row in eligible]
    state["database"] = str(voice_db.resolve())
    state["policy"] = schedule.digest
    state["code"] = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                     for name in ("plan.py", "collect.mjs", "apply.mjs")}
    encoded = json.dumps(state, ensure_ascii=False, default=lambda value: value.hex()).encode()
    return hashlib.sha256(encoded).hexdigest()


def check_cache(voice_db: Path, today: date, cache: Path, schedule: Schedule | None = None) -> dict:
    current = fingerprint(voice_db, today, schedule)
    # The caller passes this token with the collected UI inventory. It proves
    # the logical DB state stayed unchanged across the entire UI collection.
    needs_ui = {"status": "needs_ui", "snapshot_fingerprint": current}
    try:
        saved = json.loads(cache.read_text())
    except (OSError, ValueError):
        return {**needs_ui, "reason": "no_verified_snapshot"}
    if not isinstance(saved, dict):
        return {**needs_ui, "reason": "invalid_verified_snapshot"}
    if saved.get("fingerprint") != current:
        return {**needs_ui, "reason": "recordings_folders_or_rules_changed"}
    return {"status": "no_changes", "basis": "unchanged_ui_verified_snapshot", "actions": []}


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Atomic replacement: interruption cannot leave a partial success record.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        json.dump(payload, handle, ensure_ascii=False)
        temp_path = handle.name
    try:
        os.replace(temp_path, path)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def save_snapshot(cache: Path, value: str) -> None:
    write_json(cache, {"fingerprint": value})


def verify_plan(voice_db: Path, today: date, payload: dict, before: bool = False, schedule: Schedule | None = None) -> dict:
    if payload["status"] != "ok":
        return {"status": "failed", "reason": "invalid_plan"}
    if before and payload["snapshot_fingerprint"] != fingerprint(voice_db, today, schedule):
        return {"status": "failed", "reason": "database_changed_before_apply"}
    expected = [{"z_pk": action["z_pk"], "unique_id": action["unique_id"],
                 "title": action["current_title"] if before else action["desired_title"],
                 "folder_pk": action["folder_pk"] if before else action["desired_folder_pk"],
                 "duration_seconds": action["duration_seconds"]}
                for action in payload["actions"]]
    return verify(voice_db, json.dumps(expected))


def plan_inventory(voice_db: Path, today: date, raw: str, cache: Path, expected: str, schedule: Schedule | None = None) -> dict:
    schedule = schedule or load_schedule()
    before = fingerprint(voice_db, today, schedule)
    if before != expected:
        return {"status": "fatal", "reason": "database_changed_during_collection", "actions": []}
    result = build_plan(voice_db, today, raw, schedule)
    if fingerprint(voice_db, today, schedule) != before:
        return {"status": "fatal", "reason": "database_changed_during_verification", "actions": []}
    if result["status"] == "ok" and not result["actions"] and not result["reports"]:
        try:
            save_snapshot(cache, before)
            result["cache_saved"] = True
        except OSError as error:
            # A cache-write failure does not invalidate the verified no-op.
            result["cache_saved"] = False
            result["cache_error"] = str(error)
    return result


def remember(voice_db: Path, today: date, raw: str, cache: Path, schedule: Schedule | None = None) -> dict:
    schedule = schedule or load_schedule()
    if raw == "-":
        raw = sys.stdin.read()
    before = fingerprint(voice_db, today, schedule)
    result = build_plan(voice_db, today, raw, schedule)
    if result["status"] != "ok" or result["actions"] or result["reports"]:
        return {"status": "not_saved", "reason": "not_fully_verified_complete"}
    if fingerprint(voice_db, today, schedule) != before:
        return {"status": "not_saved", "reason": "database_changed_during_verification"}
    save_snapshot(cache, before)
    return {"status": "ok", "verified_candidates": result["verified_candidates"]}


def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inventory-file", type=Path, help="Collected UI file; plan and cache a verified no-op in one call")
    parser.add_argument("--plan-file", type=Path, help="Write the inventory plan to this private file; print only counts/reports")
    mode.add_argument("--validate-plan-file", type=Path, help="Validate unchanged DB snapshot and identities before UI edits")
    mode.add_argument("--verify-plan-file", type=Path, help="Verify saved titles, folders, durations and identities after UI edits")
    parser.add_argument("--expected-fingerprint", help="snapshot_fingerprint from --check, before UI collection")
    mode.add_argument("--visible-json", help="Complete UI rows, total_count and folder names; - for stdin")
    mode.add_argument("--verify-json", help="Expected z_pk, unique_id, title, folder_pk, duration_seconds; - for stdin")
    mode.add_argument("--check", action="store_true", help="Skip UI only when the last fully verified DB snapshot is unchanged")
    mode.add_argument("--remember-json", help="Fresh complete UI inventory after all work; save only if no actions/reports remain")
    parser.add_argument("--voice-db", type=Path, default=VOICE_DB)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--schedule", type=Path, help="Schedule JSON, defaults to schedule.json in the skill directory")
    parser.add_argument("--today", type=date.fromisoformat)
    args = parser.parse_args()
    if args.inventory_file is not None and not args.expected_fingerprint:
        parser.error("--inventory-file requires --expected-fingerprint from --check")
    if args.plan_file is not None and args.inventory_file is None:
        parser.error("--plan-file requires --inventory-file")
    try:
        schedule = load_schedule(args.schedule)
        today = args.today or datetime.now(schedule.timezone).date()
        if args.check:
            result = check_cache(args.voice_db, today, args.cache, schedule)
        elif args.inventory_file is not None:
            result = plan_inventory(args.voice_db, today, args.inventory_file.read_text(),
                                    args.cache, args.expected_fingerprint, schedule)
            if args.plan_file is not None:
                write_json(args.plan_file, {**result, "snapshot_fingerprint": args.expected_fingerprint})
                result = {key: value for key, value in result.items() if key != "actions"}
                result["plan_file"] = str(args.plan_file.resolve())
        elif args.validate_plan_file is not None or args.verify_plan_file is not None:
            path = args.validate_plan_file or args.verify_plan_file
            result = verify_plan(args.voice_db, today, json.loads(path.read_text()),
                                 before=args.validate_plan_file is not None, schedule=schedule)
        elif args.remember_json is not None:
            result = remember(args.voice_db, today, args.remember_json, args.cache, schedule)
        elif args.verify_json is not None:
            result = verify(args.voice_db, args.verify_json)
        else:
            result = build_plan(args.voice_db, today, args.visible_json, schedule)
        emit(result, 0 if result["status"] in ("ok", "no_changes", "needs_ui") else 2)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RuntimeError, json.JSONDecodeError) as error:
        emit({"status": "fatal", "reason": type(error).__name__, "detail": str(error), "actions": []}, 2)


if __name__ == "__main__":
    main()
