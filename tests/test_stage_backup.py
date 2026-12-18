"""Regression: config backup in roles/stage must work for files AND directories
and must create its own backup dir (a `copy` with remote_src failed with
'Destination directory .../backup-<ts> does not exist' on a real run)."""
import pathlib
import shutil
import subprocess
import tarfile

import pytest

yaml = pytest.importorskip("yaml")
ROOT = pathlib.Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible not installed")


def test_backup_handles_dirs_files_and_missing(tmp_path):
    base = tmp_path / "opt"
    (base / "vault/conf").mkdir(parents=True)
    (base / "vault/conf/a.cfg").write_text("a")
    (base / "vault/bin").mkdir()
    (base / "vault/bin/docker-compose.yml").write_text("x")
    (base / "vault/.env").write_text("E=1")
    # install.conf and docker-compose.yml deliberately missing

    tasks = yaml.safe_load((ROOT / "roles/stage/tasks/main.yml").read_text())
    wanted = [t for t in tasks if t.get("name") in
              ("Stat config items to back up", "Back up compose/.env/config before staging")]
    assert len(wanted) == 2
    rels = ["install.conf", "conf", "docker-compose.yml", "bin/docker-compose.yml", ".env"]
    play = [{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"install_path": str(base), "_config_backup_ts": "T1",
                 "_backup_items": [{"comp": "vault", "dir": "vault", "rel": r} for r in rels]},
        "tasks": wanted,
    }]
    pb = tmp_path / "pb.yml"
    pb.write_text(yaml.safe_dump(play))
    for _ in range(2):  # second run must be idempotent (creates:)
        r = subprocess.run(["ansible-playbook", str(pb), "-i", "localhost,"],
                           capture_output=True, text=True, cwd=tmp_path)
        assert r.returncode == 0, r.stdout + r.stderr
    tgz = base / "vault/backup-T1/config.tar.gz"
    assert tgz.exists()
    names = set(tarfile.open(tgz).getnames())
    assert {"conf/a.cfg", "bin/docker-compose.yml", ".env"} <= {n.removeprefix("./") for n in names}
