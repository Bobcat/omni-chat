from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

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

    def test_forward_requires_exact_peer_and_loopback_before_publishing(self):
        for peer, listener, expected in ((31000, "127.0.0.1", True), (31001, "127.0.0.1", False),
                                         (31000, "0.0.0.0", False)):
            with (self.subTest(peer=peer, listener=listener),
                  patch.dict(route.os.environ, {"RUNTIME_DIRECTORY": "/run/test"}),
                  patch.object(route.subprocess, "Popen") as popen,
                  patch.object(route.subprocess, "run") as forward,
                  patch.object(route.select, "select", return_value=([1], [], [])),
                  patch.object(route, "tunnel_peer", return_value=peer),
                  patch.object(route, "cloudflare_ready", return_value=True),
                  patch.object(route, "sockets", return_value=[
                      f'LISTEN 0 128 {listener}:{route.CONFIG["test_port"]} 0.0.0.0:* users:(("ssh",pid=100,fd=8))',
                  ])):
                client = popen.return_value.__enter__.return_value
                client.pid = 100
                client.stdout.readline.return_value = b"31000\n"
                client.stdout.read.return_value = b"+"
                if expected:
                    with patch("builtins.print"):
                        route.forward(check=True)
                    client.stdin.write.assert_called_once_with(b"0")
                else:
                    with self.assertRaises(RuntimeError):
                        route.forward(check=True)
                    client.stdin.write.assert_not_called()
                    if peer != 31000:
                        forward.assert_not_called()
                client.terminate.assert_called_once()
