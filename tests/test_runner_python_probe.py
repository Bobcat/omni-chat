from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.sandbox import probe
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
                    patch.object(probe.os, "execv") as execute,
                    patch.object(probe.subprocess, "check_output") as runtime_version,
                    self.assertRaisesRegex(SystemExit, "Unexpected runtime digest" if tampered else "gVisor unavailable"),
                ):
                    socket_probe.launch(workdir)
                execute.assert_not_called()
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
                patch.object(socket_probe, "verify_image"),
                patch.object(socket_probe, "IMAGE", image),
                patch.object(socket_probe, "IMAGE_FILES", (executable,)),
                patch.object(probe.os, "execv") as execute,
            ):
                previous = os.umask(0o077)
                try:
                    socket_probe.launch(workdir)
                finally:
                    os.umask(previous)
                execute.assert_called_once()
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

    def test_output_is_returned_only_for_a_verified_sentry(self):
        for verified in (False, True):
            with (
                self.subTest(verified=verified),
                pipe_with(b"385\n") as stdout,
                pipe_with(b"") as stderr,
                patch.object(probe, "sentry_in_group", return_value=verified),
            ):
                process = Mock(stdout=stdout, stderr=stderr, returncode=0)
                process.poll.side_effect = [None, 0, 0, 0]
                if verified:
                    self.assertEqual(socket_probe.collect_output(process, None, None), b"385\n")
                else:
                    with self.assertRaisesRegex(SystemExit, "No Python gVisor process verified"):
                        socket_probe.collect_output(process, None, None)

    def test_oversize_output_stops_collection_for_either_stream(self):
        for primary, diagnostic in ((b"x" * 17, b""), (b"", b"x" * 17)):
            with (
                self.subTest(primary=bool(primary)),
                pipe_with(primary) as stdout,
                pipe_with(diagnostic) as stderr,
                patch.object(probe, "sentry_in_group", return_value=True),
                patch.object(socket_probe, "OUTPUT_LIMIT", 16),
                self.assertRaisesRegex(SystemExit, "output limit exceeded"),
            ):
                process = Mock(stdout=stdout, stderr=stderr)
                process.poll.return_value = None
                socket_probe.collect_output(process, None, None)

    def test_failed_runtime_reports_exit_status_and_only_the_stderr_tail(self):
        with (
            pipe_with(b"do not log stdout\n") as stdout,
            pipe_with(b"drop this prefix\nloader failed\x1b\x00\n") as stderr,
            patch.object(socket_probe, "DIAGNOSTIC_LIMIT", 16),
            patch.object(probe, "sentry_in_group", return_value=False),
            self.assertRaises(SystemExit) as failure,
        ):
            process = Mock(stdout=stdout, stderr=stderr, returncode=127)
            process.poll.return_value = 127
            socket_probe.collect_output(process, None, None)
        self.assertEqual(str(failure.exception), "Python fixture exited with status 127\nloader failed")
