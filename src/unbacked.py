"""Shows which Docker data on this machine is missing from its latest backup."""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import socket
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

__version__ = "0.1.0"

# Folders inside a container where a database keeps its live files.
DATABASES = {
    "/var/lib/postgresql": "PostgreSQL",
    "/var/lib/mysql": "MySQL or MariaDB",
    "/data/db": "MongoDB",
    "/var/lib/influxdb": "InfluxDB",
    "/var/lib/influxdb2": "InfluxDB",
    "/var/lib/clickhouse": "ClickHouse",
    "/var/lib/neo4j/data": "Neo4j",
    "/usr/share/elasticsearch/data": "Elasticsearch",
    "/bitnami/postgresql": "PostgreSQL",
    "/bitnami/mariadb": "MariaDB",
    "/bitnami/mysql": "MySQL",
    "/bitnami/mongodb": "MongoDB",
}
# Parts of the system that people mount into containers. They are not anyone's data.
SYSTEM = ("/proc", "/sys", "/dev", "/run", "/var/run", "/tmp", "/lib/modules", "/usr", "/var/lib/docker", "/var/log",
          "/etc/localtime", "/etc/timezone", "/etc/passwd", "/etc/group", "/etc/machine-id", "/etc/ssl", "/etc/hosts",
          "/etc/resolv.conf", "/etc/os-release")


class Stop(Exception):
    """Something the person has to fix before there can be an answer."""


@dataclass
class Item:
    """One folder or file on this machine that Docker uses."""
    path: str
    kind: str  # volume, folder or compose file
    name: str
    containers: list[str] = field(default_factory=list)
    database: str = ""
    files: int = 0
    size: int = 0
    unreadable: int = 0
    missing: list[str] = field(default_factory=list)
    oldest: dt.datetime | None = None  # the backup that holds the part that was saved longest ago
    status: str = ""


@dataclass
class Backup:
    """One snapshot, archive or list, and a way to read the paths in it."""
    label: str
    time: dt.datetime
    paths: Iterable[str]


# --- What Docker uses -------------------------------------------------------------------------------------------


def run(*command: str) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, errors="surrogateescape")
    except FileNotFoundError:
        raise Stop(f"{command[0]} is not installed, or not in the PATH of this user") from None
    if done.returncode:
        raise Stop(f"{' '.join(command[:2])} failed: {(done.stderr or done.stdout).strip()[-600:]}")
    return done.stdout


def is_under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def docker_items(docker: str = "docker") -> list[Item]:
    items: dict[str, Item] = {}

    def add(path: str, kind: str, name: str, container: str = "") -> Item:
        item = items.setdefault(path, Item(path, kind, name))
        if container and container not in item.containers:
            item.containers.append(container)
        return item

    ids = run(docker, "ps", "--all", "--quiet", "--no-trunc").split()
    for container in json.loads(run(docker, "inspect", "--type", "container", *ids)) if ids else []:
        name = container["Name"].lstrip("/")
        for mount in container.get("Mounts") or []:
            source, target = mount.get("Source") or "", mount.get("Destination") or ""
            if mount["Type"] == "volume":
                item = add(source, "volume", mount.get("Name") or source, name)
            elif mount["Type"] == "bind" and source != "/" and not any(is_under(source, s) for s in SYSTEM):
                item = add(source, "folder", source, name)
            else:
                continue
            for folder, database in DATABASES.items():
                if is_under(target, folder) and container["State"].get("Running"):
                    item.database = database
        labels = container["Config"].get("Labels") or {}
        project = labels.get("com.docker.compose.project", "")
        folder = labels.get("com.docker.compose.project.working_dir", "")
        files = [f for f in labels.get("com.docker.compose.project.config_files", "").split(",") if f.startswith("/")]
        if folder and os.path.exists(os.path.join(folder, ".env")):
            files.append(os.path.join(folder, ".env"))
        for file in files:
            add(file, "compose file", f"{project}: {os.path.basename(file)}", name)

    volumes = run(docker, "volume", "ls", "--quiet").split()
    for volume in json.loads(run(docker, "volume", "inspect", *volumes)) if volumes else []:
        # A volume with a random name that no container uses is a leftover, not data someone chose to keep.
        if volume["Mountpoint"] not in items and not re.fullmatch(r"[0-9a-f]{64}", volume["Name"]):
            add(volume["Mountpoint"], "volume", volume["Name"])

    # A folder inside another one that is also listed would be counted twice.
    return [i for i in items.values() if not any(i is not o and is_under(i.path, o.path) for o in items.values())]


