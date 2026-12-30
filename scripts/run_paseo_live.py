#!/usr/bin/env python3
"""Run Paseo LiveTests inside a single-layer bubblewrap sandbox without host $HOME."""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROVIDER = "acp-fixture"
DEFAULT_TEST_TARGET = "tests.test_paseo_workspace_integration.LiveTests"
_SYSTEM_RO_PATHS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc/alternatives",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/passwd",
    "/etc/group",
    "/etc/nsswitch.conf",
    "/etc/hosts",
)

_ACP_FIXTURE_SCRIPT = '''#!/usr/bin/env python3
"""Restricted local ACP JSON-RPC fixture for isolated Paseo LiveTests."""
import json
import re
import subprocess
import sys
from pathlib import Path

_SH_RE = re.compile(r"Run exactly once in the initial directory: sh (\\S+)")
_CMD_RE = re.compile(r"(\\(pwd -P && echo [^\\n]+\\) > \\S+\\.pwd && echo '\\{[^\\n]*\\}' > \\S+)")


def _reply(msg_id, result=None, error=None):
    payload = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result if result is not None else {}
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()


def _handle_prompt(text: str, cwd: str) -> str:
    if "Reply OK only" in text:
        return "OK"
    m_sh = _SH_RE.search(text)
    if m_sh:
        script = Path(m_sh.group(1)).resolve()
        if not str(script).startswith("/tmp/"):
            raise ValueError(f"Refused script outside /tmp: {script}")
        subprocess.run(["sh", str(script)], cwd=cwd, check=True)
        return "DONE"
    m_cmd = _CMD_RE.search(text)
    if m_cmd:
        subprocess.run(["sh", "-c", m_cmd.group(1)], cwd=cwd, check=True)
        return "DONE"
    raise ValueError("Prompt not permitted by restricted ACP fixture")


def main() -> int:
    sessions: dict[str, str] = {}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        mid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if mid is None:
            continue
        try:
            if method == "initialize":
                _reply(mid, {"protocolVersion": 1, "agentCapabilities": {}})
            elif method == "session/new":
                sid = f"s-{len(sessions) + 1}"
                sessions[sid] = str(params.get("cwd") or Path.cwd())
                _reply(mid, {"sessionId": sid})
            elif method == "session/prompt":
                sid = str(params.get("sessionId") or "")
                blocks = params.get("prompt") or []
                text = "\\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
                out = _handle_prompt(text, sessions.get(sid, str(Path.cwd())))
                _reply(mid, {"stopReason": "end_turn", "text": out})
            elif method == "session/cancel":
                _reply(mid, {})
            else:
                _reply(mid, error={"code": -32601, "message": f"Unsupported method: {method}"})
        except Exception as exc:
            _reply(mid, error={"code": -32000, "message": str(exc)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Paseo LiveTests in a single-layer bwrap sandbox without mounting host $HOME."
    )
    parser.add_argument("--provider", default=DEFAULT_PROVIDER, help="Dedicated provider ID inside the sandbox.")
    parser.add_argument("--test", default=DEFAULT_TEST_TARGET, help="unittest target to run inside the sandbox.")
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary sandbox directory after exit.")
    parser.add_argument("--dry-run", action="store_true", help="Print the bwrap command without executing it.")
    return parser


def prepare_sandbox_dir(sandbox_root: Path, *, provider: str = DEFAULT_PROVIDER) -> dict[str, Path]:
    layout = {
        "home": sandbox_root / "home",
        "paseo_home": sandbox_root / "paseo_home",
        "tmp": sandbox_root / "tmp",
        "bin": sandbox_root / "bin",
    }
    for directory in layout.values():
        directory.mkdir(parents=True, exist_ok=True)
    fixture = layout["bin"] / "acp-fixture"
    fixture.write_text(_ACP_FIXTURE_SCRIPT, encoding="utf-8")
    fixture.chmod(fixture.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    acp_cfg = {
        "provider": provider,
        "command": ["/sandbox/bin/acp-fixture"],
        "restricted": True,
    }
    (layout["paseo_home"] / "acp-fixture.json").write_text(
        json.dumps(acp_cfg, indent=2) + "\n", encoding="utf-8"
    )
    return layout


def build_bwrap_command(
    *,
    repo_root: Path,
    sandbox_root: Path,
    provider: str = DEFAULT_PROVIDER,
    test_target: str = DEFAULT_TEST_TARGET,
    bwrap_bin: str = "bwrap",
    python_bin: str = "/usr/bin/python3",
    host_home: Path | None = None,
) -> list[str]:
    repo_resolved = repo_root.resolve()
    sandbox_resolved = sandbox_root.resolve()
    home_resolved = (host_home or Path.home()).resolve()

    cmd: list[str] = [bwrap_bin]
    for sys_path in _SYSTEM_RO_PATHS:
        if Path(sys_path).exists():
            cmd.extend(["--ro-bind", sys_path, sys_path])
    cmd.extend([
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", Path("/", "tmp").as_posix(),
        "--ro-bind", str(repo_resolved), "/workspace",
        "--bind", str(sandbox_resolved), "/sandbox",
        "--chdir", "/workspace",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    ])
    env_vars = {
        "PATH": "/sandbox/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": "/sandbox/home",
        "PASEO_HOME": "/sandbox/paseo_home",
        "TMPDIR": "/sandbox/tmp",
        "PYTHONPATH": "/workspace",
        "FACTORY_PASEO_INTEGRATION": "1",
        "FACTORY_PASEO_SANDBOX": "disposable",
        "FACTORY_PASEO_TEST_PROVIDER": provider,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "LANG": "C",
    }
    for key, value in env_vars.items():
        cmd.extend(["--setenv", key, value])
    cmd.extend(["--", python_bin, "-W", "error", "-m", "unittest", test_target, "-v"])
    validate_isolation_args(cmd, host_home=home_resolved, repo_root=repo_resolved)
    return cmd


def validate_isolation_args(cmd: list[str], *, host_home: Path, repo_root: Path) -> None:
    required_flags = {"--unshare-net", "--clearenv"}
    missing = required_flags - set(cmd)
    if missing:
        raise ValueError(f"Missing required bwrap isolation flags: {sorted(missing)}")

    home_str = str(host_home.resolve())
    repo_str = str(repo_root.resolve())
    found_repo_ro = False
    i = 0
    while i < len(cmd):
        tok = cmd[i]
        if tok in {"--ro-bind", "--bind"} and i + 2 < len(cmd):
            src, dst = cmd[i + 1], cmd[i + 2]
            if tok == "--ro-bind" and src == repo_str and dst == "/workspace":
                found_repo_ro = True
            else:
                if src == home_str or dst == home_str:
                    raise ValueError(f"Host $HOME must not be mounted: {tok} {src} {dst}")
                if src.startswith(home_str + "/") and not src.startswith(repo_str):
                    raise ValueError(f"Host $HOME subpath must not be mounted: {src}")
                if any(part in src for part in ("/.paseo", "/.config", "/.env")):
                    raise ValueError(f"Sensitive host config must not be mounted: {src}")
            i += 3
            continue
        if tok == "--setenv" and i + 2 < len(cmd):
            key, val = cmd[i + 1], cmd[i + 2]
            if key in {"HOME", "PASEO_HOME", "TMPDIR"} and not val.startswith("/sandbox/"):
                raise ValueError(f"Isolated env {key} must point inside /sandbox/: {val}")
            i += 3
            continue
        i += 1
    if not found_repo_ro:
        raise ValueError(f"Repo root must be mounted read-only at /workspace: {repo_str}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        print("ERROR: bubblewrap (bwrap) not found in PATH", file=sys.stderr)
        return 2
    python_bin = shutil.which("python3") or sys.executable

    if args.keep_temp:
        sandbox_root = Path(tempfile.mkdtemp(prefix="sf-paseo-live-")).resolve()
        prepare_sandbox_dir(sandbox_root, provider=args.provider)
        cmd = build_bwrap_command(
            repo_root=REPO_ROOT,
            sandbox_root=sandbox_root,
            provider=args.provider,
            test_target=args.test,
            bwrap_bin=bwrap_bin,
            python_bin=python_bin,
        )
        if args.dry_run:
            print(shlex.join(cmd))
            print(f"# kept sandbox: {sandbox_root}")
            return 0
        rc = subprocess.run(cmd, check=False).returncode
        print(f"# kept sandbox: {sandbox_root}", file=sys.stderr)
        return rc

    with tempfile.TemporaryDirectory(prefix="sf-paseo-live-") as td:
        sandbox_root = Path(td).resolve()
        prepare_sandbox_dir(sandbox_root, provider=args.provider)
        cmd = build_bwrap_command(
            repo_root=REPO_ROOT,
            sandbox_root=sandbox_root,
            provider=args.provider,
            test_target=args.test,
            bwrap_bin=bwrap_bin,
            python_bin=python_bin,
        )
        if args.dry_run:
            print(shlex.join(cmd))
            return 0
        return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
