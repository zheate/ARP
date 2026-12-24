"""No operator controls or runtime dependency on archived dark measurements."""
import tempfile
import unittest
from pathlib import Path

from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


class OnlinePowerRuntimeTests(unittest.TestCase):
    def test_old_readings_are_preserved_but_never_activated(self):
        with tempfile.TemporaryDirectory() as root:
            settings = JsonSettings(Path(root)/"settings.json")
            keys = ("runtime/powerNoiseV2", "runtime/powerBackgrounds")
            archived = {"demo": {"limits": {"spread": 1e5}, "samples": [[0, 42]]}}
            for key in keys:
                settings.set(key, archived)
            backend = HeadlessBackend(settings)
            try:
                for method in ("powerMeter.background.learn", "powerMeter.background.cancel"):
                    with self.assertRaises(KeyError):
                        backend.dispatch(method, {"confirmedDark": True})
                meter = backend.snapshot()["devices"]["powerMeter"]
                self.assertNotIn("powerBackground", meter)
                self.assertFalse(hasattr(backend.runtime, "power_stability"))
                for key in keys:
                    self.assertEqual(settings.get(key), archived)
            finally:
                backend.export_worker.graceful_stop(timeout_s=2)
