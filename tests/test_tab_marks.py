import tempfile
import unittest
from pathlib import Path

from herdr_rest.config import Config
from herdr_rest.daemon import Daemon
from herdr_rest.herdr import CliError
from herdr_rest.state import Registry
from tests.test_plugin import Clock, FakeCli


def record(terminal="t1", pane="w:p1", tab="w:t2", **extra):
    return {"terminal_id": terminal, "pane_id": pane, "tab_id": tab, "kind": "claude", "session": "s1", **extra}


class TestTabMarks(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.cli = FakeCli()
        self.cli.tabs_now = [
            {"tab_id": "w:t1", "label": "1"},
            {"tab_id": "w:t2", "label": "2"},
        ]
        self.cli.panes_now = [
            {"pane_id": "w:p1", "tab_id": "w:t2", "terminal_id": "t1"},
            {"pane_id": "w:p2", "tab_id": "w:t2", "terminal_id": "t2"},
        ]
        self.daemon = Daemon(self.cli, Registry(self.directory), Config(), self.directory / "mutations.lock", Clock())

    def label(self, tab_id="w:t2"):
        return next(tab["label"] for tab in self.cli.tabs_now if tab["tab_id"] == tab_id)

    def sync(self, records):
        self.daemon._sync_tab_marks(records, self.cli.panes_now)

    def test_sleeping_tab_gets_suffix_and_loses_it_on_wake(self):
        self.sync({"t1": record()})
        self.assertEqual(self.label(), "2 [R]")
        self.assertEqual(self.label("w:t1"), "1")
        self.sync({"t1": record()})
        self.assertEqual(len(self.cli.tab_renamed), 1)

        self.sync({})
        self.assertEqual(self.label(), "2")
        self.assertEqual(Registry(self.directory, "tab-marks.json").load(), {})

    def test_shared_tab_stays_marked_while_any_agent_sleeps(self):
        both = {"t1": record(), "t2": record(terminal="t2", pane="w:p2")}
        self.sync(both)
        self.assertEqual(self.label(), "2 [R]")
        self.sync({"t2": both["t2"]})
        self.assertEqual(self.label(), "2 [R]")
        self.sync({})
        self.assertEqual(self.label(), "2")

    def test_failed_stop_does_not_mark_tab(self):
        self.sync({"t1": record(stop_failed=True)})
        self.assertEqual(self.label(), "2")

    def test_user_rename_while_marked_is_adopted_and_rename_after_wake_kept(self):
        self.sync({"t1": record()})
        self.cli.tabs_now[1]["label"] = "auth"
        self.sync({"t1": record()})
        self.assertEqual(self.label(), "auth [R]")
        self.sync({})
        self.assertEqual(self.label(), "auth")

        # A label the user changes away from the marker is never overwritten.
        self.sync({"t1": record()})
        self.cli.tabs_now[1]["label"] = "mine [R]"
        self.sync({"t1": record()})
        self.cli.tabs_now[1]["label"] = "renamed by hand"
        self.sync({})
        self.assertEqual(self.label(), "renamed by hand")

    def test_lost_mark_file_does_not_double_suffix(self):
        self.cli.tabs_now[1]["label"] = "2 [R]"
        self.sync({"t1": record()})
        self.assertEqual(self.label(), "2 [R]")
        self.assertEqual(self.cli.tab_renamed, [])
        self.sync({})
        self.assertEqual(self.label(), "2")

    def test_tab_follows_pane_when_record_tab_is_stale(self):
        self.sync({"t1": record(tab="w:old")})
        self.assertEqual(self.label(), "2 [R]")

    def test_failed_restore_is_retried(self):
        self.sync({"t1": record()})
        original = self.cli.rename_tab

        def broken(*_args):
            raise CliError("busy")

        self.cli.rename_tab = broken
        self.sync({})
        self.assertEqual(self.label(), "2 [R]")
        self.cli.rename_tab = original
        self.sync({})
        self.assertEqual(self.label(), "2")

    def test_closed_tab_mark_is_forgotten(self):
        self.sync({"t1": record()})
        self.cli.tabs_now.pop()
        self.sync({})
        self.assertEqual(Registry(self.directory, "tab-marks.json").load(), {})

    def test_run_once_marks_and_unmarks_through_sleep_and_resume(self):
        self.cli.workspaces_now = [{"workspace_id": "w", "label": "Project", "focused": False}]
        self.cli.panes_now = [{"pane_id": "w:p1", "tab_id": "w:t2", "terminal_id": "t1", "focused": False}]
        Registry(self.directory).save({"t1": record(name="worker")})
        daemon = Daemon(self.cli, Registry(self.directory), Config(focus_debounce_seconds=0), self.directory / "mutations.lock", Clock())
        daemon.run_once()
        self.assertEqual(self.label(), "2 [R]")

        # Focus the pane: the agent resumes and the tab name is restored in the same pass.
        self.cli.panes_now[0]["focused"] = True
        daemon.run_once()
        self.assertEqual(self.cli.started[0][2], "w:p1")
        self.assertEqual(self.label(), "2")


if __name__ == "__main__":
    unittest.main()
