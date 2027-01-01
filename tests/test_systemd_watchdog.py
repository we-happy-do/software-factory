"""Offline unit-file validation and isolated CLI tests for systemd watchdog units."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory import cli, models
from factory.states import State
from factory.store import RunStore

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSTEMD_DIR = REPO_ROOT / "scripts" / "systemd"
SERVICE_NAME = "software-factory-watchdog.service"
TIMER_NAME = "software-factory-watchdog.timer"
SERVICE_PATH = SYSTEMD_DIR / SERVICE_NAME
TIMER_PATH = SYSTEMD_DIR / TIMER_NAME

_EXPECTED_EXEC = "/usr/bin/env software-factory watchdog --all"
_SHELL_WRAPPERS = {"sh", "bash", "zsh", "dash", "ksh"}
_SHELL_VAR_RE = re.compile(r"\$[A-Za-z_{]")
_TILDE_RE = re.compile(r"(?:^|[:=\s])~(?:/|$|:|\s)")


def parse_systemd_unit(text: str) -> dict[str, list[tuple[str, str]]]:
    """Parse a systemd unit file preserving duplicate keys per section."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current: str | None = None
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            if not line.endswith("]") or len(line) <= 2:
                raise ValueError(f"Line {lineno}: malformed section header: {raw!r}")
            current = line[1:-1].strip()
            if not current:
                raise ValueError(f"Line {lineno}: empty section header")
            sections.setdefault(current, [])
            continue
        if current is None:
            raise ValueError(f"Line {lineno}: key-value entry outside [Section]: {raw!r}")
        if "=" not in line:
            raise ValueError(f"Line {lineno}: malformed assignment: {raw!r}")
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Line {lineno}: empty key in assignment: {raw!r}")
        sections[current].append((key, value.strip()))
    return sections


def _values(section: list[tuple[str, str]], key: str) -> list[str]:
    return [v for k, v in section if k == key]


def _validate_service(
    sections: dict[str, list[tuple[str, str]]], violations: list[str]
) -> None:
    unit_sec = sections.get("Unit", [])
    if not any(v for v in _values(unit_sec, "Description")):
        violations.append("service [Unit] 缺少非空 Description")
    if "Install" in sections:
        violations.append("service 不得包含 [Install] 段（由同名 timer 触发）")
    svc = sections.get("Service")
    if svc is None:
        violations.append("service 缺少 [Service] 段")
        return
    if _values(svc, "Type") != ["oneshot"]:
        violations.append("service [Service] 必须设置 Type=oneshot")
    if _values(svc, "KillMode") != ["process"]:
        violations.append("service [Service] 必须设置 KillMode=process（避免 oneshot 退出终止接力 supervisor）")
    if _values(svc, "Restart"):
        violations.append("service [Service] 不得设置 Restart=")

    exec_vals = _values(svc, "ExecStart")
    if len(exec_vals) != 1:
        violations.append("service [Service] 必须定义唯一的 ExecStart=")
    else:
        exec_raw = exec_vals[0]
        tokens = shlex.split(exec_raw)
        if not tokens or not tokens[0].startswith("/"):
            violations.append("ExecStart 必须使用绝对路径可执行文件")
        elif Path(tokens[0]).name in _SHELL_WRAPPERS:
            violations.append("ExecStart 严禁使用交互式/包装 shell（如 bash/sh）")
        if _TILDE_RE.search(exec_raw):
            violations.append("ExecStart 严禁使用 ~ 展开语法")
        if exec_raw != _EXPECTED_EXEC:
            violations.append(f"ExecStart 必须为 {_EXPECTED_EXEC!r}，实际为 {exec_raw!r}")

    for key, expected in (
        ("StandardOutput", "journal"),
        ("StandardError", "journal"),
        ("SyslogIdentifier", "software-factory-watchdog"),
    ):
        if _values(svc, key) != [expected]:
            violations.append(f"service [Service] 必须设置 {key}={expected}")

    env_map: dict[str, str] = {}
    for raw_env in _values(svc, "Environment"):
        cleaned = raw_env.strip().strip('"').strip("'")
        if "=" not in cleaned:
            violations.append(f"Environment 条目格式非法: {raw_env!r}")
            continue
        ek, ev = cleaned.split("=", 1)
        if _TILDE_RE.search(ev) or _SHELL_VAR_RE.search(ev):
            violations.append(f"Environment={ek} 严禁使用 ~ 或 $VAR shell 展开语法: {ev!r}")
        env_map[ek] = ev

    if "PYTHONPATH" in env_map:
        violations.append("Environment 不得设置 PYTHONPATH")
    path_parts = env_map.get("PATH", "").split(":")
    for req_dir in ("%h/.local/bin", "/usr/local/bin", "/usr/bin"):
        if req_dir not in path_parts:
            violations.append(f"Environment PATH 缺少必需目录: {req_dir}")