def scan(items: list[Item], ignore: Iterable[str] = ()) -> dict[str, tuple[Item, float]]:
    """Finds the files of every item. Returns each file with its item and the time it last changed."""
    found: dict[str, tuple[Item, float]] = {}
    ignore = list(ignore)

    def add(path: str, item: Item) -> None:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return  # deleted while we were looking
        except PermissionError:
            item.unreadable += 1
            return
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            return
        if any(fnmatch.fnmatch(path, pattern) for pattern in ignore):
            return
        item.files += 1
        item.size += info.st_size
        found[path] = (item, info.st_ctime)

    for item in items:
        def cannot_read(_: OSError, item: Item = item) -> None:
            item.unreadable += 1

        try:
            info = os.stat(item.path)
        except FileNotFoundError:
            item.status = "UNKNOWN"
            continue
        except PermissionError:
            item.unreadable += 1
            continue
        if stat.S_ISDIR(info.st_mode):
            for folder, _, names in os.walk(item.path, onerror=cannot_read):
                for name in names:
                    add(os.path.join(folder, name), item)
        elif stat.S_ISREG(info.st_mode):
            add(item.path, item)
    return found


# --- What the backups hold --------------------------------------------------------------------------------------


def lines(*command: str) -> Iterator[str]:
    """The output of a command while it is still running, because these lists can be very long."""
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="surrogateescape") as process:
        assert process.stdout and process.stderr
        yield from process.stdout
        problem = process.stderr.read()
    if process.returncode:
        raise Stop(f"{' '.join(command[:2])} failed: {problem.strip()[-600:]}")


def parse_time(text: str) -> dt.datetime:
    # restic writes nanoseconds, which older versions of Python cannot read. borg leaves the time zone out.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.replace("Z", "+00:00"))
    return dt.datetime.fromisoformat(text).astimezone()


def only_this_host(found: list[dict], host: str, tool: str) -> list[dict]:
    mine = [f for f in found if f.get("hostname") == host]
    if not mine:
        others = ", ".join(sorted({f.get("hostname") or "?" for f in found})) or "none"
        raise Stop(f"{tool} has no backups made by \"{host}\". It has backups made by: {others}. Choose one with --host.")
    return mine


def restic(repository: str, host: str) -> list[Backup]:
    base = ["restic", "--no-lock", *(["--repo", repository] if repository else [])]
    newest: dict[tuple, dict] = {}
    for snapshot in only_this_host(json.loads(run(*base, "snapshots", "--json")) or [], host, "restic"):
        # A machine can have several backup jobs. The newest snapshot of each one counts.
        job = tuple(sorted(snapshot["paths"]))
        if job not in newest or parse_time(snapshot["time"]) > parse_time(newest[job]["time"]):
            newest[job] = snapshot

    def paths(snapshot_id: str) -> Iterator[str]:
        for line in lines(*base, "ls", "--json", snapshot_id):
            node = json.loads(line)
            if node.get("type") in ("file", "symlink"):
                yield node["path"]

    return [Backup(f"restic {s['id'][:8]}", parse_time(s["time"]), paths(s["id"])) for s in newest.values()]


def borg(repository: str, host: str) -> list[Backup]:
    found = json.loads(run("borg", "list", "--json", "--format", "{hostname}", repository))["archives"]
    newest: dict[str, dict] = {}
    for archive in only_this_host(found, host, "borg"):
        job = re.sub(r"[-_.:T\d]+$", "", archive["name"])  # "docker-2026-12-25" and "docker-2026-12-26" are one job
        if job not in newest or parse_time(archive["start"]) > parse_time(newest[job]["start"]):
            newest[job] = archive

    def paths(name: str) -> Iterator[str]:
        for line in lines("borg", "list", "--json-lines", f"{repository}::{name}"):
            node = json.loads(line)
            if node["type"] != "d":
                yield "/" + node["path"].lstrip("/")

    return [Backup(f"borg {a['name']}", parse_time(a["start"]), paths(a["name"])) for a in newest.values()]


