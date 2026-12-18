#!/bin/bash
# The lab suite: real backups, replications, restores and verifies as root, run inside the container started by run.sh
set -u
export PYTHONDONTWRITEBYTECODE=1 DEBIAN_FRONTEND=noninteractive

LAB=/lab
LOGS=$LAB/logs
S=$LAB/storage
PY=/opt/venv/bin/python
U="$PY /src/run.py --config $LAB/config.yml"
passed=0
failed=0

pass() { passed=$((passed + 1)); echo "PASS $1"; }
fail() { failed=$((failed + 1)); echo "FAIL $1"; }
# ok NAME EXPECTED ACTUAL
ok() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1: expected [$2], got [$3]"; fi; }
# has NAME TEXT FILE, showing the end of the file when the text is missing
has() { if grep -q -- "$2" "$3"; then pass "$1"; else fail "$1: no '$2' in $(basename "$3")"; grep -v '^  File\|^    ' "$3" | tail -5 | cut -c1-200 | sed 's/^/    /'; fi; }
hasnt() { if grep -q -- "$2" "$3"; then fail "$1: '$2' in $(basename "$3")"; grep -- "$2" "$3" | head -3 | cut -c1-200 | sed 's/^/    /'; else pass "$1"; fi; }
log() { echo "$LOGS/$1.log"; }
latest() { readlink -f "$S/$1/latest"; }
versions() { ls -d "$S/$1"/2* | wc -l; }
sha() { sha256sum < "$1" | cut -d' ' -f1; }
running() { pgrep -f "$1" > /dev/null && echo yes || echo no; }
wait_for() { for _ in $(seq 100); do pgrep -f "$1" > /dev/null && return; sleep 0.1; done; }
yes_no() { [ -e "$1" ] && echo yes || echo no; }

echo "== setup"
apt-get update -qq > /dev/null && apt-get install -y -qq python3 python3-venv rsync openssh-server openssh-client restic fuse3 libcap2-bin procps > /dev/null 2>&1 || { echo "apt-get failed"; exit 2; }
python3 -m venv /opt/venv && /opt/venv/bin/pip install -q -r /src/requirements.txt > /dev/null 2>&1 || { echo "pip install failed"; exit 2; }
echo "$(python3 --version), $(restic version | cut -d' ' -f1-2), $(rsync --version | head -1 | awk '{print $1, $3}')"

