# UsBackup

UsBackup backs up your servers from one place. It runs on a backup machine and pulls the data in, over SSH for servers and over their own protocols for devices like UniFi controllers or FTP servers: files, ZFS datasets, Proxmox VMs, database dumps and the configs of OpenWrt, TrueNAS, Home Assistant and UniFi. There's no agent to install on the hosts you back up: they only need SSH and the usual tools for what you back up, like `rsync` for files.

Every run creates a new version on disk. Unchanged files are hard-linked to the previous version, so keeping a lot of history costs little space. Old versions are cleaned up by a retention policy, and the latest one can be replicated to a second disk, another server or cloud storage, encrypted with restic if you don't trust where it's going.

## Features

- Files: incremental (hard-linked), full or as a tar archive
- ZFS datasets, Proxmox VMs, database dumps or the output of any command
- OpenWrt, TrueNAS, Home Assistant and UniFi configs, FTP/FTPS servers
- Retention policies (last, hourly, daily, weekly, monthly, yearly), per job or per source
- Replication to another disk, a remote server over SSH, or an encrypted, deduplicated storage kept with restic (disk, SSH, SFTP, S3)
- Cron-like schedules, or jobs you run by hand
- `versions`, `restore` and `mount` commands that work the same on plain and deduplicated storages
- Email and Slack reports, a `healthcheck` command for monitoring
- One YAML config file, checked with `usbackup configtest`

## Requirements

On the backup server:

- Python 3.10 or newer
- `ssh` and `rsync`
- `tar`, only for `files` archive mode on the backup server itself (`host: localhost`)
- `sshpass`, only for hosts that use a password instead of a key
- `zstd` or `gzip`, only if a `command` handler compresses its output
- `restic` 0.17 or newer and `unshare` (util-linux), only for deduplicated storages
- `sftp`, only for `sftp://` storages
- `mount` and `umount` (util-linux), for deduplicated storages and for `usbackup mount`
- `fusermount` (from `fuse3`), only to `usbackup mount` a deduplicated storage

On the hosts you back up, only SSH and whatever the handler uses: `rsync` for files, `zfs` for datasets, `vzdump` on Proxmox, and so on.

`usbackup configtest` tells you if something your config needs is missing on the backup server.

## Installation

Install it into its own virtualenv:

```
python3 -m venv /opt/usbackup
/opt/usbackup/bin/pip install git+https://github.com/septi0/usbackup.git
ln -s /opt/usbackup/bin/usbackup /usr/local/bin/usbackup
```

`pipx install --global git+https://github.com/septi0/usbackup.git` works too, and puts it in the same place.

Or run it from a checkout, without installing:

```
git clone https://github.com/septi0/usbackup.git
cd usbackup
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python run.py --help
```

## Quick start

1. As root on the backup server, create a key if you don't have one, copy it to the host and accept the host key once (UsBackup won't do that for you):

   ```
   ssh-keygen -t ed25519
   ssh-copy-id root@web1.lan
   ssh root@web1.lan true
   ```

2. Create the storage folder, `mkdir -p /data/backup` (UsBackup creates the folders inside it, but never the storage folder itself), and `/etc/usbackup/config.yml`:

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

4. Run it as a service, so the schedule takes over. Copy `usbackup.sample.service` to `/etc/systemd/system/usbackup.service`, then:

   ```
   systemctl daemon-reload
   systemctl enable --now usbackup
   ```

`config.sample.yml` lists every option with a short explanation. Start from the example above and add what you need.

## Configuration

The config has four parts:

- `sources`: the hosts to back up, and what to back up on each (the handlers)
- `storages`: where backups go, a local path, or for replicas a remote server or a deduplicated storage
- `jobs`: which sources go to which storage, when, and how many versions to keep
- `notifiers`: where reports are sent after a job

UsBackup looks for the config in `/etc/usbackup/config.yml`, `/etc/opt/usbackup/config.yml` and `~/.config/usbackup/config.yml`, or wherever `--config` points.

Hosts are written as `[user@]host[:port]`, for example `root@nas.lan:2222`. Use `localhost` for the backup server itself. Use SSH keys. If a host only takes a password, put it in `auth_secret` (on the source, or on the storage for remote storages): it works, but it sits in the config in plain text.

Passwords and tokens can go in a `secrets.env` file next to the config, one `NAME=value` per line, and be used in the config as `${NAME}`.

Backups end up in `<storage>/<source>/<date>/`, with a `latest` link to the newest one that finished. The storage folder has to exist: if it's missing, the run fails instead of creating it, so an unmounted disk never fills the system disk. For a removable disk, point the storage at a folder on the disk (`/mnt/usb/backup`), not at the mount point. Only root can open the source folders, because backups keep the permissions and setuid programs of the hosts they come from.

## Common tasks

### Run a job by hand