def file_list(name: str) -> list[Backup]:
    """A text file with one path on each line, for every other backup tool."""
    if name == "-":
        return [Backup("standard input", dt.datetime.now().astimezone(), (line.rstrip("\n") for line in sys.stdin))]
    try:
        with open(name, errors="surrogateescape") as f:
            content = f.read().splitlines()
        time = dt.datetime.fromtimestamp(os.path.getmtime(name)).astimezone()
    except OSError as e:
        raise Stop(f"cannot read {name}: {e.strerror}") from None
    return [Backup(name, time, content)]


# --- The comparison ---------------------------------------------------------------------------------------------


def compare(items: list[Item], files: dict[str, tuple[Item, float]], backups: list[Backup], maps: list[tuple[str, str]],
            max_age: dt.timedelta, now: dt.datetime) -> None:
    waiting = dict(files)
    backups = sorted(backups, key=lambda b: b.time, reverse=True)
    for backup in backups:  # newest first, so that each file counts for the newest backup that has it
        for path in backup.paths:
            for inside, outside in maps:
                if is_under(path, inside):
                    path = outside.rstrip("/") + path[len(inside.rstrip("/")):]
                    break
            if path in waiting:
                item, _ = waiting.pop(path)
                item.oldest = backup.time
    newest = backups[0].time.timestamp()
    for path, (item, changed) in waiting.items():
        if changed < newest:  # a file that changed after the last backup could not be in it yet
            item.missing.append(path)
    for item in items:
        if item.status:
            continue
        if item.unreadable:
            item.status = "UNKNOWN"
        elif not item.files:
            item.status = "EMPTY"
        elif item.oldest is None:
            item.status = "MISSING" if item.missing else "NEW"
        elif item.missing:
            item.status = "PARTIAL"
        elif now - item.oldest > max_age:
            item.status = "OLD"
        else:
            item.status = "OK"


# --- The report -------------------------------------------------------------------------------------------------

MEANING = {
    "MISSING": "Not in any backup",
    "PARTIAL": "Some files are not in any backup",
    "OLD": "Backed up, but too long ago",
    "UNKNOWN": "Could not be checked",
    "NEW": "Made after the latest backup",
    "OK": "In the latest backup",
}
BAD = ("MISSING", "PARTIAL", "OLD")


def readable_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" or size >= 10 else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"


def count(n: int, what: str) -> str:
    return f"{n:,} {what}{'' if n == 1 else 's'}"


def where_missing(item: Item) -> list[str]:
    """The folders that hold most of the missing files."""
    folders: Counter[str] = Counter()
    for path in item.missing:
        parts = os.path.relpath(path, item.path).split(os.sep)
        folders[parts[0] + "/" if len(parts) > 1 else parts[0]] += 1
    shown = [f"{name} ({count(n, 'file')})" if name.endswith("/") else name for name, n in folders.most_common(3)]
    return shown + ([f"and {len(folders) - 3} more"] if len(folders) > 3 else [])


