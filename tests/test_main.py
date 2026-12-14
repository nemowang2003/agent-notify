import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import agent_notify


class AgentNotifyTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.state_dir = self.root / "state"
        self.log_dir = self.root / "log"
        self.config_dir = self.root / "config"
        self.default_url_file = self.config_dir / "serverchan"
        self.xyz_url_file = self.config_dir / "xyz-serverchan"
        self.xyz_wecom_file = self.config_dir / "xyz-wecom"
        self.outbox_dir = self.state_dir / "serverchan-outbox"
        self.config_dir.mkdir(parents=True)
        self.default_url_file.write_text("https://example.invalid/me\n", encoding="utf-8")
        self.xyz_url_file.write_text("https://example.invalid/xyz\n", encoding="utf-8")
        self.xyz_wecom_file.write_text("xyz-user-01\n", encoding="utf-8")
        self.patches = [
            mock.patch.object(agent_notify, "state_dir", str(self.state_dir)),
            mock.patch.object(agent_notify, "log_dir", str(self.log_dir)),
            mock.patch.object(agent_notify, "config_dir", str(self.config_dir)),
            mock.patch.object(agent_notify, "default_url_file", str(self.default_url_file)),
            mock.patch.object(agent_notify, "serverchan_outbox", str(self.outbox_dir)),
            mock.patch.object(agent_notify, "SERVERCHAN_RETRY_DELAYS", ()),
            mock.patch("socket.gethostname", return_value="dt-w01.local"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tempdir.cleanup()

    def run_notify(self, args, payload):
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            mock.patch.object(agent_notify, "dispatch_notifications") as dispatch,
        ):
            rc = agent_notify.main(["agent-notify", "notify", *args])
        return rc, dispatch

    def read_queued(self):
        if not self.outbox_dir.exists():
            return []
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(self.outbox_dir.glob("*.json"))
        ]

    def test_codex_notify_uses_default_url_file(self):
        rc, dispatch = self.run_notify(
            ["codex"],
            {"session_id": "t1", "turn_id": "turn1", "last_assistant_message": "Done!"},
        )
        self.assertEqual(rc, 0)
        dispatch.assert_called_once_with(cc_connect_job=None)
        items = self.read_queued()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "codex@dt-w01")
        self.assertEqual(items[0]["content"], "Done!")
        self.assertEqual(items[0]["url_file"], str(self.default_url_file))

    def test_explicit_url_file_and_cc_connect_job(self):
        rc, dispatch = self.run_notify(
            [
                "chatgpt-desktop",
                "--url-file",
                str(self.xyz_url_file),
                "--cc-connect-project",
                "xyz-desktop",
                "--wecom-userid-file",
                str(self.xyz_wecom_file),
                "--cc-connect-bin",
                "/bin/cc-connect",
            ],
            {"session_id": "t2", "turn_id": "turn2", "last_assistant_message": "Hi"},
        )
        self.assertEqual(rc, 0)
        items = self.read_queued()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url_file"], str(self.xyz_url_file))
        job = dispatch.call_args.kwargs["cc_connect_job"]
        self.assertEqual(job["project"], "xyz-desktop")
        self.assertEqual(job["userid_file"], str(self.xyz_wecom_file))
        self.assertEqual(job["title"], "chatgpt-desktop@dt-w01")

    def test_send_cc_connect_invokes_cli_with_reconstructed_session(self):
        completed = mock.MagicMock(returncode=0, stdout="ok", stderr="")
        with mock.patch("subprocess.run", return_value=completed) as run:
            rc = agent_notify.send_cc_connect(
                "xyz-desktop",
                str(self.xyz_wecom_file),
                "chatgpt-desktop@dt-w01",
                "All done",
                data_dir="/tmp/cc-data",
                binary="/bin/cc-connect",
                cwd="/home/nemo/nix-config",
                session_id="sess-123",
            )
        self.assertEqual(rc, 0)
        args = run.call_args.args[0]
        self.assertEqual(
            args,
            [
                "/bin/cc-connect",
                "send",
                "--data-dir",
                "/tmp/cc-data",
                "-p",
                "xyz-desktop",
                "-s",
                "wecom:xyz-user-01:xyz-user-01",
                "--stdin",
            ],
        )
        self.assertEqual(
            run.call_args.kwargs["input"],
            "**chatgpt-desktop@dt-w01**\n目录：`/home/nemo/nix-config`\n续接：`/switch sess-123`\n\nAll done",
        )

    def test_skips_cc_connect_when_inside_cc_connect_session(self):
        with mock.patch.dict("os.environ", {"CC_PROJECT": "codex-openai"}):
            rc, dispatch = self.run_notify(
                [
                    "codex",
                    "--cc-connect-project",
                    "codex-openai",
                    "--wecom-userid-file",
                    str(self.xyz_wecom_file),
                    "--switch-hint",
                ],
                {"session_id": "t1", "turn_id": "turn1", "last_assistant_message": "Hi"},
            )
        self.assertEqual(rc, 0)
        dispatch.assert_called_once_with(cc_connect_job=None)

    def test_normalize_windows_drive_path(self):
        self.assertEqual(
            agent_notify.normalize_path(r"C:\Users\nemo\.gemini\transcript.jsonl"),
            "/mnt/c/Users/nemo/.gemini/transcript.jsonl",
        )
        self.assertEqual(agent_notify.normalize_path("/tmp/foo.jsonl"), "/tmp/foo.jsonl")

    def test_stop_hook_active_skips(self):
        rc, dispatch = self.run_notify(
            ["codex"],
            {"stop_hook_active": True, "last_assistant_message": "Repeat"},
        )
        self.assertEqual(rc, 0)
        dispatch.assert_not_called()
        self.assertEqual(self.read_queued(), [])

    def test_claude_require_transcript_and_dedup(self):
        rc, dispatch = self.run_notify(["claude", "--agent", "claude", "--require-transcript"], {})
        self.assertEqual(rc, 0)
        dispatch.assert_not_called()

        transcript = self.root / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "assistant", "uuid": "u-123"}) + "\n",
            encoding="utf-8",
        )
        rc, _ = self.run_notify(
            ["claude", "--agent", "claude", "--require-transcript"],
            {
                "session_id": "s1",
                "transcript_path": str(transcript),
                "last_assistant_message": "Finished",
            },
        )
        self.assertEqual(rc, 0)
        items = self.read_queued()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["thread"], "claude:s1")
        self.assertEqual(items[0]["turn"], "u-123")

    def test_agy_extracts_final_planner_response(self):
        transcript = self.root / "agy.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_INPUT", "content": "hi"}),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "source": "MODEL",
                            "status": "DONE",
                            "content": "All set",
                            "created_at": "2026-12-12T00:00:00Z",
                            "step_index": 3,
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        rc, _ = self.run_notify(
            ["AGY", "--agent", "agy"],
            {
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
                "conversationId": "c1",
                "transcriptPath": str(transcript),
            },
        )
        self.assertEqual(rc, 0)
        items = self.read_queued()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["content"], "All set")
        self.assertEqual(items[0]["thread"], "agy:c1")

    def test_drain_delivers_and_clears_outbox(self):
        self.run_notify(
            ["codex", "--url-file", str(self.xyz_url_file)],
            {"session_id": "t1", "turn_id": "turn1", "last_assistant_message": "Deliver me"},
        )
        response = mock.MagicMock()
        response.status_code = 200
        response.json.return_value = {"code": 0}
        with mock.patch.object(httpx, "post", return_value=response) as post:
            rc = agent_notify.main(["agent-notify", "drain"])
        self.assertEqual(rc, 0)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], "https://example.invalid/xyz")
        self.assertEqual(self.read_queued(), [])

    def test_drain_retains_item_on_failure(self):
        self.run_notify(
            ["codex"],
            {"session_id": "t1", "turn_id": "turn1", "last_assistant_message": "Retry me"},
        )
        with mock.patch.object(httpx, "post", side_effect=httpx.ConnectError("offline")):
            agent_notify.drain_serverchan()
        items = self.read_queued()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