mkdir -p $S $LAB/remote $LAB/dedup $LAB/fake $LOGS /srv/web/sub /srv/etc/sub /srv/db /mnt/lab
cp /src/tests/lab/config.yml $LAB/config.yml
cp /src/tests/lab/bin/* /usr/local/bin/
echo "100 101" > $LAB/fake/vms

# names that need escaping or aren't UTF-8, hard links and a symlink
echo a > /srv/web/a.txt; echo b > /srv/web/sub/b.txt; echo same > /srv/web/hl1; ln /srv/web/hl1 /srv/web/hl2; ln -s a.txt /srv/web/link
# in a folder the config lists twice, on its own and inside another one
echo linked > /srv/web/sub/hl3; ln /srv/web/sub/hl3 /srv/web/sub/hl4
echo bs > '/srv/web/back\slash'; echo nl > "/srv/web/$(printf 'new\nline')"; echo latin > "/srv/web/$(printf 'caf\xe9.txt')"; echo sp > '/srv/web/with space'; echo te > '/srv/web/trailing '
head -c 300M /dev/urandom > /srv/web/big.bin
echo "-- dump 1" > /srv/db/dump.sql
echo "hosts" > /srv/etc/hosts.conf; echo "net" > /srv/etc/sub/net.conf

ssh-keygen -A > /dev/null; mkdir -p /run/sshd /root/.ssh; ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/id_ed25519; cat /root/.ssh/id_ed25519.pub > /root/.ssh/authorized_keys
/usr/sbin/sshd -o ListenAddress=127.0.0.2 -o PermitRootLogin=prohibit-password -o MaxStartups=50 -o MaxSessions=50; sleep 1; ssh-keyscan -q 127.0.0.2 > /root/.ssh/known_hosts 2> /dev/null

echo "== config"
$U configtest > $(log ct1) 2>&1; ok "configtest" 0 $?
cp $LAB/config.yml $LAB/bad.yml; echo '  - {name: bad, type: verify, dest: local}' >> $LAB/bad.yml
$PY /src/run.py --config $LAB/bad.yml configtest > $(log ct2) 2>&1; ok "verify job without schedule rejected" 2 $?
has "says why" 'need a "schedule"' $(log ct2)

echo "== backup"
$U run --job nightly > $(log b1) 2>&1; ok "first backup" 0 $?
W1=$(latest web); H1=$(latest vmhost)
ok "files copied" a "$(cat $W1/files/srv/web/a.txt)"
ok "hard links kept" "$(stat -c %i $W1/files/srv/web/hl1)" "$(stat -c %i $W1/files/srv/web/hl2)"
ok "symlink kept" a.txt "$(readlink $W1/files/srv/web/link)"
ok "command output stored" "-- dump 1" "$(cat $W1/command/dump.sql)"
ok "checksums written" yes "$(yes_no $W1/checksums.sha256)"
(cd $W1 && sha256sum -c --quiet checksums.sha256) > $(log sums) 2>&1; ok "checksums in the format of sha256sum" 0 $?
sleep 1; echo a2 > /srv/web/a.txt; echo linked2 > /srv/web/sub/hl3; echo "-- dump 2" > /srv/db/dump.sql
$U run --job nightly > $(log b2) 2>&1; ok "second backup" 0 $?
W2=$(latest web); H2=$(latest vmhost)
ok "unchanged file hard-linked to the previous version" "$(stat -c %i $W1/files/srv/web/big.bin)" "$(stat -c %i $W2/files/srv/web/big.bin)"
ok "changed file copied" a2 "$(cat $W2/files/srv/web/a.txt)"
has "only new files hashed" "web - INFO - Wrote the checksums of 13 files, 3 of them read" $(log b2)
(cd $W2 && sha256sum -c --quiet checksums.sha256) > $(log sums2) 2>&1; ok "kept checksums match the files" 0 $?
ok "every file has a checksum" "$(find $W2 -type f ! -name checksums.sha256 -printf 'x\n' | wc -l)" "$(wc -l < $W2/checksums.sha256)"

echo "== versions, ls and restore"
$U versions --source web > $(log ver) 2>&1; ok "versions" 0 $?
has "older version listed" "$(basename $W1)" $(log ver)
$U ls --source vmhost > $(log ls1) 2>&1; ok "ls handlers" 0 $?
has "files handler" "files/" $(log ls1); has "VM handler" "proxmox_vms/" $(log ls1)
hasnt "checksums file isn't a handler" "checksums" $(log ls1)
$U ls --source vmhost --handler proxmox_vms > $(log ls2) 2>&1; ok "ls VM dumps" 0 $?
has "VM dump with its size" "vzdump-qemu-100.vma  *[0-9.]* MiB" $(log ls2)
$U restore --source web --handler files --target $LAB/r1 > $(log r1) 2>&1; ok "restore a version" 0 $?
diff -r --no-dereference /srv/web $LAB/r1/srv/web > $(log r1diff) 2>&1; ok "restored files identical, odd names included" 0 $?
ok "restored hard links" "$(stat -c %i $LAB/r1/srv/web/hl1)" "$(stat -c %i $LAB/r1/srv/web/hl2)"
$U restore --source web --version $(basename $W1) --handler files --path srv/web/a.txt --target - > $LAB/a1 2> $(log r2); ok "file of an older version to stdout" a "$(cat $LAB/a1)"
$U restore --source vmhost --handler proxmox_vms --path 100 --target - > $LAB/vm100 2> $(log r3); ok "deduplicated VM dump to stdout" 0 $?
ok "VM dump restored byte for byte" "$(sha $LAB/fake/emitted/100.vma)" "$(sha $LAB/vm100)"
$U restore --source vmhost --handler proxmox_vms --path 999 --target $LAB/r4 > $(log r4) 2>&1; ok "unknown VM refused" 1 $?
has "lists the VMs" "it has: 100, 101" $(log r4)

echo "== mount"
$U mount --source web --handler files --mountpoint /mnt/lab > $(log m1) 2>&1 & mp=$!
for _ in $(seq 30); do [ -e /mnt/lab/srv/web/a.txt ] && break; sleep 1; done
ok "plain version mounted" a2 "$(cat /mnt/lab/srv/web/a.txt 2>&1)"
kill -INT $mp; wait $mp; ok "unmounted when stopped" "" "$(ls -A /mnt/lab)"

echo "== replication"
$U run --job to_remote > $(log rep1) 2>&1; ok "replicate over ssh" 0 $?
R=$(ls -d $LAB/remote/web/2* | tail -1)
ok "replica named after its version" "$(basename $W2)" "$(basename $R)"
ok "checksums copied along" yes "$(yes_no $R/checksums.sha256)"
ok "replica identical" a2 "$(cat $R/files/srv/web/a.txt)"
$U run --job to_remote > $(log rep2) 2>&1; ok "replicate again" 0 $?
has "same version not copied twice" "is already replicated" $(log rep2)
$U restore --storage remote --source vmhost --handler proxmox_vms --path 101 --target - > $LAB/vm101r 2> $(log rep3); ok "VM dump from the ssh replica" "$(sha $LAB/fake/emitted/101.vma)" "$(sha $LAB/vm101r)"
$U run --job to_dedup > $(log rep4) 2>&1; ok "replicate to deduplicated" 0 $?
$U restore --storage dedup --source web --handler files --path srv/web/a.txt --target - > $LAB/a2 2> $(log rep5); ok "file from the deduplicated replica" a2 "$(cat $LAB/a2)"
$U restore --storage dedup --source vmhost --handler proxmox_vms --path 101 --target - > $LAB/vm101d 2> $(log rep6); ok "VM dump from the deduplicated replica" "$(sha $LAB/fake/emitted/101.vma)" "$(sha $LAB/vm101d)"
$U ls --storage dedup --source web > $(log rep7) 2>&1; ok "ls deduplicated" 0 $?
hasnt "checksums file isn't a handler there either" "checksums" $(log rep7)
$U mount --storage dedup --source web --handler files --mountpoint /mnt/lab > $(log m2) 2>&1 & mp=$!
for _ in $(seq 30); do [ -e /mnt/lab/srv/web/a.txt ] && break; sleep 1; done
ok "deduplicated version mounted" a2 "$(cat /mnt/lab/srv/web/a.txt 2>&1)"
kill -INT $mp; wait $mp; ok "unmounted when stopped" "" "$(ls -A /mnt/lab)"

echo "== verify plain storages"
$U verify --storage local > $(log v1) 2>&1; ok "verify" 0 $?
has "handler snapshots verified" "Verifying the restic repository of the handler snapshots" $(log v1)
cp -a $H1/files/srv/etc/sub/net.conf $LAB/net.keep; printf 'X' | dd of=$H1/files/srv/etc/sub/net.conf bs=1 count=1 conv=notrunc 2> /dev/null
$U verify --storage local --source vmhost > $(log v2) 2>&1; ok "damaged file fails" 1 $?
has "names the file" "$(basename $H1)/files/srv/etc/sub/net.conf\" does not match its checksum" $(log v2)
has "and every version holding it" "$(basename $H2)/files/srv/etc/sub/net.conf\" does not match its checksum" $(log v2)
cat $LAB/net.keep > $H1/files/srv/etc/sub/net.conf
mv $H2/files/srv/etc/hosts.conf $LAB/hosts.keep
$U verify --storage local --source vmhost > $(log v3) 2>&1; ok "missing file fails" 1 $?
has "says missing" "$(basename $H2)/files/srv/etc/hosts.conf\" is missing" $(log v3)
mv $LAB/hosts.keep $H2/files/srv/etc/hosts.conf
mv $H1/checksums.sha256 $LAB/sums.keep
$U verify --storage local --source vmhost > $(log v4) 2>&1; ok "version without checksums only warns" 0 $?
has "warning" "Versions without checksums can't be verified: $(basename $H1)" $(log v4)
mv $LAB/sums.keep $H1/checksums.sha256
P=$(find $S/vmhost/repositories/restic/data -type f | head -1); cp -a $P $LAB/pack.keep; chmod u+w $P; printf 'X' | dd of=$P bs=1 seek=40 count=1 conv=notrunc 2> /dev/null
$U verify --storage local --source vmhost > $(log v5) 2>&1; ok "damaged handler snapshot pack fails" 1 $?
has "restic reports it" "repository contains errors" $(log v5)
cat $LAB/pack.keep > $P

echo "== unreadable files"
# root without the capabilities that let it read any file
NR="capsh --drop=cap_dac_override,cap_dac_read_search --"
chmod 000 $H1/files/srv/etc/hosts.conf
printf 'X' | dd of=$H1/files/srv/etc/sub/net.conf bs=1 count=1 conv=notrunc 2> /dev/null
printf 'X' | dd of=$P bs=1 seek=40 count=1 conv=notrunc 2> /dev/null
$NR -c "$U verify --storage local --source vmhost" > $(log u1) 2>&1; ok "unreadable file fails" 1 $?
has "says it can't be read" "$(basename $H1)/files/srv/etc/hosts.conf\" can't be read" $(log u1)
has "goes on after it" "files/srv/etc/sub/net.conf\" does not match its checksum" $(log u1)
has "handler snapshots still checked" "repository contains errors" $(log u1)
chmod 644 $H1/files/srv/etc/hosts.conf; cat $LAB/net.keep > $H1/files/srv/etc/sub/net.conf; cat $LAB/pack.keep > $P
mode=$(stat -c %a $H1/checksums.sha256); chmod 000 $H1/checksums.sha256
$NR -c "$U verify --storage local --source vmhost" > $(log u2) 2>&1; ok "unreadable checksum list fails" 1 $?
has "says the list can't be read" "checksums.sha256\" can't be read" $(log u2)
chmod $mode $H1/checksums.sha256
$U verify --storage local > $(log u3) 2>&1; ok "all fine again" 0 $?

echo "== verify jobs: parts in turn, also after a failed one"
$PY /src/run.py --config $LAB/config.yml --log-level DEBUG run --job check_local > $(log j1) 2>&1; ok "job run 1" 0 $?
has "download limit on the handler snapshots" "limit-download" $(log j1)
for i in 2 3; do $U run --job check_local > $(log j$i) 2>&1; ok "job run $i" 0 $?; done
has "part 1" "web - INFO - Verify of part 1 of 3" $(log j1); has "part 2" "web - INFO - Verify of part 2 of 3" $(log j2); has "part 3" "web - INFO - Verify of part 3 of 3" $(log j3)
read_files=$(grep -ho "web - INFO - Read [0-9]* files" $(log j1) $(log j2) $(log j3) | awk '{s += $(NF - 1)} END {print s}')
ok "the parts read every file once" "$(find $S/web/2*/ -type f ! -name checksums.sha256 -printf '%i\n' | sort -u | wc -l)" "$read_files"
cp -a $W1/checksums.sha256 $LAB/sums.keep; echo 'garbage' >> $W1/checksums.sha256
$U run --job check_local > $(log j4) 2>&1; ok "job with a damaged checksum list fails" 1 $?
cat $LAB/sums.keep > $W1/checksums.sha256
$U run --job check_local > $(log j5) 2>&1; ok "next job run fine" 0 $?
has "moved on to the next part" "web - INFO - Verify of part 2 of 3" $(log j5)

