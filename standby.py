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
import secrets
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
STATUS = Path(ENV("STANDBY_STATUS_DIR", "/status"))  # history and logs, no secrets
SOURCE = Path(ENV("STANDBY_SOURCE_DIR", "/source"))  # primary only: data, media, snapshot
KEEP_RUNS = 30
MARKER = DATA / ".paperless-ngx-standby.json"
REINDEX = ENV(
    "STANDBY_REINDEX_CMD",
    "python3 /usr/src/paperless/src/manage.py document_index reindex --no-progress-bar",
)


class Refused(Exception):
    """A check failed. Nothing further is changed."""


class Retry(Refused):
    """The primary changed while we were copying. Worth another attempt."""


log_file = None  # set while a sync runs, so its output is also kept


def write(text):
    print(text, flush=True)
    if log_file:
        print(text, file=log_file, flush=True)


def log(message):
    write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {message}")


def run(command, env=None):
    """Run a command and pass its output on line by line."""
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", env=env
    ) as process:
        for line in process.stdout:
            write(line.rstrip())
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command)


# --- database -------------------------------------------------------------

def open_ro(path, idle=False):
    if not Path(path).is_file():
        raise Refused(f"Database not found: {path}")
    options = "mode=ro&immutable=1" if idle else "mode=ro"
    return sqlite3.connect(f"file:{path}?{options}", uri=True, timeout=30)


def copy_database(source, target, seconds=120, idle=False):
    """Copy a SQLite database with SQLite's online backup API.

    Safe while either side is in use. The target changes in one transaction:
    if this is interrupted, it keeps its old content.
    """
    deadline = time.monotonic() + seconds

    def check_deadline(status, remaining, total):
        if remaining and time.monotonic() > deadline:
            raise Refused(f"Database stayed locked for {seconds} seconds: {target}")

    src, dst = open_ro(source, idle), sqlite3.connect(target, timeout=5)
    try:
        src.backup(dst, progress=check_deadline)
    finally:
        dst.close()
        src.close()


def idle_stamp(path):
    """Identify the content of a WAL database that nobody has open, else None."""
    with open(path, "rb") as handle:
        wal_mode = handle.read(20)[18:] == b"\x02\x02"
    if not wal_mode or Path(f"{path}-wal").exists():
        return None
    info = os.stat(path)
    return info.st_ino, info.st_size, info.st_mtime_ns


def snapshot_database(source, target, attempts=20):
    """Copy the database of a running paperless from a read-only mount.

    Paperless 3 uses SQLite's WAL mode. While nobody has such a database open,
    SQLite cannot open it read-only the normal way, because it would have to
    create files next to it. It is then read directly, and the copy only counts
    if nobody touched the database in the meantime.
    """
    if not Path(source).is_file():
        raise Refused(f"Database not found: {source}")
    for attempt in range(1, attempts + 1):
        for leftover in (target, f"{target}-wal", f"{target}-shm"):
            Path(leftover).unlink(missing_ok=True)
        stamp = idle_stamp(source)
        try:
            copy_database(source, target, idle=stamp is not None)
            if stamp is None or stamp == idle_stamp(source):
                break
        except sqlite3.OperationalError:
            # Paperless may have closed the database just before we opened it.
            if attempt == attempts:
                raise
        time.sleep(0.5)
    else:
        raise Refused(f"Database kept changing during the copy: {source}")
    # One plain file, so nothing gets lost when it is sent.
    db = sqlite3.connect(target)
    try:
        db.execute("PRAGMA journal_mode=DELETE")
    finally:
        db.close()


def count_documents(path):
    db = open_ro(path)
    try:
        return db.execute("SELECT count(*) FROM documents_document").fetchone()[0]
    finally:
        db.close()


def document_ids(path):
    db = open_ro(path)
    try:
        return {row[0] for row in db.execute("SELECT id FROM documents_document")}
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
        snapshot_database(SOURCE / "data" / "db.sqlite3", partial)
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
    run(["rsync", "-rlt", "--partial", "--timeout=300", "--stats", "-h", *options,
         "-e", shlex.join(ssh_command()), f"{primary()}:{source}", str(target)])


