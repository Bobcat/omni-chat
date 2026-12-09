from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.sandbox import runtime_identity as probe


RUN_ID = "a" * 32


class RuntimeIdentityTests(unittest.TestCase):
    def test_only_reads_credentials_of_runtime_processes_in_the_job(self):
        group = f"{probe.UNIT_PATH}/run-{RUN_ID}"
        with TemporaryDirectory() as directory:
            proc, cgroups = Path(directory) / "proc", Path(directory) / "cgroups"
            actual = cgroups / group.lstrip("/")
            actual.mkdir(parents=True)
            (actual / "cgroup.procs").write_text("21\n22\n23\n24\n25\n26\n")
            for pid, uid, name, args, cgroup in (
                (21, 1001, "gvisor_sentry", b"runner\0", group),
                (22, 100000, "runsc", b"runsc\0gofer\0not-recorded\0", group),
                (23, 1002, "gvisor_sentry", b"runner\0", probe.UNIT_PATH + "/launcher"),
                (25, 1001, "exe", b"runsc-sandbox\0--network=none\0boot\0", group),
                (26, 1002, "exe", b"runsc-sandbox\0not-boot\0", group),
            ):
                process = proc / str(pid)
                process.mkdir(parents=True)
                (process / "cgroup").write_text(f"0::{cgroup}\n")
                (process / "cmdline").write_bytes(args)
                (process / "status").write_text(
                    f"Name:\t{name}\nUid:\t{uid} {uid} {uid} {uid}\nGid:\t2000 2000 2000 2000\n"
                    "CapEff:\t0000000000000000\nSeccomp:\t2\nNoNewPrivs:\t1\n"
                )
            with redirect_stdout(StringIO()) as log:
                identities = probe.inspect_runtime_identity(RUN_ID, proc=proc, cgroups=cgroups)
            self.assertEqual(identities, {"sentry": {1001}, "gofer": {100000}})
            self.assertIn("sentry pid=21", log.getvalue())
            self.assertIn("gofer pid=22", log.getvalue())
            self.assertIn("sentry pid=25", log.getvalue())
            self.assertNotIn("sentry pid=26", log.getvalue())
            self.assertNotIn("not-recorded", log.getvalue())
            self.assertNotIn("pid=23", log.getvalue())

    def test_does_not_claim_isolation_from_process_credentials(self):
        for identities, measured, message in (
            ({"sentry": {1001}, "gofer": {100000}}, False, "shares a supervisor UID"),
            ({"sentry": {100000}, "gofer": set()}, False, "missing Sentry or gofer"),
            ({"sentry": {100000}, "gofer": {100001}}, True, "recorded separate Sentry and gofer host identities"),
        ):
            with (
                self.subTest(identities=identities), redirect_stdout(StringIO()) as log,
                patch.object(probe, "inspect_runtime_identity", return_value=identities),
            ):
                self.assertEqual(probe.report_runtime_identity(RUN_ID, {0, 1000, 1001, 1002}), measured)
                self.assertIn(message, log.getvalue())
                self.assertEqual("PASS recorded separate Sentry and gofer host identities" in log.getvalue(), measured)

    def test_refuses_app_and_root_before_reading_any_metadata(self):
        for uid in (0, 1000):
            with (
                self.subTest(uid=uid),
                patch.object(probe, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=True),
                                                          argv=["/unused/identity.pyz", RUN_ID, "1000"])),
                patch.object(probe.os, "geteuid", return_value=uid),
                patch.object(probe.pwd, "getpwnam",
                             side_effect=[SimpleNamespace(pw_uid=1001, pw_gid=1001), SimpleNamespace(pw_uid=1002)]),
                patch.object(probe, "inspect_runtime_identity") as inspect,
                self.assertRaisesRegex(SystemExit, "separate non-root runner account"),
            ):
                probe.main()
            inspect.assert_not_called()
