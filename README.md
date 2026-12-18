# RankEZ Automated Upgrade Framework

A self-contained automation framework to download, provision, and upgrade a RankEZ
environment using Ansible. Supports Disaster Recovery (DR) Vaults and distributed or
co-located front-end components (PAC, PSM, CPM, CP).

> ⚠️ **Disclaimer: Beta Project**
> This repository is **Beta** and has **not been fully tested** across every
> infrastructure combination. Manual tweaks may be required for your environment.
>
> **Tested & verified:** Active-Standby Vault with one PAC, one PSM, and one CPM.
>
> Use with caution in production. Always back up your data and test in staging first.

---

## Quick Start

```bash
git clone <repo> && cd rankez-ansible-upgrade
pip install -r requirements.txt

./rankez-upgrade all
```

`all` runs a guided wizard: `setup` → `download` → `inventory` → `check` → `upgrade`,
pausing for confirmation before anything is stopped on the targets.

The single entry point (`./rankez-upgrade`) has these subcommands (each also works
standalone — see *Advanced* below):

| Command      | What it does                                                        |
|--------------|---------------------------------------------------------------------|
| `setup`      | Create the workspace and `.env` (hidden password prompt, chmod 600). |
| `download`   | Download the offline upgrade bundle(s). `--plan` fetches every hop.  |
| `inventory`  | Auto-discover components via the RankEZ API and generate inventory.  |
| `plan`       | Compute the upgrade route (direct / multi-hop / inferred).           |
| `check`      | Connectivity / sudo / docker + version-detection checks (read-only). |
| `upgrade`    | Run one hop; `--auto-hops` runs a full multi-hop chain.              |
| `all`        | Guided end-to-end wizard.                                            |
| `doctor`     | Print resolved paths and verify prerequisites.                       |

Run `./rankez-upgrade --help` for usage.

---

## Where do files live

State is **not** stored in the repo. A fresh clone or `git pull` never forces you to
move credentials or tarballs around.

```
~/.rankez-upgrade/                     (RANKEZ_UPGRADE_HOME, default)
  .env                                 credentials (chmod 600)
  bundles/<os>-v<ver>/packages/*.tar.gz   downloaded packages (shared across clones)
  inventory/<name>.ini                 generated inventories
  logs/ansible.log                     playbook logs
  state.json                           last-used version, os, ssh user, bundle dir, ...
```

Override the location with the `RANKEZ_UPGRADE_HOME` environment variable or the
`--workspace` flag. `.env` resolution order: CLI flag → `./.env` in CWD (legacy, warned)
→ workspace `.env`.

Run `./rankez-upgrade doctor` to print the resolved paths, verify python deps,
ansible, docker, and curl, and report the verification status of every
offline bundle found in the workspace. It also reports the release manifest's
`generated_at` and age, warning if it is older than ~90 days.

---

## Release manifest & upgrade paths

Version resolution and safe-upgrade checks are driven by a committed manifest at
`manifest/releases.json` (schema v1), rather than a date-based guess:

```json
{
  "schema_version": 1,
  "generated_at": "2026-10-23T12:00:00Z",
  "releases": {
    "5.10.0": {
      "major": "5",
      "components": {"vault": "5.10.0", "pac": "5.10.0", "psm": "5.10.0",
                     "cpm": "5.10.0"},
      "extra": {"remoteapp": "5.9.0", "utility": "5.9.0"},
      "upgrade_from": ["5.6.0", "5.7.0", "5.8.0", "5.9.0"]
    }
  },
  "latest_by_major": {"5": "5.10.0"}
}
```

What this changes for you:

* **`download`** — `--latest` (and the interactive default) resolve to the
  manifest's latest version, not `(year - 2021).(month).0`. Each component's own
  version is used for its tarball (`pam-vault-…`, `pam-pac-…`, …), so a release
  where components differ (e.g. core 5.10.0 but a bundled utility 5.9.0) is
  handled correctly.
