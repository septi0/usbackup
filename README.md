# UsBackup

UsBackup backs up your servers from one place. It runs on a backup machine and pulls the data in, over SSH for servers and over their own protocols for devices like UniFi controllers or FTP servers: files, ZFS datasets, Proxmox VMs, database dumps and the configs of OpenWrt, TrueNAS, Home Assistant and UniFi. There's no agent to install on the hosts you back up: they only need SSH and the usual tools for what you back up, like `rsync` for files.

Every run creates a new version on disk. Unchanged files are hard-linked to the previous version, so keeping a lot of history costs little space. Old versions are cleaned up by a retention policy, and the latest one can be replicated to a second disk or another server, encrypted if you don't trust where it's going.

## Features

- Files: incremental (hard-linked), full or as a tar archive
- ZFS datasets, Proxmox VMs, database dumps or the output of any command
- OpenWrt, TrueNAS, Home Assistant and UniFi configs, FTP/FTPS servers
- Retention policies (last, hourly, daily, weekly, monthly, yearly), per job or per source
- Replication to another disk or to a remote server over SSH, optionally encrypted
- Cron-like schedules, or jobs you run by hand
- Email and Slack reports, a `healthcheck` command for monitoring
- One YAML config file, checked with `usbackup configtest`

## Requirements

On the backup server:

- Python 3.10 or newer
- `ssh`, `rsync` and `tar`
- `sshpass`, only for hosts that use a password instead of a key
- `zstd` or `gzip`, only if a `command` handler compresses its output
- `age` or `gpg`, only for encrypted replications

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

2. Create `/etc/usbackup/config.yml`:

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
- `storages`: where backups go, a local path or a remote server for replicas
- `jobs`: which sources go to which storage, when, and how many versions to keep
- `notifiers`: where reports are sent after a job

UsBackup looks for the config in `/etc/usbackup/config.yml`, `/etc/opt/usbackup/config.yml` and `~/.config/usbackup/config.yml`, or wherever `--config` points.

Hosts are written as `[user[:password]@]host[:port]`, for example `root@nas.lan:2222`. Use `localhost` for the backup server itself. Use SSH keys: passwords work, but they sit in the config in plain text.

Passwords and tokens can go in a `secrets.env` file next to the config, one `NAME=value` per line, and be used in the config as `${NAME}`.

Backups end up in `<storage>/<source>/<date>/`, with a `latest` link to the newest one that finished. Only root can open the source folders, because backups keep the permissions and setuid programs of the hosts they come from.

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

The default `incremental` mode only sends what changed. `full` copies everything each time, and `archive` packs each version into one `archive.tar.gz`.

### Encrypt offsite copies

If you don't trust the remote (a VPS, a cloud server), use `replication_mode: archive` and encrypt the archive before it leaves the backup server:

```yaml
    replication_mode: archive
    encrypt_to: [age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p]
```

`encrypt_to` takes age or SSH public keys. The backup server only ever has the public key, so it can't read the copies itself. Create the key on another machine with `age-keygen -o key.txt` and keep it safe in two places: without it, the copies can't be restored. To protect the key with a password: `age-keygen | age -p > key.txt.age`.

If you'd rather use a password, set `encrypt_password: ${OFFSITE_PASSWORD}` instead (this uses `gpg`). It's simpler, but the password then lives on the backup server.

To restore:

```
age -d -i key.txt archive.tar.gz.age | tar --acls --xattrs -xzf -
gpg -d archive.tar.gz.gpg | tar --acls --xattrs -xzf -
```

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
usbackup healthcheck --max-backup-age 26 --max-replication-age 720
```

`stats` shows the last result and the versions of every source (`--json` for scripts, `--size` for the size of the latest versions). `healthcheck` prints `OK` and exits with 0 when the service is running and every scheduled source had a good backup in the last 26 hours. Otherwise it prints one line per problem and exits with 1, so it's easy to call from a monitoring check or a cron job.

Exit codes: `0` success, `1` a job or a source failed, `2` bad arguments or config.

## Restoring

You don't need UsBackup to restore anything. Go to the version you want, usually `<storage>/<source>/latest/`, and use the normal tools:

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

Restore as root, so owners and permissions come back right. On SELinux hosts, run `restorecon -R` on what you restored, since labels aren't backed up.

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