echo "== verify remote and deduplicated storages"
$U verify --storage remote > $(log vr1) 2>&1; ok "verify over ssh" 0 $?
printf 'X' | dd of=$R/files/srv/web/a.txt bs=1 count=1 conv=notrunc 2> /dev/null
$U verify --storage remote --source web > $(log vr2) 2>&1; ok "damage on the remote found" 1 $?
has "names the file" "files/srv/web/a.txt\" does not match its checksum" $(log vr2)
for i in 1 2; do $U run --job check_dedup > $(log dj$i) 2>&1; ok "deduplicated verify job $i" 0 $?; done
has "subset 1" "Verify of part 1 of 2" $(log dj1); has "subset 2" "Verify of part 2 of 2" $(log dj2)
$U run --job check_web_slowly > $(log dj3) 2>&1 & jp=$!
wait_for "restic.*check.*--read-data"
ok "verify reading" yes "$(running 'restic.*check.*--read-data')"
$U restore --storage dedup --source web --handler files --path srv/web/a.txt --target - > $LAB/a3 2> $(log dj4); ok "restore while it reads the same repository" a2 "$(cat $LAB/a3)"
ok "verify still reading after the restore" yes "$(running 'restic.*check.*--read-data')"
wait $jp; ok "verify job fine" 0 $?
# another process holding the repository, like a prune
RESTIC_PASSWORD=lab-password restic -r $LAB/dedup/web/repositories/restic check --read-data --limit-download 10000 > /dev/null 2>&1 & lp=$!
wait_for "restic -r .*check --read-data --limit-download"
$U restore --storage dedup --source web --handler files --path srv/web/a.txt --target - > $LAB/a4 2> $(log lk); ok "restore to stdout refused while locked" 1 $?
ok "nothing on stdout" "" "$(cat $LAB/a4)"
has "says the repository is busy" "Repository is busy" $(log lk)
kill -INT $lp; wait $lp
for P in $(find $LAB/dedup/vmhost/repositories/restic/data -type f); do chmod u+w $P; printf 'X' | dd of=$P bs=1 seek=40 count=1 conv=notrunc 2> /dev/null; done
$U verify --storage dedup --source vmhost > $(log dv1) 2>&1; ok "damaged deduplicated repository found" 1 $?
has "restic reports it" "repository contains errors" $(log dv1)
$U verify --storage dedup --source web > $(log dv2) 2>&1; ok "other source fine" 0 $?

