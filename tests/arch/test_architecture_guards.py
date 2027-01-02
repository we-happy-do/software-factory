"""Architecture & Skill Contract Guards (ARCH-001 through ARCH-009).

Every failure message includes `[ARCH-XXX]`, root cause, and actionable remediation path.
"""

from __future__ import annotations

import ast
import io
import json
import re
import sys
import tokenize
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FACTORY_DIR = REPO_ROOT / "factory"
CONFIG_EXAMPLE_PATH = REPO_ROOT / "config" / "repos.example.json"
SKILLS_DIR = REPO_ROOT / "skills"
BASELINE_PATH = Path(__file__).resolve().parent / "ratchet-baseline.json"

# 5-layer unidirectional DAG aligned with software-factory architecture spec (§4.1 & §4.2).
MODULE_LAYERS: dict[str, str] = {
    # L0: Root package, pure domain models, state enum/transitions, Runner & SCM Protocols
    "factory": "L0",
    "factory.model_base": "L0",
    "factory.config_models": "L0",
    "factory.models": "L0",
    "factory.runner_config": "L0",
    "factory.queue_models": "L0",
    "factory.states": "L0",
    "factory.runner.base": "L0",
    "factory.scm.base": "L0",
    # L1: Low-level boundaries & infrastructure (atomic IO/lock, config merge, git ops, cmd runner, notify)
    "factory.store": "L1",
    "factory.queue_store": "L1",
    "factory.repo_registry": "L1",
    "factory.overview_store": "L1",
    "factory.registry_queue": "L1",
    "factory.repo_identity": "L1",
    "factory.phase_locks": "L1",
    "factory.paseo_locks": "L1",
    "factory.git_ops": "L1",
    "factory.git_redlines": "L1",
    "factory.cmd_runner": "L1",
    "factory.notify": "L1",
    # L2: Pure deterministic engines (offline, zero IO/subprocess/network/env mutation)
    "factory.machine": "L2",
    "factory.machine_core": "L2",
    "factory.machine_post_pr": "L2",
    "factory.review_budget": "L2",
    "factory.progress": "L2",
    "factory.execution": "L2",
    "factory.queue_policy": "L2",
    "factory.queue_scheduler": "L2",
    "factory.csr_bridge": "L2",
    "factory.context_pack": "L2",
    # L3: External tool/platform adapters (paseo confined to runner.paseo, gh confined to scm.github)
    "factory.runner": "L3",
    "factory.runner.paseo": "L3",
    "factory.runner.paseo_helpers": "L3",
    "factory.runner.paseo_payloads": "L3",
    "factory.scm": "L3",
    "factory.scm.github": "L3",
    "factory.scm.github_helpers": "L3",
    # L4: Background orchestration loop, stage execution & CLI entrypoint
    "factory.engine": "L4",
    "factory.overview": "L4",
    "factory.engine_merge": "L4",
    "factory.engine_stages": "L4",
    "factory.engine_helpers": "L4",
    "factory.engine_ui": "L4",
    "factory.ui_delivery": "L4",
    "factory.engine_workspace": "L4",
    "factory.engine_dispatch": "L4",
    "factory.engine_cleanup": "L4",
    "factory.post_merge": "L4",
    "factory.progress_dispatch": "L4",
    "factory.caller_title": "L4",
    "factory.reporting": "L4",
    "factory.retro": "L4",
    "factory.doctor": "L4",
    "factory.watchdog": "L4",
    "factory.queue_relay": "L4",
    "factory.queue_relay_helpers": "L4",
    "factory.cli": "L4",
    "factory.cli_intake": "L4",
    "factory.cli_parser": "L4",
    "factory.cli_stubs": "L4",
}

ALLOWED_DOWNSTREAM: dict[str, frozenset[str]] = {
    "L0": frozenset({"L0"}),
    "L1": frozenset({"L0", "L1"}),
    "L2": frozenset({"L0", "L2"}),
    "L3": frozenset({"L0", "L1", "L3"}),
    "L4": frozenset({"L0", "L1", "L2", "L3", "L4"}),
}

