"""Read the RankEZ release manifest, with auto-refresh from the canonical source.

The manifest records, per release version:

  * the per-component tarball versions (vault / pac / psm / cpm / cp, plus any
    informational `extra` components such as remoteapp / utility), and
  * the *supported upgrade paths* (`upgrade_from`), i.e. which installed versions
    may be upgraded directly to this one.

This module is the single source of truth at upgrade time. Neither the download
step nor the inventory/upgrade step guesses versions from the current date any
more: they look them up here.

Manifest resolution (first match wins):
  1. an explicit `path` argument / `RANKEZ_MANIFEST_PATH`  -> local file
  2. `RANKEZ_MANIFEST_URL`                                 -> fetch (JSON, HTTPS)
  3. auto-refresh from the canonical onebox copy:
       https://raw.githubusercontent.com/RankEZ/onebox/main/manifest/releases.json
     (short timeout ~5s, no credentials, silent fall-through on any network
     error; skipped entirely when RANKEZ_MANIFEST_OFFLINE=1)
  4. cache <workspace>/manifest-cache.json (RANKEZ_UPGRADE_HOME, default
     ~/.rankez-upgrade)
  5. `<repo>/manifest/releases.json` (shipped in the repo)

A fetched manifest is accepted only when its JSON is valid and its
`schema_version` matches; the cache is replaced only when the fetched
`generated_at` is at least as new as the cached/committed copy. Unless the
committed file is actually used, a one-line stderr notice names the source
used; a WARNING (with the fix hint) is printed when the manifest is older
than `--stale-days` (default 90) or a requested version is not found.
No credentials are ever used or printed (the raw fetch is anonymous).

Component keys: the five tarball prefixes used by `prep_offline_bundle.sh` are
`vault`, `pac`, `psm`, `cpm`, `cp`. Any OTHER Feishu component (remoteapp,
utility, ...) is stored under the release's `extra` dict and is informational.

The manifest schema is version 1. See `manifest/releases.json` for the shape.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

try:
    import requests
except ImportError:  # pragma: no cover - optional URL fetch
    requests = None

SCHEMA_VERSION = 1

# The five tarball prefixes produced by the offline bundle generator.
TARBALL_COMPONENTS = ("vault", "pac", "psm", "cpm", "cp")

# Staleness threshold used by `age()` / the CLI (`--stale-days`).
DEFAULT_STALE_DAYS = 90

# Canonical manifest: the onebox repo publishes it via public GitHub raw.
CANONICAL_MANIFEST_URL = (
    "https://raw.githubusercontent.com/RankEZ/onebox/main/manifest/releases.json"
)
# Auto-refresh uses a short timeout and never blocks an upgrade on the network.
FETCH_TIMEOUT = 5
CACHE_FILENAME = "manifest-cache.json"

# Shown with every WARNING so the fix is never more than one line away.
_FIX_HINT = (
    "Fix: check network, run python3 tools/fetch_release_manifest.py, or sync "
    "from onebox (" + CANONICAL_MANIFEST_URL + ")."
)


# --------------------------------------------------------------------------- paths
def default_manifest_path() -> Path:
    """Return the shipped manifest inside this repository."""
    # scripts/lib/manifest.py -> parents[0]=lib, [1]=scripts, [2]=repo root.
    return Path(__file__).resolve().parents[2] / "manifest" / "releases.json"


def workspace_dir() -> Path:
    """Workspace root: mirrors rankez_common.py / lib/common.sh.

    `RANKEZ_UPGRADE_HOME` when set, else `~/.rankez-upgrade`. Duplicated here
    (rather than imported) so this module stays importable standalone.
    """
    env = os.environ.get("RANKEZ_UPGRADE_HOME")
    if env:
        return Path(env).expanduser()
    return Path("~/.rankez-upgrade").expanduser()


def cache_path() -> Path:
    """Location of the auto-refresh cache inside the workspace."""
    return workspace_dir() / CACHE_FILENAME


def local_manifest_path() -> Path:
    """Resolve an explicit local manifest path, honouring RANKEZ_MANIFEST_PATH."""
    override = os.environ.get("RANKEZ_MANIFEST_PATH")
    if override:
        p = Path(override).expanduser()
        if p.exists():
            return p
    return default_manifest_path()


def offline_mode() -> bool:
    """True when RANKEZ_MANIFEST_OFFLINE is set to a truthy value (anything but 0)."""
    return os.environ.get("RANKEZ_MANIFEST_OFFLINE", "").strip() not in ("", "0")


# --------------------------------------------------------------------------- fetching
def _fetch_json(url: str, timeout: int) -> dict:
    if requests is None:
        raise RuntimeError("requests is not installed; cannot fetch a remote manifest")
    r = requests.get(url, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _fetch_url(url: str) -> dict:
    """Fetch an explicit RANKEZ_MANIFEST_URL. Errors propagate (as today)."""
    return _fetch_json(url, 15)


def _fetch_canonical_silently() -> Optional[dict]:
    """Auto-refresh from the canonical onebox raw URL.

    Any failure (no network, timeout, HTTP error, invalid JSON, wrong
    schema_version) returns None so the caller falls through silently.
    No credentials are used or printed.
    """
    try:
        m = _fetch_json(CANONICAL_MANIFEST_URL, FETCH_TIMEOUT)
    except Exception:
        return None
    return m if schema_ok(m) else None


# --------------------------------------------------------------------------- loading
def _read(p: Path) -> dict:
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _read_quiet(p: Path) -> Optional[dict]:
    """Read + parse a local manifest, returning None instead of raising."""
    try:
        with open(p, encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return None
    return m if isinstance(m, dict) else None


def schema_ok(m: dict) -> bool:
    return isinstance(m, dict) and m.get("schema_version") == SCHEMA_VERSION


def _gen_key(m: Optional[dict]) -> datetime:
    """Sortable age key for a manifest; missing/unparsable = oldest possible."""
    g = generated_at(m) if m else None
    return g or datetime.min.replace(tzinfo=timezone.utc)


def _write_cache(m: dict) -> None:
    """Best-effort cache write. Never fails the upgrade over a cache problem."""
    try:
        p = cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(m, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except OSError:
        pass


def _best_local(committed: Optional[dict], cached: Optional[dict]):
    """Newest of (cache, repo-committed); None when neither exists.

    Returns (source, detail, manifest). On an exact generated_at tie the
    cache wins (it was written from a live fetch).
    """
    candidates = []
    if cached is not None:
        candidates.append(("cache", str(cache_path()), cached))
    if committed is not None:
        candidates.append(("repo", str(default_manifest_path()), committed))
    if not candidates:
        return None
    return max(candidates, key=lambda c: _gen_key(c[2]))


def resolve(
    path: Optional[str] = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    version=None,
    quiet: bool = False,
):
    """Resolve and load the manifest. Returns ``(manifest, info)``.

    ``info`` is ``{"source": <key>, "detail": <where>}`` with source one of
    ``path`` / ``env-path`` / ``env-url`` / ``remote`` / ``cache`` / ``repo``.

    Resolution order (first match wins):
      a. ``path`` argument or ``RANKEZ_MANIFEST_PATH`` (explicit local file),
      b. ``RANKEZ_MANIFEST_URL`` (fetch; errors propagate),
      c. auto-refresh from the canonical onebox raw URL (skipped when
         ``RANKEZ_MANIFEST_OFFLINE`` is set; silent fall-through on error),
      d. the workspace cache ``manifest-cache.json``,
      e. the repo-committed ``manifest/releases.json``.

    Unless ``quiet``, prints a one-line stderr notice when the source is not
    the committed file, a WARNING when the manifest is older than
    ``stale_days``, and a WARNING for each requested ``version`` (str or list)
    that is not in the manifest.
    """
    # (a) explicit local file
    if path:
        info = {"source": "path", "detail": str(Path(path))}
        return _post(_read(Path(path)), info, stale_days, version, quiet)

    override = os.environ.get("RANKEZ_MANIFEST_PATH")
    if override:
        p = Path(override).expanduser()
        if p.exists():
            info = {"source": "env-path", "detail": str(p)}
            return _post(_read(p), info, stale_days, version, quiet)

    # (b) explicit remote URL (today's behaviour: fetch, errors propagate)
    url = os.environ.get("RANKEZ_MANIFEST_URL")
    if url:
        info = {"source": "env-url", "detail": url}
        return _post(_fetch_url(url), info, stale_days, version, quiet)

    # (c)-(e): auto-refresh, then cache, then the committed file.
    committed_path = default_manifest_path()
    committed = _read_quiet(committed_path)
    cached = _read_quiet(cache_path())

    remote = None if offline_mode() else _fetch_canonical_silently()
    if remote is not None:
        # Replace the cache only when the fetch is at least as new as the
        # best local copy; otherwise keep the newer local one.
        best = _best_local(committed, cached)
        if _gen_key(remote) >= _gen_key(best[2] if best else None):
            _write_cache(remote)
            info = {"source": "remote", "detail": CANONICAL_MANIFEST_URL}
            return _post(remote, info, stale_days, version, quiet)

    best = _best_local(committed, cached)
    if best is None:
        raise FileNotFoundError(
            "no release manifest found (neither the committed "
            f"{committed_path} nor a cache at {cache_path()})"
        )
    source, detail, m = best
    info = {"source": source, "detail": detail}
    return _post(m, info, stale_days, version, quiet)


def load(
    path: Optional[str] = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    version=None,
    quiet: bool = False,
) -> dict:
    """Load the manifest as a dict (see resolve() for the source order)."""
    return resolve(path=path, stale_days=stale_days, version=version,
                   quiet=quiet)[0]


def _as_versions(version) -> List[str]:
    if version is None:
        return []
    if isinstance(version, str):
        return [version]
    return [str(v) for v in version]


def _post(m: dict, info: dict, stale_days: int, version, quiet: bool):
    """Emit the source notice / staleness / unknown-version warnings."""
    if not quiet:
        if info["source"] != "repo":
            print(
                f"manifest: source={info['source']} detail={info['detail']}",
                file=sys.stderr,
            )
        age = age_days(m)
        if age is not None and age > stale_days:
            print(
                f"WARNING: release manifest is {age} days old "
                f"(older than {stale_days}; source={info['source']}). {_FIX_HINT}",
                file=sys.stderr,
            )
        for v in _as_versions(version):
            if v not in releases(m):
                print(
                    f"WARNING: version {v} not found in the release manifest "
                    f"(source={info['source']}). {_FIX_HINT}",
                    file=sys.stderr,
                )
    return m, info


# --------------------------------------------------------------------------- helpers
def _semver(v: str) -> tuple:
    """Parse '5.10.0' -> (5, 10, 0); unparsable -> (-1,)."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", v or "")
    if not m:
        return (-1,)
    return tuple(int(x) for x in m.groups())