```
usbackup run --job nightly
usbackup run --job nightly --limit web1    # only some of its sources
```

A job with `schedule: manual` never runs on its own, only like this. That's handy for a replication to a USB disk you plug in now and then.

You can also run a one-off job without adding it to the config, for example `usbackup run --dest local --limit web1`. See `usbackup run --help` for the options.

### Keep a copy offsite

Add the remote server as a storage and a replication job that copies the latest version of each source there:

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

The remote needs `rsync`. Connect as root, otherwise rsync silently loses file owners there. You can limit what that key may do in the remote `authorized_keys`, for example `from="<backup server ip>",restrict ssh-ed25519 ...`.

Only what changed is sent, and unchanged files are hard-linked to the previous replica. A replica has the same name as the version it copies, so a version is found by the same name on every storage. A version that's already there isn't copied again.

### Encrypted offsite copies

If you don't trust where the copies go (a USB disk, a VPS, cloud storage), replicate to a deduplicated storage instead. It keeps the versions of each source as snapshots in a [restic](https://restic.net) repository, which encrypts everything and stores unchanged data only once, however many versions you keep:

```yaml
storages:
  - name: cloud
    path: s3://AKIAEXAMPLEKEYID@s3.eu-central-1.amazonaws.com/my-bucket/usbackup?region=eu-central-1
    format: deduplicated
    auth_secret: ${S3_SECRET}
    encryption_password: ${CLOUD_PASSWORD}
```

Use it as the `dest` of a replication job, like any other storage. The `path` is a folder on the backup server, `ssh://user@host/path` for a server with a shell, `sftp://user@host/path` for one that only allows file transfers (like a Hetzner Storage Box), or `s3://...` for S3 compatible storage. Each source gets its own repository, `<storage>/<source>/repositories/restic/`, created on its first replica. As with a plain storage, the storage folder itself is never created, so create it once (`mkdir /mnt/usb/offsite`) and an unmounted disk fails the run instead of filling the system disk. On S3, create the bucket first: with `region` in the path, a missing bucket is created by restic on the first replica, so check its name. Without `region`, the run fails after restic's retries. The endpoint must use HTTPS. Keep a copy of `encryption_password` somewhere other than the backup server: without it, the copies can't be restored.

After each replica, UsBackup removes the snapshots the retention policy doesn't keep, frees their space (`restic prune`) and checks the repository structure (`restic check`). Run `restic check --read-data` yourself now and then to verify the data too. Deduplicated storages need UsBackup to run as root.

Good to know:

- An S3 bucket can't be listed without an S3 tool, so `usbackup versions` there only shows the sources in the config. A source you removed or renamed keeps its repository, reach it with `--source OLDNAME`.
- An `sftp://` storage needs an SSH key, `auth_secret` doesn't work there.
- A Hetzner Storage Box has no shell, so it can only hold deduplicated storages, and it allows 10 connections at once: keep the job's `concurrency` below that.

The repository of a source, for restoring with restic itself:

