# Contributing

Bug reports and ideas are welcome as [GitHub issues](https://github.com/septi0/usbackup/issues). Small fixes can go straight to a pull request. For anything bigger, open an issue first to agree on the approach.

## Principles

- A change solves a real problem. Features without clear value don't go in.
- One YAML config. `configtest` catches every mistake it can, with an error that says what to fix.
- Data is stored in standard formats (files, tar, zfs streams, vzdump dumps, restic repositories). No format of our own.
- Users restore with `restore` and browse with `mount`, both read-only. No features that expect users to work inside a storage.
- Nothing is installed on the hosts. They need SSH and the tools a handler uses.
- Safe by default: a version is complete or gone, a failed run cleans up after itself (also after a crash), secrets never appear on a command line or in a log.
- The simple solution wins. No options or safeguards for cases that don't realistically happen.
- Reuse what exists, and remove code a change leaves unused.
- Breaking changes are allowed between minor versions, with a note in `CHANGELOG.md`.

## Getting started

No build step. From a checkout:

```
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python run.py --config test.yml configtest
venv/bin/python run.py --config test.yml --log-level DEBUG run --job <name>
```

Inside a virtualenv, the datastore (stats and the cleanup queue) lives in `venv/var/`.

## Testing

There's no test suite yet. Test by hand on scratch data, never against real backups or a real config.

- Use a throwaway config and storage folders, and check the result on disk: `diff -r` for content, `stat` for hard links, `du` for sparse files.
- For SSH, run a throwaway `sshd` on `127.0.0.2`. Only `localhost`, `127.0.0.1` and the machine's own hostname count as local, so `127.0.0.2` behaves like a remote.
- For handlers, a fake `zfs`, `qm` or `ha` script in a container is enough to test the flow.
- Test the failure that matters for the change: the remote going away, a command failing halfway, the process killed mid-run.

## How the code is organised

| Path | What's there |
|---|---|
| `usbackup/__init__.py` | command line parsing |
| `usbackup/manager.py` | config loading, the daemon loop, `stats` and `healthcheck` |
| `usbackup/models/` | the config, as pydantic models, with its validation |
| `usbackup/services/` | a job, the runners that back up, replicate, prune, restore or mount one source, and reading a storage |
| `usbackup/handlers/backup/` | one file per handler (`files`, `zfs_datasets`, ...) |
| `usbackup/handlers/notification/` | email and Slack |
| `usbackup/libraries/` | shared helpers: commands, file operations, transfers, rsync, snapshot repositories (restic), the cleanup queue |

A handler is found by its name: `handler: zfs_datasets` loads `handlers/backup/zfs_datasets.py`, with `ZfsDatasetsHandlerModel` for its config and `ZfsDatasetsHandler` for the work. A new handler also needs an entry in `config.sample.yml` and in the README.

Backup and notification handlers are plugins: everything specific to a handler lives in its own file. The core never checks a handler's name (`if handler == 'files'`). It asks through methods every handler has, like `required_tools()` on the model.

## How a backup run works

For each source, a run takes a lock on `<storage>/<source>/`, creates an empty version folder, lets the handlers fill it, then points `latest` at it and applies retention. On failure the version is removed. Each handler gets the previous version's folder to hard-link unchanged data.

Anything to undo (a lock, a half-written version, a ZFS snapshot on a host) is queued in the cleanup queue first. It runs at exit, and after a crash at the next start.

Replication works the same way: the latest version of a plain local storage is copied to another storage, under the same version name.

A storage's `format` picks its context class, a subclass of `ContextService`: `PlainContextService` for version folders, `DeduplicatedContextService` for snapshots. The context lists, writes, removes, restores and mounts versions, so runners and commands never check the format. A new format is a context class, an entry in `services/context_factory.py`, and its value and rules in `StorageModel`. It must list versions and restore at least.

On a deduplicated storage, each source has its own repository in `<source>/repositories/<backend>/`, versions are snapshots dated like the version they copy, and the lock lives on the backup server. The context only talks to a `SnapshotRepository`. Restic is one backend (`libraries/restic.py`). A new backend is a `SnapshotRepository` subclass and an entry in `libraries/snapshot_backends.py`. A backend recognises its own repository with its own tool, only its own "not found" may lead to creating one, and a source stays on the backend it started with.

## Conventions

- Validate config in the models.
- `FsTransfer.copy_tree` always keeps owners (as numbers), modes, times, hard links, ACLs, xattrs and sparse files. Callers pass intent (`relative`, `exclude`, `link_dest`, `bwlimit`, `live_source`), never rsync options, which live in `libraries/rsync.py`. `copy_file` copies one file's content only.
- Anything that can be remote goes through the helpers: `Fs` for operations on a path, `FsTransfer` for copies between paths, `CmdExec.exec(host=...)` for running a program on a host. Plain `os` calls only for paths that are always local, like a handler's destination.
- A tool a new option needs on the backup server is declared in the model's `required_tools()`.
- Log through the logger you were given. The job report is built from it.
- Comments are short, one line where something isn't obvious.

## Things that bite

- An SSH connection failure (exit code 255) is never "file not found". `Fs` raises on it, or an unreachable remote looks empty. `sftp` exits with 255 the same way, and `sshpass` reports a wrong password with 5 and an unknown host key with 6.
- An `sftp://` host has no shell and refuses every command with exit code 1. `Fs` uses sftp there, only for what a deduplicated storage needs (check, list and create a folder). Batch mode (`-b`) refuses passwords, and without it `sftp` doesn't report failed commands, so `Fs` reads only the expected answers and treats anything else as missing.
- No `sh -c 'a | b'` pipelines: `sh` has no reliable `pipefail`, and a failing `tar` hides behind a successful `cat`. Use `CmdExec.pipe`, which checks every command.
- Names from a host (FTP listings, command output) aren't trusted. Check they stay inside the destination before joining them to a local path.
- rsync exit code 24 (a file vanished) and GNU tar exit code 1 (a file changed while read) are warnings, only from the command that reads the source (`live_source=True` for `copy_tree`). The writer's `cat` also exits with 1 on a full disk, and BusyBox tar uses 1 for real errors.
- rsync copies a folder's contents only with a trailing slash on the source path.
- Any rsync xattr filter turns off rsync's own skipping of `system.*`, which the backup server can't store (TrueNAS keeps its NFSv4 ACLs there). The filters skip `system.*` explicitly.
- Without `--numeric-ids`, rsync maps owners by name to the backup server's uids.
- Restic matches files with the previous snapshot by path and ctime, and every version is a new folder of hard links. A version is bind-mounted at a fixed path per source (in a private mount namespace) and backed up with `--ignore-ctime`, or every file is read again.
- Two `restic init` at the same time damage the repository, and `forget`, `prune` and `check` lock it. A source creates and prunes its own repository in its own run, under its source lock.
- `restic backup` exits with 3 when it couldn't read part of the source, but still saves the snapshot. `Restic.backup` forgets it again.
- A killed restic run leaves its lock behind, and `forget`, `prune` and `check` then refuse to run. `restic unlock` removes only locks of processes that are gone, and runs before a retry.
- Restic creates the folders above a remote repository with the server's default mode. The source folder is created first, readable only by its owner.
- Restic's `--include` and `--exclude` take patterns: `[`, `*` and `?` in a file name match other names. Escape them with a backslash.
- Restic retries S3 errors (wrong keys, a missing bucket without `s3.region`) for about 15 minutes. With `s3.region`, a missing bucket reads as "repository does not exist" (exit code 10) and `restic init` would create it. `Fs.exists` checks the bucket first (HeadBucket).
- A storage folder or bucket is never created, only the source folders inside it. An unmounted disk then fails the run instead of filling the system disk.
- The daemon and a manual `run` can work on the same storage at once. The per-source lock keeps them apart, and every write to a source folder happens under it.

## Releases

The version is in `usbackup/info.py`. A release is one commit called `release X.Y.Z: <what changed>`, with a matching section in `CHANGELOG.md`, tagged `vX.Y.Z`. The README installs the latest tag.
