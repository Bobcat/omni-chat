import hashlib
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch


@unittest.skipUnless(sys.platform == "linux", "The runner probe targets Linux")
class SandboxProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).parent / "sandbox" / "probe.py"
        module = importlib.util.spec_from_file_location("sandbox_probe", source)
        cls.probe = importlib.util.module_from_spec(module)
        module.loader.exec_module(cls.probe)

    def test_absent_runtime_fails_without_executing_anything(self):
        with tempfile.TemporaryDirectory() as workdir, patch.object(subprocess, "check_output") as launch:
            with self.assertRaisesRegex(SystemExit, "gVisor unavailable"):
                self.probe.verify_runtime(Path(workdir) / "missing-runsc")
        launch.assert_not_called()

    def test_wrong_version_fails_without_using_another_runtime(self):
        with tempfile.TemporaryDirectory() as workdir:
            fake = Path(workdir) / "runsc"
            fake.write_bytes(b"fixture")
            fake.chmod(0o700)
            pinned = {"runsc": hashlib.sha256(b"fixture").hexdigest()}
            with (patch.object(self.probe, "RUNTIME_SHA256", pinned),
                  patch.object(subprocess, "check_output", return_value="runsc version unknown\n") as launch):
                with self.assertRaisesRegex(SystemExit, "Unexpected gVisor build"):
                    self.probe.verify_runtime(fake)
        launch.assert_called_once_with([fake, "--version"], stdin=subprocess.DEVNULL, text=True, timeout=4)

    def test_wrong_digest_prevents_version_execution(self):
        with tempfile.TemporaryDirectory() as workdir, patch.object(subprocess, "check_output") as launch:
            fake = Path(workdir) / "runsc"
            fake.write_bytes(b"not the pinned runtime")
            fake.chmod(0o700)
            with self.assertRaisesRegex(SystemExit, "Unexpected runtime digest"):
                self.probe.verify_runtime(fake)
        launch.assert_not_called()

    def test_inner_root_never_maps_to_host_root(self):
        allowed = [(165536, 231072)]
        self.assertTrue(self.probe.has_root_mapping("0 1001 1\n1 165536 65536\n", 1001, allowed))
        for mapping in ("0 0 4294967295\n", "0 1001 1\n1 0 1\n", "0 1000 1\n",
                        "0 1001 1\n", "0 1001 1\n1 1000 1\n", "0 1001 1\n1 165536 65537\n"):
            with self.subTest(mapping=mapping):
                self.assertFalse(self.probe.has_root_mapping(mapping, 1001, allowed))

    def test_fixture_has_only_fixed_mounts_and_no_privileges(self):
        workdir = Path("/tmp/omnichat-gvisor-fixtures-test/concurrent")
        spec = self.probe.fixture_spec(workdir, "alpha", 30001)
        self.assertEqual(spec["root"], {"path": "rootfs", "readonly": True})
        self.assertEqual(spec["process"]["user"], {"uid": 65534, "gid": 65534})
        self.assertTrue(spec["process"]["noNewPrivileges"])
        self.assertFalse(any(spec["process"]["capabilities"].values()))
        self.assertEqual([mount["destination"] for mount in spec["mounts"]], ["/proc", "/tmp"])
        self.assertIn("size=256k", spec["mounts"][1]["options"])
        self.assertNotIn("hooks", spec)
        command = self.probe.runtime_command(workdir)
        self.assertEqual(command[0], str(self.probe.RUNSC))
        self.assertIn("--network=none", command)

    def test_unknown_fixture_or_network_target_is_rejected(self):
        workdir = Path("/tmp/omnichat-gvisor-fixtures-test/concurrent")
        with self.assertRaisesRegex(SystemExit, "Unexpected fixture input"):
            self.probe.fixture_spec(workdir, "../custom", 30001)
        with self.assertRaisesRegex(SystemExit, "Unexpected fixture input"):
            self.probe.fixture_spec(workdir, "alpha", 22)

    def test_wrong_hard_limit_fails(self):
        for limit in ("memory.max", "memory.swap.max"):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as workdir:
                group = Path(workdir)
                (group / limit).write_text("max\n")
                with self.assertRaisesRegex(SystemExit, f"Unexpected {limit}"):
                    self.probe.check_limits(group, {limit: self.probe.RUN_LIMITS[limit]})

    def test_launch_requires_limits_membership_and_runtime_verification(self):
        cases = {
            "wrong_limit": "Unexpected cpu.max",
            "wrong_membership": "Launcher did not enter",
            "wrong_runtime": "Unexpected runtime digest",
            "success": None,
        }
        for scenario, error in cases.items():
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as workdir:
                unit = Path(workdir)
                group = unit / "alpha"
                group.mkdir()
                stage = unit / "concurrent"
                stage.mkdir()
                for setting, value in self.probe.RUN_LIMITS.items():
                    (group / setting).write_text(value)
                if scenario == "wrong_limit":
                    (group / "cpu.max").write_text("max 100000")
                with (
                    patch.object(self.probe, "verify_workdir"),
                    patch.object(self.probe, "delegated_unit", return_value=unit),
                    patch.object(self.probe, "current_cgroup",
                                 return_value=unit if scenario == "wrong_membership" else group),
                    patch.object(self.probe, "verify_runtime") as verify,
                    patch.object(self.probe, "prepare_bundle", return_value=stage / "alpha"),
                    patch.object(self.probe.os, "execv") as launch,
                ):
                    if scenario == "wrong_runtime":
                        verify.side_effect = SystemExit(error)
                    if error:
                        with self.assertRaisesRegex(SystemExit, error):
                            self.probe.enter_group_and_launch(stage, "alpha", 30001)
                        launch.assert_not_called()
                    else:
                        def assert_before_exec(executable, args):
                            self.assertEqual((group / "cgroup.procs").read_text(), "0\n")
                            verify.assert_called_once_with(self.probe.RUNSC)
                            command = self.probe.runtime_command(stage)
                            self.assertEqual(executable, command[0])
                            self.assertEqual(args[:len(command)], command)
                        launch.side_effect = assert_before_exec
                        self.probe.enter_group_and_launch(stage, "alpha", 30001)
                        launch.assert_called_once()

    def test_main_refuses_unsafe_context_before_bootstrap(self):
        cases = [
            (False, 1001, [1001], "net:[2]", "python3 -I"),
            (True, 0, [], "net:[2]", "not root"),
            (True, 1001, [100, 1001], "net:[2]", "Unexpected runner group"),
            (True, 1001, [1001], "net:[1]", "private network"),
        ]
        runner = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        with tempfile.TemporaryDirectory() as lab:
            (Path(lab) / "host-net.txt").write_text("net:[1]\n")
            for isolated, uid, groups, net, error in cases:
                with (
                    self.subTest(error=error),
                    patch.object(self.probe.sys, "flags", SimpleNamespace(isolated=isolated)),
                    patch.object(self.probe.sys, "argv", ["probe.py"]),
                    patch.object(self.probe.pwd, "getpwnam", return_value=runner),
                    patch.object(self.probe.os, "geteuid", return_value=uid),
                    patch.object(self.probe.os, "getegid", return_value=1001),
                    patch.object(self.probe.os, "getgroups", return_value=groups),
                    patch.object(self.probe.os, "readlink", return_value=net),
                    patch.object(self.probe, "verify_operator_files"),
                    patch.object(self.probe, "LAB", Path(lab)),
                    patch.object(subprocess, "run") as launch,
                ):
                    with self.assertRaisesRegex(SystemExit, error):
                        self.probe.main()
                    launch.assert_not_called()

    def test_sentry_must_be_in_its_own_cgroup(self):
        process = Mock()
        process.poll.return_value = None
        with tempfile.TemporaryDirectory() as workdir:
            pidfile = Path(workdir) / "sentry.pid"
            pidfile.touch()
            group = Path("/sys/fs/cgroup/lab/alpha")

            def read_fixture(path):
                if path == pidfile:
                    return "123"
                self.assertEqual(path, Path("/proc/123/cgroup"))
                return "0::/lab/alpha\n"

            with patch.object(Path, "read_text", autospec=True, side_effect=read_fixture):
                self.probe.verify_sentry_group(process, pidfile, group)
                with self.assertRaisesRegex(SystemExit, "gVisor process outside its cgroup"):
                    self.probe.verify_sentry_group(process, pidfile, group.with_name("beta"))

    def test_timeout_targets_only_that_fixture(self):
        self.check_cleanup()

    def test_sentry_inspection_refuses_missing_or_invalid_pid_and_exited_launcher(self):
        cases = (
            (None, None, "no gVisor process to inspect"),
            ("0\n", None, "no gVisor process to inspect"),
            (None, 1, "stopped before inspection: launcher failed"),
        )
        for contents, status, error in cases:
            with self.subTest(contents=contents, status=status), tempfile.TemporaryDirectory() as workdir:
                pidfile = Path(workdir) / "sentry.pid"
                if contents is not None:
                    pidfile.write_text(contents)
                process = Mock(poll=Mock(return_value=status), communicate=Mock(return_value=("", "launcher failed")))
                with (
                    patch.object(self.probe.time, "monotonic", side_effect=[0, 1, 9]),
                    patch.object(self.probe.time, "sleep"),
                    self.assertRaisesRegex(SystemExit, error),
                ):
                    self.probe.verify_sentry_group(process, pidfile, Path("/sys/fs/cgroup/lab/alpha"))

    def test_sibling_success_requires_confirmed_timeout_cleanup(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed), tempfile.TemporaryDirectory() as directory:
                workdir = Path(directory) / "timeout"
                input_dir = workdir / "beta" / "rootfs" / "input"
                input_dir.mkdir(parents=True)
                (input_dir / "beta").write_text("beta\n")
                process = Mock(returncode=0, communicate=Mock(return_value=("PASS beta\nfixture kernel\n", "")))
                stopped = Mock(is_set=Mock(return_value=confirmed))
                group = Path("/sys/fs/cgroup/lab/beta")
                with (
                    patch.object(self.probe, "delegated_unit"),
                    patch.object(self.probe, "allocate_group", return_value=group),
                    patch.object(self.probe, "verify_sentry_group"),
                    patch.object(self.probe, "cleanup_fixture") as cleanup,
                    patch.object(subprocess, "Popen", return_value=process),
                    patch("builtins.print") as output,
                ):
                    if confirmed:
                        self.probe.run_fixture(workdir, "beta", 30001, Mock(), stopped)
                        output.assert_called_once_with(
                            "PASS beta with separate verified cgroup (fixture kernel)", flush=True,
                        )
                    else:
                        with self.assertRaisesRegex(SystemExit, "Sibling finished before the timeout cleanup"):
                            self.probe.run_fixture(workdir, "beta", 30001, Mock(), stopped)
                        output.assert_not_called()
                cleanup.assert_called_once_with(workdir, "beta", group, process)
                stopped.set.assert_not_called()

    def test_uncertain_cleanup_preserves_cgroup(self):
        self.check_cleanup(events="populated 1")

    def test_failed_runtime_delete_happens_after_the_group_is_killed(self):
        self.check_cleanup(delete_ok=False)

    def test_missing_pidfile_still_stops_the_launcher_and_group(self):
        self.check_cleanup(startup_error=True)

    def test_reap_timeout_still_kills_cgroup_but_does_not_confirm_cleanup(self):
        self.check_cleanup(reap_timeout=True)

    def test_cleanup_failure_does_not_hide_inspection_failure(self):
        self.check_cleanup(startup_error=True, delete_ok=False)

    def check_cleanup(self, events="populated 0", delete_ok=True, startup_error=False, reap_timeout=False):
        order = []
        group = MagicMock(spec=Path)
        kill_file = Mock()
        kill_file.write_text.side_effect = lambda _: order.append("kill cgroup")
        paths = {
            "cgroup.kill": kill_file,
            "cgroup.events": Mock(read_text=Mock(return_value=events + "\n")),
            "memory.peak": Mock(is_file=Mock(return_value=False)),
            "pids.peak": Mock(is_file=Mock(return_value=False)),
        }
        group.__truediv__.side_effect = paths.__getitem__
        process = Mock()
        process.poll.return_value = None
        process.kill.side_effect = lambda: order.append("kill launcher")

        def reap_launcher(*, timeout):
            order.append("reap launcher")
            if reap_timeout:
                raise subprocess.TimeoutExpired("launcher", timeout)

        process.wait.side_effect = reap_launcher
        process.communicate.side_effect = [
            *([] if startup_error else [subprocess.TimeoutExpired("runsc", 0.4)]),
            ("", ""),
        ]
        barrier = Mock()
        stopped = Mock()
        workdir = Path("/tmp/omnichat-gvisor-fixtures-test/timeout")

        def finish_state(*_, **__):
            order.append("delete runtime state")
            return subprocess.CompletedProcess([], 0 if delete_ok else 1, "", "")

        with (
            patch.object(self.probe, "delegated_unit"),
            patch.object(self.probe, "allocate_group", return_value=group),
            patch.object(self.probe, "verify_sentry_group") as verify_sentry,
            patch.object(subprocess, "Popen", return_value=process) as launch,
            patch.object(subprocess, "run", side_effect=finish_state) as delete,
            patch.object(self.probe.time, "monotonic", side_effect=[0, 2]),
            patch("builtins.print") as output,
        ):
            if startup_error:
                verify_sentry.side_effect = SystemExit("no gVisor process to inspect")
            error = None
            if events != "populated 0":
                error = "processes remain in the fixture cgroup"
            elif not delete_ok:
                error = "runtime state cleanup could not be confirmed"
            elif startup_error:
                error = "no gVisor process"
            if reap_timeout:
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.probe.run_fixture(workdir, "alpha", 30001, barrier, stopped)
            elif error:
                with self.assertRaisesRegex(SystemExit, error):
                    self.probe.run_fixture(workdir, "alpha", 30001, barrier, stopped)
            else:
                self.probe.run_fixture(workdir, "alpha", 30001, barrier, stopped)

        if startup_error and not delete_ok:
            output.assert_any_call(
                "alpha: fixture failed before cleanup: no gVisor process to inspect", file=sys.stderr, flush=True,
            )
        self.assertEqual(launch.call_args.args[0][:3], ["/usr/bin/python3", "-I", "-B"])
        self.assertEqual(launch.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(order[:3], ["kill launcher", "reap launcher", "kill cgroup"])
        kill_file.write_text.assert_called_once_with("1\n")
        if events == "populated 0" and not reap_timeout:
            delete.assert_called_once_with(
                [*self.probe.runtime_command(workdir), "delete", "--force", "alpha"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
            )
        else:
            delete.assert_not_called()
        if events == "populated 0" and delete_ok and not reap_timeout:
            group.rmdir.assert_called_once_with()
        else:
            group.rmdir.assert_not_called()
        if error is None and not reap_timeout:
            stopped.set.assert_called_once_with()
        else:
            stopped.set.assert_not_called()
