import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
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
            fake.touch(mode=0o700)
            with patch.object(subprocess, "check_output", return_value="runsc version unknown\n") as launch:
                with self.assertRaisesRegex(SystemExit, "Unexpected gVisor build"):
                    self.probe.verify_runtime(fake)
        launch.assert_called_once_with([fake, "--version"], text=True, timeout=4)

    def test_inner_root_never_maps_to_host_root(self):
        self.assertTrue(self.probe.has_root_mapping("0 1001 1\n1 165536 65536\n", 1001))
        self.assertFalse(self.probe.has_root_mapping("0 0 4294967295\n", 1001))
        self.assertFalse(self.probe.has_root_mapping("0 1001 1\n1 0 1\n", 1001))
        self.assertFalse(self.probe.has_root_mapping("0 1000 1\n", 1001))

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
        with tempfile.TemporaryDirectory() as workdir:
            group = Path(workdir)
            (group / "memory.max").write_text("max\n")
            with self.assertRaisesRegex(SystemExit, "Unexpected memory.max"):
                self.probe.check_limits(group, {"memory.max": "167772160"})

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
        self.check_timeout_cleanup("populated 0", cleaned=True)

    def test_uncertain_cleanup_preserves_cgroup(self):
        self.check_timeout_cleanup("populated 1", cleaned=False)

    def check_timeout_cleanup(self, events, cleaned):
        group = MagicMock(spec=Path)
        group.__truediv__.return_value.read_text.return_value = events + "\n"
        process = Mock()
        process.communicate.side_effect = [subprocess.TimeoutExpired("runsc", 0.4), ("", "")]
        barrier = Mock()
        workdir = Path("/tmp/omnichat-gvisor-fixtures-test/timeout")
        with (
            patch.object(self.probe, "delegated_unit"),
            patch.object(self.probe, "allocate_group", return_value=group),
            patch.object(self.probe, "verify_sentry_group") as verify_sentry,
            patch.object(subprocess, "Popen", return_value=process),
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as delete,
            patch("builtins.print"),
        ):
            if cleaned:
                self.probe.run_fixture(workdir, "alpha", 30001, barrier)
            else:
                with self.assertRaisesRegex(SystemExit, "processes remain in the fixture cgroup"):
                    self.probe.run_fixture(workdir, "alpha", 30001, barrier)

        self.assertEqual(verify_sentry.call_count, 2)
        barrier.wait.assert_called_once_with(timeout=8)
        delete.assert_called_once()
        self.assertEqual(delete.call_args.args[0][-3:], ["delete", "--force", "alpha"])
        if cleaned:
            group.rmdir.assert_called_once_with()
        else:
            group.rmdir.assert_not_called()
