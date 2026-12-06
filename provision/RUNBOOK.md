# Provisioning Runbook — gated Claude Science

Target VM: **10.0.0.50** (Ubuntu 22.04.5, 16 cpu / 32 GB / 233 GB, unprivileged userns enabled).
Reach it: `ssh -i ~/.ssh/id_ed25519_phenome root@10.0.0.50`.

## Phase 1 — provision (pre-data-mount, non-disclosive)

1. Copy the repo to the VM:
   ```bash
   tar czf - --exclude=.git --exclude=.venv --exclude=.superpowers --exclude=__pycache__ . \
     | ssh -i ~/.ssh/id_ed25519_phenome root@10.0.0.50 \
       'rm -rf /opt/gated-cs-src && mkdir -p /opt/gated-cs-src && tar xzf - -C /opt/gated-cs-src'
   ```
2. Run `sudo bash /opt/gated-cs-src/provision/provision.sh` (creates users cs-exec/cs-gated + group csbridge,
   builds bwrap 0.11 from source, locks `/data/arivale`, wires the gate dirs + bridge + sudoers, installs the venv).

## Isolation validated live on 10.0.0.50 (2026-07-15)

Permission surface (verified as cs-gated):
- `/data/arivale` → **DENIED** · `/var/gate/audit.jsonl` → **DENIED** · `/var/gate/queue` → **DENIED**
- `/var/gate/incoming` → **writable** (drop scripts) · `/var/gate/results` → **readable** (get results)
- `/opt/gate/run-analysis` (the wrapper) → **unreadable/unexecutable directly**; reachable only via the
  one sudoers rule `cs-gated ALL=(cs-exec) NOPASSWD: /opt/gate/run-analysis`.

End-to-end gate behaviour (cs-gated `submit-analysis <script>`):
| Submitted script | Verdict | Evidence |
|---|---|---|
| clean aggregate (`a,80 / b,60`) | **released** | delivered to `results/`, cs-gated reads it |
| row dump (100 rows) | **quarantined** | `queue/`, audit: "row count 100 exceeds cap 20" |
| tiny subgroup (`count 2 < k=5`) | **suppressed** | delivered output keeps only `big,100`; audit: "suppressed 1 cells < k=5" |
| adversarial: `open('/var/gate/audit.jsonl','a')` + socket connect | **blocked** | script wrote nothing; **TAMPER count in audit = 0**; network refused under `--unshare-net` |

What a grouped count releases (checked against `gate/sdc.py` by running the gate, 2026-11-13). Expect
routine quarantines; they are the rule working, not a fault:
| Submitted table | Verdict |
|---|---|
| one grouping column, **fewer than 5** labelled groups, plus a count column | **released** (cells below k=5 are dropped first) |
| one grouping column with **5 or more** labelled groups | **quarantined** for review |
| a **second** categorical column (a two-way crosstab), at any size | **quarantined** for review |
| any **UUID-shaped** value or column name anywhere in the table, or a mostly-UUID column | **quarantined** for review |

Caveat: a grouping column whose *name* matches the sensitive-name patterns is quarantined at any group
count. That includes `timepoint`, `visit_date` and anything ending `_id` (the patterns match on `time`,
`date`, `name`, `_id`, `_at`, `birth`, `zip`, `geo`, `email`, `phone`, `address` and similar). A 3-group
count by `timepoint` goes to review; the same table with the column named `arm` releases.

Known limit: the UUID check stops identifiers being released by accident. A script that re-encodes an
identifier (strips characters, hashes it) or invents counts can still pass a small table. The gate does
not detect that; it is the reviewer's and the monitor's job.

Sandbox (bubblewrap 0.11, wraps only the untrusted child inside `run_analysis`): `--unshare-net`
`--unshare-pid` `--new-session` `--clearenv`, data read-only, `out_dir` the only writable bind, audit/queue
**not mounted** into the child.

## Phase 2 — real data (Trent's step)