echo "== stats and healthcheck"
$U stats > $(log st) 2>&1; ok "stats" 0 $?
has "verifications listed" 'Verifications of "local":' $(log st)
$U healthcheck --max-verification-age 1 > $(log hc1) 2>&1; ok "healthcheck fine" 0 $?
cp $LAB/config.yml $LAB/never.yml; echo '  - {name: never, type: verify, dest: remote, schedule: 0 6 * * 0}' >> $LAB/never.yml
$PY /src/run.py --config $LAB/never.yml healthcheck --max-verification-age 1 > $(log hc2) 2>&1; ok "healthcheck reports a verify that never ran" 1 $?
has "says which" 'web: verification of "remote" never ran' $(log hc2)

echo "== failures and stopping"
echo garbage >> $(latest web)/checksums.sha256
sleep 1; $U run --job nightly --limit web > $(log f1) 2>&1; ok "backup after a damaged checksum list" 0 $?
has "only warns" "Failed to write the checksums" $(log f1)
count=$(versions vmhost)
echo exit > $LAB/fake/fail-100
sleep 1; $U run --job nightly --limit vmhost > $(log f2) 2>&1; ok "failing vzdump fails the backup" 1 $?
has "with vzdump's error" "fake failure (exit)" $(log f2)
ok "latest unchanged" "$H2" "$(latest vmhost)"
ok "failed version removed" "$count" "$(versions vmhost)"
echo hang > $LAB/fake/fail-100
sleep 1; $U run --job nightly --limit vmhost > $(log f3) 2>&1 & bp=$!
wait_for "vzdump 100"; sleep 2
kill -INT $bp; wait $bp
ok "no vzdump left" no "$(running 'vzdump 100')"
ok "lock released" no "$(yes_no $S/vmhost/backup.lock)"
ok "stopped version removed" "$count" "$(versions vmhost)"
rm $LAB/fake/fail-100
$U verify --storage local --source web > $(log f4) 2>&1 & vp=$!
wait_for sha256sum
ok "verify reading" yes "$(running sha256sum)"
kill -INT $vp; wait $vp
ok "no sha256sum left" no "$(running sha256sum)"
ok "lock released" no "$(yes_no $S/web/backup.lock)"