* **`upgrade`** — before stopping anything, the tool compares the installed
  version (discovered by `inventory`) with the target against the manifest's
  `upgrade_from`. An unsupported direct path blocks with a clear message and the
  recommended step chain (e.g. `4.12.0 -> 5.6.0 -> 5.10.0`). Override with
  `./rankez-upgrade upgrade --force`.
* **`doctor`** — reports the manifest source actually used, `generated_at`,
  age, and latest version, warning when the manifest is stale.
* A version not present in the manifest still works: you are warned and may
  enter it manually — it never crashes.

### Where the manifest comes from (resolution order)

`scripts/lib/manifest.py` resolves the manifest in this order (first match
wins):

1. `RANKEZ_MANIFEST_PATH` — an explicit local file;
2. `RANKEZ_MANIFEST_URL` — fetch a remote manifest (JSON) over HTTPS;
3. **auto-refresh** from the canonical copy in the `onebox` repo,
   `https://raw.githubusercontent.com/RankEZ/onebox/main/manifest/releases.json`
   (5 s timeout, no credentials, silent fall-through on any network error);
4. the cache `~/.rankez-upgrade/manifest-cache.json` (honours
   `RANKEZ_UPGRADE_HOME`);
5. the repo-committed `manifest/releases.json`.

A fetched manifest is accepted only when its JSON is valid and its
`schema_version` matches; the cache is replaced only when the fetched
`generated_at` is at least as new as the cached/committed copy. Set
`RANKEZ_MANIFEST_OFFLINE=1` to skip step 3 entirely (air-gapped control
nodes, CI).

Unless the committed file is actually used, a one-line stderr notice names
the source used, and a WARNING (with the fix hint) is printed when the
manifest is older than `--stale-days` (default 90) or a requested version is
not found. `prep_offline_bundle.sh`, `rankez-upgrade` and the playbook Plan
step all resolve through `manifest.py` — no separate parsing anywhere.

`python3 scripts/lib/manifest.py status` prints the resolved source,
`generated_at`, latest version, release count and age:

```console
$ python3 scripts/lib/manifest.py status
source         : remote (https://raw.githubusercontent.com/RankEZ/onebox/main/manifest/releases.json)
generated_at   : 2026-12-14T15:39:27Z
latest         : 5.12.0
releases       : 17
age            : 3 days
```

The repo-committed copy is a working copy kept in sync with the canonical
`onebox` manifest (the auto-refresh above closes the gap when the committed
copy lags). The scraper below is how the *maintainer* regenerates it.

---

## Upgrade paths (multi-hop)

A release's `upgrade_from` may not include your installed version (e.g. 5.10.0
only accepts 5.6.0+). The framework computes the full chain and, by default,
**advises** rather than leaping across hops.

`./rankez-upgrade plan --current 4.11.0` prints the route:

```
4.11.0 -> 4.12.0   (INFERRED - not in release notes)
4.12.0 -> 5.6.0
5.6.0  -> 5.10.0
mode=inferred  hops=3  inferred=1
```

| Situation                     | What happens                                          |
|-------------------------------|-------------------------------------------------------|
| Direct (`5.8.0 -> 5.10.0`)    | `upgrade` runs the single hop normally.               |
| Documented multi-hop          | `upgrade` stops (exit 3) and prints the chain.        |
| Inferred hop present          | `--allow-inferred` required before any auto-run.      |
| Downgrade / same / unknown    | Blocked with a clear message.                         |

Run a multi-hop upgrade:

```bash
./rankez-upgrade plan --current 4.11.0   # review the route
./rankez-upgrade download --plan         # fetch every hop's bundle (offline)
./rankez-upgrade upgrade --auto-hops     # one playbook run per hop, with confirmation
```

Flags:

* `--auto-hops` — run the full chain (one `ansible-playbook` per hop).
* `--allow-inferred` — permit inferred (non-release-note) hops during `--auto-hops`.
* `--current-version X.Y.Z` — override the detected installed version.
* `--target X.Y.Z` — explicit target (default: latest).
* `--force` — bypass the safe-path gate for a single hop.

