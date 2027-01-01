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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from factory import repo_identity
from factory.cmd_runner import clean_subprocess_env, run_logged_command
from factory.repo_identity import GitError, repo_git_admin_lock, run_git_network_with_retry
from factory.repo_identity import check_git_credential_for_host as check_git_credential_for_host
from factory.store import ensure_factory_excluded, link_local_skills

_SAFE_ENV_SUFFIXES: tuple[str, ...] = (".example", ".sample")
_WILDCARDS: frozenset[str] = frozenset({"*", "?", "["})
_SECRET_SEG_RE = re.compile(r"^(?:\.env(?:\.[^/\\]+)?|\.config\.json|.*\.(?:pem|key))$", re.I)
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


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


def _run_git_bytes(cwd: Path | None, args: Sequence[str], *, check: bool = True, timeout_sec: int = 120) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "-c", "core.quotepath=false", *(["-C", str(cwd)] if cwd is not None else []), *args]
    env = clean_subprocess_env(overrides={"GIT_TERMINAL_PROMPT": "0"}, cwd=cwd)
    try:
        proc = (
            run_git_network_with_retry(lambda: subprocess.run(cmd, capture_output=True, env=env, check=False, timeout=timeout_sec))
            if args and (args[0] == "fetch" or (args[0] == "ls-remote" and "--get-url" not in args) or (args[0] == "push" and "--delete" not in args and "-d" not in args))
            else subprocess.run(cmd, capture_output=True, env=env, check=False, timeout=timeout_sec)
        )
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
    return (low.startswith(".env.") and low.endswith(_SAFE_ENV_SUFFIXES)) or any(low.endswith(f".env{sfx}") for sfx in _SAFE_ENV_SUFFIXES)

def _is_secret_path(rel_path: str) -> bool:
    parts = [p for p in _normalize_rel_path(rel_path).split("/") if p]
    return any(_SECRET_SEG_RE.match(seg) and not (idx == len(parts) - 1 and _is_safe_env_template(seg)) for idx, seg in enumerate(parts))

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
    logs = contextlib.nullcontext(log_dir) if log_dir is not None else tempfile.TemporaryDirectory(prefix="factory-setup-log-")
    with logs as directory:
        res = run_logged_command(cmd, worktree, Path(directory) / name)
    if res.returncode != 0:
        raise GitError(f"Workspace setup command {cmd!r} failed (rc={res.returncode}): {res.tail}")


def prepare_worktree(
    repo_root: Path, run_id: str, slug: str, base_branch: str, *, existing_worktree: Path | None = None,
    sync_skills_script: Path | None = None, workspace_setup: Sequence[Sequence[str]] = (),
    log_dir: Path | None = None, on_worktree: Callable[[WorkspaceResult], None] | None = None,
) -> WorkspaceResult:
    """Create or attach to a target repository worktree and run setup hooks."""
    resolved_root, clean_slug = Path(repo_root).expanduser().resolve(), slug.strip().strip("/")
    if not clean_slug:
        raise GitError("slug must be non-empty")
    branch_name = clean_slug if clean_slug.startswith("factory/") else f"factory/{clean_slug}"
    if existing_worktree is not None:
        wt = Path(existing_worktree).expanduser().resolve()
        branch, created_by_factory = repo_identity.external_branch(wt, base_branch), False
    else:
        if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
            raise GitError("Invalid worktree run ID")
        wt, branch, created_by_factory = resolved_root / ".worktrees" / f"factory-{run_id}", branch_name, True
        with repo_git_admin_lock(resolved_root):
            if _run_git_bytes(resolved_root, ["remote", "get-url", "origin"], check=False).returncode == 0:
                _run_git_bytes(resolved_root, ["fetch", "origin", base_branch], check=False)
            start_ref = _resolve_base_ref(resolved_root, base_branch)
            if wt.resolve() != wt:
                raise GitError(f"Redirected worktree path: {wt}")
            if not wt.exists():
                wt.parent.mkdir(parents=True, exist_ok=True)
                _run_git_bytes(resolved_root, ["worktree", "add", "-b", branch, str(wt), start_ref])
            elif repo_identity.resolve_worktree_branch(wt) != branch:
                raise GitError(f"Existing factory worktree {wt} is not on expected branch {branch!r}")
    workspace = WorkspaceResult(worktree_path=wt, branch=branch, created_by_factory=created_by_factory)
    if on_worktree is not None:
        on_worktree(workspace)
    ensure_factory_excluded(wt)
    script = Path(sync_skills_script).expanduser().resolve() if sync_skills_script else None
    if script and script.is_file():
        sync_cmd = [str(script), "--repo", str(wt)] if os.access(script, os.X_OK) else ["bash", str(script), "--repo", str(wt)]
        _run_setup_command(sync_cmd, wt, log_dir, "sync-skills.log")
    elif created_by_factory:
        link_local_skills(resolved_root, wt)
    for idx, raw_cmd in enumerate(workspace_setup, start=1):
        _run_setup_command(list(raw_cmd), wt, log_dir, f"workspace-setup-{idx}.log")
    return workspace


