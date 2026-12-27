"""Synthetic tests for the Suwayomi queue watchdog decision function."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


SCRIPT = Path(__file__).with_name("suwayomi-queue-watchdog.py")
SPEC = importlib.util.spec_from_file_location("suwayomi_queue_watchdog", SCRIPT)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"Cannot load watchdog script at {SCRIPT}")
watchdog = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = watchdog
SPEC.loader.exec_module(watchdog)


def queue(state: str = "STARTED", *, chapter_id: int = 11, progress: float = 0.0,
          item_state: str = "QUEUED", tries: int = 0,
          downloaded: bool = False) -> dict:
    return {
        "state": state,
        "queue": [
            {
                "position": 0,
                "progress": progress,
                "state": item_state,
                "tries": tries,
                "chapter": {"id": chapter_id, "isDownloaded": downloaded},
            }
        ],
    }


class WatchdogDecisionTests(unittest.TestCase):
    def test_error_only_queue_is_ignored(self):
        _state, action = watchdog.check(
            {}, queue(item_state="ERROR", state="STARTED"), now=10_000
        )
        self.assertEqual("wait", action)

    def test_empty_queue_is_ignored(self):
        _state, action = watchdog.check(
            {}, {"state": "STARTED", "queue": []}, now=10_000
        )
        self.assertEqual("wait", action)

    def test_stopped_queue_is_never_recovered_without_an_arm(self):
        state, action = watchdog.check({}, queue(state="STOPPED"), now=1_000)
        self.assertEqual("wait", action)

        state, action = watchdog.check(
            state, queue(state="STOPPED"), now=1_000 + 3_600, arm=False
        )
        self.assertEqual("wait", action)

    def test_progress_change_restarts_the_unchanged_timer(self):
        first = queue(progress=0.0)
        state, action = watchdog.check({}, first, now=1_000)
        self.assertEqual("wait", action)

        progressed = queue(progress=0.25, item_state="DOWNLOADING")
        state, action = watchdog.check(state, progressed, now=1_000 + 900)
        self.assertEqual("wait", action)

        state, action = watchdog.check(state, progressed, now=1_000 + 900 + 899)
        self.assertEqual("wait", action)
        state, action = watchdog.check(state, progressed, now=1_000 + 900 + 900)
        self.assertEqual("recover", action)

    def test_started_queue_recovers_at_900_seconds_unchanged(self):
        current = queue(item_state="DOWNLOADING", progress=0.5)
        state, action = watchdog.check({}, current, now=5_000)
        self.assertEqual("wait", action)

        state, action = watchdog.check(state, current, now=5_899)
        self.assertEqual("wait", action)
        state, action = watchdog.check(state, current, now=5_900)
        self.assertEqual("recover", action)

    def test_arm_is_bound_to_the_stopped_queue_signature(self):
        original = queue(state="STOPPED", chapter_id=11)
        state, action = watchdog.check({}, original, now=2_000, arm=True)
        self.assertEqual("wait", action)

        changed = queue(state="STOPPED", chapter_id=12)
        state, action = watchdog.check(state, changed, now=2_000 + 900)
        self.assertEqual("wait", action)

    def test_explicitly_armed_stopped_queue_can_recover_after_900_seconds(self):
        current = queue(state="STOPPED", item_state="QUEUED")
        state, action = watchdog.check({}, current, now=3_000, arm=True)
        self.assertEqual("wait", action)

        state, action = watchdog.check(state, current, now=3_899)
        self.assertEqual("wait", action)
        state, action = watchdog.check(state, current, now=3_900)
        self.assertEqual("recover", action)


if __name__ == "__main__":
    unittest.main()
