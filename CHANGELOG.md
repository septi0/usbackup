# Changelog

User-visible changes per release. Read the "Upgrading" notes before updating a running setup.

## 4.5.2

Fixed:

- On a storage whose file system takes both Unicode spellings of a character (like `ä`) for one name, such as ZFS with `normalization`, `checksums.sha256` listed both names when a source had two such files, and `verify` reported one as missing. Versions written by 4.5.1 keep the wrong entries until they leave through retention.

## 4.5.1

Changed:

- Backups of sources with many files finish sooner: the checksums are written without listing the files of the new and the previous version again. Listing 435,000 files took over 5 minutes on a hard disk, twice per backup.

Fixed:

- `restore --target -` from a deduplicated storage could write restic's message about a locked repository into the output when a job was pruning it.

## 4.5.0

Upgrading:

- The first backup of each source after updating reads all of its files once to write their checksums, so it takes longer. Later backups only read new and changed files.
- Versions written before 4.5.0 have no checksums: `verify` skips them with a warning until they leave through retention.
- Backups and `verify` need `find`, `xargs` and `sha256sum` on the backup server, and `verify` on the storage host of remote plain storages too.

Added:

- Every backup to a plain storage writes the SHA-256 of its files to `checksums.sha256` in the version, in the format of sha256sum. Files hard-linked to the previous version keep their checksums without being read again. Replicas copy the file along.
- `verify` reads the versions on a storage back and checks them: plain storages against their checksums, read on the storage host, deduplicated data with `restic check --read-data`. `--source` checks one source, `--slice K/M` one part of the data. Damaged, missing and unreadable files are reported under every version holding them, the first 100 by name, and the run fails. Nothing is repaired. Restores and mounts keep working during a verify. It needs root.
- Jobs with `type: verify` check a storage on a schedule, one of `slices` parts per run in turn (1 to 256), also moving on after a failed part. `bwlimit` limits reading deduplicated data. `schedule` is required.
- `healthcheck --max-verification-age HOURS` reports sources whose last successful verification is older.
- `stats` shows the verifications per storage.

## 4.4.1

Changed:

- `versions` reads each source of a deduplicated storage with one restic command instead of two, and up to 8 sources at once (one per CPU core), so it's several times faster on remote storages.
- `ls`, `restore` and `mount` on deduplicated storages list the snapshots once per command and reuse what restic already listed: `ls --path` runs 4 restic commands instead of 12.
- `restic backup` runs with `--quiet`, so its progress lines are no longer kept in memory.

Fixed:

- Stopping UsBackup (Ctrl-C, SIGTERM, a service stop) could hang on Python 3.12 and 3.13 when it happened while a command was starting, and the cleanup then waited for the next start.

## 4.4.0

Upgrading:

- The datastore (backup and replication results for `stats` and `healthcheck`, run times and pending cleanups) moved out of the virtualenv to `/var/opt/usbackup` when running as root, otherwise `~/.usbackup`, so rebuilding the virtualenv no longer loses it. Before updating an install in a virtualenv, copy `<venv>/var/data.db` to the new folder and keep the folder readable by its owner only (`mkdir -m 700`), or `stats` and `healthcheck` stay empty until each job has run again.
- The restic cache is no longer kept in the virtualenv: it is in `/var/cache/usbackup` when running as root, otherwise `~/.cache/usbackup`, and rebuilds itself. The old `<venv>/var/cache` can be deleted.

## 4.3.0

Upgrading:

- Backup handlers written outside UsBackup that back up items (like VMs or datasets) can name their files with the `item_file()` and `file_item()` class methods, so `--path` takes the item's name. See "Handlers are plugins" in CONTRIBUTING.md.
- Backup handlers written outside UsBackup: the writer's `stream()` and `copy_file()` no longer take `incremental`.

Added:

- `ls` lists one level of a version: files with their sizes, and folders. It takes the same options as `restore`, and `--json`. Deduplicated VM dumps are listed too.
- `restore --target -` writes one file to stdout, for example straight into `zfs receive` on another host, without a copy on the backup server. Deduplicated VM dumps come out as the original `.vma`.
- `zfs_datasets` takes `format: incremental`: each run stores only what changed since the previous version, as the next part of a chain per dataset. A version holds its whole chain, unchanged parts hard-linked, and a chain starts over every 30 runs. The host keeps two bookmarks per dataset, no snapshots.
- Backup handlers get the names of the version and of the previous one, a stable id for what they keep on the host, and the previous version's file names from their writer. `unchanged()` without a size and date keeps a file as it is. See "Handlers are plugins" in CONTRIBUTING.md.
- `--path` of `restore` and `ls` takes a VM ID for `proxmox_vms` (`--path 100`) and a dataset for `zfs_datasets` (`--path rpool/data`). When nothing matches, the error lists what the version holds.

Changed:

- `versions` picks `--storage` like `restore`: the one storage the source is backed up to, or without `--source`, the only storage of the config.
- "Running cleanup jobs" is logged at `--log-level DEBUG` only.
- rsync's list of copied files is only collected at `--log-level DEBUG`, which saves memory on large copies.
- A long error keeps its first and last 10 lines instead of the first 20, so the reason a command stopped (like vzdump's `ERROR:` line) is no longer cut. `stats` and `healthcheck` show its last line.
- `restore`, `ls`, `mount` and `versions` without `--storage` say when no job backs up the source, instead of asking for `--storage`.
- Log lines of a source also name its job (`nightly.web` instead of `web`).
- `zfs_datasets` with `format: full` names its temporary snapshot `usbackup-full-ID-VERSION`, like the incremental ones, instead of `backup-UUID`.
- `aiohttp` is no longer a dependency: `unifi` uses the same HTTP client as `slack`, and gives up after 30 s without an answer.
- `stats --size` shows sizes like `ls` (`1.2 GiB` instead of `1.2G`).
- Sources and storages with `auth_secret` no longer log a password warning for every SSH command.

Fixed:

- `ls` and `restore` on plain storages failed on file and folder names that aren't valid UTF-8. `ls` prints them as their bytes.
- A failed `proxmox_vms` backup says why (vzdump's `ERROR:` line, like `Backup of VM 100 failed - ...`), instead of only its exit code.
- Two jobs running the same source at the same time no longer mix their lines into each other's report.

## 4.2.0

Upgrading:

- `mode` on `files` and `ftp` handlers is renamed to `format`, with the same values. `configtest` names the option to change. `mode` on `proxmox_vms` (vzdump's `snapshot`, `suspend` or `stop`) stays.
- A source takes each handler once. A repeated handler fails `configtest`: move it to a second source for the same host. Two handlers of one kind wrote into the same folder of the version, so their files could overwrite each other, and a `proxmox_vms` pair with different formats restored only part of the VMs.
- `command` handlers list their commands under `commands`, each with its own `cmd`, `file` and `compress`. Several `command` handlers of a source become one, for example `commands: [{cmd: pg_dumpall, file: all.sql}, {cmd: mysqldump --all-databases, file: my.sql}]`.
- restic 0.20 or newer is recommended. Older versions can hang instead of failing when the storage runs full during a backup, also on deduplicated replicas since 4.0. 0.17 still works, with a warning.
- Backup handlers written outside UsBackup need a change: `backup()` takes no arguments, commands on the host go through `self._host.exec()` and `self._host.cleanup()`, and all data through `self._writer` (`stream`, `copy_file`, `copy_tree`, `write`, `unchanged`). `BackupHandlerError` and `NotificationHandlerError` take only a message. See "Handlers are plugins" in CONTRIBUTING.md.

Added:

- `proxmox_vms` handlers can store their dumps deduplicated with `format: deduplicated` (experimental). Unchanged VM data is stored once instead of a full dump per version. The dumps go uncompressed into a repository per source next to the plain versions, and `restore` gives back each original `.vma`. Replication copies them to plain and deduplicated replicas. `mount` isn't available for them. Needs `restic` on the backup server.
- `fleecing` on `proxmox_vms` handlers: a Proxmox storage for vzdump's fleecing image, so writes of the VM wait less during the backup. Recommended with `format: deduplicated`. Needs Proxmox VE 8.2 or newer.

Changed:

- `command` handlers no longer hard-link an output identical to the previous version's: each version has its own copy. Hard links only happen where the handler offers them as a `format` (`files`, `ftp`).
- Expected handler failures (a wrong UniFi password, an unreachable UniFi controller or FTP server, a refused FTP login, a refused file name, a dump that doesn't match its format) are logged in one line, like host failures. The traceback shows at `--log-level DEBUG`.
- A `limit` entry of `zfs_datasets`, `proxmox_vms` or `ftp` that isn't found on the host is logged as a warning, e.g. a deleted VM. The rest is backed up as before.
- `stats --size` shows the repository of deduplicated handlers next to the version folder, e.g. `4.0K + repository 21G`. It holds all versions together.

Fixed:

- `compress: none` on `proxmox_vms` handlers failed, vzdump expects `0`.

## 4.1.0

Upgrading:

- New dependency: `botocore`, installed with the update.

Added:

- `mount` works on plain `ssh://` storages too, through `sshfs` on the backup server.
- `sftp://` storages accept `auth_secret` (an SSH password), like the other remote storages.

Changed:

- `restore` and `mount` no longer need `--storage` and `--handler` when there's only one choice: the storage the source is backed up to, and the handler the version has. With several, the command lists them.
- `stats` shows one table line per source: last run, result, last success and elapsed time. `--json` is unchanged.
- Failures of hosts and tools (an unreachable host, a wrong password, a failed rsync) are logged in one line, with the traceback only at `--log-level DEBUG`.
- A missing S3 bucket fails the run and is never created, also with `?region=` in the path. Before, restic created it on the first replica.
- An S3 endpoint that doesn't answer fails the check after about a minute.

Fixed:

- A wrong `auth_secret` on an `ssh://` storage is reported as a login failure, not as a missing storage folder.

## 4.0.0

Upgrading:

- Restic storages are now `format: deduplicated` with a plain location, `configtest` rejects the old `restic+` paths:
  - `restic+local:///mnt/usb/repo` becomes `path: /mnt/usb/offsite` and `format: deduplicated`
  - `restic+sftp://user@host/path` becomes `ssh://user@host/path` (a server with a shell) or `sftp://user@host/path` (file access only)
  - `restic+s3://...` becomes `s3://...`
- Each source now has its own repository, `<storage>/<source>/repositories/restic/`, instead of one repository for all sources. Existing restic repositories aren't read: point the storage at a new folder, and the next replication makes fresh copies. The old repository stays readable with restic itself until you delete it.
- The folder of a deduplicated storage has to exist, like the folder of a plain storage, it's never created. The step "create the repository folder by hand" is gone.
- `configtest` rejects handler options that had no effect: `bwlimit` on a `files` handler in `mode: archive`, `tls_mode` on an `ftp` handler without `tls: true`, and `zstd_threads` on a `proxmox_vms` handler with another `compress` than `zstd`. Remove them from the config.

Added:

- `sftp://` storages, for servers that only allow file access, like a Hetzner Storage Box. They can only hold the deduplicated format, and need an SSH key.

Changed:

- A deduplicated storage over SSH or SFTP checks its storage folder first, so an unmounted disk on the server fails the run instead of getting a new repository.
- Each source creates, prunes and checks its own repository in its own run. A source whose repository can't be created no longer skips the others, and a failed prune or check fails that source's run.
- On S3, `versions` only lists the sources in the config. Use `--source OLDNAME` for one you removed or renamed.

Fixed:

- A replica on a deduplicated storage that couldn't read all of its version is removed again, instead of counting as replicated. The next run copies the version again.
- After a crash during a replica, the next run no longer skips removing old snapshots, `restic prune` and `restic check` because of the crashed run's lock.

## 3.3.0

Changed:

- `truenas` backups keep the owner, permissions and times of `freenas-v1.db` and `pwenc_secret`, like every other copy.

## 3.2.0

Upgrading:

- Owners are now copied as numbers (`--numeric-ids`). Before, a file whose owner name also exists on the backup server with another uid was stored with the backup server's uid. Compare `getent passwd` and `getent group` on each host with the backup server: for every name with a different number, the next run stores the real number, so those files are copied once instead of hard-linked, and their replicas too. To avoid the extra space, fix the stored owners in place before updating.
- `stats` no longer shows `versions`, `oldest` and `newest`, they were only correct at the end of the last run. Use `usbackup versions`, which reads the storage itself.
- A replica now has the name of the version it copies, instead of the time of the replication. Existing replicas keep their names. A replication with no new backup to copy is skipped as "already replicated". On a plain storage, a replica made earlier on the day you update may show as incomplete in `usbackup versions` until the next replica, since its old name sorts after the new one. It holds the same data.
- `configtest` rejects a source that one job backs up into a storage while another job replicates it into the same storage. They would share one folder and prune each other's versions.

Added:

- `usbackup versions --storage S [--source X]`: the versions on a storage, plain or restic, read from the storage itself. It also lists sources that are no longer in the config, and marks versions that are still being written or were left by a crash.
- `usbackup restore`: restores one handler of a version, or paths inside it, into an empty local folder, the same way for plain and restic storages.
- `usbackup mount`: shows one handler of a version read-only at an empty folder until you stop it. Restic storages need `fusermount` (from `fuse3`).

Changed:

- Closing the terminal (SIGHUP) stops a run cleanly, like Ctrl-C, instead of leaving its lock or mounts behind.
- Errors like an unknown storage or an unmounted disk are logged without a traceback.

## 3.1.1

Fixed:

- Backups of hosts with `system.*` extended attributes (e.g. NFSv4 ACLs on TrueNAS) failed with "lsetxattr ... Operation not supported" on every file, and copied the whole host again instead of hard-linking unchanged files. Since 2.12.0, rsync copied the `system.*` namespace, which it skips by default. Replications had the same gap.

## 3.1.0

Upgrading:

- `configtest` now fails when a value is a `${NAME}` that `secrets.env` doesn't define, instead of using the text `${NAME}` as the value. Run `usbackup configtest` before updating a running setup.

Changed:

- A relative FTP `limit` path is reported by `configtest` instead of failing the backup.
- An empty config file, or one that isn't a YAML mapping, gets a clear error instead of a traceback.
- README: how to restore a restic replica, creating the `restic+local` repository folder, unmounted disks on SFTP servers, and S3 keys from `~/.aws/credentials`.

Fixed:

- A Slack API that stopped answering could hang a job forever, so the service skipped all its later runs. Slack calls now give up after 30 seconds.
- `--log` with a bare file name (`--log usbackup.log`) failed with "No such file or directory".

## 3.0.0

Upgrading:

- `replication_mode` is gone, along with the `full` and `archive` modes and `encrypt_to`/`encrypt_password`. Replications to plain storages are always incremental. For encrypted copies, replicate to a restic storage (`restic+local`, `restic+sftp` or `restic+s3`) with an `encryption_password`. `configtest` rejects the old options.
- Old archive or full replicas stay where they are. UsBackup doesn't manage them anymore, so delete them by hand once the new replica is in place.
- Passwords don't go in the host or path anymore (`user:password@host`). Move them to the new `auth_secret` option of the source or storage. `configtest` tells you where.
- Storage folders aren't created anymore, only the source folders inside them. A missing storage folder fails the run, so an unmounted disk can't fill the system disk. Existing setups are fine. For a removable disk, point the storage at a folder on the disk rather than the mount point, or this doesn't protect it.
- Restic storages need UsBackup to run as root. The startup check says so.

Added:

- Restic storages for replicas: encrypted and deduplicated, on a disk, an SFTP server or S3 compatible storage (HTTPS endpoints). Needs restic 0.17 or newer.
- `auth_secret` for sources and storages, so passwords and keys with any characters work.

Changed:

- The `--replication-mode` and `--encrypt-to` options of `usbackup run` are gone.

## 2.12.0

Upgrading:

- UniFi and FTPS now check TLS certificates. If your controller or FTP server uses a self-signed certificate (the UniFi OS default), add `verify_tls: false` to the handler, or its backups will fail.
- `files` handlers need a `limit` now. Leaving it out used to mean the whole `/`, which never worked because of `/proc`, `/sys` and `/dev`. For a full system, use `limit: [/]` and exclude those.
- New source folders on a storage are created with mode 700, so only root can get into the backups. Existing folders aren't changed. Lock them once by hand, on local and remote storages: `chmod 700 <storage>/<source>` for each source.
- `configtest`, `run`, `prune` and `daemon` now stop if a tool they need is missing on the backup server (for example `sshpass` for a host with a password).
- SELinux labels aren't copied anymore. Run `restorecon -R` on restored paths on SELinux hosts.

Added:

- Encrypted archive replications for offsite copies: `encrypt_to` (age or SSH public keys) or `encrypt_password` (gpg).
- `bwlimit` for replication jobs (incremental and full modes).
- `verify_tls` for the `unifi` and `ftp` handlers, and `server: host:port` for FTP.
- Startup check for the tools your config needs.

Changed:

- `files` archives and archive replications keep sparse files, ACLs and xattrs when GNU tar is available. Extract them with `tar --acls --xattrs -xzf`.
- Files that vanish or change while they're being backed up (rotated logs, temp files) are logged as warnings instead of failing the whole backup. Unreadable files still fail it.
- Sources aren't pinged before a backup anymore, so hosts that block ping work.
- Error messages are cut to 20 lines in stats, logs and reports.
- A full disk is reported as such, also when streaming from a remote host.
- Packaging moved to `pyproject.toml` and `setup.py` is gone. Install with pip as before (see the README); `python setup.py install` no longer works.

Fixed:

- Security: a malicious FTP server could write files outside the backup folder.
- Security: a compromised source could plant a setuid program that local users on the backup server could run (fixed by the 700 folders above).
- `files` archive mode failed for local sources and ignored `exclude`.
- Implicit FTPS didn't work with vsftpd and pure-ftpd.
- An unresponsive FTP server hung the backup forever. It now gives up after 30 to 60 seconds.
- Source names like `..` or `a/b` were accepted and could write outside the storage. `configtest` rejects them now.
- The service removed its pid file before it finished cleaning up.

## 2.11.1

- Fixed explicit FTPS with pure-ftpd: data connections start TLS after the transfer command.

## 2.11.0

- FTP explicit TLS mode (`tls_mode: explicit`, AUTH TLS on port 21).

## 2.10.0

- New `command` handler: stores the output of any command, like a database dump. Output can be compressed, and unchanged outputs are hard-linked to the previous version.

## 2.9.3

- Sparse files stay sparse in `files` backups and replications.
- `zfs_datasets` sends blocks as stored on disk (`zfs send -Lec`) by default.
- `proxmox_vms` compresses with several threads (`zstd_threads`, half the cores by default).
- Fixed `bwlimit` for `proxmox_vms`.

## 2.9.2

- `unifi` and `ftp` require `server`, so `configtest` reports it when it's missing.

## 2.9.1

- `zfs_datasets` sends compressed streams by default. Set `compressed: false` for the old format.

## 2.9.0

- New `healthcheck` command for monitoring.
- `stats` keeps the time of the last successful run.

## 2.8.3

- `stats --size` shows the size of the latest versions.

## 2.8.2

- `schedule: manual` for jobs that only run with `run --job`.

## 2.8.1

- `stats` shows version counts and replication results, and hides removed sources and storages.

## 2.8.0

- `run --job` runs a configured job by hand.
- New `prune` command, with `--dry-run`.

## 2.7.2

- `configtest` reports jobs that point to storages or sources that don't exist.

## 2.7.1

- Weekly retention uses ISO weeks.
- Daylight saving time changes are handled like cron does.
- A version folder that already exists is never reused.

## 2.7.0

Upgrading: stop the service before updating and start it again afterwards.

- Cron schedules follow standard cron rules. Weekdays count from Sunday (`0` or `7`), so schedules using the weekday field now run one day earlier than before, on the day you meant. Lists (`0,30`) work, and invalid values are rejected by `configtest`.
- `run` and `daemon` exit with a non-zero code on failure.
- An empty `retention_policy: {}` is now a config error instead of deleting everything but the latest version.
- Replication only copies the latest successful version of each source (the one `latest` points to). Storages from older versions need one successful backup first.
- Remote storages can only be replication destinations.
- New: per-source retention, replication to remote hosts over SSH, crash-safe locks and cleanup.

## 2.0

The config format and the folder layout changed and aren't compatible with 1.x. Version 1.x is still available in the `legacy` branch.
