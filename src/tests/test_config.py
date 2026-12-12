"""Tests for load_config deep-merge behavior and _merge_dicts."""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tests import helpers  # ensures repo root is on sys.path

import config


class MergeDictsTests(unittest.TestCase):
    def test_overlay_replaces_scalars(self):
        result = config._merge_dicts({"a": 1, "b": 2}, {"b": 3})

        self.assertEqual(result, {"a": 1, "b": 3})

    def test_overlay_replaces_lists(self):
        # Lists are replaced wholesale, not merged.
        result = config._merge_dicts({"items": [1, 2, 3]}, {"items": [9]})

        self.assertEqual(result, {"items": [9]})

    def test_nested_dicts_merge_recursively(self):
        base = {"weather": {"label": "Victoria", "latitude": 48.4}}
        overlay = {"weather": {"latitude": 50.0}}

        result = config._merge_dicts(base, overlay)

        self.assertEqual(result, {"weather": {"label": "Victoria", "latitude": 50.0}})

    def test_overlay_dict_replaces_non_dict(self):
        # If base[key] is not a dict, overlay's dict wins outright.
        result = config._merge_dicts({"weather": "old"}, {"weather": {"label": "x"}})

        self.assertEqual(result, {"weather": {"label": "x"}})

    def test_does_not_mutate_inputs(self):
        base = {"a": {"b": 1}}
        overlay = {"a": {"b": 2}}

        config._merge_dicts(base, overlay)

        self.assertEqual(base, {"a": {"b": 1}})
        self.assertEqual(overlay, {"a": {"b": 2}})


class LoadConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cfg_path = os.path.join(self._tmpdir.name, "config.json")
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")

    def tearDown(self):
        self._tmpdir.cleanup()

    def _write(self, path: str, payload: dict) -> None:
        with open(path, "w") as f:
            json.dump(payload, f)

    def test_loads_base_config_when_no_local(self):
        self._write(self._cfg_path, {"weather": {"label": "Victoria"}})

        with patch.object(config, "CONFIG_PATH", self._cfg_path), patch.object(
            config, "LOCAL_CONFIG_PATH", self._local_path
        ):
            cfg = config.load_config()

        # load_config runs the result through validate_config, which fills in
        # defaults for keys the user omitted. The user's weather block is
        # preserved verbatim.
        self.assertEqual(cfg["weather"], {"label": "Victoria"})

    def test_local_config_deep_merges_over_base(self):
        self._write(
            self._cfg_path,
            {
                "weather": {"label": "Victoria", "latitude": 48.4, "longitude": -123.3},
                "rss": [{"name": "A", "url": "https://a"}],
            },
        )
        self._write(
            self._local_path,
            {
                "weather": {"latitude": 49.0},  # only override one field
                "calendar": {"urls": ["https://cal"]},  # adds new key
            },
        )

        with patch.object(config, "CONFIG_PATH", self._cfg_path), patch.object(
            config, "LOCAL_CONFIG_PATH", self._local_path
        ):
            cfg = config.load_config()

        # Latitude overridden, label preserved from base.
        self.assertEqual(cfg["weather"]["latitude"], 49.0)
        self.assertEqual(cfg["weather"]["label"], "Victoria")
        self.assertEqual(cfg["weather"]["longitude"], -123.3)
        # New top-level key added.
        self.assertEqual(cfg["calendar"], {"urls": ["https://cal"]})
        # rss list untouched.
        self.assertEqual(cfg["rss"], [{"name": "A", "url": "https://a"}])

    def test_local_list_replaces_base_list(self):
        # Use valid rss entries (with url) so validate_config doesn't drop them;
        # the point of this test is the merge behaviour, not validation.
        self._write(
            self._cfg_path,
            {"rss": [{"name": "A", "url": "https://a"}, {"name": "B", "url": "https://b"}]},
        )
        self._write(self._local_path, {"rss": [{"name": "Z", "url": "https://z"}]})

        with patch.object(config, "CONFIG_PATH", self._cfg_path), patch.object(
            config, "LOCAL_CONFIG_PATH", self._local_path
        ):
            cfg = config.load_config()

        self.assertEqual(cfg["rss"], [{"name": "Z", "url": "https://z"}])


class MalformedLocalConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._cfg_path = os.path.join(self._tmpdir.name, "config.json")
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")
        with open(self._cfg_path, "w") as f:
            json.dump({"weather": {"label": "Base"}}, f)
        patch.object(config, "CONFIG_PATH", self._cfg_path).start()
        patch.object(config, "LOCAL_CONFIG_PATH", self._local_path).start()
        patch.object(config, "LOCAL_CONFIG_ERROR", None).start()
        patch.object(config, "_last_logged_error", None).start()
        self.stderr = patch("sys.stderr", new_callable=io.StringIO).start()
        self.addCleanup(patch.stopall)

    def _write_local(self, text):
        with open(self._local_path, "w") as f:
            f.write(text)

    def test_malformed_overlay_falls_back_to_base_and_records_error(self):
        self._write_local('{"weather": {"label": "Local"},}')

        cfg = config.load_config()

        self.assertEqual(cfg, {"weather": {"label": "Base"}})
        self.assertIsNotNone(config.LOCAL_CONFIG_ERROR)

    def test_fixing_overlay_clears_error_and_logs_recovery(self):
        self._write_local("{")
        config.load_config()
        self._write_local('{"weather": {"label": "Local"}}')

        cfg = config.load_config()

        self.assertEqual(cfg["weather"]["label"], "Local")
        self.assertIsNone(config.LOCAL_CONFIG_ERROR)
        self.assertIn("OK again", self.stderr.getvalue())

    def test_non_object_overlay_is_ignored(self):
        self._write_local("[1, 2]")

        cfg = config.load_config()

        self.assertEqual(cfg, {"weather": {"label": "Base"}})
        self.assertIn("not an object", config.LOCAL_CONFIG_ERROR)

    def test_same_error_is_logged_once(self):
        self._write_local("{")

        config.load_config()
        config.load_config()

        self.assertEqual(self.stderr.getvalue().count("ignoring malformed"), 1)

    def test_healthy_overlay_logs_nothing(self):
        self._write_local("{}")

        config.load_config()

        self.assertEqual(self.stderr.getvalue(), "")

    def test_malformed_base_config_still_raises(self):
        with open(self._cfg_path, "w") as f:
            f.write("{")

        with self.assertRaises(json.JSONDecodeError):
            config.load_config()


if __name__ == "__main__":
    unittest.main()
