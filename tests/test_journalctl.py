"""The journalctl command that node.journal.entries() runs: the filters go to the node, not to Python."""

import dataclasses
import datetime
import json
import unittest
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import CommandFailed, InvalidValue, JSONError, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api._stderr import JOURNAL_NOTES, only
from ktest_api.journal import CLOCK_MARGIN, Journal, journalctl_args, parse_journal_boots


class JournalctlTest(unittest.TestCase):
    def test_filters_become_journalctl_args(self) -> None:
        cmd = journalctl_args(
            boot=-1,
            units=["kubelet.service"],
            identifiers=["kernel"],
            priority="0..3",
            match="E\\d{4}",
            fields={"_PID": "42"},
            since="-5m",
            until="2026-12-08 10:00:00",
        )
        for arg in (
            "--boot=-1",
            "-u",
            "kubelet.service",
            "-t",
            "kernel",
            "-p",
            "0..3",
            "-g",
            "E\\d{4}",
            "--case-sensitive=true",
            "_PID=42",
            "--since=-5m",
            "--until=2026-12-08 10:00:00",
        ):
            self.assertIn(arg, cmd)

    def test_a_field_name_that_is_not_a_journal_field_is_refused(self) -> None:
        for name in ("--file=/etc/shadow", "-x", "_pid", "1PID", "A" * 65, "A B", ""):
            with self.subTest(name=name), self.assertRaises(InvalidValue):
                journalctl_args(fields={name: "1"})
        self.assertIn("SYSLOG_IDENTIFIER=x", journalctl_args(fields={"SYSLOG_IDENTIFIER": "x"}))

    def test_limit_becomes_n(self) -> None:
        cmd = journalctl_args(tail=50)
        self.assertEqual(cmd[cmd.index("-n") :], ["-n", "50"])
        self.assertNotIn("-n", journalctl_args())

    def test_seconds_since_boot_become_a_wider_wall_clock_window(self) -> None:
        cmd = journalctl_args(since=10.0, until=20.0, boot_wall=1000.0)
        self.assertIn(f"--since=@{int(1010 - CLOCK_MARGIN)}", cmd)
        self.assertIn(f"--until=@{int(1020 + CLOCK_MARGIN)}", cmd)

    def test_a_datetime_becomes_unix_seconds(self) -> None:
        start = datetime.datetime(2026, 12, 8, 10, 0, 0, 500000, tzinfo=datetime.UTC)
        cmd = journalctl_args(since=start, until=start)
        self.assertIn(f"--since=@{int(start.timestamp())}", cmd)  # floor
        self.assertIn(f"--until=@{int(start.timestamp()) + 1}", cmd)  # ceil

    def test_all_boots(self) -> None:
        self.assertFalse([a for a in journalctl_args(boot=None) if a.startswith(("-b", "--boot"))])
        self.assertIn("--boot=0", journalctl_args(boot=0))

    def test_only_real_journalctl_errors_count(self) -> None:
        notes = "Specifying boot ID or boot offset has no effect, no persistent journal was found.\n-- No entries --\n"
        self.assertTrue(only(1, notes, JOURNAL_NOTES))
        self.assertFalse(only(1, notes + "Failed to parse timestamp: x\n", JOURNAL_NOTES))
        self.assertFalse(only(1, "", JOURNAL_NOTES))  # a failure with no message is a failure
        self.assertFalse(only(127, "-- No entries --", JOURNAL_NOTES))  # no journalctl


def _no_pcre(cmd: list[str], **_: Any) -> Result:
    """journalctl without pattern support: -g fails, a command without -g gives no entries."""
    if "-g" in cmd:
        return Result(1, "", "Compiled without pattern matching support", 0.0)
    return Result(0, "", "", 0.0)


class JournalLimitsTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])

    def commands(self) -> list[list[str]]:
        return [params["cmd"] for m, params in self.calls if m == "exec"]

    def test_a_dash_field_name_runs_nothing(self) -> None:
        with self.assertRaises(InvalidValue):
            self.node_named("w1").journal.entries(fields={"--file=/etc/shadow": "x"}, since=10.0)
        self.assertEqual(self.commands(), [])

    def test_tail_is_the_n_of_journalctl(self) -> None:
        node = self.node_named("w1")
        node.journal.entries()
        node.journal.entries(tail=5)
        node.journal.kernel_problems(tail=50)
        node.journal.kernel_problems()
        sent = [c[c.index("-n") + 1] if "-n" in c else None for c in self.commands()]
        self.assertEqual(sent, [None, "5", "50", None])

    def test_a_boot_that_is_not_in_the_journal_gives_none(self) -> None:
        # systemd 255 and later, and older systemd: journalctl exits 1 with one of these lines.
        node = self.node_named("w1")
        for note in (
            "No journal boot entry found for the specified boot (-999).",
            "Data from the specified boot (-999) is not available: No such boot ID in journal",
        ):
            self.answer("exec", Result(1, "", note + "\n", 0.0))
            self.assertIsNone(node.journal.entries(boot=-999), note)
            self.assertIsNone(node.journal.kernel_problems(boot=-999), note)
            self.assertIsNone(node.journal.entries(boot=-999, since=0.0), note)

    def test_a_boot_with_no_match_gives_an_empty_journal(self) -> None:
        self.answer("exec", Result(1, "", "-- No entries --\n", 0.0))
        node = self.node_named("w1")
        self.assertEqual(node.journal.entries(boot=-1), Journal())
        self.assertEqual(node.journal.kernel_problems(boot=-1), Journal())

    def test_a_journal_has_entries_and_groups_only(self) -> None:
        self.assertEqual([f.name for f in dataclasses.fields(Journal)], ["entries", "groups"])

    def test_groups_count_each_entry(self) -> None:
        lines = "".join(
            f'{{"MESSAGE": "port {i} up", "__MONOTONIC_TIMESTAMP": "{i}", "__REALTIME_TIMESTAMP": "9"}}\n'
            for i in range(5)
        )
        self.answer("exec", Result(0, lines, "", 0.0))
        node = self.node_named("w1")
        found = node.journal.entries(group=r"port \d+ (up)")
        assert found is not None
        self.assertEqual((found.groups, len(found.entries)), ({"up": 5}, 5))
        self.assertNotIn("-n", self.commands()[0])

    def test_a_field_with_more_than_one_value_is_an_array(self) -> None:
        # journalctl -o json gives an array for a field with more than one value, and an array of bytes for
        # binary data.
        entries = [
            {"MESSAGE": ["first", "second"], "_SYSTEMD_UNIT": ["a.service", "b.service"], "SYSLOG_IDENTIFIER": "x"},
            {"MESSAGE": [104, 105, 255], "SYSLOG_IDENTIFIER": ["k", "l"]},
            {"MESSAGE": [[104, 105], "there"], "_SYSTEMD_UNIT": None},
            {"MESSAGE": None, "_SYSTEMD_UNIT": 7},
        ]
        lines = "".join(
            json.dumps({**e, "__MONOTONIC_TIMESTAMP": "1", "__REALTIME_TIMESTAMP": "9"}) + "\n" for e in entries
        )
        self.answer("exec", Result(0, lines, "", 0.0))
        journal = self.node_named("w1").journal.entries()
        assert journal is not None
        found = journal.entries
        self.assertEqual(
            [(e.message, e.unit, e.identifier) for e in found],
            [
                ("first\nsecond", "a.service", "x"),
                ("hi\ufffd", "", "k"),
                ("hi\nthere", "", ""),
                ("", "", ""),
            ],
        )

    def test_without_pattern_support_the_command_has_no_grep_option(self) -> None:
        # A unit name can be the same text as the pattern: only the -g option goes away.
        self.answer("exec", lambda cmd, **_: _no_pcre(cmd))
        self.node_named("w1").journal.entries(units=["x.service"], match="x.service")
        first, second = self.commands()
        self.assertEqual(first[first.index("-u") + 1], "x.service")
        at = first.index("-g")
        self.assertEqual(first[at - 1 : at + 2], ["--case-sensitive=true", "-g", "x.service"])
        self.assertEqual(second, first[: at - 1] + first[at + 2 :])


