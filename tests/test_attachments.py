import asyncio
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.attachments.service import Attachments
from app.attachments.storage import AttachmentStorage
from app.conversation.model import ChatTurn
from app.conversation.store import ChatStore
from app.main import AttachmentDownload, GUEST_COOKIE, app


ORIGIN = "https://127.0.0.1:8016"
ROOT = Path(__file__).resolve().parents[1]


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.root / "chats.sqlite3"

    def client(self):
        return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})

    @contextmanager
    def browser(self):
        settings = json.loads((ROOT / "config/settings.json").read_text())
        with (
            patch.dict(app.state._state),
            patch.dict(os.environ, {
                "OMNICHAT_CHAT_DB": str(self.database), "OMNICHAT_TRANSCRIPTION_QUEUE": "",
                "OMNICHAT_RUN_PYTHON": "", "OMNICHAT_PUBLIC_ORIGIN": "",
            }),
            patch("app.main.load_deepseek_key", return_value=""),
            patch("app.main.load_settings", return_value=settings),
            self.client() as client,
        ):
            yield client

    def new_chat(self, client):
        reply = client.post("/api/conversations")
        self.assertEqual(reply.status_code, 201)
        chat_id = reply.json()["id"]
        owner = app.state.chat_store.owner(client.cookies[GUEST_COOKIE])
        return owner, chat_id, f"/api/conversations/{chat_id}"

    def publish(self, owner, chat_id, data=b"x\n1\n", *, name="data.csv"):
        file_id = app.state.attachments.publish_upload(owner, chat_id, name=name, format="csv", data=data)
        self.assertIsNotNone(file_id)
        return file_id

    def test_startup_creates_private_database_directory(self):
        self.database = self.root / "new" / "data" / "chats.sqlite3"
        previous_umask = os.umask(0o022)
        try:
            with self.browser():
                self.assertTrue(self.database.is_file())
                self.assertEqual(stat.S_IMODE(self.database.parent.stat().st_mode), 0o700)
        finally:
            os.umask(previous_umask)

    def test_startup_takes_store_lock_before_sweeping_orphans(self):
        storage = AttachmentStorage(self.database)
        with storage.locked():
            orphan = storage.root / str(uuid4())
            staged = storage.root / f".stage-{uuid4()}"
            orphan.write_bytes(b"uncommitted")
            staged.write_bytes(b"unfinished")
            with self.assertRaisesRegex(RuntimeError, "already owns this store"), self.browser():
                self.fail("Startup should refuse a locked store.")
            self.assertTrue(orphan.exists())
            self.assertTrue(staged.exists())

        with self.browser():
            self.assertFalse(orphan.exists())
            self.assertFalse(staged.exists())

    def test_store_rejects_nonprivate_root_and_nonregular_lock(self):
        storage = AttachmentStorage(self.database)
        storage.root.mkdir(mode=0o700)
        storage.root.chmod(0o750)
        with self.assertRaisesRegex(RuntimeError, "private directory"), storage.locked():
            self.fail("Storage should refuse a group-readable root.")
        storage.root.chmod(0o700)
        different_uid = storage.root.stat().st_uid + 1
        with (
            patch("app.attachments.storage.os.geteuid", return_value=different_uid),
            self.assertRaisesRegex(RuntimeError, "owned by OmniChat"),
            storage.locked(),
        ):
            self.fail("Storage should refuse a root owned by another user.")
        os.mkfifo(storage.root / ".lock", 0o600)
        with self.assertRaisesRegex(RuntimeError, "regular file"), storage.locked():
            self.fail("Storage should refuse a FIFO as its lock file.")

    def test_same_name_files_survive_restart_and_access_stays_within_chat(self):
        self.enterContext(patch("app.main.is_direct_local_request", return_value=True))
        with self.browser() as client, closing(self.client()) as other:
            owner, chat_id, url = self.new_chat(client)
            _, _, same_owner_other_chat = self.new_chat(client)
            other_owner, other_chat, other_url = self.new_chat(other)
            one = self.publish(owner, chat_id, b"one", name="café.csv")
            two = self.publish(other_owner, other_chat, b"two", name="café.csv")
            file_url = f"{url}/files/{one}/download"
            self.assertEqual(client.get(f"{same_owner_other_chat}/files/{one}/download").status_code, 404)
            self.assertEqual(client.get(f"{url}/files/{two}/download").status_code, 404)
            self.assertEqual(other.get(f"{url}/files").status_code, 404)
            self.assertEqual(other.get(file_url).status_code, 404)
            self.assertEqual(other.get(f"{other_url}/files/{two}/download").content, b"two")
            self.assertNotEqual(one, two)
            self.assertEqual(client.post(f"{url}/files", headers={"X-Upload-Name": "data.csv"}, content=b"not accepted").status_code, 403)
            cookie = client.cookies[GUEST_COOKIE]

        with self.browser() as client:
            client.headers["cookie"] = f"{GUEST_COOKIE}={cookie}"
            listed = client.get(f"{url}/files")
            self.assertEqual(listed.headers["cache-control"], "no-store")
            [file] = listed.json()
            self.assertEqual((file["id"], file["kind"], file["name"], file["size_bytes"]),
                             (str(one), "upload", "café.csv", 3))
            self.assertNotIn("path", file)
            download = client.get(file_url)
            self.assertEqual(download.content, b"one")
            self.assertEqual(download.headers["content-disposition"], "attachment; filename*=UTF-8''caf%C3%A9.csv")
            self.assertEqual(download.headers["x-content-type-options"], "nosniff")
            self.assertEqual(download.headers["cache-control"], "no-store")

    def test_delete_revokes_access_with_processing_off_and_preserves_open_download(self):
        with self.browser() as client:
            owner, chat_id, url = self.new_chat(client)
            file_id = self.publish(owner, chat_id)
            attachments = app.state.attachments
            path = attachments.storage.root / str(file_id)
            self.assertIsNone(app.state.transcription)
            self.assertIsNone(app.state.sandbox_pool)
            _, reader = attachments.open(owner, chat_id, file_id)
            with reader:
                self.assertEqual(client.delete(url).status_code, 204)
                self.assertNotIn(str(file_id), app.state.chat_store.file_ids())
                self.assertFalse(path.exists())
                self.assertEqual(reader.read(), b"x\n1\n")
            self.assertEqual(client.get(f"{url}/files/{file_id}/download").status_code, 404)

    def test_cancelled_download_closes_descriptor_and_chat_can_be_deleted(self):
        with self.browser() as client:
            owner, chat_id, url = self.new_chat(client)
            file_id = self.publish(owner, chat_id)
            record, reader = app.state.attachments.open(owner, chat_id, file_id)

            async def interrupted_send(message):
                raise asyncio.CancelledError

            async def unexpected_receive():
                self.fail("ASGI 2.4 sends until cancelled")

            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(AttachmentDownload(record, reader)(
                    {"type": "http", "asgi": {"spec_version": "2.4"}}, unexpected_receive, interrupted_send,
                ))
            self.assertTrue(reader.closed)

            async def disconnect_during_body(response):
                sending_body = asyncio.Event()

                async def blocked_send(message):
                    if message["type"] == "http.response.body":
                        sending_body.set()
                        await asyncio.Future()

                async def disconnect():
                    await sending_body.wait()
                    return {"type": "http.disconnect"}

                await asyncio.wait_for(response(
                    {"type": "http", "asgi": {"spec_version": "2.3"}}, disconnect, blocked_send,
                ), timeout=2)

            record, reader = app.state.attachments.open(owner, chat_id, file_id)
            asyncio.run(disconnect_during_body(AttachmentDownload(record, reader)))
            self.assertTrue(reader.closed)
            self.assertEqual(client.delete(url).status_code, 204)

    def test_truncated_or_nonregular_file_is_not_served(self):
        with self.browser() as client:
            owner, chat_id, url = self.new_chat(client)
            file_id = self.publish(owner, chat_id, b"valid")
            storage = app.state.attachments.storage
            path = storage.root / str(file_id)
            download = f"{url}/files/{file_id}/download"
            descriptors = len(os.listdir("/proc/self/fd"))
            path.write_bytes(b"no")
            self.assertEqual(client.get(download).status_code, 404)
            path.unlink()
            other = self.root / "elsewhere"
            other.write_bytes(b"valid")
            path.symlink_to(other)
            self.assertEqual(client.get(download).status_code, 404)
            self.assertEqual(other.read_bytes(), b"valid")

            empty_id = self.publish(owner, chat_id, b"")
            empty_path = storage.root / str(empty_id)
            empty_download = f"{url}/files/{empty_id}/download"
            empty_path.unlink()
            empty_path.mkdir()
            self.assertEqual(client.get(empty_download).status_code, 404)
            empty_path.rmdir()
            os.mkfifo(empty_path, 0o600)
            open_file = os.open

            def open_nonblocking(target, flags, *args, **kwargs):
                if target == empty_path:
                    self.assertTrue(flags & os.O_NONBLOCK)
                return open_file(target, flags, *args, **kwargs)

            with patch("app.attachments.storage.os.open", side_effect=open_nonblocking):
                self.assertEqual(client.get(empty_download).status_code, 404)
            self.assertEqual(len(os.listdir("/proc/self/fd")), descriptors)

    def test_publication_refuses_another_guest_and_removes_unmatched_blob(self):
        with self.browser() as client, closing(self.client()) as other:
            owner, _, _ = self.new_chat(client)
            foreign_owner, foreign_chat_id, _ = self.new_chat(other)
            attachments = app.state.attachments
            file_id = uuid4()
            with patch("app.attachments.service.uuid4", return_value=file_id):
                self.assertIsNone(attachments.publish_upload(
                    owner, foreign_chat_id, name="name.csv", format="csv", data=b"private",
                ))
            self.assertEqual(attachments.list_files(foreign_owner, foreign_chat_id), [])
            self.assertFalse((attachments.storage.root / str(file_id)).exists())

    def test_chat_deletion_reclaims_other_files_after_one_removal_fails(self):
        with self.browser() as client:
            owner, chat_id, url = self.new_chat(client)
            first = self.publish(owner, chat_id)
            second = self.publish(owner, chat_id)
            storage = app.state.attachments.storage
            remove = storage.remove
            failed = []

            def fail_first(file_id):
                if not failed:
                    failed.append(file_id)
                    raise PermissionError("test unlink failure")
                remove(file_id)

            with (
                patch.object(storage, "remove", side_effect=fail_first) as reclaim,
                self.assertLogs("app.attachments.service", level="ERROR"),
            ):
                self.assertEqual(client.delete(url).status_code, 204)
            self.assertEqual(reclaim.call_count, 2)
            self.assertEqual(app.state.chat_store.file_ids(), set())
            self.assertEqual([file_id for file_id in (first, second) if (storage.root / str(file_id)).exists()], failed)

    def test_database_enforces_same_chat_and_output_provenance(self):
        store = ChatStore(self.database)
        owner, _ = store.create_chat(None, "first", "model")
        store.create_chat(owner, "second", "model")
        turn = ChatTurn("Prompt", "Reply", "model", [])
        store.save_turn(owner, "second", turn)
        [origin] = store.turns(owner, "second")
        store.add_file(owner, "first", "input", "upload", "name.csv", "csv", 3)
        with self.assertRaises(sqlite3.IntegrityError):
            store.save_turn(owner, "second", turn, file_ids=("input",))
        self.assertEqual(store.turns(owner, "second"), [origin])
        for invalid_turn_id in (None, origin.id):
            with self.subTest(invalid_turn_id=invalid_turn_id), self.assertRaises(sqlite3.IntegrityError):
                store.add_file(owner, "first", "bad", "output", "name.csv", "csv", 3, origin_turn_id=invalid_turn_id)
        store.add_file(owner, "second", "output", "output", "name.csv", "csv", 3, origin_turn_id=origin.id)
        store.save_turn(owner, "first", turn, file_ids=("input",))
        store.save_turn(owner, "first", turn, file_ids=("input",))
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turn_files").fetchone()[0], 2)
            db.execute("DELETE FROM files WHERE id = 'input'")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turn_files").fetchone()[0], 0)
        self.assertEqual(len(store.turns(owner, "first")), 2)

    def test_sweep_reclaims_only_uncommitted_files_and_lock_covers_aliases(self):
        storage = AttachmentStorage(self.database)
        with storage.locked():
            store = ChatStore(self.database)
            service = Attachments(store, storage)
            owner, _ = store.create_chat(None, "chat", "model")
            kept = service.publish_upload(owner, "chat", name="kept.csv", format="csv", data=b"keep")
            orphan = uuid4()
            with (
                patch("app.attachments.service.uuid4", return_value=orphan),
                patch.object(store, "add_file", side_effect=sqlite3.OperationalError("commit interrupted")),
                self.assertRaises(sqlite3.OperationalError),
            ):
                service.publish_upload(owner, "chat", name="partial.csv", format="csv", data=b"orphan")
            staged = storage.root / f".stage-{uuid4()}"
            staged.write_bytes(b"unfinished")
            unrelated = storage.root / "operator-note"
            unrelated.write_text("leave intact")
            alias = self.root / "alias.sqlite3"
            alias.symlink_to(self.database)
            competing = subprocess.run(
                [sys.executable, "-B", "-c",
                 "from pathlib import Path; import sys; from app.attachments.storage import AttachmentStorage; "
                 "lock = AttachmentStorage(Path(sys.argv[1])).locked(); lock.__enter__()",
                 str(alias)],
                cwd=ROOT, capture_output=True, text=True, timeout=5,
            )
            self.assertNotEqual(competing.returncode, 0)
            self.assertIn("already owns this store", competing.stderr)
            self.assertTrue(staged.exists())
            self.assertEqual(store.file_ids(), {str(kept)})

        with AttachmentStorage(self.database).locked() as restarted:
            Attachments(ChatStore(self.database), restarted).sweep()
            self.assertFalse((restarted.root / str(orphan)).exists())
            self.assertFalse(staged.exists())
            self.assertEqual(unrelated.read_text(), "leave intact")
            with restarted.open(kept, 4) as downloaded:
                self.assertEqual(downloaded.read(), b"keep")

    def test_publication_syncs_file_and_final_directory_before_database_write(self):
        storage = AttachmentStorage(self.database)
        with storage.locked():
            store = ChatStore(self.database)
            service = Attachments(store, storage)
            owner, _ = store.create_chat(None, "chat", "model")
            file_id = uuid4()
            final = storage.root / str(file_id)
            order = []
            real_sync = os.fsync
            add_file = store.add_file

            def sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    self.assertTrue(final.is_file())
                    order.append("directory")
                else:
                    self.assertFalse(final.exists())
                    order.append("file")
                real_sync(fd)

            def insert(*args, **kwargs):
                order.append("database")
                return add_file(*args, **kwargs)

            with (
                patch("app.attachments.service.uuid4", return_value=file_id),
                patch("app.attachments.storage.os.fsync", side_effect=sync),
                patch.object(store, "add_file", side_effect=insert),
            ):
                service.publish_upload(owner, "chat", name="name.csv", format="csv", data=b"keep")
            self.assertEqual(order, ["file", "directory", "database"])
            self.assertEqual(store.file_ids(), {str(file_id)})
