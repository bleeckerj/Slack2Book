from collections import Counter
from contextlib import ExitStack
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, call, patch

import requests
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

import slack_exporter
from slack_export_storage import lock_export_root


CHANNEL = {"id": "C_TEST", "name": "example", "is_member": True}
EARLY_TS = "1740000000.000001"
MIDDLE_TS = "1740000000.000002"
LATE_TS = "1740000000.000003"


def message(timestamp, *attachments):
    data = {"type": "message", "text": "Fixture message", "ts": timestamp, "user": "U_TEST"}
    if attachments:
        data["files"] = list(attachments)
    return data


def slack_response(data, *, status_code=200, headers=None):
    return SlackResponse(
        client=None, http_verb="GET", api_url="https://slack.example.test/mock",
        req_args={}, data=data, headers=headers or {}, status_code=status_code,
    )


def history(*messages, cursor="", has_more=False):
    return slack_response({
        "ok": True,
        "messages": list(messages),
        "response_metadata": {"next_cursor": cursor},
        "has_more": has_more,
    })


def history_error():
    return SlackApiError(
        "Mocked Slack page failure",
        slack_response({"ok": False, "error": "internal_error"}, status_code=500),
    )


def attachment(file_id="F_TEST"):
    return {
        "id": file_id,
        "created": 1740000000,
        "name": "example.txt",
        "url_private": "https://files.example.test/" + file_id,
    }


def http_response(status, content=b"fixture attachment"):
    response = MagicMock(spec=requests.Response)
    response.__enter__.return_value = response
    response.status_code = status
    response.iter_content.return_value = [content]
    return response


class SlackExporterTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        temporary = contexts.enter_context(TemporaryDirectory())
        self.root = Path(temporary).resolve() / "export"
        self.channel_dir = self.root / CHANNEL["name"]
        self.messages = self.channel_dir / "messages.json"
        self.checkpoints = self.root / "exported_channels.json"

        self.slack = Mock(spec=WebClient)
        for method in ("conversations_list", "conversations_history", "users_list"):
            getattr(self.slack, method).__name__ = method
        self.slack.conversations_list.return_value = slack_response({"ok": True, "channels": [CHANNEL]})
        self.slack.conversations_history.return_value = history()
        self.slack.users_list.return_value = slack_response({
            "ok": True,
            "members": [{"id": "U_TEST", "profile": {"image_512": "https://images.example.test/avatar.jpg"}}],
        })
        contexts.enter_context(patch("slack_exporter.WebClient", return_value=self.slack))
        contexts.enter_context(patch("slack_exporter.load_dotenv"))
        contexts.enter_context(patch.dict("os.environ", {"SLACK_BOT_TOKEN": "fixture-token"}))
        self.sleep = contexts.enter_context(patch("slack_exporter.time.sleep"))
        self.http = contexts.enter_context(patch("requests.get", side_effect=AssertionError("Unexpected HTTP request")))

    def run_export(self, *options, include_users=False):
        arguments = ["--root-dir", str(self.root), *options]
        if not include_users:
            arguments.append("--skip-users")
        with self.assertLogs(level="INFO") as logs:
            result = slack_exporter.main(arguments)
        self.logs = "\n".join(logs.output)
        return result

    def set_history(self, *pages):
        self.slack.conversations_history.reset_mock()
        self.slack.conversations_history.side_effect = pages

    def timestamps(self):
        return [entry["ts"] for entry in json.loads(self.messages.read_text())]

    def assert_checkpoint(self, timestamp):
        checkpoints = json.loads(self.checkpoints.read_text())
        self.assertEqual(checkpoints[CHANNEL["id"]], {"backfilled": True, "latest_ts": timestamp})

    def test_full_export_keeps_text_only_messages(self):
        self.set_history(history(message(LATE_TS, attachment()), message(EARLY_TS)))
        self.http.side_effect = [http_response(200)]

        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assert_checkpoint(LATE_TS)
        self.http.assert_called_once()

    def test_failed_backfill_page_leaves_channel_incomplete(self):
        first_page = history(message(LATE_TS), cursor="next")
        self.set_history(first_page, history_error())

        self.assertEqual(self.run_export(), 1)

        self.assertFalse(self.checkpoints.exists())
        self.assertEqual(self.timestamps(), [LATE_TS])
        self.assertIn("internal_error", self.logs)

        self.set_history(first_page, history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assert_checkpoint(LATE_TS)
        self.assertEqual(self.slack.conversations_history.call_args_list, [
            call(channel=CHANNEL["id"], limit=999, cursor=None),
            call(channel=CHANNEL["id"], limit=999, cursor="next"),
        ])

    def test_failed_incremental_page_keeps_the_previous_lower_bound(self):
        self.set_history(history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)
        previous_messages = self.messages.read_bytes()
        previous_checkpoint = self.checkpoints.read_bytes()
        first_page = history(message(LATE_TS), cursor="next")
        self.set_history(first_page, history_error())

        self.assertEqual(self.run_export(), 1)

        self.assertEqual(self.messages.read_bytes(), previous_messages)
        self.assertEqual(self.checkpoints.read_bytes(), previous_checkpoint)
        self.set_history(first_page, history(message(MIDDLE_TS)))
        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS, MIDDLE_TS, LATE_TS])
        self.assert_checkpoint(LATE_TS)
        self.assertEqual(
            [request.kwargs["oldest"] for request in self.slack.conversations_history.call_args_list],
            [EARLY_TS, EARLY_TS],
        )

    def test_empty_page_with_a_cursor_does_not_end_backfill(self):
        self.set_history(history(cursor="next"), history(message(EARLY_TS)))

        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS])
        self.assert_checkpoint(EARLY_TS)

    def test_history_continues_by_timestamp_when_slack_returns_no_cursor(self):
        self.set_history(history(message(LATE_TS), has_more=True), history(message(EARLY_TS)))

        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assertEqual(self.slack.conversations_history.call_args.kwargs["latest"], LATE_TS)

    def test_rate_limit_retries_the_same_history_page(self):
        limited = SlackApiError(
            "Mocked Slack rate limit",
            slack_response({"ok": False, "error": "ratelimited"}, status_code=429, headers={"retry-after": "7"}),
        )
        self.set_history(history(message(LATE_TS), cursor="next"), limited, history(message(EARLY_TS)))

        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assertEqual(
            [request.kwargs["cursor"] for request in self.slack.conversations_history.call_args_list],
            [None, "next", "next"],
        )
        self.assertIn(call(7), self.sleep.call_args_list)

    def test_empty_allowlist_selects_zero_channels(self):
        self.root.mkdir()
        (self.root / "export_config.json").write_text('{"channel_ids": []}')

        self.assertEqual(self.run_export(), 0)

        self.slack.conversations_history.assert_not_called()
        self.assertFalse(self.checkpoints.exists())
        self.assertFalse(self.channel_dir.exists())

    def test_nonempty_allowlist_requires_membership_and_a_matching_id(self):
        self.root.mkdir()
        config = self.root / "selected.json"
        config.write_text('{"channel_ids": ["C_TEST", "C_NOT_MEMBER"]}')
        self.slack.conversations_list.return_value = slack_response({"ok": True, "channels": [
            CHANNEL,
            {"id": "C_OTHER", "name": "other", "is_member": True},
            {"id": "C_NOT_MEMBER", "name": "private", "is_member": False},
        ]})
        self.set_history(history(message(EARLY_TS)))

        self.assertEqual(self.run_export("--export-config", str(config)), 0)

        self.assertEqual(self.slack.conversations_history.call_args.kwargs["channel"], CHANNEL["id"])
        self.assertEqual(self.timestamps(), [EARLY_TS])
        self.assertFalse((self.root / "other").exists())
        self.assertFalse((self.root / "private").exists())

    def test_missing_explicit_config_fails_before_contacting_slack(self):
        missing = self.root / "missing.json"

        self.assertEqual(self.run_export("--export-config", str(missing), include_users=True), 1)

        self.slack.conversations_list.assert_not_called()
        self.slack.users_list.assert_not_called()
        self.assertFalse(self.root.exists())
        self.assertIn("missing.json", self.logs)

    def test_invalid_config_fails_closed(self):
        self.root.mkdir()
        config = self.root / "export_config.json"
        for content in ("null", "{}", '{"channel_ids": "C_TEST"}'):
            with self.subTest(content=content):
                config.write_text(content)

                self.assertEqual(self.run_export(include_users=True), 1)

        self.slack.conversations_list.assert_not_called()
        self.slack.users_list.assert_not_called()
        self.assertFalse(self.channel_dir.exists())

    def test_dry_run_writes_nothing_and_leaves_next_export_eligible(self):
        fixture_history = history(message(EARLY_TS, attachment()))
        self.set_history(fixture_history)

        self.assertEqual(self.run_export("--dry-run", include_users=True), 0)

        self.assertFalse(self.root.exists())
        self.http.assert_not_called()
        self.slack.users_list.assert_called_once()
        self.set_history(fixture_history)
        self.http.side_effect = [http_response(200)]
        self.assertEqual(self.run_export(), 0)

        self.assertEqual(self.timestamps(), [EARLY_TS])
        self.assert_checkpoint(EARLY_TS)
        self.slack.conversations_history.assert_called_once()

    def test_checkpoint_without_an_archive_retries_full_history(self):
        self.root.mkdir()
        self.checkpoints.write_text(json.dumps({
            CHANNEL["id"]: {"backfilled": True, "latest_ts": LATE_TS}
        }))
        first_page = history(message(LATE_TS), cursor="next")
        self.set_history(first_page, history_error())

        self.assertEqual(self.run_export(), 1)

        self.assertFalse(self.messages.exists())
        self.set_history(first_page, history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)
        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assertNotIn("oldest", self.slack.conversations_history.call_args_list[0].kwargs)

    def test_dry_run_preserves_existing_export(self):
        self.set_history(history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.set_history(history(message(LATE_TS, attachment())))

        self.assertEqual(self.run_export("--dry-run", include_users=True), 0)

        after = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        self.http.assert_not_called()

    def test_failed_attachment_is_retried_without_new_messages(self):
        self.set_history(history(message(EARLY_TS, attachment())))
        self.http.side_effect = [
            http_response(503), requests.ConnectionError("mocked stream error"), http_response(200)
        ]

        self.assertEqual(self.run_export(), 1)
        self.assertIn("0 files downloaded, 1 attachments pending", self.logs)
        self.assert_checkpoint(EARLY_TS)
        saved_file = self.channel_dir / "files" / "example.txt"
        self.assertFalse(saved_file.exists())
        index = self.channel_dir / "downloaded_files.json"
        self.assertFalse(index.exists())

        for expected_result in (1, 0, 0):
            self.set_history(history())
            self.assertEqual(self.run_export(), expected_result)
            self.assertEqual(self.slack.conversations_history.call_args.kwargs["oldest"], EARLY_TS)

        self.assertEqual(self.http.call_count, 3)
        self.assertEqual(saved_file.read_bytes(), b"fixture attachment")
        self.assertEqual([item["filepath"] for item in json.loads(index.read_text())], [
            "example/files/example.txt"
        ])

    def test_distinct_attachment_ids_each_get_a_file(self):
        self.set_history(history(message(EARLY_TS, attachment(), attachment("F_SECOND"), attachment())))
        self.http.side_effect = [http_response(200, b"first"), http_response(200, b"second")]

        self.assertEqual(self.run_export(), 0)

        files = [path for path in (self.channel_dir / "files").rglob("example.txt") if path.is_file()]
        self.assertEqual(Counter(path.read_bytes() for path in files), Counter([b"first", b"second"]))
        self.assertEqual(self.http.call_count, 2)

    def test_messages_only_defers_attachments_until_a_normal_run(self):
        self.set_history(history(message(EARLY_TS)))
        self.assertEqual(self.run_export("--messages-only"), 0)
        self.set_history(history(message(LATE_TS, attachment())))
        self.assertEqual(self.run_export("--messages-only"), 0)
        self.http.assert_not_called()

        self.set_history(history())
        self.http.side_effect = [http_response(200)]
        self.assertEqual(self.run_export(), 0)

        self.http.assert_called_once()
        self.assertEqual((self.channel_dir / "files" / "example.txt").read_bytes(), b"fixture attachment")

    def test_interrupted_attachment_publish_reuses_the_manifest_path(self):
        self.set_history(history(message(EARLY_TS, attachment())))
        self.http.side_effect = [http_response(200), http_response(200)]
        saved_file = self.channel_dir / "files" / "example.txt"
        replace = os.replace

        def interrupt_publish(source, destination):
            if destination == saved_file:
                raise OSError("mocked attachment rename failure")
            return replace(source, destination)

        with patch("slack_export_storage.os.replace", side_effect=interrupt_publish):
            self.assertEqual(self.run_export(), 1)

        self.assert_checkpoint(EARLY_TS)
        self.assertFalse(saved_file.exists())
        self.assertEqual(list(self.root.rglob(".slack-export-*")), [])
        self.set_history(history())
        self.assertEqual(self.run_export(), 0)
        self.assertEqual(saved_file.read_bytes(), b"fixture attachment")
        self.assertEqual(self.http.call_count, 2)

    def test_concurrent_writer_leaves_archive_untouched(self):
        self.set_history(history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)
        self.set_history(history(message(LATE_TS)))

        with lock_export_root(self.root):
            self.assertEqual(self.run_export(), 1)
            self.assertIn("Could not lock export directory", self.logs)

        self.slack.conversations_history.assert_not_called()
        self.assertEqual(self.timestamps(), [EARLY_TS])
        self.assert_checkpoint(EARLY_TS)
        self.assertEqual(self.run_export(), 0)
        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])

    def test_interrupted_message_save_preserves_archive_and_checkpoint(self):
        self.set_history(history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)
        previous_messages = self.messages.read_bytes()
        previous_checkpoint = self.checkpoints.read_bytes()
        self.set_history(history(message(LATE_TS)))

        def interrupt_write(data, handle, **kwargs):
            handle.write("[")
            raise OSError("mocked write failure")

        with patch("slack_export_storage.json.dump", side_effect=interrupt_write):
            self.assertEqual(self.run_export(), 1)

        self.assertEqual(self.messages.read_bytes(), previous_messages)
        self.assertEqual(self.checkpoints.read_bytes(), previous_checkpoint)
        self.assertEqual(list(self.root.rglob(".slack-export-*")), [])
        self.set_history(history(message(LATE_TS)))
        self.assertEqual(self.run_export(), 0)
        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assert_checkpoint(LATE_TS)

    def test_interrupted_checkpoint_save_preserves_previous_checkpoint(self):
        self.set_history(history(message(EARLY_TS)))
        self.assertEqual(self.run_export(), 0)
        previous_checkpoint = self.checkpoints.read_bytes()
        self.set_history(history(message(LATE_TS)))
        dump = json.dump

        def interrupt_checkpoint(data, handle, **kwargs):
            if isinstance(data, dict):
                handle.write("{")
                raise OSError("mocked checkpoint write failure")
            return dump(data, handle, **kwargs)

        with patch("slack_export_storage.json.dump", side_effect=interrupt_checkpoint):
            self.assertEqual(self.run_export(), 1)

        self.assertEqual(self.checkpoints.read_bytes(), previous_checkpoint)
        self.assertEqual(self.timestamps(), [EARLY_TS, LATE_TS])
        self.assertEqual(list(self.root.rglob(".slack-export-*")), [])
        self.set_history(history())
        self.assertEqual(self.run_export(), 0)
        self.assert_checkpoint(LATE_TS)


if __name__ == "__main__":
    unittest.main()
