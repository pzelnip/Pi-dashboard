"""Tests for countdown CRUD operations via config.local.json."""

import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests import helpers  # ensures repo root is on sys.path

import config
import server


class _GuardedBody:
    """rfile stand-in that fails the test if read with an unsafe size."""

    def __init__(self, test, body=b""):
        self._test = test
        self._body = body

    def read(self, size=-1):
        if size is None or size < 0 or size > server.MAX_BODY_BYTES:
            self._test.fail(f"rfile.read called with unsafe size {size!r}")
        return self._body[:size]


def _fake_handler(test, headers, body=b""):
    """A DashboardHandler with no socket: replies are captured in .replies."""
    handler = server.DashboardHandler.__new__(server.DashboardHandler)
    handler.headers = headers
    handler.rfile = _GuardedBody(test, body)
    handler.replies = []
    handler._send_json = handler.replies.append
    handler._send_error_json = lambda msg: handler.replies.append({"error": msg})
    return handler


class RequestBodyTests(unittest.TestCase):
    def _post(self, headers, body=b""):
        handler = _fake_handler(self, headers, body)
        handler._handle_add_countdown()
        [reply] = handler.replies
        return reply

    def test_negative_content_length_is_rejected_without_reading(self):
        self.assertEqual(self._post({"Content-Length": "-1"}),
                         {"error": "invalid Content-Length"})

    def test_non_integer_content_length_is_rejected(self):
        self.assertEqual(self._post({"Content-Length": "abc"}),
                         {"error": "invalid Content-Length"})

    def test_oversized_content_length_is_rejected_without_reading(self):
        self.assertEqual(self._post({"Content-Length": "999999"}),
                         {"error": "request body too large"})

    def test_empty_body_must_be_a_json_object(self):
        self.assertEqual(self._post({"Content-Length": "0"}),
                         {"error": "request body must be a JSON object"})

    def test_invalid_json_is_reported(self):
        self.assertEqual(self._post({"Content-Length": "5"}, b"{nope"),
                         {"error": "invalid JSON body"})

    def test_valid_body_still_adds_a_countdown(self):
        body = json.dumps({"date": "2027-01-01", "title": "NY"}).encode()
        saved = []

        def fake_update(change):
            saved.append(change([]))
            return saved[-1]

        with patch.object(server, "update_countdowns", side_effect=fake_update):
            reply = self._post({"Content-Length": str(len(body))}, body)

        self.assertEqual(reply, {"ok": True,
                                 "countdowns": [{"date": "2027-01-01", "title": "NY"}]})


class LoadLocalConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_returns_empty_dict_when_no_file(self):
        with patch.object(config, "LOCAL_CONFIG_PATH", self._local_path):
            result = config.load_local_config()
        self.assertEqual(result, {})

    def test_reads_existing_file(self):
        with open(self._local_path, "w") as f:
            json.dump({"countdowns": [{"date": "2026-12-25", "title": "Xmas"}]}, f)
        with patch.object(config, "LOCAL_CONFIG_PATH", self._local_path):
            result = config.load_local_config()
        self.assertEqual(result["countdowns"], [{"date": "2026-12-25", "title": "Xmas"}])


class SaveLocalConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_creates_file_when_absent(self):
        with patch.object(config, "LOCAL_CONFIG_PATH", self._local_path):
            config.save_local_config({"countdowns": [{"date": "2026-01-01", "title": "NY"}]})
        with open(self._local_path) as f:
            data = json.load(f)
        self.assertEqual(data["countdowns"], [{"date": "2026-01-01", "title": "NY"}])

    def test_overwrites_existing_file(self):
        with open(self._local_path, "w") as f:
            json.dump({"old": True}, f)
        with patch.object(config, "LOCAL_CONFIG_PATH", self._local_path):
            config.save_local_config({"countdowns": []})
        with open(self._local_path) as f:
            data = json.load(f)
        self.assertEqual(data, {"countdowns": []})

    def test_atomic_write_does_not_leave_tmp(self):
        with patch.object(config, "LOCAL_CONFIG_PATH", self._local_path):
            config.save_local_config({"x": 1})
        # .tmp file should not exist after write completes
        self.assertFalse(os.path.exists(self._local_path + ".tmp"))