| Path | Repository of source `web1` | Credentials |
|---|---|---|
| `/mnt/usb/offsite` | `/mnt/usb/offsite/web1/repositories/restic` | |
| `ssh://user@host:22/srv/offsite` or `sftp://...` | `sftp://user@host:22//srv/offsite/web1/repositories/restic` | SSH key. `ssh://` also takes `auth_secret` as the SSH password |
| `s3://KEYID@endpoint/bucket/path` | `s3:endpoint/bucket/path/web1/repositories/restic` | `KEYID` and `auth_secret` as `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, or leave out both to use `~/.aws/credentials` |

To restore the latest replica of `web1` into `/restore` (restic asks for the `encryption_password`):

```
restic -r /mnt/usb/offsite/web1/repositories/restic restore latest:/run/usbackup/restic/web1 --target /restore
```

`/restore` then holds the version as it was on the backup server (`files/`, `command/`, ...), so the [Restoring](#restoring) table applies. `usbackup restore` does the same without restic's options, see [With UsBackup](#with-usbackup).

### Clean up old versions

Retention runs after every job. To apply it right away, or to see what it would delete:

```
usbackup prune --job nightly --dry-run
usbackup prune --job nightly
```

The newest version of a source is always kept.

### Monitor it

```
usbackup stats
usbackup versions --storage local
usbackup versions --storage local --source web1
usbackup healthcheck --max-backup-age 26 --max-replication-age 720
```

`stats` shows the last result of every source (`--json` for scripts, `--size` for the size of the latest versions). `versions` reads a storage itself, plain or deduplicated: without `--source` one line per source with its number of versions, the oldest and the newest, otherwise every version of that source. It also lists sources that are on the storage but no longer in the config, and marks versions that are still being written or were left by a crash. A storage that can't be read (an unmounted disk, an unreachable server) is an error, never an empty list. `healthcheck` prints `OK` and exits with 0 when the service is running and every scheduled source had a good backup in the last 26 hours. Otherwise it prints one line per problem and exits with 1, so it's easy to call from a monitoring check or a cron job.

Exit codes: `0` success, `1` a job or a source failed, `2` bad arguments or config.

## Restoring

Use `usbackup restore` to get data back and `usbackup mount` to browse a version, see [With UsBackup](#with-usbackup). Both only read the storage, so the versions stay exactly as the backup left them. Don't work inside the storage folders yourself: files are hard-linked between versions, so editing a file or changing its owner or permissions in one version changes it in every version that shares it, and a moved or deleted file leaves that version incomplete without UsBackup noticing.

You still don't need UsBackup to restore anything, for when it isn't available. Go to the version you want, usually `<storage>/<source>/latest/`, and copy out of it (never into it) with the normal tools:

| Handler | What's stored | How to restore |
|---|---|---|
| `files` | the files, under `files/` with their full path | `rsync -a latest/files/etc/ root@host:/etc/`. Archive mode: `tar --acls --xattrs -xzf archive.tar.gz` |
| `zfs_datasets` | one stream per dataset, e.g. `rpool_data.zfs` | `zfs receive rpool/data < rpool_data.zfs` (add `-F` to overwrite) |
| `proxmox_vms` | one dump per VM, e.g. `vzdump-qemu-100.vma.zst` | copy it to a Proxmox host, `qmrestore vzdump-qemu-100.vma.zst 100` |
| `command` | the command's output, e.g. `all.sql.zst` | decompress if needed, then use the matching tool (`psql -f all.sql`) |
| `homeassistant` | `archive.tar`, a normal Home Assistant backup | upload it in Home Assistant, or pick it when setting up a new install |
| `openwrt` | `archive.tar.gz`, the same as `sysupgrade -b` | `sysupgrade -r archive.tar.gz` on the router, or upload it in LuCI |
| `truenas` | `freenas-v1.db` and `pwenc_secret` | upload the database in TrueNAS. To keep saved passwords, put both in a `.tar` and upload that |
| `unifi` | `unifi_backup.unifi` | restore it from the UniFi backup settings |
| `ftp` | the downloaded files, under `ftp/` | upload them back with any FTP client |

Replicas on deduplicated storages are restored with `restic restore`, see [Encrypted offsite copies](#encrypted-offsite-copies).

Restore as root, so owners and permissions come back right. On SELinux hosts, run `restorecon -R` on what you restored, since labels aren't backed up.

### With UsBackup

`usbackup restore` and `usbackup mount` work the same on every storage, plain or deduplicated, so you don't need to know how a copy is stored:

```
usbackup versions --storage local --source web1
usbackup restore --storage local --source web1 --handler files --path /etc/nginx --target /root/restore
usbackup mount --storage cloud --source web1 --handler files --version 2026-11-27 --mountpoint /root/browse
```

- `--handler` picks one part of the version (`files`, `zfs_datasets`, ...). Without it, the command lists the handlers the version has.
- `--version` is `latest` (the default), a date (`2026-11-27`) or a version name from `usbackup versions`. A date with several versions fails and lists them, so you pick one by name. Versions that are still being written are never used.
- `restore` copies into a local folder that's empty or doesn't exist yet, and leaves it readable only by root, keeping owners, permissions, ACLs, xattrs, hard links and sparse files. `--path` restores only part of the handler folder and can be given more than once. Paths are kept: `--path /etc/nginx` lands in `/root/restore/etc/nginx/`. To put files back on a host, copy them from there yourself, for example with `rsync -aHAX --numeric-ids`.
- `mount` shows the version read-only at an empty folder until you press Ctrl-C (or close the terminal), then unmounts it. It works for storages on the backup server and deduplicated storages, not for plain SSH storages: use `restore` for those.
- Both need root. A plain `restore` waits for no one: if a job is using that source, it fails and asks you to try again, so the version can't be pruned halfway.

Try a restore once in a while, before you need one.

## Security notes

- The backup server can log in to all your hosts and holds a copy of everything. Protect it like the most important machine you have.
- Put the backup storage on an encrypted disk (LUKS, ZFS encryption), especially if it's a removable one. UsBackup doesn't encrypt local backups itself.
- Mount the storage with `nosuid,nodev`, as an extra guard against programs and device files coming from a compromised host.

## Upgrading

See [CHANGELOG.md](CHANGELOG.md). Each release lists what to check before you update.

## Contributing

Bug reports and ideas are welcome as [GitHub issues](https://github.com/septi0/usbackup/issues). See [CONTRIBUTING.md](CONTRIBUTING.md) if you want to work on the code.

## License

GPL v3, see [LICENSE](LICENSE). UsBackup comes without any warranty, so test your backups.
