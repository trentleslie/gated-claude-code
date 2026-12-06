---
title: "Probe the real hosts before merging a fail-closed SSH client policy: sshd version is not capability"
date: 2026-12-05
category: best-practices
module: provision
problem_type: best_practice
component: tooling
severity: medium
applies_when:
  - Adding a client-side restriction (KexAlgorithms, Ciphers, MACs, HostKeyAlgorithms) to a deploy or ops script that fails closed
  - An audit finding says "ensure OpenSSH N+ on the hosts" and the remediation is written without logging in to a host
  - Deciding whether a host supports an algorithm from its version banner
  - Changing sshd_config on a remote VM that has no console fallback
symptoms:
  - "deploy-skills merged with hybrid-only KexAlgorithms; the first host probe afterwards returned 'no matching key exchange method found'"
  - "Hosts on OpenSSH 8.9p1 refused sntrup761x25519-sha512@openssh.com although 8.9p1 supports it"
  - "A ControlMaster connection opened earlier would have let the deploy succeed over a classical exchange with no warning"
root_cause: missing_workflow_step
resolution_type: workflow_improvement
related_components: [documentation, development_workflow]
tags: [ssh, kexalgorithms, post-quantum, sntrup761, fail-closed, controlmaster, sshd-config, auto-revert, deploy-skills, quantum-readiness]
---

# Probe the real hosts before merging a fail-closed SSH client policy: sshd version is not capability

## Context