class UpdateCountdownsTests(unittest.TestCase):
    BASE = [{"date": "2026-12-25", "title": "Xmas"}]

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        cfg_path = os.path.join(self._tmpdir.name, "config.json")
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")
        with open(cfg_path, "w") as f:
            json.dump({"countdowns": self.BASE, "other": 1}, f)
        with open(self._local_path, "w") as f:
            json.dump({"keep": True}, f)
        patch.object(config, "CONFIG_PATH", cfg_path).start()
        patch.object(config, "LOCAL_CONFIG_PATH", self._local_path).start()
        self.addCleanup(patch.stopall)

    def _local(self):
        with open(self._local_path) as f:
            return json.load(f)

    def test_change_starts_from_effective_list_and_is_saved_locally(self):
        new = {"date": "2027-01-01", "title": "NY"}

        result = config.update_countdowns(lambda cds: cds + [new])

        self.assertEqual(result, self.BASE + [new])
        self.assertEqual(self._local(), {"keep": True, "countdowns": self.BASE + [new]})

    def test_value_error_aborts_without_writing(self):
        def reject(cds):
            raise ValueError("countdown not found")

        with self.assertRaisesRegex(ValueError, "not found"):
            config.update_countdowns(reject)
        self.assertEqual(self._local(), {"keep": True})

    def test_concurrent_updates_keep_both_changes(self):
        # Each change waits until the other has had a chance to start; without
        # the lock spanning read-modify-write, one append would be lost.
        started = threading.Barrier(2, timeout=0.05)

        def append(title):
            def change(cds):
                try:
                    started.wait()
                except threading.BrokenBarrierError:
                    pass  # serialized: the other update is waiting on the lock
                return cds + [{"date": "2027-01-01", "title": title}]
            return change

        threads = [threading.Thread(target=config.update_countdowns, args=(append(t),))
                   for t in ("A", "B")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)

        titles = sorted(c["title"] for c in self._local()["countdowns"])
        self.assertEqual(titles, ["A", "B", "Xmas"])


class EditCollisionTests(unittest.TestCase):
    A = {"date": "2026-12-25", "title": "Xmas"}
    B = {"date": "2027-01-01", "title": "NY"}

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        cfg_path = os.path.join(self._tmpdir.name, "config.json")
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")
        with open(cfg_path, "w") as f:
            json.dump({"countdowns": []}, f)
        with open(self._local_path, "w") as f:
            json.dump({"countdowns": [self.A, self.B]}, f)
        patch.object(config, "CONFIG_PATH", cfg_path).start()
        patch.object(config, "LOCAL_CONFIG_PATH", self._local_path).start()
        self.addCleanup(patch.stopall)

    def _put(self, payload):
        body = json.dumps(payload).encode()
        handler = _fake_handler(self, {"Content-Length": str(len(body))}, body)
        handler._handle_edit_countdown()
        [reply] = handler.replies
        return reply

    def _stored(self):
        with open(self._local_path) as f:
            return json.load(f)["countdowns"]

    def test_edit_onto_another_entry_is_rejected(self):
        reply = self._put({"oldDate": self.A["date"], "oldTitle": self.A["title"],
                           "newDate": self.B["date"], "newTitle": self.B["title"]})

        self.assertEqual(reply, {"error": "countdown already exists"})
        self.assertEqual(self._stored(), [self.A, self.B])

    def test_edit_to_own_identity_with_new_icon_succeeds(self):
        reply = self._put({"oldDate": self.A["date"], "oldTitle": self.A["title"],
                           "newDate": self.A["date"], "newTitle": self.A["title"],
                           "newIcon": "🎄"})

        self.assertTrue(reply["ok"])
        self.assertEqual(self._stored(), [dict(self.A, icon="🎄"), self.B])

    def test_edit_validation_reports_new_date_field(self):
        reply = self._put({"oldDate": self.A["date"], "oldTitle": self.A["title"],
                           "newDate": "soon", "newTitle": "x"})

        self.assertEqual(reply,
                         {"error": "newDate must be in YYYY-MM-DD or MM-DD (annual) format"})


class MalformedLocalConfigWriteTests(unittest.TestCase):
    BROKEN = b'{"countdowns": [{"date": "2026-12-25", "title": "Xmas"}],'

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        cfg_path = os.path.join(self._tmpdir.name, "config.json")
        self._local_path = os.path.join(self._tmpdir.name, "config.local.json")
        with open(cfg_path, "w") as f:
            json.dump({"countdowns": [{"date": "2026-12-25", "title": "Xmas"}]}, f)
        with open(self._local_path, "wb") as f:
            f.write(self.BROKEN)
        patch.object(config, "CONFIG_PATH", cfg_path).start()
        patch.object(config, "LOCAL_CONFIG_PATH", self._local_path).start()
        self.addCleanup(patch.stopall)

    def _call(self, method, payload):
        body = json.dumps(payload).encode()
        handler = _fake_handler(self, {"Content-Length": str(len(body))}, body)
        getattr(handler, method)()
        [reply] = handler.replies
        return reply

    def test_every_write_is_refused_and_file_untouched(self):
        xmas = {"date": "2026-12-25", "title": "Xmas"}
        calls = [
            ("_handle_add_countdown", {"date": "2027-01-01", "title": "NY"}),
            ("_handle_edit_countdown", {"oldDate": xmas["date"], "oldTitle": xmas["title"],
                                        "newDate": "2026-12-24", "newTitle": "Eve"}),
            ("_handle_delete_countdown", xmas),
        ]
        for method, payload in calls:
            with self.subTest(method=method):
                reply = self._call(method, payload)

                self.assertIn("malformed", reply.get("error", ""))
                with open(self._local_path, "rb") as f:
                    self.assertEqual(f.read(), self.BROKEN)

    def test_non_object_local_config_is_refused(self):
        with open(self._local_path, "w") as f:
            f.write("[]")

        with self.assertRaisesRegex(ValueError, "malformed"):
            config.update_countdowns(lambda cds: cds)


if __name__ == "__main__":
    unittest.main()
