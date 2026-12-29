"""L1 Git operations: worktree lifecycle, append-only commits, rebase, redlines, and Gist push."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from factory.cmd_runner import clean_subprocess_env, run_logged_command
from factory.store import ensure_factory_excluded

_SAFE_ENV_SUFFIXES: tuple[str, ...] = (".example", ".sample")
_WILDCARDS: frozenset[str] = frozenset({"*", "?", "["})
_SECRET_SEG_RE = re.compile(r"^(?:\.env(?:\.[^/\\]+)?|\.config\.json|.*\.(?:pem|key))$", re.I)
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


class GitError(RuntimeError):
    """Raised when a Git operation, worktree setup, or Gist push fails."""


@dataclass(frozen=True)
class RedlineViolation:
    kind: str
    paths: list[str]
    fingerprint: str


@dataclass(frozen=True)
class WorkspaceResult:
    worktree_path: Path
    branch: str
    created_by_factory: bool


def _run_git_bytes(
    cwd: Path | None, args: Sequence[str], *, check: bool = True, timeout_sec: int = 120
) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "-c", "core.quotepath=false"]
    if cwd is not None:
        cmd.extend(["-C", str(cwd)])
    cmd.extend(args)
    env = clean_subprocess_env(overrides={"GIT_TERMINAL_PROMPT": "0"}, cwd=cwd)
    try:
        proc = subprocess.run(cmd, capture_output=True, env=env, check=False, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)} timed out after {timeout_sec}s") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git {' '.join(args)} failed (rc={proc.returncode}): {detail}")
    return proc


def _run_git_text(cwd: Path | None, args: Sequence[str], *, check: bool = True) -> str:
    return _run_git_bytes(cwd, args, check=check).stdout.decode("utf-8", errors="replace").strip()


def _ref_exists(cwd: Path, ref: str) -> bool:
    return _run_git_bytes(cwd, ["rev-parse", "--verify", "--quiet", ref], check=False).returncode == 0


def _resolve_base_ref(cwd: Path, base_branch: str) -> str:
    if _ref_exists(cwd, f"refs/remotes/origin/{base_branch}"):
        return f"origin/{base_branch}"
    if _ref_exists(cwd, f"refs/heads/{base_branch}") or _ref_exists(cwd, f"{base_branch}^{{commit}}"):
        return base_branch
    raise GitError(f"Base branch ref not found in {cwd}: {base_branch!r}")


def _merge_base(worktree: Path, base_branch: str) -> str:
    return _run_git_text(worktree, ["merge-base", _resolve_base_ref(worktree, base_branch), "HEAD"])


def _normalize_rel_path(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def _is_safe_env_template(basename: str) -> bool:
    low = basename.lower()
    return (low.startswith(".env.") and low.endswith(_SAFE_ENV_SUFFIXES)) or any(
        low.endswith(f".env{sfx}") for sfx in _SAFE_ENV_SUFFIXES
    )


def _is_secret_path(rel_path: str) -> bool:
    parts = [p for p in _normalize_rel_path(rel_path).split("/") if p]
    return any(
        _SECRET_SEG_RE.match(seg) and not (idx == len(parts) - 1 and _is_safe_env_template(seg))
        for idx, seg in enumerate(parts)
    )


def _fnmatch_ci(value: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(value, pattern) or fnmatch.fnmatchcase(value.lower(), pattern.lower())


def _is_forbidden_path(rel_path: str, forbidden_globs: Sequence[str]) -> bool:
    norm = _normalize_rel_path(rel_path)
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    safe_tpl, base = _is_safe_env_template(parts[-1]), parts[-1]
    for raw_pat in forbidden_globs:
        pat = raw_pat.replace("\\", "/").strip()
        if not pat or (safe_tpl and ".env" in pat.lower() and any(c in pat for c in _WILDCARDS)):
            continue
        if _fnmatch_ci(norm, pat) or (pat.startswith("**/") and (_fnmatch_ci(norm, pat[3:]) or _fnmatch_ci(base, pat[3:]))) or ("/" not in pat and any(_fnmatch_ci(seg, pat) for seg in parts)):
            return True
    return False


def _matches_ratchet_path(rel_path: str, ratchet_paths: Sequence[str]) -> bool:
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    for raw in ratchet_paths:
        target = _normalize_rel_path(raw)
        if target and (fnmatch.fnmatchcase(norm, target) if any(c in target for c in _WILDCARDS) else norm == target):
            return True
    return False


def _collect_diff_entries(worktree: Path, merge_base: str) -> list[tuple[str, str, str | None]]:
    entries: list[tuple[str, str, str | None]] = []
    raw = _run_git_bytes(worktree, ["diff", "--name-status", "-M", "-z", merge_base]).stdout
    tokens = [t for t in raw.split(b"\0") if t]
    idx = 0
    while idx + 1 < len(tokens):
        status = tokens[idx].decode("utf-8", errors="replace")
        first = _normalize_rel_path(tokens[idx + 1].decode("utf-8", errors="surrogateescape"))
        idx += 2
        if status.startswith(("R", "C")) and idx < len(tokens):
            second = _normalize_rel_path(tokens[idx].decode("utf-8", errors="surrogateescape"))
            idx += 1
            entries.append((status, first, second))
        else:
            entries.append((status, first, None))
    return entries


def _list_untracked_files(worktree: Path) -> list[str]:
    out = _run_git_bytes(worktree, ["ls-files", "--others", "--exclude-standard", "-z"]).stdout
    files = [_normalize_rel_path(t.decode("utf-8", errors="surrogateescape")) for t in out.split(b"\0") if t]
    return sorted(f for f in files if f)


def _run_setup_command(cmd: list[str], worktree: Path, log_dir: Path | None, name: str) -> None:
    if log_dir is not None:
        res = run_logged_command(cmd, worktree, Path(log_dir) / name)
    else:
        with tempfile.TemporaryDirectory(prefix="factory-setup-log-") as tmp_dir:
            res = run_logged_command(cmd, worktree, Path(tmp_dir) / name)
    if res.returncode != 0:
        raise GitError(f"Workspace setup command {cmd!r} failed (rc={res.returncode}): {res.tail}")


def prepare_worktree(
    repo_root: Path,
    run_id: str,
    slug: str,
    base_branch: str,
    *,
    existing_worktree: Path | None = None,
    sync_skills_script: Path | None = None,
    workspace_setup: Sequence[Sequence[str]] = (),
    log_dir: Path | None = None,
) -> WorkspaceResult:
    """Create or attach to a target repository worktree and run setup hooks."""
    resolved_root = Path(repo_root).expanduser().resolve()
    clean_slug = slug.strip().strip("/")
    if not clean_slug:
        raise GitError("slug must be non-empty")
    branch_name = clean_slug if clean_slug.startswith("factory/") else f"factory/{clean_slug}"

    if existing_worktree is not None:
        wt = Path(existing_worktree).expanduser().resolve()
        if not wt.is_dir() or _run_git_text(wt, ["rev-parse", "--is-inside-work-tree"]) != "true":
            raise GitError(f"Path is not a valid git worktree: {wt}")
        cur = _run_git_text(wt, ["rev-parse", "--abbrev-ref", "HEAD"])
        if not cur or cur == "HEAD":
            raise GitError(f"Existing worktree is in detached HEAD state: {wt}")
        norm_base = base_branch.strip().removeprefix("origin/")
        if cur in {base_branch.strip(), norm_base}:
            raise GitError(f"Existing worktree must not be on base branch {cur!r}: {wt}")
        if _run_git_text(wt, ["status", "--porcelain"]):
            raise GitError(f"Existing worktree has uncommitted changes: {wt}")
        branch, created_by_factory = cur, False
    else:
        if _run_git_bytes(resolved_root, ["remote", "get-url", "origin"], check=False).returncode == 0:
            _run_git_bytes(resolved_root, ["fetch", "origin", base_branch], check=False)
        start_ref = _resolve_base_ref(resolved_root, base_branch)
        worktree_path = resolved_root / ".worktrees" / f"factory-{run_id}"
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        if worktree_path.exists():
            proc = _run_git_bytes(worktree_path, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
            if proc.returncode != 0 or proc.stdout.decode("utf-8", errors="replace").strip() != branch_name:
                raise GitError(f"Worktree path already exists and is not on {branch_name!r}: {worktree_path}")
        else:
            _run_git_bytes(resolved_root, ["worktree", "add", "-b", branch_name, str(worktree_path), start_ref])
        wt, branch, created_by_factory = worktree_path.resolve(), branch_name, True

    ensure_factory_excluded(wt)

    if sync_skills_script is not None:
        script = Path(sync_skills_script).expanduser().resolve()
        if not script.is_file():
            raise GitError(f"sync_skills_script not found: {script}")
        sync_cmd = [str(script), "--repo", str(wt)] if os.access(script, os.X_OK) else ["bash", str(script), "--repo", str(wt)]
        _run_setup_command(sync_cmd, wt, log_dir, "sync-skills.log")

    for idx, raw_cmd in enumerate(workspace_setup, start=1):
        _run_setup_command(list(raw_cmd), wt, log_dir, f"workspace-setup-{idx}.log")

    return WorkspaceResult(worktree_path=wt, branch=branch, created_by_factory=created_by_factory)


def cleanup_worktree(repo_root: Path, worktree_path: Path, *, created_by_factory: bool) -> None:
    """Remove a factory-created worktree; never deletes user/Paseo-owned worktrees."""
    if not created_by_factory:
        return
    resolved_root, resolved_wt = Path(repo_root).expanduser().resolve(), Path(worktree_path).expanduser().resolve()
    if resolved_wt == resolved_root:
        raise GitError("Refusing to remove main repository root as a worktree")
    if resolved_wt.exists():
        proc = _run_git_bytes(resolved_root, ["worktree", "remove", "--force", str(resolved_wt)], check=False)
        if proc.returncode != 0 and resolved_wt.exists():
            detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
            raise GitError(f"Failed to remove worktree {resolved_wt}: {detail}")
    _run_git_bytes(resolved_root, ["worktree", "prune"], check=False)


def delete_merged_branch(repo_root: Path, branch: str) -> None:
    """Best-effort delete remote and local branch after PR merge and worktree cleanup."""
    root, clean_branch = Path(repo_root).expanduser().resolve(), branch.strip()
    if not clean_branch:
        return
    with contextlib.suppress(GitError):
        if _run_git_bytes(root, ["remote", "get-url", "origin"], check=False).returncode == 0:
            _run_git_bytes(root, ["push", "origin", "--delete", clean_branch], check=False, timeout_sec=30)
    with contextlib.suppress(GitError):
        _run_git_bytes(root, ["branch", "-D", clean_branch], check=False, timeout_sec=30)


def check_git_credential_for_host(host: str, *, timeout_sec: int = 10) -> tuple[bool, str]:
    """Probe non-interactive `git credential fill` for HTTPS push readiness on `host`."""
    clean_host = host.strip()
    if not clean_host:
        return False, "host must be non-empty"
    env = clean_subprocess_env(overrides={"GIT_TERMINAL_PROMPT": "0"})
    try:
        proc = subprocess.run(
            ["git", "credential", "fill"],
            input=f"protocol=https\nhost={clean_host}\n\n".encode(),
            capture_output=True, env=env, check=False, timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return False, f"git credential fill timed out for {clean_host} after {timeout_sec}s"
    except OSError as exc:
        return False, f"git credential fill failed for {clean_host}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip() or f"rc={proc.returncode}"
        return False, f"git credential fill failed for {clean_host} ({detail}); run `gh auth setup-git`"
    kv = {k.strip(): v.strip() for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() if "=" in ln for k, _, v in [ln.partition("=")]}
    if not kv.get("password"):
        return False, f"No git credential password resolved for {clean_host}; run `gh auth setup-git`"
    return True, f"git credential ready for {clean_host}"


def current_head_sha(worktree: Path) -> str:
    """Return full 40-char commit SHA of HEAD."""
    return _run_git_text(Path(worktree), ["rev-parse", "HEAD"])


def current_head_tree(worktree: Path) -> str:
    """Return full 40-char tree SHA of HEAD^{tree}."""
    return _run_git_text(Path(worktree), ["rev-parse", "HEAD^{tree}"])


def _hash_chunk(hasher: hashlib._Hash, tag: bytes, payload: bytes) -> None:
    hasher.update(tag + b":" + str(len(payload)).encode("ascii") + b":" + payload + b"\0")


def working_tree_fingerprint(worktree: Path) -> str:
    """Deterministically hash HEAD^{tree}, staged/unstaged diffs, and untracked files."""
    wt = Path(worktree).resolve()
    h = hashlib.sha256()
    _hash_chunk(h, b"HEAD_TREE", current_head_tree(wt).encode("ascii"))
    _hash_chunk(h, b"STAGED", _run_git_bytes(wt, ["diff", "--cached", "--binary", "--no-ext-diff"]).stdout)
    _hash_chunk(h, b"UNSTAGED", _run_git_bytes(wt, ["diff", "--binary", "--no-ext-diff"]).stdout)

    for rel in _list_untracked_files(wt):
        full = wt / rel
        rel_bytes = rel.encode("utf-8", errors="surrogateescape")
        if full.is_symlink():
            _hash_chunk(h, b"UNTRACKED_LINK", rel_bytes + b"\0" + os.readlink(full).encode("utf-8", errors="surrogateescape"))
        elif full.is_file():
            if _is_secret_path(rel):
                st = full.lstat()
                _hash_chunk(h, b"UNTRACKED_SECRET_STAT", rel_bytes + b"\0" + f"{st.st_size}:{st.st_mtime_ns}".encode("ascii"))
            else:
                _hash_chunk(h, b"UNTRACKED_FILE", rel_bytes + b"\0" + full.read_bytes())
        else:
            _hash_chunk(h, b"UNTRACKED_OTHER", rel_bytes)
    return h.hexdigest()


def commit_changes(worktree: Path, base_branch: str, commit_message: str) -> str:
    """Stage working-tree changes and append a commit if staged changes exist relative to base."""
    wt, msg = Path(worktree), commit_message.strip()
    if not msg:
        raise GitError("commit_message must be non-empty")
    _run_git_bytes(wt, ["add", "-A"])
    merge_base = _merge_base(wt, base_branch)
    if _run_git_text(wt, ["write-tree"]) == _run_git_text(wt, ["rev-parse", f"{merge_base}^{{tree}}"]):
        raise GitError("No changes relative to base branch to commit")
    if _run_git_bytes(wt, ["diff", "--cached", "--quiet"], check=False).returncode != 0:
        _run_git_bytes(wt, ["commit", "-m", msg])
    return current_head_sha(wt)


def push_branch(worktree: Path, branch: str, *, force_with_lease: bool = False) -> None:
    """Push `branch` to `origin`, optionally using `--force-with-lease`."""
    args = ["push", "--force-with-lease", "-u", "origin", branch] if force_with_lease else ["push", "-u", "origin", branch]
    _run_git_bytes(Path(worktree), args)


def rebase_onto_base(worktree: Path, base_branch: str) -> tuple[bool, str]:
    """Fetch `origin/<base_branch>` if available and rebase onto it; auto-abort on conflict."""
    wt, norm_base = Path(worktree), base_branch.strip().removeprefix("origin/")
    if _run_git_bytes(wt, ["remote", "get-url", "origin"], check=False).returncode == 0:
        _run_git_bytes(wt, ["fetch", "origin", norm_base])
        target_ref = f"origin/{norm_base}"
    else:
        target_ref = _resolve_base_ref(wt, norm_base)
    anc = _run_git_bytes(wt, ["merge-base", "--is-ancestor", target_ref, "HEAD"], check=False)
    if anc.returncode == 0:
        return True, f"Already up to date with {target_ref}"
    if anc.returncode != 1:
        detail = (anc.stderr or anc.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git merge-base --is-ancestor {target_ref} HEAD failed (rc={anc.returncode}): {detail}")
    if _run_git_text(wt, ["rev-list", "--merges", f"{target_ref}..HEAD"]):
        raise GitError(
            f"Cannot safely rebase onto {target_ref}: branch contains merge commits; resolve manually and resume"
        )
    proc = _run_git_bytes(wt, ["rebase", target_ref], check=False)
    if proc.returncode == 0:
        out = (proc.stdout or proc.stderr).decode("utf-8", errors="replace").strip()
        return True, out or f"Rebased cleanly onto {target_ref}"
    unmerged = _run_git_bytes(wt, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout
    conflicted = [ln.strip() for ln in unmerged.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
    _run_git_bytes(wt, ["rebase", "--abort"], check=False)
    if conflicted:
        return False, f"Rebase conflict on {', '.join(conflicted)}: {detail}"
    raise GitError(f"Rebase failed against {target_ref}: {detail}")


def changed_files_from_base(worktree: Path, base_branch: str) -> list[str]:
    """Return sorted unique paths changed relative to `base_branch` (committed + working tree)."""
    wt = Path(worktree)
    paths: set[str] = set(_list_untracked_files(wt))
    for _, path1, path2 in _collect_diff_entries(wt, _merge_base(wt, base_branch)):
        if path1:
            paths.add(path1)
        if path2:
            paths.add(path2)
    return sorted(paths)


def _compute_ratchet_fingerprint(worktree: Path, merge_base: str, ratchet_paths: list[str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(ratchet_paths):
        rel_bytes = rel.encode("utf-8", errors="surrogateescape")
        base_proc = _run_git_bytes(worktree, ["rev-parse", "--quiet", f"{merge_base}:{rel}"], check=False)
        base_blob = base_proc.stdout.strip() if base_proc.returncode == 0 else b"MISSING"
        _hash_chunk(h, b"RATCHET_BASE", rel_bytes + b"\0" + base_blob)
        full = worktree / rel
        if full.is_symlink():
            _hash_chunk(h, b"RATCHET_LINK", rel_bytes + b"\0" + os.readlink(full).encode("utf-8", errors="surrogateescape"))
        elif full.is_file():
            _hash_chunk(h, b"RATCHET_FILE", rel_bytes + b"\0" + full.read_bytes())
        else:
            _hash_chunk(h, b"RATCHET_MISSING", rel_bytes)
    return h.hexdigest()


def scan_redlines(
    worktree: Path,
    base_branch: str,
    *,
    ratchet_paths: list[str],
    forbidden_globs: list[str],
    allowed_ratchet_fingerprint: str | None = None,
) -> list[RedlineViolation]:
    """Scan committed, staged, unstaged, renamed, and untracked files for redline violations."""
    wt = Path(worktree).resolve()
    merge_base = _merge_base(wt, base_branch)
    forbidden_hits: set[str] = set()
    ratchet_hits: set[str] = set()

    for status, path1, path2 in _collect_diff_entries(wt, merge_base):
        candidates = [p for p in (path1, path2) if p]
        if any(_matches_ratchet_path(p, ratchet_paths) for p in candidates):
            ratchet_hits.update(candidates)
        if status != "D":
            forbidden_hits.update(p for p in candidates if _is_forbidden_path(p, forbidden_globs))

    for rel in _list_untracked_files(wt):
        if _matches_ratchet_path(rel, ratchet_paths):
            ratchet_hits.add(rel)
        if _is_forbidden_path(rel, forbidden_globs):
            forbidden_hits.add(rel)

    hist_out = _run_git_bytes(
        wt, ["log", "--format=", "--name-only", "--diff-filter=d", "-z", "-m", f"{merge_base}..HEAD"]
    ).stdout
    for tok in hist_out.split(b"\0"):
        rel = _normalize_rel_path(tok.decode("utf-8", errors="surrogateescape").lstrip("\n"))
        if rel and _is_forbidden_path(rel, forbidden_globs):
            forbidden_hits.add(rel)

    violations: list[RedlineViolation] = []
    if forbidden_hits:
        sorted_forbidden = sorted(forbidden_hits)
        fp = hashlib.sha256(
            ("forbidden_path\0" + "\0".join(sorted_forbidden)).encode("utf-8", errors="surrogateescape")
        ).hexdigest()
        violations.append(RedlineViolation(kind="forbidden_path", paths=sorted_forbidden, fingerprint=fp))

    if ratchet_hits:
        sorted_ratchet = sorted(ratchet_hits)
        fp_ratchet = _compute_ratchet_fingerprint(wt, merge_base, sorted_ratchet)
        if allowed_ratchet_fingerprint is None or fp_ratchet != allowed_ratchet_fingerprint:
            violations.append(RedlineViolation(kind="ratchet_modified", paths=sorted_ratchet, fingerprint=fp_ratchet))
    return violations


def check_verify_stamp(worktree: Path) -> tuple[bool, str]:
    """Verify `verify-pass-tree` stamp matches `HEAD^{tree}` on a clean working tree."""
    wt = Path(worktree).resolve()
    raw_stamp = _run_git_text(wt, ["rev-parse", "--git-path", "verify-pass-tree"])
    stamp_path = Path(raw_stamp) if Path(raw_stamp).is_absolute() else (wt / raw_stamp).resolve()
    if not stamp_path.is_file():
        return False, f"Verify stamp missing: {stamp_path}"
    if _run_git_text(wt, ["status", "--porcelain"]):
        return False, "Working tree has uncommitted changes; verify stamp is stale"
    stamped = stamp_path.read_text(encoding="utf-8", errors="replace").strip()
    head_tree = current_head_tree(wt)
    if stamped != head_tree:
        return False, f"Verify stamp mismatch (stamped={stamped!r}, head_tree={head_tree!r})"
    return True, f"Verify stamp matches HEAD^{{tree}} ({head_tree})"


def push_files_to_gist_repo(gist_clone_url: str, files: list[Path], commit_message: str) -> str:
    """Clone a Gist git repo into a temp dir, copy files binary-safely, commit, push, and clean up."""
    url, msg = gist_clone_url.strip(), commit_message.strip()
    if not url or not msg or not files:
        raise GitError("gist_clone_url, files, and commit_message must be non-empty")
    resolved_files, seen_names = [], set()
    for item in files:
        src = Path(item).expanduser().resolve()
        if not src.is_file():
            raise GitError(f"Gist upload file not found: {src}")
        if src.name in seen_names:
            raise GitError(f"Duplicate filename in Gist upload batch: {src.name!r}")
        seen_names.add(src.name)
        resolved_files.append(src)
    tmp_dir = Path(tempfile.mkdtemp(prefix="factory-gist-"))
    try:
        repo_dir = tmp_dir / "repo"
        _run_git_bytes(None, ["clone", url, str(repo_dir)])
        for key, default in (("user.name", "software-factory"), ("user.email", "software-factory@local")):
            if _run_git_bytes(repo_dir, ["config", "--get", key], check=False).returncode != 0:
                _run_git_bytes(repo_dir, ["config", key, default])
        for src in resolved_files:
            shutil.copy2(src, repo_dir / src.name)
        _run_git_bytes(repo_dir, ["add", "--", *[src.name for src in resolved_files]])
        has_head = _ref_exists(repo_dir, "HEAD")
        if _run_git_bytes(repo_dir, ["diff", "--cached", "--quiet"], check=False).returncode != 0 or not has_head:
            _run_git_bytes(repo_dir, ["commit", "-m", msg])
            _run_git_bytes(repo_dir, ["push", "-u", "origin", "HEAD"])
        sha = current_head_sha(repo_dir)
        if not _SHA40_RE.match(sha):
            raise GitError(f"Unexpected commit SHA from Gist push: {sha!r}")
        return sha
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(tmp_dir, ignore_errors=True)
