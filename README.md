# UsBackup

UsBackup is a backup tool that runs on a backup server and pulls backups of your servers and devices to it: files, ZFS datasets, Proxmox VMs, database dumps, and the configs of OpenWrt, TrueNAS, Home Assistant and UniFi. It connects over SSH, or over the device's own protocol for UniFi controllers and FTP servers. Nothing is installed on the hosts it backs up.

Every run creates a new version. With `format: incremental` (the default for files and FTP), unchanged files are hard-linked to the previous version. A retention policy removes old versions, and the latest one can be replicated to another disk, a remote server or cloud storage. A deduplicated storage stores unchanged data only once and is encrypted as well.

## Features

- Files: incremental (hard-linked), full or as a tar archive
- ZFS datasets, Proxmox VMs, database dumps or the output of any command
- OpenWrt, TrueNAS, Home Assistant and UniFi configs, FTP/FTPS servers
- Retention policies (last, hourly, daily, weekly, monthly, yearly), per job or per source
- Replication to another disk, a remote server over SSH, or a deduplicated, encrypted storage (disk, SSH, SFTP, S3)
- Cron-like schedules, or jobs run by hand
- `versions`, `ls`, `restore` and `mount` commands for every storage
- `verify` reads the versions back and checks them against their checksums, by hand or as a scheduled job
- Email and Slack reports, a `healthcheck` command for monitoring
- One YAML config file, checked with `usbackup configtest`

## Requirements

On the backup server: Python 3.10 or newer, `ssh` and `rsync`, and `restic` 0.17 or newer for deduplicated storages and handlers (0.20 or newer recommended, older versions can hang when the storage is full).
On Debian or Ubuntu: `apt install python3-venv openssh-client rsync`, plus `restic` and `fuse3` for deduplicated storages.

On the hosts: SSH and what the handler uses: `rsync` for files, `zfs` for datasets, `vzdump` on Proxmox.

`usbackup configtest` lists anything else the config needs.

## Installation

```
python3 -m venv /opt/usbackup
/opt/usbackup/bin/pip install git+https://github.com/septi0/usbackup.git@v4.5.0
ln -s /opt/usbackup/bin/usbackup /usr/local/bin/usbackup
```

## Quick start

1. Give root on the backup server SSH key access to each host, and accept each host key once by connecting by hand. UsBackup never answers SSH prompts.

2. Create the storage folder (`mkdir -p /data/backup`) and `/etc/opt/usbackup/config.yml`:

   ```yaml
   sources:
     - name: web1
       host: root@web1.lan
       handlers:
         - handler: files
           limit: [/etc, /home, /var/www]

   storages:
     - name: local
       path: /data/backup

   jobs:
     - name: nightly
       dest: local
       schedule: 0 2 * * *
       retention_policy: {daily: 7, weekly: 4, monthly: 6}
   ```

3. Check it and run the job once:

   ```
   usbackup configtest
   usbackup run --job nightly
   ```

4. Copy `usbackup.sample.service` to `/etc/systemd/system/usbackup.service` and enable it:

   ```
   systemctl daemon-reload
   systemctl enable --now usbackup
   ```

`config.sample.yml` lists every option.

## Configuration

The config has four parts:

- `sources`: the hosts to back up, and what to back up on each (the handlers, each at most once per source)
- `storages`: where versions are kept
- `jobs`: which sources go to which storage, when, and how many versions to keep
- `notifiers`: where reports are sent after a job

The config is read from `/etc/usbackup/config.yml`, `/etc/opt/usbackup/config.yml`, `~/.config/usbackup/config.yml`, or `--config`.

Hosts are written as `[user@]host[:port]`, for example `root@nas.lan:2222`, and `localhost` is the backup server itself. Hosts without a key take a password in `auth_secret`, stored in the config in plain text.

Secrets can go in a `secrets.env` file next to the config, one `NAME=value` per line, and be used in the config as `${NAME}`.

Versions are kept in `<storage>/<source>/<date>/`, with a `latest` link to the newest complete one. The storage folder must exist, UsBackup never creates it. For a removable disk, use a folder on the disk (`/mnt/usb/backup`), not the mount point. Only root can open the source folders.

## Common tasks

### Run a job by hand

```
usbackup run --job nightly
usbackup run --job nightly --limit web1    # only some of its sources
```

A job with `schedule: manual` only runs this way, for example a replication to a USB disk.

`usbackup run --dest local --limit web1` runs a one-off job that isn't in the config. See `usbackup run --help`.

### Keep a copy offsite

Add the remote server as a storage, and a replication job that copies the latest version of each source there:

```yaml
storages:
  - name: offsite
    path: ssh://root@offsite.example.com/srv/backup

jobs:
  - name: offsite
    type: replication
    replicate: local
    dest: offsite
    schedule: 0 5 * * *
    retention_policy: {daily: 14, monthly: 6}
```

The remote needs `rsync`, and UsBackup has to connect as root there, or file owners are lost. Only changes are sent, and a version is never copied twice.

### Deduplicated copies

A deduplicated storage keeps unchanged data only once and encrypts everything. Use it to keep many versions, or on storage you don't fully trust (a USB disk, a VPS, cloud storage):

