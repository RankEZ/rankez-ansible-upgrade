"""Integration tests for the smart-upgrade playbook flow (T2).

Proves, without touching any real host:

  (i)   a missing or corrupt tarball aborts the run in the Plan phase,
        before any stop/shutdown task can run;
  (ii)  a simulated low-disk target fails preflight with real GB numbers
        (a fake ``df`` on PATH reports ~1 MB free);
  (iii) the task order in upgrade.yml puts shutdown after stage
        (parsed from ``ansible-playbook --list-tasks``).

All playbook runs use the local fixture inventory
(tests/fixtures/test_inventory.ini: ansible_connection=local, become off)
and a fixture bundle written by scripts/lib/bundle.py.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import bundle as bundle_lib  # noqa: E402  (scripts/lib/bundle.py)

INVENTORY = REPO / "tests" / "fixtures" / "test_inventory.ini"
UPGRADE_VERSION = "5.10.0"
# Big enough that the GB numbers survive round(2) formatting.
TARBALL_MB = 50


def _run(cmd, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(
        cmd, capture_output=True, text=True, env=e, cwd=str(REPO), timeout=600
    )


def _make_bundle(tmp_path, corrupt=None, missing=None):
    """Write a valid fixture bundle (vault+pac); optionally damage one tarball."""
    root = tmp_path / "bundle"
    pkg = root / "packages"
    pkg.mkdir(parents=True)
    comps = {}
    for comp in ("vault", "pac"):
        (pkg / f"pam-{comp}-{UPGRADE_VERSION}.tar.gz").write_bytes(
            b"\0" * (TARBALL_MB * 1024 * 1024)
        )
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
        (pkg / f"pam-{corrupt}-{UPGRADE_VERSION}.tar.gz").write_bytes(b"corrupted!")
    if missing:
        os.remove(pkg / f"pam-{missing}-{UPGRADE_VERSION}.tar.gz")
    return root


def _playbook_vars(tmp_path):
    stage_dir = tmp_path / "stage"
    install = tmp_path / "install"
    stage_dir.mkdir(exist_ok=True)
    install.mkdir(exist_ok=True)
    return [
        "-e", f"local_bundle_dir={tmp_path / 'bundle'}",
        "-e", f"remote_tmp_dir={stage_dir}/rankez_upgrade",
        "-e", f"install_path={install}",
    ]


def _hermetic_env(tmp_path):
    """Workspace-only env; manifest resolution stays offline (no network)."""
    return {"RANKEZ_UPGRADE_HOME": str(tmp_path / "ws"),
            "RANKEZ_MANIFEST_OFFLINE": "1"}


# --------------------------------------------------------------------- (iii)
def test_task_order_puts_shutdown_after_stage():
    r = _run(["ansible-playbook", "--list-tasks", "-i", str(INVENTORY), "upgrade.yml"])
    assert r.returncode == 0, r.stderr
    text = r.stdout

    plays = re.findall(r"^  play #\d+ \([^)]*\): (.+?)\t", text, re.M)
    tasks = re.findall(r"^      (.+?)\tTAGS", text, re.M)

    def play_idx(prefix):
        return next(i for i, p in enumerate(plays) if p.startswith(prefix))

    i_plan = play_idx("Plan")
    i_preflight = play_idx("Preflight")
    i_stage = play_idx("Stage packages")
    i_confirm = play_idx("Confirm upgrade")
    i_shutdown = play_idx("Graceful Shutdown")
    i_vaults = play_idx("Upgrade Vaults")
    i_frontend = play_idx("Upgrade Frontend")
    i_cp = play_idx("Upgrade Credential Provider")
    i_verify = play_idx("Post-upgrade Verify")
    i_cleanup = play_idx("Cleanup staged files")

    assert i_plan < i_preflight < i_stage < i_confirm < i_shutdown < i_vaults
    # verify + cleanup come last, after every upgrade play.
    assert i_vaults < i_frontend < i_cp < i_verify < i_cleanup

    # No stop/shutdown-like task anywhere before staging is done.
    first_stage = tasks.index("stage : Create staging directory")
    last_stage = tasks.index("stage : Back up compose/.env/config before staging")
    stop_tasks = [t for t in tasks if re.search(r"(?i)stop|shutdown", t)]
    assert stop_tasks, "expected stop tasks in the shutdown play"
    for t in stop_tasks:
        assert tasks.index(t) > last_stage, f"stop task before staging: {t}"
    # Sanity: the old preflight no longer stops services or pauses for
    # snapshots (the read-only "Snapshot baseline container state" check is
    # fine - only service-stopping/pausing tasks are banned here).
    assert not any(
        t.startswith("preflight :") and re.search(r"(?i)\bstop\b|pause", t)
        for t in tasks
    )


def test_phase_tags_wired():
    """Every phase play carries its tag: check/stage/cutover/verify/cleanup."""
    r = _run(["ansible-playbook", "--list-tasks", "-i", str(INVENTORY), "upgrade.yml"])
    assert r.returncode == 0, r.stderr

    # play lines look like:  play #N (<hosts>): <name>\tTAGS: [<tags>]
    play_tags = re.findall(
        r"^  play #\d+ \([^)]*\): (.+?)\tTAGS: \[([^\]]*)\]", r.stdout, re.M
    )
    assert play_tags, "no play/TAGS lines found in --list-tasks output"

    def tags_of(prefix):
        for name, tags in play_tags:
            if name.startswith(prefix):
                return [t.strip() for t in tags.split(",") if t.strip()]
        raise AssertionError(f"play not found: {prefix}")

    assert tags_of("Plan") == ["check"]
    assert tags_of("Preflight") == ["check"]
    assert tags_of("Stage packages") == ["stage"]
    assert tags_of("Confirm upgrade") == ["cutover"]
    assert tags_of("Graceful Shutdown") == ["cutover"]
    assert tags_of("Upgrade Vaults") == ["cutover"]
    assert tags_of("Upgrade Frontend") == ["cutover"]
    assert tags_of("Upgrade Credential Provider") == ["cutover"]
    assert tags_of("Post-upgrade Verify") == ["verify"]
    assert tags_of("Cleanup staged files") == ["cleanup"]


def test_tag_filter_selects_phase_range():
    """--tags check,stage selects Plan+Preflight+Stage and nothing else."""
    r = _run(["ansible-playbook", "--list-tasks", "-i", str(INVENTORY),
              "upgrade.yml", "--tags", "check,stage"])
    assert r.returncode == 0, r.stderr
    text = r.stdout

    # No-downtime phases are listed ...
    assert "Assert a bundle directory is configured" in text  # Plan
    assert "preflight : Verify passwordless sudo" in text      # Preflight
    assert "stage : Create staging directory" in text          # Stage
    # ... while confirm / shutdown / upgrade / verify / cleanup are not.
    for banned in ("Confirm before proceeding", "Stop CPM", "Stop Vault container",
                   "Extract Vault package", "Extract CP package",
                   "verify : Collect container state",
                   "cleanup : Remove staged files"):
        assert banned not in text, f"tag filter leaked into: {banned}"


# --------------------------------------------------------------------- (i)
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_damaged_bundle_aborts_before_any_stop(tmp_path, damage):
    kwargs = {damage: "pac" if damage == "missing" else "vault"}
    root = _make_bundle(tmp_path, **kwargs)
    extra = _playbook_vars(tmp_path)

    r = _run(
        ["ansible-playbook", "-i", str(INVENTORY), "upgrade.yml", *extra],
        env=_hermetic_env(tmp_path),
    )
    out = r.stdout + r.stderr

    assert r.returncode != 0, "run should abort on a damaged bundle"
    assert "PLAY [Plan" in out, "run should reach the Plan phase"
    assert "Bundle verification FAILED" in out
    # The abort happens in Plan: nothing after it may run.
    assert "Stage packages" not in out
    assert "Graceful Shutdown" not in out
    assert "Stop CPM" not in out
    assert "Stop dr-manager" not in out


# -------------------------------------------------------------------- (ii)
def test_low_disk_simulated_fails_with_numbers(tmp_path):
    _make_bundle(tmp_path)
    extra = _playbook_vars(tmp_path)

    # Fake `df` on PATH: reports ~1 MB free everywhere (1024 KiB available).
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    df = fakebin / "df"
    df.write_text(
        "#!/bin/sh\n"
        'echo "Filesystem     1024-blocks     Used Available Capacity Mounted on"\n'
        'echo "fakefs         209715200  209714176     1024      99% /"\n'
    )
    df.chmod(0o755)

    env = _hermetic_env(tmp_path)
    env["PATH"] = f"{fakebin}:{os.environ['PATH']}"

    r = _run(
        ["ansible-playbook", "-i", str(INVENTORY), "upgrade.yml", *extra],
        env=env,
    )
    out = r.stdout + r.stderr

    assert r.returncode != 0, "low disk must fail the run"
    assert "PREFLIGHT FAILED" in out
    # 50 MB tarball -> tmp fs needs 1.2x = 0.06 GB, install fs 1x = 0.05 GB,
    # fake df reports 0.0 GB free. The failure must show the numbers.
    assert "need >= 0.06 GB free (1.2x staged bytes), found 0.0 GB" in out
    assert "need >= 0.05 GB free (1x staged bytes), found 0.0 GB" in out
    # Abort happened in preflight: no staging, no shutdown.
    assert "Stage packages" not in out
    assert "Stop CPM" not in out