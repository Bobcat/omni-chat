from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from runner import fixed_profile, fixture_ipc, launcher, nested_runtime, recovery, status


RUN_ID = "a" * 32


class FixedLauncherTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.state, self.unit = root / "state", root / "unit"
        self.state.mkdir(mode=0o700)
        self.unit.mkdir()
        self.receipts = self.state / "settled"
        self.receipts.mkdir(mode=0o700)
        self.receipts.chmod(0o710)
        recovery.recover(self.state, self.unit, receipt_mode=0o710)
        self.enterContext(patch.object(launcher, "STATE", self.state))
        self.enterContext(patch.object(launcher, "UNIT", self.unit))
        self.enterContext(patch.object(fixture_ipc, "read_fixture_request",
                                       return_value=fixture_ipc.FixtureRequest(RUN_ID, 1)))

    def test_receipt_precedes_reply_and_a_settled_id_cannot_start_again(self):
        connection = Mock()

        def run(*_):
            self.assertTrue((self.state / "pending" / RUN_ID).is_file())
            self.assertFalse(recovery.is_settled(self.receipts, RUN_ID))
            return True

        def send(frame):
            self.assertTrue(recovery.is_settled(self.receipts, RUN_ID))
            self.assertEqual(struct.unpack("!I", frame[:4]), (len(frame[4:]),))
            self.assertEqual(json.loads(frame[4:]), {"run_id": RUN_ID, "status": "ok", "stdout": "385"})

        connection.sendall.side_effect = send
        with patch.object(launcher, "_run_job", side_effect=run) as job:
            launcher._serve(connection, Path("assets"), 1000)
            launcher._serve(connection, Path("assets"), 1000)
        job.assert_called_once()
        connection.sendall.assert_called_once()

    def test_failed_cleanup_never_replies_or_settles(self):
        connection = Mock()
        with (
            patch.object(launcher, "_run_job", return_value=True),
            patch.object(recovery, "settle_run", side_effect=RuntimeError("cleanup failed")),
            self.assertRaisesRegex(RuntimeError, "cleanup failed"),
        ):
            launcher._serve(connection, Path("assets"), 1000)
        connection.sendall.assert_not_called()
        self.assertTrue((self.state / "pending" / RUN_ID).is_file())
        self.assertFalse(recovery.is_settled(self.receipts, RUN_ID))

    def test_failed_job_settles_without_replying(self):
        connection = Mock()
        with patch.object(launcher, "_run_job", return_value=False):
            launcher._serve(connection, Path("assets"), 1000)
        self.assertTrue(recovery.is_settled(self.receipts, RUN_ID))
        connection.sendall.assert_not_called()

    def test_pre_admission_refusals_do_not_reserve_or_start(self):
        recovery.reserve(self.state, "b" * 32)
        recovery.recover(self.state, self.unit, receipt_mode=0o710)
        for reason, error, message in (
            ("expired", fixture_ipc.ExpiredFixtureRequest(RUN_ID), "deadline expired"),
            ("receipt_limit", None, "receipt limit reached"),
            (None, ValueError("unvalidated request contents"), "invalid peer or request"),
        ):
            connection = Mock()
            with (
                self.subTest(reason=reason),
                patch.object(fixture_ipc, "read_fixture_request", side_effect=error,
                             return_value=fixture_ipc.FixtureRequest(RUN_ID, 1)),
                patch.object(launcher, "_MAX_RECEIPTS", 1),
                patch.object(launcher, "_run_job") as job,
                redirect_stderr(StringIO()) as log,
            ):
                launcher._serve(connection, Path("assets"), 1000)
                job.assert_not_called()
                self.assertEqual(list((self.state / "pending").iterdir()), [])
                self.assertFalse(recovery.is_settled(self.receipts, RUN_ID))
                self.assertIn(message, log.getvalue())
                self.assertNotIn("unvalidated request contents", log.getvalue())
                if reason is None:
                    connection.sendall.assert_not_called()
                else:
                    connection.sendall.assert_called_once()
                    frame = connection.sendall.call_args.args[0]
                    self.assertEqual(struct.unpack("!I", frame[:4]), (len(frame[4:]),))
                    self.assertEqual(json.loads(frame[4:]),
                                     {"run_id": RUN_ID, "status": "not_admitted", "reason": reason})

    def test_expired_receipt_does_not_consume_admission_capacity(self):
        boot = b"b" * 16
        previous = "b" * 32
        recovery.reserve(self.state, previous)
        with patch.object(recovery, "_boot_id", return_value=boot):
            with patch.object(recovery.time, "monotonic_ns", return_value=1):
                recovery.recover(self.state, self.unit, receipt_mode=0o710)
            with (
                patch.object(recovery.time, "monotonic_ns", return_value=recovery._RECEIPT_AGE_NS + 1),
                patch.object(fixture_ipc, "read_python_request",
                             return_value=fixture_ipc.PythonRequest(RUN_ID, 1, b"print(385)")),
                patch.object(launcher, "_MAX_RECEIPTS", 1),
                patch.object(launcher, "_run_job", return_value={"status": "ok", "stdout": "385"}) as job,
                patch.object(launcher, "_reply") as reply,
            ):
                connection = Mock()
                launcher._serve(connection, Path("assets"), 1000, pilot=True)
                job.assert_called_once()
                reply.assert_called_once_with(connection, {"run_id": RUN_ID, "status": "ok", "stdout": "385"})
        self.assertFalse(recovery.is_settled(self.receipts, previous))
        self.assertTrue(recovery.is_settled(self.receipts, RUN_ID))

    def test_expired_or_disconnected_job_does_not_spawn(self):
        for index, (now, connected) in enumerate(((2, True), (0, False)), 1):
            client, server = socket.socketpair()
            if not connected:
                client.close()
            with (
                self.subTest(now=now, connected=connected), client, server,
                patch.object(launcher.time, "monotonic_ns", return_value=now),
                patch.object(launcher.subprocess, "Popen") as launch,
                redirect_stderr(StringIO()),
            ):
                request = fixture_ipc.FixtureRequest(str(index) * 32, 1)
                self.assertFalse(launcher._run_job(server, Path("assets"), request, 1000))
                launch.assert_not_called()

    def test_disconnected_job_marks_kills_and_reaps_live_child(self):
        process = Mock()
        process.poll.return_value = None
        marker = self.state / "runs" / RUN_ID / "cancelled"
        process.kill.side_effect = lambda: self.assertTrue(marker.is_file())
        client, server = socket.socketpair()

        def watch(*_, pilot_outcome):
            self.assertEqual(pilot_outcome, marker.with_name("guest-outcome"))
            script = marker.with_name("code.py")
            self.assertEqual(script.read_bytes(), b"print(385)")
            self.assertEqual(script.stat().st_mode & 0o777, 0o444)
            client.close()
            return False

        with (
            client, server,
            patch.object(launcher.time, "monotonic_ns", return_value=0),
            patch.object(launcher, "_account", return_value=SimpleNamespace(pw_dir="/runner")),
            patch.object(launcher.subprocess, "Popen", return_value=process) as launch,
            patch.object(launcher, "_watch", side_effect=watch),
            patch.object(os, "readlink", side_effect={"/proc/self/ns/mnt": "mnt:[100]",
                                                     "/proc/self/ns/pid": "pid:[200]"}.__getitem__),
        ):
            self.assertFalse(launcher._run_job(
                server, Path("assets"), fixture_ipc.PythonRequest(RUN_ID, 1, b"print(385)"), 1000
            ))
        self.assertEqual(launch.call_args.args[0][-3:], ["attach", RUN_ID, "python"])
        self.assertEqual(launch.call_args.kwargs["env"]["OMNICHAT_LAUNCHER_PID_NS"], "pid:[200]")
        process.kill.assert_called_once()
        process.wait.assert_called_once_with(timeout=3)
        process.stdout.close.assert_called_once()
        process.stderr.close.assert_called_once()

    def test_launcher_attaches_before_execing_rootlesskit_with_a_pid_namespace(self):
        assets = self.state / "assets"
        work = self.state / "runs" / RUN_ID
        work.mkdir(mode=0o700)
        group = self.unit / f"run-{RUN_ID}"
        group.mkdir()
        with (
            patch.object(launcher, "_assets", return_value=assets),
            patch.object(launcher, "_account", return_value=SimpleNamespace(pw_uid=1001)),
            patch.object(launcher, "_same_cgroup", return_value=True),
            patch.object(recovery, "require_private_directory"),
            patch.object(launcher.gvisor_lifecycle, "_check_limits"),
            patch.object(os, "geteuid", return_value=1001),
        ):
            for profile in ("fixed", "python", "mp3", "csv"):
                with self.subTest(profile=profile):
                    with (
                        patch.object(os, "execv", side_effect=OSError("test exec")) as execute,
                        self.assertRaisesRegex(OSError, "test exec"),
                    ):
                        launcher._child("attach", RUN_ID, profile)
                    self.assertEqual((group / "cgroup.procs").read_text(), "0\n")
                    args = [] if profile == "fixed" else [profile]
                    execute.assert_called_once_with("/usr/bin/rootlesskit", [
                        "/usr/bin/rootlesskit", f"--state-dir={work / 'namespace'}", "--pidns", "--",
                        *launcher._PYTHON, str(assets / "launcher.pyz"), "guest", RUN_ID, *args,
                    ])

    def test_guest_command_selects_only_the_profile_inputs(self):
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name="omnichat-runner")
        work = self.state / "runs" / RUN_ID
        work.mkdir(mode=0o700)
        (work / "input.csv").touch()
        inputs = {
            "fixed": (None, None, None, False),
            "python": (None, work / "code.py", None, True),
            "mp3": (work / "input.mp3", None, None, False),
            "csv": (None, work / "code.py", work / "input.csv", True),
        }
        env = {"OMNICHAT_RUNNER_APP_UID": "1000", "OMNICHAT_LAUNCHER_MOUNT_NS": "mnt:[100]",
               "OMNICHAT_LAUNCHER_PID_NS": "pid:[200]"}
        with (
            patch.object(launcher, "_assets", return_value=Path("assets")),
            patch.object(launcher, "_account", return_value=account),
            patch.object(launcher, "_same_cgroup", return_value=True),
            patch.object(recovery, "require_private_directory"),
            patch.object(launcher.gvisor_lifecycle, "_check_limits"),
            patch.object(os, "geteuid", return_value=0), patch.object(os, "getegid", return_value=0),
            patch.dict(os.environ, env),
            patch.object(launcher.pwd, "getpwuid", return_value=SimpleNamespace(pw_uid=1000, pw_gid=1000)),
            patch.object(launcher.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1002, pw_gid=1002)),
            patch.object(nested_runtime, "verify_outer_map"),
        ):
            for profile, expected in inputs.items():
                args = [] if profile == "fixed" else [profile]
                cli = SimpleNamespace(flags=SimpleNamespace(isolated=True), argv=["launcher", "guest", RUN_ID, *args])
                with (
                    self.subTest(profile=profile),
                    patch.object(launcher, "sys", cli),
                    patch.object(nested_runtime, "run") as run,
                ):
                    launcher.main()
                    run.assert_called_once()
                    options = run.call_args.kwargs
                    self.assertEqual((options["mp3"], options["code"], options["csv_input"],
                                      options["report_phase"] is not None), expected)

    def test_csv_job_spools_its_input_before_selecting_the_csv_profile(self):
        client, server = socket.socketpair()
        data = b"one,two\n1,2\n"
        request = fixture_ipc.CsvRequest(RUN_ID, launcher.time.monotonic_ns() + 1_000_000_000, b"fixed", len(data))
        work = self.state / "runs" / RUN_ID
        process = Mock()
        process.poll.return_value = 0

        def launch(command, **_):
            self.assertEqual(command[-3:], ["attach", RUN_ID, "csv"])
            self.assertEqual((work / "code.py").read_bytes(), request.code)
            self.assertEqual((work / "input.csv").read_bytes(), data)
            self.assertEqual((work / "input.csv").stat().st_mode & 0o777, 0o444)
            return process

        with (
            client, server,
            patch.object(launcher, "_account", return_value=SimpleNamespace(pw_dir="/runner")),
            patch.object(launcher.subprocess, "Popen", side_effect=launch) as start,
            patch.object(launcher, "_watch", return_value={"status": "ok", "stdout": "2 2\n"}),
        ):
            client.sendall(data)
            self.assertEqual(launcher._run_job(server, Path("assets"), request, 1000),
                             {"status": "ok", "stdout": "2 2\n"})
        start.assert_called_once()

    def test_bundle_contains_only_fixed_offline_non_root_fixture(self):
        assets = self.state / "assets"
        for name in fixed_profile.IMAGE_HASHES:
            source = assets / "image" / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"not executable test data")
        work = self.state / "work"
        work.mkdir(mode=0o700)
        previous = os.umask(0o077)
        try:
            fixed_profile.stage_bundle(assets, work)
        finally:
            os.umask(previous)
        config = json.loads((work / "config.json").read_text())
        self.assertTrue(config["root"]["readonly"])
        self.assertTrue(config["process"]["noNewPrivileges"])
        self.assertEqual(config["process"]["user"], {"uid": 65534, "gid": 65534})
        self.assertTrue(all(not caps for caps in config["process"]["capabilities"].values()))
        pilot = fixed_profile.runtime_command(assets, work, pilot=True)
        self.assertIn("--network=none", pilot)
        self.assertIn("--directfs=false", pilot)
        self.assertEqual([mount["destination"] for mount in config["mounts"]], ["/proc", "/tmp"])
        self.assertEqual((work / "rootfs/fixture.py").read_text(), fixed_profile.GUEST)

    def test_profile_rejects_runtime_that_cannot_execute(self):
        assets = self.state / "assets"
        runtime = assets / "runtime/runsc"
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b"not executable test data")
        with (
            patch.object(fixed_profile, "trusted_file"),
            self.assertRaisesRegex(RuntimeError, "Pinned fixture runtime is not executable: runsc"),
        ):
            fixed_profile.verify_assets(assets)

    def test_guest_output_and_local_diagnostics_are_separate(self):
        cases = ((0, b"ready\n385\n", ""), (1, b"ready\n", "exited with status 1"),
                 (0, b"ready\n386\n", "did not match"), (0, b"x" * 4097, "exceeded its output limit"))
        for returncode, output, error in cases:
            with self.subTest(error=error), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "output").write_bytes(output)
                (root / "diagnostics").write_bytes(b"first line to discard\n" + b"x" * 4096 + b"last line\x1b\n")
                with (
                    (root / "output").open("rb") as stdout,
                    (root / "diagnostics").open("rb") as stderr,
                    redirect_stderr(StringIO()) as log,
                    redirect_stdout(StringIO()),
                ):
                    connection, client = socket.socketpair()
                    with connection, client:
                        process = Mock(stdout=stdout, stderr=stderr, returncode=returncode)
                        process.poll.return_value = returncode
                        self.assertEqual(launcher._watch(connection, process), not error)
                if not error:
                    self.assertEqual(log.getvalue(), "")
                else:
                    self.assertIn(error, log.getvalue())
                    if returncode == 1:
                        self.assertIn("last line\n", log.getvalue())
                    self.assertNotIn("first line to discard", log.getvalue())
                    self.assertNotIn("\x1b", log.getvalue())

    def test_pilot_never_logs_diagnostics_or_accepts_invalid_output(self):
        private = b"fixture program details"
        for returncode, output, diagnostics, report, expected in (
            (0, b"333833500\n", private, None, {"status": "ok", "stdout": "333833500\n"}),
            (1, b"partial", private, None, {"status": "failed", "reason": "runtime_failed"}),
            (1, b"partial", private, b"failed", {"status": "failed", "reason": "failed"}),
            (1, b"partial", private, b"deadline", {"status": "failed", "reason": "deadline"}),
            (1, b"partial", private, b"deadline!", {"status": "failed", "reason": "runtime_failed"}),
            (0, b"x" * 4097, private, None, {"status": "failed", "reason": "output_limit"}),
            (0, b"123\n", private * 4096, None, {"status": "failed", "reason": "output_limit"}),
            (0, b"\xff", private, None, {"status": "failed", "reason": "invalid_output"}),
            (0, b"\x1b[0m", private, None, {"status": "failed", "reason": "invalid_output"}),
        ):
            with self.subTest(expected=expected), TemporaryDirectory() as directory:
                root = Path(directory) / RUN_ID
                root.mkdir()
                launcher._record_phase(root, nested_runtime.SetupPhase.VERIFY_GVISOR)
                (root / "out").write_bytes(output)
                (root / "err").write_bytes(diagnostics)
                outcome = root / "guest-outcome"
                if report is not None:
                    outcome.write_bytes(report)
                connection, client = socket.socketpair()
                with (
                    connection, client, (root / "out").open("rb") as stdout, (root / "err").open("rb") as stderr,
                    redirect_stderr(StringIO()) as log, redirect_stdout(StringIO()) as ready,
                ):
                    process = Mock(stdout=stdout, stderr=stderr, returncode=returncode)
                    process.poll.return_value = returncode
                    self.assertEqual(launcher._watch(connection, process, pilot_outcome=outcome), expected)
                self.assertNotIn(private.decode(), log.getvalue())
                self.assertNotIn("partial", log.getvalue())
                if expected["status"] == "failed":
                    self.assertIn(f"run_id={RUN_ID} phase=verify_gvisor reason={expected['reason']}", log.getvalue())
                else:
                    self.assertEqual(log.getvalue(), "")
                self.assertEqual(ready.getvalue(), "")

    def test_setup_phase_reader_rejects_unrecognized_content_and_symlinks(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            marker = work / launcher._SETUP_PHASE_FILE
            self.assertEqual(launcher._read_phase(work), "unknown")
            launcher._record_phase(work, nested_runtime.SetupPhase.ATTACH_CGROUP)
            launcher._record_phase(work, nested_runtime.SetupPhase.START_ROOTLESSKIT)
            self.assertEqual(launcher._read_phase(work), "start_rootlesskit")
            marker.write_bytes(b"verify_gvisor\nprivate guest text")
            self.assertEqual(launcher._read_phase(work), "unknown")
            marker.rename(work / "data")
            marker.symlink_to(work / "data")
            self.assertEqual(launcher._read_phase(work), "unknown")

    def test_setup_phase_write_failure_does_not_stop_the_job(self):
        with TemporaryDirectory() as directory, patch.object(Path, "open", side_effect=PermissionError):
            launcher._record_phase(Path(directory), nested_runtime.SetupPhase.START_ROOTLESSKIT)
            self.assertEqual(launcher._read_phase(Path(directory)), "unknown")

    def test_pilot_replies_only_after_cleanup_and_refuses_a_replayed_run_id(self):
        request = fixture_ipc.PythonRequest(RUN_ID, 1, b"print(333833500)")
        def verify_reply(_, payload):
            self.assertFalse((self.state / "pending" / RUN_ID).exists())
            self.assertTrue(recovery.is_settled(self.receipts, RUN_ID))
            self.assertEqual(payload, {"run_id": RUN_ID, "status": "ok", "stdout": "333833500\n"})

        conn = Mock()
        with (
            patch.object(fixture_ipc, "read_python_request", return_value=request) as read,
            patch.object(launcher, "_run_job", return_value={"status": "ok", "stdout": "333833500\n"}) as run,
            patch.object(launcher, "_reply", side_effect=verify_reply) as reply,
            redirect_stderr(StringIO()),
            redirect_stdout(StringIO()) as log,
        ):
            launcher._serve(conn, Path("assets"), 1000, pilot=True)
            launcher._serve(conn, Path("assets"), 1000, pilot=True)
        run.assert_called_once_with(conn, Path("assets"), request, 1000)
        self.assertEqual(read.call_count, 2)
        reply.assert_called_once()
        self.assertRegex(log.getvalue(), rf"Python job settled run_id={RUN_ID} status=ok elapsed_ms=\d+")
        self.assertNotIn("333833500", log.getvalue())

    def test_watch_stops_on_client_eof_even_with_output_available(self):
        client, server = socket.socketpair()
        client.close()
        with (
            server, open(os.devnull, "rb") as pipe,
            patch.object(launcher.time, "monotonic", side_effect=[0, 0, launcher._RUN_TIME]),
            patch.object(launcher.os, "read") as read,
        ):
            process = Mock(stdout=pipe, stderr=pipe)
            process.poll.return_value = None
            self.assertFalse(launcher._watch(server, process))
            read.assert_not_called()

    def test_watch_stops_at_its_deadline(self):
        client, server = socket.socketpair()
        with (
            client, server,
            patch.object(launcher.time, "monotonic", side_effect=[0, launcher._RUN_TIME]),
            patch.object(launcher.select, "select") as wait,
            redirect_stderr(StringIO()) as log,
        ):
            self.assertFalse(launcher._watch(server, Mock()))
            self.assertIn("exceeded its deadline", log.getvalue())
            wait.assert_not_called()


class FixedServiceStartupTests(unittest.TestCase):
    def test_mp3_startup_requires_trusted_pinned_parser(self):
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        env = {"OMNICHAT_RUNNER_APP_UID": "1000", "STATE_DIRECTORY": str(launcher.STATE),
               "RUNTIME_DIRECTORY": str(launcher.RUNTIME), "OMNICHAT_MP3_INSPECTION": "1"}
        for reason in ("ownership", "hash"):
            with self.subTest(reason=reason), TemporaryDirectory() as directory:
                assets = Path(directory)
                parser = assets / "ffprobe"
                parser.write_bytes(b"not the pinned parser")
                error = "untrusted ownership" if reason == "ownership" else "Pinned ffprobe asset does not match"
                with (
                    patch.object(launcher, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=True), argv=["launcher"])),
                    patch.dict(os.environ, env, clear=True),
                    patch.object(launcher, "_account", return_value=account),
                    patch.object(launcher.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1002)),
                    patch.object(launcher.pwd, "getpwuid"),
                    patch.object(os, "geteuid", return_value=1001), patch.object(os, "getegid", return_value=1001),
                    patch.object(os, "getgroups", return_value=[1001]),
                    patch.object(launcher, "_verified_unit"), patch.object(launcher, "_assets", return_value=assets),
                    patch.object(fixed_profile, "verify_assets"),
                    patch.object(fixed_profile, "trusted_file",
                                 side_effect=RuntimeError(error) if reason == "ownership" else None) as trust,
                    patch.object(os, "readlink", return_value="private"),
                    patch.object(socket, "if_nameindex", return_value=[(1, "lo")]),
                    patch.object(Path, "read_text", return_value="host\n"),
                    patch.object(os, "umask"),
                    patch.object(recovery, "locked_state", side_effect=AssertionError("Runner accepted parser")),
                    self.assertRaisesRegex(RuntimeError, error),
                ):
                    launcher.main()
                trust.assert_called_once_with(parser)

    def test_launcher_refuses_shared_accounts_unverified_assets_and_network(self):
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        cases = ((1001, False, "private", ["lo"], "separate accounts"),
                 (1000, True, "private", ["lo"], "invalid assets"),
                 (1000, False, "host", ["lo"], "private network"),
                 (1000, False, "private", ["lo", "eth0"], "private network"))
        for app_uid, invalid, network, interfaces, error in cases:
            env = {"OMNICHAT_RUNNER_APP_UID": str(app_uid), "STATE_DIRECTORY": str(launcher.STATE),
                   "RUNTIME_DIRECTORY": str(launcher.RUNTIME)}
            with (
                self.subTest(error=error, network=network, interfaces=interfaces),
                patch.object(launcher, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=True), argv=["launcher"])),
                patch.dict(os.environ, env, clear=True),
                patch.object(launcher, "_account", return_value=account),
                patch.object(launcher.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1002)),
                patch.object(launcher.pwd, "getpwuid"),
                patch.object(os, "geteuid", return_value=1001), patch.object(os, "getegid", return_value=1001),
                patch.object(os, "getgroups", return_value=[1001]),
                patch.object(launcher, "_verified_unit"), patch.object(launcher, "_assets", return_value=Path("assets")),
                patch.object(fixed_profile, "verify_assets", side_effect=RuntimeError("invalid assets") if invalid else None),
                patch.object(os, "readlink", return_value=network),
                patch.object(socket, "if_nameindex", return_value=list(enumerate(interfaces))),
                patch.object(Path, "read_text", return_value="host\n"),
                patch.object(recovery, "locked_state") as lock,
                self.assertRaisesRegex(RuntimeError, error),
            ):
                launcher.main()
            lock.assert_not_called()

    def test_launcher_refuses_invalid_receipts_before_opening_sockets(self):
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        env = {"OMNICHAT_RUNNER_APP_UID": "1000", "STATE_DIRECTORY": str(launcher.STATE),
               "RUNTIME_DIRECTORY": str(launcher.RUNTIME)}
        receipt_dir = Path("/receipt-test")
        for module, name, value in (
            (launcher, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=True), argv=["launcher"])),
            (launcher.pwd, "getpwnam", Mock(return_value=SimpleNamespace(pw_uid=1002))),
            (launcher.pwd, "getpwuid", Mock()),
            (launcher, "_account", Mock(return_value=account)),
            (os, "geteuid", Mock(return_value=1001)),
            (os, "getegid", Mock(return_value=1001)),
            (os, "getgroups", Mock(return_value=[1001])),
            (os, "readlink", Mock(return_value="private")),
            (os, "umask", Mock()),
            (launcher, "_verified_unit", Mock()),
            (launcher, "_assets", Mock(return_value=Path("assets"))),
            (fixed_profile, "verify_assets", Mock()),
            (socket, "if_nameindex", Mock(return_value=[(1, "lo")])),
            (Path, "read_text", Mock(return_value="host\n")),
        ):
            self.enterContext(patch.object(module, name, new=value))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(recovery, "locked_state"))
        with (
            patch.object(recovery, "recover", return_value=receipt_dir),
            patch.object(recovery, "prune_settled", side_effect=RuntimeError("Invalid settled receipt")) as prune,
            patch.object(launcher, "status_listener") as socket_open,
            patch.object(Path, "write_text", side_effect=AssertionError("Runner modified a cgroup")),
            self.assertRaisesRegex(RuntimeError, "Invalid settled receipt"),
        ):
            launcher.main()
        prune.assert_called_once_with(receipt_dir)
        socket_open.assert_not_called()

    def test_guest_refuses_an_unexpected_host_uid_or_gid(self):
        account = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name="omnichat-runner")
        for invalid in ("uid_map", "gid_map"):
            def read(path):
                if path.name.startswith("sub"):
                    return "omnichat-runner:100000:65536\n"
                if path.name == "passwd":
                    return "omnichat-runner:x:1001:1001::/:/usr/sbin/nologin\n"
                return f"0 {1000 if path.name == invalid else 1001} 1\n1 100000 65536\n"

            with (
                self.subTest(invalid=invalid),
                patch.object(launcher, "_assets", return_value=Path("assets")),
                patch.object(launcher, "_account", return_value=account),
                patch.object(launcher, "_same_cgroup", return_value=True),
                patch.object(recovery, "require_private_directory"),
                patch.object(launcher.gvisor_lifecycle, "_check_limits"),
                patch.object(os, "geteuid", return_value=0), patch.object(os, "getegid", return_value=0),
                patch.dict(os.environ, {"OMNICHAT_RUNNER_APP_UID": "1000"}),
                patch.object(launcher.pwd, "getpwuid", return_value=SimpleNamespace(pw_uid=1000, pw_gid=1000)),
                patch.object(launcher.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1002, pw_gid=1002)),
                patch.object(Path, "read_text", autospec=True, side_effect=read),
                patch.object(launcher.nested_runtime, "run") as nested,
                self.assertRaisesRegex(RuntimeError, "Unexpected rootless UID or GID mapping"),
            ):
                launcher._child("guest", RUN_ID)
            nested.assert_not_called()

    def test_status_checks_its_account_privileges_and_receipt_mount(self):
        accounts = {"omnichat-runner": SimpleNamespace(pw_uid=1001, pw_gid=1001),
                    "omnichat-status": SimpleNamespace(pw_uid=1002, pw_gid=1002)}
        cases = ((1002, 1, os.ST_RDONLY, "restricted systemd unit"),
                 (1000, 0, os.ST_RDONLY, "restricted systemd unit"),
                 (1000, 1, 0, "read-only launcher receipt mount"),
                 (1000, 1, os.ST_RDONLY, None))
        for app_uid, no_new_privs, flags, error in cases:
            listener = Mock()
            connection = MagicMock()
            listener.accept.side_effect = [(connection, ""), OSError("end of test")]
            env = {"OMNICHAT_RUNNER_APP_UID": str(app_uid), "RUNTIME_DIRECTORY": str(status.RUNTIME)}
            stop = self.assertRaisesRegex(SystemExit, error) if error else self.assertRaisesRegex(OSError, "end of test")
            with (
                self.subTest(error=error, app_uid=app_uid, no_new_privs=no_new_privs),
                patch.object(status, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=True), argv=["status"])),
                patch.dict(os.environ, env, clear=True),
                patch.object(status.pwd, "getpwnam", side_effect=accounts.__getitem__),
                patch.object(status.pwd, "getpwuid"),
                patch.object(os, "geteuid", return_value=1002), patch.object(os, "getegid", return_value=1002),
                patch.object(os, "getgroups", return_value=[1002]), patch.object(os, "umask"),
                patch.object(Path, "read_text", return_value=f"NoNewPrivs:\t{no_new_privs}\n"),
                patch.object(Path, "lstat", return_value=SimpleNamespace(st_uid=1001, st_mode=0o40710)),
                patch.object(os, "statvfs", return_value=SimpleNamespace(f_flag=flags)),
                patch.object(os, "access", return_value=True),
                patch.object(status, "status_listener", return_value=nullcontext(listener)) as serve,
                patch.object(status, "handle_status") as handle,
            ):
                with stop:
                    status.main()
                if error:
                    serve.assert_not_called()
                else:
                    handle.assert_called_once_with(connection, status.RUNTIME / "receipts", 1000, owner_uid=1001)
