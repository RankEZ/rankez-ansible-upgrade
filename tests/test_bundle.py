"""Unit tests for scripts/lib/bundle.py (bundle.json + SHA256SUMS contract).

Run:  python3 -m pytest tests/ -v

All tests are offline: tiny fake 'tarballs' (plain byte blobs) are used; the
helper only hashes bytes, it never inspects gzip structure or the network.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts" / "lib"))

import bundle  # noqa: E402


# --------------------------------------------------------------------- fixtures
def make_tarball(pkg_dir: Path, comp: str, version: str, data: bytes = b"fake-tarball-payload") -> Path:
    p = pkg_dir / f"pam-{comp}-{version}.tar.gz"
    p.write_bytes(data)
    return p


@pytest.fixture
def fake_bundle(tmp_path):
    """A minimal, valid bundle dir: 4 components + installer + system_deps."""
    bdir = tmp_path / "onebox-offline-rhel9-v5.10.0"
    (bdir / "packages").mkdir(parents=True)
    make_tarball(bdir / "packages", "vault", "5.10.0")
    make_tarball(bdir / "packages", "pac", "5.10.0")
    make_tarball(bdir / "packages", "psm", "5.10.0")
    make_tarball(bdir / "packages", "cpm", "5.10.0")
    (bdir / "install_onebox_offline.sh").write_bytes(b"#!/bin/bash\n# fake installer\n")
    sd = bdir / "system_deps"
    sd.mkdir()
    (sd / "docker-ce-29.el9.x86_64.rpm").write_bytes(b"rpm")
    (sd / "telnet-0.17.el9.x86_64.rpm").write_bytes(b"rpm")
    return bdir


def write_kwargs(bdir):
    return dict(
        release_version="5.10.0",
        target_os="rhel9",
        os_family="rhel",
        arch="x86_64",
        components={
            "vault": "5.10.0",
            "pac": "5.10.0",
            "psm": "5.10.0",
            "cpm": "5.10.0",
        },
        created="2026-12-18T00:00:00Z",
        tool="rankez-ansible-upgrade@deadbee",
        installer_source="onebox@31b3e17",
    )


# ------------------------------------------------------------------------ write
class TestWrite:
    def test_write_creates_bundle_json_and_sha256sums(self, fake_bundle):
        meta, n = bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        bj = fake_bundle / "bundle.json"
        sums = fake_bundle / "packages" / "SHA256SUMS"
        assert bj.is_file() and sums.is_file()
        assert n == 4

        data = json.loads(bj.read_text())
        assert data["schema"] == 1
        assert data["created"] == "2026-12-18T00:00:00Z"
        assert data["tool"] == "rankez-ansible-upgrade@deadbee"
        assert data["release_version"] == "5.10.0"
        assert data["target_os"] == "rhel9"
        assert data["os_family"] == "rhel"
        assert data["include_cp"] is False
        assert data["packages_only"] is False
        assert set(data["components"]) == {"vault", "pac", "psm", "cpm"}
        v = data["components"]["vault"]
        assert v["file"] == "packages/pam-vault-5.10.0.tar.gz"
        assert v["version"] == "5.10.0"
        assert v["size"] == (fake_bundle / "packages" / "pam-vault-5.10.0.tar.gz").stat().st_size
        assert len(v["sha256"]) == 64
        assert data["system_deps"] == {"present": True, "count": 2, "arch": "x86_64"}
        assert data["installer"]["source"] == "onebox@31b3e17"
        assert len(data["installer"]["sha256"]) == 64

    def test_sha256sums_format(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        lines = (fake_bundle / "packages" / "SHA256SUMS").read_text().splitlines()
        assert len(lines) == 4
        for line in lines:
            h, name = line.split("  ")
            assert len(h) == 64
            # 'sha256sum -c' semantics: bare filename, two spaces separator
            assert re.fullmatch(r"pam-(vault|pac|psm|cpm|cp)-\d+\.\d+\.\d+\.tar\.gz", name)
            assert "  " in line and not line.startswith("/")

    def test_write_with_cp(self, fake_bundle):
        make_tarball(fake_bundle / "packages", "cp", "5.9.0")
        kw = write_kwargs(fake_bundle)
        kw["components"]["cp"] = "5.9.0"
        kw["include_cp"] = True
        meta, n = bundle.write_bundle(fake_bundle, **kw)
        assert meta["include_cp"] is True
        assert "cp" in meta["components"]
        assert n == 5

    def test_write_packages_only(self, fake_bundle):
        kw = write_kwargs(fake_bundle)
        kw["packages_only"] = True
        meta, _ = bundle.write_bundle(fake_bundle, **kw)
        assert meta["packages_only"] is True
        # system_deps exists on disk in the fixture; presence reflects reality.
        assert meta["system_deps"]["present"] is True

    def test_write_fails_on_missing_component_file(self, fake_bundle):
        (fake_bundle / "packages" / "pam-psm-5.10.0.tar.gz").unlink()
        with pytest.raises(ValueError, match="missing tarball for component 'psm'"):
            bundle.build_meta(fake_bundle, **write_kwargs(fake_bundle))

    def test_write_fails_on_version_disagreement(self, fake_bundle):
        kw = write_kwargs(fake_bundle)
        kw["components"]["vault"] = "5.9.9"  # filename says 5.10.0
        with pytest.raises(ValueError, match="disagrees with file name"):
            bundle.build_meta(fake_bundle, **kw)

    def test_write_fails_on_unrecognised_tarball(self, fake_bundle):
        (fake_bundle / "packages" / "pam-widget-1.0.0.tar.gz").write_bytes(b"x")
        with pytest.raises(ValueError, match="unrecognised tarball"):
            bundle.build_meta(fake_bundle, **write_kwargs(fake_bundle))

    def test_write_fails_on_invalid_arch(self, fake_bundle):
        kw = write_kwargs(fake_bundle)
        kw["arch"] = "riscv"
        with pytest.raises(ValueError, match="invalid arch"):
            bundle.build_meta(fake_bundle, **kw)

    def test_write_fails_when_installer_missing(self, fake_bundle):
        (fake_bundle / "install_onebox_offline.sh").unlink()
        with pytest.raises(ValueError, match="install_onebox_offline.sh"):
            bundle.build_meta(fake_bundle, **write_kwargs(fake_bundle))

    def test_leftover_tarball_included_with_warning(self, fake_bundle, capsys):
        # Re-run scenario: previous run used --with-cp, now it does not.
        make_tarball(fake_bundle / "packages", "cp", "5.9.0")
        meta, n = bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        assert "cp" in meta["components"]  # truthful, no hard failure
        assert n == 5
        assert "WARNING" in capsys.readouterr().err


# ----------------------------------------------------------------------- verify
class TestVerify:
    def test_verify_ok(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert ok, msgs
        assert any(m.startswith("OK:") for m in msgs)

    def test_verify_detects_corrupt_tarball(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        p = fake_bundle / "packages" / "pam-vault-5.10.0.tar.gz"
        p.write_bytes(p.read_bytes() + b"corruption")
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("sha256 mismatch" in m for m in msgs)

    def test_verify_detects_missing_tarball(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        (fake_bundle / "packages" / "pam-pac-5.10.0.tar.gz").unlink()
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("missing file" in m for m in msgs)

    def test_verify_detects_size_mismatch(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        bj = fake_bundle / "bundle.json"
        meta = json.loads(bj.read_text())
        meta["components"]["vault"]["size"] += 1
        bj.write_text(json.dumps(meta))
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("size mismatch" in m for m in msgs)

    def test_verify_detects_unlisted_tarball(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        make_tarball(fake_bundle / "packages", "cp", "5.9.0")
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("not listed" in m for m in msgs)

    def test_verify_detects_system_deps_count_drift(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        (fake_bundle / "system_deps" / "extra.rpm").write_bytes(b"rpm")
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("system_deps" in m and "count" in m for m in msgs)

    def test_verify_detects_installer_mismatch(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        (fake_bundle / "install_onebox_offline.sh").write_bytes(b"#!/bin/bash\n# tampered\n")
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("installer" in m and "sha256 mismatch" in m for m in msgs)

    def test_verify_rejects_bad_schema(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        bj = fake_bundle / "bundle.json"
        meta = json.loads(bj.read_text())
        meta["schema"] = 99
        bj.write_text(json.dumps(meta))
        ok, msgs = bundle.verify_bundle(fake_bundle)
        assert not ok
        assert any("schema" in m for m in msgs)

    def test_verify_missing_bundle_json(self, tmp_path):
        ok, msgs = bundle.verify_bundle(tmp_path)
        assert not ok
        assert "bundle.json not found" in msgs[0]

    def test_verify_corrupt_bundle_json(self, fake_bundle):
        bundle.write_bundle(fake_bundle, **write_kwargs(fake_bundle))
        (fake_bundle / "bundle.json").write_text("{not json")
        ok, _ = bundle.verify_bundle(fake_bundle)
        assert not ok


# --------------------------------------------------------------------------- CLI
class TestCli:
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(HERE.parent / "scripts" / "lib" / "bundle.py"), *args],
            capture_output=True, text=True, timeout=30,
        )

    def test_cli_write_verify_show(self, fake_bundle):
        bdir = str(fake_bundle)
        r = self._run(
            "write", bdir,
            "--release-version", "5.10.0",
            "--target-os", "rhel9",
            "--os-family", "rhel",
            "--arch", "x86_64",
            "--component", "vault=5.10.0",
            "--component", "pac=5.10.0",
            "--component", "psm=5.10.0",
            "--component", "cpm=5.10.0",
            "--installer-source", "onebox@31b3e17",
            "--tool", "rankez-ansible-upgrade@test",
        )
        assert r.returncode == 0, r.stderr
        r = self._run("verify", bdir)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "VERIFY: OK" in r.stdout
        r = self._run("show", bdir)
        assert r.returncode == 0
        meta = json.loads(r.stdout)
        assert meta["schema"] == 1

    def test_cli_verify_fails_on_corruption(self, fake_bundle):
        bdir = str(fake_bundle)
        self._run(
            "write", bdir,
            "--release-version", "5.10.0",
            "--target-os", "rhel9",
            "--os-family", "rhel",
            "--arch", "aarch64",
            "--component", "vault=5.10.0",
            "--component", "pac=5.10.0",
            "--component", "psm=5.10.0",
            "--component", "cpm=5.10.0",
        )
        p = fake_bundle / "packages" / "pam-cpm-5.10.0.tar.gz"
        p.write_bytes(b"broken")
        r = self._run("verify", bdir)
        assert r.returncode == 1
        assert "VERIFY: FAILED" in r.stdout

    def test_cli_write_missing_component_fails(self, fake_bundle):
        # A requested component whose tarball is absent must fail the write.
        (fake_bundle / "packages" / "pam-pac-5.10.0.tar.gz").unlink()
        r = self._run(
            "write", str(fake_bundle),
            "--release-version", "5.10.0",
            "--target-os", "rhel9",
            "--os-family", "rhel",
            "--arch", "x86_64",
            "--component", "vault=5.10.0",
            "--component", "pac=5.10.0",
        )
        assert r.returncode == 1
        assert "ERROR" in r.stderr
        assert "missing tarball" in r.stderr