Every hop bundle is verified up front; each hop runs the no-downtime phases
(check + stage) before its confirmation and downtime phases; progress is
recorded in `state.json` (`completed_hops`), so a failed run resumes with
`upgrade --auto-hops`.

---

## Maintainer: refreshing the manifest

The manifest is generated **locally** (no CI, no GitLab) from the RankEZ Feishu
release notes. There is no automated refresh — a human reviews the diff before
anything is published.

```bash
python3 tools/fetch_release_manifest.py            # full matrix
python3 tools/fetch_release_manifest.py --only 5.11.0   # one release
python3 tools/fetch_release_manifest.py --dry-run       # print diff, write nothing
git diff manifest/releases.json                    # review
git add manifest tools && git commit -m "chore: refresh release manifest" && git push
```

* The scraper drives the `agent-browser` binary (Feishu is a JS SPA; `curl`
  returns an empty shell). Install with `npm i -g agent-browser`, or set `AGENT`
  to an existing binary.
* Feishu node tokens live in `tools/feishu_tokens.json` (an override for when
  index-page discovery fails). These are public wiki page tokens, **not**
  credentials — but keep credentials and internal URLs out of this repo.
* Hand-corrected releases go in `manifest/overrides.json` (set `"manual": true`);
  they survive the next scrape.
* The scraper refuses to write when validation fails: a release missing a
  `vault` component, an `upgrade_from` naming an unknown version, or a release
  count that drops vs. the existing manifest (guards against a silent partial
  scrape).

---

## The upgrade flow (what happens automatically)

Downtime starts only after every check has passed and every package is
staged and verified on the targets:

```text
Phase 0  PLAN      (control node, read-only)   bundle.json + checksums,
                                               release/component/CP match
                                               vs the inventory, per-host
                                               staging plan
Phase 1  PREFLIGHT (targets, read-only)        tooling, OS/arch vs bundle,
                                               disk math from real tarball
                                               sizes, vault<->frontend
                                               reachability, baseline
                                               snapshot, clock skew; one
                                               aggregate table - any failure
                                               aborts BEFORE anything is
                                               touched
Phase 2  STAGE     (targets, no service impact) copy the tarballs each host
                                               needs, sha256-verify on the
                                               host (idempotent: matching
                                               files are skipped), back up
                                               compose/.env/config to
                                               <install_path>/<comp>/backup-<ts>/
Phase 3  CONFIRM   (operator)                   type the target version;
                                               pause for VM snapshots
Phase 4  CUTOVER   (targets)                    graceful shutdown (frontends
                                               -> dr-manager -> vault), then
                                               upgrade vaults (serial) ->
                                               frontend (PAC/PSM/CPM) -> CP;
                                               downtime start recorded
Phase 5  VERIFY    (targets, read-only)         containers that were running
                                               in the baseline are up again,
                                               reported version == target
                                               (install.conf/VERSION markers,
                                               same detection as `check`;
                                               missing markers warn, a
                                               mismatch fails), service ports
                                               answer; on failure: rollback
                                               guidance (backup dirs, VM
                                               snapshots, previous version),
                                               NO auto-rollback
Phase 6  CLEANUP   (targets)                    remove staged tarballs/tmp
                                               dir (unless --keep-staged),
                                               print summary incl. downtime
                                               seconds (shutdown -> verify OK)
```

A failed VERIFY aborts the run before cleanup, so staged tarballs, config
backups and extracted packages are kept for forensics.

### Phase modes (tags)

| Command | Phases | Notes |
|---------|--------|-------|
| `./rankez-upgrade upgrade --check` | 0-1 | same as `check.yml`; nothing is changed |
| `./rankez-upgrade upgrade --stage-only` | 0-2 | pre-stage days before the window; no confirm, no downtime |
| `./rankez-upgrade upgrade` | 0-6 | full flow (confirm + downtime) |
| `./rankez-upgrade upgrade --keep-staged` | 0-6 | cleanup keeps the staged files on the targets |
| `./rankez-upgrade upgrade --bundle-dir <dir>` | any | bundle root (contains `bundle.json`) or its `packages/` folder; overrides the inventory |

