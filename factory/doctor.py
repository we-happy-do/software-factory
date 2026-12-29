"""L4 runtime diagnostics for `factory.cli doctor`."""

from __future__ import annotations

import json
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
        {"name": "python", "ok": vi >= (3, 10), "detail": f"Python {vi.major}.{vi.minor}.{vi.micro}"}
    ]
    try:
        gp = run_subprocess(["git", "--version"], capture_output=True, text=True, check=False, timeout=10)
        checks.append(
            {
                "name": "git",
                "ok": gp.returncode == 0,
                "detail": (gp.stdout or gp.stderr).strip() or f"rc={gp.returncode}",
            }
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        checks.append({"name": "git", "ok": False, "detail": str(exc)})

    any_ui_evidence, csr_homes, runner_type, repo_configs = False, [], "paseo", []
    try:
        user_cfg = _resolve_user_config(raw_config)
        ex_raw = json.loads(repo_registry.DEFAULT_EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
        user_raw = json.loads(user_cfg.read_text(encoding="utf-8")) if user_cfg.is_file() else {}
        if (
            not isinstance(ex_raw, dict)
            or not isinstance(user_raw, dict)
            or not isinstance(ex_raw.get("repos") or {}, dict)
            or not isinstance(user_raw.get("repos") or {}, dict)
        ):
            raise repo_registry.ConfigError("Config files and 'repos' sections must be JSON objects")
        repo_names = sorted(set(ex_raw.get("repos") or {}) | set(user_raw.get("repos") or {}))
        if not repo_names:
            raise repo_registry.ConfigError("No repositories configured in config")
        for name in repo_names:
            rcfg = repo_registry.load_repo_config(name, user_config_path=user_cfg)
            repo_configs.append(rcfg)
            any_ui_evidence = any_ui_evidence or bool(rcfg.ui_evidence is not None and rcfg.commands.get("ui_evidence"))
            runner_type = rcfg.runner.type or runner_type
            ch = Path(rcfg.csr_home).expanduser().resolve()
            if ch not in csr_homes:
                csr_homes.append(ch)
        checks.append({"name": "config", "ok": True, "detail": f"Validated {len(repo_names)} repo configs"})
    except (repo_registry.ConfigError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})

    config_ok, runner = bool(checks[-1]["ok"]), None
    for name, attr, pargs, kw in (
        ("gh_auth", "check_auth_health", (), {"require_gist_push": any_ui_evidence}),
        ("paseo_daemon", "check_daemon_health", (), {}),
        ("paseo_config", "check_runner_configs", (repo_configs,), {}),
    ):
        if name == "paseo_config" and not (config_ok and checks[-1]["ok"]):
            checks.append({"name": name, "ok": False, "detail": "Skipped: config or paseo_daemon unhealthy"})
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
            ok, detail = probe(*pargs, **kw) if callable(probe) else (False, f"Adapter lacks health check for {name}")
        except (SCMError, RunnerError) as exc:
            ok, detail = False, str(exc)
        checks.append({"name": name, "ok": ok, "detail": detail})

    missing = [str(p) for p in csr_homes if not p.is_dir()]
    csr_ok = bool(csr_homes) and not missing
    checks.append(
        {
            "name": "csr_home",
            "ok": csr_ok,
            "detail": (
                "No CSR home configured (config invalid)"
                if not csr_homes
                else (
                    f"CSR home ready: {', '.join(str(p) for p in csr_homes)}"
                    if csr_ok
                    else f"Missing CSR home: {', '.join(missing)}"
                )
            ),
        }
    )
    all_ok = all(bool(c["ok"]) for c in checks)
    return (0 if all_ok else 1), {"ok": all_ok, "checks": checks}
