"""验证外部 fnOS bridge 补丁；用法：python scripts/check_aria2bridge_patch.py /path/bridge.py。"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("fnos_bridge", sys.argv.pop(1))
assert spec is not None and spec.loader is not None
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

DIRECTORY = {"prop": [{"dir": 1, "uid": 1000}]}
MISSING = {"prop": [{"errno": 4100}]}


class BridgePatchTests(unittest.TestCase):
    def test_stalled_upload_is_complete(self) -> None:
        task = {"id": 3, "state": "stalledUP", "total_size": 123, "dl_total_size": 123}
        self.assertEqual(bridge.aria_state(task), "complete")
        self.assertEqual(bridge.to_aria_task(task)["status"], "complete")
        with patch.object(bridge, "dc_query_tasks", return_value=[task]):
            self.assertEqual(bridge.m_tellActive([]), [])
            self.assertEqual(len(bridge.m_tellStopped([])), 1)

    def test_other_states_unchanged(self) -> None:
        for state, expected in [
            ("downloading", "active"),
            ("paused", "paused"),
            ("waiting", "waiting"),
            ("error", "error"),
        ]:
            self.assertEqual(bridge.aria_state({"state": state}), expected)

    def test_existing_directory_does_not_create(self) -> None:
        with (
            patch.object(bridge, "trim_json", return_value=DIRECTORY),
            patch.object(bridge, "trim_call") as mkdir,
        ):
            bridge.dc_ensure_dir("/vol1/1000/download/软件")
            mkdir.assert_not_called()

    def test_missing_nested_directory_created_before_submission(self) -> None:
        with (
            patch.object(
                bridge, "trim_json", side_effect=[MISSING, DIRECTORY, {"ids": [7]}]
            ) as query,
            patch.object(bridge, "trim_call", return_value=(True, "Created", "")) as mkdir,
        ):
            self.assertEqual(
                bridge.dc_add_uri("https://example.org/test.txt", "/vol1/1000/download/a/b"), 7
            )
            self.assertEqual(
                mkdir.call_args.args[0][-3:], ["file", "mkdir", "/vol1/1000/download/a/b"]
            )
            self.assertEqual(
                query.call_args_list[0].args[0][-3:], ["file", "prop", "/vol1/1000/download/a/b"]
            )
            self.assertIn("appcgi.downloadcenter.task.addUris", query.call_args_list[-1].args[0])

    def test_concurrent_mkdir_is_safe(self) -> None:
        with (
            patch.object(bridge, "trim_json", side_effect=[MISSING, DIRECTORY]),
            patch.object(bridge, "trim_call", return_value=(False, "", "errno 4102")),
        ):
            bridge.dc_ensure_dir("/vol1/1000/download/race")

    def test_failed_directory_prevents_submission(self) -> None:
        with (
            patch.object(bridge, "trim_json", side_effect=[MISSING, MISSING]) as query,
            patch.object(bridge, "trim_call", return_value=(False, "", "permission denied")),
        ):
            with self.assertRaises(RuntimeError):
                bridge.dc_add_uri("https://example.org/test.txt", "/vol1/1000/download/fail")
            self.assertTrue(
                all(
                    "appcgi.downloadcenter.task.addUris" not in c.args[0]
                    for c in query.call_args_list
                )
            )

    def test_existing_file_or_permission_error_not_created(self) -> None:
        for prop in [{"dir": 0}, {"errno": 4101}, {}]:
            with (
                patch.object(bridge, "trim_json", return_value={"prop": [prop]}),
                patch.object(bridge, "trim_call") as mkdir,
            ):
                with self.assertRaises(RuntimeError):
                    bridge.dc_ensure_dir("/vol1/1000/download/file")
                mkdir.assert_not_called()

    def test_unsafe_paths_fail_before_native_call(self) -> None:
        for path in [
            "/etc/test",
            "/vol1/../etc",
            "/vol1/a/./b",
            "/vol1/a\\b",
            "/vol1/a\nb",
            "/vol1//a",
            None,
        ]:
            with patch.object(bridge, "trim_json") as query:
                with self.assertRaises(ValueError):
                    bridge.dc_ensure_dir(path)
                query.assert_not_called()

    def test_configured_token_required(self) -> None:
        with patch.object(bridge, "CFG", {"secret": "test-secret"}):
            for params in [[], [["https://example.org/test"]], ["token:wrong"]]:
                with self.assertRaises(bridge.RpcError):
                    bridge.check_token(params)
            self.assertEqual(bridge.check_token(["token:test-secret", "payload"]), ["payload"])
        with patch.object(bridge, "CFG", {}):
            self.assertEqual(bridge.check_token(["payload"]), ["payload"])


if __name__ == "__main__":
    unittest.main()