echo "== retention"
for i in 1 2; do sleep 1; $U run --job nightly > $(log ret$i) 2>&1; ok "backup $i" 0 $?; done
ok "keeps the last 3" 3 "$(versions web)"
ok "oldest removed" no "$(yes_no $W1)"

echo "== checksums on a full storage"
mkdir -p /srv/many $LAB/small; for i in $(seq -w 1000); do : > /srv/many/f$i; done
mount -t tmpfs -o size=64k,mode=700 tmpfs $LAB/small
cat > $LAB/small.yml << EOF
sources: [{name: many, host: localhost, handlers: [{handler: files, limit: [/srv/many]}]}]
storages: [{name: small, path: $LAB/small}]
jobs: [{name: tiny, dest: small, schedule: manual, notification_policy: never}]
EOF
$PY /src/run.py --config $LAB/small.yml run --job tiny > $(log full) 2>&1; ok "backup succeeds" 0 $?
has "warns about the checksums" "No space left on device" $(log full)
ok "no cut off list left" no "$(yes_no $(readlink -f $LAB/small/many/latest)/checksums.sha256)"
umount $LAB/small

if grep -l "Traceback" $LOGS/*.log > /dev/null; then fail "tracebacks in $(grep -l Traceback $LOGS/*.log | xargs -n1 basename | tr '\n' ' ')"; fi

echo "== $passed passed, $failed failed"
[ "$failed" = 0 ]