def cleanup_worktree(
    repo_root: Path, worktree_path: Path, *, created_by_factory: bool, expected_branch: str | None = None
) -> None:
    """Remove a factory-created worktree; never touch external user checkouts."""
    if not created_by_factory:
        return
    resolved_root, resolved_wt = Path(repo_root).expanduser().resolve(), Path(worktree_path).expanduser().resolve()
    if resolved_wt == resolved_root:
        raise GitError("Refusing to remove main repository root as a worktree")
    with repo_git_admin_lock(resolved_root):
        if resolved_wt.exists():
            try:
                repo_identity.main_checkout(resolved_root, resolved_wt)
            except (OSError, ValueError) as exc:
                raise GitError(f"Worktree {resolved_wt} does not match repository {resolved_root}: {exc}") from exc
            if expected_branch and repo_identity.resolve_worktree_branch(resolved_wt) != expected_branch:
                raise GitError(f"Worktree {resolved_wt} is not on expected branch {expected_branch!r}")
            proc = _run_git_bytes(resolved_root, ["worktree", "remove", "--force", str(resolved_wt)], check=False)
            if proc.returncode != 0 and resolved_wt.exists():
                raise GitError(f"Failed to remove worktree {resolved_wt}: {proc.stderr!r}")
        _run_git_bytes(resolved_root, ["worktree", "prune"], check=False)


def delete_merged_branch(repo_root: Path, branch: str, *, expected_head: str | None = None, preserve_remote: bool = False) -> None:
    """Safely remove matching merged local (and optionally remote) branch refs."""
    root, ref = Path(repo_root).expanduser().resolve(), f"refs/heads/{branch.strip()}"
    if not branch.strip():
        return
    with repo_git_admin_lock(root):
        _run_git_bytes(root, ["check-ref-format", ref])
        query = ["for-each-ref", "--format=%(objectname) %(worktreepath)", ref]
        local = _run_git_text(root, query)
        if local and (not _SHA40_RE.fullmatch(local) or (expected_head and local != expected_head)):
            raise GitError("Local branch changed or checked out")
        if not preserve_remote and "origin" in _run_git_text(root, ["remote"]).splitlines():
            remote = _run_git_text(root, ["ls-remote", "--heads", "origin", ref])
            if remote:
                if expected_head and remote != f"{expected_head}\t{ref}":
                    raise GitError("Cannot safely delete remote branch")
                _run_git_bytes(root, ["push", "origin", "--delete", ref], timeout_sec=30)
        if local:
            if _run_git_text(root, query) != local:
                raise GitError("Local branch changed or checked out during remote lookup")
            _run_git_bytes(root, ["update-ref", "--no-deref", "-d", ref, local], timeout_sec=30)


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
        full, rel_bytes = wt / rel, rel.encode("utf-8", errors="surrogateescape")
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
    if markers := check_conflict_markers(wt):
        raise GitError(f"Unresolved conflict markers remain in: {', '.join(markers)}")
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


def _fetch_target_base(wt: Path, base_branch: str) -> tuple[str, str]:
    norm_base = base_branch.strip().removeprefix("origin/")
    if _run_git_bytes(wt, ["remote", "get-url", "origin"], check=False).returncode == 0:
        full_remote_ref = f"refs/remotes/origin/{norm_base}"
        with repo_git_admin_lock(wt):
            _run_git_bytes(wt, ["fetch", "origin", f"+refs/heads/{norm_base}:{full_remote_ref}"])
            target_commit = _run_git_text(wt, ["rev-parse", f"{full_remote_ref}^{{commit}}"])
        return f"origin/{norm_base}", target_commit
    target_ref = _resolve_base_ref(wt, norm_base)
    return target_ref, _run_git_text(wt, ["rev-parse", f"{target_ref}^{{commit}}"])


