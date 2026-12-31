"""Runs against real Docker, restic, Borg, tar and Kopia. Needs root, because Docker's volumes belong to root.

    sudo -E python tests/on_docker.py [image]

It makes its own containers, volumes and backups, and removes them again.
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

image = sys.argv[1] if len(sys.argv) > 1 else "postgres:17-alpine"
root = tempfile.mkdtemp(prefix="unbacked-", dir="/srv")
os.environ.update(RESTIC_REPOSITORY=f"{root}/restic", RESTIC_PASSWORD="test", KOPIA_PASSWORD="test", BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK="yes",
                  BORG_REPO="", XDG_CACHE_HOME=f"{root}/cache")
del os.environ["BORG_REPO"]
tool = [sys.executable, os.path.join(os.path.dirname(__file__), "..", "src", "unbacked.py"), "--json"]


def sh(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def ask(*args):
    done = subprocess.run([*tool, *args], capture_output=True, text=True)
    if not done.stdout:
        sys.exit(f"no answer: {done.stderr}")
    items = {i["name"].replace(root, "ROOT"): i["status"] for i in json.loads(done.stdout)["items"] if "unbacked" in i["path"]}
    print(" ".join(args).replace(root, "ROOT"), done.returncode, items)
    return done.returncode, items


os.makedirs(f"{root}/cache")
names = ["unbacked-db", "unbacked-app", "unbacked-backup"]
volumes = ["unbacked_pg", "unbacked_files", "unbacked_forgotten"]
try:
    os.makedirs(f"{root}/config/uploads")
    for file in ("settings.ini", "uploads/photo.jpg"):
        with open(f"{root}/config/{file}", "w") as f:
            f.write("x")
    sh("docker", "run", "-d", "--name", names[0], "-v", f"{volumes[0]}:/var/lib/postgresql/data", "-e", "POSTGRES_PASSWORD=x", image,
       *(["sleep", "600"] if len(sys.argv) > 1 else []))
    sh("docker", "run", "-d", "--name", names[1], "-v", f"{volumes[1]}:/files", "-v", f"{volumes[2]}:/more", "-v", f"{root}/config:/config",
       "-v", "/var/run/docker.sock:/var/run/docker.sock", "--entrypoint", "sh", image, "-c",
       "echo a > /files/a; echo b > /more/b; sleep 600")
    # A stopped backup container, as offen/docker-volume-backup would be: the saved volumes
    # mounted under /backup, and the archives folder at /archive. The image name is what marks it.
    sh("docker", "tag", image, "offen/docker-volume-backup")
    sh("docker", "create", "--name", names[2], "-v", f"{volumes[0]}:/backup/pg", "-v", f"{volumes[1]}:/backup/files", "-v", f"{root}/config:/backup/config",
        "-v", f"{root}:/archive", "--entrypoint", "sh", "offen/docker-volume-backup", "-c", "sleep 600")
    time.sleep(8)  # lets the database write its first files
    sh("docker", "exec", names[0], "sh", "-c", "echo x > /var/lib/postgresql/data/extra")
    where = {v: json.loads(sh("docker", "volume", "inspect", v))[0]["Mountpoint"] for v in volumes}
    sh("docker", "stop", "-t", "3", *names)
    time.sleep(1.5)

    # The forgotten volume and the uploads folder are left out of the backup.
    saved = [where[volumes[0]], where[volumes[1]], f"{root}/config"]
    sh("restic", "init")
    sh("restic", "backup", *saved, "--exclude", "uploads")
        with tarfile.open(f"{root}/backup.tar.gz", "w:gz") as archive:
        for arcname, path in [("backup/pg", saved[0]), ("backup/files", saved[1]), ("backup/config", saved[2])]:
            archive.add(path, arcname=arcname, filter=lambda info: None if "uploads" in info.name.split("/") else info)
    if sh("borg", "--version").startswith("borg 2."):
        # Borg 2 has no unencrypted mode, and a series reuses one archive name.
        os.environ["BORG_PASSPHRASE"] = "test"
        sh("borg", "-r", f"{root}/borg", "repo-create", "--encryption=authenticated-sha256")
        sh("borg", "-r", f"{root}/borg", "create", "docker", f"{root}/config")
        time.sleep(1.1)
        sh("borg", "-r", f"{root}/borg", "create", "--exclude", "*/uploads", "docker", *saved)
    else:
        sh("borg", "init", "--encryption=none", f"{root}/borg")
        sh("borg", "create", "--exclude", "*/uploads", f"{root}/borg::docker-2026-12-26", *saved)
    kopia = ["kopia", "--config-file", f"{root}/kopia.config"]
    sh(*kopia, "repository", "create", "filesystem", "--path", f"{root}/kopia")
    sh(*kopia, "policy", "set", f"{root}/config", "--add-ignore", "uploads")
    for path in saved:
        sh(*kopia, "snapshot", "create", path)

    expected = {volumes[0]: "OK", volumes[1]: "OK", volumes[2]: "MISSING", "ROOT/config": "PARTIAL"}
    assert ask("--restic") == (1, expected)
    assert ask("--borg", f"{root}/borg") == (1, expected)
    assert ask("--tar", f"{root}/backup.tar.gz") == (1, expected)
    assert ask("--kopia", f"{root}/kopia.config") == (1, expected)
    listing = f"{root}/list.txt"
    with open(listing, "w") as f:
        f.write(sh("find", *saved, "-type", "f", "-not", "-path", "*/uploads/*"))
    assert ask("--files", listing) == (1, expected)

    # A file that the backup leaves out stays missing while the app keeps changing it.
    sh("docker", "start", names[1])
    time.sleep(1.5)
    sh("docker", "exec", names[1], "sh", "-c", "echo more >> /more/b; echo new > /files/new")
    assert ask("--restic") == (1, {**expected, volumes[1]: "MOSTLY"})

    # A second job that covers the rest makes the answer good.
    sh("restic", "backup", where[volumes[2]], f"{root}/config/uploads")
    code, found = ask("--restic")
    assert code == 0 and set(found.values()) <= {"OK", "MOSTLY"} and found[volumes[2]] == "OK", found
    print("all as expected")
finally:
    subprocess.run(["docker", "rm", "-f", *names], capture_output=True)
    subprocess.run(["docker", "volume", "rm", *volumes], capture_output=True)
    shutil.rmtree(root, ignore_errors=True)
