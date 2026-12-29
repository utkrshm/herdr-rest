import json
import signal
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_rest.config import Config
from herdr_rest.daemon import Daemon
from herdr_rest.state import Registry, request_sleep, take_sleep_requests, target_pane
from tests.test_plugin import Clock, FakeCli, agent


class WallClock:
    value = 1000.0

    def __call__(self):
        return self.value


def focused_setup(kind="claude", status="idle"):
    """One agent, focused, inside the focused workspace."""
    cli = FakeCli()
    cli.workspaces_now = [{"workspace_id": "w", "label": "Project", "focused": True}]
    cli.agents_now = [agent(status=status, focused=True, kind=kind)]
    cli.panes_now = [{"terminal_id": "t1", "pane_id": "w:p1", "workspace_id": "w", "focused": True, "label": "Auth"}]
    return cli


class TestManualSleep(unittest.TestCase):
    def make(self, cli, config=None):
        directory = Path(tempfile.mkdtemp())
        wall = WallClock()
        daemon = Daemon(
            cli,
            Registry(directory),
            config or Config(idle_seconds=900, focus_debounce_seconds=0, terminate_wait_seconds=0.01),
            directory / "mutations.lock",
            Clock(),
            wall_clock=wall,
        )
        return daemon, directory, wall

    def queue(self, directory, pane="w:p1", at=1000.0):
        path = directory / "sleep-requests" / f"{at}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pane_id": pane, "requested_at": at}))

    def stop_agent(self, cli):
        """Patch process checks so SIGTERM makes the agent exit."""
        exited = False

        def same(*_args):
            return not exited

        def terminate(*_args):
            nonlocal exited
            exited = True
            cli.agents_now = []

        return (
            mock.patch("herdr_rest.lifecycle.process_identity", return_value={"pid": 4321, "start_time": "1"}),
            mock.patch("herdr_rest.lifecycle.same_process", side_effect=same),
            mock.patch("herdr_rest.lifecycle.os.kill", side_effect=terminate),
        )

    def test_focused_agent_in_focused_workspace_sleeps_on_request(self):
        cli = focused_setup()
        daemon, directory, _ = self.make(cli)
        self.queue(directory)
        identity, same, kill = self.stop_agent(cli)
        with identity, same, kill as killed:
            daemon.run_once()
        killed.assert_called_once_with(4321, signal.SIGTERM)
        record = Registry(directory).load()["t1"]
        self.assertTrue(record["manual"])
        self.assertTrue(record["await_unfocus"])
        self.assertEqual(cli.panes_now[0]["label"], "[sleeping] claude: Auth")
        self.assertEqual(list((directory / "sleep-requests").glob("*.json")), [])

    def test_sleeping_pane_stays_asleep_until_focus_leaves_and_returns(self):
        cli = focused_setup()
        daemon, directory, _ = self.make(cli)
        self.queue(directory)
        identity, same, kill = self.stop_agent(cli)
        with identity, same, kill:
            daemon.run_once()
            # Still focused: repeated polls never resume it.
            daemon.run_once()
            daemon.run_once()
            self.assertEqual(cli.started, [])

            # Focus moves to another tab, then comes back.
            cli.panes_now[0]["focused"] = False
            daemon.run_once()
            self.assertNotIn("await_unfocus", Registry(directory).load()["t1"])
            self.assertEqual(cli.started, [])

            cli.panes_now[0]["focused"] = True
            daemon.run_once()
        self.assertEqual(cli.started, [("worker", "claude", "w:p1", ["--resume", "s1"])])

    def test_working_agent_is_not_interrupted(self):
        cli = focused_setup(status="working")
        daemon, directory, _ = self.make(cli)
        self.queue(directory)
        with mock.patch("herdr_rest.lifecycle.os.kill") as kill:
            daemon.run_once()
        kill.assert_not_called()
        self.assertEqual(Registry(directory).load(), {})
        self.assertIn("working", cli.notifications[-1][1])

    def test_stale_request_is_discarded(self):
        cli = focused_setup()
        daemon, directory, wall = self.make(cli)
        self.queue(directory, at=wall.value - 120)
        with mock.patch("herdr_rest.lifecycle.os.kill") as kill:
            daemon.run_once()
        kill.assert_not_called()
        self.assertEqual(Registry(directory).load(), {})

    def test_pane_without_agent_reports_instead_of_acting(self):
        cli = focused_setup()
        cli.agents_now = []
        daemon, directory, _ = self.make(cli)
        self.queue(directory)
        daemon.run_once()
        self.assertEqual(Registry(directory).load(), {})
        self.assertIn("No supported agent", cli.notifications[-1][1])

    def test_codex_with_draft_is_not_stopped(self):
        cli = focused_setup(kind="codex")
        cli.agents_now[0]["agent_session"] = {"source": "herdr:codex", "agent": "codex", "kind": "id", "value": "c1"}
        cli.agent_screen = "› Ask Codex to do anything\n› draft text"
        daemon, directory, _ = self.make(cli)
        self.queue(directory)
        with mock.patch("herdr_rest.lifecycle.process_identity", return_value={"pid": 4321, "start_time": "1"}), \
                mock.patch("herdr_rest.lifecycle.same_process", return_value=True), \
                mock.patch("herdr_rest.lifecycle.os.kill") as kill:
            daemon.run_once()
        kill.assert_not_called()
        self.assertEqual(cli.sent_keys, [])
        self.assertEqual(Registry(directory).load(), {})

    def test_focus_leaving_during_stop_clears_the_wait(self):
        cli = focused_setup()
        daemon, directory, _ = self.make(cli)
        self.queue(directory)
        identity, same, _kill = self.stop_agent(cli)

        def terminate(*_args):
            cli.agents_now = []
            cli.panes_now[0]["focused"] = False

        with identity, mock.patch("herdr_rest.lifecycle.same_process", side_effect=lambda *_: bool(cli.agents_now)), \
                mock.patch("herdr_rest.lifecycle.os.kill", side_effect=terminate):
            daemon.run_once()
        self.assertNotIn("await_unfocus", Registry(directory).load()["t1"])


class TestSleepRequestQueue(unittest.TestCase):
    def test_request_is_queued_once_and_wakes_watcher(self):
        with tempfile.TemporaryDirectory() as root:
            env = {"HERDR_PLUGIN_STATE_DIR": root, "HERDR_SOCKET_PATH": "/tmp/herdr-test.sock"}
            request_sleep("w:p1", env)
            request_sleep("w:p2", env)
            from herdr_rest.config import state_dir

            directory = state_dir(env)
            self.assertTrue((directory / "wake.request").exists())
            self.assertEqual([item["pane_id"] for item in take_sleep_requests(directory)], ["w:p1", "w:p2"])
            self.assertEqual(take_sleep_requests(directory), [])

    def test_target_pane_prefers_action_context(self):
        context = json.dumps({"focused_pane_id": "w:p9", "invocation_source": "keybinding"})
        self.assertEqual(target_pane({"HERDR_PLUGIN_CONTEXT_JSON": context, "HERDR_PANE_ID": "w:p1"}), "w:p9")
        self.assertEqual(target_pane({"HERDR_PLUGIN_CONTEXT_JSON": "not json", "HERDR_PANE_ID": "w:p1"}), "w:p1")
        self.assertIsNone(target_pane({}))


if __name__ == "__main__":
    unittest.main()