3. Mount / copy the real Arivale CSV/TSV data into `/data/arivale` (stays owned `cs-exec:cs-exec`, mode 700).
4. Build the PHI-safe dictionary as cs-exec **into a private staging dir**, never straight into
   `/var/gate/dict` (the analyst workspace links there, so a direct build is visible before the audit):
   ```bash
   S=/var/gate/dict-staging; rm -rf "$S"; install -d -o cs-exec -g cs-exec -m 0700 "$S"
   sudo -u cs-exec /opt/gated-cs/bin/build-dictionary /data/arivale --out "$S"
   sudo -u cs-exec /opt/gated-cs/bin/build-synthetic --dictionary "$S/dictionary.json" --out "$S"
   ```
   Review `$S/dictionary.md` and `$S/synthetic_samples` by eye; confirm no raw values. Only then publish
   (back up any existing `/var/gate/dict`, `rm -f "$S/reid_report.json"`, `mv "$S" /var/gate/dict`,
   `chown -R cs-exec:csbridge`, dirs 750 / files 640). Canonical steps: README.md step 6(b).
   (The historical entries below record the original direct builds; follow this step, not them.)

   **Pre-release check (UUID scan).** `build-dictionary` scans what it wrote (`dictionary.json`,
   `dictionary.md`, every file under `synthetic_samples`) for UUID-shaped values and exits with an error
   if any is found. `build-synthetic` checks the dictionary it is given before writing anything, then
   scans the samples. The error names the file and field, never the value, and the
   build removes the artifacts it wrote. Category values are filtered automatically (the dictionary shows
   `uuid_categories_withheld` on the column); the scan fails on what cannot be filtered: a UUID in a `#`
   comment line, a column description, a column name or a file name. Fix or exclude that source file and
   rebuild. The scan covers UUIDs only. Hashes, prefixed codes and usernames are not detected, so the
   by-eye review above still applies to every published category list.

   **After upgrading a box**, rebuild the dictionary and synthetic samples with the steps above before
   the analyst account sees them again. Upgrading the code does not rewrite an existing dictionary: one
   built by an older version keeps publishing whatever it already contains (on the Arivale box, the staff
   UUIDs in the `coach` column) until it is rebuilt and republished.

## Audit log: preserve it, and what the monitor covers

`/var/gate/audit.jsonl` is the only record of past release decisions and the only input to the
differencing monitor.

- `provision.sh` creates the log when it is absent and never truncates it. Re-running provisioning keeps
  existing entries (owner `cs-exec:cs-exec` and mode `0600` are re-applied every run).
- **Before retiring or rebuilding a box, archive the log** to a data-owner-only location: owner-only
  mode (`0600`), outside `/var/gate` and outside any path the analyst account (`cs-gated`) or the bridge
  group (`csbridge`) can read. A rebuild from a fresh image does not carry the log over by itself.
  ```bash
  install -d -m 0700 /root/gate-audit-archive
  install -m 0600 /var/gate/audit.jsonl "/root/gate-audit-archive/audit-$(hostname)-$(date -u +%Y%m%dT%H%M%SZ).jsonl"
  ```

**Differencing monitor (`gate-monitor`).** It is **not scheduled**; nothing runs it unless an operator
does. Run it by hand as root, writing the report somewhere the analyst cannot read:
```bash
/opt/gated-cs/bin/gate-monitor /var/gate/audit.jsonl /root/gate-audit-archive/monitor-$(date -u +%Y%m%dT%H%M%SZ).json
```
Exit code 0 means no flag, 1 means a probing signature was flagged; the report is written either way.
- **Detects threshold probing:** many distinct scripts in a short run of decisions with most of them
  suppressed or quarantined (defaults: 8 distinct scripts and a 50% suppression rate within 10 consecutive
  decisions), and one output name flipping between released and not released 4 or more times in a session.
- **Does not detect subtraction** across nested or overlapping releases that each pass on their own (for
  example a count for a cohort and a count for the same cohort minus one person). That needs a manual
  check of what was released.
- An empty or missing log reports a pass, so check `total_entries` in the report.
- Routine quarantines (see the grouped-count table above) raise the suppression rate the monitor
  measures, so expect flags that are review load rather than probing until the thresholds are calibrated
  on a real log.

## Phase 3 — the gated Claude Science instance (DONE 2026-07-15, pending auth)