if __name__ == "__main__":
    unittest.main()


class JournalFailureTest(SDKTestCase):
    """A failed journalctl is an empty answer only if each line of its stderr is a note of JOURNAL_NOTES."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])

    def test_a_failure_with_no_message_raises(self) -> None:
        # The old entries() and _boot_wall() took exit code 1 with an empty stderr as "nothing matches".
        self.answer("exec", Result(1, "", "", 0.0))
        journal = self.node_named("w1").journal
        with self.assertRaises(CommandFailed):
            journal.entries()
        with self.assertRaises(CommandFailed):
            journal.entries(since=5.0)  # _boot_wall
        with self.assertRaises(CommandFailed):
            journal.boots()

    def test_a_search_with_no_match_is_an_empty_journal(self) -> None:
        # journalctl --grep (systemd 257) exits 1 with no output and no stderr if nothing matches.
        self.answer("exec", Result(1, "", "", 0.0))
        journal = self.node_named("w1").journal
        self.assertEqual(journal.entries(match="no-such-text"), Journal())
        self.assertEqual(journal.kernel_problems(), Journal())  # kernel_problems searches with --grep too

    def test_a_search_with_no_match_and_output_raises(self) -> None:
        # Exit 1 is "no match" only with no output and no stderr: any text makes it a failure.
        self.answer("exec", Result(1, "", "Failed to open journal\n", 0.0))
        with self.assertRaises(CommandFailed):
            self.node_named("w1").journal.entries(match="x")

    def test_no_journalctl_raises_also_with_a_note(self) -> None:
        self.answer("exec", Result(127, "", "-- No entries --\n", 0.0))
        with self.assertRaises(CommandFailed):
            self.node_named("w1").journal.entries()

    def test_boots_of_a_journal_with_no_boots_is_an_empty_list(self) -> None:
        # The old boots() raised CommandFailed for the notes that entries() takes as "nothing there".
        self.answer("exec", Result(1, "", "No journal boot entry found for the specified boot.\n", 0.0))
        self.assertEqual(self.node_named("w1").journal.boots(), [])


class JournalFormTest(SDKTestCase):
    """Output of a wrong form raises JSONError: it never gives an empty answer or a time of 0."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])

    def test_an_entry_with_no_time_is_a_wrong_form(self) -> None:
        # 2c: the old entries() gave t=0 and wall=0 for an entry with no time.
        for entry in ({"MESSAGE": "x"}, {"MESSAGE": "x", "__MONOTONIC_TIMESTAMP": "1"}):
            self.answer("exec", Result(0, json.dumps(entry) + "\n", "", 0.0))
            with self.subTest(entry=entry), self.assertRaises(JSONError):
                self.node_named("w1").journal.entries()

    def test_boots_of_a_wrong_form_are_an_error(self) -> None:
        # 2d: the old parser skipped each line that did not have 10 columns: garbage gave [].
        for text in ("garbage\n", "-1 abc Sun 2026-12-13\n"):
            with self.subTest(text=text), self.assertRaises(JSONError):
                parse_journal_boots(text)
        header = "IDX BOOT ID FIRST ENTRY LAST ENTRY\n"
        line = "0 b1 Sun 2026-12-13 21:54:54 UTC Sun 2026-12-13 23:33:10 UTC\n"
        self.assertEqual([b.boot_id for b in parse_journal_boots(header + line + "\n")], ["b1"])
        self.assertEqual(parse_journal_boots(""), [])