```yaml
storages:
  - name: cloud
    path: s3://AKIAEXAMPLEKEYID@s3.eu-central-1.amazonaws.com/my-bucket/usbackup?region=eu-central-1
    format: deduplicated
    auth_secret: ${S3_SECRET}
    encryption_password: ${CLOUD_PASSWORD}
```

Use it as the `dest` of a replication job. The `path` is a local folder, `ssh://user@host/path`, `sftp://user@host/path` (for example a Hetzner Storage Box) or `s3://...`. Create the folder or bucket once. Keep a copy of `encryption_password` outside the backup server. Deduplicated storages need UsBackup to run as root.

A `proxmox_vms` handler can store its dumps deduplicated too, with `format: deduplicated` (experimental). The rest of the version stays plain, and replicas copy both. See `config.sample.yml`.

### Clean up old versions

Retention runs after every job. To apply it now, or to see what it would remove:

```
usbackup prune --job nightly --dry-run
usbackup prune --job nightly
```

The newest version of a source is always kept.

### Verify backups

Every backup writes the SHA-256 of its files to `checksums.sha256` in the version, and replicas copy it along. `verify` reads the versions back and checks them: plain storages against these checksums, deduplicated ones with restic's own (`restic check --read-data`).

```
usbackup verify --storage offsite
usbackup verify --storage offsite --source web1 --slice 3/12
```

It reads all the data, which takes as long as copying it. On remote storages, plain files are read on the storage host and only their checksums are sent, deduplicated data is downloaded. A verify job reads one part per run, in turn:

```yaml
jobs:
  - name: check-offsite
    type: verify
    dest: offsite
    schedule: 0 6 * * 0
    slices: 4
```

Each run moves on to the next part, also after a failed one. Versions written before checksums existed are skipped with a warning. Nothing is repaired: a damaged version is reported, and the run fails.

### Monitor it

```
usbackup stats
usbackup versions --storage local
usbackup versions --storage local --source web1
usbackup healthcheck --max-backup-age 26 --max-replication-age 720 --max-verification-age 720
```

`stats` shows the last run of every source, `versions` what a storage holds, and `healthcheck` prints `OK` or the problems it found, exiting with 1 on problems.

Exit codes: `0` success, `1` a job or a source failed, `2` bad arguments or config.

## Restoring

List files with `usbackup ls`, restore with `usbackup restore`, browse with `usbackup mount`. They only read the storage. Don't change anything inside the storage folders.

```
usbackup versions --source web1
usbackup ls --source web1 --handler files --path /etc
usbackup restore --source web1 --path /etc/nginx --target /root/restore
usbackup restore --source web1 --path /etc/nginx/nginx.conf --target - | less
usbackup mount --source web1 --version 2026-11-27 --mountpoint /root/browse
```

- `--storage` and `--handler` can be left out when there's only one, otherwise the command lists them.
- `--version` is `latest` (the default), a date (`2026-11-27`) or a version name from `usbackup versions`.
- `--path` is a path for `files` and `ftp`, a VM ID for `proxmox_vms`, a dataset for `zfs_datasets`, or a file name as `ls` shows it.
- `ls` lists one level of a version, with file sizes.
- `restore` copies into an empty or new local folder, and `--path` restores only part of it. `--target -` writes a single file to stdout instead, to pipe it into another command.
- `mount` shows the version read-only until Ctrl-C, except VM dumps with `format: deduplicated`, which are restored instead.

What a restore gives back:

| Handler | Restored |
|---|---|
| `files` | the files under their full path, for example `etc/nginx/` |
| `files` (`format: archive`) | `archive.tar.gz` |
| `zfs_datasets` | one stream per dataset, for example `rpool_data.zfs` |
| `zfs_datasets` (`format: incremental`) | one chain per dataset, for example `rpool_data.000.zfs`, `rpool_data.001.zfs`, received in order |
| `proxmox_vms` | one dump per VM, for example `vzdump-qemu-100.vma.zst` (`format: deduplicated`: `vzdump-qemu-100.vma`) |
| `command` | the command's output, for example `all.sql.zst` |
| `homeassistant` | `archive.tar`, a Home Assistant backup |
| `openwrt` | `archive.tar.gz`, as made by `sysupgrade -b` |
| `truenas` | `freenas-v1.db` and `pwenc_secret` |
| `unifi` | `unifi_backup.unifi` |
| `ftp` | the downloaded files |

Test a restore now and then.

## Security notes

- The backup server can log in to every host and holds a copy of everything. Protect it accordingly.
- Keep the storage on an encrypted disk (LUKS, ZFS encryption), especially a removable one. UsBackup doesn't encrypt plain storages.
- Mount the storage with `nosuid,nodev`.

## Upgrading

See [CHANGELOG.md](CHANGELOG.md). Each release lists what to check before updating.

## Contributing

Bug reports and ideas are welcome as [GitHub issues](https://github.com/septi0/usbackup/issues). See [CONTRIBUTING.md](CONTRIBUTING.md) for working on the code.

## License

GPL v3, see [LICENSE](LICENSE). UsBackup comes without any warranty.
