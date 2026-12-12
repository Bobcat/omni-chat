import json
import os
from pathlib import Path
import shutil
import socket
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runner import ipc, recovery
from runner.sandbox import gvisor_lifecycle
from tests.sandbox.recovery_probe import control_service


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

    def test_creates_private_receipt_directory_under_the_service_umask(self):
        self.assertFalse((self.state / "settled").exists())
        previous = os.umask(0o077)
        try:
            with recovery.locked_state(self.state):
                settled = recovery.recover(self.state, self.unit)
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(settled.stat().st_mode), 0o700)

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
            self.assertTrue((self.state / "pending" / _RUN).is_file())
            self.assertFalse(work.exists())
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
        self.assertTrue((self.state / "pending" / _RUN).is_file())
        self.assertFalse(recovery.is_settled(self.state / "settled", _RUN))
        with recovery.locked_state(self.state):
            settled = recovery.recover(self.state, self.unit)
        self.assertFalse(work.exists())
        self.assertTrue(recovery.is_settled(settled, _RUN))

    def test_reserved_run_survives_crash_even_without_staging_and_cannot_be_reused(self):
        with recovery.locked_state(self.state):
            settled = recovery.recover(self.state, self.unit)
            recovery.reserve(self.state, _RUN)
            self.assertFalse(recovery.is_settled(settled, _RUN))
            with self.assertRaises(FileExistsError):
                recovery.reserve(self.state, _RUN)
        with recovery.locked_state(self.state):
            self.assertTrue(recovery.is_settled(recovery.recover(self.state, self.unit), _RUN))
            self.assertFalse((self.state / "pending" / _RUN).exists())
            with self.assertRaises(FileExistsError):
                recovery.reserve(self.state, _RUN)

    def test_retention_uses_settlement_time_and_never_touches_pending(self):
        boot = b"b" * 16
        now = recovery._RECEIPT_AGE_NS + 20
        with patch.object(recovery, "_boot_id", return_value=boot):
            settled = recovery.recover(self.state, self.unit)
            recovery.reserve(self.state, _RUN)
            recovery.reserve(self.state, _OTHER)
            with patch.object(recovery.time, "monotonic_ns", return_value=now):
                recovery.settle_run(self.state, self.unit, _RUN)
                self.assertEqual(recovery.prune_settled(settled), 1)
            with patch.object(recovery.time, "monotonic_ns", return_value=now + recovery._RECEIPT_AGE_NS):
                self.assertEqual(recovery.prune_settled(settled), 0)
        self.assertFalse(recovery.is_settled(settled, _RUN))
        self.assertTrue((self.state / "pending" / _OTHER).exists())
        with self.assertRaises(FileExistsError):
            recovery.reserve(self.state, _OTHER)

    def test_expiry_handles_reboot_and_refuses_malformed_receipts_before_deleting(self):
        settled = recovery.recover(self.state, self.unit)
        recovery.reserve(self.state, _RUN)
        with patch.object(recovery, "_boot_id", return_value=b"a" * 16):
            recovery.settle_run(self.state, self.unit, _RUN)
        invalid = settled / _OTHER
        invalid.touch(mode=0o600)
        with patch.object(recovery, "_boot_id", return_value=b"b" * 16):
            with self.assertRaisesRegex(RuntimeError, "Invalid settled receipt"):
                with patch.object(Path, "iterdir", return_value=iter((settled / _RUN, invalid))):
                    recovery.prune_settled(settled)
            self.assertTrue(recovery.is_settled(settled, _RUN))
            invalid.unlink()
            self.assertEqual(recovery.prune_settled(settled), 0)
        self.assertFalse(recovery.is_settled(settled, _RUN))

    def test_receipt_stamp_failure_is_not_published_and_recovers(self):
        settled = recovery.recover(self.state, self.unit)
        recovery.reserve(self.state, _RUN)
        with patch.object(recovery, "_stamp_settled", side_effect=OSError("stamp interrupted")):
            with self.assertRaisesRegex(OSError, "stamp interrupted"):
                recovery.settle_run(self.state, self.unit, _RUN)
        self.assertTrue((self.state / "pending" / _RUN).is_file())
        self.assertFalse(recovery.is_settled(settled, _RUN))
        recovery.recover(self.state, self.unit)
        self.assertTrue(recovery.is_settled(settled, _RUN))

    def test_pruning_refuses_a_same_boot_receipt_from_the_future(self):
        settled = recovery.recover(self.state, self.unit)
        recovery.reserve(self.state, _RUN)
        with patch.object(recovery.time, "monotonic_ns", return_value=20):
            recovery.settle_run(self.state, self.unit, _RUN)
        with patch.object(recovery.time, "monotonic_ns", return_value=19):
            with self.assertRaisesRegex(RuntimeError, "Invalid settled receipt timestamp"):
                recovery.prune_settled(settled)
        self.assertTrue(recovery.is_settled(settled, _RUN))

    def test_mp3_crash_marker_recovers_without_a_permanent_receipt(self):
        recovery.recover(self.state, self.unit)
        recovery.reserve(self.state, _RUN, mp3=True)
        with self.assertRaises(FileExistsError):
            recovery.reserve(self.state, _RUN)
        recovery.reserve(self.state, _OTHER)
        with self.assertRaises(FileExistsError):
            recovery.reserve(self.state, _OTHER, mp3=True)
        work, group = self.stage(_RUN), self.group(_RUN)

        def stop(path, _):
            self.assertEqual(path, group)
            self.assertTrue((self.state / "pending-mp3" / _RUN).is_file())
            shutil.rmtree(path)

        with patch.object(recovery, "stop_group", side_effect=stop):
            settled = recovery.recover(self.state, self.unit)
        self.assertFalse(work.exists())
        self.assertFalse(group.exists())
        self.assertEqual(list((self.state / "pending-mp3").iterdir()), [])
        self.assertFalse(recovery.is_settled(settled, _RUN))
        self.assertTrue(recovery.is_settled(settled, _OTHER))

    def test_refuses_unexpected_pending_entries_before_cleaning_a_job(self):
        work = self.stage(_RUN)
        with recovery.locked_state(self.state):
            pending = self.state / "pending"
            pending.mkdir(mode=0o700)
            for name, mode, error in (("unexpected", 0o600, "Unexpected pending receipt"),
                                      (_OTHER, 0o644, "Invalid runner state marker")):
                path = pending / name
                path.touch()
                path.chmod(mode)
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, error):
                    recovery.recover(self.state, self.unit)
                self.assertTrue(work.is_dir())
                path.unlink()

    def test_refuses_to_clean_pending_work_for_a_settled_id(self):
        with recovery.locked_state(self.state):
            recovery.recover(self.state, self.unit)
            recovery.reserve(self.state, _RUN)
            settled = recovery.recover(self.state, self.unit)
            work = self.stage(_RUN)
            with self.assertRaisesRegex(RuntimeError, "settled run still has pending work"):
                recovery.recover(self.state, self.unit)
            self.assertTrue(work.is_dir())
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
                control_service.handle_status(server, self.directory, app_uid)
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
            patch.object(ipc, "listen") as listen,
            self.assertRaisesRegex(RuntimeError, "unfinished cleanup"),
        ):
            control_service.serve(self.directory, self.directory, self.directory, os.geteuid() + 1)
        listen.assert_not_called()

    def test_only_matched_systemd_managed_directories_are_accepted(self):
        for name in ("omnichat-runner", "omnichat-runner-smoke-01abaZ"):
            state = Path("/var/lib") / name
            runtime = Path("/run") / name
            with patch.dict(os.environ, {"STATE_DIRECTORY": str(state), "RUNTIME_DIRECTORY": str(runtime)}):
                self.assertEqual(control_service._managed_directories(), (state, runtime))
        for state, runtime in (("/tmp/omnichat-runner", "/run/omnichat-runner"),
                               ("/var/lib/omnichat-runner", "/run/omnichat-runner-smoke-01abaZ"),
                               ("/var/lib/omnichat-runner:/var/lib/other", "/run/omnichat-runner")):
            with (
                self.subTest(state=state, runtime=runtime),
                patch.dict(os.environ, {"STATE_DIRECTORY": state, "RUNTIME_DIRECTORY": runtime}),
                self.assertRaisesRegex(RuntimeError, "systemd-managed"),
            ):
                control_service._managed_directories()

    def test_listener_refuses_a_non_socket_and_limits_socket_access(self):
        path = self.directory / "control.sock"
        path.write_text("do not remove")
        uid = os.geteuid() + 1
        with self.assertRaisesRegex(RuntimeError, "unexpected runner socket path"), ipc.listen(
            self.directory, uid,
        ):
            self.fail("runner opened an unexpected socket path")
        self.assertEqual(path.read_text(), "do not remove")
        path.unlink()
        with patch.object(ipc, "_grant_access") as grant, ipc.listen(self.directory, uid):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual([call.args for call in grant.call_args_list],
                             [(self.directory, uid, "--x"), (path, uid, "rw-")])
        self.assertFalse(path.exists())

    def test_listener_refuses_non_private_runtime_directory(self):
        self.directory.chmod(0o755)
        with (
            patch.object(ipc.socket, "socket") as create,
            self.assertRaisesRegex(RuntimeError, "socket directory is not private"),
            ipc.listen(self.directory, os.geteuid() + 1),
        ):
            self.fail("runner opened a socket in a non-private directory")
        create.assert_not_called()


