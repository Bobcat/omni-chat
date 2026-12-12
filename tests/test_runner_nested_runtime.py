import os
from pathlib import Path
import signal
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

from runner import gvisor_lifecycle, nested_runtime


def _job_namespace_links(path):
    return {"/proc/self/ns/mnt": "mnt:[200]", "/proc/self/ns/pid": "pid:[200]",
            "/proc/self": str(os.getpid())}[path]


class NestedRuntimeTests(unittest.TestCase):
    def test_csv_profile_stages_only_its_script_and_read_only_input(self):
        scratch = Path(self.enterContext(TemporaryDirectory())) / "runtime"
        scratch.mkdir()
        libc = MagicMock()
        libc.mount.return_value = 0
        code = Path("/work/code.py")
        csv_input = Path("/work/input.csv")

        def stage_bundle(_, bundle, *, guest):
            self.assertEqual(guest, nested_runtime.sandbox_bundle.PYTHON_GUEST)
            (bundle / "config.json").touch()

        with (
            patch.object(nested_runtime.os, "readlink", side_effect=_job_namespace_links),
            patch.object(nested_runtime.os, "geteuid", return_value=0),
            patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
            patch.object(nested_runtime.sandbox_bundle, "stage_bundle", side_effect=stage_bundle),
            patch.object(nested_runtime, "_mount_input") as mount,
        ):
            nested_runtime._stage(Path("/assets"), scratch, "mnt:[100]", launcher_pid_ns="pid:[100]",
                                  code=code, csv_input=csv_input)
        image = scratch / "job/rootfs"
        self.assertEqual(mount.call_args_list, [call(libc, code, image / "code.py"),
                                                call(libc, csv_input, image / "input.csv")])

        with self.assertRaisesRegex(RuntimeError, "CSV inspection requires the Python workload profile"):
            nested_runtime._stage(Path("/assets"), scratch, "mnt:[100]", launcher_pid_ns="pid:[100]",
                                  csv_input=csv_input)

    def test_subordinate_map_must_be_contiguous_assigned_and_disjoint(self):
        for rows, protected, acceptable in (
            ("0 1001 1\n1 100000 65536\n", {0, 1000, 128}, True),
            ("0 1001 1\n1 100000 65536\n", {100001}, False),
            ("0 1001 1\n1 100000 65535\n", set(), False),
            ("0 1001 1\n2 100000 65536\n", set(), False),
            ("0 1001 1\n1 99999 65536\n", set(), False),
        ):
            with self.subTest(rows=rows, protected=protected), patch.object(Path, "read_text", side_effect=[
                rows, "omnichat-runner:100000:65536\nother:165536:65536\n", "",
            ]):
                if acceptable:
                    nested_runtime.verify_outer_map("uid", "omnichat-runner", 1001, protected)
                else:
                    with self.assertRaisesRegex(RuntimeError, "Unexpected rootless UID or GID mapping"):
                        nested_runtime.verify_outer_map("uid", "omnichat-runner", 1001, protected)

    def test_refuses_overlap_with_another_delegation_or_local_identity(self):
        for kind in ("uid", "gid"):
            for other, accounts in (("1002:165535:65536\n", ""), ("", "existing:x:165535:\n")):
                database = "/etc/passwd" if kind == "uid" else "/etc/group"
                files = {
                    f"/proc/self/{kind}_map": "0 1001 1\n1 100000 65536\n",
                    f"/etc/sub{kind}": "omnichat-runner:100000:65536\n" + other,
                    database: accounts,
                }
                with (
                    self.subTest(kind=kind, other=other),
                    patch.object(Path, "read_text", autospec=True, side_effect=lambda path: files[str(path)]),
                    self.assertRaisesRegex(RuntimeError, "Unexpected rootless UID or GID mapping"),
                ):
                    nested_runtime.verify_outer_map(kind, "omnichat-runner", 1001, {0, 1000, 128})

    def test_mp3_image_copies_only_the_profile_parser_and_seals_the_mounts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            assets, scratch = root / "assets", root / "scratch"
            assets.mkdir()
            scratch.mkdir()
            parser = assets / "ffprobe"
            parser.write_bytes(b"not an executable")
            source = root / "input.mp3"
            job = scratch / "job"
            image = job / "rootfs"
            libc = MagicMock()
            libc.mount.return_value = 0

            def setup(_, bundle, *, guest):
                (bundle / "rootfs/usr/bin").mkdir(parents=True)
                (bundle / "config.json").touch()
                self.assertEqual(guest, nested_runtime.mp3_profile.GUEST)

            with (
                patch.object(nested_runtime.os, "readlink", side_effect=_job_namespace_links),
                patch.object(nested_runtime.os, "geteuid", return_value=0),
                patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
                patch.object(nested_runtime.sandbox_bundle, "stage_bundle", side_effect=setup),
                patch.object(nested_runtime, "_mount_input") as attach,
            ):
                nested_runtime._stage(assets, scratch, "mnt:[100]", source, launcher_pid_ns="pid:[100]")
            installed = image / "usr/bin/ffprobe"
            self.assertEqual(installed.read_bytes(), parser.read_bytes())
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o555)
            attach.assert_called_once_with(libc, source, image / "input.mp3")
            private, proc, root, *binds, temp, tmp, rootfs, seal = libc.mount.call_args_list
            self.assertEqual(private.args[1], b"/")
            self.assertEqual(private.args[3].value, nested_runtime._MS_REC | nested_runtime._MS_PRIVATE)
            self.assertEqual(proc.args[:3], (b"proc", b"/proc", b"proc"))
            self.assertEqual(proc.args[3].value, 14)  # nosuid, nodev, noexec
            self.assertEqual(root.args[1], os.fsencode(scratch))
            self.assertEqual(root.args[4], b"size=2m,mode=0755")
            sources = [entry.args[0] for entry in binds if entry.args[0] is not None]
            self.assertEqual(sources, [b"/proc", b"/proc/sys", b"/dev/null", b"/dev/zero", b"/dev/random", b"/dev/urandom",
                                       *(os.fsencode(assets / "runtime" / name)
                                         for name in nested_runtime.sandbox_bundle.RUNTIME_HASHES)])
            self.assertEqual(temp.args[1], os.fsencode(scratch / "tmp"))
            self.assertEqual(temp.args[3].value, 14)  # nosuid, nodev, noexec
            self.assertEqual(temp.args[4], b"size=2097152,mode=1777")
            proc_sys_seal, = [mount for mount in binds if mount.args[:2] == (None, os.fsencode(scratch / "proc/sys"))]
            self.assertEqual(proc_sys_seal.args[3].value, 4096 | 32 | 15)
            self.assertEqual(tmp.args[1], os.fsencode(job))
            self.assertTrue(tmp.args[3].value & nested_runtime._MS_NOEXEC)
            self.assertEqual(tmp.args[4], b"size=48m,mode=0700,uid=32769,gid=32769")
            self.assertEqual(rootfs.args[1], os.fsencode(image))
            self.assertEqual(seal.args[1], os.fsencode(image))
            self.assertTrue(seal.args[3].value & nested_runtime._MS_RDONLY)

    def test_never_mounts_in_the_supervisor_namespace(self):
        with (
            patch.object(nested_runtime.os, "readlink", return_value="mnt:[100]"),
            patch.object(nested_runtime.os, "geteuid", return_value=0),
            patch.object(nested_runtime.ctypes, "CDLL") as libc,
            self.assertRaisesRegex(RuntimeError, "separate RootlessKit mount namespace"),
        ):
            nested_runtime._stage(Path("/assets"), Path("/tmp"), "mnt:[100]", launcher_pid_ns="pid:[100]")
        libc.assert_not_called()

    def test_requires_a_new_pid_namespace_before_mounts(self):
        with (
            patch.object(nested_runtime.os, "readlink", side_effect=_job_namespace_links),
            patch.object(nested_runtime.os, "geteuid", return_value=0),
            patch.object(nested_runtime.ctypes, "CDLL") as libc,
            self.assertRaisesRegex(RuntimeError, "separate RootlessKit PID namespace"),
        ):
            nested_runtime._stage(Path("/assets"), Path("/tmp"), "mnt:[100]", launcher_pid_ns="pid:[200]")
        libc.assert_not_called()

    def test_refuses_inherited_procfs_before_staging_the_image(self):
        libc = MagicMock()
        libc.mount.return_value = 0
        with (
            patch.object(nested_runtime.os, "readlink", side_effect=["mnt:[200]", "pid:[200]", "-1"]),
            patch.object(nested_runtime.os, "geteuid", return_value=0),
            patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
            patch.object(nested_runtime.sandbox_bundle, "stage_bundle") as stage,
            self.assertRaisesRegex(RuntimeError, "procfs does not show job-local PIDs"),
        ):
            nested_runtime._stage(Path("/assets"), Path("/tmp"), "mnt:[100]", launcher_pid_ns="pid:[100]")
        stage.assert_not_called()

    def test_root_mount_failure_refuses_to_stage_the_image(self):
        for error, earlier_mounts in (("mount private procfs", 1), ("mount empty runtime root", 2)):
            libc = MagicMock()
            libc.mount.side_effect = [0] * earlier_mounts + [-1]
            with (
                self.subTest(error=error),
                patch.object(nested_runtime.os, "readlink", side_effect=_job_namespace_links),
                patch.object(nested_runtime.os, "geteuid", return_value=0),
                patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
                patch.object(nested_runtime.sandbox_bundle, "stage_bundle") as stage,
                self.assertRaisesRegex(OSError, error),
            ):
                nested_runtime._stage(Path("/assets"), Path("/scratch"), "mnt:[100]", launcher_pid_ns="pid:[100]")
            stage.assert_not_called()

    def test_fixed_python_scratch_belongs_to_its_runtime_range(self):
        scratch = Path("/scratch")
        libc = MagicMock()
        libc.mount.return_value = 0
        with (
            patch.object(nested_runtime.os, "readlink", side_effect=_job_namespace_links),
            patch.object(nested_runtime.os, "geteuid", return_value=0),
            patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
            patch.object(nested_runtime.sandbox_bundle, "stage_bundle"),
            patch.object(Path, "mkdir"),
            patch.object(Path, "chmod"),
            patch.object(Path, "touch"),
        ):
            nested_runtime._stage(Path("/assets"), scratch, "mnt:[100]", launcher_pid_ns="pid:[100]")
        scratch_mount, = [mount for mount in libc.mount.call_args_list if mount.args[1] == b"/scratch/job"]
        self.assertEqual(scratch_mount.args[4], b"size=48m,mode=0700,uid=1,gid=1")

    def test_requires_the_reported_sentry_and_gofer_under_the_nested_ids(self):
        def member(role, pid, uids=(1,) * 4, gids=(1,) * 4):
            return gvisor_lifecycle.RuntimeIdentity(role, pid, uids, gids, 0, 2, 1)

        sentry, gofer = member("sentry", 21), member("gofer", 22)
        mp3_ids = (32769,) * 4
        mp3_sentry, mp3_gofer = member("sentry", 21, mp3_ids, mp3_ids), member("gofer", 22, mp3_ids, mp3_ids)
        for owner, members, acceptable in (
            (1, [sentry, gofer], True),
            (32769, [mp3_sentry, mp3_gofer], True),
            (32769, [mp3_sentry, gofer], False),
            (1, [mp3_sentry, mp3_gofer], False),
            (1, [sentry], False),
            (1, [member("sentry", 23), gofer], False),
            (1, [member("sentry", 21, uids=(1, 1, 1, 0)), gofer], False),
            (1, [sentry, member("gofer", 22, gids=(0,) * 4)], False),
        ):
            with self.subTest(owner=owner, members=members), patch.object(
                gvisor_lifecycle, "runtime_members", return_value=members,
            ) as inspect:
                if acceptable:
                    nested_runtime.verify_runtime_members(Path("/group"), sentry.pid, owner)
                else:
                    with self.assertRaisesRegex(RuntimeError, "did not acquire the subordinate credentials"):
                        nested_runtime.verify_runtime_members(Path("/group"), sentry.pid, owner)
                inspect.assert_called_once_with(Path("/group"), job_pid_namespace=True)

    def test_pilot_requires_the_exact_sentry_executable(self):
        executable = Path("/pinned/runtime/gvisor_sentry")
        sentry = gvisor_lifecycle.RuntimeIdentity("sentry", 21, (32768,) * 4, (32768,) * 4, 0, 2, 1)
        gofer = gvisor_lifecycle.RuntimeIdentity("gofer", 22, (1,) * 4, (1,) * 4, 0, 2, 1)
        for matches in (True, False):
            with (
                self.subTest(matches=matches),
                patch.object(gvisor_lifecycle, "runtime_members", return_value=[sentry, gofer]),
                patch.object(Path, "samefile", autospec=True, return_value=matches) as samefile,
            ):
                if matches:
                    nested_runtime.verify_runtime_members(Path("/group"), 21, 1, executable=executable)
                else:
                    with self.assertRaisesRegex(RuntimeError, "not running the pinned executable"):
                        nested_runtime.verify_runtime_members(Path("/group"), 21, 1, executable=executable)
                samefile.assert_called_once_with(Path("/proc/21/exe"), executable)

    def test_readiness_waits_for_missing_roles_but_not_wrong_credentials(self):
        group = Path("/group")
        for problem, attempts, error in (
            (nested_runtime._RuntimeNotReady("missing"), 2, None),
            (RuntimeError("wrong identity"), 1, RuntimeError),
            (nested_runtime._RuntimeNotReady("missing"), 1, nested_runtime._RuntimeNotReady),
        ):
            stop, clock = MagicMock(), [0, 0 if attempts == 2 else 1]
            with (
                self.subTest(problem=problem),
                patch.object(nested_runtime, "verify_runtime_members", side_effect=[problem, None]) as verify,
                patch.object(nested_runtime.time, "monotonic", side_effect=clock),
                patch.object(nested_runtime.time, "sleep") as pause,
            ):
                if error is None:
                    nested_runtime._wait_for_runtime_members(group, 21, 1, stop)
                    pause.assert_called_once()
                else:
                    with self.assertRaises(error):
                        nested_runtime._wait_for_runtime_members(group, 21, 1, stop)
                    pause.assert_not_called()
                self.assertEqual(verify.call_args_list, [call(group, 21, 1, executable=None)] * attempts)

    def test_only_job_pid_view_accepts_namespace_sentinels(self):
        with TemporaryDirectory() as directory:
            cgroups = Path(directory)
            group = cgroups / "job"
            group.mkdir()
            members = group / "cgroup.procs"
            members.write_text("0\n1\n")
            self.assertEqual(gvisor_lifecycle.runtime_members(group, cgroups=cgroups, job_pid_namespace=True), [])
            with self.assertRaisesRegex(ValueError, "Invalid PID"):
                gvisor_lifecycle.runtime_members(group, cgroups=cgroups)
            members.write_text("0\n1\n-1\n")
            with self.assertRaisesRegex(ValueError, "Invalid PID"):
                gvisor_lifecycle.runtime_members(group, cgroups=cgroups, job_pid_namespace=True)

    def test_start_signal_requires_identity_limits_and_a_live_client(self):
        for refused_by, mp3, code, owner in (
            (None, None, None, 1), (None, Path("/sample.mp3"), None, 32769),
            (None, None, Path("/code.py"), 1), ("identity", None, Path("/code.py"), 1),
            ("limits", None, None, 1), ("stop", None, None, 1),
        ):
            supervisor, worker = MagicMock(), MagicMock()
            events = []
            phases = []

            def checkpoint(label):
                events.append(label)
                if refused_by == label:
                    raise RuntimeError(label)

            def check_cancelled():
                if "limits" in events:
                    checkpoint("stop")

            supervisor.sendall.side_effect = events.append
            with (
                self.subTest(refused_by=refused_by, mp3=mp3),
                patch.object(nested_runtime, "_stage"),
                patch.object(nested_runtime.socket, "socketpair", return_value=(supervisor, worker)),
                patch.object(nested_runtime.os, "fork", return_value=4321),
                patch.object(nested_runtime.os, "kill") as kill,
                patch.object(nested_runtime.os, "waitpid", return_value=(4321, 0)) as reap,
                patch.object(Path, "write_text", autospec=True) as mapping, patch.object(nested_runtime, "_expect"),
                patch.object(nested_runtime, "_receive", return_value=nested_runtime._PID.pack(21)),
                patch.object(nested_runtime, "verify_runtime_members",
                             side_effect=lambda *_, **kw: checkpoint("identity")) as verify,
                patch.object(gvisor_lifecycle, "_check_limits", side_effect=lambda *_: checkpoint("limits")),
            ):
                args = (Path("/assets"), Path("/unit/run"), "a" * 32, {}, "mnt:[10]", (), check_cancelled)
                options = {"launcher_pid_ns": "pid:[10]", "mp3": mp3, "code": code, "report_phase": phases.append}
                if refused_by is None:
                    nested_runtime.run(*args, **options)
                    self.assertEqual(events, [b"M", "identity", "limits", "stop", b"S"])
                    self.assertEqual(phases[-1], nested_runtime.SetupPhase.RUN_GUEST)
                    kill.assert_not_called()
                else:
                    with self.assertRaisesRegex(RuntimeError, refused_by):
                        nested_runtime.run(*args, **options)
                    self.assertNotIn(b"S", events)
                    self.assertEqual(phases[-1], nested_runtime.SetupPhase.VERIFY_GVISOR)
                    kill.assert_called_once_with(4321, signal.SIGKILL)
                reap.assert_called_once_with(4321, 0)
                executable = Path("/assets/runtime/gvisor-bin/gvisor_sentry") if code else None
                verify.assert_called_once_with(Path("/unit/run"), 21, owner, executable=executable)
                expected = "0 1 32767\n65534 32768 1\n" if code else f"0 {owner} 32768\n"
                self.assertEqual(mapping.call_args_list, [
                    call(Path("/proc/4321/uid_map"), expected),
                    call(Path("/proc/4321/gid_map"), expected),
                ])

    def test_failed_pivot_or_detachment_stops_before_removing_the_old_mountpoint(self):
        for failing_call in ("unshare", "syscall", "umount2"):
            libc = MagicMock(**{f"{name}.return_value": -1 if name == failing_call else 0
                                for name in ("unshare", "syscall", "umount2")})
            with (
                self.subTest(failing_call=failing_call),
                patch.object(os, "uname", return_value=SimpleNamespace(machine="x86_64")),
                patch.object(os, "listdir", return_value=["0", "1", "2", "3", "4"]),
                patch.object(os, "close") as close,
                patch.object(os, "chdir"),
                patch.object(Path, "stat", return_value=SimpleNamespace(st_dev=10)),
                patch.object(Path, "rmdir") as remove,
                self.assertRaises(OSError),
            ):
                nested_runtime._enter_root(libc, Path("/stage"), 3)
            close.assert_called_once_with(4)
            remove.assert_not_called()
            libc.mount.assert_not_called()

    def test_root_switch_seals_and_verifies_the_new_view_in_order(self):
        for bad in (None, "device", "root-flags", "sys-flags", "pid"):
            libc = MagicMock(unshare=MagicMock(return_value=0), syscall=MagicMock(return_value=0),
                             umount2=MagicMock(return_value=0), mount=MagicMock(return_value=0))
            root, events = Path("/stage"), MagicMock()
            events.attach_mock(libc, "libc")
            with (
                self.subTest(bad=bad),
                patch.object(os, "uname", return_value=SimpleNamespace(machine="x86_64")),
                patch.object(os, "listdir", return_value=["0", "1", "2", "3", "4"]),
                patch.object(os, "close", new=events.close),
                patch.object(os, "chdir", new=events.chdir),
                patch.object(Path, "rmdir", new=events.rmdir),
                patch.object(Path, "stat", side_effect=[SimpleNamespace(st_dev=10),
                                                        SimpleNamespace(st_dev=11 if bad == "device" else 10)]),
                patch.object(os, "statvfs", side_effect=[
                    SimpleNamespace(f_flag=14 if bad == "root-flags" else 15),
                    SimpleNamespace(f_flag=14 if bad == "sys-flags" else 15),
                ]),
                patch.object(os, "readlink", return_value="-1" if bad == "pid" else str(os.getpid())),
            ):
                if bad is None:
                    nested_runtime._enter_root(libc, root, 3)
                else:
                    with self.assertRaisesRegex(RuntimeError, "could not be verified"):
                        nested_runtime._enter_root(libc, root, 3)
            self.assertEqual([entry[0] for entry in events.mock_calls], [
                "close", "libc.unshare", "chdir", "libc.syscall", "chdir",
                "libc.umount2", "rmdir", "libc.mount",
            ])
            self.assertEqual([entry.args for entry in events.mock_calls if entry[0] == "chdir"], [(root,), ("/",)])
            self.assertEqual(libc.mount.call_args.args[1], b"/")
            self.assertEqual(libc.mount.call_args.args[3].value, 32 | 15)

    def test_worker_refuses_to_create_when_isolation_check_fails(self):
        for failed in (None, "groups", "network", "scratch", "image", "protected", "ipc", "proc-root",
                       "temp-exec", "temp-size", "temp-readonly"):
            libc, channel = MagicMock(), MagicMock()
            libc.unshare.return_value = 0
            calls = MagicMock()
            calls.attach_mock(libc.unshare, "unshare")

            def readlink(path):
                if path == "/proc/self/ns/ipc":
                    return next(ipc)
                if failed == "proc-root":
                    return "/"
                raise PermissionError

            ipc = iter(["ipc:[100]", "ipc:[100]" if failed == "ipc" else "ipc:[200]"])
            with (
                self.subTest(failed=failed),
                patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
                patch.object(nested_runtime, "_enter_root", new=calls.enter_root),
                patch.object(nested_runtime, "_expect"),
                patch.object(os, "setgroups") as drop,
                patch.object(os, "setresgid"),
                patch.object(os, "setresuid"),
                patch.object(os, "geteuid", return_value=0),
                patch.object(os, "getegid", return_value=0),
                patch.object(os, "getgroups", return_value=[1] if failed == "groups" else []),
                patch.object(os, "readlink", side_effect=readlink),
                patch.object(os, "getppid", return_value=2),
                patch.object(nested_runtime.socket, "if_nameindex",
                             return_value=[(1, "eth0" if failed == "network" else "lo")]),
                patch.object(os, "statvfs", side_effect=[
                    SimpleNamespace(f_flag={"temp-exec": 6, "temp-readonly": 15}.get(failed, 14),
                                    f_frsize=4096, f_blocks=1024 if failed == "temp-size" else 512),
                    SimpleNamespace(f_flag=0 if failed == "scratch" else nested_runtime._NOEXEC_STAT),
                    SimpleNamespace(f_flag=0 if failed == "image" else os.ST_RDONLY),
                ]),
                patch.object(Path, "exists", return_value=failed == "protected"),
                patch.object(gvisor_lifecycle, "create_checked", return_value=21) as create,
                patch.object(gvisor_lifecycle, "start_checked") as start,
            ):
                args = (channel, Path("/scratch"), Path("/cgroup"), "a" * 32, (Path("/state"),))
                if failed is None:
                    nested_runtime._worker(*args)
                    create.assert_called_once()
                    start.assert_called_once()
                else:
                    error = {"ipc": "private IPC", "proc-root": "resolve a supervisor root",
                             **dict.fromkeys(("temp-exec", "temp-size", "temp-readonly"), "/tmp is not writable")
                             }.get(failed, "not isolated")
                    with self.assertRaisesRegex(RuntimeError, error):
                        nested_runtime._worker(*args)
                    create.assert_not_called()
                    start.assert_not_called()
                drop.assert_called_once_with([])
                libc.unshare.assert_called_once_with(0x58000000)  # user, net and IPC
                self.assertEqual(calls.mock_calls, [
                    call.enter_root(libc, Path("/scratch"), channel.fileno()), call.unshare(0x58000000),
                ])

    def test_mp3_input_requires_private_source_and_every_mount_flag(self):
        required = os.ST_RDONLY | os.ST_NOEXEC | os.ST_NODEV | os.ST_NOSUID
        for owner, mode, flags, should_mount in (
            (1000, 0o444, required, False), (0, 0o644, required, False),
            (0, 0o444, required & ~os.ST_RDONLY, True),
            (0, 0o444, required, True),
        ):
            libc = MagicMock()
            libc.mount.return_value = 0
            with (
                self.subTest(owner=owner, mode=mode, flags=flags),
                patch.object(Path, "lstat", return_value=SimpleNamespace(
                    st_mode=stat.S_IFREG | mode, st_uid=owner, st_nlink=1)),
                patch.object(Path, "touch"),
                patch.object(os, "statvfs", return_value=SimpleNamespace(f_flag=flags)),
            ):
                args = (libc, Path("/stage/input.mp3"), Path("/scratch/rootfs/input.mp3"))
                if not should_mount or flags != required:
                    with self.assertRaises(RuntimeError):
                        nested_runtime._mount_input(*args)
                else:
                    nested_runtime._mount_input(*args)
                if should_mount:
                    bind, seal = libc.mount.call_args_list
                    self.assertEqual(bind.args[3].value, nested_runtime._MS_BIND)
                    self.assertEqual(seal.args[3].value, nested_runtime._MS_BIND | nested_runtime._MS_REMOUNT
                                     | required)
                else:
                    libc.mount.assert_not_called()
