# Encrypted backups and recovery

Backups are made by the app and locked with a **backup password** set in **Admin → Backups**. The password is never stored: it is stretched with scrypt into a key pair and only the public half is kept, so the server (and the nightly job) can lock backups but nothing on it can open them. Each `.hfbackup` file holds every table, including receipt photos, statement PDFs, people and settings, compressed and encrypted (X25519 + ChaCha20-Poly1305). **If the password is lost, the backups can't be opened.** Changing it only affects new backups; older ones still need the password they were made with.

In **Admin → Backups** you can back up now, download any backup to keep off the server, and restore. A restore shows what the backup contains and asks for your sign-in password and an authenticator code. It saves the current data as a backup first, replaces everything in one transaction, and signs everyone out. For safety, restoring only works from the home network, not through `PUBLIC_HOST`.

Backups live in the `app_backups` Docker volume. The installer schedules nightly backups with 30-day retention. To do it by hand, schedule `scripts/daily-backup.sh` from cron (see the comment at the top of the script; the VM clock is UTC, so `30 10 * * *` is 2:30 AM Pacific). It logs to `backups/backup.log`. `scripts/deploy.sh` makes a backup before each update. Manual backups are kept until you delete them.

Keep a copy of `.env` somewhere safe as well. Its `MFA_KEY` encrypts authenticator enrollments and stored service passwords (bank connection, email, AI keys); after restoring onto a new server with a different key, people must re-enroll their authenticator and those passwords must be entered again. Protect Proxmox snapshots and the live VM disk too, since the database is readable by VM administrators.

To recover onto a **fresh deployment**, restore the original `.env`, start the stack, copy the backup into the container and restore it from the command line (it asks for the backup password and shows what it contains before replacing anything):

```bash
docker compose up -d --build --wait
docker compose cp /path/to/household-....hfbackup web:/backups/
docker compose exec -it web flask --app household restore /backups/household-....hfbackup
```

Verify HTTPS, sign-ins and MFA, ledger balances, and statement records before relying on the recovered deployment. Preserve Compose volumes when stopping or rebuilding the stack. Older `.dump.age` backups from before Admin → Backups can still be restored with `pg_restore` and the age key (`scripts/restore-check.sh` tests one).
