import json
import os
from pathlib import Path
import shutil
import socket
import stat
import struct
import tempfile
import unittest
from unittest.mock import patch

from runner import recovery, service


_RUN = "1" * 32
_OTHER = "2" * 32


class RunnerRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.state, self.unit = root / "state", root / "unit"
        self.state.mkdir(mode=0o700)
        (self.state / "runs").mkdir(mode=0o700)
        self.unit.mkdir()
        (self.unit / "launcher").mkdir()

    def stage(self, run_id):
        path = self.state / "runs" / run_id
        path.mkdir(mode=0o700)
        (path / "runtime-state").write_bytes(b"fixture staging")
        return path

    def group(self, run_id, *, empty=True):
        path = self.unit / f"run-{run_id}"
        path.mkdir()
        (path / "cgroup.kill").touch()
        (path / "cgroup.events").write_text(f"populated {int(not empty)}\nfrozen 0\n")
        return path

    def test_records_settled_only_after_removing_the_job_cgroup(self):
        work, group = self.stage(_RUN), self.group(_RUN)
        second = self.stage(_OTHER)

        def remove_cgroup(path):
            self.assertEqual(path, group)
            self.assertTrue(work.exists())
            self.assertFalse(recovery.is_settled(self.state / "settled", _RUN))
            self.assertEqual((path / "cgroup.kill").read_text(), "1\n")
            # Only cgroupfs allows rmdir with the control files still present.
            shutil.rmtree(path)

        with recovery.locked_state(self.state), patch.object(Path, "rmdir", autospec=True, side_effect=remove_cgroup):
            settled = recovery.recover(self.state, self.unit)
        self.assertTrue(recovery.is_settled(settled, _RUN))
        self.assertTrue(recovery.is_settled(settled, _OTHER))
        self.assertFalse(recovery.is_settled(settled, "3" * 32))
        self.assertFalse(work.exists())
        self.assertFalse(second.exists())
        self.assertFalse(group.exists())
        self.assertTrue((self.unit / "launcher").is_dir())

    def test_deadline_keeps_records_and_refuses_to_report_settled(self):
        work, group = self.stage(_RUN), self.group(_RUN, empty=False)
        with (
            recovery.locked_state(self.state),
            patch.object(recovery.time, "monotonic", side_effect=[0, 0, 1, 11]),
            patch.object(recovery.time, "sleep"),
            self.assertRaisesRegex(RuntimeError, "cgroup did not empty"),
        ):
            recovery.recover(self.state, self.unit)
        self.assertEqual((group / "cgroup.kill").read_text(), "1\n")
        self.assertTrue(work.exists())
        self.assertFalse(recovery.is_settled(self.state / "settled", _RUN))

    def test_recovers_an_orphan_group_even_without_staging(self):
        group = self.group(_RUN)
        work = self.state / "runs" / _RUN

        def stop(path, _):
            self.assertEqual(path, group)
            self.assertTrue(work.is_dir())
            shutil.rmtree(path)

        with recovery.locked_state(self.state), patch.object(recovery, "stop_group", side_effect=stop):
            settled = recovery.recover(self.state, self.unit)
        self.assertTrue(recovery.is_settled(settled, _RUN))
        self.assertFalse(work.exists())

    def test_unknown_cgroup_or_link_in_staging_fails_before_kill(self):
        group = self.group(_RUN)
        unrelated = self.state.parent / "unrelated"
        unrelated.mkdir()
        suspicious = self.unit / "other-service"
        suspicious.mkdir()
        with recovery.locked_state(self.state), self.assertRaisesRegex(RuntimeError, "Unexpected cgroup"):
            recovery.recover(self.state, self.unit)
        suspicious.rmdir()
        (self.state / "runs" / _OTHER).symlink_to(unrelated, target_is_directory=True)
        with recovery.locked_state(self.state), self.assertRaisesRegex(RuntimeError, "not private"):
            recovery.recover(self.state, self.unit)
        self.assertEqual((group / "cgroup.kill").read_text(), "")
        self.assertTrue(unrelated.is_dir())

    def test_interrupted_staging_removal_is_retried_on_restart(self):
        work = self.stage(_RUN)
        with (
            recovery.locked_state(self.state),
            patch.object(recovery.shutil, "rmtree", side_effect=OSError("interrupted")) as remove,
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            remove.avoids_symlink_attacks = True
            recovery.recover(self.state, self.unit)
        self.assertTrue(work.exists())
        with recovery.locked_state(self.state):
            settled = recovery.recover(self.state, self.unit)
        self.assertFalse(work.exists())
        self.assertTrue(recovery.is_settled(settled, _RUN))

    def test_state_lock_refuses_a_second_runner_and_a_symlink(self):
        with recovery.locked_state(self.state):
            with self.assertRaisesRegex(RuntimeError, "already locked"), recovery.locked_state(self.state):
                self.fail("duplicate runner entered recovery")
        lock = self.state / "runner.lock"
        lock.unlink()
        target = self.state / "target"
        target.write_text("unchanged")
        lock.symlink_to(target)
        with self.assertRaises(OSError), recovery.locked_state(self.state):
            self.fail("runner followed the lock symlink")
        self.assertEqual(target.read_text(), "unchanged")


class RunnerStatusServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        marker = self.directory / _RUN
        marker.touch(mode=0o600)

    def exchange(self, message, app_uid):
        client, server = socket.socketpair()
        data = json.dumps(message).encode()
        with client:
            with server:
                client.sendall(struct.pack("!I", len(data)) + data)
                service.handle_status(server, self.directory, app_uid)
            try:
                return client.recv(1024)
            except ConnectionResetError:
                # Rejecting a peer before reading its request can reset the socket.
                return b""

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_status_accepts_only_status_from_the_expected_peer(self):
        uid = os.geteuid()
        for run_id, expected in ((_RUN, "settled"), (_OTHER, "unknown")):
            with self.subTest(run_id=run_id):
                reply = self.exchange({"op": "status", "run_id": run_id}, uid)
                self.assertEqual(struct.unpack("!I", reply[:4]), (len(reply[4:]),))
                self.assertEqual(json.loads(reply[4:]), {"run_id": run_id, "status": expected})
        for message in ({"op": "run", "run_id": _RUN},
                        {"op": "status", "run_id": "../run"},
                        {"op": "status", "run_id": _RUN, "path": "outside"}):
            with self.subTest(message=message):
                self.assertFalse(self.exchange(message, uid))
        self.assertFalse(self.exchange({"op": "status", "run_id": _RUN}, uid + 1))

    def test_no_listener_is_opened_if_recovery_fails(self):
        with (
            patch.object(recovery, "recover", side_effect=RuntimeError("unfinished cleanup")),
            patch.object(service, "status_listener") as listen,
            self.assertRaisesRegex(RuntimeError, "unfinished cleanup"),
        ):
            service.serve(self.directory, self.directory, self.directory, os.geteuid() + 1)
        listen.assert_not_called()

    def test_only_matched_systemd_managed_directories_are_accepted(self):
        for name in ("omnichat-runner", "omnichat-runner-smoke-01abaZ"):
            state = Path("/var/lib") / name
            runtime = Path("/run") / name
            with patch.dict(os.environ, {"STATE_DIRECTORY": str(state), "RUNTIME_DIRECTORY": str(runtime)}):
                self.assertEqual(service._managed_directories(), (state, runtime))
        for state, runtime in (("/tmp/omnichat-runner", "/run/omnichat-runner"),
                               ("/var/lib/omnichat-runner", "/run/omnichat-runner-smoke-01abaZ"),
                               ("/var/lib/omnichat-runner:/var/lib/other", "/run/omnichat-runner")):
            with (
                self.subTest(state=state, runtime=runtime),
                patch.dict(os.environ, {"STATE_DIRECTORY": state, "RUNTIME_DIRECTORY": runtime}),
                self.assertRaisesRegex(RuntimeError, "systemd-managed"),
            ):
                service._managed_directories()

    def test_listener_refuses_a_non_socket_and_limits_socket_access(self):
        path = self.directory / "control.sock"
        path.write_text("do not remove")
        uid = os.geteuid() + 1
        with self.assertRaisesRegex(RuntimeError, "unexpected runner socket path"), service.status_listener(
            self.directory, uid,
        ):
            self.fail("runner opened an unexpected socket path")
        self.assertEqual(path.read_text(), "do not remove")
        path.unlink()
        with patch.object(service, "_grant_access") as grant, service.status_listener(self.directory, uid):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual([call.args for call in grant.call_args_list],
                             [(self.directory, uid, "--x"), (path, uid, "rw-")])
        self.assertFalse(path.exists())
