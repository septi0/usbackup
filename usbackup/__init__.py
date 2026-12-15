import sys
import argparse
import datetime
from pydantic import ValidationError
from usbackup.manager import UsBackupManager
from usbackup.models.job import MAX_SLICES
from usbackup.exceptions import UsBackupRuntimeError
from usbackup.info import __app_name__, __version__, __description__

def parse_retention_policy(value: str) -> dict[str, int]:
    policy = {}
    
    for item in value.split(','):
        category, separator, number = item.partition('=')
        category = category.strip()
        
        if not separator or not category:
            raise argparse.ArgumentTypeError(f'invalid retention policy item "{item}". Expected <category>=<NR>')
        
        if category in policy:
            raise argparse.ArgumentTypeError(f'duplicate retention policy category "{category}"')
        
        try:
            policy[category] = int(number)
        except ValueError:
            raise argparse.ArgumentTypeError(f'invalid number "{number}" for retention policy category "{category}"')
    
    return policy

def parse_source_retention_policy(value: str) -> tuple[str, dict[str, int]]:
    # split on the last colon since source names may contain colons
    source, separator, policy = value.rpartition(':')
    
    if not separator or not source:
        raise argparse.ArgumentTypeError(f'invalid source retention policy "{value}". Expected <source>:<category>=<NR>,...')
    
    return source, parse_retention_policy(policy)

def parse_slice(value: str) -> tuple[int, int]:
    part, separator, parts = value.partition('/')
    
    if not separator or not part.isdigit() or not parts.isdigit() or not 1 <= int(part) <= int(parts) <= MAX_SLICES:
        raise argparse.ArgumentTypeError(f'invalid slice "{value}". Expected <K>/<M>, with K from 1 to M and M at most {MAX_SLICES}')
    
    return int(part), int(parts)