def _validate_timer(
    sections: dict[str, list[tuple[str, str]]],
    service_name: str,
    violations: list[str],
) -> None:
    unit_sec = sections.get("Unit", [])
    if not any(v for v in _values(unit_sec, "Description")):
        violations.append("timer [Unit] 缺少非空 Description")
    timer = sections.get("Timer")
    if timer is None:
        violations.append("timer 缺少 [Timer] 段")
    else:
        for key, expected in (
            ("OnStartupSec", "2min"),
            ("OnUnitActiveSec", "5min"),
            ("AccuracySec", "1min"),
            ("Unit", service_name),
        ):
            if _values(timer, key) != [expected]:
                violations.append(f"timer [Timer] 必须设置 {key}={expected}")
        if _values(timer, "OnBootSec"):
            violations.append("timer [Timer] 禁止使用 OnBootSec=（用户级应使用 OnStartupSec=）")
        if _values(timer, "Persistent") and not _values(timer, "OnCalendar"):
            violations.append("timer [Timer] 禁止在无 OnCalendar= 时使用 Persistent=")
    install = sections.get("Install")
    if install is None or _values(install, "WantedBy") != ["timers.target"]:
        violations.append("timer [Install] 必须设置 WantedBy=timers.target")


def validate_watchdog_units(
    service_text: str,
    timer_text: str,
    *,
    service_name: str = SERVICE_NAME,
    timer_name: str = TIMER_NAME,
) -> list[str]:
    """Validate paired systemd service and timer unit contents; return violations."""
    violations: list[str] = []
    svc_p, tmr_p = Path(service_name), Path(timer_name)
    if svc_p.suffix != ".service" or tmr_p.suffix != ".timer":
        violations.append("单元文件后缀必须分别为 .service 与 .timer")
    if svc_p.stem != tmr_p.stem:
        violations.append(f"service 与 timer 主文件名不一致: {svc_p.stem!r} != {tmr_p.stem!r}")

    try:
        svc_sections = parse_systemd_unit(service_text)
    except ValueError as exc:
        violations.append(f"service 解析失败: {exc}")
        svc_sections = None

    try:
        tmr_sections = parse_systemd_unit(timer_text)
    except ValueError as exc:
        violations.append(f"timer 解析失败: {exc}")
        tmr_sections = None

    if svc_sections is not None:
        _validate_service(svc_sections, violations)
    if tmr_sections is not None:
        _validate_timer(tmr_sections, service_name, violations)
    return violations