def rebase_onto_base(worktree: Path, base_branch: str) -> tuple[bool, str]:
    """Fetch `origin/<base_branch>` if available and rebase onto it; auto-abort on conflict."""
    wt = Path(worktree)
    target_ref, target_commit = _fetch_target_base(wt, base_branch)
    anc = _run_git_bytes(wt, ["merge-base", "--is-ancestor", target_commit, "HEAD"], check=False)
    if anc.returncode == 0:
        return True, f"Already up to date with {target_ref}"
    if anc.returncode != 1:
        detail = (anc.stderr or anc.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git merge-base --is-ancestor {target_ref} HEAD failed (rc={anc.returncode}): {detail}")
    if _run_git_text(wt, ["rev-list", "--merges", f"{target_commit}..HEAD"]):
        raise GitError(f"Cannot safely rebase onto {target_ref}: branch contains merge commits; resolve manually and resume")
    proc = _run_git_bytes(wt, ["rebase", target_commit], check=False)
    if proc.returncode == 0:
        return True, (proc.stdout or proc.stderr).decode("utf-8", errors="replace").strip() or f"Rebased cleanly onto {target_ref}"
    unmerged = _run_git_bytes(wt, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout
    conflicted = [ln.strip() for ln in unmerged.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
    _run_git_bytes(wt, ["rebase", "--abort"], check=False)
    if conflicted:
        return False, f"Rebase conflict on {', '.join(conflicted)}: {detail}"
    raise GitError(f"Rebase failed against {target_ref}: {detail}")


def prepare_conflict_worktree(worktree: Path, base_branch: str) -> tuple[str, list[str]]:
    """Move branch HEAD to latest base commit and apply net branch diff with conflict markers."""
    wt, old_head = Path(worktree), current_head_sha(Path(worktree))
    _, target_commit = _fetch_target_base(wt, base_branch)
    _run_git_bytes(wt, ["reset", "--hard", target_commit])
    try:
        proc = _run_git_bytes(wt, ["merge", "--squash", old_head], check=False)
        unmerged = _run_git_bytes(wt, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout
        conflicted = [ln.strip() for ln in unmerged.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if proc.returncode != 0 and not conflicted:
            detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
            raise GitError(f"git merge --squash {old_head} failed (rc={proc.returncode}): {detail}")
        if raw_sq := _run_git_text(wt, ["rev-parse", "--git-path", "SQUASH_MSG"], check=False):
            with contextlib.suppress(OSError):
                (Path(raw_sq) if Path(raw_sq).is_absolute() else (wt / raw_sq).resolve()).unlink()
        if conflicted:
            _run_git_bytes(wt, ["reset", "-q", "HEAD", "--", *conflicted], check=False)
            missing = [p for p in conflicted if (wt / p).exists() and not _run_git_text(wt, ["ls-files", "--", p], check=False)]
            if missing:
                _run_git_bytes(wt, ["add", "-N", "-f", "--", *missing], check=False)
    except GitError as exc:
        try:
            _run_git_bytes(wt, ["reset", "--hard", old_head])
        except GitError as restore_exc:
            raise GitError(f"{exc}; failed to restore {old_head}: {restore_exc}") from exc
        raise
    return target_commit, conflicted


def is_base_ancestor(worktree: Path, base_branch: str) -> tuple[bool, str]:
    """Check without mutating history whether local base ref is an ancestor of HEAD."""
    wt = Path(worktree)
    target_ref = _resolve_base_ref(wt, base_branch.strip().removeprefix("origin/"))
    return _run_git_bytes(wt, ["merge-base", "--is-ancestor", f"{target_ref}^{{commit}}", "HEAD"], check=False).returncode == 0, target_ref


def check_conflict_markers(worktree: Path) -> list[str]:
    """Return sorted relative paths with leftover Git conflict markers in working tree or index."""
    wt, hits = Path(worktree), set()
    for args in (["diff", "--check"], ["diff", "--cached", "--check"]):
        for ln in _run_git_bytes(wt, args, check=False).stdout.decode("utf-8", errors="replace").splitlines():
            if "leftover conflict marker" in ln and (path := ln.split(":", 1)[0].strip()):
                hits.add(path)
    return sorted(hits)


def changed_files_from_base(worktree: Path, base_branch: str) -> list[str]:
    """Return sorted unique paths changed relative to `base_branch` (committed + working tree)."""
    return change_scope(worktree, base_branch)[1]


def change_scope(wt: Path, base: str) -> tuple[str, list[str]]:
    sha = _merge_base(wt, base)
    paths = {path for _, first, second in _collect_diff_entries(wt, sha) for path in (first, second) if path}
    return sha, sorted(paths.union(_list_untracked_files(wt)))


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


def scan_redlines(worktree: Path, base_branch: str, *, ratchet_paths: list[str], forbidden_globs: list[str], allowed_ratchet_fingerprint: str | None = None) -> list[RedlineViolation]:
    """Scan committed, staged, unstaged, renamed, and untracked files for redline violations."""
    wt, merge_base = Path(worktree).resolve(), _merge_base(Path(worktree).resolve(), base_branch)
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
    hist_out = _run_git_bytes(wt, ["log", "--format=", "--name-only", "--diff-filter=d", "-z", "-m", f"{merge_base}..HEAD"]).stdout
    for tok in hist_out.split(b"\0"):
        rel = _normalize_rel_path(tok.decode("utf-8", errors="surrogateescape").lstrip("\n"))
        if rel and _is_forbidden_path(rel, forbidden_globs):
            forbidden_hits.add(rel)
    violations: list[RedlineViolation] = []
    if forbidden_hits:
        sorted_forbidden = sorted(forbidden_hits)
        fp = hashlib.sha256(("forbidden_path\0" + "\0".join(sorted_forbidden)).encode("utf-8", errors="surrogateescape")).hexdigest()
        violations.append(RedlineViolation(kind="forbidden_path", paths=sorted_forbidden, fingerprint=fp))
    if ratchet_hits:
        sorted_ratchet = sorted(ratchet_hits)
        fp_ratchet = _compute_ratchet_fingerprint(wt, merge_base, sorted_ratchet)
        if allowed_ratchet_fingerprint is None or fp_ratchet != allowed_ratchet_fingerprint:
            violations.append(RedlineViolation(kind="ratchet_modified", paths=sorted_ratchet, fingerprint=fp_ratchet))
    return violations


def check_verify_stamp(worktree: Path, *, required: bool = True) -> tuple[bool, str]:
    """Verify `verify-pass-tree` stamp matches `HEAD^{tree}` on a clean working tree."""
    wt = Path(worktree).resolve()
    raw_stamp = _run_git_text(wt, ["rev-parse", "--git-path", "verify-pass-tree"])
    stamp_path = Path(raw_stamp) if Path(raw_stamp).is_absolute() else (wt / raw_stamp).resolve()
    if _run_git_text(wt, ["status", "--porcelain"]):
        return False, "Working tree has uncommitted changes; verify stamp is stale"
    if not required and not stamp_path.exists():
        return True, "No optional verify stamp"
    if not stamp_path.is_file():
        return False, f"Verify stamp missing: {stamp_path}"
    stamped, head_tree = stamp_path.read_text(encoding="utf-8", errors="replace").strip(), current_head_tree(wt)
    return (True, f"Verify stamp matches HEAD^{{tree}} ({head_tree})") if stamped == head_tree else (False, f"Verify stamp mismatch (stamped={stamped!r}, head_tree={head_tree!r})")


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
        if _run_git_bytes(repo_dir, ["diff", "--cached", "--quiet"], check=False).returncode != 0 or not _ref_exists(repo_dir, "HEAD"):
            _run_git_bytes(repo_dir, ["commit", "-m", msg])
            _run_git_bytes(repo_dir, ["push", "-u", "origin", "HEAD"])
        sha = current_head_sha(repo_dir)
        if not _SHA40_RE.match(sha):
            raise GitError(f"Unexpected commit SHA from Gist push: {sha!r}")
        return sha
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(tmp_dir, ignore_errors=True)
