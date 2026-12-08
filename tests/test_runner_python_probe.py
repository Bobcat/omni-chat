from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from runner import fixture_ipc, gvisor_lifecycle
from tests.sandbox import gvisor_restart_recover, probe
from tests.sandbox import python_socket_probe as socket_probe


@contextmanager
def pipe_with(data):
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as writer:
        writer.write(data)
    with os.fdopen(read_fd, "rb") as reader:
        yield reader


class PythonSocketProbeTests(unittest.TestCase):
    def setUp(self):
        bound_probe = patch.object(socket_probe, "probe", probe, create=True)
        bound_probe.start()
        self.addCleanup(bound_probe.stop)
        lifecycle = patch.object(socket_probe, "gvisor_lifecycle", gvisor_lifecycle, create=True)
        lifecycle.start()
        self.addCleanup(lifecycle.stop)

    def test_restart_workdir_is_fixed_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            workdir = state / "runs" / socket_probe.RESTART_ID
            workdir.parent.mkdir(mode=0o700)
            workdir.mkdir(mode=0o700)
            with patch.object(socket_probe, "restart_state", return_value=state):
                socket_probe.verify_workdir(workdir, socket_probe.RESTART_GROUP)
                with self.assertRaisesRegex(SystemExit, "fixed restart work directory"):
                    socket_probe.verify_workdir(state, socket_probe.RESTART_GROUP)
                workdir.chmod(0o755)
                with self.assertRaisesRegex(SystemExit, "not private"):
                    socket_probe.verify_workdir(workdir, socket_probe.RESTART_GROUP)

    def test_restart_checks_sentry_identity_not_just_pid(self):
        old_stat = "123 (runsc) S " + "0 " * 18 + "456\n"
        new_stat = "123 (unrelated) S " + "0 " * 18 + "789\n"
        with patch.object(Path, "read_text", side_effect=[old_stat, new_stat, FileNotFoundError]) as read:
            self.assertFalse(gvisor_restart_recover.sentry_disappeared("123", "456"))
            self.assertTrue(gvisor_restart_recover.sentry_disappeared("123", "456"))
            self.assertTrue(gvisor_restart_recover.sentry_disappeared("123", "456"))
        self.assertEqual(read.call_count, 3)

    def test_handoff_receipt_requires_success_and_complete_teardown(self):
        for stale, cancelled in ((False, False), (True, False), (False, True)):
            with self.subTest(stale=stale, cancelled=cancelled), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                receipts = root / "settled"
                receipts.mkdir(mode=0o700)
                marker = receipts / socket_probe.HANDOFF_ID
                unit = root / "unit"
                unit.mkdir()
                if stale:
                    (unit / "alpha").mkdir()
                jobs = []

                def run(_manager, workdir, _runner, _deadline):
                    (workdir / "bundle").touch()
                    jobs.append(workdir)
                    self.assertFalse(marker.exists())
                    return 0, b"alpha cgroup empty\n385\n", cancelled

                previous = os.umask(0o077)
                try:
                    with (
                        patch.object(socket_probe, "check_context"),
                        patch.object(probe, "delegated_unit", return_value=unit),
                        patch.object(probe, "verify_runtime"),
                        patch.object(socket_probe, "verify_image"),
                        patch.object(socket_probe, "handoff_directory", return_value=receipts),
                        patch.object(socket_probe, "run_rootless", side_effect=run),
                        patch("builtins.print"),
                    ):
                        if stale or cancelled:
                            with self.assertRaisesRegex(SystemExit, "did not finish and clean up normally"):
                                socket_probe.serve_handoff()
                            self.assertFalse(marker.exists())
                        else:
                            socket_probe.serve_handoff()
                            self.assertEqual(marker.read_bytes(), b"")
                            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
                finally:
                    os.umask(previous)
                self.assertEqual(len(jobs), 1)
                self.assertFalse(jobs[0].exists())

    def test_fixed_python_profile_preserves_the_isolation_of_the_probe(self):
        config = socket_probe.python_spec(Path("/tmp/example/concurrent"))
        base = probe.fixture_spec(Path("/tmp/example/concurrent"), "alpha", 30001)
        self.assertEqual(config["process"].pop("args"), ["/usr/bin/python3.12", "-I", "-B", "-S", "/fixture.py"])
        self.assertEqual(config["process"].pop("env"), ["LC_ALL=C"])
        base["process"].pop("args")
        base["process"].pop("env")
        self.assertEqual(config, base)
        self.assertTrue(config["root"]["readonly"])
        self.assertEqual(config["process"]["user"], {"uid": 65534, "gid": 65534})
        self.assertEqual([mount["destination"] for mount in config["mounts"]], ["/proc", "/tmp"])
        compile(socket_probe.FIXTURE_SOURCE, "<fixed fixture>", "exec")

    def test_missing_or_changed_runtime_refuses_python_before_exec(self):
        for tampered in (False, True):
            with self.subTest(tampered=tampered), tempfile.TemporaryDirectory(
                prefix="omnichat-gvisor-fixtures-",
            ) as directory:
                workdir = Path(directory) / "concurrent"
                workdir.mkdir(mode=0o700)
                group = Path(directory) / "alpha"
                group.mkdir()
                for controller, value in probe.RUN_LIMITS.items():
                    (group / controller).write_text(value)
                runtime = Path(directory) / "runsc"
                if tampered:
                    runtime.write_bytes(b"not the pinned runsc")
                    runtime.chmod(0o700)
                with (
                    patch.object(probe, "delegated_unit", return_value=group.parent),
                    patch.object(probe, "current_cgroup", return_value=group),
                    patch.object(probe, "RUNSC", runtime),
                    patch.object(socket_probe, "run_lifecycle") as lifecycle,
                    patch.object(probe.subprocess, "check_output") as runtime_version,
                    self.assertRaisesRegex(SystemExit, "Unexpected runtime digest" if tampered else "gVisor unavailable"),
                ):
                    socket_probe.launch(workdir)
                lifecycle.assert_not_called()
                runtime_version.assert_not_called()
                self.assertFalse((workdir / "alpha").exists())

    def test_guest_can_read_the_fixture_under_the_runners_private_umask(self):
        executable = "usr/bin/python3.12"
        with tempfile.TemporaryDirectory(prefix="omnichat-gvisor-fixtures-") as directory:
            fixture_dir = Path(directory)
            workdir = fixture_dir / "concurrent"
            workdir.mkdir(mode=0o700)
            group = fixture_dir / "alpha"
            group.mkdir()
            for controller, value in probe.RUN_LIMITS.items():
                (group / controller).write_text(value)
            image = fixture_dir / "image"
            staged = image / executable
            staged.parent.mkdir(parents=True)
            staged.write_bytes(b"fixture executable")
            staged.chmod(0o555)
            with (
                patch.object(probe, "delegated_unit", return_value=fixture_dir),
                patch.object(probe, "current_cgroup", return_value=group),
                patch.object(probe, "verify_runtime"),
                patch.object(socket_probe, "verify_image") as verify_image,
                patch.object(socket_probe, "IMAGE", image),
                patch.object(socket_probe, "IMAGE_FILES", (executable,)),
                patch.object(socket_probe, "run_lifecycle") as lifecycle,
            ):
                verify_image.side_effect = SystemExit("Python image digest mismatch")
                with self.assertRaisesRegex(SystemExit, "Python image digest mismatch"):
                    socket_probe.launch(workdir)
                self.assertFalse((workdir / "alpha").exists())
                lifecycle.assert_not_called()
                verify_image.side_effect = None
                previous = os.umask(0o077)
                try:
                    socket_probe.launch(workdir)
                finally:
                    os.umask(previous)
                lifecycle.assert_called_once_with(workdir, workdir / "alpha", group)
            bundle = workdir / "alpha"
            root = bundle / "rootfs"
            for path in (fixture_dir, workdir, bundle):
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            for path in (root, root / "usr", root / "usr/bin", root / "proc", root / "tmp"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o755, path.name)
            self.assertEqual((root / executable).stat().st_mode & 0o777, 0o555)
            self.assertEqual((root / "fixture.py").stat().st_mode & 0o777, 0o444)
            self.assertTrue(json.loads((bundle / "config.json").read_text())["root"]["readonly"])

    def test_image_verification_refuses_changed_file_or_write_access(self):
        relative = "usr/bin/python3.12"
        with tempfile.TemporaryDirectory() as directory:
            lab = Path(directory)
            image = lab / "image"
            target = image / relative
            target.parent.mkdir(parents=True)
            target.write_bytes(b"fixture image")
            manifest = lab / "python-sha256.json"
            manifest.write_text(json.dumps({relative: socket_probe.digest(target)}))
            with (
                patch.object(socket_probe, "LAB", lab),
                patch.object(socket_probe, "IMAGE", image),
                patch.object(socket_probe, "MANIFEST", manifest),
                patch.object(socket_probe, "IMAGE_FILES", (relative,)),
                patch.object(os, "geteuid", return_value=lab.stat().st_uid + 1),
                patch.object(os, "access", return_value=False) as access,
            ):
                socket_probe.verify_image()
                access.side_effect = lambda path, _: path == image
                with self.assertRaisesRegex(SystemExit, "not operator-owned and read-only"):
                    socket_probe.verify_image()
                access.side_effect = None
                target.write_bytes(b"changed")
                with self.assertRaisesRegex(SystemExit, "Python image digest mismatch"):
                    socket_probe.verify_image()

    def test_create_and_verify_precede_start_and_wait(self):
        pid = 1234
        cases = (
            (None, [], False, "No Sentry verified before start"),
            (pid, [ChildProcessError()], False, "Launcher did not adopt the verified Sentry"),
            (pid, [(pid, 0)], False, "Sentry exited before start"),
            (pid, [(0, 0), (pid, 7 << 8)], True, "Sentry exited with status 7"),
            (pid, [(0, 0), (pid, 0)], True, None),
        )
        for verified_pid, statuses, started, error in cases:
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                workdir = Path(directory) / "concurrent"
                bundle = workdir / "alpha"
                group = Path("/sys/fs/cgroup/lab/alpha")
                runtime = probe.runtime_command(workdir)
                order = []

                def check_sentry(pidfile, checked_group):
                    self.assertEqual(pidfile, bundle / "sentry.pid")
                    self.assertEqual(checked_group, group)
                    order.append("verify")
                    if verified_pid is None:
                        raise RuntimeError("No Sentry verified before start")
                    return verified_pid

                def wait(target, options):
                    self.assertEqual((target, options), (pid, os.WNOHANG))
                    order.append("waitpid")
                    status = statuses.pop(0)
                    if isinstance(status, Exception):
                        raise status
                    return status

                with (
                    patch.object(gvisor_lifecycle, "_adopt_detached_sentry", side_effect=lambda: order.append("adopt")),
                    patch.object(gvisor_lifecycle, "_sentry_pid", side_effect=check_sentry),
                    patch.object(gvisor_lifecycle, "_check_limits", side_effect=lambda *args: order.append("limits")),
                    patch.object(os, "waitpid", side_effect=wait),
                    patch.object(subprocess, "run", side_effect=lambda cmd, **_: order.append(cmd[len(runtime)]))
                    as run,
                ):
                    if error:
                        with self.assertRaisesRegex(SystemExit, error):
                            socket_probe.run_lifecycle(workdir, bundle, group)
                    else:
                        socket_probe.run_lifecycle(workdir, bundle, group)
                create = [*runtime, "create", "--bundle", str(bundle), "--pid-file",
                          str(bundle / "sentry.pid"), "alpha"]
                self.assertEqual(run.call_args_list[0].args[0], create)
                before_start = ["adopt", "create", "verify"]
                if verified_pid is not None:
                    before_start.append("waitpid")
                if started:
                    before_start.extend(("limits", "start", "waitpid"))
                self.assertEqual(order, before_start)

    def test_sentry_pid_must_belong_to_the_exact_job_cgroup(self):
        with tempfile.TemporaryDirectory() as directory:
            pidfile = Path(directory) / "sentry.pid"
            group = Path("/sys/fs/cgroup/lab/alpha")
            with self.assertRaisesRegex(RuntimeError, "No Sentry verified before start"):
                gvisor_lifecycle._sentry_pid(pidfile, group)
            pidfile.write_text("1234\n")
            read_text = Path.read_text

            for membership in ("0::/lab/alpha\n", "0::/lab/beta\n", "0::/lab/alpha/child\n"):
                def read(path):
                    if path == pidfile:
                        return read_text(path)
                    self.assertEqual(path, Path("/proc/1234/cgroup"))
                    return membership

                with self.subTest(membership=membership), patch.object(Path, "read_text", read):
                    if membership == "0::/lab/alpha\n":
                        self.assertEqual(gvisor_lifecycle._sentry_pid(pidfile, group), 1234)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "outside the job cgroup"):
                            gvisor_lifecycle._sentry_pid(pidfile, group)

    def test_changed_hard_limit_prevents_start(self):
        with tempfile.TemporaryDirectory() as directory:
            group = Path(directory)
            for name, value in probe.RUN_LIMITS.items():
                (group / name).write_text(value)
            (group / "memory.max").write_text("max")
            with (
                patch.object(gvisor_lifecycle, "_adopt_detached_sentry"),
                patch.object(gvisor_lifecycle, "_sentry_pid", return_value=1234),
                patch.object(os, "waitpid", return_value=(0, 0)),
                patch.object(subprocess, "run") as run,
                self.assertRaisesRegex(RuntimeError, "Sentry hard limit changed: memory.max"),
            ):
                gvisor_lifecycle.run_checked(["runsc"], group / "bundle", group, "alpha",
                                             probe.RUN_LIMITS, 10, lambda: None)
            run.assert_called_once()
            self.assertIn("create", run.call_args.args[0])

    def test_cancellation_after_create_prevents_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workdir = root / "concurrent"
            cancelled = root / socket_probe.CANCEL_NAME
            with (
                patch.object(subprocess, "run", side_effect=lambda *args, **kwargs: cancelled.touch()) as run,
                patch.object(gvisor_lifecycle, "_adopt_detached_sentry"),
                patch.object(gvisor_lifecycle, "_sentry_pid", return_value=1234),
                patch.object(gvisor_lifecycle, "_check_limits"),
                patch.object(os, "waitpid", return_value=(0, 0)) as wait_for,
                self.assertRaises(socket_probe.FixtureCancelled),
            ):
                socket_probe.run_lifecycle(workdir, workdir / "alpha", Path("/sys/fs/cgroup/lab/alpha"))
            self.assertIn("create", run.call_args.args[0])
            run.assert_called_once()
            wait_for.assert_called_once_with(1234, os.WNOHANG)

    def test_sentry_wait_honors_cancel_marker_and_deadline(self):
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled), tempfile.TemporaryDirectory() as directory:
                marker = Path(directory) / socket_probe.CANCEL_NAME
                if cancelled:
                    marker.touch()
                args = (1234, socket_probe.RUN_SECONDS, lambda: socket_probe.reject_cancelled(marker))
                with (
                    patch.object(os, "waitpid", return_value=(0, 0)) as wait,
                    patch.object(gvisor_lifecycle.time, "monotonic", side_effect=[0, 1, 11]),
                    patch.object(gvisor_lifecycle.time, "sleep"),
                ):
                    if cancelled:
                        with self.assertRaises(socket_probe.FixtureCancelled):
                            gvisor_lifecycle.wait_for_sentry(*args)
                        wait.assert_not_called()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "Sentry exit deadline expired"):
                            gvisor_lifecycle.wait_for_sentry(*args)
                        wait.assert_called_once_with(1234, os.WNOHANG)

    def test_output_does_not_wait_for_eof_from_detached_runtime(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as stdout, os.fdopen(write_fd, "wb") as writer:
            writer.write(b"385\n")
            writer.flush()
            process = Mock(stdout=stdout, stderr=None, returncode=0, poll=Mock(return_value=0))
            self.assertEqual(socket_probe.read_pipes(process, 1), (b"385\n", b""))

    def test_guest_readiness_requires_the_stdout_marker(self):
        for data, ready in ((b"ready\n385\n", True), (b"385\n", False), (b"ready", False)):
            with self.subTest(data=data), pipe_with(data) as stdout, pipe_with(b"ready\n") as stderr:
                process = Mock(stdout=stdout, stderr=stderr, poll=Mock(return_value=0))
                signal = Mock()
                self.assertEqual(socket_probe.read_pipes(process, 1, on_ready=signal), (data, b"ready\n"))
                self.assertEqual(signal.call_count, int(ready))

    def test_oversize_output_stops_collection_for_either_stream(self):
        for primary, diagnostic in ((b"x" * 17, b""), (b"", b"x" * 17)):
            with (
                self.subTest(primary=bool(primary)),
                pipe_with(primary) as stdout,
                pipe_with(diagnostic) as stderr,
                patch.object(socket_probe, "OUTPUT_LIMIT", 16),
                self.assertRaisesRegex(SystemExit, "output limit exceeded"),
            ):
                process = Mock(stdout=stdout, stderr=stderr)
                process.poll.return_value = None
                cancel = Mock(exists=Mock(return_value=False))
                socket_probe.collect_output(process, cancel)

    def test_output_collection_stops_at_deadline(self):
        with (
            pipe_with(b"385\n") as stdout,
            pipe_with(b"") as stderr,
            patch.object(socket_probe.time, "monotonic", side_effect=[0, 11, 12, 13]),
            self.assertRaisesRegex(SystemExit, "Python fixture deadline expired"),
        ):
            process = Mock(stdout=stdout, stderr=stderr, returncode=0)
            process.poll.side_effect = [None, 0, 0]
            cancel = Mock(exists=Mock(return_value=False))
            socket_probe.collect_output(process, cancel)

    def test_output_collection_cancels_with_an_open_pipe(self):
        read_fd, write_fd = os.pipe()
        with (
            os.fdopen(read_fd, "rb") as stdout,
            os.fdopen(write_fd, "wb"),
            patch.object(socket_probe.time, "monotonic", side_effect=[0, 1, 11]),
            self.assertRaises(socket_probe.FixtureCancelled),
        ):
            process = Mock(stdout=stdout, stderr=None, poll=Mock(return_value=None))
            marker = Mock(exists=Mock(return_value=True))
            socket_probe.collect_output(process, marker)

    def test_collector_checks_cancel_marker_again_after_launcher_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / socket_probe.CANCEL_NAME

            def read(*args, on_tick, **kwargs):
                on_tick()
                marker.touch()
                return b"", b"launcher saw cancellation first"

            with (
                patch.object(socket_probe, "read_pipes", side_effect=read),
                self.assertRaises(socket_probe.FixtureCancelled),
            ):
                socket_probe.collect_output(Mock(returncode=1), marker)

    def test_inner_result_follows_successful_teardown(self):
        cases = (
            (None, True, b"385\n"),
            (None, False, None),
            (socket_probe.FixtureCancelled(), True, b"cancelled\n"),
            (SystemExit("Python fixture deadline expired"), True, None),
        )
        for collection_error, cleanup_ok, payload in cases:
            with self.subTest(cleanup_ok=cleanup_ok, error=collection_error), tempfile.TemporaryDirectory(
                prefix="omnichat-gvisor-fixtures-",
            ) as directory:
                workdir = Path(directory)
                unit = MagicMock()
                controllers = unit.__truediv__.return_value
                controllers.read_text.return_value = "cpu memory pids\n"
                group = workdir / "unit" / "alpha"
                process = Mock()
                stdout = Mock()

                def cleanup(*args, **kwargs):
                    stdout.buffer.write.assert_not_called()
                    if not cleanup_ok:
                        raise SystemExit("fixture teardown failed")

                with (
                    patch.object(probe, "delegated_unit", return_value=unit),
                    patch.object(probe, "allocate_group", return_value=group),
                    patch.object(socket_probe.subprocess, "Popen", return_value=process),
                    patch.object(socket_probe, "collect_output", return_value=b"385\n", side_effect=collection_error),
                    patch.object(probe, "cleanup_fixture", side_effect=cleanup) as teardown,
                    patch.object(socket_probe.sys, "stdout", stdout),
                    patch("builtins.print"),
                ):
                    if payload is not None:
                        socket_probe.run_inside(workdir)
                        stdout.buffer.write.assert_called_once_with(payload)
                    else:
                        error = "fixture teardown failed" if not cleanup_ok else str(collection_error)
                        with self.assertRaisesRegex(SystemExit, error):
                            socket_probe.run_inside(workdir)
                        stdout.buffer.write.assert_not_called()
                teardown.assert_called_once_with(workdir / "concurrent", "alpha", group, process, drain=False)
                controllers.write_text.assert_called_once_with("+cpu +memory +pids\n")

    def test_socket_reply_requires_success_and_removed_work_directory(self):
        cleanup_line = b"alpha cgroup empty\n"
        cases = (
            ((0, cleanup_line + b"385\n", False), None, True),
            ((1, cleanup_line + b"385\n", False), "failed in the runner", False),
            ((0, b"wrong cleanup marker\n385\n", False), "Unexpected fixture result or teardown", False),
            ((0, b"385\n", False), "Unexpected fixture result or teardown", False),
            ((0, cleanup_line + b"386\n", False), "Unexpected fixture result or teardown", False),
            ((0, cleanup_line + b"385\nextra\n", False), "Unexpected fixture result or teardown", False),
            ((0, cleanup_line + b"385\n", True), None, False),
            ((0, cleanup_line + b"cancelled\n", True), None, False),
            ((0, b"cancelled\n", True), "Unexpected fixture result or teardown", False),
            (None, None, False),
        )
        for result, error, reply_expected in cases:
            with self.subTest(result=result):
                listener, connection = MagicMock(), MagicMock()
                listener.__enter__.return_value = listener
                connection.__enter__.return_value = connection
                listener.accept.return_value = connection, None
                request = fixture_ipc.FixtureRequest("f" * 32, 2)
                lab = Mock()
                lab.stat.return_value.st_uid = 1000
                directories = []

                def run_rootless(client, directory, runner, deadline, *, name, on_ready):
                    self.assertIs(client, connection)
                    self.assertEqual(deadline, request.admit_before_ns)
                    self.assertEqual(name, "alpha")
                    self.assertIsNone(on_ready)
                    self.assertTrue(directory.is_dir())
                    directories.append(directory)
                    return result

                def send(frame):
                    self.assertFalse(directories[0].exists())
                    size, = struct.unpack("!I", frame[:4])
                    self.assertEqual(size, len(frame[4:]))
                    self.assertEqual(json.loads(frame[4:]),
                                     {"run_id": request.run_id, "status": "ok", "stdout": "385"})

                connection.sendall.side_effect = send
                with (
                    patch.object(socket_probe, "LAB", lab),
                    patch.object(socket_probe, "check_context",
                                 return_value=SimpleNamespace(pw_uid=1001, pw_dir="/lab-runner")),
                    patch.object(probe, "delegated_unit"),
                    patch.object(probe, "verify_runtime"),
                    patch.object(socket_probe, "verify_image"),
                    patch.object(socket_probe, "fixture_ipc", fixture_ipc, create=True),
                    patch.object(fixture_ipc, "read_fixture_request", return_value=request) as read,
                    patch.object(socket_probe.os, "umask"),
                    patch.object(socket_probe.socket, "socket", return_value=listener),
                    patch.object(socket_probe, "run_rootless", side_effect=run_rootless),
                    patch.object(socket_probe.subprocess, "run"),
                    patch("builtins.print"),
                ):
                    if error:
                        with self.assertRaisesRegex(SystemExit, error):
                            socket_probe.serve()
                    else:
                        socket_probe.serve()
                    if reply_expected:
                        connection.sendall.assert_called_once()
                    else:
                        connection.sendall.assert_not_called()
                read.assert_called_once_with(connection, app_uid=1000)
                self.assertEqual(len(directories), 1)
                self.assertFalse(directories[0].exists())

    def test_disconnect_before_admission_never_launches_rootlesskit(self):
        client, server = socket.socketpair()
        client.close()
        with server, tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            with patch.object(subprocess, "Popen") as launch:
                self.assertIsNone(socket_probe.run_rootless(server, workdir, None, 1))
            launch.assert_not_called()
            self.assertTrue((workdir / socket_probe.CANCEL_NAME).exists())

    def test_disconnect_mode_sends_readiness_before_teardown_and_no_cancelled_result(self):
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                request = fixture_ipc.FixtureRequest("f" * 32, 2)
                connection = Mock(recv=Mock(side_effect=BlockingIOError))
                frames = []
                directories = []

                def send(frame):
                    frames.append((json.loads(frame[4:]), directories[0].exists()))

                def run(_connection, directory, _runner, _deadline, *, name, on_ready):
                    directories.append(directory)
                    on_ready()
                    outcome = "cancelled" if cancelled else "385"
                    return 0, f"ready\n{name} cgroup empty\n{outcome}\n".encode(), cancelled

                connection.sendall.side_effect = send
                with (
                    patch.object(socket_probe, "fixture_ipc", fixture_ipc, create=True),
                    patch.object(fixture_ipc, "read_fixture_request", return_value=request),
                    patch.object(socket_probe, "run_rootless", side_effect=run),
                    patch("builtins.print"),
                ):
                    outcome = socket_probe.serve_connection(connection, None, 1000, "alpha", True)
                self.assertEqual(outcome, "cancelled" if cancelled else "ok")
                expected = [({"run_id": request.run_id, "status": "ready"}, True)]
                if not cancelled:
                    expected.append(({"run_id": request.run_id, "status": "ok", "stdout": "385"}, False))
                self.assertEqual(frames, expected)

    def test_external_hold_sends_no_ready_frame_and_rejects_late_stop(self):
        request = fixture_ipc.FixtureRequest("f" * 32, 2)
        for outcome, cancelled in (("385", False), ("cancelled", True), ("385", True)):
            client, server = socket.socketpair()
            with self.subTest(outcome=outcome, cancelled=cancelled), client, server:
                client.setblocking(False)
                server.setblocking(False)

                def run(_connection, _directory, _runner, _deadline, *, name, on_ready):
                    on_ready()
                    with self.assertRaises(BlockingIOError):
                        client.recv(1)
                    if cancelled:
                        client.close()
                    return 0, f"ready\n{name} cgroup empty\n{outcome}\n".encode(), cancelled

                with (
                    patch.object(socket_probe, "fixture_ipc", fixture_ipc, create=True),
                    patch.object(fixture_ipc, "read_fixture_request", return_value=request),
                    patch.object(socket_probe, "run_rootless", side_effect=run),
                    patch("builtins.print"),
                ):
                    if cancelled and outcome == "385":
                        with self.assertRaisesRegex(SystemExit, "finished before the external client stopped"):
                            socket_probe.serve_connection(server, None, 1000, hold=True, ready_reply=False)
                    else:
                        result = socket_probe.serve_connection(server, None, 1000, hold=True, ready_reply=False)
                        self.assertEqual(result, "cancelled" if cancelled else "ok")
                if not cancelled:
                    deadline = time.monotonic() + 1
                    size, = struct.unpack("!I", fixture_ipc._read_exact(client, 4, deadline))
                    self.assertEqual(json.loads(fixture_ipc._read_exact(client, size, deadline)),
                                     {"run_id": request.run_id, "status": "ok", "stdout": "385"})

    def test_external_cli_dispatches_to_the_selected_fixture(self):
        modules = {"fixture_ipc": fixture_ipc, "gvisor_lifecycle": gvisor_lifecycle, "probe": probe}
        for mode, hold in (("--external-client", False), ("--external-hold", True)):
            args = SimpleNamespace(flags=SimpleNamespace(isolated=1), argv=["probe.py", "--serve", mode])
            with (
                self.subTest(mode=mode),
                patch.object(socket_probe, "sys", args),
                patch.object(socket_probe, "fixture_ipc", fixture_ipc, create=True),
                patch.object(socket_probe, "load_lab_module", side_effect=lambda name, *, runner_mode: modules[name]) as load,
                patch.object(socket_probe, "serve") as serve,
            ):
                socket_probe.main()
                serve.assert_called_once_with(hold=hold, external=True)
                self.assertTrue(all(call.kwargs == {"runner_mode": True} for call in load.call_args_list))

    def test_watch_client_cancels_on_extra_bytes_or_socket_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / socket_probe.CANCEL_NAME
            client, server = socket.socketpair()
            with client, server:
                server.setblocking(False)
                client.sendall(b"x")
                socket_probe.watch_client(server, marker)
            self.assertTrue(marker.exists())
            marker.unlink()
            reset = Mock(recv=Mock(side_effect=ConnectionResetError))
            socket_probe.watch_client(reset, marker)
            self.assertTrue(marker.exists())

    def test_supervisor_failure_requests_cancellation_before_waiting(self):
        client, server = socket.socketpair()
        with client, server, tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            marker = workdir / socket_probe.CANCEL_NAME
            worker = Mock()
            worker.wait.side_effect = lambda **_: self.assertTrue(marker.exists())
            with (
                patch.object(subprocess, "Popen", return_value=worker),
                patch.object(socket_probe, "read_pipes", side_effect=SystemExit("outer collector failed")),
                patch.object(socket_probe.time, "monotonic_ns", return_value=1),
                self.assertRaisesRegex(SystemExit, "outer collector failed"),
            ):
                socket_probe.run_rootless(server, workdir, SimpleNamespace(pw_dir="/lab-runner"), 2)
            self.assertTrue(marker.exists())
            worker.wait.assert_called_once_with(timeout=3)
            worker.stdout.close.assert_called_once_with()

    def test_expired_admission_does_not_launch_rootlesskit(self):
        client, server = socket.socketpair()
        with client, server, tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(socket_probe.time, "monotonic_ns", return_value=2),
                patch.object(subprocess, "Popen") as launch,
                self.assertRaisesRegex(SystemExit, "Fixture admission expired"),
            ):
                socket_probe.run_rootless(server, Path(directory), None, 2)
            launch.assert_not_called()

    def test_running_client_disconnect_reaches_inner_supervisor(self):
        client, server = socket.socketpair()
        with client, server, tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            worker = Mock(returncode=0)

            def read(process, seconds, *, on_tick, on_ready):
                self.assertIs(process, worker)
                self.assertIsNone(on_ready)
                on_tick()
                self.assertFalse((workdir / socket_probe.CANCEL_NAME).exists())
                client.close()
                on_tick()
                with self.assertRaises(socket_probe.FixtureCancelled):
                    socket_probe.reject_cancelled(workdir / socket_probe.CANCEL_NAME)
                return b"alpha cgroup empty\ncancelled\n", b""

            with (
                patch.object(subprocess, "Popen", return_value=worker),
                patch.object(socket_probe, "read_pipes", side_effect=read),
                patch.object(socket_probe.time, "monotonic_ns", return_value=1),
            ):
                result = socket_probe.run_rootless(server, workdir, SimpleNamespace(pw_dir="/lab-runner"), 2)
            self.assertEqual(result, (0, b"alpha cgroup empty\ncancelled\n", True))

    def test_disconnect_probe_requires_beta_to_be_active_after_alpha_cleanup(self):
        for populated, alpha_result in ((True, "cancelled"), (False, "cancelled"), (True, "385")):
            with self.subTest(populated=populated, alpha_result=alpha_result), \
                    tempfile.TemporaryDirectory() as directory:
                unit = Path(directory)
                group = unit / "beta"
                group.mkdir()
                events = group / "cgroup.events"
                events.write_text(f"populated {int(populated)}\n")
                listener = Mock(accept=Mock(side_effect=[(MagicMock(), None), (MagicMock(), None)]))
                runner = object()

                def wait_for_beta():
                    events.unlink()
                    group.rmdir()
                    return "ok"

                with patch.object(socket_probe, "ThreadPoolExecutor") as executor, patch("builtins.print"):
                    pool = executor.return_value.__enter__.return_value
                    pool.submit.side_effect = [Mock(result=Mock(return_value=alpha_result)),
                                               Mock(result=Mock(side_effect=wait_for_beta))]
                    if alpha_result != "cancelled":
                        with self.assertRaisesRegex(SystemExit, "Alpha did not stop"):
                            socket_probe.serve_disconnect(listener, runner, 1000, unit)
                    elif not populated:
                        with self.assertRaisesRegex(SystemExit, "Beta was not still running"):
                            socket_probe.serve_disconnect(listener, runner, 1000, unit)
                    else:
                        socket_probe.serve_disconnect(listener, runner, 1000, unit)
                        self.assertFalse(group.exists())
                    self.assertEqual([call.args[2:] for call in pool.submit.call_args_list],
                                     [(runner, 1000, "alpha", True), (runner, 1000, "beta", True)])

    def test_import_loads_the_staged_module_not_an_existing_module(self):
        with tempfile.TemporaryDirectory() as directory:
            lab = Path(directory)
            source = lab / "fixture_ipc.py"
            source.write_text("SOURCE = 'staged'\n")
            with (
                patch.object(socket_probe, "LAB", lab),
                patch.dict(sys.modules, {"fixture_ipc": SimpleNamespace(SOURCE="other")}),
            ):
                module = socket_probe.load_lab_module("fixture_ipc", runner_mode=False)
                self.assertEqual(Path(module.__file__), source)
                self.assertEqual(module.SOURCE, "staged")
                with (
                    patch.object(os, "geteuid", return_value=source.stat().st_uid + 1),
                    patch.object(os, "access", side_effect=lambda path, _: path == source),
                    self.assertRaisesRegex(SystemExit, "Stage read-only lab files"),
                ):
                    socket_probe.load_lab_module("fixture_ipc", runner_mode=True)

    def test_failed_runtime_reports_exit_status_and_only_the_stderr_tail(self):
        with (
            pipe_with(b"do not log stdout\n") as stdout,
            pipe_with(b"drop this prefix\nloader failed\x1b\x00\n") as stderr,
            patch.object(socket_probe, "DIAGNOSTIC_LIMIT", 16),
            self.assertRaises(SystemExit) as failure,
        ):
            process = Mock(stdout=stdout, stderr=stderr, returncode=127)
            process.poll.return_value = 127
            cancel = Mock(exists=Mock(return_value=False))
            socket_probe.collect_output(process, cancel)
        self.assertEqual(str(failure.exception), "Python fixture exited with status 127\nloader failed")