def sync_once(args, live, staged):
    log("1/6 Taking a database snapshot on the primary")
    result = subprocess.run([*ssh_command(), primary(), "snapshot"], capture_output=True, text=True)
    if result.stderr:
        write(result.stderr.rstrip())
    result.check_returncode()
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

    before, after = document_ids(live), document_ids(staged)

    log(f"4/6 Loading the database ({old} -> {new} documents)")
    write_marker(state="standby")
    copy_database(staged, live)

    log("5/6 Removing files that no longer exist on the primary")
    rsync("media/documents/", f"{MEDIA}/documents/", "--delete-after")

    log("6/6 Rebuilding the search index")
    # Paperless 3 refuses to start without a secret key. The index does not use
    # it, so a random one per run avoids copying the real key here.
    run(shlex.split(REINDEX), env={"PAPERLESS_SECRET_KEY": secrets.token_hex(32), **os.environ})
    return {"documents": new, "added": len(after - before), "removed": len(before - after)}


def sync(args):
    """Run a sync and record its result, whether it works or not."""
    global log_file
    started = dt.datetime.now().astimezone()
    name = f"{started:%Y%m%d-%H%M%S}.log"
    record = {"started": started.isoformat(timespec="seconds"), "result": "failed", "log": name}
    (STATUS / "logs").mkdir(exist_ok=True)
    with open(STATUS / "logs" / name, "w") as log_file:
        try:
            record.update(sync_all(args), result="ok")
        except Exception as error:
            record["error"] = explain(error)
            print(f"FAILED: {record['error']}", file=log_file)
            raise
        finally:
            log_file = None
            record["seconds"] = round(time.time() - started.timestamp())
            add_to_history(record)
            write_status()


def write_status():
    """Tell the status page about the state and settings. No secrets."""
    partial = STATUS / "status.partial"
    partial.write_text(json.dumps({
        "state": (read_marker() or {}).get("state"),
        "primary": ENV("PRIMARY_HOST"),
        "paperless_version": ENV("STANDBY_PAPERLESS_VERSION"),
        "max_age_hours": ENV("MAX_AGE_HOURS", "26"),
        "max_shrink_percent": ENV("MAX_SHRINK_PERCENT", "20"),
        "timezone": ENV("TZ", "UTC"),
    }) + "\n")
    os.replace(partial, STATUS / "status.json")


def add_to_history(record):
    history = STATUS / "history.jsonl"
    lines = history.read_text().splitlines() if history.exists() else []
    lines = [*lines, json.dumps(record)][-KEEP_RUNS:]
    partial = history.with_suffix(".partial")
    partial.write_text("\n".join(lines) + "\n")
    os.replace(partial, history)
    kept = {json.loads(line)["log"] for line in lines}
    for path in (STATUS / "logs").glob("*.log"):
        if path.name not in kept:
            path.unlink()


def explain(error):
    if isinstance(error, subprocess.CalledProcessError):
        return f"{error.cmd[0]} ended with exit code {error.returncode}"
    return str(error)


def sync_all(args):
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
                result = sync_once(args, live, staged)
                break
            except Retry as error:
                if attempt == 3:
                    raise
                log(f"Attempt {attempt} failed, trying again: {error}")
                time.sleep(int(ENV("RETRY_SECONDS", "60")))
    write_marker(last_success=int(time.time()), documents=result["documents"])
    log("Done: {documents} documents in sync, {added} new, {removed} removed".format(**result))
    return result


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
    write_status()
    log("Promoted. Syncs are blocked, so nothing overwrites this instance.")


def demote(args):
    if not args.discard_changes:
        raise Refused("The next sync deletes everything added here. To accept: demote --discard-changes")
    write_marker(state="standby")
    write_status()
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
    except (Refused, subprocess.CalledProcessError, sqlite3.Error, OSError) as error:
        sys.exit(f"FAILED: {explain(error)}")


if __name__ == "__main__":
    main()
