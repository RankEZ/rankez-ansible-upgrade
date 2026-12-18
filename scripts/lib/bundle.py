#!/usr/bin/env python3
"""bundle.py - write and verify the offline-bundle metadata contract.

`prep_offline_bundle.sh` produces a bundle directory that must be
self-describing and verifiable by both the ansible upgrade (repo A) and the
onebox installer (repo B). This helper owns that contract:

  <bundle>/bundle.json          machine-readable metadata (schema 1)
  <bundle>/packages/SHA256SUMS  plain `sha256sum -c` compatible checksums

bundle.json schema (v1):

  {
    "schema": 1,
    "created": "2026-12-18T04:00:00Z",
    "tool": "rankez-ansible-upgrade@<git sha>",
    "release_version": "5.10.0",
    "target_os": "rhel9",
    "os_family": "rhel",
    "include_cp": true,
    "packages_only": false,
    "components": {
      "vault": {"file": "packages/pam-vault-5.10.0.tar.gz",
                "version": "5.10.0", "size": 123, "sha256": "..."},
      ...
    },
    "system_deps": {"present": true, "count": 31, "arch": "x86_64"},
    "installer": {"source": "onebox@<sha>", "sha256": "..."}
  }

CLI:
  bundle.py write <bundle-dir> --release-version V --target-os OS --os-family F
                  --arch x86_64|aarch64 [--include-cp] [--packages-only]
                  [--component NAME=VERSION]... [--installer-source SRC]
                  [--tool TOOL]
  bundle.py verify <bundle-dir>
  bundle.py show <bundle-dir>

`write` re-hashes every tarball on disk and records sizes/sha256; it fails
when a requested component tarball is missing or an unrecognised pam-*.tar.gz
is present, so the metadata can never lie about the bundle contents.
`verify` re-hashes everything and checks bundle.json + SHA256SUMS consistency.
Exit code 0 = OK, non-zero = problem (message on stdout).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA = 1

# Canonical component order (matches the download order in the shell script).
COMPONENTS = ("vault", "pac", "psm", "cpm", "cp")

# 'cpm' must precede 'cp' so the shorter prefix never shadows the longer one.
TARBALL_RE = re.compile(r"^pam-(cpm|cp|vault|pac|psm)-(.+)\.tar\.gz$")

INSTALLER_NAME = "install_onebox_offline.sh"
ARCHES = ("x86_64", "aarch64")


# --------------------------------------------------------------------- hashing
def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_tarball_name(name: str):
    """'pam-vault-5.10.0.tar.gz' -> ('vault', '5.10.0'); else (None, None)."""
    m = TARBALL_RE.match(name)
    if not m:
        return None, None
    return m.group(1), m.group(2)


def _repo_tool(default: str = "rankez-ansible-upgrade@unknown") -> str:
    """'rankez-ansible-upgrade@<short git sha>' of this repository."""
    root = Path(__file__).resolve().parents[2]
    sha = ""
    try:
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        sha = ""
    return f"rankez-ansible-upgrade@{sha}" if sha else default


# ----------------------------------------------------------------------- write
def build_meta(bundle_dir, release_version: str, target_os: str, os_family: str,
               arch: str, components: dict, include_cp: bool = False,
               packages_only: bool = False, installer_source: Optional[str] = None,
               tool: Optional[str] = None, created: Optional[str] = None) -> dict:
    """Build the bundle.json dict from what is actually on disk.

    Raises ValueError on any inconsistency (missing/extra/unrecognised
    tarball, version that disagrees with the file name, ...).
    """
    if arch not in ARCHES:
        raise ValueError(f"invalid arch '{arch}' (expected {'|'.join(ARCHES)})")
    bdir = Path(bundle_dir)
    pkg_dir = bdir / "packages"
    if not pkg_dir.is_dir():
        raise ValueError(f"packages dir not found: {pkg_dir}")

    # Index the tarballs that are actually present, by component.
    on_disk = {}
    for p in sorted(pkg_dir.glob("pam-*.tar.gz")):
        comp, ver = parse_tarball_name(p.name)
        if comp is None:
            raise ValueError(f"unrecognised tarball name in packages/: {p.name}")
        if comp in on_disk:
            raise ValueError(
                f"duplicate tarball for component '{comp}': "
                f"{on_disk[comp].name} vs {p.name}")
        on_disk[comp] = p

    comps_out = {}
    for name, version in components.items():
        if name not in COMPONENTS:
            raise ValueError(f"unknown component: '{name}'")
        path = on_disk.pop(name, None)
        if path is None:
            raise ValueError(
                f"missing tarball for component '{name}' in {pkg_dir} "
                f"(expected packages/pam-{name}-{version}.tar.gz)")
        _, file_ver = parse_tarball_name(path.name)
        if file_ver != version:
            raise ValueError(
                f"component '{name}': version '{version}' disagrees with "
                f"file name '{path.name}' (version '{file_ver}')")
        comps_out[name] = {
            "file": f"packages/{path.name}",
            "version": version,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    if on_disk:
        # Leftover tarballs from a previous run (e.g. --with-cp used earlier
        # on the same bundle dir): include them truthfully rather than
        # failing, so re-runs stay idempotent. Their version comes from the
        # file name.
        for name, p in sorted(on_disk.items()):
            _, ver = parse_tarball_name(p.name)
            comps_out[name] = {
                "file": f"packages/{p.name}",
                "version": ver,
                "size": p.stat().st_size,
                "sha256": sha256_file(p),
            }
            print(f"WARNING: including extra tarball {p.name} (not requested "
                  f"via --component); delete it or re-run with matching flags",
                  file=sys.stderr)

    # system_deps: reflect what is really on disk.
    sd_dir = bdir / "system_deps"
    sd_files = (sorted(p for p in sd_dir.iterdir() if p.is_file())
                if sd_dir.is_dir() else [])
    system_deps = {"present": bool(sd_files), "count": len(sd_files), "arch": arch}

    installer = None
    if installer_source:
        inst = bdir / INSTALLER_NAME
        if not inst.is_file():
            raise ValueError(
                f"--installer-source given but {INSTALLER_NAME} is not in "
                f"the bundle dir ({bdir})")
        installer = {"source": installer_source, "sha256": sha256_file(inst)}

    meta = {
        "schema": SCHEMA,
        "created": created or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": tool or _repo_tool(),
        "release_version": release_version,
        "target_os": target_os,
        "os_family": os_family,
        "include_cp": bool(include_cp),
        "packages_only": bool(packages_only),
        "components": {k: comps_out[k] for k in COMPONENTS if k in comps_out},
        "system_deps": system_deps,
    }
    if installer is not None:
        meta["installer"] = installer
    return meta


def write_sha256sums(pkg_dir) -> int:
    """Write <pkg_dir>/SHA256SUMS ('sha256sum -c' format, bare file names)."""
    lines = []
    for p in sorted(pkg_dir.glob("pam-*.tar.gz")):
        lines.append(f"{sha256_file(p)}  {p.name}")
    (pkg_dir / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def write_bundle(bundle_dir, **kwargs):
    """Write bundle.json + packages/SHA256SUMS. Returns (meta, n_summaries)."""
    meta = build_meta(bundle_dir, **kwargs)
    bdir = Path(bundle_dir)
    (bdir / "bundle.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    n = write_sha256sums(bdir / "packages")
    return meta, n


# ---------------------------------------------------------------------- verify
def verify_bundle(bundle_dir):
    """Re-hash everything and cross-check bundle.json + SHA256SUMS.

    Returns (ok: bool, messages: list[str]); each message starts with OK: or
    FAIL:. Never raises for bundle-content problems (missing/corrupt files are
    FAIL lines, not exceptions).
    """
    bdir = Path(bundle_dir)
    msgs = []
    state = {"ok": True}

    def fail(msg):
        state["ok"] = False
        msgs.append(f"FAIL: {msg}")

    def ok(msg):
        msgs.append(f"OK:   {msg}")

    bj = bdir / "bundle.json"
    if not bj.is_file():
        return False, ["FAIL: bundle.json not found in bundle dir"]
    try:
        meta = json.loads(bj.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return False, [f"FAIL: bundle.json is not readable/valid JSON: {e}"]

    if not isinstance(meta, dict):
        return False, ["FAIL: bundle.json is not a JSON object"]
    if meta.get("schema") != SCHEMA:
        fail(f"unsupported schema {meta.get('schema')!r} (expected {SCHEMA})")

    # 1. Component entries: file present, size and sha256 match.
    comps = meta.get("components") or {}
    if not comps:
        fail("bundle.json has no 'components' entries")
    for name in sorted(comps):
        entry = comps[name] or {}
        rel = entry.get("file") or ""
        f = bdir / rel
        if not rel or not f.is_file():
            fail(f"component '{name}': missing file '{rel}'")
            continue
        size = f.stat().st_size
        if entry.get("size") != size:
            fail(f"component '{name}': size mismatch "
                 f"(recorded {entry.get('size')}, actual {size})")
        actual = sha256_file(f)
        if entry.get("sha256") != actual:
            fail(f"component '{name}': sha256 mismatch for '{rel}'")
        else:
            ok(f"component '{name}': {rel} size+sha256 OK ({size} bytes)")

    # 2. packages/SHA256SUMS: every listed file re-hashes; no tarball unlisted.
    sums = bdir / "packages" / "SHA256SUMS"
    if not sums.is_file():
        fail("packages/SHA256SUMS not found")
    else:
        listed = {}
        for line in sums.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) != 2:
                fail(f"SHA256SUMS: malformed line: {line}")
                continue
            listed[parts[1]] = parts[0]
        bad = 0
        for name, h in sorted(listed.items()):
            f = bdir / "packages" / name
            if not f.is_file():
                fail(f"SHA256SUMS: listed file missing: {name}")
            elif sha256_file(f) != h:
                bad += 1
                fail(f"SHA256SUMS: {name} sha256 mismatch")
        if listed and not bad:
            ok(f"SHA256SUMS: all {len(listed)} entries re-hash OK")
        pkg_dir = bdir / "packages"
        if pkg_dir.is_dir():
            unlisted = ({p.name for p in pkg_dir.glob("pam-*.tar.gz")}
                        - set(listed))
            if unlisted:
                fail("SHA256SUMS: tarballs not listed: "
                     + ", ".join(sorted(unlisted)))

    # 3. system_deps: recorded count matches reality when present.
    sd = meta.get("system_deps") or {}
    if sd.get("present"):
        sd_dir = bdir / "system_deps"
        actual = (len([p for p in sd_dir.iterdir() if p.is_file()])
                  if sd_dir.is_dir() else 0)
        if actual != sd.get("count"):
            fail(f"system_deps: recorded count {sd.get('count')} != actual {actual}")
        else:
            ok(f"system_deps: {actual} files, arch {sd.get('arch')}")

    # 4. installer: recorded sha256 matches the shipped installer.
    inst = meta.get("installer") or {}
    if inst.get("sha256"):
        f = bdir / INSTALLER_NAME
        if not f.is_file():
            fail(f"installer recorded but {INSTALLER_NAME} is missing")
        elif sha256_file(f) != inst["sha256"]:
            fail(f"installer: {INSTALLER_NAME} sha256 mismatch")
        else:
            ok(f"installer: {INSTALLER_NAME} sha256 OK ({inst.get('source')})")

    return state["ok"], msgs


# -------------------------------------------------------------------------- CLI
def _cli(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="bundle.py",
        description="Write/verify the offline-bundle metadata contract "
                    "(bundle.json + packages/SHA256SUMS).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("write", help="write bundle.json + SHA256SUMS for a bundle dir")
    w.add_argument("bundle_dir")
    w.add_argument("--release-version", required=True)
    w.add_argument("--target-os", required=True)
    w.add_argument("--os-family", required=True)
    w.add_argument("--arch", required=True, choices=ARCHES)
    w.add_argument("--include-cp", action="store_true")
    w.add_argument("--packages-only", action="store_true")
    w.add_argument("--component", action="append", default=[],
                   metavar="NAME=VERSION",
                   help=f"repeatable; one of {', '.join(COMPONENTS)}")
    w.add_argument("--installer-source", default=None,
                   help="e.g. onebox@<git sha>; the bundle's "
                        + INSTALLER_NAME + " is hashed when given")
    w.add_argument("--tool", default=None,
                   help="tool string, default rankez-ansible-upgrade@<git sha>")

    v = sub.add_parser("verify", help="re-hash tarballs and check metadata consistency")
    v.add_argument("bundle_dir")

    s = sub.add_parser("show", help="print bundle.json")
    s.add_argument("bundle_dir")

    args = parser.parse_args(argv[1:])

    if args.cmd == "write":
        components = {}
        for item in args.component:
            if "=" not in item:
                print(f"ERROR: --component must be NAME=VERSION, got '{item}'",
                      file=sys.stderr)
                return 2
            name, version = item.split("=", 1)
            components[name] = version
        try:
            meta, n = write_bundle(
                args.bundle_dir,
                release_version=args.release_version,
                target_os=args.target_os,
                os_family=args.os_family,
                arch=args.arch,
                components=components,
                include_cp=args.include_cp,
                packages_only=args.packages_only,
                installer_source=args.installer_source,
                tool=args.tool,
            )
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        print(f"wrote {Path(args.bundle_dir) / 'bundle.json'} "
              f"(schema {meta['schema']}, {len(meta['components'])} components, "
              f"{n} SHA256SUMS entries)")
        return 0

    if args.cmd == "verify":
        ok, msgs = verify_bundle(args.bundle_dir)
        for line in msgs:
            print(line)
        print("VERIFY: OK" if ok else "VERIFY: FAILED")
        return 0 if ok else 1

    if args.cmd == "show":
        bj = Path(args.bundle_dir) / "bundle.json"
        if not bj.is_file():
            print(f"ERROR: no bundle.json in {args.bundle_dir}", file=sys.stderr)
            return 1
        print(bj.read_text(encoding="utf-8"), end="")
        return 0

    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli(sys.argv))