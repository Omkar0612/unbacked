# Working on unbacked

unbacked compares the files Docker uses with the files in a backup. The rule for every decision: **never say that something is backed up unless its files were seen in the backup.** When it cannot tell, the answer is `UNKNOWN` or `MISSING`, and nothing is left out without saying so.

## Commands

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e . pytest && pytest           # needs nothing else
sudo -E python3 tests/on_docker.py          # needs Docker, restic and Borg. Cleans up after itself
```

## Where things are

Everything is in `src/unbacked.py`, in the order it runs:

1. `docker_items` asks Docker which volumes, folders and compose files are in use.
2. `scan` lists their files on disk.
3. `restic`, `borg` and `file_list` each return `Backup` objects: a label, a time and the paths inside.
4. `compare` gives every item a status.
5. `report` and `as_json` print it.

## Adding a backup tool

1. Write a function like `borg()` that returns a list of `Backup`. Use `lines()` for the file list, because it can hold millions of paths. Return absolute paths as they were on the machine.
2. Count only backups made by this machine (`only_this_host`), and take the newest one of each job.
3. Add an option in `main`, a test with a made-up answer in `tests/test_unbacked.py`, a real one in `tests/on_docker.py`, and a line in the README.

## Rules

- One file, standard library only, Python 3.9 or later. People download it and run it with sudo, so it has to stay easy to read.
- It only reads. No command it runs may change Docker, a file or a backup.
- Names of files and volumes are untrusted. They go through `printable()` before they reach the terminal, and are never put in a shell command.
- Messages are for people who run a server at home, so say what to do next.
