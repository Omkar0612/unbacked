# unbacked

Shows which Docker data on your server is missing from your latest backup.

A backup job that runs every night can still leave things out: a volume you added last month, a folder that an exclude rule catches, a compose file nobody thought of. You normally find out when you restore. unbacked compares the files Docker uses with the files that are really in the backup.

```console
$ sudo -E unbacked --restic
Checked against 1 backup: restic 5f1c9e02 from 2026-12-26 03:00

MISSING  Not in any backup
  paperless_media  (volume, 4,182 files, 9.1 GB, used by paperless)
      /var/lib/docker/volumes/paperless_media/_data

PARTIAL  Some files are not in any backup
  /srv/nextcloud  (folder, 61,204 files, 88 GB, used by nextcloud, nextcloud-cron)
      318 missing: config/ (12 files), themes/ (306 files)

OK  In the latest backup
  immich_db  (volume, 1,920 files, 1.4 GB, used by immich-postgres)
      PostgreSQL files, copied while it was running, may not restore. Back up a dump as well.
  shop: compose.yml  (compose file, 1 file, 812 B, used by shop-web)

2 of 4 need attention.
```

A file that was there before the backup, such as a database in use, counts as missing. Files made after it are listed under `MOSTLY`. Some programs replace a file each time they save it, and then it looks new. So if the same file is still listed there after the next backup, your backup leaves it out.

The names above are made up.

## Install

You need Python 3.9 or later. It is one file without dependencies:

```bash
curl -fsSLO https://raw.githubusercontent.com/Omkar0612/unbacked/main/src/unbacked.py
sudo -E python3 unbacked.py --restic
```

Or as a command: `sudo pip install git+https://github.com/Omkar0612/unbacked`, or the same with `pipx`.

It needs `sudo` because Docker's volumes belong to root. It only reads: it changes nothing in Docker, in your files or in the backup.

## Point it at your backup

```bash
sudo -E unbacked --restic                      # RESTIC_REPOSITORY and RESTIC_PASSWORD from the environment
sudo -E unbacked --restic /mnt/backup/restic   # or name the repository
sudo unbacked --tar /mnt/backup/backup.tar.gz  # a tar archive, such as offen/docker-volume-backup makes
sudo -E unbacked --borg /mnt/backup/borg       # Borg 1.x or 2.x
sudo -E unbacked --kopia                       # the connected Kopia repository, KOPIA_PASSWORD from the environment
sudo -E unbacked --kopia ~/.config/kopia/repository.config  # or name its config file
sudo unbacked --files list.txt                 # any other tool: a text file with one path on each line
tar -tPf backup.tar | sudo unbacked --files -  # or from another command
```

With `--tar`, the archive is only listed, never extracted. A volume inside it is named by where the backup container mounted it, such as `/backup/app`, and unbacked works out which volume that was from the backup container's mounts. Encrypted archives cannot be read; decrypt one first. The backup time is the archive file's own date, so a copied archive can look new even when the backup inside it is old. Once the backup container is gone, give `--map` for each volume, because there are no mounts left to learn the mapping from.

You can give several at once. A file counts as backed up if any of them has it.

| Option | When you need it |
|---|---|
| `--host NAME` | The backup was made under another machine name, for example inside a container |
| `--map /source=/var/lib/docker/volumes` | The backup saw your files under another path |
| `--max-age 7d` | You back up less often than every two days |
| `--ignore '*/cache/*'` | You leave files out on purpose |
| `--docker podman` | You use Podman |
| `--json` | You want to send the result to monitoring |

Exit code: `0` nothing is missing, `1` something is missing, partial or old, `2` something could not be checked. So a nightly `unbacked --restic || send-me-a-message` works.

## What it does not tell you

- **Whether the backup restores.** It checks that the files are there, not that they are intact. Use `restic check` or `borg check` or `kopia snapshot verify`, and try a restore now and then.
- **Whether the files are current.** It goes by names and by the time of the backup, not by content.
- **How old a list from a pipe is.** With `--files -` it cannot call a backup old. With a list in a file, it uses the time of that file.
- **Data outside Docker.** It looks at volumes, mounted folders, and compose files with their `.env`. Folders from the system itself, such as `/etc/localtime`, are skipped, and the report names them.
- **Docker Desktop on Mac and Windows.** Volumes live in a virtual machine there, so they show as `UNKNOWN`.

**Status:** every change is tested with real Docker, PostgreSQL, restic, Borg and Kopia. It is new, so reports from real servers are very welcome.

## Contributing

People and AI agents are both welcome. Support for another backup tool is one small function: see [CONTRIBUTING.md](CONTRIBUTING.md).

MIT licensed. Not affiliated with Docker, restic, Borg or Kopia.
