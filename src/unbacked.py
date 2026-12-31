"""Shows which Docker data on this machine is missing from its latest backup."""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import fnmatch
import functools
import json
import os
import posixpath
import re
import socket
import stat
import struct
import subprocess
import sys
import tarfile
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
# Parts of the system that people mount into containers. They are not anyone's data. The report says which were skipped.
SYSTEM = ("/proc", "/sys", "/dev", "/run", "/var/run", "/lib/modules", "/var/lib/docker", "/usr/share/zoneinfo", "/usr/bin/docker",
          "/etc/localtime", "/etc/timezone", "/etc/passwd", "/etc/group", "/etc/machine-id", "/etc/ssl/certs", "/etc/hosts",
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
    recent: list[str] = field(default_factory=list)  # not in the backup, but made after it
    created: float | None = None
    newest: dt.datetime | None = None  # the latest backup that holds any of it
    remote: bool = False  # a volume that is only there while a container mounts it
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


def docker_items(docker: str = "docker", skipped: set[str] | None = None, mounts: list[tuple[str, str]] | None = None, archives: set[str] | None = None) -> list[Item]:
    """Lists what Docker uses. Folders of the system itself go into `skipped`."""
    items: dict[str, Item] = {}
    found_mounts: list[tuple[bool, str, str]] = []  # from a backup container, where it was mounted, and the host path
    backup_container = False
    archive_sources: set[str] = set()  # where a backup container writes its archives

    def add(path: str, kind: str, name: str, container: str = "") -> Item:
        # Backup tools save a link as a link, so what counts is the place it points to.
        path = os.path.realpath(path) if path else ""
        item = items.setdefault(path or name, Item(path, kind, name))
        if container and container not in item.containers:
            item.containers.append(container)
        return item

    ids = run(docker, "ps", "--all", "--quiet", "--no-trunc").split()
    for container in json.loads(run(docker, "inspect", "--type", "container", *ids)) if ids else []:
        name = container["Name"].lstrip("/")
        is_backup = "docker-volume-backup" in (container["Config"].get("Image") or "")
        backup_container = backup_container or is_backup
        looks_backup = is_backup or any(is_under(posixpath.normpath(m.get("Destination") or ""), "/backup") for m in container.get("Mounts") or [])
        for mount in container.get("Mounts") or []:
            source, target = mount.get("Source") or "", mount.get("Destination") or ""
            target = posixpath.normpath(target) if target else ""
            # Where a backup container saw each volume is how a tar archive names it. The archive folder
            # itself and system mounts such as the Docker socket are not data being backed up.
            if (mounts is not None and source and target not in ("", "/") and not (is_backup and is_under(target, "/archive"))
                    and (mount["Type"] == "volume" or is_under(target, "/backup") or not any(is_under(source, s) for s in SYSTEM))):
                found_mounts.append((is_backup, target, os.path.realpath(source)))
            if is_backup and source and is_under(target, "/archive"):
                archive_sources.add(os.path.realpath(source))
                continue  # the folder the backups are written to is not data needing a backup
            if mount["Type"] == "volume":
                item = add(source, "volume", mount.get("Name") or source, name)
            elif mount["Type"] != "bind":
                continue
            elif source == "/" or any(is_under(source, s) for s in SYSTEM):
                if skipped is not None:
                    skipped.add(source)
                continue
            else:
                item = add(source, "folder", source, name)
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
        path = os.path.realpath(volume["Mountpoint"]) if volume.get("Mountpoint") else ""
        if path in archive_sources:
            continue
        # A volume with a random name that no container uses is a leftover, not data someone chose to keep.
        if (path or volume["Name"]) not in items and re.fullmatch(r"[0-9a-f]{64}", volume["Name"]):
            continue
        item = add(path, "volume", volume["Name"])
        item.remote = bool((volume.get("Options") or {}).get("device"))

    if not items:
        raise Stop(f"{docker} has no containers with data and no volumes. If you run it without root, run unbacked without sudo. "
                   "For Podman, add --docker podman")
    if mounts is not None:
        # With no backup container to go by, a mount under /backup is the best sign of one.
        mounts.extend(dict.fromkeys((target, source) for is_backup, target, source in found_mounts if is_backup or not backup_container and is_under(target, "/backup")))
    # A folder inside another one that is also listed would be counted twice.
    if archives is not None:
        archives.update(s for s in archive_sources if not any(is_under(p, s) for p in items))
    return [i for i in items.values() if not any(i is not o and o.path and is_under(i.path, o.path) for o in items.values())]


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
            # Many programs save a file by replacing it, so for a single file the age of its folder is what counts.
            item.created = birth_times([item.path if stat.S_ISDIR(info.st_mode) else os.path.dirname(item.path)])[0]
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
        if item.remote and not item.files:
            item.status = "UNKNOWN"
    return found


def birth_times(paths: list[str]) -> list[float | None]:
    """When each file was made. None if this system or disk does not keep it."""
    if sys.platform == "darwin":
        return [os.lstat(p).st_birthtime if os.path.lexists(p) else None for p in paths]
    try:
        # Python has no way to ask Linux for this yet, but the C library does. See "man 2 statx".
        statx = ctypes.CDLL(None, use_errno=True).statx
    except AttributeError:
        return [None] * len(paths)
    here, no_follow, birth_time = -100, 0x100, 0x800
    times: list[float | None] = []
    for path in paths:
        answer = ctypes.create_string_buffer(256)
        failed = statx(here, os.fsencode(path), no_follow, birth_time, answer)
        mask, seconds, nanoseconds = (struct.unpack_from(kind, answer, at)[0] for kind, at in (("I", 0), ("q", 80), ("I", 88)))
        times.append(None if failed or not mask & birth_time else seconds + nanoseconds / 1e9)
    return times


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
    # Borg 2 takes the repository with -r, lists archives with repo-list and calls the start time "time".
    two = bool(re.search(r"^borg 2\.", run("borg", "--version"), re.M))
    if two:
        found = json.loads(run("borg", "-r", repository, "repo-list", "--json", "--format", "{hostname}"))["archives"]
    else:
        found = json.loads(run("borg", "list", "--json", "--format", "{hostname}", repository))["archives"]
    found = [{**a, "start": a.get("start") or a.get("time", "")} for a in found]
    newest: dict[str, dict] = {}
    for archive in only_this_host(found, host, "borg"):
        job = re.sub(r"[-_.:T\d]+$", "", archive["name"])  # "docker-2026-12-25" and "docker-2026-12-26" are one job
        if job not in newest or parse_time(archive["start"]) > parse_time(newest[job]["start"]):
            newest[job] = archive

    def paths(archive: dict) -> Iterator[str]:
        # Borg 2 archives can share a name, so ask for the archive by its id.
        if two and archive.get("id"):
            command = (
                "borg", "-r", repository, "list", "--json-lines",
                f"aid:{archive['id']}",
            )
        else:
            command = (
                "borg", "list", "--json-lines",
                f"{repository}::{archive['name']}",
            )
        for line in lines(*command):
            node = json.loads(line)
            if node["type"] != "d":
                yield "/" + node["path"].lstrip("/")

    return [Backup(f"borg {a['name']}", parse_time(a["start"]), paths(a)) for a in newest.values()]


def tar(name: str, mounts: list[tuple[str, str]]) -> list[Backup]:
    """A tar archive, such as offen/docker-volume-backup makes. It is only listed, never extracted.

    Inside the archive a volume is named by where the backup container mounted it, such as
    /backup/app, so mounts say which folder on this machine each of those paths was.
    """
    try:
        when = dt.datetime.fromtimestamp(os.path.getmtime(name)).astimezone()
    except OSError as e:
        raise Stop(f"cannot read {name}: {e.strerror}") from None
    def paths() -> Iterator[str]:
        # Read mounts here, not above: main asks Docker where things were mounted after this returns.
        by_target: dict[str, set[str]] = {}
        for target, source in mounts:
            by_target.setdefault(target, set()).add(source)
        targets = sorted(by_target, key=len, reverse=True)  # a mount inside another mount wins
        try:
            with tarfile.open(name, "r|*") as archive:
                for member in archive:
                    if not (member.isfile() or member.issym() or member.islnk()):
                        continue
                    path = member.name
                    while path.startswith("./"):
                        path = path[2:]
                    if ".." in path.split("/"):
                        continue  # never let an archive name a path outside where it claims to be
                    path = posixpath.normpath("/" + path.lstrip("/"))
                    for target in targets:
                        if is_under(path, target):
                            sources = by_target[target]
                            if len(sources) > 1:
                                raise Stop(f"could not tell which folder {target} in {name} came from: it is mounted from {', '.join(sorted(sources))}. "
                               f"Give the mounts different names in the backup container.")
                            yield next(iter(sources)).rstrip("/") + path[len(target):] or "/"
                            break
                    else:
                        yield path
        except Stop:
            raise
        except (OSError, EOFError, tarfile.TarError) as e:
            raise Stop(f"could not read {name} as a tar archive. Gzip, bzip2 and xz archives can be read; if this one is encrypted, decrypt it first. ({e})") from e

    return [Backup(f"tar {os.path.basename(name.rstrip('/'))}", when, paths())]
def kopia(config: str, host: str) -> list[Backup]:
    # Only listing commands, and no maintenance: looking must not change the repository.
    base = ["kopia", "--no-auto-maintenance", "--no-persist-credentials",
            *(["--config-file", config] if config else [])]
    # An interrupted snapshot is not a backup. As the newest one, it would hide the last complete one.
    found = [{**s, "hostname": (s.get("source") or {}).get("host")}
             for s in json.loads(run(*base, "snapshot", "list", "--all", "--show-identical", "--json")) or []
             if not s.get("incomplete")]
    newest: dict[tuple, dict] = {}
    for snapshot in only_this_host(found, host, "kopia"):
        source = snapshot["source"]
        job = (source.get("userName"), source["path"])  # each folder that is saved on its own
        if job not in newest or parse_time(snapshot["startTime"]) > parse_time(newest[job]["startTime"]):
            newest[job] = snapshot

    def paths(snapshot: dict) -> Iterator[str]:
        root, folder = snapshot["rootEntry"], snapshot["source"]["path"].rstrip("/")
        if root.get("type") != "d":  # a snapshot of one file or link, which the manifest itself names
            yield folder or "/"
            return
        # kopia ls prints each path under the root object, folders with a trailing slash.
        # A folder line never matches a file on this machine, so only real files can count.
        for line in lines(*base, "ls", "--recursive", root["obj"]):
            line = line.rstrip("\n")
            if not line.startswith(root["obj"] + "/"):
                raise Stop("kopia listed a path that this program cannot read")
            if line.endswith("/"):
                continue
            yield folder + "/" + line[len(root["obj"]) + 1:].rstrip("/")

    return [Backup(f"kopia {s['id'][:8]}", parse_time(s["startTime"]), paths(s)) for s in newest.values()]


def file_list(name: str) -> list[Backup]:
    """A text file with one path on each line, for every other backup tool."""
    if name == "-":
        return [Backup("standard input (its age is not known), read", dt.datetime.now().astimezone(), (line.rstrip("\n") for line in sys.stdin))]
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
    # A backup can hold the same folder under a path that goes through a link, such as a moved /var/lib/docker.
    real_folder = functools.lru_cache(maxsize=100_000)(os.path.realpath)
    for backup in backups:  # newest first, so that each file counts for the newest backup that has it
        relative = absolute = 0
        for path in backup.paths:
            if not path.startswith("/"):
                relative += 1
                continue
            absolute += 1
            for inside, outside in maps:
                if is_under(path, inside):
                    path = outside.rstrip("/") + path[len(inside.rstrip("/")):]
                    break
            if path not in waiting:
                folder, name = os.path.split(path)
                path = os.path.join(real_folder(folder), name)
            if path in waiting:
                item, _ = waiting.pop(path)
                item.oldest = backup.time
                item.newest = item.newest or backup.time
        if relative and not absolute:
            raise Stop(f"the paths in {backup.label} have to start with a /, as they do on this machine")
    latest = backups[0].time

    def last_chance(item: Item) -> float:
        """With several backup jobs, a file could only be in the job that saves its folder."""
        return (item.newest or latest).timestamp()

    # A file that changed after the last backup may still have been there before it, for example a database in use.
    # Only a file that was made later has a reason not to be in it. If that is not known, it counts as missing.
    changed_since = [path for path, (item, changed) in waiting.items() if changed >= last_chance(item)]
    recent = {path for path, made in zip(changed_since, birth_times(changed_since))
              if made and made > last_chance(waiting[path][0])}
    for path, (item, _) in waiting.items():
        (item.recent if path in recent else item.missing).append(path)
    for item in items:
        if item.status:
            continue
        if item.unreadable:
            item.status = "UNKNOWN"
        elif not item.files:
            item.status = "EMPTY"
        elif item.oldest is None:
            item.status = "NEW" if not item.missing and item.created and item.created > last_chance(item) else "MISSING"
        elif item.missing:
            item.status = "PARTIAL"
        elif now - item.oldest > max_age:
            item.status = "OLD"
        elif item.recent:
            item.status = "MOSTLY"
        else:
            item.status = "OK"


# --- The report -------------------------------------------------------------------------------------------------

MEANING = {
    "MISSING": "Not in any backup",
    "PARTIAL": "Some files are not in any backup",
    "OLD": "Backed up, but too long ago",
    "UNKNOWN": "Could not be checked",
    "NEW": "Made after the latest backup",
    "MOSTLY": "In the latest backup, except for files made after it",
    "OK": "In the latest backup",
    "EMPTY": "No files at all. Is this really where the app keeps its data?",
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


def report(items: list[Item], backups: list[Backup], now: dt.datetime, skipped: Iterable[str] = (), archives: Iterable[str] = ()) -> str:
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
            if item.kind == "volume" and status not in ("OK", "MOSTLY"):
                out.append(f"      {item.path}")
            if status == "PARTIAL":
                out.append(f"      {len(item.missing):,} missing: {', '.join(where_missing(item))}")
            if item.recent and status != "NEW":
                shown = ", ".join(os.path.relpath(p, item.path) for p in item.recent[:3])
                out.append(f"      not in it: {count(len(item.recent), 'new or replaced file')}: {shown}")
            if status == "OLD" and item.oldest:
                out.append(f"      last backed up {(now - item.oldest).days} days ago")
            if status == "UNKNOWN":
                out.append("      " + ("no permission to read it, try sudo" if item.unreadable else
                                       "it is only there while a container uses it" if item.remote else
                                       "not on this machine. Docker Desktop keeps volumes in a virtual machine"))
            if item.database and status in ("OK", "MOSTLY", "OLD", "PARTIAL"):
                out.append(f"      {item.database} files, copied while it was running, may not restore. Back up a dump as well.")
        out.append("")
    if skipped:
        out += ["Skipped, because they belong to the system: " + ", ".join(sorted(skipped)), ""]
    if archives:
        out += ["Left out, because the backup container writes its archives there: " + ", ".join(sorted(archives)), ""]
    bad = sum(i.status in BAD for i in items)
    unknown = sum(i.status == "UNKNOWN" for i in items)
    summary = [f"{bad} of {len(items)} need attention."] if bad else [] if unknown else ["Nothing is missing."]
    out.append(" ".join(summary + ([f"{unknown} could not be checked."] if unknown else [])))
    return printable_lines(out)


def printable_lines(text: list[str]) -> str:
    return "\n".join(printable(line) for line in text)


def as_json(items: list[Item], backups: list[Backup], skipped: Iterable[str] = (), archives: Iterable[str] = ()) -> str:
    return json.dumps({
        "backups": [{"name": b.label, "time": b.time.isoformat()} for b in backups],
        "skipped": sorted(skipped), "archives": sorted(archives),
        "items": [{
            "status": i.status, "name": i.name, "kind": i.kind, "path": i.path, "containers": i.containers,
            "database": i.database or None, "files": i.files, "bytes": i.size, "missing": len(i.missing),
            "missing_examples": i.missing[:10], "made_after_backup": len(i.recent), "last_backup": i.oldest.isoformat() if i.oldest else None,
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
    parser = argparse.ArgumentParser(prog="unbacked", description=__doc__, epilog="Exit code: 0 nothing is missing, "
                                     "1 something is missing, partial or old, 2 something could not be checked.")
    source = parser.add_argument_group("backups to look in (give at least one, each can be repeated)")
    source.add_argument("--restic", action="append", nargs="?", const="", default=[], metavar="REPO",
                        help="a restic repository. Without REPO, the one in RESTIC_REPOSITORY")
        source.add_argument("--tar", action="append", default=[], metavar="FILE", help="a tar archive, such as one made by offen/docker-volume-backup; can be given more than once")
    source.add_argument("--borg", action="append", default=[], metavar="REPO", help="a Borg 1.x or 2.x repository")
    source.add_argument("--kopia", action="append", nargs="?", const="", default=[], metavar="CONFIG",
                        help="a Kopia config file. Without CONFIG, the connected repository")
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
    if not (args.restic or args.borg or args.tar or args.kopia or args.files):
        parser.error("say where your backups are, with --restic, --borg, --tar, --kopia or --files")
    now = dt.datetime.now().astimezone()
    try:
        mounts: list[tuple[str, str]] = []  # filled in by docker_items below, before any archive is listed
        skipped: set[str] = set()
        archives: set[str] = set()
        items = docker_items(args.docker, skipped, mounts, archives)
        backups = [b for r in args.restic for b in restic(r, args.host)]
        backups += [b for r in args.borg for b in borg(r, args.host)]
        backups += [b for f in args.tar for b in tar(f, mounts)]
        backups += [b for c in args.kopia for b in kopia(c, args.host)]
        backups += [b for f in args.files for b in file_list(f)]
        compare(items, scan(items, args.ignore), backups, args.map, args.max_age, now)
    except Stop as e:
        print(f"unbacked: {printable(str(e))}", file=sys.stderr)
        return 2
    print(as_json(items, backups, skipped, archives) if args.json else report(items, backups, now, skipped, archives))
    statuses = {i.status for i in items}
    return 1 if statuses & set(BAD) else 2 if "UNKNOWN" in statuses else 0


if __name__ == "__main__":
    sys.exit(main())