The same phases are available via raw ansible tags: `--tags check`
(phases 0-1), `--tags check,stage` (phases 0-2), `--tags cutover`
(phases 3-4), `--tags verify`, `--tags cleanup`.

Multi-hop chains (`upgrade --auto-hops`) run phases 0-2 for each hop
*before* its confirmation and downtime phases, so a hop whose checks or
staging fail never stops a service.

---

## Bundle metadata (bundle.json)

Every `download` writes a self-describing, verifiable contract next to the
tarballs:

```text
<workspace>/bundles/<os>-v<ver>/
  bundle.json              schema 1: release_version, target_os/os_family,
                           include_cp, per-component file/version/size/sha256,
                           system_deps arch, installer provenance, tool@sha
  packages/SHA256SUMS      plain `sha256sum -c` format
  packages/pam-*.tar.gz
```

The Plan phase re-hashes everything (`scripts/lib/bundle.py verify`) and
refuses to run on a damaged or mismatched bundle. `doctor` reports the
verification status of every bundle found in the workspace. The onebox
offline installer (repo B) consumes the same bundle:
`install_onebox_offline.sh` verifies `packages/SHA256SUMS` and gates on the
target OS/arch before installing - one bundle serves both the ansible
upgrade and a fresh onebox install.

---

## Troubleshooting

**Wrong SSH user** — `./rankez-upgrade check` prints which host/user failed and suggests
likely users (`cloud-user`, `ec2-user`, `root`, `ubuntu`, `opc`, `rocky`). Re-generate the
inventory with the correct user:
```bash
./rankez-upgrade inventory --ssh-user <user>
```

**Sudo (become) fails** — re-run the playbook prompted for the become password (`-K`).

**Docker / buildx / compose missing** — `check` reports these per host; install the
Docker plugins on the target before continuing.

**Missing / corrupt tarball error** — the Plan phase re-hashes every tarball
against `bundle.json` + `packages/SHA256SUMS` before anything is touched.
Run `./rankez-upgrade download --version <ver> --os rhel9|rhel10|ubuntu22|ubuntu24`
to regenerate the bundle, or pass `--bundle-dir` pointing at the bundle root
(contains `bundle.json`) or its `packages/` folder. `./rankez-upgrade doctor`
shows the verification status of every bundle in the workspace.

**`check` not recent** — `upgrade` refuses to run unless a check passed in the last 60
minutes (marker in `state.json`). Re-run `./rankez-upgrade check`, or `--skip-check` to bypass.

**Rollback** — there is no in-tool rollback. The VERIFY phase prints guidance
on failure: config backups live in `<install_path>/<comp>/backup-<ts>/`
(taken during staging), and VM snapshots are taken at the confirm pause
(services still running). Restore from those, then re-run `check`.

---

## Advanced (manual steps)

Each subcommand maps to a standalone script:

```bash
# Download (non-interactive flags available)
./scripts/prep_offline_bundle.sh --os rhel9 --version 5.9.0 --with-cp --packages-only

# Generate inventory (auto-discovers vault IPs unless overridden)
python scripts/pre_upgrade_inventory.py \
  --primary-vault 192.168.0.11 --standby-vault 192.168.0.12 \
  --ssh-user cloud-user --version 5.9.0

# Check (read-only)
./scripts/check_access.sh <inventory.ini>

# Upgrade
ansible-playbook -i ~/.rankez-upgrade/inventory/inventory.ini upgrade.yml
```

For installations outside `/opt`, pass `--install-path /data`; Ansible applies it to each
component's `INSTALL_PATH` and uses it for shutdown and CP config backup/restore.

### Resuming a failed run
`ansible-playbook` supports `--start-at-task="..."`. VM snapshots are taken
at the confirm pause (all packages already staged and verified), so a failed
run can be rolled back and resumed from a known-good point. A failed VERIFY
keeps the staged files on the targets (cleanup has not run) for forensics.