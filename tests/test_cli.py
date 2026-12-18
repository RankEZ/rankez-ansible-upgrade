"""Hermetic tests for the rankez-upgrade CLI phase modes (T3).

Proves, without touching any real host:

  (i)   `--help` documents the new phase modes;
  (ii)  `upgrade --check`     -> check.yml (Plan+Preflight) with -e passthrough;
  (iii) `upgrade --stage-only`-> upgrade.yml --tags check,stage (no confirm,
                                  no downtime phases on the command line);
  (iv)  `upgrade --keep-staged --bundle-dir X` -> -e keep_staged=true and
                                  -e local_bundle_dir=X reach the playbook;
  (v)   `doctor` reports the verification status of bundles in the workspace.

`ansible` / `ansible-playbook` are replaced by logging stubs on PATH, so no
playbook ever executes; the workspace is a tmp dir (RANKEZ_UPGRADE_HOME).
"""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import bundle as bundle_lib  # noqa: E402  (scripts/lib/bundle.py)

UPGRADE_VERSION = "5.10.0"


def _run(cmd, env=None, cwd=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(
        cmd, capture_output=True, text=True, env=e,
        cwd=str(cwd or REPO), timeout=120,
    )


def _workspace(tmp_path):
    """Tmp workspace with an inventory; returns (ws, env-with-stubs)."""
    ws = tmp_path / "ws"
    (ws / "inventory").mkdir(parents=True)
    (ws / "inventory" / "inventory.ini").write_text(
        "[vaults]\nv1 ansible_connection=local\n", encoding="utf-8"
    )
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    log = tmp_path / "ansible_calls.log"
    for name in ("ansible", "ansible-playbook"):
        stub = fakebin / name
        stub.write_text(
            f'#!/bin/sh\necho "{name}: $*" >> "{log}"\nexit 0\n',
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    env = {
        "RANKEZ_UPGRADE_HOME": str(ws),
        "PATH": f"{fakebin}:{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        # Hermetic: the manifest resolver must not touch the network in tests.
        "RANKEZ_MANIFEST_OFFLINE": "1",
    }
    return ws, env, log


def _make_bundle(tmp_path, name="bundle", corrupt=False):
    """Small valid fixture bundle; optionally damage one tarball."""
    root = tmp_path / name
    pkg = root / "packages"
    pkg.mkdir(parents=True)
    comps = {}
    for comp in ("vault", "pac"):
        (pkg / f"pam-{comp}-{UPGRADE_VERSION}.tar.gz").write_bytes(b"\0" * 4096)
        comps[comp] = UPGRADE_VERSION
    bundle_lib.write_bundle(
        str(root),
        release_version=UPGRADE_VERSION,
        target_os="rhel9",
        os_family="rhel",
        arch="x86_64",
        components=comps,
    )
    if corrupt:
        (pkg / f"pam-vault-{UPGRADE_VERSION}.tar.gz").write_bytes(b"damaged!")
    return root


# --------------------------------------------------------------------- (i)
def test_help_documents_phase_modes():
    r = _run(["./rankez-upgrade", "--help"])
    assert r.returncode == 0
    for flag in ("--check", "--stage-only", "--keep-staged", "--bundle-dir"):
        assert flag in r.stdout, f"--help missing {flag}"
    # Existing commands must keep working (regression guard).
    for cmd in ("init", "setup", "download", "inventory", "plan", "check",
                "upgrade", "all", "doctor"):
        assert cmd in r.stdout


# -------------------------------------------------------------------- (ii)
def test_check_mode_runs_check_playbook_with_passthrough(tmp_path):
    ws, env, log = _workspace(tmp_path)
    bundle_dir = _make_bundle(tmp_path)
    r = _run(
        ["./rankez-upgrade", "upgrade", "--check",
         "--bundle-dir", str(bundle_dir), "--target", UPGRADE_VERSION],
        env=env,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text(encoding="utf-8")
    assert "ansible: -m ping" in calls or "ansible:" in calls  # ping step
    assert f"ansible-playbook: -i {ws / 'inventory' / 'inventory.ini'}" in calls
    assert "check.yml" in calls, "--check must run check.yml (Plan+Preflight)"
    assert f"-e local_bundle_dir={bundle_dir}" in calls
    assert f"-e upgrade_version={UPGRADE_VERSION}" in calls
    # The upgrade playbook must NOT be invoked in check mode.
    assert "upgrade.yml" not in calls


# ------------------------------------------------------------------- (iii)
def test_stage_only_mode_uses_phase_tags(tmp_path):
    ws, env, log = _workspace(tmp_path)
    bundle_dir = _make_bundle(tmp_path)
    r = _run(
        ["./rankez-upgrade", "upgrade", "--stage-only",
         "--bundle-dir", str(bundle_dir), "--target", UPGRADE_VERSION],
        env=env,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text(encoding="utf-8")
    assert "upgrade.yml --tags check,stage" in calls, (
        "--stage-only must run Plan+Preflight+Stage via tags"
    )
    assert f"-e local_bundle_dir={bundle_dir}" in calls
    assert f"-e upgrade_version={UPGRADE_VERSION}" in calls
    # No confirm/pause machinery on the command line; the cutover plays are
    # excluded by the tag filter itself (proven in test_playbook_flow).
    assert "--tags cutover" not in calls


# ------------------------------------------------------------------- (iv)
def test_full_upgrade_passes_keep_staged_and_bundle_dir(tmp_path):
    ws, env, log = _workspace(tmp_path)
    bundle_dir = _make_bundle(tmp_path)
    # Known installed version so the CLI does not need detection.
    (ws / "state.json").write_text(
        json.dumps({"current_version": "5.9.0"}), encoding="utf-8"
    )
    r = _run(
        ["./rankez-upgrade", "upgrade", "--skip-check", "--force",
         "--keep-staged", "--bundle-dir", str(bundle_dir),
         "--target", UPGRADE_VERSION],
        env=env,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text(encoding="utf-8")
    assert "upgrade.yml" in calls
    assert "-e keep_staged=true" in calls
    assert f"-e local_bundle_dir={bundle_dir}" in calls
    assert "-e current_version=5.9.0" in calls
    assert f"-e upgrade_version={UPGRADE_VERSION}" in calls


def test_check_mode_without_inventory_fails_clearly(tmp_path):
    ws = tmp_path / "empty-ws"
    ws.mkdir()
    env = {"RANKEZ_UPGRADE_HOME": str(ws)}
    r = _run(["./rankez-upgrade", "upgrade", "--check"], env=env)
    assert r.returncode != 0
    assert "inventory not found" in (r.stdout + r.stderr)


# --------------------------------------------------------------------- (v)
def test_doctor_reports_bundle_verification(tmp_path):
    import shutil

    ws = tmp_path / "ws"
    bundles = ws / "bundles"
    bundles.mkdir(parents=True)
    # Valid bundle, laid out exactly where doctor looks for it.
    ok_dir = bundles / "onebox-offline-rhel9-v5.10.0"
    pkg = ok_dir / "packages"
    pkg.mkdir(parents=True)
    (pkg / f"pam-vault-{UPGRADE_VERSION}.tar.gz").write_bytes(b"\0" * 1024)
    bundle_lib.write_bundle(
        str(ok_dir), release_version=UPGRADE_VERSION, target_os="rhel9",
        os_family="rhel", arch="x86_64", components={"vault": UPGRADE_VERSION},
    )
    # Damaged bundle: valid metadata, then corrupt the tarball on disk.
    bad_dir = bundles / "onebox-offline-rhel9-v5.9.0"
    bad_src = _make_bundle(tmp_path / "badsrc", name="badb")
    shutil.copytree(bad_src, bad_dir, dirs_exist_ok=True)
    (bad_dir / "packages" / f"pam-vault-{UPGRADE_VERSION}.tar.gz").write_bytes(
        b"damaged!"
    )

    env = {"RANKEZ_UPGRADE_HOME": str(ws), "RANKEZ_MANIFEST_OFFLINE": "1"}
    r = _run([sys.executable, str(REPO / "scripts" / "rankez_doctor.py")], env=env)
    out = r.stdout
    assert "Bundles:" in out
    assert "[OK] onebox-offline-rhel9-v5.10.0" in out, out
    assert "FAILED" in out and "onebox-offline-rhel9-v5.9.0" in out, out
    assert "sha256 mismatch" in out