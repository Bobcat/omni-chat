from pathlib import Path
import signal
import unittest
from unittest.mock import MagicMock, patch

from runner import gvisor_lifecycle, nested_runtime


class NestedRuntimeTests(unittest.TestCase):
    def test_subordinate_map_must_be_contiguous_assigned_and_disjoint(self):
        for rows, protected, acceptable in (
            ("0 1001 1\n1 100000 65536\n", {0, 1000, 128}, True),
            ("0 1001 1\n1 100000 65536\n", {100001}, False),
            ("0 1001 1\n1 100000 65535\n", set(), False),
            ("0 1001 1\n2 100000 65536\n", set(), False),
            ("0 1001 1\n1 99999 65536\n", set(), False),
        ):
            with self.subTest(rows=rows, protected=protected), patch.object(Path, "read_text", side_effect=[
                rows, "omnichat-runner:100000:65536\n",
            ]):
                if acceptable:
                    nested_runtime.verify_outer_map("uid", "omnichat-runner", 1001, protected)
                else:
                    with self.assertRaisesRegex(RuntimeError, "Unexpected rootless UID or GID mapping"):
                        nested_runtime.verify_outer_map("uid", "omnichat-runner", 1001, protected)

    def test_never_mounts_in_the_supervisor_namespace(self):
        with (
            patch.object(nested_runtime.os, "readlink", return_value="mnt:[100]"),
            patch.object(nested_runtime.ctypes, "CDLL") as libc,
            self.assertRaisesRegex(RuntimeError, "separate RootlessKit mount namespace"),
        ):
            nested_runtime._stage(Path("/assets"), Path("/tmp"), "mnt:[100]")
        libc.assert_not_called()

    def test_requires_the_reported_sentry_and_gofer_under_the_nested_ids(self):
        def member(role, pid, uids=(1,) * 4, gids=(1,) * 4):
            return gvisor_lifecycle.RuntimeIdentity(role, pid, uids, gids, 0, 2, 1)

        sentry, gofer = member("sentry", 21), member("gofer", 22)
        for members, acceptable in (
            ([sentry, gofer], True),
            ([sentry], False),
            ([member("sentry", 23), gofer], False),
            ([member("sentry", 21, uids=(1, 1, 1, 0)), gofer], False),
            ([sentry, member("gofer", 22, gids=(0,) * 4)], False),
        ):
            with self.subTest(members=members), patch.object(gvisor_lifecycle, "runtime_members", return_value=members):
                if acceptable:
                    nested_runtime.verify_runtime_members(Path("/group"), sentry.pid)
                else:
                    with self.assertRaisesRegex(RuntimeError, "did not acquire the subordinate credentials"):
                        nested_runtime.verify_runtime_members(Path("/group"), sentry.pid)

    def test_start_signal_requires_identity_limits_and_a_live_client(self):
        for refused_by in (None, "identity", "limits", "stop"):
            supervisor, worker = MagicMock(), MagicMock()
            events = []

            def checkpoint(label):
                events.append(label)
                if refused_by == label:
                    raise RuntimeError(label)

            def check_cancelled():
                if "limits" in events:
                    checkpoint("stop")

            supervisor.sendall.side_effect = events.append
            with (
                self.subTest(refused_by=refused_by),
                patch.object(nested_runtime, "_stage"),
                patch.object(nested_runtime.socket, "socketpair", return_value=(supervisor, worker)),
                patch.object(nested_runtime.os, "fork", return_value=4321),
                patch.object(nested_runtime.os, "kill") as kill,
                patch.object(nested_runtime.os, "waitpid", return_value=(4321, 0)) as reap,
                patch.object(Path, "write_text"), patch.object(nested_runtime, "_expect"),
                patch.object(nested_runtime, "_receive", return_value=nested_runtime._PID.pack(21)),
                patch.object(nested_runtime, "verify_runtime_members", side_effect=lambda *_: checkpoint("identity")),
                patch.object(gvisor_lifecycle, "_check_limits", side_effect=lambda *_: checkpoint("limits")),
            ):
                args = (Path("/assets"), Path("/unit/run"), "a" * 32, {}, "mnt:[10]", (), check_cancelled)
                if refused_by is None:
                    nested_runtime.run(*args)
                    self.assertEqual(events, [b"M", "identity", "limits", "stop", b"S"])
                    kill.assert_not_called()
                else:
                    with self.assertRaisesRegex(RuntimeError, refused_by):
                        nested_runtime.run(*args)
                    self.assertNotIn(b"S", events)
                    kill.assert_called_once_with(4321, signal.SIGKILL)
                reap.assert_called_once_with(4321, 0)