PURE_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "http",
        "shutil",
        "tempfile",
        "fcntl",
        "os",
    }
)

PURE_FORBIDDEN_SUBMODULES: frozenset[str] = frozenset(
    {
        "urllib.request",
        "urllib.error",
    }
)

PURE_FORBIDDEN_IO_METHODS: frozenset[str] = frozenset(
    {
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "mkdir",
        "unlink",
        "rmdir",
        "touch",
        "iterdir",
        "rglob",
    }
)

ENV_MUTATION_METHODS: frozenset[str] = frozenset(
    {"update", "pop", "popitem", "setdefault", "clear"}
)
SUBPROCESS_CALL_NAMES: frozenset[str] = frozenset(
    {"run", "Popen", "call", "check_call", "check_output"}
)
FILE_READ_METHODS: frozenset[str] = frozenset({"read_text", "read_bytes", "open"})

ESCAPE_HATCH_RE = re.compile(
    r"#\s*(?:(?:ruff:\s*)?noqa|type:\s*ignore|mypy:\s*ignore-errors)\b",
    re.IGNORECASE,
)

SECRET_SEGMENT_RE = re.compile(r"^(?:\.env(?:\.[^/\\]+)?|\.config\.json)$", re.IGNORECASE)
ALLOWED_ENV_TEMPLATE_SUFFIXES: tuple[str, ...] = (".example", ".sample")


def _path_to_module(py_file: Path, repo_root: Path = REPO_ROOT) -> str:
    rel = py_file.relative_to(repo_root).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _iter_factory_py_files() -> list[Path]:
    if not FACTORY_DIR.is_dir():
        return []
    return sorted(FACTORY_DIR.rglob("*.py"))


