# Production had no nightly backup (2026-12-16)

## What shipped

The deploy now keeps one nightly backup job per stack, creates `backups/` as the deploy user, and the
backup script works on the stack it is installed in.

## Why

Found while taking the pre-release dump: `/opt/timpbills/backups` held no backup at all.

| Cause | Effect |
|---|---|
| Staging and production share one server user; each deploy removed **every** crontab line containing `backup_cron.sh` before adding its own | Every staging deploy deleted production's nightly job |
| `backups/` was created by Docker (compose mounts it), so it is owned by `root` | The job writes its log there first, so it could not start |
| `backup_cron.sh` hard-coded `/opt/timpbills` | The staging line pointed at production's folder and database |

## How

- `.github/workflows/cd.yml` (both deploy jobs): `mkdir -p backups` before compose runs; remove only the
  line with this stack's own path.
- `scripts/backup_cron.sh`: folder taken from the script's location; project name defaults to that
  folder's name.

The workflow runs from `main` (`workflow_run` uses the default branch), so this takes effect only once
released.

## Verification

- `bash -n` and YAML load pass.
- Local simulation with a fake `docker`: two stacks each dump their own database; alternating deploys
  keep both crontab lines.
- On the server, 2026-12-16: the script run by hand wrote a 426K backup; after the release `crontab -l`
  shows both stacks' lines. The first 02:00 run is not yet seen.

## Operate

Once, on the server (existing folders stay root-owned):

```bash
sudo chown victor:victor /opt/timpbills/backups /opt/timpbills-staging/backups
/opt/timpbills/scripts/backup_cron.sh; ls -lh /opt/timpbills/backups
```

After the release and one staging deploy, `crontab -l` must show two `backup_cron.sh` lines.

## Follow-ups

- Backups sit on the same server as the database. Set `ENABLE_CLOUD_BACKUP` or copy them elsewhere.
- Nothing alerts when a night's backup is missing.
- A restore has never been rehearsed.
