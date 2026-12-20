from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

SOURCE = Path(__file__).resolve().parents[1] / "deploy/temporary-chat/route.py"
SPEC = spec_from_file_location("omni_chat_route", SOURCE)
route = module_from_spec(SPEC)
SPEC.loader.exec_module(route)


class TunnelChecks(unittest.TestCase):
    def test_attestation_tracks_connection_and_is_revoked_on_disconnect(self):
        with TemporaryDirectory() as directory:
            proof = Path(directory) / "ready"
            channel = Mock()
            generations = []

            def pulses():
                self.assertFalse(proof.exists())
                yield b"1"
                origin, first, _ = proof.read_text().split()
                self.assertEqual(origin, route.CONFIG["origin"])
                generations.append(first)
                yield b"0"
                self.assertFalse(proof.exists())
                yield b"1"
                generations.append(proof.read_text().split()[1])
                yield b""

            channel.recv.side_effect = pulses()
            with (patch.object(route, "PROOF", proof),
                  patch.object(route, "ssh_session", return_value=(None, None, 12345)),
                  patch.object(route, "protected", return_value=True),
                  patch.object(route, "no_hibernation", return_value=True)):
                route.attest(channel)
            self.assertFalse(proof.exists())
            self.assertNotEqual(*generations)

    def test_attestation_revoked_on_session_change_or_invalid_heartbeat(self):
        for pulses, protections in (([b"1", b"1"], [True, False]), ([b"1", b"?"], [True])):
            with self.subTest(pulses=pulses), TemporaryDirectory() as directory:
                proof = Path(directory) / "ready"
                channel = Mock()
                channel.recv.side_effect = pulses
                with (patch.object(route, "PROOF", proof),
                      patch.object(route, "ssh_session", return_value=(None, None, 12345)),
                      patch.object(route, "protected", side_effect=protections),
                      patch.object(route, "no_hibernation", return_value=True)):
                    with self.assertRaises(RuntimeError):
                        route.attest(channel)
                self.assertFalse(proof.exists())

    def test_client_requires_own_cgroup_membership_and_effective_limits(self):
        for group, swap, members, mask, core, expected in (
            ("0::/test", "0", "100 101", "0", "0", True),
            ("0::/test", "max", "100 101", "0", "0", False),
            ("0::/test", "0", "101", "0", "0", False),
            ("0::/test", "0", "100", "33", "0", False),
            ("0::/test", "0", "100", "0", "unlimited", False),
            ("0::/../test", "0", "100", "0", "0", False),
        ):
            files = {
                "/proc/self/cgroup": group,
                "/sys/fs/cgroup/test/memory.swap.max": swap,
                "/sys/fs/cgroup/test/cgroup.procs": members,
                "/proc/100/coredump_filter": mask,
                "/proc/100/limits": f"Max core file size 0 {core} bytes",
            }
            with self.subTest(files=files), patch.object(Path, "read_text", lambda path: files[str(path)]):
                self.assertEqual(route.client_protected(100), expected)

    def test_cloudflare_rejects_log_overrides_and_unverified_environment_files(self):
        yaml = Mock()
        yaml.safe_load.return_value = {"ingress": [{
            "hostname": route.CONFIG["origin"].removeprefix("https://"),
            "service": f'http://127.0.0.1:{route.CONFIG["port"]}',
        }]}
        with (patch.dict("sys.modules", {"yaml": yaml}),
              patch.object(route, "protected", return_value=True),
              patch.object(route, "no_hibernation", return_value=True),
              patch.object(Path, "read_bytes", return_value=b"cloudflared\0/etc/cloudflared/config.yml\0"),
              patch.object(Path, "read_text", return_value="101"),
              patch.object(route.subprocess, "check_output") as show):
            show.side_effect = ["Environment=OTHER=1\nPassEnvironment=", "LANG=C"]
            self.assertTrue(route.cloudflare_ready())
            self.assertIn("PassEnvironment", show.call_args_list[0].args[0])
            self.assertEqual(show.call_args.args[0], ["/usr/bin/systemctl", "show-environment"])
            for unit, manager in (
                ("Environment=TUNNEL_LOGLEVEL=debug", ""),
                ("Environment=TUNNEL_TRANSPORT_LOGLEVEL=info", ""),
                ("Environment=TUNNEL_LOGFILE=/tmp/example", ""),
                ("Environment=\nEnvironmentFiles=/etc/example", ""),
                ("Environment=\nPassEnvironment=OTHER", ""),
                ("Environment=", "LANG=C\nTUNNEL_TRANSPORT_LOGLEVEL=debug"),
                ("Environment=", "TUNNEL_LOGFILE=/tmp/example"),
                ("PassEnvironment=", ""),
            ):
                with self.subTest(unit=unit, manager=manager):
                    show.side_effect = [unit, manager]
                    self.assertFalse(route.cloudflare_ready())

    def test_dc1_check_failure_withdraws_proof_without_restarting_verified_forward(self):
        with (patch.dict(route.os.environ, {"RUNTIME_DIRECTORY": "/run/test"}),
              patch.object(route.subprocess, "Popen") as popen,
              patch.object(route.subprocess, "run") as forward,
              patch.object(route.select, "select", return_value=([1], [], [])),
              patch.object(route, "tunnel_peer", return_value=31000),
              patch.object(route, "sockets", return_value=[
                  f'LISTEN 0 128 127.0.0.1:{route.CONFIG["port"]} 0.0.0.0:* users:(("ssh",pid=100,fd=8))',
              ]),
              patch.object(route, "client_protected", side_effect=[True, True, False, OSError, True]) as client_check,
              patch.object(route, "cloudflare_ready", side_effect=[True, ValueError, True]),
              patch.object(route.time, "sleep", side_effect=[None, None, None, None, KeyboardInterrupt]),
              patch("builtins.print") as output):
            client = popen.return_value.__enter__.return_value
            client.pid = 100
            client.stdout.readline.return_value = b"31000\n"
            client.stdout.read.return_value = b"+"
            with self.assertRaises(KeyboardInterrupt):
                route.forward()
            self.assertEqual(client.stdin.write.call_args_list, [call(b"1"), call(b"0"), call(b"0"),
                                                                 call(b"0"), call(b"1")])
            self.assertEqual(client_check.call_args_list, [call(100)] * 5)
            self.assertEqual(output.call_count, 3)
            forward.assert_called_once()
            self.assertIn("-oClearAllForwardings=yes", popen.call_args.args[0])
            self.assertNotIn("-oClearAllForwardings=yes", forward.call_args.args[0])
            self.assertIn("/dev/null", forward.call_args.args[0])

    def test_forward_requires_exact_peer_and_loopback_before_publishing(self):
        for reply, peer, listener, expected in (
            (b"31000\n", 31000, "127.0.0.1", True),
            (b"", 31000, "127.0.0.1", False),
            (b"31000\n", 31001, "127.0.0.1", False),
            (b"31000\n", 31000, "0.0.0.0", False),
        ):
            with (self.subTest(reply=reply, peer=peer, listener=listener),
                  patch.dict(route.os.environ, {"RUNTIME_DIRECTORY": "/run/test"}),
                  patch.object(route.subprocess, "Popen") as popen,
                  patch.object(route.subprocess, "run") as forward,
                  patch.object(route.select, "select", return_value=([1], [], [])),
                  patch.object(route, "tunnel_peer", return_value=peer),
                  patch.object(route, "client_protected", return_value=True),
                  patch.object(route, "cloudflare_ready", return_value=True),
                  patch.object(route, "sockets", return_value=[
                      f'LISTEN 0 128 {listener}:{route.CONFIG["test_port"]} 0.0.0.0:* users:(("ssh",pid=100,fd=8))',
                  ])):
                client = popen.return_value.__enter__.return_value
                client.pid = 100
                client.stdout.readline.return_value = reply
                client.stdout.read.return_value = b"+"
                if expected:
                    with patch("builtins.print"):
                        route.forward(check=True)
                    client.stdin.write.assert_called_once_with(b"0")
                else:
                    with self.assertRaises(RuntimeError):
                        route.forward(check=True)
                    client.stdin.write.assert_not_called()
                    if not reply or peer != 31000:
                        forward.assert_not_called()
                client.terminate.assert_called_once()
