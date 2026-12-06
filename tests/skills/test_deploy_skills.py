import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEPLOY = REPO / "provision" / "bin" / "deploy-skills"

def _run(dest: Path):
    return subprocess.run([str(DEPLOY), "--dest", str(dest)],
                          capture_output=True, text=True, check=True).stdout

def test_deploy_is_idempotent(tmp_path):
    first = _run(tmp_path / "skills")
    second = _run(tmp_path / "skills")
    # rsync -i marks sent files with a leading '>f'; a clean second run sends nothing.
    assert any(line.startswith(">f") for line in first.splitlines()), "first run copied nothing"
    assert not any(line.startswith(">f") for line in second.splitlines()), \
        f"second run not idempotent:\n{second}"

def test_deployed_tree_matches_source(tmp_path):
    dest = tmp_path / "skills"
    _run(dest)
    assert (dest / "replicate" / "SKILL.md").is_file()


# --- remote path: hybrid post-quantum key exchange is enforced (stubbed ssh/rsync, no network) ---

import os
import stat

import pytest

HYBRID = ["mlkem768x25519-sha256", "sntrup761x25519-sha512", "sntrup761x25519-sha512@openssh.com"]
CLASSICAL = ["curve25519-sha256", "ecdh-sha2-nistp256", "diffie-hellman-group14-sha256"]

SSH_STUB = """#!/usr/bin/env bash
if [ "$1" = "-Q" ]; then printf '%s' "$STUB_KEX"; exit 0; fi
printf 'ssh %s\\n' "$*" >> "$STUB_LOG"
echo /home/cs-gated
"""
RSYNC_STUB = """#!/usr/bin/env bash
printf 'rsync %s\\n' "$*" >> "$STUB_LOG"
"""


def _remote(tmp_path, kex, **extra_env):
    """Run deploy-skills on its remote path against stub ssh/rsync; return (proc, logged calls)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("ssh", SSH_STUB), ("rsync", RSYNC_STUB)):
        f = bindir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"
    base = {k: v for k, v in os.environ.items() if k != "GCS_ALLOW_CLASSICAL_KEX"}
    env = {**base, "PATH": f"{bindir}:{os.environ['PATH']}", "STUB_LOG": str(log),
           "STUB_KEX": "".join(k + "\n" for k in kex), "GCS_BOX": "box.invalid",
           "GCS_KEY": "/nonexistent/key", **extra_env}
    proc = subprocess.run([str(DEPLOY)], capture_output=True, text=True, env=env)
    calls = log.read_text().splitlines() if log.exists() else []
    return proc, calls


def _kex_option(call: str) -> list[str]:
    opts = [tok for tok in call.split() if tok.startswith("KexAlgorithms=")]
    assert len(opts) == 1, f"expected exactly one KexAlgorithms option in: {call}"
    return opts[0].removeprefix("KexAlgorithms=").split(",")


@pytest.mark.parametrize("offered", [HYBRID, HYBRID[2:]], ids=["openssh-9.9+", "openssh-8.5..9.8"])
def test_remote_deploy_offers_only_hybrid_pq_kex(tmp_path, offered):
    proc, calls = _remote(tmp_path, CLASSICAL[:1] + offered + CLASSICAL[1:])
    assert proc.returncode == 0, proc.stderr
    # every connection to the box: getent lookup, rsync transport, chown
    assert [c.split()[0] for c in calls] == ["ssh", "rsync", "ssh"]
    for call in calls:
        assert _kex_option(call) == offered, call
        assert " -S none " in call, f"connection sharing not disabled: {call}"


def test_remote_deploy_fails_closed_without_hybrid_kex(tmp_path):
    proc, calls = _remote(tmp_path, CLASSICAL)
    assert proc.returncode != 0
    assert "post-quantum" in proc.stderr
    assert calls == [], f"connected to the box despite no hybrid kex: {calls}"


def test_classical_kex_override_warns_and_connects(tmp_path):
    proc, calls = _remote(tmp_path, CLASSICAL, GCS_ALLOW_CLASSICAL_KEX="1")
    assert proc.returncode == 0, proc.stderr
    assert "WARNING" in proc.stderr
    assert len(calls) == 3
    assert not any("KexAlgorithms" in c for c in calls)