def _resolve_internal_imports(
    current_mod: str, is_pkg: bool, tree: ast.AST
) -> list[tuple[str, int]]:
    """Return list of (target_module_name, lineno) for imports targeting `factory.*`."""
    pkg_parts = current_mod.split(".") if is_pkg else current_mod.split(".")[:-1]
    results: list[tuple[str, int]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "factory" or alias.name.startswith("factory."):
                    results.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            target = ""
            if node.level == 0:
                if node.module and (node.module == "factory" or node.module.startswith("factory.")):
                    target = node.module
            else:
                up = node.level - 1
                base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else list(pkg_parts)
                candidate = ".".join(base_parts + ([node.module] if node.module else []))
                if candidate == "factory" or candidate.startswith("factory."):
                    target = candidate
            if target:
                if node.names:
                    for alias in node.names:
                        if alias.name != "*":
                            sub_candidate = f"{target}.{alias.name}"
                            if sub_candidate in MODULE_LAYERS:
                                results.append((sub_candidate, node.lineno))
                            else:
                                results.append((target, node.lineno))
                        else:
                            results.append((target, node.lineno))
                else:
                    results.append((target, node.lineno))
    return results


def check_layer_dag_sources(sources: dict[str, tuple[str, bool, str]]) -> list[str]:
    """Check ARCH-001 DAG and cycle constraints for {mod: (rel_path, is_pkg, source)}."""
    violations: list[str] = []
    graph: dict[str, set[str]] = {}

    for mod in sorted(sources):
        rel, is_pkg, src = sources[mod]
        if mod not in MODULE_LAYERS:
            violations.append(
                f"[ARCH-001] 未登记的孤儿模块 `{mod}` ({rel})。"
                "根因：新增模块未声明所属架构层；替代路径：在 tests/arch/test_architecture_guards.py 的 MODULE_LAYERS 中登记正确层级（L0–L4）。"
            )
            continue

        src_layer = MODULE_LAYERS[mod]
        tree = ast.parse(src, filename=rel)
        deps: set[str] = set()
        for target, lineno in _resolve_internal_imports(mod, is_pkg, tree):
            if target == mod:
                continue
            resolved = target
            while resolved not in MODULE_LAYERS and "." in resolved:
                resolved = resolved.rsplit(".", 1)[0]
            if resolved not in MODULE_LAYERS or resolved == mod:
                continue
            deps.add(resolved)
            dst_layer = MODULE_LAYERS[resolved]
            if dst_layer not in ALLOWED_DOWNSTREAM[src_layer]:
                violations.append(
                    f"[ARCH-001] {rel}:{lineno} 违规跨层依赖 `{mod}`({src_layer}) -> `{resolved}`({dst_layer})。"
                    f"根因：{src_layer} 仅允许依赖 {sorted(ALLOWED_DOWNSTREAM[src_layer])}；"
                    "替代路径：将共享契约下沉至 L0（models/states/runner.base/scm.base），或通过参数从上层注入。"
                )
        graph[mod] = deps

    # Cycle detection via DFS 3-color marking.
    state: dict[str, int] = {}

    def dfs(node: str, trail: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(graph.get(node, set())):
            if state.get(nxt, 0) == 1:
                cycle = " -> ".join([*trail[trail.index(nxt) :], nxt])
                violations.append(
                    f"[ARCH-001] 检测到模块循环依赖：{cycle}。"
                    "根因：循环依赖破坏可测试性与分层契约；替代路径：拆分共享类型至 L0。"
                )
            elif state.get(nxt, 0) == 0:
                dfs(nxt, [*trail, nxt])
        state[node] = 2

    for mod in sorted(graph):
        if state.get(mod, 0) == 0:
            dfs(mod, [mod])

    return violations


def _is_environ_ref(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id == "environ":
        return True
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def check_purity_source(mod: str, rel: str, src: str) -> list[str]:
    """Check ARCH-003 purity rules for a single L0/L2 module source."""
    layer = MODULE_LAYERS.get(mod)
    if layer not in {"L0", "L2"}:
        return []
    violations: list[str] = []
    tree = ast.parse(src, filename=rel)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if (
                    top in PURE_FORBIDDEN_IMPORTS
                    or alias.name in PURE_FORBIDDEN_SUBMODULES
                    or alias.name == "urllib"
                ):
                    violations.append(
                        f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止导入 `{alias.name}`。"
                        "根因：L0/L2 必须保持 100% 离线确定性且零副作用；替代路径：将 IO/子进程/环境访问迁至 L1 或 L3。"
                    )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".")[0]
            if top in PURE_FORBIDDEN_IMPORTS or node.module in PURE_FORBIDDEN_SUBMODULES:
                violations.append(
                    f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止从 `{node.module}` 导入。"
                    "根因：L0/L2 必须保持 100% 离线确定性且零副作用；替代路径：将 IO/子进程/环境访问迁至 L1 或 L3。"
                )
            elif node.module == "urllib":
                for alias in node.names:
                    if alias.name != "parse":
                        violations.append(
                            f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止 `from urllib import {alias.name}`。"
                            "根因：仅允许纯字符串模块 `urllib.parse`；替代路径：网络 IO 迁至 L1/L3。"
                        )
        elif isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Subscript) and _is_environ_ref(target.value):
                    violations.append(
                        f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止修改 `os.environ`。"
                        "根因：环境变量写入会破坏纯函数确定性；替代路径：将环境配置作为显式参数传入。"
                    )
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_environ_ref(target.value):
                    violations.append(
                        f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止删除 `os.environ` 键。"
                        "根因：环境变量修改会破坏纯函数确定性；替代路径：移至 L1 边界。"
                    )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                violations.append(
                    f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止调用 `open()`。"
                    "根因：纯计算层禁止直接文件 IO；替代路径：移至 factory/store.py 或其他 L1 模块。"
                )
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr in PURE_FORBIDDEN_IO_METHODS:
                    violations.append(
                        f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止磁盘 IO 调用 `.{node.func.attr}()`。"
                        "根因：纯计算层禁止隐式读写磁盘；替代路径：移至 L1 基础设施层。"
                    )
                elif node.func.attr in ENV_MUTATION_METHODS and _is_environ_ref(node.func.value):
                    violations.append(
                        f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止通过 `.{node.func.attr}()` 修改 `os.environ`。"
                        "根因：环境变量修改会破坏纯函数确定性；替代路径：移至 L1 边界。"
                    )
                elif (
                    node.func.attr in {"putenv", "unsetenv"}
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                ):
                    violations.append(
                        f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止调用 `os.{node.func.attr}()`。"
                        "根因：环境变量修改会破坏纯函数确定性；替代路径：移至 L1 边界。"
                    )
    return violations


def _matches_cli_string(val: str, binary: str) -> bool:
    stripped = val.strip()
    return (
        stripped == binary or stripped.startswith(f"{binary} ") or stripped.endswith(f"/{binary}")
    )


def _first_const_str(seq: ast.List | ast.Tuple) -> str | None:
    if not seq.elts:
        return None
    first = seq.elts[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def check_cli_confinement_source(
    rel: str,
    src: str,
    *,
    binary: str,
    allowed_rel: str,
    arch_code: str,
    check_dangerous: bool = False,
) -> list[str]:
    """Check that subprocess/CLI invocations of `binary` are confined to `allowed_rel`."""
    violations: list[str] = []
    tree = ast.parse(src, filename=rel)

    if rel != allowed_rel:
        for node in ast.walk(tree):
            if isinstance(node, ast.List):
                first = _first_const_str(node)
                if first is not None and _matches_cli_string(first, binary):
                    violations.append(
                        f"[{arch_code}] {rel}:{node.lineno} 构造了 `{binary}` 命令参数列表。"
                        f"根因：`{binary}` CLI 调用必须严格收口；替代路径：仅在 `{allowed_rel}` 中调用 `{binary}`，上层通过抽象 Protocol 交互。"
                    )
            elif isinstance(node, ast.Call):
                # Check tuple command args passed directly to any function call (excluding Literal/isinstance)
                func_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else ""
                )
                for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                    if isinstance(arg, ast.Tuple) and func_name not in {"isinstance", "issubclass"}:
                        first = _first_const_str(arg)
                        if first is not None and _matches_cli_string(first, binary):
                            violations.append(
                                f"[{arch_code}] {rel}:{node.lineno} 传入了 `{binary}` 命令元组参数。"
                                f"根因：`{binary}` CLI 调用必须严格收口；替代路径：仅在 `{allowed_rel}` 中调用 `{binary}`。"
                            )

                is_which = (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "which"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "shutil"
                ) or (isinstance(node.func, ast.Name) and node.func.id == "which")
                is_subproc = (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in SUBPROCESS_CALL_NAMES
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                ) or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"system", "popen"}
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                )
                if is_which or is_subproc:
                    candidate_args = list(node.args[:1]) + [
                        kw.value for kw in node.keywords if kw.arg in {"cmd", "args"}
                    ]
                    for arg in candidate_args:
                        if (
                            isinstance(arg, ast.Constant)
                            and isinstance(arg.value, str)
                            and _matches_cli_string(arg.value, binary)
                        ):
                            violations.append(
                                f"[{arch_code}] {rel}:{node.lineno} 直接调用或探测 `{binary}` CLI。"
                                f"根因：`{binary}` 调用必须严格隔离；替代路径：委派给 `{allowed_rel}`。"
                            )

    if check_dangerous:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                    violations.append(
                        f"[{arch_code}] {rel}:{node.lineno} 禁止调用高危动态执行 `{node.func.id}()`。"
                        "根因：动态执行存在代码注入风险；替代路径：使用显式结构化解析。"
                    )
                elif (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"system", "popen"}
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                ):
                    violations.append(
                        f"[{arch_code}] {rel}:{node.lineno} 禁止调用 `os.{node.func.attr}()`。"
                        "根因：存在命令注入风险；替代路径：改用 `factory/cmd_runner.py` 参数列表子进程封装（shell=False）。"
                    )
                for kw in node.keywords:
                    if (
                        kw.arg == "shell"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ):
                        violations.append(
                            f"[{arch_code}] {rel}:{node.lineno} 禁止 `shell=True`。"
                            "根因：存在命令注入风险；替代路径：传递参数列表并使用默认 shell=False。"
                        )

    return violations