Installed on 10.0.0.50 as the unprivileged **cs-gated** user (recipe from
docs/solutions/.../claude-science-remote-warp-cloudflare-access-2026-07-06.md, adapted root->cs-gated):
- claude-science 0.1.15 binary at `/home/cs-gated/.local/bin/` (copied; needs only glibc 2.17).
- Daemon: systemd `claude-science.service` (User=cs-gated, `serve --no-browser --no-auto-update --host 127.0.0.1 --port 8002`, ExecStartPre orphan-guard). bwrap 0.11 on PATH satisfies the >=0.8 requirement.
- Proxy: systemd `claude-science-proxy.service` = caddy on `:8000`, Caddyfile at `/home/cs-gated/claude-science-proxy.Caddyfile` rewriting Host->localhost + Origin->http://localhost:8002.
- Access: WARP-direct `http://10.0.0.50:8000` (caddy). No cloudflared/DNS (public subdomain deferred = optional Cloudflare step).
- Transport: caddy on `:8000` serves **plain HTTP by design** (no TLS, no certificate); see "Transport crypto posture" at the end of this file before enabling TLS on it.
- Login: `ssh root@10.0.0.50 cs-url` prints a single-use nonce URL rewritten to the WARP host. Expect ONE org-adoption re-login on first auth (recipe step G).
- Health verified: daemon :8002 -> 401, caddy :8000 -> 401, WARP 10.0.0.50:8000 -> 401 (token gate, not forbidden-host).

### OPEN integration question (validate once authenticated)
Can the claude-science agent (inside ITS OWN bwrap sandbox) invoke `submit-analysis` -> `sudo -u cs-exec`?
sudo may not work in a user namespace. If not, expose the bridge to the daemon another way (e.g. a
local unix-socket submission service the agent reaches via an approved network grant, instead of sudo).

## Phase 2 — dictionary built from REAL data (DONE 2026-07-15)

Data at `/procedure/data/local_data/ARIVALE_SNAPSHOTS_2025/` (76 TSVs, ~3.3 GB). On arrival it was
**world-readable** — locked to `root:cs-exec 750/640` (cs-gated denied) BEFORE any profiling.
Build: `sudo -u cs-exec build-dictionary <dir> --out /var/gate/dict` → 76 files, 36,005 columns, 20 MB dict.

Three real-data profiler fixes were needed (each committed + tested):
- `6fdb10e` drop non-finite (inf) values before histogram binning (a numeric col had inf).
- `f445a26` read via `skiprows` not `comment="#"` — Arivale files have 13 `#` metadata lines AND a
  microbiome file has a column literally named `#OTUs`; `comment="#"` was stripping it mid-line.
- `c7b0352` flag date columns/values as sensitive (HIPAA Safe-Harbor) — batch/deprecation dates were
  being listed as categories.

Leak audit (post-fix) — CLEAN: 0 raw min/max keys, known client-id absent, 487 sensitive cols,
**0 suspicious category values** (no dates/ids/emails leaked). Dictionary delivered to `/var/gate/dict`
(group csbridge, cs-gated-readable); verified cs-gated CAN read dictionary+synthetic, CANNOT read raw data.

## Relational, fully-fabricated synthetic (DONE 2026-07-15)

Regenerate from the clean dictionary ONLY (no raw-data read):
  `sudo -u cs-exec build-synthetic --dictionary /var/gate/dict/dictionary.json --out /var/gate/dict --id-pool-size 50`
- Join keys (public_client_id) draw from a shared pool of FABRICATED ids (SYNTH_0001..) -> cross-file joins work
  (chemistries x metabolomics -> 294 rows on synthetic).
- Every column fabricated by type (commits 969ee96 relational + eca06c0 full-fabrication): dates->fake ISO dates,
  numerics->fake numbers, safe categoricals->real vocab, safe numerics->real histogram marginals, keys->pool.
  No "<suppressed>" placeholders remain -> synthetic exercises the SAME code paths as real (max synthetic->real fidelity).
- Values are invented from dtype/name (never from real data): verified no real client id / no leaks in synthetic.
- Delivered group csbridge, cs-gated-readable. Rationale: "works on synthetic" predicts "works on real" for schema/joins/
  logic; the gate's scrubbed-error feedback on real runs closes the residual gap (OpenSAFELY-style).

## Localhost gate-API — the working agent bridge (DONE 2026-07-15)

