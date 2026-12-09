import os
from pathlib import Path
import signal
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

from runner import gvisor_lifecycle, nested_runtime


class NestedRuntimeTests(unittest.TestCase):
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
            image = scratch / "rootfs"
            libc = MagicMock()
            libc.mount.return_value = 0

            def setup(_, bundle, *, guest):
                (bundle / "rootfs/usr/bin").mkdir(parents=True)
                (bundle / "config.json").touch()
                self.assertEqual(guest, nested_runtime.mp3_profile.GUEST)

            with (
                patch.object(nested_runtime.os, "readlink", return_value="mnt:[200]"),
                patch.object(nested_runtime.os, "geteuid", return_value=0),
                patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
                patch.object(nested_runtime.fixed_profile, "stage_bundle", side_effect=setup),
                patch.object(nested_runtime, "_mount_input") as attach,
            ):
                nested_runtime._stage(assets, scratch, "mnt:[100]", source)
            installed = image / "usr/bin/ffprobe"
            self.assertEqual(installed.read_bytes(), parser.read_bytes())
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o555)
            attach.assert_called_once_with(libc, source, image / "input.mp3")
            private, shm, mqueue, run, tmp, rootfs, seal = libc.mount.call_args_list
            self.assertEqual(private.args[1], b"/")
            self.assertEqual(private.args[3].value, nested_runtime._MS_REC | nested_runtime._MS_PRIVATE)
            for mount, path in zip((shm, mqueue, run), (b"/dev/shm", b"/dev/mqueue", b"/run"), strict=True):
                self.assertEqual(mount.args[:3], (b"tmpfs", path, b"tmpfs"))
                self.assertEqual(mount.args[3].value, 15)  # ro, nosuid, nodev, noexec
                self.assertEqual(mount.args[4], b"size=64k,mode=0555")
            self.assertEqual(tmp.args[1], os.fsencode(scratch))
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
            nested_runtime._stage(Path("/assets"), Path("/tmp"), "mnt:[100]")
        libc.assert_not_called()

    def test_mask_failure_refuses_to_stage_the_image(self):
        for path, earlier_mounts in (("/dev/shm", 1), ("/run", 3)):
            libc = MagicMock()
            libc.mount.side_effect = [0] * earlier_mounts + [-1]
            with (
                self.subTest(path=path),
                patch.object(nested_runtime.os, "readlink", return_value="mnt:[200]"),
                patch.object(nested_runtime.os, "geteuid", return_value=0),
                patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
                patch.object(nested_runtime.fixed_profile, "stage_bundle") as stage,
                self.assertRaisesRegex(OSError, f"mask host directory {path}"),
            ):
                nested_runtime._stage(Path("/assets"), Path("/scratch"), "mnt:[100]")
            stage.assert_not_called()

    def test_fixed_python_scratch_belongs_to_its_runtime_range(self):
        scratch = Path("/scratch")
        libc = MagicMock()
        libc.mount.return_value = 0
        with (
            patch.object(nested_runtime.os, "readlink", return_value="mnt:[200]"),
            patch.object(nested_runtime.os, "geteuid", return_value=0),
            patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
            patch.object(nested_runtime.fixed_profile, "stage_bundle"),
            patch.object(Path, "mkdir"),
            patch.object(Path, "chmod"),
        ):
            nested_runtime._stage(Path("/assets"), scratch, "mnt:[100]")
        scratch_mount, = [mount for mount in libc.mount.call_args_list if mount.args[1] == b"/scratch"]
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
            with self.subTest(owner=owner, members=members), patch.object(gvisor_lifecycle, "runtime_members", return_value=members):
                if acceptable:
                    nested_runtime.verify_runtime_members(Path("/group"), sentry.pid, owner)
                else:
                    with self.assertRaisesRegex(RuntimeError, "did not acquire the subordinate credentials"):
                        nested_runtime.verify_runtime_members(Path("/group"), sentry.pid, owner)

    def test_start_signal_requires_identity_limits_and_a_live_client(self):
        for refused_by, mp3, owner in (
            (None, None, 1), (None, Path("/sample.mp3"), 32769),
            ("identity", None, 1), ("limits", None, 1), ("stop", None, 1),
        ):
            supervisor, worker = MagicMock(), MagicMock()
            events = []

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
                patch.object(nested_runtime, "verify_runtime_members", side_effect=lambda *_: checkpoint("identity")) as verify,
                patch.object(gvisor_lifecycle, "_check_limits", side_effect=lambda *_: checkpoint("limits")),
            ):
                args = (Path("/assets"), Path("/unit/run"), "a" * 32, {}, "mnt:[10]", (), check_cancelled)
                if refused_by is None:
                    nested_runtime.run(*args, mp3=mp3)
                    self.assertEqual(events, [b"M", "identity", "limits", "stop", b"S"])
                    kill.assert_not_called()
                else:
                    with self.assertRaisesRegex(RuntimeError, refused_by):
                        nested_runtime.run(*args, mp3=mp3)
                    self.assertNotIn(b"S", events)
                    kill.assert_called_once_with(4321, signal.SIGKILL)
                reap.assert_called_once_with(4321, 0)
                verify.assert_called_once_with(Path("/unit/run"), 21, owner)
                self.assertEqual(mapping.call_args_list, [
                    call(Path("/proc/4321/uid_map"), f"0 {owner} 32768\n"),
                    call(Path("/proc/4321/gid_map"), f"0 {owner} 32768\n"),
                ])

    def test_worker_refuses_to_create_when_isolation_check_fails(self):
        for failed in (None, "no-legacy", "groups", "network", "scratch", "image", "protected",
                       "ipc", "mask", "contents", "legacy"):
            libc, channel = MagicMock(), MagicMock()
            libc.unshare.return_value = 0
            sealed = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
            with (
                self.subTest(failed=failed),
                patch.object(nested_runtime.ctypes, "CDLL", return_value=libc),
                patch.object(nested_runtime, "_expect"),
                patch.object(os, "setgroups") as drop,
                patch.object(os, "setresgid"),
                patch.object(os, "setresuid"),
                patch.object(os, "geteuid", return_value=0),
                patch.object(os, "getegid", return_value=0),
                patch.object(os, "getgroups", return_value=[1] if failed == "groups" else []),
                patch.object(os, "readlink", side_effect=["ipc:[100]", "ipc:[100]" if failed == "ipc" else "ipc:[200]"]),
                patch.object(nested_runtime.socket, "if_nameindex",
                             return_value=[(1, "eth0" if failed == "network" else "lo")]),
                patch.object(os, "statvfs", side_effect=[
                    SimpleNamespace(f_flag=0 if failed == "scratch" else os.ST_NOEXEC),
                    SimpleNamespace(f_flag=0 if failed == "image" else os.ST_RDONLY),
                    SimpleNamespace(f_flag=sealed),
                    SimpleNamespace(f_flag=sealed),
                    SimpleNamespace(f_flag=0 if failed == "mask" else sealed),
                ]),
                patch.object(Path, "iterdir", autospec=True,
                             side_effect=lambda path: iter([Path("old")]) if failed == "contents" and path == Path("/run")
                             else iter(())),
                patch.object(Path, "samefile", autospec=True, return_value=failed != "legacy",
                             side_effect=FileNotFoundError if failed == "no-legacy" else None) as legacy,
                patch.object(os, "access", return_value=failed == "protected"),
                patch.object(gvisor_lifecycle, "create_checked", return_value=21) as create,
                patch.object(gvisor_lifecycle, "start_checked") as start,
            ):
                args = (channel, Path("/assets"), Path("/scratch"), Path("/cgroup"), "a" * 32, (Path("/state"),))
                if failed in {None, "no-legacy"}:
                    nested_runtime._worker(*args)
                    create.assert_called_once()
                    start.assert_called_once()
                else:
                    error = {"ipc": "private IPC", "mask": "sealed host directory", "contents": "sealed host directory",
                             "legacy": "legacy runtime directory"}.get(failed, "not isolated")
                    with self.assertRaisesRegex(RuntimeError, error):
                        nested_runtime._worker(*args)
                    create.assert_not_called()
                    start.assert_not_called()
                if failed in {None, "no-legacy", "legacy"}:
                    legacy.assert_called_once_with(Path("/var/run"), "/run")
                drop.assert_called_once_with([])
                libc.unshare.assert_called_once_with(0x58000000)  # user, net and IPC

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