def printable(text: str) -> str:
    """Names come from files that anyone may have made, so they must not be able to control the terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def report(items: list[Item], backups: list[Backup], now: dt.datetime) -> str:
    out = [f"Checked against {len(backups)} backup{'' if len(backups) == 1 else 's'}: " + ", ".join(
        f"{b.label} from {b.time:%Y-%m-%d %H:%M}" for b in sorted(backups, key=lambda b: b.time, reverse=True)), ""]
    for status, meaning in MEANING.items():
        group = sorted((i for i in items if i.status == status), key=lambda i: -i.size)
        if not group:
            continue
        out.append(f"{status}  {meaning}")
        for item in group:
            users = f"used by {', '.join(item.containers)}" if item.containers else "no container uses it"
            size = f"{count(item.files, 'file')}, {readable_size(item.size)}"
            out.append(f"  {item.name}  ({item.kind}, {size}, {users})")
            if item.kind == "volume" and status != "OK":
                out.append(f"      {item.path}")
            if status == "PARTIAL":
                out.append(f"      {len(item.missing):,} missing: {', '.join(where_missing(item))}")
            if status == "OLD" and item.oldest:
                out.append(f"      last backed up {(now - item.oldest).days} days ago")
            if status == "UNKNOWN":
                out.append("      " + ("no permission to read it, try sudo" if item.unreadable else
                                       "not on this machine. Docker Desktop keeps volumes in a virtual machine"))
            if item.database and status in ("OK", "OLD", "PARTIAL"):
                out.append(f"      {item.database} files, copied while it was running, may not restore. Back up a dump as well.")
        out.append("")
    empty = sum(i.status == "EMPTY" for i in items)
    bad = sum(i.status in BAD for i in items)
    out.append(f"{bad} of {len(items) - empty} need attention." if bad else "Everything that could be checked is in a backup.")
    return printable_lines(out)


def printable_lines(text: list[str]) -> str:
    return "\n".join(printable(line) for line in text)


def as_json(items: list[Item], backups: list[Backup]) -> str:
    return json.dumps({
        "backups": [{"name": b.label, "time": b.time.isoformat()} for b in backups],
        "items": [{
            "status": i.status, "name": i.name, "kind": i.kind, "path": i.path, "containers": i.containers,
            "database": i.database or None, "files": i.files, "bytes": i.size, "missing": len(i.missing),
            "missing_examples": i.missing[:10], "last_backup": i.oldest.isoformat() if i.oldest else None,
        } for i in items],
    }, indent=2)


def parse_age(text: str) -> dt.timedelta:
    match = re.fullmatch(r"(\d+)([hd])", text)
    if not match:
        raise argparse.ArgumentTypeError('write it like "36h" or "7d"')
    return dt.timedelta(hours=int(match[1]) * (24 if match[2] == "d" else 1))


def parse_map(text: str) -> tuple[str, str]:
    inside, equals, outside = text.partition("=")
    if not (equals and inside.startswith("/") and outside.startswith("/")):
        raise argparse.ArgumentTypeError('write it like "/path/in/backup=/path/on/this/machine"')
    return inside, outside


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unbacked", description=__doc__, epilog="Exit code: 0 everything is backed up, "
                                     "1 something is missing, partial or old, 2 something could not be checked.")
    source = parser.add_argument_group("backups to look in (give at least one, each can be repeated)")
    source.add_argument("--restic", action="append", nargs="?", const="", default=[], metavar="REPO",
                        help="a restic repository. Without REPO, the one in RESTIC_REPOSITORY")
    source.add_argument("--borg", action="append", default=[], metavar="REPO", help="a Borg 1.x repository")
    source.add_argument("--files", action="append", default=[], metavar="LIST",
                        help='a text file with one backed up path on each line, or "-" for standard input')
    parser.add_argument("--host", default=socket.gethostname(), help="the machine name in the backups (default: %(default)s)")
    parser.add_argument("--map", action="append", default=[], type=parse_map, metavar="BACKUP=HOST",
                        help="when the backup saw a folder under another path, for example /data=/var/lib/docker/volumes")
    parser.add_argument("--max-age", type=parse_age, default="2d", metavar="AGE", help="call a backup old after this long (default: 2d)")
    parser.add_argument("--ignore", action="append", default=[], metavar="PATTERN", help="leave out files, for example '*/cache/*'")
    parser.add_argument("--docker", default="docker", metavar="COMMAND", help='use "podman" for Podman')
    parser.add_argument("--json", action="store_true", help="output for another program")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if not (args.restic or args.borg or args.files):
        parser.error("say where your backups are, with --restic, --borg or --files")
    now = dt.datetime.now().astimezone()
    try:
        backups = [b for r in args.restic for b in restic(r, args.host)]
        backups += [b for r in args.borg for b in borg(r, args.host)]
        backups += [b for f in args.files for b in file_list(f)]
        items = docker_items(args.docker)
        compare(items, scan(items, args.ignore), backups, args.map, args.max_age, now)
    except Stop as e:
        print(f"unbacked: {printable(str(e))}", file=sys.stderr)
        return 2
    print(as_json(items, backups) if args.json else report(items, backups, now))
    statuses = {i.status for i in items}
    return 1 if statuses & set(BAD) else 2 if "UNKNOWN" in statuses else 0


if __name__ == "__main__":
    sys.exit(main())