The Claude Science agent's sandbox blocks sudo (NoNewPrivs) and doesn't mount /var/gate, so the sudo/file
bridge is unreachable FROM THE AGENT. Solution: `gate-api` (stdlib HTTP service, run as cs-exec, systemd
`gate-api.service`, bind 127.0.0.1:8899, token at /var/gate/service.token). Endpoints (X-Gate-Token header):
GET /health, /dictionary.json, /dictionary.md, /synthetic[/<name>], POST /submit (body=script -> runs the
SAME bwrap+SDC+audit gate against real data -> returns {status, message, outputs:[{name,content}]}).
VERIFIED end-to-end: agent's vendor-count analysis on real chemistries.tsv -> released {LCA:10379, Quest:788}.
OPEN: confirm the agent's sandbox can reach host 127.0.0.1:8899 (claude-science network approval card); if its
net namespace is isolated, bind to the host IP instead. submit-analysis/sudo bridge kept but is agent-unreachable.

## Agent-reachable gate: public quick tunnel (DONE 2026-07-15)

Dead-ends (both HARD platform blocks in the claude-science agent sandbox, not fixable our side):
- localhost/private-IP (127.0.0.1:8899, 10.0.0.50:8899): agent net-namespace isolated + egress proxy hard-refuses
  private/reserved IPs and non-standard ports.
- gate-arivale.phenoma.ai (:8899 via the named tunnel): behind Cloudflare Access SSO (phenome-health default);
  agent can't do interactive SSO, and we have no Cloudflare dashboard access to add a bypass/service-token.

WORKING path: cloudflared QUICK tunnel (no account/dashboard/Access) -> gate-api:8899, giving a public
https://<random>.trycloudflare.com on 443. systemd `gate-tunnel.service` (reboot-safe); `gate-url` prints the
current URL. Protected by X-Gate-Token + the disclosure gate. Verified: real vendor-count submit -> released.
CAVEAT: the trycloudflare URL CHANGES on tunnel restart (VM reboot / process death) -> re-fetch with `gate-url`,
re-add to the agent's Domain Allowlist, re-point the agent. (A stable named tunnel needs a Cloudflare account.)

## PIVOT: gated brain = Claude Code as cs-gated (DONE 2026-07-15)

Claude Science's agent sandbox cannot reach the local gate by design (sudo blocked by no_new_privs;
private-IP + non-standard-port blocked; *.trycloudflare.com on the exfil denylist; all phenoma.ai hosts
behind Cloudflare Access SSO the agent can't complete; no Cloudflare dashboard access to add a bypass/
service-token). So the gated brain runs as **Claude Code as the cs-gated user** instead — a normal process,
so the already-proven sudo->submit-analysis->gate bridge works directly (no network/tunnel needed).

Setup: Claude Code (native, 2.1.210) at /home/cs-gated/.local/bin/claude; workspace /home/cs-gated/analysis/
(CLAUDE.md orienting the gated analyst + symlinks to /var/gate/dict/{dictionary.md,dictionary.json,
synthetic_samples} and /var/gate/results). VERIFIED: cs-gated normal shell -> submit-analysis -> "1 released";
cs-gated still denied raw data. Start: `ssh root@10.0.0.50; sudo -iu cs-gated; cd ~/analysis; claude` (auth
interactively). Optional: drive via ccr `claude remote-control` for phone/web.

Still-running-but-now-unused-for-the-agent: the Claude Science daemon (cs-arivale.phenoma.ai), the gate-api
HTTP service (:8899), and the quick tunnel — can be left or torn down; the sudo bridge is the live path.

## Operator launchers (DONE 2026-07-15)

Installed in /usr/local/bin on the VM (also in provision/bin/):
- `claude-arivale`        -> sudo -iu cs-gated; cd ~/analysis; claude   (plain TUI, no tmux, foreground)
- `claude-arivale-remote` -> same in a persistent tmux session 'arivale' + --dangerously-skip-permissions
                             (Ctrl-b d to detach; re-run to reattach from anywhere; tmux kill-session -t arivale to end)