def _is_secret_filename_literal(value: str) -> bool:
    if "*" in value or "?" in value or "[" in value:
        return False
    normalized = value.replace("\\", "/").strip()
    if not normalized:
        return False
    parts = [p for p in normalized.split("/") if p]
    for seg in parts:
        if SECRET_SEGMENT_RE.match(seg):
            lower = seg.lower()
            if lower.startswith(".env.") and any(
                lower.endswith(sfx) for sfx in ALLOWED_ENV_TEMPLATE_SUFFIXES
            ):
                continue
            return True
    return False


def check_secret_file_reads_source(rel: str, src: str) -> list[str]:
    """Check ARCH-007: reject hardcoded reads of .env* (except .example/.sample) or .config.json."""
    violations: list[str] = []
    tree = ast.parse(src, filename=rel)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target_exprs: list[ast.AST] = []
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            if node.args:
                target_exprs.append(node.args[0])
            for kw in node.keywords:
                if kw.arg == "file":
                    target_exprs.append(kw.value)
        elif isinstance(node.func, ast.Attribute) and node.func.attr in FILE_READ_METHODS:
            target_exprs.append(node.func.value)

        for expr in target_exprs:
            for sub in ast.walk(expr):
                if (
                    isinstance(sub, ast.Constant)
                    and isinstance(sub.value, str)
                    and _is_secret_filename_literal(sub.value)
                ):
                    violations.append(
                        f"[ARCH-007] {rel}:{node.lineno} 检测到硬编码读取敏感文件 `{sub.value}`。"
                        "根因：密钥红线严禁读取或复制 .env*（非 .example/.sample）或 .config.json；"
                        "替代路径：仅通过显式声明的无敏感模板文件（如 .env.example）或环境变量注入。"
                    )
                    break
    return violations


