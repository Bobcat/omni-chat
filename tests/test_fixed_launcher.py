from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from runner import fixed_profile, fixture_ipc, launcher, recovery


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
            patch.object(recovery, "recover", side_effect=RuntimeError("cleanup failed")),
            self.assertRaisesRegex(RuntimeError, "cleanup failed"),
        ):
            launcher._serve(connection, Path("assets"), 1000)
        connection.sendall.assert_not_called()
        self.assertTrue((self.state / "pending" / RUN_ID).is_file())
        self.assertFalse(recovery.is_settled(self.receipts, RUN_ID))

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
        self.assertIn("--network=none", fixed_profile.runtime_command(assets, work))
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
        for returncode, output in ((0, b"ready\n385\n"), (1, b"ready\n")):
            with self.subTest(returncode=returncode), TemporaryDirectory() as directory:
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
                        self.assertEqual(launcher._watch(connection, process), returncode == 0)
                if returncode == 0:
                    self.assertEqual(log.getvalue(), "")
                else:
                    self.assertIn("last line\n", log.getvalue())
                    self.assertNotIn("first line to discard", log.getvalue())
                    self.assertNotIn("\x1b", log.getvalue())