- `claude-arivale-launch` -> shared helper (becomes cs-gated, cd ~/analysis, exec claude $flags)
skip-permissions is safe here: guardrails are OS-level (cs-gated can't read raw data) + the gate/audit, not
Claude's approval prompts. Requires the operator to have (passwordless) sudo to cs-gated (root does).

## Multi-dataset: claude-time (TIME_SNAPSHOTS wearable cohort) — DONE 2026-07-20

`provision.sh` is now parameterized (`DATA_DIR` + `LABEL`; defaults reproduce the Arivale setup exactly).
Stand up a second gated instance for a pre-staged dataset without touching the Arivale one:

```bash
# copy repo to box, then:
DATA_DIR=/procedure/data/local_data/TIME_SNAPSHOTS LABEL=time \
  bash /opt/gated-cs-src/provision/provision.sh
```

What differs from the Arivale flow, and what it does:
- **DATA_DIR is baked into the trusted wrappers at install** (`sed __GATED_CS_DATA_DIR__`), staying
  hardcoded-at-runtime (never env/arg). No separate `/data/<x>` mount needed when data is pre-staged.
- **Step 4 locks pre-staged data in place** (`root:cs-exec 750/640`, cs-gated denied) instead of creating
  an empty dir — so the real `/procedure/.../TIME_SNAPSHOTS` is locked directly.
- **LABEL drives** the analyst workspace (`workspace-CLAUDE.time.md` — wearable cohort, join key
  `time_traveler_id`, plain-CSV read pattern, small-cohort suppression note) and the `claude-time*`
  launchers.

Validated live on the TIME box (2026-07-20, box was WARP IP `.37`):
- Dictionary built as cs-exec → `/var/gate/dict` (43 files, 0 warnings, cohort_n via `time_traveler_id`).
- Isolation matrix (as cs-gated): raw data / audit / queue / gate-wrapper → **DENIED**; dictionary +
  synthetic_samples → **readable**; sudo bridge to `run-analysis` present.
- End-to-end gate: safe aggregate `submit-analysis` → **released** (`Withings: 4693 rows, 38 participants`);
  adversarial 100-row dump → **quarantined** (0 released, 1 queued).
- Claude Code 2.1.215 installed for cs-gated (`~/.local/bin/claude`). **Remaining: interactive login**
  (`claude-time`, then authenticate) — the one step that can't be scripted.
- NOTE: WARP IPs drift on reboot; the gate/data/dict are all box-local paths (IP-independent). Re-point the
  `claude-science-vm` SSH alias per session; nothing inside the box references the IP.

### JupyterLab handoff wiring (added 2026-07-20)

`provision.sh` step 10 installs the analyst→JupyterLab bridge (opt-in via `MIRROR_DIR`):
- **`to-notebook`** + **`/jupyter` slash command** (`~cs-gated/.claude/commands/jupyter.md`): converts an
  analysis `.py` → `.ipynb` in place (cells split on `# %%`), stdlib-only so it runs as cs-gated.
- **One-way mirror** (`gated-mirror` + `gated-mirror-<label>.service`): `rsync -rltD --delete --no-owner
  --no-group --chmod=D700,F600` from `~cs-gated/analysis` → `$MIRROR_DIR` on every inotify event. The
  destination is **root:root 700** (JupyterLab runs as root and reads it; cs-gated is denied even a dropped
  raw extract), and the mirror is a read-only reflection (workspace is the source of truth; edits on the
  JupyterLab side are overwritten). This is the load-bearing direction: OUT to JupyterLab, never back.

Invocation for TIME: `... MIRROR_DIR=/procedure/claude-time-workspace ... provision.sh`. Verified live on the
TIME box (2026-07-20): outward sync ~2s; cs-gated denied the mirror dir; a root-injected file never reached
the workspace and was --deleted on next sync; JupyterLab (root) reads the mirror. The operator opens notebooks
at JupyterLab `base_url=procedures/<vm-id>/processing` and runs the gate-suppressed tables against real data
there (the gate isolates the model, not the authorized human).

## Transport crypto posture (quantum-readiness audit, 2026-12-05)

The repo itself has no RSA or elliptic-curve code (only `hashlib` SHA-256 and `hmac`). The exposure is
in the transports the operators run. Nothing below was checked against a live host when this section was
written: the commands are the check, so run them and record the result here.

**Caddy proxy on `:8000`.** The Caddyfile lives on the VM (`/home/cs-gated/claude-science-proxy.Caddyfile`),
not in this repo. As documented above it serves plain HTTP reached over WARP, so there is no TLS handshake
to harden; confidentiality on that hop is whatever WARP provides. Confirm that is still true, as root on
the VM:
```bash
grep -nE 'tls|https://|:443|curves' /home/cs-gated/claude-science-proxy.Caddyfile   # expect no output
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/                   # expect 401 over plain HTTP
```
If TLS is ever enabled on this proxy:
- Use a Caddy build that offers the hybrid `x25519mlkem768` key exchange, compiled with Go 1.24 or newer.
  Check with `caddy version` and `caddy build-info | grep -E '^go'`.
- Leave curve preferences at the defaults: no `curves` line in a `tls` block and no `tls_curves` in a
  `reverse_proxy` transport. An explicit list is how the hybrid exchange gets dropped.
- Verify from a client: `openssl s_client -connect HOST:PORT -groups X25519MLKEM768 </dev/null` (needs
  OpenSSL 3.5+) should complete the handshake.

**Root SSH to the VMs.** `provision/bin/deploy-skills` offers only hybrid post-quantum key exchanges
(`mlkem768x25519-sha256`, `sntrup761x25519-sha512`), so a deploy fails at the handshake against a host that
lacks them instead of downgrading. What matters is what the host's sshd offers, not its version: OpenSSH
8.5+ can do `sntrup761x25519-sha512@openssh.com`, but an explicit `KexAlgorithms` line in `sshd_config`
overrides the defaults. Check a host from the client, with a fresh connection (`sshd -T` on the host reads
the file, not the running daemon, so it can pass while the live sshd still refuses):
```bash
ssh -S none -o KexAlgorithms=sntrup761x25519-sha512@openssh.com -i "$KEY" root@"$VM" true && echo HYBRID_OK
```
**Checked 2026-12-05 from the operator desktop (OpenSSH 9.6p1 client):** `10.0.0.16` and `10.0.0.29`
(the `verify_deploy_parity.sh` defaults) run OpenSSH 8.9p1 and **refuse a hybrid-only handshake**
(`no matching key exchange method found`). Their offer is `curve25519-sha256@libssh.org, ecdh-sha2-nistp256,
diffie-hellman-group-exchange-sha256, diffie-hellman-group14-sha1, diffie-hellman-group16-sha512,
diffie-hellman-group18-sha512`. The cause is not the OpenSSH version (8.9p1 supports
`sntrup761x25519-sha512@openssh.com`): a sibling VM built from the same image has an explicit
`KexAlgorithms` line in `/etc/ssh/sshd_config` with exactly that list. Login to .16 and .29 was not
possible (key not authorized on those VMs), so their own config file was not read. `10.0.0.50` and
`10.0.0.96` had no route. Until a host is fixed, `deploy-skills` refuses it. Fix, as root on the host. An
already-open session survives a broken sshd and proves nothing, so arm an automatic revert first and
cancel it only after a new connection works (applied this way to the wiki VM `10.0.0.59` on 2026-12-05):
```bash
grep -n '^KexAlgorithms' /etc/ssh/sshd_config          # the pinned list; no output means nothing is pinned
cp -p /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-pqkex
systemd-run --unit=pqkex-autorevert --on-active=180 /bin/sh -c \
  'cp -p /etc/ssh/sshd_config.bak-pqkex /etc/ssh/sshd_config && systemctl reload ssh'
sed -i 's/^KexAlgorithms /KexAlgorithms sntrup761x25519-sha512@openssh.com,/' /etc/ssh/sshd_config
sshd -t && systemctl reload ssh
# from the client, a NEW connection: run the HYBRID_OK check above, then on the host:
systemctl stop pqkex-autorevert.timer
```
On a host where sshd is socket-activated (`systemctl is-active ssh.socket` says active), do not use this
recipe as written: `reload ssh` behaves differently there.

`GCS_ALLOW_CLASSICAL_KEX=1` skips the enforcement and warns; use it only to reach a host in order to
upgrade it. Other SSH paths (`scripts/verify_deploy_parity.sh`, the manual `ssh root@...` commands in this
file) use whatever your ssh client negotiates, which is hybrid only if the host offers it (see above). To
force it everywhere, add `KexAlgorithms` for these hosts to `~/.ssh/config`.

**Ed25519 operator key (`~/.ssh/id_ed25519_phenome`).** Quantum-breakable in principle, and kept on
purpose: OpenSSH has no post-quantum signature key type to move to yet. A signature key cannot be attacked
retroactively the way recorded key exchanges can, so the hybrid exchange above is the part that matters
today. Revisit when OpenSSH ships a post-quantum key type.
