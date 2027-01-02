"""L4 runtime diagnostics for `factory.cli doctor`."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory import repo_registry
from factory.runner import RunnerError, create_runner
from factory.scm import SCMError, create_scm_adapter


def _resolve_user_config(raw_config: str | None) -> Path:
    if raw_config is None:
        return repo_registry.DEFAULT_USER_CONFIG_PATH
    path = Path(raw_config).expanduser().resolve()
    if not path.is_file():
        raise repo_registry.ConfigError(f"Config file not found: {path}")
    return path


def run_doctor(
    raw_config: str | None,
    *,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    scm_factory: Callable[[str], Any] = create_scm_adapter,
    runner_factory: Callable[[str], Any] = create_runner,
) -> tuple[int, dict[str, Any]]:
    """Run all 7 environment, config, auth, daemon, and CSR health checks."""
    vi = sys.version_info
    checks: list[dict[str, Any]] = [
        {
            "name": "python",
            "ok": vi >= (3, 10),
            "detail": f"Python {vi.major}.{vi.minor}.{vi.micro}",
        }
    ]
    try:
        gp = run_subprocess(
            ["git", "--version"], capture_output=True, text=True, check=False, timeout=10
        )
        checks.append(
            {
                "name": "git",
                "ok": gp.returncode == 0,
                "detail": (gp.stdout or gp.stderr).strip() or f"rc={gp.returncode}",
            }
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        checks.append({"name": "git", "ok": False, "detail": str(exc)})

    csr_homes, runner_type, repo_configs = [], "paseo", []
    try:
        user_cfg = _resolve_user_config(raw_config)
        _, registered = repo_registry.load_all_repo_configs(user_cfg)
        repo_configs = list(registered.values()) or [repo_registry.load_defaults_config(user_cfg)]
        for rcfg in repo_configs:
            runner_type = rcfg.runner.type or runner_type
            ch = Path(rcfg.csr_home).expanduser().resolve() if rcfg.csr_home.strip() else None
            if ch not in csr_homes:
                csr_homes.append(ch)
        checks.append(
            {"name": "config", "ok": True, "detail": f"Validated {len(registered)} repo configs"}
        )
    except (repo_registry.ConfigError, OSError, UnicodeDecodeError) as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})

    config_ok, runner = bool(checks[-1]["ok"]), None
    for name, attr, pargs, kw in (
        ("gh_auth", "check_auth_health", (), {}),
        ("paseo_daemon", "check_daemon_health", (), {}),
        ("paseo_config", "check_runner_configs", (repo_configs,), {}),
    ):
        if name == "paseo_config" and not (config_ok and checks[-1]["ok"]):
            checks.append(
                {"name": name, "ok": False, "detail": "Skipped: config or paseo_daemon unhealthy"}
            )
            continue
        try:
            target = (
                scm_factory("github")
                if name == "gh_auth"
                else (runner := runner_factory(runner_type))
                if name == "paseo_daemon"
                else runner
            )
            probe = getattr(target, attr, None)
            ok, detail = (
                probe(*pargs, **kw)
                if callable(probe)
                else (False, f"Adapter lacks health check for {name}")
            )
        except (SCMError, RunnerError) as exc:
            ok, detail = False, str(exc)
        checks.append({"name": name, "ok": ok, "detail": detail})

    missing = [str(p or "(unset)") for p in csr_homes if not p or not p.is_dir()]
    cli = shutil.which("code-swarm-review") if missing else None
    if not csr_homes:
        detail = "No CSR home configured (config invalid)"
    elif cli:
        detail = f"Using CSR CLI: {cli}"
    elif missing:
        detail = f"Missing CSR home: {', '.join(missing)} and code-swarm-review not on PATH"
    else:
        detail = f"CSR home ready: {', '.join(map(str, csr_homes))}"
    checks.append(
        {"name": "csr_home", "ok": bool(csr_homes) and (not missing or bool(cli)), "detail": detail}
    )
    all_ok = all(bool(c["ok"]) for c in checks)
    return (0 if all_ok else 1), {"ok": all_ok, "checks": checks}