def versions(m: dict) -> List[str]:
    """All known release versions, newest first."""

    def key(v):
        return _semver(v)

    return sorted(m.get("releases", {}).keys(), key=key, reverse=True)


def releases(m: dict) -> Dict[str, dict]:
    return m.get("releases", {})


def latest(m: dict, major: Optional[str] = None) -> Optional[str]:
    """Latest known version, optionally restricted to one major ('4' or '5')."""
    vs = versions(m)
    if major is None:
        return vs[0] if vs else None
    for v in vs:
        if v.split(".")[0] == str(major):
            return v
    return None


# --------------------------------------------------------------------------- lookups
def components(m: dict, version: str) -> Dict[str, str]:
    """Per-component versions for `version` (tarball prefixes + extras merged)."""
    rel = releases(m).get(version, {})
    comps = dict(rel.get("components", {}) or {})
    comps.update(rel.get("extra", {}) or {})
    return comps


def tarball_version(m: dict, version: str, component: str,
                    fallback: Optional[str] = None) -> Optional[str]:
    """Version of one tarball prefix (vault/pac/psm/cpm/cp) for release `version`.

    Falls back to `fallback` (e.g. the release version) when the component has no
    explicit entry.
    """
    comps = components(m, version)
    v = comps.get(component)
    if v is None or v == "n/a":
        return fallback if fallback is not None else None
    return v