def _probe_systemd_analyze_missing_flags(
    required_flags: tuple[str, ...], *, run_fn=subprocess.run
) -> list[str] | None:
    """Return required flags missing from `systemd-analyze --help`, or None on probe error."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "LANG": "C"}
    try:
        proc = run_fn(["systemd-analyze", "--help"], env=env, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    help_text = f"{proc.stdout}\n{proc.stderr}"
    return [flag for flag in required_flags if flag not in help_text]


def _make_isolated_run(repo_root: Path, run_id: str, state: State) -> RunStore:
    run_dir = repo_root / ".factory" / "runs" / run_id
    store = RunStore(run_dir)
    store.ensure_layout()
    ts = "2026-12-29T00:00:00Z"
    store.save_intake(
        models.IntakeSpec(
            run_id=run_id,
            created_at=ts,
            source=models.IntakeSource(type="conversation"),
            target_repo=models.TargetRepoRef(name=repo_root.name, root=str(repo_root), base_branch="main"),
            title=f"Isolated {run_id}",
            summary="Offline systemd watchdog fixture",
            design=models.DesignRef(spec_path=str(run_dir / "design.md"), frozen=True),
        )
    )
    store.save_state(
        models.RunState(
            run_id=run_id,
            repo_name=repo_root.name,
            state=state,
            created_at=ts,
            updated_at=ts,
            base_branch="main",
        )
    )
    return store


class TestSystemdWatchdogUnits(unittest.TestCase):
    def test_unit_files_exist_paired_and_pass_structural_validation(self) -> None:
        for path in (SERVICE_PATH, TIMER_PATH):
            self.assertTrue(path.is_file(), f"Missing unit file: {path}")
            self.assertFalse(os.access(path, os.X_OK), f"Unit file must not be executable: {path}")
        violations = validate_watchdog_units(
            SERVICE_PATH.read_text(encoding="utf-8"),
            TIMER_PATH.read_text(encoding="utf-8"),
        )
        self.assertEqual(violations, [])

    def test_validator_rejects_adversarial_unit_mutations(self) -> None:
        base_svc = SERVICE_PATH.read_text(encoding="utf-8")
        base_tmr = TIMER_PATH.read_text(encoding="utf-8")
        cases = [
            ("OnBootSec replaces OnStartupSec", base_svc, base_tmr.replace("OnStartupSec=2min", "OnBootSec=2min"), "OnBootSec"),
            ("mismatched Unit=", base_svc, base_tmr.replace(f"Unit={SERVICE_NAME}", "Unit=other.service"), "Unit="),
            ("Type=simple", base_svc.replace("Type=oneshot", "Type=simple"), base_tmr, "Type=oneshot"),
            ("missing KillMode=process", base_svc.replace("KillMode=process\n", ""), base_tmr, "KillMode=process"),
            ("KillMode=control-group", base_svc.replace("KillMode=process", "KillMode=control-group"), base_tmr, "KillMode=process"),
            ("Install in service", base_svc + "\n[Install]\nWantedBy=default.target\n", base_tmr, "[Install]"),
            ("bash -lc wrapper", base_svc.replace(_EXPECTED_EXEC, "/bin/bash -lc 'python3 -m factory.cli watchdog --all'"), base_tmr, "shell"),
            ("$PATH expansion", base_svc.replace("PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin", "PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"), base_tmr, "shell 展开"),
            ("tilde in PYTHONPATH", base_svc + "\nEnvironment=PYTHONPATH=~/code/software-factory", base_tmr, "shell 展开"),
            ("Persistent without OnCalendar", base_svc, base_tmr.replace("AccuracySec=1min", "AccuracySec=1min\nPersistent=true"), "Persistent"),
            ("missing StandardOutput=journal", base_svc.replace("StandardOutput=journal\n", ""), base_tmr, "StandardOutput=journal"),
            ("missing StandardError=journal", base_svc.replace("StandardError=journal\n", ""), base_tmr, "StandardError=journal"),
        ]
        for label, svc_text, tmr_text, expected_substr in cases:
            with self.subTest(case=label):
                violations = validate_watchdog_units(svc_text, tmr_text)
                self.assertTrue(
                    any(expected_substr in v for v in violations),
                    f"Expected violation containing {expected_substr!r} for {label}, got {violations!r}",
                )

    def test_execstart_matches_cli_parser_and_runs_cleanly_on_isolated_fixtures(self) -> None:
        svc_sections = parse_systemd_unit(SERVICE_PATH.read_text(encoding="utf-8"))
        exec_raw = _values(svc_sections["Service"], "ExecStart")[0]
        tokens = shlex.split(exec_raw)
        self.assertEqual(tokens[:2], ["/usr/bin/env", "software-factory"])
        cli_args = tokens[2:]
        parsed = cli.build_parser().parse_args(cli_args)
        self.assertEqual(parsed.command, "watchdog")
        self.assertTrue(parsed.all)
        self.assertIsNone(parsed.repo)
        self.assertFalse(parsed.dry_run)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "demo-repo"
            repo_dir.mkdir()
            dead_store = _make_isolated_run(repo_dir, "run-dead", State.IMPLEMENTING)
            _make_isolated_run(repo_dir, "run-frozen", State.DESIGN_FROZEN)

            cfg_path = tmp_path / "repos.json"
            cfg_path.write_text(
                json.dumps({"version": 1, "repos": {"demo": {"root": str(repo_dir)}}}),
                encoding="utf-8",
            )
            launcher = tmp_path / ".local/bin/software-factory"
            launcher.parent.mkdir(parents=True)
            launcher.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(REPO_ROOT)!r})\n"
                                "from factory.cli import main\nraise SystemExit(main())\n")
            launcher.chmod(0o755)
            env = {
                "PATH": f"{launcher.parent}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "FACTORY_TEST_STUB_MODE": "1",
                "LC_ALL": "C",
                "LANG": "C",
            }
            proc = subprocess.run(
                [*tokens, "--config", str(cfg_path), "--dry-run"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["scanned"], 2)
            self.assertEqual(len(payload["escalated"]), 1)
            self.assertEqual(payload["errors"], [])
            self.assertEqual(dead_store.load_state().state, State.IMPLEMENTING)

            missing_cfg = tmp_path / "repos-missing.json"
            missing_cfg.write_text(
                json.dumps({"version": 1, "repos": {"missing": {"root": str(tmp_path / "no-such-repo")}}}),
                encoding="utf-8",
            )
            proc_missing = subprocess.run(
                [*tokens, "--config", str(missing_cfg)],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_missing.returncode, 0, proc_missing.stderr)
            missing_payload = json.loads(proc_missing.stdout)
            self.assertTrue(missing_payload["ok"])
            self.assertEqual(len(missing_payload["errors"]), 1)

    def test_systemd_analyze_flag_probe_detects_missing_flags(self) -> None:
        required = ("--user", "--man", "--generators", "--recursive-errors")
        ok_proc = subprocess.CompletedProcess(["systemd-analyze", "--help"], 0, "  --user\n  --man\n  --generators\n  --recursive-errors=MODE\n", "")
        self.assertEqual(_probe_systemd_analyze_missing_flags(required, run_fn=lambda *a, **kw: ok_proc), [])
        old_proc = subprocess.CompletedProcess(["systemd-analyze", "--help"], 0, "  --user\n  --man\n  --generators\n", "")
        self.assertEqual(_probe_systemd_analyze_missing_flags(required, run_fn=lambda *a, **kw: old_proc), ["--recursive-errors"])
        err_proc = subprocess.CompletedProcess(["systemd-analyze", "--help"], 1, "", "failed")
        self.assertIsNone(_probe_systemd_analyze_missing_flags(required, run_fn=lambda *a, **kw: err_proc))

    def test_offline_systemd_analyze_verify_when_available(self) -> None:
        if shutil.which("systemd-analyze") is None or not os.access("/usr/bin/env", os.X_OK):
            self.skipTest("systemd-analyze or /usr/bin/env not available")
        missing_flags = _probe_systemd_analyze_missing_flags(("--user", "--man", "--generators", "--recursive-errors"))
        if missing_flags is None or missing_flags:
            self.skipTest(f"systemd-analyze does not support required flags: {missing_flags}")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tmp_svc, tmp_tmr = tmp_path / SERVICE_NAME, tmp_path / TIMER_NAME
            shutil.copy2(SERVICE_PATH, tmp_svc)
            shutil.copy2(TIMER_PATH, tmp_tmr)
            runtime_dir = tmp_path / "runtime"
            runtime_dir.mkdir(mode=0o700)
            os.chmod(runtime_dir, 0o700)
            (tmp_path / "cfg").mkdir()
            (tmp_path / "data").mkdir()
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(tmp_path),
                "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
                "XDG_DATA_HOME": str(tmp_path / "data"),
                "XDG_RUNTIME_DIR": str(runtime_dir),
                "LC_ALL": "C",
                "LANG": "C",
            }
            base_cmd = [
                "systemd-analyze", "verify", "--user",
                "--man=no", "--generators=no", "--recursive-errors=no",
            ]
            ok_proc = subprocess.run(
                [*base_cmd, str(tmp_svc), str(tmp_tmr)],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            self.assertEqual(ok_proc.stdout, "")
            self.assertEqual(ok_proc.stderr, "")

            broken_tmr = tmp_path / "broken.timer"
            broken_tmr.write_text(
                "[Unit]\nDescription=Broken\n\n[Timer]\nOnStartupSec=not-a-duration\n",
                encoding="utf-8",
            )
            bad_proc = subprocess.run(
                [*base_cmd, str(broken_tmr)],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)

    def test_runbook_covers_required_topics_and_valid_cli_commands(self) -> None:
        runbook_path = SYSTEMD_DIR / "README.md"
        self.assertTrue(runbook_path.is_file(), f"缺少操作手册: {runbook_path}")
        text = runbook_path.read_text(encoding="utf-8")

        required_tokens = (
            SERVICE_NAME,
            TIMER_NAME,
            "3.10",
            "PYTHONPATH",
            "~/.config/software-factory/repos.json",
            "--config",
            "PATH",
            "paseo",
            f"systemctl --user edit {SERVICE_NAME}",
            "--all --dry-run",
            "crontab",
            "~/.config/systemd/user",
            "cp -i",
            "systemctl --user daemon-reload",
            f"systemctl --user enable --now {TIMER_NAME}",
            "OnStartupSec=2min",
            "OnUnitActiveSec=5min",
            "AccuracySec=1min",
            "systemctl --user status",
            "systemctl --user list-timers",
            f"journalctl --user -u {SERVICE_NAME}",
            "errors",
            f"systemctl --user disable --now {TIMER_NAME}",
            "linger",
            "cron",
        )
        missing = [tok for tok in required_tokens if tok not in text]
        self.assertEqual(missing, [], f"操作手册缺少必需项: {missing}")

        topic_patterns = {
            "systemd 环境不展开 ~ 或 $PATH": r"不展开|不会展开",
            "用户管理器已运行超 2 分钟可能立即触发": r"2\s*分钟.*立即触发|立即触发",
            "退出码 0 仍需检查 errors": r"退出码.*0.*errors|errors.*列表",
            "卸载移除单元文件": r"rm\s+.*software-factory-watchdog",
            "保留覆盖目录并提示核对后仅移除新增文件": r"software-factory-watchdog\.service\.d",
            "非预演巡检熔断后可能派发其他就绪任务": r"接力|派发.*就绪|队列调度",
            "不会代为恢复行为边界": r"不会.*恢复|不.*代为.*resume",
            "无人登录开机不保证运行": r"无人登录|未启动",
        }
        self.assertNotIn("rm -rf ~/.config/systemd/user/software-factory-watchdog.service.d", text)
        self.assertRegex(text, r"保留.*覆盖目录|仅移除.*新增|核对.*仅.*移除", "操作手册应提示保留覆盖目录并仅移除本次新增文件")
        for topic, pattern in topic_patterns.items():
            self.assertRegex(text, pattern, f"操作手册缺少主题说明: {topic}")

        cli_re = re.compile(r"(?:python3\s+-m\s+factory\.cli|software-factory)\s+(?=watchdog\s+--)([^\n`|;&>#)）]*)")
        invocations = [shlex.split(m.group(1)) for m in cli_re.finditer(text)]
        self.assertGreaterEqual(len(invocations), 2, "操作手册应包含至少 2 条 watchdog 示例命令")
        parser = cli.build_parser()
        for argv in invocations:
            with self.subTest(cli_argv=argv):
                self.assertTrue(argv, "检测到空的 factory.cli 调用")
                parsed = parser.parse_args(argv)
                self.assertTrue(parsed.command)

    def test_wiki_readme_and_skill_reference_managed_units_without_conflict(self) -> None:
        doc_paths = {
            "README.md": REPO_ROOT / "README.md",
            "docs/wiki/verification-and-ci.md": REPO_ROOT / "docs" / "wiki" / "verification-and-ci.md",
            "skills/factory-deliver/SKILL.md": REPO_ROOT / "skills" / "factory-deliver" / "SKILL.md",
        }
        for label, path in doc_paths.items():
            with self.subTest(doc=label):
                text = path.read_text(encoding="utf-8")
                for required in (
                    "scripts/systemd/README.md",
                    f"scripts/systemd/{SERVICE_NAME}",
                    f"scripts/systemd/{TIMER_NAME}",
                ):
                    self.assertIn(required, text, f"{label} 缺少受管单元/手册引用: {required}")
                for forbidden in ("OnBootSec=", "[Service]", "[Timer]"):
                    self.assertNotIn(forbidden, text, f"{label} 不应包含冲突或重复内嵌单元片段: {forbidden}")

        for label in ("docs/wiki/verification-and-ci.md", "skills/factory-deliver/SKILL.md"):
            with self.subTest(cron_fallback=label):
                text = doc_paths[label].read_text(encoding="utf-8")
                self.assertIn("cron", text, f"{label} 应保留非 systemd 的 cron 可选说明")


if __name__ == "__main__":
    unittest.main()