A quantum-readiness audit flagged the Ed25519 root SSH access in `provision/bin/deploy-skills` and asked
for OpenSSH 9.0+ on the hosts so the hybrid post-quantum key exchange would be used. The remediation
(PR #28) made the script offer only hybrid exchanges, so a host without them fails the handshake instead
of silently downgrading.

That change was written, tested against stub `ssh`/`rsync` binaries, reviewed and merged without probing
a single live host. The first probe came afterwards and showed the policy would refuse the VMs it exists
to deploy to:

- `10.0.0.16` and `10.0.0.29` (the `verify_deploy_parity.sh` defaults) answered a hybrid-only handshake
  with `no matching key exchange method found`.
- Both run OpenSSH 8.9p1, which supports `sntrup761x25519-sha512@openssh.com`. A Lightsail host on the
  same 8.9p1 negotiated it on a default connection.
- The difference is the VM image. A sibling VM from the same image (`10.0.0.59`) has an explicit
  `KexAlgorithms` line in `/etc/ssh/sshd_config` listing six classical algorithms, and .16/.29 offer
  exactly that list. Their own config was not read (the operator key is not authorized on them), so for
  those two hosts the cause is inferred from the matching offer.

The audit's "OpenSSH 9.0+" framing pointed at the wrong variable. Nothing was broken in production,
because no deploy ran between the merge and the probe, but the order was backwards.

## Guidance

**1. Probe from the client before writing the policy, and again before merging it.** One command per
host answers the only question that matters, which is what the running sshd will negotiate:

```bash
ssh -S none -o BatchMode=yes -o KexAlgorithms=sntrup761x25519-sha512@openssh.com root@"$VM" true \
  && echo HYBRID_OK
# on refusal, ssh prints the host's actual list: "Their offer: curve25519-sha256@libssh.org,..."
```

The handshake happens before authentication, so this works even on a host where your key is not
authorized. A refusal there is still an answer.

**2. Do not infer capability from the version banner.** `sshd_config` can pin `KexAlgorithms` (or
`Ciphers`, `MACs`) to a list that removes what the version supports. Two hosts with the same banner can
differ. `sshd -T` on the host is also not proof: it parses the file on disk, not the running daemon (see
Related).

**3. A client-side `KexAlgorithms` restriction needs `-S none`.** If the operator's `~/.ssh/config` uses
`ControlMaster`, a connection opened earlier is reused with whatever exchange it negotiated then, and the
option is a no-op. `deploy-skills` passes `-S none` on the enforced path, and the same arguments are
handed to `rsync -e`. Greptile caught this in review; the stub tests had not.

**4. Build the allowed list from what the local client supports.** Unknown names in `KexAlgorithms` are a
hard error on older clients, so intersect instead of hardcoding:

```bash
ssh -Q kex | grep -E '^(mlkem768x25519-sha256|sntrup761x25519-sha512(@openssh\.com)?)$' | paste -sd, -
```

Empty output means the client cannot do a hybrid exchange at all: exit before connecting.

**5. Fix a host's pinned list under an automatic revert.** An already-open session survives a broken
sshd, so "keep a second session open" proves nothing. Arm the revert first, cancel it only after a new
connection succeeds:

```bash
cp -p /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-pqkex
systemd-run --unit=pqkex-autorevert --on-active=180 /bin/sh -c \
  'cp -p /etc/ssh/sshd_config.bak-pqkex /etc/ssh/sshd_config && systemctl reload ssh'
sed -i 's/^KexAlgorithms /KexAlgorithms sntrup761x25519-sha512@openssh.com,/' /etc/ssh/sshd_config
sshd -t && systemctl reload ssh
# from the client: the HYBRID_OK probe above, on a NEW connection; then on the host:
systemctl stop pqkex-autorevert.timer
```

Prepending keeps the classical algorithms as fallbacks, so existing clients are unaffected. This was
applied to `10.0.0.59` on 2026-12-05 and verified with a hybrid-only connection. It assumes a plain
`ssh.service`; on a socket-activated sshd (`systemctl is-active ssh.socket` is active) reload behaves
differently, so check first.

## Why This Matters

A fail-closed control that has never met its target is an outage scheduled for the next person who runs
the script, and the error they get (`no matching key exchange method found`) points at their client
rather than at a line in the VM image. The stub tests proved the script builds the right arguments. They
could not prove any host would accept them, and the PR description said so, which is a weaker position
than having checked.

The pinned list also means every new VM from that image comes up classical-only. The VMs are ephemeral
and their IPs change, so fixing one host does not carry forward. Until the image changes, each new gated
VM needs guidance step 5 or `GCS_ALLOW_CLASSICAL_KEX=1`.

## When to Apply

- Before merging any script change that makes SSH, TLS or another handshake stricter and fail closed.
- When an audit finding names a minimum version as the remediation. Translate it into the behavior the
  version is supposed to give you, and test for the behavior.
- When a new gated VM is provisioned from the Phenome GCP image: run the probe before the first deploy.
- Before any remote `sshd_config` edit on a VM without console access.

## Examples

Version-based reasoning, which was wrong here:

```text
Host banner: OpenSSH_8.9p1  ->  "older than 9.0, needs an upgrade"      (wrong fix)
Host banner: OpenSSH_8.9p1  ->  "8.5+ supports sntrup, so it will work" (wrong prediction)
```

Behavior-based check, same two hosts with the same banner:

```text
lightsail   8.9p1  kex: algorithm: sntrup761x25519-sha512@openssh.com
10.0.0.16   8.9p1  no matching key exchange method found. Their offer: curve25519-sha256@libssh.org,
                   ecdh-sha2-nistp256,diffie-hellman-group-exchange-sha256,diffie-hellman-group14-sha1,...
```

After the one-line change on `10.0.0.59`, a default connection from an OpenSSH 9.6p1 client negotiated
`sntrup761x25519-sha512@openssh.com`.

## Related

- `provision/RUNBOOK.md`, "Transport crypto posture": the check results, the probe and the host fix.
- `docs/solutions/security/host-boundary-scope.md`: SSH hardening of the VMs is the separate operational
  task that doc defers; this is one piece of it.
- `docs/solutions/best-practices/runbook-verification-commands-are-security-checks-2026-11-11.md`: the
  same principle for runbook checks (falsifiable, fail closed).
- Operator vault, `docs/solutions/security-issues/ssh-hardening-config-silent-no-op-socket-activation-2026-08-04.md`:
  why `sshd -T` is not proof, the socket-activation trap, and the original dead-man revert procedure.
- PR #28 (the enforcement and the `-S none` fix).