def upgrade_from(m: dict, version: str) -> List[str]:
    rel = releases(m).get(version, {})
    return list(rel.get("upgrade_from", []) or [])


def can_upgrade(m: dict, frm: str, to: str) -> bool:
    """True when an installed version `frm` may be upgraded DIRECTLY to `to`."""
    if frm == to:
        return True
    return frm in upgrade_from(m, to)


def list_targets(m: dict, current: str) -> List[str]:
    """Release versions that accept `current` as a direct upgrade source."""
    out = []
    for v in versions(m):
        if current in upgrade_from(m, v):
            out.append(v)
    return out


def upgrade_path(m: dict, frm: str, to: str) -> Optional[List[str]]:
    """Shortest hop chain frm -> ... -> to via `upgrade_from` edges (BFS).

    Returns None when no path exists. A direct upgrade returns [frm, to].
    """
    if frm == to:
        return [frm]
    if can_upgrade(m, frm, to):
        return [frm, to]

    # Build the reverse adjacency: version -> versions it can be upgraded FROM.
    from collections import deque
    rev = {}
    for v in versions(m):
        for src in upgrade_from(m, v):
            rev.setdefault(src, []).append(v)

    queue = deque([[frm]])
    seen = {frm}
    while queue:
        path = queue.popleft()
        last = path[-1]
        for nxt in rev.get(last, []):
            if nxt in seen:
                continue
            new_path = path + [nxt]
            if new_path[-1] == to:
                return new_path
            seen.add(new_path[-1])
            queue.append(new_path)
    return None