def _count_escape_hatches(source: str) -> int:
    count = 0
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT and ESCAPE_HATCH_RE.search(tok.string):
            count += 1
    return count


def validate_skill_frontmatter_text(skill_label: str, text: str) -> list[str]:
    """Validate ARCH-009 YAML frontmatter contract for a SKILL.md document."""
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return [
            f"[ARCH-009] {skill_label} 缺少 YAML frontmatter 起始标记 `---`。"
            "替代路径：在文件顶部添加包含 `name` 与 `description` 的 YAML frontmatter。"
        ]
    closing_idx = -1
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            closing_idx = i
            break
    if closing_idx == -1:
        return [
            f"[ARCH-009] {skill_label} YAML frontmatter 缺少结束分隔符 `---`。"
            "替代路径：补全 frontmatter 闭合标记。"
        ]

    fields: dict[str, str] = {}
    for i in range(1, closing_idx):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0].isspace():
            continue
        if ":" in line:
            key, _, val = line.partition(":")
            fields[key.strip()] = val.strip().strip("\"'")

    violations: list[str] = []
    for req in ("name", "description"):
        if not fields.get(req):
            violations.append(
                f"[ARCH-009] {skill_label} frontmatter 缺少必填非空字段 `{req}`。"
                f"替代路径：在 YAML frontmatter 中声明非空 `{req}: ...`。"
            )
    return violations


