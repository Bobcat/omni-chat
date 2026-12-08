from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.sandbox import persistent_probe_smoke as smoke


RUN_ID = "a" * 32


class RuntimeIdentityTests(unittest.TestCase):
    def test_only_reads_credentials_of_runtime_processes_in_the_job(self):
        group = f"{smoke.UNIT_PATH}/run-{RUN_ID}"
        with TemporaryDirectory() as directory:
            proc, cgroups = Path(directory) / "proc", Path(directory) / "cgroups"
            actual = cgroups / group.lstrip("/")
            actual.mkdir(parents=True)
            (actual / "cgroup.procs").write_text("21\n22\n23\n24\n")
            for pid, uid, name, args, cgroup in (
                (21, 1001, "gvisor_sentry", b"runner\0", group),
                (22, 100000, "runsc", b"runsc\0gofer\0not-recorded\0", group),
                (23, 1002, "gvisor_sentry", b"runner\0", smoke.UNIT_PATH + "/launcher"),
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
                identities = smoke.inspect_runtime_identity(RUN_ID, proc=proc, cgroups=cgroups)
            self.assertEqual(identities, {"sentry": {1001}, "gofer": {100000}})
            self.assertIn("sentry pid=21", log.getvalue())
            self.assertIn("gofer pid=22", log.getvalue())
            self.assertNotIn("not-recorded", log.getvalue())
            self.assertNotIn("pid=23", log.getvalue())

    def test_does_not_claim_isolation_from_process_credentials(self):
        for identities, message in (
            ({"sentry": {1001}, "gofer": {100000}}, "shares a supervisor UID"),
            ({"sentry": {100000}, "gofer": set()}, "missing Sentry or gofer"),
            ({"sentry": {100000}, "gofer": {100001}}, "write access still needs verification"),
        ):
            with (
                self.subTest(identities=identities), redirect_stdout(StringIO()) as log,
                patch.object(smoke, "inspect_runtime_identity", return_value=identities),
                patch.object(smoke.os, "geteuid", return_value=1000),
                patch.object(smoke.pwd, "getpwnam", side_effect=[SimpleNamespace(pw_uid=1001), SimpleNamespace(pw_uid=1002)]),
            ):
                smoke.report_runtime_identity(RUN_ID)
                self.assertIn(message, log.getvalue())
                self.assertNotIn("PASS", log.getvalue())
