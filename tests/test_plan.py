from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unicodedata
from unittest.mock import patch
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import plan


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "voice.sqlite"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE ZFOLDER (Z_PK INTEGER PRIMARY KEY, ZENCRYPTEDNAME TEXT);
            CREATE TABLE ZCLOUDRECORDING (
                Z_PK INTEGER PRIMARY KEY, ZUNIQUEID TEXT, ZCUSTOMLABELFORSORTING TEXT,
                ZPATH TEXT, ZDATE REAL, ZDURATION REAL, ZFOLDER INTEGER);
        """)
        self.folders = ["표본관측", "통계실습", "자료해석",
                        "예시 강의", "현장연구"]
        self.db.executemany("INSERT INTO ZFOLDER VALUES (?,?)", enumerate(self.folders, 1))
        self.rows = []
        self.schedule_path = Path(self.tmp.name) / "test-schedule.json"
        self.schedule_data = {
            "start_date": "2037-09-01",
            "end_date": "2037-12-18",
            "timezone": "Asia/Seoul",
            "min_duration_seconds": 600,
            "early_start_minutes": 15,
            "courses": dict(zip(self.folders, self.folders)),
            "schedule": {
                "mon": [{"start": "09:00", "end": "10:30", "course": "표본관측"}],
                "tue": [{"start": "15:00", "end": "16:30", "course": "예시 강의"},
                        {"start": "16:30", "end": "18:00", "course": "현장연구"}],
                "wed": [{"start": "10:30", "end": "12:00", "course": "표본관측"},
                        {"start": "13:00", "end": "15:00", "course": "통계실습"},
                        {"start": "15:00", "end": "16:30", "course": "자료해석"}],
                "thu": [{"start": "15:00", "end": "16:30", "course": "예시 강의"},
                        {"start": "16:30", "end": "18:00", "course": "현장연구"}],
            },
        }
        self.write_schedule()
        schedule_path = patch.object(plan, "SCHEDULE_PATH", self.schedule_path)
        schedule_path.start()
        self.addCleanup(schedule_path.stop)

    def write_schedule(self):
        self.schedule_path.write_text(json.dumps(self.schedule_data), encoding="utf-8")

    def add(self, title="새로운 녹음", started="2037-09-22T15:02:00+09:00",
            duration=4000, folder=None, visible=True):
        pk = self.db.execute("SELECT COUNT(*)+1 FROM ZCLOUDRECORDING").fetchone()[0]
        timestamp = datetime.fromisoformat(started).timestamp() - plan.APPLE_UNIX_OFFSET
        self.db.execute("INSERT INTO ZCLOUDRECORDING VALUES (?,?,?,?,?,?,?)",
                        (pk, f"id-{pk}", title, f"{pk}.m4a", timestamp, duration, folder))
        self.db.commit()
        if visible:
            self.rows.append({"title": title, "duration_seconds": plan.rounded_seconds(duration)})
        return pk

    def run_plan(self, **overrides):
        payload = {"total_count": len(self.rows), "rows": self.rows, "folders": self.folders}
        payload.update(overrides)
        return plan.build_plan(self.path, date(2037, 10, 3), json.dumps(payload))

    def test_rename_and_move_together(self):
        self.add()
        action = self.run_plan()["actions"][0]
        self.assertEqual(action["rename_to"], "9월 22일 예시 강의")
        self.assertEqual(action["move_to"], "예시 강의")
        self.assertEqual(action["desired_folder_pk"], 4)

    def test_legacy_separators_are_normalized_and_standard_names_are_noops(self):
        cases = [
            ("9/22 예시강의", "9월 22일 예시강의"),
            ("9월 22일 예시 강의", None),
            ("9/22 예시 강의 2/2", "9월 22일 예시 강의 2-2"),
            ("9월 22일 예시 강의 1/2", "9월 22일 예시 강의 1-2"),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.db.execute("DELETE FROM ZCLOUDRECORDING")
                self.rows.clear()
                self.add(unicodedata.normalize("NFD", title), folder=4)
                actions = self.run_plan()["actions"]
                if expected is None:
                    self.assertEqual(actions, [])
                else:
                    self.assertEqual(len(actions), 1)
                    self.assertEqual(actions[0]["rename_to"], expected)

    def test_move_only_and_rename_only(self):
        self.add("9월 22일 예시 강의", folder=1)
        self.assertIsNone(self.run_plan()["actions"][0]["rename_to"])
        self.assertEqual(self.run_plan()["actions"][0]["move_to"], "예시 강의")
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZFOLDER=4, ZCUSTOMLABELFORSORTING='새로운 녹음'")
        self.db.commit()
        self.rows[0]["title"] = "새로운 녹음"
        action = self.run_plan()["actions"][0]
        self.assertIsNotNone(action["rename_to"])
        self.assertIsNone(action["move_to"])

    def test_rerun_after_apply_has_zero_actions(self):
        self.add()
        action = self.run_plan()["actions"][0]
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                        (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
        self.db.commit()
        self.rows[0]["title"] = action["desired_title"]
        self.assertEqual(self.run_plan()["actions"], [])

    def test_partial_list_and_identity_mismatch_stop_all_edits(self):
        self.add()
        self.assertEqual(self.run_plan(total_count=2)["status"], "fatal")
        self.rows[0]["title"] = "wrong title"
        result = self.run_plan()
        self.assertEqual(result["status"], "fatal")
        self.assertEqual(result["actions"], [])

    def test_missing_or_duplicate_folder_skips(self):
        self.add()
        self.assertEqual(self.run_plan(folders=self.folders[:3])["actions"], [])
        self.db.execute("INSERT INTO ZFOLDER VALUES (6,'예시 강의')")
        self.db.commit()
        self.assertEqual(self.run_plan()["actions"], [])

    def test_deleted_db_rows_do_not_enter_split_group(self):
        self.add("deleted fragment", visible=False)
        self.add("visible fragment", started="2037-09-22T15:20:00+09:00")
        action = self.run_plan()["actions"][0]
        self.assertEqual(action["desired_title"], "9월 22일 예시 강의")

    def test_excludes_short_outside_hours_and_semester(self):
        self.add(duration=600)
        self.add("evening", started="2037-09-22T18:00:00+09:00")
        self.add("old", started="2037-08-31T09:00:00+09:00")
        result = self.run_plan()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["reports"], [])

    def test_excluded_and_eligible_identity_collisions_stop_edits_and_cache(self):
        cases = [
            ("2037-08-31T09:00:00+09:00", 4000, 4000),
            ("2037-09-22T18:00:00+09:00", 4000, 4000),
            ("2037-09-22T15:00:00+09:00", 600, 600.4),
        ]
        cache = Path(self.tmp.name) / "state.json"
        for started, excluded_duration, eligible_duration in cases:
            for excluded_visible in (False, True):
                with self.subTest(started=started, excluded_visible=excluded_visible):
                    self.db.execute("DELETE FROM ZCLOUDRECORDING")
                    self.rows.clear()
                    self.add(started=started, duration=excluded_duration,
                             visible=excluded_visible)
                    self.add(duration=eligible_duration)
                    result = self.run_plan()
                    self.assertEqual(result["status"], "fatal")
                    self.assertEqual(result["reason"], "voice_memos_identity_mismatch")
                    self.assertEqual(result["actions"], [])
                    payload = json.dumps({"total_count": len(self.rows),
                                          "folders": self.folders, "rows": self.rows})
                    self.assertEqual(plan.remember(self.path, date(2037, 10, 3),
                                                  payload, cache)["status"], "not_saved")
                    self.assertFalse(cache.exists())
                    self.assertEqual(plan.check_cache(self.path, date(2037, 10, 3),
                                                     cache)["status"], "needs_ui")

    def test_duplicate_excluded_identities_stop_edits_and_cache(self):
        cache = Path(self.tmp.name) / "state.json"
        for first_visible in (False, True):
            with self.subTest(first_visible=first_visible):
                self.db.execute("DELETE FROM ZCLOUDRECORDING")
                self.rows.clear()
                self.add(duration=600, visible=first_visible)
                self.add(duration=600)
                self.assertEqual(self.run_plan()["status"], "fatal")
                payload = json.dumps({"total_count": len(self.rows),
                                      "folders": self.folders, "rows": self.rows})
                self.assertEqual(plan.remember(self.path, date(2037, 10, 3),
                                              payload, cache)["status"], "not_saved")
                self.assertFalse(cache.exists())

    def test_0900_class_accepts_0845_and_requires_positive_overlap(self):
        early = self.add("early", started="2037-09-21T08:45:00+09:00", duration=901)
        self.add("ends at class start", started="2037-09-21T08:45:00+09:00", duration=900)
        self.add("starts too early", started="2037-09-21T08:44:59+09:00", duration=1000)
        self.add("starts at class end", started="2037-09-21T10:30:00+09:00")
        result = self.run_plan()
        self.assertEqual([(a["z_pk"], a["course"]) for a in result["actions"]], [(early, "표본관측")])
        self.assertEqual(result["reports"], [])

    def test_off_schedule_and_personal_folders_can_save_cache_without_affecting_splits(self):
        self.db.execute("INSERT INTO ZFOLDER VALUES (6,'개인')")
        self.add("weekend", started="2037-09-26T15:00:00+09:00")
        self.add("between classes", started="2037-09-23T12:05:00+09:00", duration=900)
        self.add("private during class", folder=6)
        self.add("unseen private during class", folder=6, visible=False)
        lecture = self.add("9월 22일 예시 강의", folder=4)
        self.assertEqual(self.run_plan()["reports"], [])
        self.assertEqual(self.run_plan()["actions"], [])
        self.assertEqual(self.run_plan()["verified_candidates"], 1)
        today = date(2037, 10, 3)
        cache = Path(self.tmp.name) / "state.json"
        token = plan.fingerprint(self.path, today)
        self.assertTrue(plan.plan_inventory(self.path, today, self.inventory(), cache, token)["cache_saved"])
        self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "no_changes")
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZFOLDER=6 WHERE Z_PK=?", (lecture,))
        self.db.commit()
        self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "needs_ui")

    def test_personal_and_candidate_identity_collision_stops_edits(self):
        self.db.execute("INSERT INTO ZFOLDER VALUES (6,'개인')")
        self.add(folder=6, visible=False)
        self.add()
        self.assertEqual(self.run_plan()["reason"], "voice_memos_identity_mismatch")

    def test_dangling_folder_and_long_pathless_recording_are_held(self):
        dangling = self.add("folder not synced", folder=90)
        pathless = self.add("audio not synced")
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZPATH=NULL WHERE Z_PK=?", (pathless,))
        self.db.commit()
        result = self.run_plan()
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["reports"], [
            {"type": "source_folder_unverified", "z_pk": dangling},
            {"type": "recording_path_unverified", "z_pk": pathless},
        ])

    def test_tie_is_held_and_does_not_enter_split_group(self):
        tied = self.add("split across classes", started="2037-09-23T14:45:00+09:00", duration=1800)
        self.add("confirmed", started="2037-09-23T13:00:00+09:00")
        result = self.run_plan()
        self.assertEqual(result["reports"], [{"type": "timetable_ambiguous", "z_pk": tied}])
        self.assertEqual([a["desired_title"] for a in result["actions"]], ["9월 23일 통계실습"])

    def test_schedule_validation(self):
        self.assertEqual(plan.load_schedule().timezone.key, "Asia/Seoul")
        self.assertTrue(plan.load_schedule(Path(plan.__file__).parents[1] / "schedule.example.json").slots)
        for field, value in [
            ("start_date", "2037-12-19"), ("end_date", "bad"), ("timezone", "Invalid/Zone"),
            ("min_duration_seconds", True), ("early_start_minutes", -1), ("courses", {}),
            ("excluded_dates", ["2038-01-01"]),
            ("schedule", {"monday": []}),
            ("schedule", {"mon": [{"start": "9:00", "end": "10:30", "course": "표본관측"}]}),
            ("schedule", {"mon": [{"start": "11:00", "end": "10:30", "course": "표본관측"}]}),
            ("schedule", {"mon": [{"start": "09:00", "end": "10:30", "course": "미등록"}]}),
        ]:
            with self.subTest(field=field, value=value):
                bad = Path(self.tmp.name) / "bad-schedule.json"
                bad.write_text(json.dumps({**self.schedule_data, field: value}))
                with self.assertRaisesRegex(ValueError, "bad-schedule.json"):
                    plan.load_schedule(bad)
        self.schedule_path.write_text('{"courses": {}, "courses": {}}')
        with self.assertRaisesRegex(ValueError, "duplicate schedule key"):
            plan.load_schedule()

    def test_schedule_digest_and_holiday_and_distinct_destination(self):
        self.folders[3] = "강의 정리 폴더"
        self.db.execute("UPDATE ZFOLDER SET ZENCRYPTEDNAME=? WHERE Z_PK=4", (self.folders[3],))
        self.add()
        today = date(2037, 10, 3)
        before = plan.fingerprint(self.path, today)
        self.schedule_data["courses"]["예시 강의"] = "강의 정리 폴더"
        self.write_schedule()
        action = self.run_plan()["actions"][0]
        self.assertEqual(action["destination_folder"], self.folders[3])
        self.assertEqual(action["move_to"], self.folders[3])
        self.assertEqual(action["desired_title"], "9월 22일 예시 강의")
        self.assertNotEqual(plan.fingerprint(self.path, today), before)
        self.schedule_data["excluded_dates"] = ["2037-09-22"]
        self.write_schedule()
        result = self.run_plan()
        self.assertEqual((result["actions"], result["reports"]), ([], []))

    def test_adjacent_classes_use_recording_overlap_not_only_start(self):
        cases = [
            ("2037-10-07T14:59:21+09:00", 4602, "자료해석"),
            ("2037-10-07T14:45:00+09:00", 1000, "통계실습"),
            ("2037-10-07T14:45:00+09:00", 4500, "자료해석"),
            ("2037-10-06T16:29:00+09:00", 4000, "현장연구"),
            ("2037-10-08T16:20:00+09:00", 601, "예시 강의"),
            ("2037-10-07T14:45:00+09:00", 1800, None),
        ]
        for started, seconds, expected in cases:
            with self.subTest(started=started, seconds=seconds):
                classification = "ambiguous" if expected is None else "matched"
                self.assertEqual(plan.classify(datetime.fromisoformat(started), seconds, plan.load_schedule()),
                                 (classification, expected))

    def test_adjacent_class_misclassification_is_repaired_without_false_fragments(self):
        self.add("10월 7일 표본관측", started="2037-10-07T10:31:12+09:00", duration=4497, folder=1)
        map_pk = self.add("10월 7일 통계실습 1-2", started="2037-10-07T13:00:57+09:00", duration=5378, folder=2)
        city_pk = self.add("10월 7일 통계실습 2-2", started="2037-10-07T14:59:21+09:00", duration=4602, folder=2)
        result = plan.build_plan(self.path, date(2037, 10, 7), self.inventory())
        self.assertEqual(result["reports"], [])
        self.assertEqual([(a["z_pk"], a["desired_title"], a["desired_folder_pk"]) for a in result["actions"]],
                         [(map_pk, "10월 7일 통계실습", 2), (city_pk, "10월 7일 자료해석", 3)])
        self.assertEqual(result["actions"][0]["move_to"], None)
        for action in result["actions"]:
            self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                            (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
            self.rows[action["z_pk"]-1]["title"] = action["desired_title"]
        self.db.commit()
        self.assertEqual(plan.build_plan(self.path, date(2037, 10, 7), self.inventory())["actions"], [])

    def test_tomorrow_new_recordings_after_today_cache_are_classified_and_saved(self):
        self.add("10월 7일 통계실습", started="2037-10-07T13:00:57+09:00", duration=5378, folder=2)
        self.add("10월 7일 자료해석", started="2037-10-07T14:59:21+09:00", duration=4602, folder=3)
        cache = Path(self.tmp.name) / "cache.json"
        today, tomorrow = date(2037, 10, 7), date(2037, 10, 8)
        saved = plan.plan_inventory(self.path, today, self.inventory(), cache, plan.fingerprint(self.path, today))
        self.assertTrue(saved["cache_saved"])
        self.add("새로운 녹음", started="2037-10-08T14:59:55+09:00", duration=4400)
        self.add("새로운 녹음 2", started="2037-10-08T16:29:10+09:00", duration=4300)
        checked = plan.check_cache(self.path, tomorrow, cache)
        self.assertEqual(checked["status"], "needs_ui")
        result = plan.plan_inventory(self.path, tomorrow, self.inventory(), cache, checked["snapshot_fingerprint"])
        self.assertEqual(result["reports"], [])
        self.assertEqual([a["desired_title"] for a in result["actions"]],
                         ["10월 8일 예시 강의", "10월 8일 현장연구"])
        for action in result["actions"]:
            self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                            (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
            self.rows[action["z_pk"]-1]["title"] = action["desired_title"]
        self.db.commit()
        saved = plan.plan_inventory(self.path, tomorrow, self.inventory(), cache, plan.fingerprint(self.path, tomorrow))
        self.assertTrue(saved["cache_saved"])
        self.assertEqual(plan.check_cache(self.path, tomorrow, cache)["status"], "no_changes")

    def test_same_course_real_fragments_still_receive_part_numbers(self):
        self.add("first", started="2037-10-07T13:00:00+09:00", duration=2000)
        self.add("second", started="2037-10-07T13:40:00+09:00", duration=1800)
        result = plan.build_plan(self.path, date(2037, 10, 7), self.inventory())
        self.assertEqual([a["desired_title"] for a in result["actions"]],
                         ["10월 7일 통계실습 1-2", "10월 7일 통계실습 2-2"])

    def test_today_single_standard_title_keeps_its_spacing(self):
        self.add("10월 8일 예시강의", started="2037-10-08T15:01:00+09:00", folder=4)
        self.assertEqual(plan.build_plan(self.path, date(2037, 10, 8), self.inventory())["actions"], [])

    def test_default_cache_is_in_temp_and_independent_of_working_directory(self):
        import os
        from tempfile import gettempdir
        self.assertTrue(plan.CACHE.is_relative_to(Path(gettempdir())))
        outputs=[]
        for cwd in (self.tmp.name, str(Path(plan.__file__).parent)):
            command=[sys.executable, "-B", "-c", "import plan; print(plan.CACHE)"]
            outputs.append(subprocess.check_output(command, cwd=cwd, text=True,
                env={**os.environ, "PYTHONPATH":str(Path(plan.__file__).parent)}).strip())
        self.assertEqual(outputs, [str(plan.CACHE)]*2)

    def test_split_titles_are_unique_and_stable(self):
        self.add("first")
        self.add("second", started="2037-09-22T15:20:00+09:00", duration=2000)
        actions = self.run_plan()["actions"]
        self.assertEqual([a["desired_title"] for a in actions],
                         ["9월 22일 예시 강의 1-2", "9월 22일 예시 강의 2-2"])

    def test_earlier_recording_is_always_1_of_2_even_when_later_was_already_named(self):
        first_pk = self.add("9월 22일 예시 강의 2-2", started="2037-09-22T15:13:00+09:00", duration=650, folder=4)
        second_pk = self.add("9월 22일 예시 강의", started="2037-09-22T15:23:00+09:00", duration=2287, folder=4)
        actions = self.run_plan()["actions"]
        self.assertEqual([(a["z_pk"], a["rename_to"]) for a in actions],
                         [(first_pk, "9월 22일 예시 강의 1-2"), (second_pk, "9월 22일 예시 강의 2-2")])

    def test_three_initial_fragments_receive_stable_three_part_titles(self):
        self.add("first")
        self.add("second", started="2037-09-22T15:20:00+09:00", duration=2000)
        self.add("third", started="2037-09-22T15:40:00+09:00", duration=1000)
        actions = self.run_plan()["actions"]
        self.assertEqual([a["desired_title"] for a in actions],
                         [f"9월 22일 예시 강의 {n}-3" for n in (1, 2, 3)])
        for action, visible_row in zip(actions, self.rows):
            self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                            (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
            visible_row["title"] = action["desired_title"]
        self.db.commit()
        self.assertEqual(self.run_plan()["actions"], [])

    def test_cache_remembers_an_initially_completed_inventory(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "state.json"
        result = self.run_plan()
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["reports"], [])
        payload = json.dumps({"total_count": len(self.rows),
                              "folders": self.folders, "rows": self.rows})
        self.assertEqual(plan.remember(self.path, date(2037, 10, 3), payload, cache)["status"], "ok")
        self.assertEqual(plan.check_cache(self.path, date(2037, 10, 3), cache)["status"], "no_changes")

    def test_verification_detects_partial_failure_or_changed_identity(self):
        pk = self.add(folder=4)
        expected = [{"z_pk": pk, "unique_id": f"id-{pk}", "title": "새로운 녹음",
                     "folder_pk": 4, "duration_seconds": 4000}]
        self.assertEqual(plan.verify(self.path, json.dumps(expected))["status"], "ok")
        for column, value in [("ZFOLDER", 3), ("ZCUSTOMLABELFORSORTING", "different"),
                              ("ZDURATION", 4002), ("ZUNIQUEID", "replaced")]:
            with self.subTest(column=column):
                self.db.execute(f"UPDATE ZCLOUDRECORDING SET {column}=? WHERE Z_PK=?", (value, pk))
                self.db.commit()
                self.assertEqual(plan.verify(self.path, json.dumps(expected))["status"], "failed")
                self.db.execute("UPDATE ZCLOUDRECORDING SET ZFOLDER=4,ZCUSTOMLABELFORSORTING='새로운 녹음',ZDURATION=4000,ZUNIQUEID=? WHERE Z_PK=?",
                                (f"id-{pk}", pk))
                self.db.commit()

    def test_duration_formats(self):
        for value in [4259, "1:10:59", "1시간, 10분, 59초"]:
            self.assertEqual(plan.parse_duration(value), 4259)

    def test_cache_requires_complete_ui_verification(self):
        cache = Path(self.tmp.name) / "state.json"
        self.add()
        payload = json.dumps({"total_count": 1, "folders": self.folders, "rows": self.rows})
        self.assertEqual(plan.check_cache(self.path, date(2037, 10, 3), cache)["status"], "needs_ui")
        self.assertEqual(plan.remember(self.path, date(2037, 10, 3), payload, cache)["status"], "not_saved")
        self.assertFalse(cache.exists())
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING='9월 22일 예시 강의', ZFOLDER=4")
        self.db.commit()
        self.rows[0]["title"] = "9월 22일 예시 강의"
        payload = json.dumps({"total_count": 1, "folders": self.folders, "rows": self.rows})
        self.assertEqual(plan.remember(self.path, date(2037, 10, 3), payload, cache)["status"], "ok")
        self.assertEqual(plan.check_cache(self.path, date(2037, 10, 3), cache)["status"], "no_changes")
        saved = json.loads(cache.read_text())
        self.assertEqual(list(saved), ["fingerprint"])

    def test_cache_invalidates_every_recording_and_folder_change(self):
        self.add("9월 22일 예시 강의", folder=4)
        initial = plan.fingerprint(self.path, date(2037, 10, 3))
        for column, value in [("ZCUSTOMLABELFORSORTING", "changed"), ("ZFOLDER", 1),
                              ("ZDURATION", 4100), ("ZPATH", None),
                              ("ZUNIQUEID", "replacement"), ("ZDATE", 0)]:
            with self.subTest(column=column):
                previous = self.db.execute(f"SELECT {column} FROM ZCLOUDRECORDING").fetchone()[0]
                self.db.execute(f"UPDATE ZCLOUDRECORDING SET {column}=?", (value,))
                self.db.commit()
                try:
                    self.assertNotEqual(plan.fingerprint(self.path, date(2037, 10, 3)), initial)
                finally:
                    self.db.execute(f"UPDATE ZCLOUDRECORDING SET {column}=?", (previous,))
                    self.db.commit()
        self.db.execute("UPDATE ZFOLDER SET ZENCRYPTEDNAME='renamed folder' WHERE Z_PK=4")
        self.db.commit()
        self.assertNotEqual(plan.fingerprint(self.path, date(2037, 10, 3)), initial)

    def test_future_recording_eligibility_invalidates_cache(self):
        self.add("future", started="2037-10-05T09:00:00+09:00")
        self.assertNotEqual(plan.fingerprint(self.path, date(2037, 10, 3)),
                            plan.fingerprint(self.path, date(2037, 10, 5)))

    def test_cache_cannot_remember_partial_or_ambiguous_inventory(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "state.json"
        for payload in [
            {"total_count": 2, "folders": self.folders, "rows": self.rows},
            {"total_count": 1, "folders": [], "rows": self.rows},
        ]:
            self.assertEqual(plan.remember(self.path, date(2037, 10, 3),
                                          json.dumps(payload), cache)["status"], "not_saved")
            self.assertFalse(cache.exists())

    def test_corrupt_cache_falls_back_to_ui(self):
        cache = Path(self.tmp.name) / "state.json"
        for value in ["not-json", "[]", "null", "123", "{}"]:
            cache.write_text(value)
            self.assertEqual(plan.check_cache(self.path, date(2037, 10, 3), cache)["status"], "needs_ui")

    def inventory(self):
        return json.dumps({"total_count": len(self.rows), "rows": self.rows, "folders": self.folders})

    def test_unseen_eligible_recording_never_enters_completed_cache(self):
        self.add("9월 22일 예시 강의", folder=4)
        missing = self.add("sync pending", started="2037-10-06T15:02:00+09:00", visible=False)
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 6)
        result = plan.plan_inventory(self.path, today, self.inventory(), cache, plan.fingerprint(self.path, today))
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["reports"][0]["type"], "db_candidate_not_visible")
        self.assertEqual(result["reports"][0]["z_pk"], missing)
        self.assertFalse(cache.exists())
        self.assertEqual(plan.remember(self.path, today, self.inventory(), cache)["status"], "not_saved")
        self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "needs_ui")
        # Merely becoming visible must lead to work, even with unchanged DB.
        self.rows.append({"title": "sync pending", "duration_seconds": 4000})
        result = plan.plan_inventory(self.path, today, self.inventory(), cache, plan.fingerprint(self.path, today))
        self.assertEqual([a["z_pk"] for a in result["actions"]], [missing])

    def test_file_plan_preflight_and_saved_identity_verification(self):
        self.add()
        today = date(2037, 10, 6)
        result = {**self.run_plan(), "snapshot_fingerprint": plan.fingerprint(self.path, today)}
        self.assertEqual(plan.verify_plan(self.path, today, result, before=True)["status"], "ok")
        self.assertEqual(plan.verify_plan(self.path, today, result)["status"], "failed")
        action = result["actions"][0]
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                        (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
        self.db.commit()
        self.assertEqual(plan.verify_plan(self.path, today, result)["status"], "ok")
        self.assertEqual(plan.verify_plan(self.path, today, result, before=True)["reason"], "database_changed_before_apply")

    def test_playback_and_bookkeeping_changes_keep_verified_cache(self):
        self.add("9월 22일 예시 강의", folder=4)
        for table, columns in plan.IGNORED_CACHE_FIELDS.items():
            for column in columns:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} REAL")
        self.db.commit()
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 3)
        self.assertEqual(plan.remember(self.path, today, self.inventory(), cache)["status"], "ok")
        for table, columns in plan.IGNORED_CACHE_FIELDS.items():
            for column in columns:
                with self.subTest(table=table, column=column):
                    self.db.execute(f"UPDATE {table} SET {column}=123")
                    self.db.commit()
                    self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "no_changes")

    def test_deletion_flags_and_unknown_fields_still_invalidate(self):
        self.add("9월 22일 예시 강의", folder=4)
        for column in ("ZFLAGS", "ZSHAREDFLAGS", "ZNEWSTATE"):
            self.db.execute(f"ALTER TABLE ZCLOUDRECORDING ADD COLUMN {column} INTEGER DEFAULT 0")
        self.db.commit()
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 3)
        for column in ("ZFLAGS", "ZSHAREDFLAGS", "ZNEWSTATE"):
            plan.remember(self.path, today, self.inventory(), cache)
            self.db.execute(f"UPDATE ZCLOUDRECORDING SET {column}=1")
            self.db.commit()
            self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "needs_ui")

    def test_new_daily_and_late_synced_recordings_are_not_skipped(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 6)
        plan.remember(self.path, today, self.inventory(), cache)
        self.add("새로운 녹음", started="2037-10-06T15:02:00+09:00")
        self.add("늦게 동기화된 녹음", started="2037-10-05T09:02:00+09:00", duration=4200)
        checked = plan.check_cache(self.path, today, cache)
        self.assertEqual(checked["status"], "needs_ui")
        result = plan.plan_inventory(self.path, today, self.inventory(), cache, checked["snapshot_fingerprint"])
        self.assertEqual({a["desired_title"] for a in result["actions"]},
                         {"10월 6일 예시 강의", "10월 5일 표본관측"})
        self.assertNotIn("cache_saved", result)
        self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "needs_ui")
        for action in result["actions"]:
            self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                            (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
            self.rows[action["z_pk"]-1]["title"] = action["desired_title"]
        self.db.commit()
        checked = plan.check_cache(self.path, today, cache)
        result = plan.plan_inventory(self.path, today, self.inventory(), cache, checked["snapshot_fingerprint"])
        self.assertEqual(result["actions"], [])
        self.assertTrue(result["cache_saved"])
        self.assertEqual(plan.check_cache(self.path, today, cache)["status"], "no_changes")

    def test_next_day_without_new_recordings_keeps_cache(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        plan.remember(self.path, date(2037, 10, 5), self.inventory(), cache)
        self.assertEqual(plan.check_cache(self.path, date(2037, 10, 6), cache)["status"], "no_changes")

    def test_change_during_collection_stops_plan_and_cache(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 6)
        checked = plan.check_cache(self.path, today, cache)
        collected = self.inventory()
        self.add(started="2037-10-06T15:02:00+09:00")
        result = plan.plan_inventory(self.path, today, collected, cache, checked["snapshot_fingerprint"])
        self.assertEqual(result["status"], "fatal")
        self.assertEqual(result["actions"], [])
        self.assertFalse(cache.exists())

    def test_change_during_verification_stops_plan_and_cache(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 6)
        token = plan.fingerprint(self.path, today)
        original = plan.build_plan
        def interrupted(*args):
            result = original(*args)
            self.db.execute("UPDATE ZCLOUDRECORDING SET ZFOLDER=1")
            self.db.commit()
            return result
        with patch.object(plan, "build_plan", side_effect=interrupted):
            result = plan.plan_inventory(self.path, today, self.inventory(), cache, token)
        self.assertEqual(result["status"], "fatal")
        self.assertEqual(result["actions"], [])
        self.assertFalse(cache.exists())

    def test_cache_save_failure_preserves_verified_noop(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 6)
        with patch.object(plan, "save_snapshot", side_effect=OSError("read-only cache directory")):
            result = plan.plan_inventory(self.path, today, self.inventory(), cache, plan.fingerprint(self.path, today))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actions"], [])
        self.assertFalse(result["cache_saved"])
        self.assertFalse(cache.exists())

    def test_bad_inventory_cannot_save_cache_in_one_pass(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        today = date(2037, 10, 6)
        token = plan.fingerprint(self.path, today)
        for payload in [
            {"total_count": 2, "folders": self.folders, "rows": self.rows},
            {"total_count": 1, "folders": [], "rows": self.rows},
        ]:
            result = plan.plan_inventory(self.path, today, json.dumps(payload), cache, token)
            self.assertFalse(result.get("cache_saved", False))
            self.assertFalse(cache.exists())


    def test_inventory_file_cli_requires_token_and_saves_verified_noop(self):
        self.add("9월 22일 예시 강의", folder=4)
        cache = Path(self.tmp.name) / "cache.json"
        inventory = Path(self.tmp.name) / "inventory.json"
        inventory.write_text(self.inventory())
        command = [sys.executable, "-B", str(Path(plan.__file__)), "--schedule", str(self.schedule_path), "--voice-db", str(self.path),
                   "--cache", str(cache), "--today", "2037-10-06"]
        checked = subprocess.run(command + ["--check"], capture_output=True, text=True, check=True)
        token = json.loads(checked.stdout)["snapshot_fingerprint"]
        rejected = subprocess.run(command + ["--inventory-file", str(inventory)], capture_output=True, text=True)
        self.assertEqual(rejected.returncode, 2)
        self.assertFalse(cache.exists())
        accepted = subprocess.run(command + ["--inventory-file", str(inventory), "--expected-fingerprint", token],
                                  capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(accepted.stdout)["cache_saved"])
        checked = subprocess.run(command + ["--check"], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(checked.stdout)["status"], "no_changes")

    def test_plan_file_cli_passes_actions_without_reprinting_and_verifies_saved_changes(self):
        self.add()
        directory = Path(self.tmp.name)
        cache, inventory, actions = [directory / name for name in ("cache.json", "inventory.json", "actions.json")]
        inventory.write_text(self.inventory())
        command = [sys.executable, "-B", str(Path(plan.__file__)), "--schedule", str(self.schedule_path), "--voice-db", str(self.path),
                   "--cache", str(cache), "--today", "2037-10-06"]
        checked = subprocess.run(command + ["--check"], capture_output=True, text=True, check=True)
        token = json.loads(checked.stdout)["snapshot_fingerprint"]
        result = subprocess.run(command + ["--inventory-file", str(inventory), "--plan-file", str(actions),
                                 "--expected-fingerprint", token], capture_output=True, text=True, check=True)
        self.assertNotIn("actions", json.loads(result.stdout))
        self.assertEqual(actions.stat().st_mode & 0o777, 0o600)
        self.assertFalse(cache.exists())
        subprocess.run(command + ["--validate-plan-file", str(actions)], capture_output=True, check=True)
        failed = subprocess.run(command + ["--verify-plan-file", str(actions)], capture_output=True)
        self.assertEqual(failed.returncode, 2)
        action = json.loads(actions.read_text())["actions"][0]
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZCUSTOMLABELFORSORTING=?,ZFOLDER=? WHERE Z_PK=?",
                        (action["desired_title"], action["desired_folder_pk"], action["z_pk"]))
        self.db.commit()
        result = subprocess.run(command + ["--verify-plan-file", str(actions)], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {"status": "ok", "checked": 1, "failed_ids": []})
        stale = subprocess.run(command + ["--validate-plan-file", str(actions)], capture_output=True)
        self.assertEqual(stale.returncode, 2)

    def test_recently_deleted_rows_with_eviction_date_are_excluded_until_restored(self):
        pk = self.add("9월 22일 예시 강의", folder=4, visible=False)
        self.db.execute("ALTER TABLE ZCLOUDRECORDING ADD COLUMN ZEVICTIONDATE REAL")
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZEVICTIONDATE=780000000.0 WHERE Z_PK=?", (pk,))
        self.db.commit()
        result = self.run_plan()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["reports"], [])
        self.assertEqual(result["actions"], [])
        before_fp = plan.fingerprint(self.path, date(2037, 10, 3))
        self.db.execute("UPDATE ZCLOUDRECORDING SET ZEVICTIONDATE=NULL WHERE Z_PK=?", (pk,))
        self.db.commit()
        after_fp = plan.fingerprint(self.path, date(2037, 10, 3))
        self.assertNotEqual(before_fp, after_fp)
        self.assertEqual(self.run_plan()["reports"][0]["type"], "db_candidate_not_visible")
        self.rows.append({"title": "9월 22일 예시 강의", "duration_seconds": 4000})
        self.assertEqual(self.run_plan()["summary"]["completed"], 1)


if __name__ == "__main__":
    unittest.main()
