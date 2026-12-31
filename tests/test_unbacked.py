import datetime as dt
import io
import json
import os
import tarfile
import time

import pytest

import unbacked as u

NOW = dt.datetime.now().astimezone()


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A made-up Docker: call it with containers and volumes, and it answers like the docker command."""
    monkeypatch.setattr(u, "SYSTEM", tuple(s for s in u.SYSTEM if s != "/tmp"))

    def make(containers=(), volumes=()):
        def run(*command):
            if command[1] == "ps":
                return "\n".join(str(n) for n in range(len(containers)))
            if command[1] == "inspect":
                return json.dumps(containers)
            if command[1:3] == ("volume", "ls"):
                return "\n".join(volumes)
            return json.dumps([{"Name": v, "Mountpoint": str(tmp_path / v)} for v in volumes])
        monkeypatch.setattr(u, "run", run)
    return make


def container(name, *mounts, labels=None, running=True, image="app"):
    return {"Name": "/" + name, "Config": {"Labels": labels, "Image": image}, "State": {"Running": running}, "Mounts": [
        {"Type": kind, "Source": str(source), "Destination": target, "Name": os.path.basename(str(source))}
        for kind, source, target in mounts]}


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)


def make_tar(path, names):
    with tarfile.open(path, "w:gz") as archive:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    return str(path)


def check(paths, age=dt.timedelta(), maps=(), ignore=(), later=True):
    """Compares with one backup, made just after now unless told otherwise."""
    items = u.docker_items()
    when = NOW - age + (dt.timedelta(minutes=1) if later else dt.timedelta())
    u.compare(items, u.scan(items, ignore), [u.Backup("b", when, paths)], list(maps), dt.timedelta(days=2), NOW)
    return {i.name: i for i in items}


def test_statuses(machine, tmp_path):
    saved = write(tmp_path / "good/a.txt")
    half = write(tmp_path / "half/a.txt")
    write(tmp_path / "half/uploads/b.txt")
    write(tmp_path / "half/uploads/c.txt")
    write(tmp_path / "lost/a.txt")
    (tmp_path / "bare").mkdir()
    names = ["good", "half", "lost", "bare"]
    machine([container("app", *[("volume", tmp_path / n, "/" + n) for n in names])], names)
    result = check([saved, half])
    assert {n: i.status for n, i in result.items()} == {"good": "OK", "half": "PARTIAL", "lost": "MISSING", "bare": "EMPTY"}
    assert u.where_missing(result["half"]) == ["uploads/ (2 files)"]


def test_old_and_new(machine, tmp_path):
    saved = write(tmp_path / "v/a.txt")
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    assert check([saved], age=dt.timedelta(days=3))["v"].status == "OLD"
    assert check([], later=False, age=dt.timedelta(hours=1))["v"].status == "NEW"


def test_a_file_counts_for_the_newest_backup_that_has_it(machine, tmp_path):
    a, b = write(tmp_path / "v/a"), write(tmp_path / "v/b")
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    items = u.docker_items()
    old, new = NOW - dt.timedelta(days=9), NOW + dt.timedelta(minutes=1)
    u.compare(items, u.scan(items), [u.Backup("old", old, [a, b]), u.Backup("new", new, [a])], [], dt.timedelta(days=2), NOW)
    assert (items[0].status, items[0].oldest) == ("OLD", old)


def test_a_file_in_use_that_was_never_saved_is_missing(machine, tmp_path):
    """Found in review: a database changes all the time, so "changed after the backup" must not excuse it."""
    saved = write(tmp_path / "v/a")
    database = write(tmp_path / "v/app.db")
    write(tmp_path / "live/app.db")
    time.sleep(0.05)
    when = dt.datetime.now().astimezone()
    time.sleep(0.05)
    for file in (database, tmp_path / "live/app.db"):
        with open(file, "a") as f:
            f.write("more")
    new = write(tmp_path / "v/new.txt")
    machine([container("app", ("volume", tmp_path / "v", "/v"), ("volume", tmp_path / "live", "/l"))])
    items = u.docker_items()
    u.compare(items, u.scan(items), [u.Backup("b", when, [saved])], [], dt.timedelta(days=2), when)
    result = {i.name: i for i in items}
    assert result["live"].status == "MISSING"
    assert (result["v"].status, result["v"].missing, result["v"].recent) == ("PARTIAL", [database], [new])


def test_a_replaced_file(machine, tmp_path):
    """Found in review: a program that saves by replacing the file makes it look new."""
    saved, old = write(tmp_path / "v/a"), write(tmp_path / "v/state.db")
    env = write(tmp_path / "stack/.env")
    time.sleep(0.05)
    when = dt.datetime.now().astimezone()
    time.sleep(0.05)
    for file in (old, env):
        os.replace(write(tmp_path / "next", "new"), file)
    machine([container("app", ("volume", tmp_path / "v", "/v"), ("bind", env, "/e"))])
    items = u.docker_items()
    u.compare(items, u.scan(items), [u.Backup("b", when, [saved])], [], dt.timedelta(days=2), when)
    assert [(i.status, i.recent) for i in items] == [("MOSTLY", [old]), ("MISSING", [env])]


def test_a_list_needs_full_paths(machine, tmp_path, monkeypatch, capsys):
    write(tmp_path / "v/a")
    monkeypatch.chdir(tmp_path)
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    assert u.main(["--files", write(tmp_path / "list.txt", "v/a\n")]) == 2
    assert "start with a /" in capsys.readouterr().err
    assert u.main(["--files", write(tmp_path / "list.txt", "v/a\n/other\n")]) == 1


def test_birth_times(tmp_path):
    before = time.time() - 1
    made = write(tmp_path / "a")
    found, nothing = u.birth_times([made, str(tmp_path / "none")])
    assert before < found < time.time() + 1 and nothing is None


def test_unknown_age_counts_as_missing(machine, tmp_path, monkeypatch):
    write(tmp_path / "v/a")
    monkeypatch.setattr(u, "birth_times", lambda paths: [None] * len(paths))
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    assert check([], later=False, age=dt.timedelta(hours=1))["v"].status == "MISSING"


def test_links(machine, tmp_path):
    real = write(tmp_path / "real/settings.ini")
    (tmp_path / "link.ini").symlink_to(real)
    (tmp_path / "moved").symlink_to(tmp_path / "real")
    machine([container("app", ("bind", tmp_path / "link.ini", "/settings.ini"))])
    assert list(check([str(tmp_path / "link.ini")]).values())[0].status == "MISSING", "only the link was saved"
    assert list(check([real]).values())[0].status == "OK"
    assert list(check([str(tmp_path / "moved/settings.ini")]).values())[0].status == "OK", "saved through a link"


def test_nothing_found_is_not_good_news(machine, tmp_path, capsys):
    listing = write(tmp_path / "list.txt")
    machine([], [])
    assert u.main(["--files", listing]) == 2
    assert "no containers" in capsys.readouterr().err


def test_a_volume_that_is_not_mounted(machine, tmp_path, monkeypatch):
    (tmp_path / "nas").mkdir()
    machine([], ["nas", "odd"])
    plain = u.run
    details = [{"Name": "nas", "Mountpoint": str(tmp_path / "nas"), "Options": {"type": "nfs", "device": ":/x"}},
               {"Name": "odd", "Mountpoint": ""}]
    monkeypatch.setattr(u, "run", lambda *c: json.dumps(details) if c[1:3] == ("volume", "inspect") else plain(*c))
    assert {n: i.status for n, i in check([]).items()} == {"nas": "UNKNOWN", "odd": "UNKNOWN"}


def test_similar_names_are_not_mixed_up(machine, tmp_path):
    other = write(tmp_path / "data-old/a")
    write(tmp_path / "data/a")
    machine([container("app", ("bind", tmp_path / "data", "/data"))])
    assert check([other])[str(tmp_path / "data")].status == "MISSING"


def test_map(machine, tmp_path):
    write(tmp_path / "v/a")
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    assert check(["/source/v/a"], maps=[("/source", str(tmp_path))])["v"].status == "OK"
    assert check(["/source2/v/a"], maps=[("/source", str(tmp_path))])["v"].status == "MISSING"
    assert u.parse_map("/a=/b") == ("/a", "/b")
    with pytest.raises(Exception, match="write it like"):
        u.parse_map("a=b")


def test_ignore(machine, tmp_path):
    a = write(tmp_path / "v/a")
    write(tmp_path / "v/cache/b")
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    assert check([a])["v"].status == "PARTIAL"
    assert check([a], ignore=["*/cache/*"])["v"].status == "OK"


def test_what_is_listed(machine, tmp_path, monkeypatch):
    compose = write(tmp_path / "stack/compose.yml")
    write(tmp_path / "stack/.env")
    write(tmp_path / "db/x")
    write(tmp_path / "spare/x")
    write(tmp_path / "outer/inner/x")
    labels = {"com.docker.compose.project": "shop", "com.docker.compose.project.working_dir": str(tmp_path / "stack"),
              "com.docker.compose.project.config_files": compose}
    random = "a" * 64
    machine([
        container("db", ("volume", tmp_path / "db", "/var/lib/postgresql/data"), labels=labels),
        container("stopped", ("volume", tmp_path / "db", "/x"), ("bind", "/var/run/docker.sock", "/var/run/docker.sock"),
                  ("bind", "/etc/localtime", "/etc/localtime"), ("bind", "/", "/host"), ("tmpfs", "", "/t"), running=False),
        container("a", ("bind", tmp_path / "outer", "/o"), ("bind", tmp_path / "outer/inner", "/i")),
    ], ["db", "spare", random])
    skipped = set()
    items = {i.name: i for i in u.docker_items(skipped=skipped)}
    assert skipped == {"/var/run/docker.sock", "/etc/localtime", "/"}
    assert set(items) == {"db", "spare", "shop: compose.yml", "shop: .env", str(tmp_path / "outer")}
    assert items["db"].containers == ["db", "stopped"] and items["db"].database == "PostgreSQL"
    assert items["spare"].containers == []


def test_a_folder_that_is_not_here(machine, tmp_path):
    machine([container("app", ("volume", tmp_path / "gone", "/v"))])
    assert check([])["gone"].status == "UNKNOWN"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_no_permission_is_never_reported_as_fine(machine, tmp_path):
    saved = write(tmp_path / "v/a")
    write(tmp_path / "v/closed/b")
    (tmp_path / "v/closed").chmod(0)
    machine([container("app", ("volume", tmp_path / "v", "/v"))])
    try:
        assert check([saved])["v"].status == "UNKNOWN"
    finally:
        (tmp_path / "v/closed").chmod(0o700)


RESTIC = [
    {"id": "aaaaaaaa1", "time": "2026-12-01T10:00:00.123456789+04:00", "hostname": "box", "paths": ["/srv"]},
    {"id": "bbbbbbbb1", "time": "2026-12-02T10:00:00.123456789Z", "hostname": "box", "paths": ["/srv"]},
    {"id": "cccccccc1", "time": "2026-12-01T10:00:00Z", "hostname": "box", "paths": ["/etc"]},
    {"id": "dddddddd1", "time": "2026-12-09T10:00:00Z", "hostname": "laptop", "paths": ["/srv"]},
]


def test_restic(monkeypatch):
    monkeypatch.setattr(u, "run", lambda *c: json.dumps(RESTIC))
    monkeypatch.setattr(u, "lines", lambda *c: iter([
        '{"struct_type":"snapshot"}', '{"path":"/srv","type":"dir"}', '{"path":"/srv/a","type":"file"}', '{"path":"/srv/l","type":"symlink"}']))
    found = u.restic("", "box")
    assert sorted(b.label for b in found) == ["restic bbbbbbbb", "restic cccccccc"]
    assert list(found[0].paths) == ["/srv/a", "/srv/l"]
    with pytest.raises(u.Stop, match="box, laptop.*--host"):
        u.restic("", "other")


def test_borg(monkeypatch):
    archives = [{"name": n, "start": s, "hostname": "box"} for n, s in [
        ("docker-2026-12-01T03:00", "2026-12-01T03:00:00.000000"), ("docker-2026-12-02T03:00", "2026-12-02T03:00:00.000000"),
        ("home-2026-12-01", "2026-12-01T04:00:00.000000")]]
    monkeypatch.setattr(u, "run", lambda *c: json.dumps({"archives": archives}))
    monkeypatch.setattr(u, "lines", lambda *c: iter(['{"type":"d","path":"srv"}', '{"type":"-","path":"srv/a"}']))
    found = u.borg("/repo", "box")
    assert [b.label for b in found] == ["borg docker-2026-12-02T03:00", "borg home-2026-12-01"]
    assert list(found[0].paths) == ["/srv/a"]


def test_borg2(monkeypatch):
    # Borg 2 archives in a series share a name, so the newest is picked by start time and read by id.
    archives = [{"name": "docker", "id": i, "time": s, "hostname": "box"} for i, s in [
        ("aaaa", "2026-12-01T03:00:00.000000"), ("bbbb", "2026-12-02T03:00:00.000000")]]
    commands = []

    def run(*command):
        commands.append(command)
        return "borg 2.0.0b25\n" if "--version" in command else json.dumps({"archives": archives})
    monkeypatch.setattr(u, "run", run)
    monkeypatch.setattr(u, "lines", lambda *c: commands.append(c) or iter([
        '{"type":"d","path":"srv"}',
        '{"type":"-","path":"srv/a"}']))
    found = u.borg("/repo", "box")
    assert [b.label for b in found] == ["borg docker"]
    assert list(found[0].paths) == ["/srv/a"]
    assert commands == [("borg", "--version"),
                        ("borg", "-r", "/repo", "repo-list", "--json", "--format", "{hostname}"),
                        ("borg", "-r", "/repo", "list", "--json-lines", "aid:bbbb")]


def test_kopia(monkeypatch):
    def snapshot(id, when, host, path, root, kind="d"):
        return {"id": id, "startTime": when, "source": {"host": host, "userName": "root", "path": path},
                "rootEntry": {"obj": root, "type": kind}}

    snapshots = [snapshot("aaaaaaaa1", "2026-12-01T10:00:00Z", "box", "/srv", "kold"),
                 snapshot("bbbbbbbb1", "2026-12-02T10:00:00Z", "box", "/srv", "knew"),
                 snapshot("cccccccc1", "2026-12-01T10:00:00Z", "box", "/etc", "ketc"),
                 snapshot("dddddddd1", "2026-12-09T10:00:00Z", "laptop", "/srv", "klaptop"),
                 snapshot("eeeeeeee1", "2026-12-03T10:00:00Z", "box", "/srv/compose.yml", "kfile", "f"),
                 {**snapshot("ffffffff1", "2026-12-05T10:00:00Z", "box", "/srv", "khalf"), "incomplete": "checkpoint"},
                 {**snapshot("gggggggg1", "2026-12-05T10:00:00Z", "new", "/srv", "khalf"), "incomplete": "canceled"}]
    commands = []
    monkeypatch.setattr(u, "run", lambda *c: commands.append(c) or json.dumps(snapshots))
    listed = {"knew": ["knew/a.txt\n", "knew/sub/\n", "knew/sub/b.txt\n"], "ketc": ["ketc/hosts\n"]}
    monkeypatch.setattr(u, "lines", lambda *c: iter(listed[c[-1]]))
    found = u.kopia("/config", "box")
    assert [b.label for b in found] == ["kopia bbbbbbbb", "kopia cccccccc", "kopia eeeeeeee"]
    assert list(found[0].paths) == ["/srv/a.txt", "/srv/sub/b.txt"]
    assert list(found[2].paths) == ["/srv/compose.yml"]
    assert "--no-auto-maintenance" in commands[0] and "--all" in commands[0]
    with pytest.raises(u.Stop, match="box, laptop.*--host"):
        u.kopia("", "new")  # its only snapshot was interrupted


def test_main(machine, tmp_path, capsys):
    saved = write(tmp_path / "v/a")
    write(tmp_path / "bad\x1b[31m/a")
    machine([container("app", ("volume", tmp_path / "v", "/v"), ("bind", tmp_path / "bad\x1b[31m", "/b"))])
    time.sleep(0.05)
    listing = write(tmp_path / "list.txt", saved + "\n")
    assert u.main(["--files", listing]) == 1
    text = capsys.readouterr().out
    assert "MISSING" in text and "1 of 2 need attention." in text and "\x1b" not in text
    assert u.main(["--files", listing, "--ignore", "*bad*", "--json"]) == 0
    assert {i["status"] for i in json.loads(capsys.readouterr().out)["items"]} == {"OK", "EMPTY"}
    assert u.main(["--files", str(tmp_path / "none")]) == 2
    with pytest.raises(SystemExit):
        u.main([])


def test_missing_program():
    with pytest.raises(u.Stop, match="not installed"):
        u.run("no-such-program-here")


def test_tar(machine, tmp_path, capsys):
    # Like offen/docker-volume-backup: volumes mounted under /backup in the backup container,
    # and the archive names them by that path. The archive folder and socket are not data.
    write(tmp_path / "good/a.txt")
    write(tmp_path / "config/settings")
    write(tmp_path / "lost/a.txt")
    machine([
        container("app", ("volume", tmp_path / "good", "/data"), ("volume", tmp_path / "lost", "/lost")),
        container("backup", ("volume", tmp_path / "good", "/backup/app"), ("bind", tmp_path / "config", "/backup/config"),
            ("bind", tmp_path / "archives", "/archive"), ("bind", "/var/run/docker.sock", "/var/run/docker.sock"), image="offen/docker-volume-backup"),
    ], ["good", "lost"])
    archive = make_tar(tmp_path / "backup.tar.gz", ["/backup/app/a.txt", "backup/config/settings", "/backup/app/../lost/a.txt"])
    assert u.main(["--tar", archive]) == 1
    out = capsys.readouterr().out
    assert "tar backup.tar.gz" in out and "lost" in out and "1 of 3 need attention" in out
    assert str(tmp_path / "archives") in out


def test_tar_without_a_backup_container(machine, tmp_path, capsys):
    write(tmp_path / "good/a.txt")
    write(tmp_path / "archives/old.tar.gz")
    machine([container("app", ("volume", tmp_path / "good", "/backup/app"),
            ("bind", tmp_path / "archives", "/archive"))], ["good"])
    archive = make_tar(tmp_path / "backup.tar.gz", ["./backup/app/a.txt"])
    assert u.main(["--tar", archive]) == 1
    out = capsys.readouterr().out
    assert str(tmp_path / "archives") in out and "1 of 2 need attention" in out


def test_tar_paths(tmp_path):
    archive = make_tar(tmp_path / "backup.tar.gz", ["/backup/app/uploads/b.txt", "/srv/data/c.txt"])
    mounts = [("/backup/app", "/host/app"), ("/backup/app/uploads", "/host/uploads")]
    assert list(u.tar(archive, mounts)[0].paths) == ["/host/uploads/b.txt", "/srv/data/c.txt"]
    with pytest.raises(u.Stop, match="could not tell"):
        list(u.tar(archive, [("/backup/app", "/one"), ("/backup/app", "/two")])[0].paths)
    encrypted = write(tmp_path / "backup.tar.gz.gpg", "not a tar")
    with pytest.raises(u.Stop, match="decrypt it first"):
        list(u.tar(encrypted, [])[0].paths)
    with pytest.raises(u.Stop, match="cannot read"):
        u.tar(str(tmp_path / "nope.tar.gz"), [])


def test_sizes_and_ages():
    assert [u.readable_size(n) for n in (0, 999, 1500, 25_000_000, 3.2e12)] == ["0 B", "999 B", "1.5 KB", "25 MB", "3.2 TB"]
    assert u.parse_age("36h") == dt.timedelta(hours=36) and u.parse_age("7d") == dt.timedelta(days=7)
