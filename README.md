# paperless-ngx-standby

> **Alpha:** this unofficial tool overwrites the standby's database, so test it with a backup at hand and use it at your own risk.

Keeps a second, running paperless-ngx in sync with your primary, one way, once a night.

**Supports:** SQLite, Docker, the same paperless version on both sides.
**Does not support:** PostgreSQL, MariaDB, two-way sync.

## How it works

**Primary** and **standby** are your two paperless instances. Next to each runs one small container: **source** next to the primary, **target** next to the standby.

1. The primary makes a safe copy of its database while paperless keeps running.
2. The standby fetches that copy and new documents with rsync over SSH.
3. It checks the copy: database intact, same version, every file there.
4. Only then it loads the database into the running standby.
5. It removes deleted files and rebuilds the search index.

The last 30 runs are kept in the `status` volume: one line each in `history.jsonl`, plus a log file per run.

If a check fails, the standby keeps its old database and the command ends with an error.

Anything you change on the standby is overwritten by the next sync.

## Setup

**1. Prepare the standby paperless.** Start it once, leave it empty, and set these variables so jobs don't run twice:

```
PAPERLESS_EMAIL_TASK_CRON=disable
PAPERLESS_WORKFLOW_SCHEDULED_TASK_CRON=disable
PAPERLESS_TRAIN_TASK_CRON=disable
PAPERLESS_EMPTY_TRASH_TASK_CRON=disable
```

Everything else, such as `PAPERLESS_FILENAME_FORMAT` and `PAPERLESS_OCR_LANGUAGE`, should match the primary.

**2. Deploy the containers.** Use `compose.source.yml` on the primary and `compose.target.yml` on the standby. The settings are in `.env.example`.

**3. Connect them.** In the `target` container on the standby:

```
standby keygen
```

Compare the fingerprint, then add the printed line to `~/.ssh/authorized_keys` on the primary. This key can only read paperless data. It can't open a shell or change anything.

**4. Run the first sync by hand:**

```
standby sync
standby verify
```

After that, you sign in on the standby with your primary login.

**5. Schedule it.** In Coolify, add a scheduled task to the `target` container: command `standby sync`, for example `0 3 * * *`. Set a generous timeout and turn on failure notifications. Keep auto-deploy off, so updates only arrive when you want them.

**6. Keep snapshots.** A sync also copies deletions, so it doesn't replace a backup. Add a daily backup with 7 copies for the standby's data and media volumes, at least an hour after the sync.

## Status page

An optional page shows whether the copy is current, the last 30 syncs with their logs, and the settings. It can't change anything and has no access to your documents, the database or the SSH key.

1. Set `STATUS_USER` and `STATUS_PASSWORD`. Without them the page stays off. In Coolify you can leave the password empty: it generates one, shown there as `SERVICE_PASSWORD_STATUS`.
2. Give the `status` service a domain with HTTPS, on port 8080. The login is only protected by HTTPS.

## Commands

| Command | What it does |
|---|---|
| `standby sync` | Syncs now |
| `standby verify` | Compares every document with its stored checksum |
| `standby status` | Shows the last sync, fails if it is older than 26 hours |
| `standby promote` | Blocks syncs, so the standby can become the primary |
| `standby demote --discard-changes` | Makes it a standby again |

## Failover: the primary is gone

1. Run `standby promote` in the `target` container. **Do this first**, or the next sync may overwrite new documents.
2. Remove the four `..._CRON=disable` variables and restart paperless.
3. Sign in with your usual login and work there.

Changes made after the last sync are lost.

**Going back:** don't run `demote` while the standby holds new documents. Stop both paperless instances, back up both, and copy the data and media volumes back to the primary. This step isn't automated yet.

## Restore: something was deleted by mistake

1. Download the data and media archives of the same day from your snapshots.
2. Unpack them into a separate, empty paperless of the same version.
3. Download the missing documents there and add them to the primary again.

## Upgrading paperless

Upgrade the primary and the standby, then set `PAPERLESS_VERSION` on both sides and redeploy. Until both match, syncs stop with an error and change nothing in the standby's database.

## License

MIT. Not affiliated with the paperless-ngx project.
