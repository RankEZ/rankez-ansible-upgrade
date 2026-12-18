"""Hermetic tests for the verify + cleanup roles (T3).

Proves, without touching any real host (single/two localhost fixture hosts,
become off):

  (i)   cleanup removes the staged directory by default and records
        "removed" in the summary;
  (ii)  cleanup keeps the staged directory with keep_staged=true;
  (iii) verify fails the play when the reported version does not match the
        target, warns when a component reports no version, and prints
        rollback guidance (previous version, backup dirs, VM snapshots)
        instead of rolling anything back automatically.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

UPGRADE_VERSION = "5.10.0"

PROBE_PLAYBOOK = """---
- name: {role} probe
  hosts: all
  gather_facts: no
  vars:
    ansible_become: false
  roles:
    - {role}
"""

SINGLE_HOST_INVENTORY = """[primary_vault]
v1 ansible_connection=local ansible_host=127.0.0.1

[vaults:children]
primary_vault

[all:vars]
ansible_become=no
upgrade_version=5.10.0
component_versions={"vault":"5.10.0","pac":"5.10.0"}
"""

TWO_HOST_INVENTORY = SINGLE_HOST_INVENTORY + """
[pac]
f1 ansible_connection=local ansible_host=127.0.0.1

[frontend:children]
pac
"""


def _run(cmd, env=None):
    e = dict(os.environ)
    e["ANSIBLE_ROLES_PATH"] = str(REPO / "roles")
    if env:
        e.update(env)
    return subprocess.run(
        cmd, capture_output=True, text=True, env=e,
        cwd=str(REPO), timeout=300,
    )


def _write(tmp_path, name, content):
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return p


# -------------------------------------------------------------------- (i)
def test_cleanup_removes_staged_dir_by_default(tmp_path):
    inv = _write(tmp_path, "inv.ini", SINGLE_HOST_INVENTORY)
    pb = _write(tmp_path, "pb.yml", PROBE_PLAYBOOK.format(role="cleanup"))
    staged = tmp_path / "stage" / "rankez_upgrade"
    staged.mkdir(parents=True)
    (staged / "pam-vault-5.10.0.tar.gz").write_bytes(b"\0" * 64)

    r = _run(
        ["ansible-playbook", "-i", str(inv), str(pb),
         "-e", f"remote_tmp_dir={staged}", "-e", "upgrade_version=5.10.0"],
    )
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert not staged.exists(), f"staged dir must be removed by default\n{out}"
    assert "UPGRADE SUMMARY" in out
    assert "staged files: removed" in out
    assert "downtime: n/a" in out  # no shutdown facts in a role-only run


# ------------------------------------------------------------------- (ii)
def test_cleanup_keeps_staged_dir_with_flag(tmp_path):
    inv = _write(tmp_path, "inv.ini", SINGLE_HOST_INVENTORY)
    pb = _write(tmp_path, "pb.yml", PROBE_PLAYBOOK.format(role="cleanup"))
    staged = tmp_path / "stage" / "rankez_upgrade"
    staged.mkdir(parents=True)
    (staged / "pam-vault-5.10.0.tar.gz").write_bytes(b"\0" * 64)

    r = _run(
        ["ansible-playbook", "-i", str(inv), str(pb),
         "-e", f"remote_tmp_dir={staged}", "-e", "upgrade_version=5.10.0",
         "-e", "keep_staged=true"],
    )
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert staged.exists(), "keep_staged=true must keep the staged dir"
    assert "staged files: kept (keep_staged=true)" in out


# ------------------------------------------------------------------ (iii)
def test_verify_fails_with_rollback_guidance(tmp_path):
    inv = _write(tmp_path, "inv.ini", TWO_HOST_INVENTORY)
    pb = _write(tmp_path, "pb.yml", PROBE_PLAYBOOK.format(role="verify"))
    install = tmp_path / "install"
    # vault reports the WRONG version -> FAIL; pac reports nothing -> WARN.
    (install / "vault").mkdir(parents=True)
    (install / "vault" / "VERSION").write_text("5.9.0\n", encoding="utf-8")
    (install / "pac").mkdir(parents=True)

    r = _run(
        ["ansible-playbook", "-i", str(inv), str(pb),
         "-e", f"install_path={install}", "-e", "upgrade_version=5.10.0",
         "-e", "current_version=5.8.0"],
    )
    out = r.stdout + r.stderr

    assert r.returncode != 0, "a version mismatch must fail the verify play"
    assert "POST-UPGRADE VERIFY FAILED" in out
    # Version comparison: mismatch FAILs, missing marker WARNs.
    assert "version vault" in out and "reported 5.9.0, expected 5.10.0" in out
    assert "version pac" in out and "no version reported" in out
    # Rollback guidance (no automatic rollback): previous version, backup
    # dirs, VM snapshots, staged-files note.
    assert "ROLLBACK GUIDANCE" in out
    assert "Previous version: 5.8.0" in out
    assert "backup-" in out
    assert "VM snapshots" in out
    # The play must not delete anything (cleanup runs only after verify OK).
    assert install.exists()