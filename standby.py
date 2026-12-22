#!/usr/bin/env python3
"""paperless-ngx-standby: one-way sync of a paperless-ngx (SQLite) archive.

On the standby:  keygen | sync | verify | status | promote | demote
On the primary:  serve  (only called through SSH, read-only)
"""

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ENV = os.environ.get
DATA = Path(ENV("STANDBY_DATA_DIR", "/usr/src/paperless/data"))
MEDIA = Path(ENV("STANDBY_MEDIA_DIR", "/usr/src/paperless/media"))
STATE = Path(ENV("STANDBY_STATE_DIR", "/state"))  # SSH key, staging copy, lock
SOURCE = Path(ENV("STANDBY_SOURCE_DIR", "/source"))  # primary only: data, media, snapshot
MARKER = DATA / ".paperless-ngx-standby.json"
REINDEX = ENV(
    "STANDBY_REINDEX_CMD",
    "python3 /usr/src/paperless/src/manage.py document_index reindex --no-progress-bar",
)


class Refused(Exception):
    """A check failed. Nothing further is changed."""


class Retry(Refused):
    """The primary changed while we were copying. Worth another attempt."""


def log(message):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


# --- database -------------------------------------------------------------

def open_ro(path):
    if not Path(path).is_file():
        raise Refused(f"Database not found: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)


def copy_database(source, target, seconds=120):
    """Copy a SQLite database with SQLite's online backup API.

    Safe while either side is in use. The target changes in one transaction:
    if this is interrupted, it keeps its old content.
    """
    deadline = time.monotonic() + seconds

    def check_deadline(status, remaining, total):
        if remaining and time.monotonic() > deadline:
            raise Refused(f"Database stayed locked for {seconds} seconds: {target}")

    src, dst = open_ro(source), sqlite3.connect(target, timeout=5)
    try:
        src.backup(dst, progress=check_deadline)
    finally:
        dst.close()
        src.close()


def count_documents(path):
    db = open_ro(path)
    try:
        return db.execute("SELECT count(*) FROM documents_document").fetchone()[0]
    finally:
        db.close()


def migrations(path):
    db = open_ro(path)
    try:
        return set(db.execute("SELECT app, name FROM django_migrations"))
    finally:
        db.close()


def check_files(database, media, checksums=False):
    """Return a list of problems: files the database knows but the disk lacks."""
    db = open_ro(database)
    try:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise Refused(f"Database is damaged: {database}")
        rows = db.execute(
            "SELECT id, filename, checksum, archive_filename, archive_checksum"
            " FROM documents_document"
        ).fetchall()
    finally:
        db.close()
    problems = []
    for doc_id, original, checksum, archive, archive_checksum in rows:
        wanted = [("originals", original, checksum)]
        if archive:
            wanted.append(("archive", archive, archive_checksum))
        for folder, name, expected in wanted:
            path = Path(media) / "documents" / folder / (name or "")
            if not name or not path.is_file():
                problems.append(f"document {doc_id}: missing {folder}/{name}")
            elif checksums and expected and file_hash(path, expected) != expected:
                problems.append(f"document {doc_id}: checksum differs {folder}/{name}")
    return problems


def file_hash(path, expected):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256" if len(expected) == 64 else "md5").hexdigest()


# --- primary side ---------------------------------------------------------

def serve(_args):
    """Answer one SSH request: a database snapshot, or a read-only rsync."""
    request = ENV("SSH_ORIGINAL_COMMAND", "")
    if request == "snapshot":
        folder = SOURCE / "snapshot"
        partial, final = folder / "db.partial", folder / "db.sqlite3"
        partial.unlink(missing_ok=True)
        copy_database(SOURCE / "data" / "db.sqlite3", partial)
        problems = check_files(partial, SOURCE / "media")
        os.replace(partial, final)
        print(json.dumps({"documents": count_documents(final), "problems": problems}))
    elif request.startswith("rsync --server --sender "):
        # Its first line names /usr/bin/python3, which the paperless image lacks.
        os.execv(sys.executable, [sys.executable, shutil.which("rrsync"), "-ro", str(SOURCE)])
    else:
        raise Refused("Only 'snapshot' and read-only rsync are allowed")


# --- standby side ---------------------------------------------------------

def read_marker():
    return json.loads(MARKER.read_text()) if MARKER.exists() else None


def write_marker(**values):
    partial = MARKER.with_suffix(".partial")
    partial.write_text(json.dumps({**(read_marker() or {}), **values}, indent=2) + "\n")
    os.replace(partial, MARKER)


def ssh_command():
    return [
        "ssh", "-p", ENV("PRIMARY_SSH_PORT", "22"), "-i", str(STATE / "id_ed25519"),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=20",
        "-o", "ServerAliveInterval=30", "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={STATE / 'known_hosts'}",
    ]


def primary():
    if not ENV("PRIMARY_HOST"):
        raise Refused("PRIMARY_HOST is not set")
    return f"{ENV('PRIMARY_SSH_USER', 'root')}@{ENV('PRIMARY_HOST')}"


def rsync(source, target, *options):
    subprocess.run(
        ["rsync", "-rlt", "--partial", "--timeout=300", "--stats", "-h", *options,
         "-e", shlex.join(ssh_command()), f"{primary()}:{source}", str(target)],
        check=True,
    )


def sync_once(args, live, staged):
    log("1/6 Taking a database snapshot on the primary")
    result = subprocess.run(
        [*ssh_command(), primary(), "snapshot"], check=True, stdout=subprocess.PIPE, text=True
    )
    snapshot = json.loads(result.stdout)
    if snapshot["problems"]:
        raise Retry("The primary itself lacks files:\n  " + "\n  ".join(snapshot["problems"][:20]))

    log("2/6 Copying the snapshot and new documents")
    rsync("snapshot/db.sqlite3", staged)
    (MEDIA / "documents").mkdir(exist_ok=True)
    rsync("media/documents/", f"{MEDIA}/documents/")

    log("3/6 Checking the copy before using it")
    problems = check_files(staged, MEDIA)
    if problems:
        raise Retry("Files are missing after the copy:\n  " + "\n  ".join(problems[:20]))
    if migrations(staged) != migrations(live):
        raise Refused("Primary and standby run different paperless versions. Upgrade both first.")
    new, old = count_documents(staged), count_documents(live)
    if new != snapshot["documents"]:
        raise Retry("The document count changed during the copy")
    limit = float(ENV("MAX_SHRINK_PERCENT", "20"))
    if new < old * (1 - limit / 100) and not args.allow_shrink:
        raise Refused(f"Documents would drop from {old} to {new}. If that is right: sync --allow-shrink")

    log(f"4/6 Loading the database ({old} -> {new} documents)")
    write_marker(state="standby")
    copy_database(staged, live)

    log("5/6 Removing files that no longer exist on the primary")
    rsync("media/documents/", f"{MEDIA}/documents/", "--delete-after")

    log("6/6 Rebuilding the search index")
    subprocess.run(shlex.split(REINDEX), check=True)
    return new


def sync(args):
    live, staged = DATA / "db.sqlite3", STATE / "staged.sqlite3"
    marker = read_marker()
    if marker and marker.get("state") == "promoted":
        raise Refused("This instance was promoted to primary. Syncing would overwrite it.")
    if not marker and count_documents(live) > 0:
        raise Refused("This paperless already holds documents and was never a standby. Wrong server?")

    with open(STATE / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("Another sync is still running") from None
        for attempt in range(1, 4):
            try:
                documents = sync_once(args, live, staged)
                break
            except Retry as error:
                if attempt == 3:
                    raise
                log(f"Attempt {attempt} failed, trying again: {error}")
                time.sleep(int(ENV("RETRY_SECONDS", "60")))
    write_marker(last_success=int(time.time()), documents=documents)
    log(f"Done: {documents} documents in sync")


def verify(_args):
    log("Comparing every document with its checksum")
    problems = check_files(DATA / "db.sqlite3", MEDIA, checksums=True)
    if problems:
        raise Refused("\n  ".join([f"{len(problems)} problems:", *problems[:50]]))
    log(f"OK: all {count_documents(DATA / 'db.sqlite3')} documents are complete")


def status(_args):
    marker = read_marker()
    if not marker or not marker.get("last_success"):
        raise Refused("Never synced")
    hours = (time.time() - marker["last_success"]) / 3600
    log(f"State: {marker['state']}, {marker['documents']} documents, last sync {hours:.1f} hours ago")
    if marker["state"] == "standby" and hours > float(ENV("MAX_AGE_HOURS", "26")):
        raise Refused("The last successful sync is too old")


def promote(_args):
    if not read_marker():
        raise Refused("This instance is not a standby")
    write_marker(state="promoted")
    log("Promoted. Syncs are blocked, so nothing overwrites this instance.")


def demote(args):
    if not args.discard_changes:
        raise Refused("The next sync deletes everything added here. To accept: demote --discard-changes")
    write_marker(state="standby")
    log("This instance is a standby again. The next sync overwrites it.")


def keygen(_args):
    key = STATE / "id_ed25519"
    if not key.exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "paperless-ngx-standby", "-f", str(key)],
            check=True,
        )
    host, port = ENV("PRIMARY_HOST"), ENV("PRIMARY_SSH_PORT", "22")
    primary()
    known = STATE / "known_hosts"
    if not known.exists():
        found = subprocess.run(
            ["ssh-keyscan", "-t", "ed25519", "-p", port, host], stdout=subprocess.PIPE, text=True
        ).stdout
        if not found:
            raise Refused(f"No SSH server answered on {host}:{port}")
        known.write_text(found)
    print("Compare this fingerprint with the primary (ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub):")
    subprocess.run(["ssh-keygen", "-lf", str(known)], check=True)
    print("\nAdd this line to ~/.ssh/authorized_keys on the primary:")
    # Found by label, because Coolify renames the container on every deployment.
    print(
        'restrict,command="docker exec -i -e SSH_ORIGINAL_COMMAND'
        ' $(docker ps -q -f label=paperless-ngx-standby=source) standby serve" '
        + key.with_suffix(".pub").read_text().strip()
    )


def main():
    parser = argparse.ArgumentParser(prog="standby", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for function in (serve, keygen, sync, verify, status, promote, demote):
        command = commands.add_parser(function.__name__)
        command.set_defaults(function=function)
        if function is sync:
            command.add_argument("--allow-shrink", action="store_true")
        if function is demote:
            command.add_argument("--discard-changes", action="store_true")
    args = parser.parse_args()
    try:
        args.function(args)
    except Refused as error:
        sys.exit(f"FAILED: {error}")
    except subprocess.CalledProcessError as error:
        sys.exit(f"FAILED: {error.cmd[0]} ended with exit code {error.returncode}")
    except (sqlite3.Error, OSError) as error:
        sys.exit(f"FAILED: {error}")


if __name__ == "__main__":
    main()
