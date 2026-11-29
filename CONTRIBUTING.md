# Contributing

Bug reports and ideas are welcome as [GitHub issues](https://github.com/septi0/usbackup/issues). Small fixes can go straight to a pull request. For anything bigger, open an issue first so we can agree on the approach before you put time into it.

## Principles

These apply to every change:

- It should solve a real problem. If the value of a feature isn't clear, it doesn't go in.
- Keep the config simple. One YAML file, and `configtest` should catch every mistake it can, with an error that says what to fix.
- Backups must be restorable without UsBackup, with common tools like `rsync`, `tar`, `zfs receive`, `qmrestore` or `restic`. No format of our own.
- Users get data back with `restore` and browse it with `mount`, which only read the storage, so versions stay exactly as a run left them. Don't build features that expect users to work inside a storage by hand.
- Nothing gets installed on the hosts being backed up. They only need SSH and the tools a handler uses.
- Safe by default. A version is either complete or gone, a failed run cleans up after itself (also after a crash), and secrets never end up on a command line or in a log.
- Prefer the simple solution. No options or safeguards for cases that don't realistically happen.
- Reuse what's there before writing something new, and remove code a change leaves unused.
- Breaking changes are fine between minor versions, as long as `CHANGELOG.md` says what to check.

## Getting started

There's no build step. From a checkout:

```
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python run.py --config test.yml configtest
venv/bin/python run.py --config test.yml --log-level DEBUG run --job <name>
```

Inside a virtualenv, the datastore (stats and the cleanup queue) lives in `venv/var/`, so a test setup never touches an installed copy.

## Testing

There's no test suite yet, so test by hand on scratch data. Never point a test at real backups or a real config.

- Use a throwaway config and storage folders, and check the result on disk: `diff -r` for content, `stat` for hard links, `du` for sparse files.
- For anything over SSH, run a throwaway `sshd` on `127.0.0.2` (with its own keys and an ssh config entry). UsBackup only treats `localhost`, `127.0.0.1` and the machine's own hostname as local, so `127.0.0.2` behaves like a real remote.
- For handlers, containers work well: a fake `zfs`, `qm` or `ha` script that prints what the real one would is enough to test the flow.
- Also try the failure that matters for your change: the remote going away, a command failing halfway, the process killed mid-run.

## How the code is organised

| Path | What's there |
|---|---|
| `usbackup/__init__.py` | command line parsing |
| `usbackup/manager.py` | config loading, the daemon loop, `stats` and `healthcheck` |
| `usbackup/models/` | the config, as pydantic models. Validation goes here |
| `usbackup/services/` | a job, the runners that back up, replicate, prune, restore or mount one source, and reading what a storage holds |
| `usbackup/handlers/backup/` | one file per handler (`files`, `zfs_datasets`, ...) |
| `usbackup/handlers/notification/` | email and Slack |
| `usbackup/libraries/` | the shared helpers: running commands, file operations, transfers, rsync, snapshot repositories (restic), the cleanup queue |

A handler is found by its name: `handler: zfs_datasets` loads `handlers/backup/zfs_datasets.py`, with `ZfsDatasetsHandlerModel` for its config and `ZfsDatasetsHandler` for the work. A new handler also needs an entry in `config.sample.yml` and in the README (features, requirements, how to restore).

Backup and notification handlers are plugins: everything specific to one handler lives in its own file, so adding a handler means adding one file (plus its docs). The core never checks a handler's name (`if handler == 'files'`). When the core needs something from a handler, it asks through a method every handler has, like `required_tools()` on the model, and the handler answers for itself.

## How a backup run works

For each source, a run takes a lock on `<storage>/<source>/`, creates an empty version folder, lets the handlers fill it, and only then points `latest` at it and applies retention. If anything fails, the version is removed again. Each handler gets the previous version's folder too, so it can hard-link what didn't change.

Anything that has to be undone (a lock, a half-written version, a ZFS snapshot left on a host) goes into the cleanup queue first. It runs at exit, and after a crash the next start runs it. So a `kill -9` at the worst moment still ends up clean.

Replication works the same way, with the latest version of a plain local storage as its input and any other storage as the destination. The replica gets the name of the version it copies.

A storage's `format` picks its context class, which extends `ContextService`: `PlainContextService` for version folders, `DeduplicatedContextService` for snapshots. A format lists, writes and removes versions, and restores and mounts them, so the runners, `versions`, `restore` and `mount` never check which format they work on. A new format is a context class, an entry in `services/context_factory.py`, and its value and rules in `StorageModel`. It has to list versions and restore at least.

On a deduplicated storage, each source has its own repository in `<source>/repositories/<backend>/`, its versions are snapshots dated like the version they copy, and the lock lives on the backup server. The context only talks to a `SnapshotRepository`. Restic is one backend (`libraries/restic.py`): a new tool is a `SnapshotRepository` subclass and an entry in `libraries/snapshot_backends.py`. A backend recognises its own repository with its own tool, and only its own "not found" may lead to creating one. A source stays on the backend it started with.

## Conventions

- Validate config in the models, so `configtest` reports problems, not a failed run at 3am.
- `FsTransfer.copy_tree` always keeps owners (as numbers), modes, times, hard links, ACLs, xattrs and sparse files, so backups, replicas and restores keep the same metadata. Callers say what they want (`relative`, `exclude`, `link_dest`, `bwlimit`, `live_source`) and never pass rsync options: those live in `libraries/rsync.py`. `copy_file` copies one file's content only.
- Anything that could be remote goes through the helpers, which pick local or SSH for you: `Fs` for operations on a path, `FsTransfer` for copying between paths, `CmdExec.exec(host=...)` for running a program on a host. Plain `os` calls are fine for paths that are always local, like a handler's destination.
- If a new option needs a tool on the backup server, declare it in the model's `required_tools()`, so the startup check knows about it.
- Log through the logger you were given. The job report is built from it.
- Keep comments short, one line where something isn't obvious.

## Things that bite

- An SSH connection failure (exit code 255) must never be read as "file not found". `Fs` raises on it on purpose, otherwise an unreachable remote would look empty. `sftp` exits with 255 the same way.
- An `sftp://` host has no shell: it refuses every command with exit code 1. So `Fs` talks sftp itself there, and only for what a deduplicated storage needs (does a folder exist, list it, create it).
- Don't build `sh -c 'a | b'` pipelines. `sh` has no reliable `pipefail`, so a failing `tar` hides behind a successful `cat`. Use `CmdExec.pipe`, which checks every command.
- Names that come from a host (FTP listings, command output) can't be trusted. Check they stay inside the destination before joining them to a local path.
- rsync exit code 24 (a file vanished) and GNU tar exit code 1 (a file changed while being read) are warnings, not failures. Accept them only from the command that reads the source (`live_source=True` for `copy_tree`): the writer's `cat` also exits with 1 when the disk is full. BusyBox tar uses 1 for real errors.
- rsync copies a folder's contents only with a trailing slash on the source path.
- Any rsync xattr filter (like skipping SELinux labels) turns off rsync's own skipping of `system.*`, and the backup server can't store those (TrueNAS keeps its NFSv4 ACLs there). So the filters skip `system.*` explicitly.
- Without `--numeric-ids`, rsync maps owners by name, so a file of `alice` (uid 3000 on the host) would be stored with the backup server's uid for `alice`.
- Restic matches files with the previous snapshot by path and ctime. Every version is a new folder of hard links, which changes both, so a version is bind-mounted at a fixed path per source (in a private mount namespace) and backed up with `--ignore-ctime`. Otherwise every file is read again on each run.
- Two `restic init` at the same time damage the new repository, and `forget`, `prune` and `check` lock the whole repository. Each source has its own repository, so a source creates and prunes it in its own run, under its source lock.
- `restic backup` exits with 3 when it couldn't read some of the source, but still saves the snapshot. `Restic.backup` forgets it again, so a version is never kept half copied.
- A restic run that is killed leaves its lock in the repository, and `forget`, `prune` and `check` then refuse to run. `restic unlock` removes only locks of processes that are gone, so it's safe to run before retrying.
- Restic creates the folders above a remote repository with the server's default mode. So the source folder is created first, readable only by its owner.
- Restic's `--include` and `--exclude` take patterns, not paths: `[`, `*` and `?` in a file name match other names. Escape them with a backslash.
- Restic retries S3 errors (missing bucket, wrong keys) for about 15 minutes before it fails. With `s3.region` set it skips the bucket lookup, and a missing bucket then reads as "repository does not exist" (exit code 10), so `restic init` creates it.
- A storage folder is never created, only the source folders inside it. An unmounted disk then fails the run instead of filling the system disk.
- The daemon and a manual `run` can work on the same storage at the same time. The per-source lock keeps them apart, so every write to a source folder has to happen under it.

## Releases

The version is in `usbackup/info.py`. A release is one commit called `release X.Y.Z: <what changed>`, with a matching section in `CHANGELOG.md`.
