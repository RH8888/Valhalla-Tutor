# Valhalla Tutor backup and restore

## Set up offsite encryption

Generate a dedicated identity on a trusted recovery workstation with `age` installed.

```bash
umask 077
age-keygen -o valhalla-recovery.agekey
age-keygen -y valhalla-recovery.agekey
```

Set `BACKUP_AGE_RECIPIENT` in the server's `.env` to the public recipient printed by the second command. Use an age version that supports the recipient type on both systems. Rebuild and recreate the application slots with the updated image and configuration before using offsite backups or the restore startup guard. Keep redundant secure copies of the private identity outside production, and retain old identities for backups made before rotation.

Separately escrow the deployment's original `SECRET_KEY`, database configuration and credentials, and any local backup passphrase. The database and upload archive does not contain these deployment secrets. Restoring with a different application key can make encrypted bot tokens, integration credentials, and other application secrets unreadable. Keep backup archives and recovery secrets in separate protected locations.

## Generate and monitor backups

In **Tutor → Backups**, configure the bot and target chat, enable delivery, and choose a schedule or **Backup to Telegram Now**. The connection test checks the bot and chat. Verify delivery by restoring a downloaded test archive. All Telegram paths encrypt the full archive with age before any upload or splitting. A missing recipient, unsupported key, or encryption error records a delivery failure.

Create a passphrase-encrypted local archive with optional age-encrypted Telegram delivery.

```bash
./scripts/backup.sh --encrypt --passphrase-file /secure/path/backup-passphrase
```

Use `--no-telegram` for local-only backups. A shell delivery failure returns a nonzero exit status and preserves the verified local archive. Local retention defaults to at least seven backups and prunes older files after 14 days. Keep the local backup directory private. The optional local `.enc` format uses legacy OpenSSL encryption. Use age to encrypt copies before transferring them elsewhere.

```bash
age -r "$BACKUP_AGE_RECIPIENT" -o backup.tar.gz.age backup.tar.gz
```

Use one schedule for Telegram delivery to avoid redundant copies. A separate local-only cron job can run with `--no-telegram`. Check the **Backups** page for last attempt, result, and next scheduled run. Alert on missed or failed jobs and verify the age of the newest complete offsite archive. An old success status alone does not establish that the schedule is current.

## Verify and restore

Download every Telegram part for one archive into a private directory. Compare the part count and the reassembled SHA-256 printed on verification with the trusted caption. The restore tool accepts the first part, the directory of parts, or a single archive.

```bash
./scripts/restore.sh --dry-run --identity-file /secure/path/valhalla-recovery.agekey /recovery/backup.tar.gz.age.part001
./scripts/restore.sh --identity-file /secure/path/valhalla-recovery.agekey /recovery/backup.tar.gz.age.part001
```

Run these commands from the correct Compose project with Bash, Python 3.11 or newer, coreutils, flock, Docker Compose, and host age installed. Use a known backup from a trusted source. The validation checks multipart ordering, decryption, archive integrity, a complete checksum manifest, PostgreSQL dump readability, and the uploads tree. Dry runs require access to a compatible host or container `pg_restore` binary. Legacy plaintext local bundles and `.enc` bundles remain supported. For `.enc`, supply `--passphrase-file` or the original `BACKUP_ENCRYPTION_KEY`.

Before actual recovery, arrange a maintenance window, confirm the resolved database and volumes, and take a separate recovery copy of the current data. Pause deployments, other scripts that write to the target, and any writers outside this Compose project, especially against external PostgreSQL. Use a dedicated application database and a compatible server version and application image. The restore tool stops running blue, green, and legacy web services, including their background workers. It leaves them stopped if the database or upload step fails, preserving sanitized PostgreSQL error output for diagnosis.

PostgreSQL restoration uses [scripts/restore_db.py](scripts/restore_db.py) to restore into a fresh empty staging database in one transaction, verify expected tables, and swap database names atomically only after restoration succeeds—allowing clean cross-version recovery (including when newer migrations added tables or foreign keys) without touching live data on failure. When database privileges prohibit creating or renaming databases, it falls back to a single-transaction schema reset (`psql --single-transaction -v ON_ERROR_STOP=1`) so failures roll back cleanly. Successful database restoration clears both `.restore-in-progress` and any leftover `.deploy-migration-in-progress` marker from an interrupted deployment.

If services were running beforehand, recovery restarts only those services and verifies `/health/ready` (checking lifecycle state, schema compatibility, storage, and UI). If all web slots were already stopped (for example after a failed migration), recovery completes data restoration with all slots still stopped and instructs you to start a compatible slot using `./scripts/manage.sh start` or `./scripts/manage.sh rollback` so `/health/ready` can verify schema compatibility.

During backups, `scripts/backup.sh` retries transient upload mutations (up to three `tar` attempts), verifies every upload path referenced in the PostgreSQL dump exists inside `uploads.tar.gz` (recapturing once on concurrent writes before failing), and supports empty upload volumes (`upload_file_count=0`). File replacement remains separate from database recovery, so choose a quiet window for large file operations.

## Interrupted restores and recovery drills

If restoration fails after quiescing writers, keep the application stopped. The shared runtime volume contains a restore marker that blocks normal startup. Fix the issue and repeat the same command with `--resume`, using the same backup, database target, and restore scope. This reruns both requested restore phases. Keep the source backup and recovery keys available until verification passes. If the backup or target must change, keep all writers stopped and resolve the marker deliberately after confirming the recovery destination and retaining the pre-restore copy. Marker removal alone cannot repair a partial restore.

Test recovery regularly on an isolated Compose project and disposable database with Telegram delivery disabled. Check login, representative student records and files, and recovery of application-encrypted settings. Record the measured recovery time and oldest data recovered. A dry run validates the archive, while a full drill verifies the deployed dependencies, secrets, and restored application.