class TestArchitectureGuards(unittest.TestCase):
    def test_arch_001_layer_dag(self) -> None:
        py_files = _iter_factory_py_files()
        self.assertTrue(
            len(py_files) > 0,
            "[ARCH-001] 缺少核心包目录 `factory/` 或其 Python 源文件。"
            "替代路径：初始化 `factory/__init__.py`、`factory/runner/__init__.py`、`factory/scm/__init__.py`。",
        )
        sources: dict[str, tuple[str, bool, str]] = {}
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            mod = _path_to_module(py_file)
            sources[mod] = (rel, py_file.name == "__init__.py", py_file.read_text(encoding="utf-8"))
        violations = check_layer_dag_sources(sources)
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_002_zero_third_party_deps(self) -> None:
        py_files = _iter_factory_py_files()
        self.assertTrue(len(py_files) > 0, "[ARCH-002] 缺少 `factory/` 核心包。")
        stdlib = set(sys.stdlib_module_names)
        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top not in stdlib and top != "factory":
                            violations.append(
                                f"[ARCH-002] {rel}:{node.lineno} 导入了非标准库模块 `{alias.name}`。"
                                "根因：factory/ 必须保持零外部运行时依赖；替代路径：改用 Python 3.10+ 标准库。"
                            )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top not in stdlib and top != "factory":
                        violations.append(
                            f"[ARCH-002] {rel}:{node.lineno} 导入了非标准库模块 `{node.module}`。"
                            "根因：factory/ 必须保持零外部运行时依赖；替代路径：改用 Python 3.10+ 标准库。"
                        )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_003_l0_l2_purity(self) -> None:
        py_files = _iter_factory_py_files()
        self.assertTrue(len(py_files) > 0, "[ARCH-003] 缺少 `factory/` 核心包。")
        violations: list[str] = []
        for py_file in py_files:
            mod = _path_to_module(py_file)
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            violations.extend(check_purity_source(mod, rel, py_file.read_text(encoding="utf-8")))
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_004_gh_confined_to_github_adapter(self) -> None:
        py_files = _iter_factory_py_files()
        self.assertTrue(len(py_files) > 0, "[ARCH-004] 缺少 `factory/` 核心包。")
        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            violations.extend(
                check_cli_confinement_source(
                    rel,
                    py_file.read_text(encoding="utf-8"),
                    binary="gh",
                    allowed_rel="factory/scm/github.py",
                    arch_code="ARCH-004",
                    check_dangerous=True,
                )
            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_005_paseo_confined_to_paseo_runner(self) -> None:
        py_files = _iter_factory_py_files()
        self.assertTrue(len(py_files) > 0, "[ARCH-005] 缺少 `factory/` 核心包。")
        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            violations.extend(
                check_cli_confinement_source(
                    rel,
                    py_file.read_text(encoding="utf-8"),
                    binary="paseo",
                    allowed_rel="factory/runner/paseo.py",
                    arch_code="ARCH-005",
                    check_dangerous=False,
                )
            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_006_source_file_line_ratchet(self) -> None:
        self.assertTrue(
            BASELINE_PATH.is_file(),
            f"[ARCH-006] 缺少棘轮基线文件 {BASELINE_PATH}。",
        )
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        default_max: int = int(baseline["defaultMaxSourceLines"])
        self.assertLessEqual(
            default_max,
            500,
            "[ARCH-006] defaultMaxSourceLines 不得超过 500 行上限。",
        )
        file_max: dict[str, int] = baseline.get("fileMaxLines", {})
        escape_max: dict[str, int] = baseline.get("escapeHatchesMax", {})

        py_files = _iter_factory_py_files()
        self.assertTrue(len(py_files) > 0, "[ARCH-006] 缺少 `factory/` 核心包。")

        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            text = py_file.read_text(encoding="utf-8")
            line_count = len(text.splitlines())
            max_lines = int(file_max.get(rel, default_max))
            if line_count > max_lines:
                violations.append(
                    f"[ARCH-006] {rel} 行数为 {line_count}，超过棘轮上限 {max_lines}。"
                    "根因：巨型文件降低 AI 上下文信噪比；替代路径：拆分职责到独立子模块（放宽基线须先征得人工同意）。"
                )
            hatches = _count_escape_hatches(text)
            max_hatches = int(escape_max.get(rel, 0))
            if hatches > max_hatches:
                violations.append(
                    f"[ARCH-006] {rel} 含 {hatches} 处逃生舱注释（# noqa / # type: ignore），超过棘轮上限 {max_hatches}。"
                    "替代路径：修复静态检查根因，禁止新增屏蔽注释。"
                )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_007_no_secret_file_reads(self) -> None:
        py_files = _iter_factory_py_files()
        self.assertTrue(len(py_files) > 0, "[ARCH-007] 缺少 `factory/` 核心包。")
        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            violations.extend(
                check_secret_file_reads_source(rel, py_file.read_text(encoding="utf-8"))
            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_008_config_template_valid(self) -> None:
        self.assertTrue(
            CONFIG_EXAMPLE_PATH.is_file(),
            f"[ARCH-008] 缺少配置模板文件 {CONFIG_EXAMPLE_PATH}。",
        )
        data = json.loads(CONFIG_EXAMPLE_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict, "[ARCH-008] repos.example.json 顶层必须为 JSON 对象。")
        for key in ("version", "defaults", "repos"):
            self.assertIn(key, data, f"[ARCH-008] repos.example.json 缺少顶层字段 `{key}`。")
        self.assertEqual(data["version"], 1, "[ARCH-008] repos.example.json version 须为 1。")

        defaults = data["defaults"]
        for key in (
            "base_branch",
            "merge_method",
            "delete_branch_on_merge",
            "runner",
            "stage_skills",
            "csr",
            "budgets",
            "queue",
            "redlines",
            "notifications",
        ):
            self.assertIn(key, defaults, f"[ARCH-008] defaults 缺少字段 `{key}`。")

        self.assertIs(
            defaults["csr"].get("auto_resolve"),
            True,
            "[ARCH-008] defaults.csr.auto_resolve 须默认配置为布尔值 true。",
        )
        self.assertIsInstance(
            defaults.get("whiteboard"), dict, "[ARCH-008] defaults.whiteboard 必须为对象。"
        )
        self.assertEqual(
            defaults["whiteboard"].get("theme"), "dark", "[ARCH-008] 白板默认主题须为 dark。"
        )
        defaults_budgets = defaults["budgets"]
        self.assertIsInstance(
            defaults_budgets, dict, "[ARCH-008] defaults.budgets 必须为 JSON 对象。"
        )
        self.assertNotIn(
            "max_conflict_review_compensations",
            defaults_budgets,
            "[ARCH-008] defaults.budgets 不得包含已移除的 `max_conflict_review_compensations`。",
        )
        runner_cfg = defaults["runner"]
        self.assertIsInstance(runner_cfg, dict, "[ARCH-008] defaults.runner 必须为 JSON 对象。")
        provider_modes = runner_cfg.get("provider_modes", {})
        self.assertIsInstance(
            provider_modes, dict, "[ARCH-008] defaults.runner.provider_modes 必须为 JSON 对象。"
        )
        for prov, mode_val in provider_modes.items():
            self.assertIsInstance(mode_val, str, f"[ARCH-008] provider_modes.{prov} 须为字符串。")
            self.assertFalse(
                not mode_val or any(ch.isspace() for ch in mode_val),
                f"[ARCH-008] provider_modes.{prov}={mode_val!r} 须为不含空白的 mode ID（如 'auto-review'），不得填写展示名。",
            )
        self.assertEqual(
            provider_modes.get("codex"),
            "auto-review",
            "[ARCH-008] defaults.runner.provider_modes.codex 须为 'auto-review'。",
        )
        for stage_name, ov in (runner_cfg.get("stage_overrides") or {}).items():
            if isinstance(ov, dict) and ov.get("mode") is not None:
                mode_val = ov["mode"]
                self.assertIsInstance(
                    mode_val, str, f"[ARCH-008] stage_overrides.{stage_name}.mode 须为字符串。"
                )
                self.assertFalse(
                    not mode_val or any(ch.isspace() for ch in mode_val),
                    f"[ARCH-008] stage_overrides.{stage_name}.mode={mode_val!r} 须为不含空白的 mode ID。",
                )
        defaults_queue = defaults["queue"]
        self.assertIsInstance(defaults_queue, dict, "[ARCH-008] defaults.queue 必须为 JSON 对象。")
        for qkey in (
            "max_concurrent_runs",
            "max_concurrent_runs_per_repo",
            "weight",
            "concurrency_group",
            "auto_pull_on_merge",
        ):
            self.assertIn(qkey, defaults_queue, f"[ARCH-008] defaults.queue 缺少字段 `{qkey}`。")
        for qkey, expected_val in (
            ("max_concurrent_runs", 6),
            ("max_concurrent_runs_per_repo", 2),
        ):
            qval = defaults_queue.get(qkey)
            self.assertFalse(
                isinstance(qval, bool) or not isinstance(qval, int),
                f"[ARCH-008] defaults.queue.{qkey} 必须为非布尔整数。",
            )
            self.assertEqual(
                qval,
                expected_val,
                f"[ARCH-008] defaults.queue.{qkey} 默认须为 {expected_val}。",
            )

        defaults_notifications = defaults["notifications"]
        self.assertIsInstance(
            defaults_notifications, dict, "[ARCH-008] defaults.notifications 必须为 JSON 对象。"
        )
        paseo_events = defaults_notifications.get("paseo_events")
        self.assertIsInstance(
            paseo_events, list, "[ARCH-008] defaults.notifications.paseo_events 必须为列表。"
        )
        self.assertEqual(
            paseo_events,
            ["WAITING_HUMAN", "ESCALATED", "MERGED", "PROGRESS"],
            "[ARCH-008] defaults.notifications.paseo_events 必须匹配默认事件列表。",
        )
        hb_interval = defaults_notifications.get("heartbeat_interval_sec")
        self.assertFalse(
            isinstance(hb_interval, bool) or not isinstance(hb_interval, int),
            "[ARCH-008] defaults.notifications.heartbeat_interval_sec 必须为非布尔整数。",
        )
        self.assertEqual(
            hb_interval,
            300,
            "[ARCH-008] defaults.notifications.heartbeat_interval_sec 默认须为 300。",
        )
        self.assertIs(
            defaults_notifications.get("sync_caller_title"),
            True,
            "[ARCH-008] defaults.notifications.sync_caller_title 默认须为布尔值 true。",
        )

        repos = data["repos"]
        for repo_name in ("traceboard", "code-swarm-review", "software-factory"):
            self.assertIn(repo_name, repos, f"[ARCH-008] repos 缺少目标仓条目 `{repo_name}`。")
            entry = repos[repo_name]
            for field in (
                "root",
                "workspace_setup",
                "command_env_template_files",
                "commands",
                "ui_evidence",
            ):
                self.assertIn(field, entry, f"[ARCH-008] repos.{repo_name} 缺少字段 `{field}`。")
            for tpl in entry["command_env_template_files"]:
                self.assertFalse(
                    _is_secret_filename_literal(str(tpl)),
                    f"[ARCH-008] repos.{repo_name}.command_env_template_files 禁止声明敏感文件 `{tpl}`。",
                )

        for repo_name, entry in repos.items():
            self.assertNotIn(
                "pr_commits_check",
                entry["commands"],
                f"[ARCH-008] repos.{repo_name}.commands 不得包含已废弃的 `pr_commits_check`。",
            )
            self.assertNotIn(
                "ui_evidence",
                entry["commands"],
                f"[ARCH-008] repos.{repo_name}.commands 不得包含已移除的 `ui_evidence` 预采集命令。",
            )
            if isinstance(entry["ui_evidence"], dict):
                self.assertNotIn(
                    "output_dir",
                    entry["ui_evidence"],
                    f"[ARCH-008] repos.{repo_name}.ui_evidence 不得包含已移除的 `output_dir`。",
                )
        self.assertEqual(
            repos["traceboard"].get("queue", {}).get("concurrency_group"),
            "heavy-web",
            "[ARCH-008] traceboard.queue.concurrency_group 须为 'heavy-web'。",
        )

    def test_arch_009_skill_frontmatter(self) -> None:
        if not SKILLS_DIR.is_dir():
            return
        violations: list[str] = []
        for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            rel = skill_md.relative_to(REPO_ROOT).as_posix()
            violations.extend(
                validate_skill_frontmatter_text(rel, skill_md.read_text(encoding="utf-8"))
            )
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