class RunnerStartupTests(unittest.TestCase):
    def test_unit_refuses_wrong_placement_population_or_limits(self):
        group = "/system.slice/omnichat-runner.service"
        cases = {
            "valid": None,
            "wrong cgroup": "delegated systemd unit",
            "launcher peer": "Unexpected process or cgroup",
            "unit peer": "Unexpected process or cgroup",
            "launcher child": "Unexpected process or cgroup",
            "wrong limit": "hard limit is missing or writable",
            "writable limit": "hard limit is missing or writable",
        }
        for scenario, error in cases.items():
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                unit = root / "unit"
                launcher = unit / "launcher"
                launcher.mkdir(parents=True)
                proc_cgroup = root / "self-cgroup"
                proc_cgroup.write_text(f"0::{group}/launcher\n" if scenario != "wrong cgroup" else "0::/other\n")
                pid = os.getpid()
                peer = pid + 1
                (unit / "cgroup.procs").write_text(f"{peer}\n" if scenario == "unit peer" else "")
                launcher_pids = f"{pid}\n{peer}\n" if scenario == "launcher peer" else f"{pid}\n"
                (launcher / "cgroup.procs").write_text(launcher_pids)
                if scenario == "launcher child":
                    (launcher / "child").mkdir()
                settings = {
                    "memory.max": "max" if scenario == "wrong limit" else "402653184",
                    "memory.swap.max": "0",
                    "pids.max": "128",
                    "cpu.max": "50000 100000",
                }
                for name, value in settings.items():
                    (unit / name).write_text(value + "\n")
                paths = {"/proc/self/cgroup": proc_cgroup, f"/sys/fs/cgroup{group}": unit}
                writable = unit / "memory.max" if scenario == "writable limit" else None

                def can_write(path, mode):
                    return path == writable and mode == os.W_OK

                with (
                    patch.object(gvisor_lifecycle, "Path", side_effect=paths.__getitem__),
                    patch.object(gvisor_lifecycle.os, "access", side_effect=can_write),
                ):
                    if error:
                        with self.assertRaisesRegex(RuntimeError, error):
                            gvisor_lifecycle.verify_unit(group)
                    else:
                        self.assertEqual(gvisor_lifecycle.verify_unit(group), unit)

    def test_startup_refuses_supplemental_groups_and_invalid_app_uid(self):
        runner_uid = 1001
        runner = SimpleNamespace(pw_uid=runner_uid, pw_gid=runner_uid)
        isolated = SimpleNamespace(flags=SimpleNamespace(isolated=1), argv=["runner.pyz"])
        cases = (
            ([runner_uid, 1002], "1234", "supplemental groups"),
            ([runner_uid], None, "Configure the local app UID"),
            ([runner_uid], "not-a-uid", "Configure the local app UID"),
        )
        for groups, app_uid, error in cases:
            with self.subTest(groups=groups, app_uid=app_uid):
                env = {} if app_uid is None else {"OMNICHAT_RUNNER_APP_UID": app_uid}
                with (
                    patch.object(control_service, "sys", isolated),
                    patch.object(control_service.pwd, "getpwnam", return_value=runner),
                    patch.object(control_service.os, "geteuid", return_value=runner_uid),
                    patch.object(control_service.os, "getegid", return_value=runner_uid),
                    patch.object(control_service.os, "getgroups", return_value=groups),
                    patch.dict(control_service.os.environ, env, clear=True),
                    patch.object(gvisor_lifecycle, "verify_unit") as verified,
                    self.assertRaisesRegex(SystemExit, error),
                ):
                    control_service.startup()
                verified.assert_not_called()

    def test_serve_refuses_the_runner_uid_before_touching_state(self):
        with (
            patch.object(control_service.os, "geteuid", return_value=1001),
            patch.object(recovery, "locked_state") as lock,
            self.assertRaisesRegex(RuntimeError, "different non-root accounts"),
        ):
            control_service.serve(Path("state"), Path("runtime"), Path("unit"), 1001)
        lock.assert_not_called()
