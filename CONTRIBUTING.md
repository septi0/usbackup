# Contributing

Bug reports and ideas are welcome as [GitHub issues](https://github.com/septi0/usbackup/issues). Small fixes can go straight to a pull request. For anything bigger, open an issue first to agree on the approach.

## Principles

- **Useful.** Every feature solves a real problem for someone running backups. One whose value isn't clear isn't added.
- **Intuitive.** One YAML config with sensible defaults and plain option names. `configtest` catches every mistake it can, and errors say what to do next.
- **Secure by default.** Least privilege, read-only wherever possible, validate every input. Secrets never appear on a command line or in a log.
- **Safe by default.** A version is complete or gone. A failed run cleans up after itself, also after a crash.
- **Exact restores.** Restore gives back exactly what was backed up, byte for byte. How data is stored is internal: users restore with `restore` and browse with `mount`, both read-only, never inside a storage. Proven formats (files, tar, zfs streams, vzdump dumps, restic) are preferred. A stored form of our own (a transform, a new format) is lossless, described in its handler, and needs a clear gain.
- **Mount shows what restore writes.** Data stored in a changed form (a transform) isn't mounted, and nothing is built to look inside dumps (VM disks, zfs streams): restore them and use the system's own tools.
- **Nothing on the hosts.** Nothing is installed on the hosts. They need SSH and the tools a handler uses.
- **Fast and light.** Nothing needless in a backup run or a transfer. Measure changes that add load or change what is stored.
- **Not over-engineered.** The simplest correct design. No options, layers or guards for needs or cases a homelab or small business setup won't have.
- **Reuse first.** Find the existing helper or pattern before writing one. One rule lives in one place.
- **Tidy and readable.** Clear names, small functions, no dead code, and fix the cause of a problem, not the symptom. Remove what a change leaves unused in the same change.
- **Respect the layers.** Handlers are plugins and the core never knows them (see [Handlers are plugins](#handlers-are-plugins)). Runners and commands never check a storage's format (see [How a backup run works](#how-a-backup-run-works)).
- **Backups in production.** Config and stored data compatibility matter: versions made by a release stay restorable by later ones. Breaking changes are allowed between minor versions, with a note in `CHANGELOG.md`. An old config form is rejected by `configtest`, with an error that says what to change.
- **Match the surrounding code.** Same naming, idiom and formatting. Code clear enough to need few comments. Where one helps, a single short line.
- **Test your changes.** Test by hand on scratch data (see [Testing](#testing)), never on real backups or a real config.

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
| `usbackup/libraries/` | shared helpers: commands, file operations, transfers, rsync, snapshot repositories (restic), the base of stream transforms, the cleanup queue |

A handler is found by its name: `handler: zfs_datasets` loads `handlers/backup/zfs_datasets.py`, with `ZfsDatasetsHandlerModel` for its config and `ZfsDatasetsHandler` for the work. A new handler also needs an entry in `config.sample.yml` and in the README.

## Handlers are plugins

Backup and notification handlers are plugins. A handler is one file in `handlers/backup/` or `handlers/notification/`, and everything specific to it lives there: the formats it reads, its transforms, its tool options and helpers. Adding a handler means adding that file (plus its entry in `config.sample.yml` and the README), never changing the core.

A backup handler gets two objects and does everything through them:

- `self._host` (`SourceHost`): `exec(cmd)` runs a command on the source host, and `async with cleanup(cmd)` runs a command there when the block ends, also after a crash (removing a snapshot or an archive it created).
- `self._writer` (`VersionWriter`): the only way it stores data. `stream()` stores a command's output, `copy_file()` the content of one file under a name of its choosing, `copy_tree()` a file or folder with its metadata, `write()` data from Python, and `unchanged()` keeps a file the previous version already has (when its size and date match, or as it is without them). `previous_files()` lists the previous version's files, `version` and `previous_version` give the names, and `id` a short id of the handler's data on that storage, the same in every run, for what the handler keeps on the host (`zfs_datasets` names its bookmarks with it). The handler gives names inside its part of the version, the writer knows the destination, the format (a folder or a repository) and the previous version.

A source takes each handler once, so a handler owns its part of the version. Several things of one kind are options of one handler (a list, like `commands`), never repeated handlers. A handler that backs up several things of one kind (datasets, VMs) picks them with `self._select(items, limit, exclude, what)`, and names their files with its class method `item_file(item)`. Its `file_item(name)` turns a stored file name back into the item, so `restore` and `ls` take `--path 100` for a VM. A failed command, on the host or in the writer, raises `CmdExecProcessError`: a handler catches it only to say what failed, and raises `BackupHandlerError` (`NotificationHandlerError` for notifications) for its own failures.

A handler never sees paths of the storage, `Fs`, `FsTransfer`, the cleanup queue or a `SnapshotRepository`. Its own transforms derive from `StreamTransform`. Notification handlers have no host and nothing to clean up: they use `CmdExec` (commands on the backup server) and `arequest` (HTTP).

The core never knows the handlers. It loads them by name and only calls what every handler has (`backup()`, `notify()`, `required_tools()`, `deduplicated`, `transforms`, `item_file()`, `file_item()`). No handler names or handler-specific conditions in the core (`if handler == 'files'`), and no library written for one handler. "Another handler may need it later" is no reason to move handler code into the core.

Handlers outside the project build on these capabilities: keep them small, and change them as carefully as the config.

## How a backup run works

For each source, a run takes a lock on `<storage>/<source>/`, creates an empty version folder, lets the handlers fill it, then points `latest` at it and applies retention (`BackupRunner`). On failure the version is removed. `PlainContextService.writer()` gives each handler the writer of its part, which prepares its folder. With `incremental=True` it hard-links data identical to the previous version's: rsync's `link-dest` for trees, a comparison for files (sizes first, stopping at the first difference). A handler that hard-links offers it as a choice of its `format` (`incremental` or `full`, like `files` and `ftp`), never silently.

A handler with `format: deduplicated` writes into `<source>/repositories/<backend>/` instead, one snapshot per file dated like the version. The version folder still exists: it holds the plain handlers' data and is the complete marker `latest` points to. `PlainContextService.writer()` gives such a handler a `DeduplicatedVersionWriter`, and `HandlerSnapshots` keeps the snapshots with their version: a failed run, retention and replication handle the folder and its snapshots together. The repository finds unchanged data itself, so these handlers get no previous version.

Anything to undo (a lock, a half-written version, a ZFS snapshot on a host through `SourceHost.cleanup()`) is queued in the cleanup queue first. It runs at exit, and after a crash at the next start.

Replication works the same way: the latest version of a plain local storage is copied to another storage, under the same version name.

A storage's `format` picks its context class, a subclass of `ContextService`: `PlainContextService` for version folders, `DeduplicatedContextService` for snapshots. The context lists, writes, removes, restores and mounts versions, so runners and commands never check the format. A new format is a context class, an entry in `services/context_factory.py`, and its value and rules in `StorageModel`. It must list versions and restore at least.

A handler can have a `format` of its own. A handler model that can store deduplicated overrides `deduplicated` and answers it from its own config (`proxmox_vms`: `format: deduplicated`). Then it writes through the `VersionWriter` it's given (`services/version_writer.py`) into the source's repository instead of the version folder: one snapshot per file, dated like its version and tagged `handler=<name>`. `HandlerSnapshots` keeps these parts with their version: they're copied to replicas (`restic copy`), and removed with the version or when their version is gone. The handler only knows its writer. A handler lists the stream transforms it uses in `transforms` (for example `VmaHeaders` in `proxmox_vms.py`) and asks its writer for one by name. The name is kept as a tag, and restore finds the transform again through the handler.

On a deduplicated storage, each source has its own repository in `<source>/repositories/<backend>/`, versions are snapshots dated like the version they copy, and the lock lives on the backup server. The context only talks to a `SnapshotRepository`. Restic is one backend (`libraries/restic.py`). A new backend is a `SnapshotRepository` subclass and an entry in `libraries/snapshot_backends.py`. A backend recognises its own repository with its own tool, only its own "not found" may lead to creating one, and a source stays on the backend it started with.

## Conventions

- Validate config in the models.
- `FsTransfer.copy_tree` always keeps owners (as numbers), modes, times, hard links, ACLs, xattrs and sparse files. Callers pass intent (`relative`, `exclude`, `link_dest`, `bwlimit`, `live_source`), never rsync options, which live in `libraries/rsync.py`.
- In the core, anything that can be remote goes through the helpers: `Fs` for operations on a path, `FsTransfer` for copies between paths, `CmdExec.exec(host=...)` for running a program on a host. Plain `os` calls only for paths that are always local, like the version a backup writes.
- A tool a new option needs on the backup server is declared in the model's `required_tools()`.
- Log through the logger you were given. The job report is built from it.

## Things that bite

- An SSH connection failure (exit code 255) is never "file not found". `Fs` raises on it, or an unreachable remote looks empty. `sftp` exits with 255 the same way, and `sshpass` reports a wrong password with 5 and an unknown host key with 6.
- An `sftp://` host has no shell and refuses every command with exit code 1. `Fs` uses sftp there, only for what a deduplicated storage needs (check, list and create a folder). Batch mode (`-b`) refuses passwords, and without it `sftp` doesn't report failed commands, so `Fs` reads only the expected answers and treats anything else as missing.
- No `sh -c 'a | b'` pipelines: `sh` has no reliable `pipefail`, and a failing `tar` hides behind a successful `cat`. Use `CmdExec.pipe`, which checks every command.
- Names from a host (FTP listings, command output) aren't trusted. The writer refuses any name that would leave the handler's part of the version.
- rsync exit code 24 (a file vanished) and GNU tar exit code 1 (a file changed while read) are warnings, only from the command that reads the source (`live_source=True` for `copy_tree`). The `cat` writing the file also exits with 1 on a full disk, and BusyBox tar uses 1 for real errors.
- rsync copies a folder's contents only with a trailing slash on the source path.
- Any rsync xattr filter turns off rsync's own skipping of `system.*`, which the backup server can't store (TrueNAS keeps its NFSv4 ACLs there). The filters skip `system.*` explicitly.
- Without `--numeric-ids`, rsync maps owners by name to the backup server's uids.
- Restic matches files with the previous snapshot by path and ctime, and every version is a new folder of hard links. A version is bind-mounted at a fixed path per source (in a private mount namespace) and backed up with `--ignore-ctime`, or every file is read again.
- Two `restic init` at the same time damage the repository, and `forget`, `prune` and `check` lock it. A source creates and prunes its own repository in its own run, under its source lock.
- `restic backup` exits with 3 when it couldn't read part of the source, but still saves the snapshot. `Restic.backup` forgets it again.
- restic before 0.20 can hang instead of exiting when saving fails at the end of a backup, for example on a full storage. `min_version` is what works, `recommended_version` avoids this, and older versions get a warning.
- A killed restic run leaves its lock behind, and `forget`, `prune` and `check` then refuse to run. `restic unlock` removes only locks of processes that are gone, and runs before a retry.
- Restic creates the folders above a remote repository with the server's default mode. The source folder is created first, readable only by its owner.
- `restic backup --stdin` saves a snapshot whenever its input ends, also when the command feeding it failed. `CmdExec.pipe_through` closes restic's input only after the source succeeded and the transform accepted the whole stream, otherwise it stops restic, which then saves nothing. A killed UsBackup can still leave a cut off snapshot: its version is gone, so the next run removes it.
- Restic's `--include` and `--exclude` take patterns: `[`, `*` and `?` in a file name match other names. Escape them with a backslash.
- Restic retries S3 errors (wrong keys, a missing bucket without `s3.region`) for about 15 minutes. With `s3.region`, a missing bucket reads as "repository does not exist" (exit code 10) and `restic init` would create it. `Fs.exists` checks the bucket first (HeadBucket).
- A storage folder or bucket is never created, only the source folders inside it. An unmounted disk then fails the run instead of filling the system disk.
- The daemon and a manual `run` can work on the same storage at once. The per-source lock keeps them apart, and every write to a source folder happens under it.

## Releases

The version is in `usbackup/info.py`. A release is one commit called `release X.Y.Z: <what changed>`, with a matching section in `CHANGELOG.md`, tagged `vX.Y.Z`. The README installs the latest tag.
