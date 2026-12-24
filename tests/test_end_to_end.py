"""End-to-end test with dummy data and a real SSH server. Needs root, sshd and rsync.

Run: python3 tests/test_end_to_end.py
"""

import getpass
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "standby.py"
PORT = "22999"


def make_paperless(root, documents, extra_migration=None):
    (root / "data").mkdir(parents=True)
    (root / "media/documents/originals").mkdir(parents=True)
    db = sqlite3.connect(root / "data/db.sqlite3")
    db.execute(
        "CREATE TABLE documents_document (id INTEGER PRIMARY KEY, title TEXT, filename TEXT,"
        " checksum TEXT, archive_filename TEXT, archive_checksum TEXT)"
    )
    db.execute("CREATE TABLE django_migrations (id INTEGER PRIMARY KEY, app TEXT, name TEXT)")
    db.execute("INSERT INTO django_migrations (app, name) VALUES ('documents', '0001')")
    if extra_migration:
        db.execute("INSERT INTO django_migrations (app, name) VALUES ('documents', ?)", [extra_migration])
    db.commit()
    db.close()
    for number in range(1, documents + 1):
        add_document(root, number)


def add_document(root, number):
    content = os.urandom(2000)
    name = f"2026/Büro & Co {number}.pdf"
    path = root / "media/documents/originals" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    execute(root, "INSERT INTO documents_document VALUES (?, ?, ?, ?, NULL, NULL)",
            [number, f"Doc {number}", name, hashlib.md5(content).hexdigest()])


def execute(root, sql, values=()):
    db = sqlite3.connect(root / "data/db.sqlite3", timeout=30)
    rows = db.execute(sql, values).fetchall()
    db.commit()
    db.close()
    return rows


def count(root):
    return execute(root, "SELECT count(*) FROM documents_document")[0][0]