def suggest_upgrade_steps(m: dict, frm: str, to: str) -> Optional[List[str]]:
    """Best-effort step list from `frm` to `to`.

    Preference order:
      1. A documented chain (`upgrade_path`): direct or multi-hop over real
         `upgrade_from` edges.
      2. Same major, no documented edge: a minor/patch bump within one release
         line is treated as an allowed step (release notes often omit it).
      3. Cross-major, no documented edge: step to the latest node of the current
         major, then follow the documented cross-major bridge (the release whose
         `upgrade_from` lists that latest).

    Steps from #2/#3 are inferred, not scraped; callers should say so. Returns
    None only when no chain (even inferred) can be produced.
    """
    p = upgrade_path(m, frm, to)
    if p:
        return p

    fa, ta = frm.split(".")[0], to.split(".")[0]
    if fa == ta:
        return [frm, to] if frm != to else None

    pivot = latest(m, fa)
    if not pivot:
        return None
    if frm == pivot:
        # Already at the latest of the current major and no documented path; no
        # cross-major bridge can be inferred from here.
        return None
    tail = upgrade_path(m, pivot, to)
    if not tail:
        return None  # the latest of the current major cannot bridge to `to`.
    return [frm, pivot] + tail[1:]


# --------------------------------------------------------------------------- staleness
def generated_at(m: dict) -> Optional[datetime]:
    raw = m.get("generated_at")
    if not raw:
        return None
    try:
        # Accept both naive and offset-aware ISO-8601.
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def age_days(m: dict, now: Optional[datetime] = None) -> Optional[int]:
    """Age of the manifest in whole days, or None when `generated_at` is absent."""
    g = generated_at(m)
    if g is None:
        return None
    now = now or datetime.now(timezone.utc)
    return (now - g).days


# --------------------------------------------------------------------------- CLI
def _cli(argv: List[str]) -> int:
    """Small CLI so bash scripts can query the manifest without duplicating logic.

    Usage:
      manifest.py status
      manifest.py latest [--major N]
      manifest.py components <version>
      manifest.py tarball-version <version> <component> [fallback]
      manifest.py can-upgrade <from> <to>
      manifest.py list-targets <current>
      manifest.py upgrade-path <from> <to>
      manifest.py age [--stale-days N]
      manifest.py path
    """
    args = argv[1:]
    if not args:
        return 2

    cmd = args[0]
    rest = args[1:]

    if cmd == "status":
        try:
            m, info = resolve(quiet=True)
        except Exception as e:  # noqa: BLE001 - report any failure as unavailable
            print(f"manifest: unavailable ({e})", file=sys.stderr)
            return 1
        ga = generated_at(m)
        age = age_days(m)
        lv = latest(m)
        stale = ""
        if age is not None and age > DEFAULT_STALE_DAYS:
            stale = f"  [STALE: older than {DEFAULT_STALE_DAYS} days]"
        print(f"source         : {info['source']} ({info['detail']})")
        print(f"generated_at   : {ga.isoformat() if ga else '(unknown)'}")
        print(f"latest         : {lv if lv else '(none)'}")
        print(f"releases       : {len(releases(m))}")
        print(f"age            : {str(age) + ' days' if age is not None else '(unknown)'}{stale}")
        return 0

    if cmd == "path":
        print(str(local_manifest_path()))
        return 0

    if cmd == "latest":
        major = None
        if "--major" in rest:
            major = rest[rest.index("--major") + 1]
        v = latest(load(), major)
        print(v if v else "")
        return 0 if v else 1

    if cmd == "components":
        if not rest:
            return 2
        print(json.dumps(components(load(version=rest[0]), rest[0]), sort_keys=True))
        return 0

    if cmd == "tarball-version":
        if len(rest) < 2:
            return 2
        ver, comp = rest[0], rest[1]
        fallback = rest[2] if len(rest) > 2 else None
        v = tarball_version(load(version=ver), ver, comp, fallback)
        print(v if v else "")
        return 0 if v else 1

    if cmd == "can-upgrade":
        if len(rest) < 2:
            return 2
        ok = can_upgrade(load(version=[rest[0], rest[1]]), rest[0], rest[1])
        print("yes" if ok else "no")
        return 0 if ok else 1

    if cmd == "list-targets":
        if not rest:
            return 2
        print("\n".join(list_targets(load(version=rest[0]), rest[0])))
        return 0

    if cmd == "upgrade-path":
        if len(rest) < 2:
            return 2
        p = upgrade_path(load(version=[rest[0], rest[1]]), rest[0], rest[1])
        if p is None:
            print("(none)")
            return 1
        print(" -> ".join(p))
        return 0

    if cmd == "suggest-steps":
        if len(rest) < 2:
            return 2
        p = suggest_upgrade_steps(load(version=[rest[0], rest[1]]), rest[0], rest[1])
        if p is None:
            print("(none)")
            return 1
        print(" -> ".join(p))
        return 0

    if cmd == "age":
        stale = DEFAULT_STALE_DAYS
        if "--stale-days" in rest:
            stale = int(rest[rest.index("--stale-days") + 1])
        days = age_days(load(stale_days=stale))
        if days is None:
            print("(unknown)")
            return 0
        print(days)
        return 1 if days > stale else 0

    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli(sys.argv))