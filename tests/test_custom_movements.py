"""Custom movements (made in the Speediance app, never in the library) and add_exercise_to_workouts."""

from __future__ import annotations

import copy
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from speediance_mcp.tools import workouts
from tests import fixtures as fx
from tests.helpers import make_app
from tests.test_tools_workouts import TemplateStore

CUSTOM = {"sort": 2, "groupId": 77001, "actionLibraryId": 77002, "title": "Sam Sulek Curl", "isCustom": 1,
          "completionMethod": 1, "templatePresetId": -1, "setsAndReps": "15,15,15", "weights": "10.0,10.0,10.0",
          "level": None, "leftRight": "0,0,0", "breakTime2": "60,60,60",
          "sportMode": "1,1,1", "selectCompletionMethod": "1,1,1"}
SECOND = {"id": 9002, "code": "b" * 24, "name": "Mon PM", "actionNum": 1, "durationMinute": 20}


def store_with_custom():
    store = TemplateStore()
    store.details["a" * 24]["actionLibraryList"].append(copy.deepcopy(CUSTOM))
    store.rows.append(dict(SECOND))
    store.details["b" * 24] = {**SECOND, "actionLibraryList": [copy.deepcopy(fx.TEMPLATE_9001["actionLibraryList"][0])]}
    return store


class TestCustomMovements(unittest.TestCase):
    def test_get_workout_marks_custom_and_is_reusable(self):
        app, _ = make_app(self, store_with_custom().routes())
        got = workouts.get_workout(app, "a" * 24)
        custom = got["exercises"][1]
        self.assertEqual((custom["kind"], custom["custom"], custom["groupId"]), ("reps", True, 77001))
        self.assertEqual(custom["sets"][0], {"reps": 15, "weight": 10.0, "side": None, "rest": 60})
        self.assertNotIn("custom", got["exercises"][0])

    def test_list_custom_movements(self):
        app, _ = make_app(self, store_with_custom().routes())
        got = workouts.list_custom_movements(app)
        self.assertEqual(got["count"], 1)
        row = got["movements"][0]
        self.assertEqual((row["name"], row["actionLibraryId"], row["groupId"]), ("Sam Sulek Curl", 77002, 77001))
        self.assertEqual(row["templates"], [{"code": "a" * 24, "name": "Pull Day"}])

    def test_round_trip_update_keeps_custom(self):
        store = store_with_custom()
        app, _ = make_app(self, store.routes())
        exercises = workouts.get_workout(app, "a" * 24)["exercises"]
        got = workouts.update_workout(app, "a" * 24, exercises=exercises)
        self.assertTrue(got["verified"])
        sent = store.posts[-1]["actionLibraryList"]
        self.assertEqual([a["actionLibraryId"] for a in sent], [3210, 77002])
        self.assertEqual((sent[1]["groupId"], sent[1]["weights"], sent[1]["setsAndReps"]),
                         (77001, "10.0,10.0,10.0", "15,15,15"))

    def test_rename_only_rebuilds_custom(self):
        store = store_with_custom()
        app, _ = make_app(self, store.routes())
        self.assertTrue(workouts.update_workout(app, "a" * 24, name="Pull Day 2")["verified"])
        self.assertEqual(store.posts[-1]["actionLibraryList"][1]["actionLibraryId"], 77002)

    def test_add_custom_by_name_to_several(self):
        store = store_with_custom()
        app, _ = make_app(self, store.routes())
        got = workouts.add_exercise_to_workouts(
            app, ["a" * 24, "b" * 24], {"name": "sam sulek curl", "sets": [{"reps": 15, "weight": 10}] * 3})
        self.assertTrue(got["allVerified"])
        self.assertEqual(got["results"][0]["skipped"], "already contains it")
        sent = store.posts[-1]["actionLibraryList"]
        self.assertEqual([a["actionLibraryId"] for a in sent], [3210, 77002])
        self.assertEqual(len(store.posts), 1)

    def test_add_library_exercise_at_position(self):
        store = store_with_custom()
        app, _ = make_app(self, store.routes())
        got = workouts.add_exercise_to_workouts(app, ["a" * 24], {"actionLibraryId": 2940,
                                                                 "sets": [{"reps": 10, "weight": 20}]}, position=1)
        self.assertTrue(got["allVerified"])
        self.assertEqual([a["actionLibraryId"] for a in store.posts[-1]["actionLibraryList"]], [2940, 3210, 77002])

    def test_unknown_action_library_id(self):
        app, _ = make_app(self, store_with_custom().routes())
        with self.assertRaises(ToolError):
            workouts.add_exercise_to_workouts(app, ["a" * 24], {"actionLibraryId": 5, "sets": [{"reps": 1, "weight": 1}]})

    def test_bad_template_is_reported_not_fatal(self):
        store = store_with_custom()
        app, _ = make_app(self, store.routes())
        got = workouts.add_exercise_to_workouts(app, ["nope", "b" * 24],
                                                {"group_id": 294, "sets": [{"reps": 10, "weight": 20}]})
        self.assertFalse(got["allVerified"])
        self.assertIn("error", got["results"][0])
        self.assertTrue(got["results"][1]["verified"])


class TestCustomSessionWeights(unittest.TestCase):
    def test_weight_comes_from_volume_when_no_weight_arrays(self):
        from speediance_mcp.speediance.parsing import parse_list_exercises
        sets = [{"finishedCount": 15, "targetCount": 15, "capacity": c, "time": 15, "leftRight": 0}
                for c in (300.0, 600.0, 900.0)]
        ex = parse_list_exercises([{"actionLibraryGroupId": 77001, "actionLibraryName": "Sam Sulek Curl",
                                    "completionMethod": 1, "finishedReps": sets}])[0]
        self.assertEqual(ex["weights"], [20.0, 40.0, 60.0])
        self.assertTrue(ex["setLog"][0]["weightFromVolume"])
        self.assertEqual(ex["volume"], 1800.0)


if __name__ == "__main__":
    unittest.main()