def files(root):
    return sorted(p.name for p in (root / "media/documents").rglob("*") if p.is_file())


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.primary, self.standby = self.tmp / "primary", self.tmp / "standby"
        make_paperless(self.primary, 10)
        (self.primary / "snapshot").mkdir()
        make_paperless(self.standby, 0)
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.status = self.tmp / "status"
        self.status.mkdir()

        keys = self.tmp / "ssh"
        keys.mkdir(mode=0o700)
        subprocess.run(["ssh-keygen", "-qt", "ed25519", "-N", "", "-f", keys / "host"], check=True)
        (keys / "sshd_config").write_text(
            f"Port {PORT}\nListenAddress 127.0.0.1\nHostKey {keys}/host\nPidFile none\n"
            f"AuthorizedKeysFile {keys}/authorized\nStrictModes no\nUsePAM no\n"
        )
        Path("/run/sshd").mkdir(exist_ok=True)
        self.sshd = subprocess.Popen(
            ["/usr/sbin/sshd", "-D", "-f", keys / "sshd_config"], stderr=subprocess.DEVNULL
        )
        time.sleep(0.7)
        self.env = {
            **os.environ,
            "PRIMARY_HOST": "127.0.0.1", "PRIMARY_SSH_PORT": PORT, "PRIMARY_SSH_USER": getpass.getuser(),
            "STANDBY_DATA_DIR": str(self.standby / "data"), "STANDBY_MEDIA_DIR": str(self.standby / "media"),
            "STANDBY_STATE_DIR": str(self.state), "STANDBY_STATUS_DIR": str(self.status),
            "RETRY_SECONDS": "0",
            # Like paperless 3, which refuses to start without a secret key.
            "STANDBY_REINDEX_CMD": f"sh -c 'test -n \"$PAPERLESS_SECRET_KEY\" && touch {self.tmp}/reindexed'",
        }
        line = self.run_ok("keygen").splitlines()[-1]
        forced = f"env STANDBY_SOURCE_DIR={self.primary} {sys.executable} {SCRIPT} serve"
        (keys / "authorized").write_text(
            line.replace(
                "docker exec -i -e SSH_ORIGINAL_COMMAND"
                " $(docker ps -q -f label=paperless-ngx-standby=source) standby serve", forced) + "\n"
        )

    def mount_read_only(self):
        """Give the primary's data the same read-only mount as in compose.source.yml."""
        real = self.tmp / "real-data"
        shutil.move(self.primary / "data", real)
        (self.primary / "data").mkdir()
        if subprocess.run(["mount", "--bind", "-o", "ro", real, self.primary / "data"]).returncode:
            self.skipTest("Not allowed to mount")
        self.addCleanup(subprocess.run, ["umount", self.primary / "data"], check=True)
        with self.assertRaises(OSError):
            (self.primary / "data/x").touch()
        return real / "db.sqlite3"

    def tearDown(self):
        self.sshd.terminate()
        self.sshd.wait()

    def run_standby(self, *args):
        return subprocess.run([sys.executable, SCRIPT, *args], env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)

    def run_ok(self, *args):
        result = self.run_standby(*args)
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    def run_refused(self, text, *args):
        result = self.run_standby(*args)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(text, result.stdout)

    def test_sync_adds_changes_and_deletes(self):
        self.run_ok("sync")
        self.assertEqual(count(self.standby), 10)
        self.assertTrue((self.tmp / "reindexed").exists())
        self.run_ok("verify")
        self.run_ok("status")

        add_document(self.primary, 11)
        execute(self.primary, "UPDATE documents_document SET title='New' WHERE id=2")
        execute(self.primary, "DELETE FROM documents_document WHERE id=1")
        (self.primary / "media/documents/originals/2026/Büro & Co 1.pdf").unlink()
        execute(self.standby, "UPDATE documents_document SET title='Local edit' WHERE id=3")
        self.run_ok("sync")
        self.assertEqual(files(self.standby), files(self.primary))
        query = "SELECT * FROM documents_document ORDER BY id"
        self.assertEqual(execute(self.standby, query), execute(self.primary, query))

    def history(self):
        return [json.loads(line) for line in (self.status / "history.jsonl").read_text().splitlines()]

    def page_state(self):
        return json.loads((self.status / "status.json").read_text())["state"]

    def test_idle_wal_database(self):
        """Paperless 3 uses WAL. With no connection open there is no -wal file."""
        for root in (self.primary, self.standby):
            execute(root, "PRAGMA journal_mode=WAL")
        path = self.mount_read_only()
        self.assertFalse(Path(f"{path}-wal").exists())
        self.run_ok("sync")
        self.assertEqual(count(self.standby), 10)
        self.assertEqual(execute(self.standby, "PRAGMA journal_mode"), [("wal",)])

    def test_busy_wal_database(self):
        """Like Django: a new connection for every request, closed right after."""
        for root in (self.primary, self.standby):
            execute(root, "PRAGMA journal_mode=WAL")
        execute(self.primary, "CREATE TABLE pair (a INTEGER, b INTEGER, filler BLOB)")
        execute(self.primary, "CREATE TABLE last (a INTEGER)")
        execute(self.primary, "INSERT INTO last VALUES (0)")
        path, stop, written = self.mount_read_only(), threading.Event(), []

        def writer():
            while not stop.is_set():
                db = sqlite3.connect(path, timeout=30)
                number = len(written) + 1
                with db:
                    db.execute("INSERT INTO pair VALUES (?, ?, randomblob(20000))", [number, number])
                    db.execute("UPDATE last SET a = ?", [number])
                db.close()
                written.append(number)
                time.sleep(0.02)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            for _ in range(4):
                time.sleep(0.2)
                before = len(written)
                self.run_ok("sync")
                rows, highest = execute(self.standby, "SELECT count(*), max(a) FROM pair")[0]
                self.assertEqual(rows, highest)
                self.assertEqual(execute(self.standby, "SELECT a FROM last"), [(highest,)])
                self.assertGreaterEqual(highest, before)
                self.assertEqual(execute(self.standby, "PRAGMA integrity_check"), [("ok",)])
        finally:
            stop.set()
            thread.join()

    def test_history(self):
        self.run_ok("sync")
        add_document(self.primary, 11)
        add_document(self.primary, 12)
        execute(self.primary, "DELETE FROM documents_document WHERE id=1")
        self.run_ok("sync")
        self.sshd.terminate()
        self.sshd.wait()
        self.run_refused("FAILED: ssh", "sync")
        first, second, third = self.history()
        self.assertEqual((first["result"], first["documents"], first["added"]), ("ok", 10, 10))
        self.assertEqual((second["documents"], second["added"], second["removed"]), (11, 2, 1))
        self.assertEqual((third["result"], third["error"]), ("failed", "ssh ended with exit code 255"))
        text = (self.status / "logs" / third["log"]).read_text()
        self.assertIn("Connection refused", text)
        self.assertIn("FAILED: ssh", text)
        self.assertIn("6/6", (self.status / "logs" / second["log"]).read_text())

    def test_history_is_limited(self):
        self.run_ok("sync")
        self.run_ok("promote")
        for _ in range(3):
            line = (self.status / "history.jsonl").read_text()
            (self.status / "history.jsonl").write_text(line * 12)
            self.run_refused("was promoted", "sync")
        self.assertEqual(len(self.history()), 30)
        self.assertEqual({p.name for p in (self.status / "logs").iterdir()}, {r["log"] for r in self.history()})

    def test_both_sides_in_use(self):
        self.run_ok("sync")
        stop, errors, reads = threading.Event(), [], []

        def write_primary():
            while not stop.is_set():
                try:
                    execute(self.primary, "UPDATE documents_document SET title=title||'x' WHERE id=5")
                except sqlite3.Error as error:
                    errors.append(error)
                time.sleep(0.01)

        def read_standby():
            db = sqlite3.connect(self.standby / "data/db.sqlite3", timeout=30)
            while not stop.is_set():
                try:
                    reads.append(db.execute("SELECT count(*) FROM documents_document").fetchone()[0])
                except sqlite3.Error as error:
                    errors.append(error)
                time.sleep(0.01)
            db.close()

        threads = [threading.Thread(target=f) for f in (write_primary, read_standby)]
        [t.start() for t in threads]
        for _ in range(3):
            self.run_ok("sync")
        stop.set()
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(set(reads), {10})
        self.assertEqual(execute(self.standby, "PRAGMA integrity_check"), [("ok",)])

    def test_refuses_foreign_archive(self):
        add_document(self.standby, 1)
        self.run_refused("Wrong server?", "sync")
        self.assertEqual(count(self.standby), 1)

    def test_refuses_version_mismatch(self):
        execute(self.primary, "INSERT INTO django_migrations (app, name) VALUES ('documents', '0002')")
        self.run_refused("different paperless versions", "sync")
        self.assertEqual(count(self.standby), 0)

    def test_refuses_shrink(self):
        self.run_ok("sync")
        execute(self.primary, "DELETE FROM documents_document WHERE id > 3")
        self.run_refused("would drop from 10 to 3", "sync")
        self.assertEqual((count(self.standby), len(files(self.standby))), (10, 10))
        self.run_ok("sync", "--allow-shrink")
        self.assertEqual(count(self.standby), 3)

    def test_lost_media_on_primary_keeps_standby(self):
        self.run_ok("sync")
        shutil.rmtree(self.primary / "media/documents")
        self.run_refused("primary itself lacks files", "sync")
        self.assertEqual(len(files(self.standby)), 10)

    def test_promote_blocks_sync(self):
        self.run_ok("sync")
        self.assertEqual(self.page_state(), "standby")
        self.run_ok("promote")
        self.assertEqual(self.page_state(), "promoted")
        self.run_refused("was promoted", "sync")
        self.assertEqual(self.page_state(), "promoted")
        self.run_refused("deletes everything added here", "demote")
        self.run_ok("demote", "--discard-changes")
        self.run_ok("sync")

    def test_verify_finds_damage(self):
        self.run_ok("sync")
        (self.standby / "media/documents/originals/2026/Büro & Co 4.pdf").write_bytes(b"broken")
        self.run_refused("document 4: checksum differs", "verify")

    def test_verify_accepts_sha256(self):
        """Paperless 3 stores SHA-256 checksums, paperless 2 stored MD5."""
        for number, name in execute(self.primary, "SELECT id, filename FROM documents_document"):
            content = (self.primary / "media/documents/originals" / name).read_bytes()
            execute(self.primary, "UPDATE documents_document SET checksum = ? WHERE id = ?",
                    [hashlib.sha256(content).hexdigest(), number])
        self.run_ok("sync")
        self.run_ok("verify")
        next((self.standby / "media").rglob("*.pdf")).write_bytes(b"broken")
        self.run_refused("checksum differs", "verify")

    def test_primary_unreachable(self):
        self.run_ok("sync")
        self.sshd.terminate()
        self.sshd.wait()
        self.run_refused("FAILED: ssh", "sync")
        self.assertEqual(count(self.standby), 10)

    def test_status_reports_old_sync(self):
        self.run_ok("sync")
        marker = self.standby / "data/.paperless-ngx-standby.json"
        content = json.loads(marker.read_text())
        marker.write_text(json.dumps({**content, "last_success": time.time() - 30 * 3600}))
        self.run_refused("too old", "status")

    def test_key_is_read_only(self):
        ssh = ["ssh", "-p", PORT, "-i", self.state / "id_ed25519", "-o", "BatchMode=yes",
               "-o", f"UserKnownHostsFile={self.state}/known_hosts"]
        target = f"{getpass.getuser()}@127.0.0.1"
        for command in ("id", "", "snapshot; id", "rsync --server . media/", "bash -i"):
            result = subprocess.run([*ssh, target, command], capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=20)
            self.assertNotEqual(result.returncode, 0, command)
            self.assertNotIn("uid=", result.stdout)
        remote = " ".join(str(part) for part in ssh)
        (self.tmp / "evil").write_text("x")
        upload = subprocess.run(["rsync", "-e", remote, self.tmp / "evil", f"{target}:media/evil"],
                                capture_output=True)
        self.assertNotEqual(upload.returncode, 0)
        self.assertFalse((self.primary / "media/evil").exists())
        out = self.tmp / "out"
        subprocess.run(["rsync", "-e", remote, f"{target}:../../../../../../etc/passwd", out],
                       capture_output=True)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