def main():
    parser = argparse.ArgumentParser(description=__description__)
    
    parser.add_argument('--config', dest='config_file', help='Alternative config file')
    parser.add_argument('--log', dest='log_file', help='Log file where to write logs')
    parser.add_argument('--log-level', dest='log_level', help='Log level', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
    parser.add_argument('--version', action='version', version=f'{__app_name__} {__version__}')

    subparsers = parser.add_subparsers(title="Commands", dest="command")
    
    subparsers.add_parser('daemon', help='Run as daemon and perform actions based on configured jobs')
    job_parser = subparsers.add_parser('run', help='Run a job based on the provided paramaters')
    
    job_parser.add_argument('--job', dest='job', help='Name of a configured job to run, as configured. Can only be combined with --limit and --exclude, to run some of its sources')
    job_parser.add_argument('--type', dest='type', choices=['backup', 'replication'] , help='The type of the job to run. Available types: backup, replication')
    job_parser.add_argument('--dest', dest='dest', help='Destination storage to be used when performing the job - required unless --job is used')
    job_parser.add_argument('--replicate', dest='replicate', help='Source storage to read the data from when performing the replication job - required when the job type is replication, otherwise ignored')
    job_parser.add_argument('--limit', dest='limit', action='append', help='List of sources for the job (if no sources are provided, all sources will be included, except the ones in the exclude list)')
    job_parser.add_argument('--exclude', dest='exclude', action='append', help='List of sources to exclude from the job')
    job_parser.add_argument('--retention-policy', dest='retention_policy', type=parse_retention_policy, help='Retention policy. last=<NR>,hourly=<NR>,daily=<NR>,weekly=<NR>,monthly=<NR>,yearly=<NR>. Example: --retention-policy last=6,hourly=24,daily=7,weekly=4,monthly=12,yearly=1')
    job_parser.add_argument('--source-retention-policy', dest='sources_retention_policy', type=parse_source_retention_policy, action='append', help='Retention policy for a specific source, replacing the job retention policy for that source. Can be used multiple times. <source>:last=<NR>,hourly=<NR>,daily=<NR>,weekly=<NR>,monthly=<NR>,yearly=<NR>. Example: --source-retention-policy host1:daily=30,monthly=12')
    job_parser.add_argument('--notification-policy', dest='notification_policy', type=str, help='Notification policy. Available options: never, always, on-failure.')
    job_parser.add_argument('--bwlimit', dest='bwlimit', type=int, help='Bandwidth limit in KiB/s for replication jobs - optional')
    job_parser.add_argument('--concurrency', dest='concurrency', type=int, help='Concurrency. Number of concurrent hosts to backup')
    
    prune_parser = subparsers.add_parser('prune', help='Apply the retention policies of a configured job, without running it')
    
    prune_parser.add_argument('--job', dest='job', required=True, help='Name of the configured job whose retention policies are applied')
    prune_parser.add_argument('--limit', dest='limit', action='append', help='Sources of the job to prune (if no sources are provided, all sources of the job will be pruned, except the ones in the exclude list)')
    prune_parser.add_argument('--exclude', dest='exclude', action='append', help='Sources of the job to skip')
    prune_parser.add_argument('--dry-run', dest='dry_run', action='store_true', help='Only show which versions would be removed, without removing them')
    
    versions_parser = subparsers.add_parser('versions', help='Show the versions on a storage, read from the storage itself')
    
    versions_parser.add_argument('--storage', dest='storage', help='Name of the storage to read (default: the one storage the source is backed up to, or the only storage of the config)')
    versions_parser.add_argument('--source', dest='source', help='Show the versions of this source (if not provided, a summary of every source on the storage is shown)')
    versions_parser.add_argument('--json', dest='json', action='store_true', help='Output the versions in JSON format')
    
    restore_parser = subparsers.add_parser('restore', help='Restore one handler of a version, or some paths inside it, into an empty local folder')
    
    restore_parser.add_argument('--storage', dest='storage', help='Name of the storage to restore from (default: the one storage the source is backed up to)')
    restore_parser.add_argument('--source', dest='source', required=True, help='Name of the source to restore')
    restore_parser.add_argument('--handler', dest='handler', help='Handler folder to restore, e.g. files (default: the only handler of the version, otherwise they are listed)')
    restore_parser.add_argument('--version', dest='version', default='latest', help='latest (default), a date (YYYY-MM-DD) with a single version, or a version name shown by "usbackup versions"')
    restore_parser.add_argument('--path', dest='paths', action='append', help='Path inside the handler folder to restore instead of all of it, e.g. /etc/nginx for files, a VM ID for proxmox_vms or a dataset for zfs_datasets. Can be used multiple times')
    restore_parser.add_argument('--target', dest='target', required=True, help='Local folder to restore into, empty or not existing yet, or - to write one file to stdout')
    
    mount_parser = subparsers.add_parser('mount', help='Show one handler of a version read-only at an empty folder, until stopped with Ctrl-C')
    
    mount_parser.add_argument('--storage', dest='storage', help='Name of the storage to mount from (default: the one storage the source is backed up to)')
    mount_parser.add_argument('--source', dest='source', required=True, help='Name of the source to mount')
    mount_parser.add_argument('--handler', dest='handler', help='Handler folder to mount, e.g. files (default: the only handler of the version, otherwise they are listed)')
    mount_parser.add_argument('--version', dest='version', default='latest', help='latest (default), a date (YYYY-MM-DD) with a single version, or a version name shown by "usbackup versions"')
    mount_parser.add_argument('--mountpoint', dest='mountpoint', required=True, help='Existing empty local folder to mount at')
    
    ls_parser = subparsers.add_parser('ls', help='List one level of a handler of a version: files with their sizes and folders')
    
    ls_parser.add_argument('--storage', dest='storage', help='Name of the storage to read (default: the one storage the source is backed up to)')
    ls_parser.add_argument('--source', dest='source', required=True, help='Name of the source to list')
    ls_parser.add_argument('--handler', dest='handler', help='Handler folder to list, e.g. files (default: the only handler of the version, otherwise the handlers are listed)')
    ls_parser.add_argument('--version', dest='version', default='latest', help='latest (default), a date (YYYY-MM-DD) with a single version, or a version name shown by "usbackup versions"')
    ls_parser.add_argument('--path', dest='path', help='Path inside the handler folder to list, e.g. /etc for files, a VM ID for proxmox_vms or a dataset for zfs_datasets')
    ls_parser.add_argument('--json', dest='json', action='store_true', help='Output the list in JSON format')
    
    verify_parser = subparsers.add_parser('verify', help='Read back the versions on a storage and check them against their checksums. Exits with 1 if any data is damaged')
    
    verify_parser.add_argument('--storage', dest='storage', help='Name of the storage to verify (default: the one storage the source is backed up to, or the only storage of the config)')
    verify_parser.add_argument('--source', dest='source', help='Verify only this source (if not provided, every source on the storage is verified)')
    verify_parser.add_argument('--slice', dest='slice', type=parse_slice, default=(1, 1), help='Read only part K of M of the data, e.g. 3/12 (default: all of it)')
    
    subparsers.add_parser('configtest', help='Test the configuration file')
    stats_parser = subparsers.add_parser('stats', help='Show some stats')
    healthcheck_parser = subparsers.add_parser('healthcheck', help='Check that the service is running and the last backups succeeded recently, for monitoring. Exits with 1 if a problem is found')
    
    healthcheck_parser.add_argument('--max-backup-age', dest='max_backup_age', type=int, default=26, help='Maximum age in hours of the last successful backup of each source of the scheduled jobs. Default: 26')
    healthcheck_parser.add_argument('--max-replication-age', dest='max_replication_age', type=int, help='Maximum age in hours of the last successful replication of each source of the replication jobs - optional (if not provided, replications are not checked)')
    healthcheck_parser.add_argument('--max-verification-age', dest='max_verification_age', type=int, help='Maximum age in hours of the last successful verification of each source of the verify jobs - optional (if not provided, verifications are not checked)')
    
    stats_parser.add_argument('--json', dest='json', action='store_true', help='Output the stats in JSON format')
    stats_parser.add_argument('--size', dest='size', action='store_true', help='Also show the size of the latest version of each source on local storages. Can take a long time for large backups')
    
    args = parser.parse_args()

    if args.command is None:
      parser.print_help()
      sys.exit()
      
    alt_job = None
      
    if args.command == 'run' and args.job:
        # a configured job runs as configured, it can only be narrowed to some of its sources
        job_options = {'type': '--type', 'dest': '--dest', 'replicate': '--replicate', 'retention_policy': '--retention-policy', 'sources_retention_policy': '--source-retention-policy', 'notification_policy': '--notification-policy', 'bwlimit': '--bwlimit', 'concurrency': '--concurrency'}
        used_options = [option for name, option in job_options.items() if getattr(args, name) is not None]
        
        if used_options:
            job_parser.error(f'argument --job: not allowed with {", ".join(used_options)}')
    elif args.command == 'run':
        if not args.dest:
            job_parser.error('the following arguments are required: --dest (unless --job is used)')
        
        sources_retention_policy = None
        
        if args.sources_retention_policy:
            sources_retention_policy = {}
            
            for source, policy in args.sources_retention_policy:
                if source in sources_retention_policy:
                    job_parser.error(f'argument --source-retention-policy: duplicate source "{source}"')
                
                sources_retention_policy[source] = policy
        
        alt_job = {
            'name': f'manual-{datetime.datetime.now().strftime("%Y%m%d%H%M%S")}',
            'type': args.type,
            'dest': args.dest,
            'replicate': args.replicate,
            'limit': args.limit,
            'exclude': args.exclude,
            'retention_policy': args.retention_policy,
            'sources_retention_policy': sources_retention_policy,
            'notification_policy': args.notification_policy,
            'bwlimit': args.bwlimit,
            'concurrency': args.concurrency,
        }
        
        alt_job = {k : v for k, v in alt_job.items() if v is not None}
    elif args.command in ('stats', 'healthcheck'):
        # change default log level for stats
        if not args.log_level:
            args.log_level = 'WARNING'
    
    try:
        usbackup = UsBackupManager(log_file=args.log_file, log_level=args.log_level, config_file=args.config_file, alt_job=alt_job)
    except ValidationError as e:
        print(f"Configuration file contains {e.error_count()} error(s):")
        
        for error in e.errors(include_url=False):
            loc = '.'.join(str(x) for x in error['loc']) if error['loc'] else 'general'
            print(f"  - {loc}: {error['msg']}")

        print("\nCheck documentation for more information on how to configure UsBackup")
        sys.exit(2)
    except (UsBackupRuntimeError, OSError) as e:
        # startup errors like a missing or unreadable config file are reported without a traceback
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    
    try:
        # reported before any work starts, the read only commands don't need them
        if args.command in ('daemon', 'run', 'prune', 'configtest'):
            usbackup.check_tools()
        
        if args.command == 'daemon':
            # a failed service exits with a non zero code so the service manager can restart it
            if not usbackup.run_forever():
                sys.exit(1)
        elif args.command == 'run':
            # failed or interrupted runs exit with a non zero code so schedulers and monitoring can detect them
            if not usbackup.run_once(args.job, limit=args.limit if args.job else None, exclude=args.exclude if args.job else None):
                sys.exit(1)
        elif args.command == 'prune':
            if not usbackup.prune(args.job, limit=args.limit, exclude=args.exclude, dry_run=args.dry_run):
                sys.exit(1)
        elif args.command == 'configtest':
            print("Configuration file is valid")
        elif args.command == 'restore':
            if not usbackup.restore(args.storage, args.source, args.handler, args.target, version=args.version, paths=args.paths):
                sys.exit(1)
        elif args.command == 'mount':
            if not usbackup.mount(args.storage, args.source, args.handler, args.mountpoint, version=args.version):
                sys.exit(1)
        elif args.command == 'verify':
            if not usbackup.verify(args.storage, args.source, part=args.slice[0], parts=args.slice[1]):
                sys.exit(1)
        elif args.command == 'ls':
            listing = usbackup.ls(args.storage, args.source, args.handler, version=args.version, path=args.path, format='json' if args.json else 'text')
            
            if not isinstance(listing, str):
                sys.exit(1)
            
            # names that aren't valid UTF-8 are printed as their bytes
            sys.stdout.reconfigure(errors='surrogateescape')
            print(listing)
        elif args.command == 'versions':
            versions = usbackup.versions(args.storage, args.source, format='json' if args.json else 'text')
            
            if not isinstance(versions, str):
                sys.exit(1)
            
            print(versions)
        elif args.command == 'stats':
            format = 'json' if args.json else 'text'
            stats = usbackup.stats(format=format, size=args.size)
            
            if not isinstance(stats, str):
                sys.exit(1)
            
            print(stats)
        elif args.command == 'healthcheck':
            # problems are printed one per line, so monitoring can show them as they are
            problems = usbackup.healthcheck(max_backup_age=args.max_backup_age, max_replication_age=args.max_replication_age, max_verification_age=args.max_verification_age)
            
            if problems is False:
                sys.exit(1)
            
            print('\n'.join(problems) if problems else 'OK')
            
            if problems:
                sys.exit(1)
    except UsBackupRuntimeError as e:
        # inexistent jobs or sources given on the command line are reported like startup errors
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)

    sys.exit(0)