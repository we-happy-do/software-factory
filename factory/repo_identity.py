"""L1 canonical Git repository identity, shared repo admin lock, credential probe, and baseline ancestry."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import secrets
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from factory.cmd_runner import clean_subprocess_env
from factory.store import RunStore

__all__ = [
    "GitError",
    "WorktreeOwner",
    "check_git_credential_for_host",
    "cleanup_fingerprint",
    "external_branch",
    "fetch_and_check_base_included",
    "main_checkout",
    "repo_git_admin_lock",
    "repo_identity_lock_key",
    "resolve_repo_identity",
    "resolve_worktree_branch",
    "resolve_worktree_real_path",
    "retention_destination",
]


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    timeout_sec: int = 30,
) -> subprocess.CompletedProcess[str]:
    env = clean_subprocess_env(
        overrides={"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "LANG": "C"},
        cwd=cwd,
    )
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=timeout_sec,
    )


def resolve_repo_identity(path: Path | str) -> tuple[str | None, str | None]:
    """Return canonical resolved `--git-common-dir` path for `path`, or `(None, reason)` on failure."""
    try:
        target = Path(path).expanduser()
        if not target.is_dir():
            return None, f"Repository path does not exist or is not a directory: {target}"
        resolved = target.resolve()
        proc = _run_git(resolved, ["rev-parse", "--git-common-dir"], timeout_sec=15)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"Failed to resolve git common dir for {path}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"rc={proc.returncode}"
        return None, f"Not a valid git repository ({resolved}): {detail}"
    raw_common = proc.stdout.strip()
    if not raw_common:
        return None, f"Empty git common dir for {resolved}"
    common_path = Path(raw_common)
    if not common_path.is_absolute():
        common_path = resolved / common_path
    try:
        return str(common_path.resolve()), None
    except OSError as exc:
        return None, f"Failed to normalize git common dir {common_path}: {exc}"


def repo_identity_lock_key(identity: str) -> str:
    """Return a deterministic 24-char SHA-256 hex digest key for a canonical repo identity."""
    return hashlib.sha256(identity.encode("utf-8", errors="surrogateescape")).hexdigest()[:24]


def resolve_worktree_real_path(path: Path | str | None) -> str | None:
    """Normalize a worktree path to its resolved real path, or None if empty."""
    if path is None:
        return None
    raw = str(path).strip()
    if not raw:
        return None
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return os.path.realpath(os.path.expanduser(raw))


def resolve_worktree_branch(worktree: Path | str) -> str | None:
    """Return the checked-out branch name for `worktree`, or None if detached/unreadable."""
    try:
        wt = Path(worktree).expanduser()
        if not wt.is_dir():
            return None
        proc = _run_git(wt.resolve(), ["rev-parse", "--abbrev-ref", "HEAD"], timeout_sec=10)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    branch = proc.stdout.strip()
    if not branch or branch == "HEAD":
        return None
    return branch


@contextmanager
def repo_git_admin_lock(repo_root: Path | str) -> Iterator[None]:
    """Acquire a short blocking kernel flock on `<git-common-dir>/info/.factory-git-admin.lock`.

    Best-effort skips locking only when `repo_root` is not a valid git repository so callers
    retain their existing non-git error handling paths.
    """
    identity, _ = resolve_repo_identity(repo_root)
    if identity is None:
        yield
        return
    lock_path = Path(identity) / "info" / ".factory-git-admin.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        locked = True
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def fetch_and_check_base_included(
    worktree: Path | str,
    base_branch: str,
    *,
    timeout_sec: int = 120,
) -> tuple[bool, str, str]:
    """Fetch `origin/<base_branch>` when `origin` exists and check if HEAD includes it.

    Returns `(is_ancestor, base_sha, base_ref)`. Raises `RuntimeError` on git/fetch error.
    """
    wt = Path(worktree).expanduser().resolve()
    norm_base = base_branch.strip().removeprefix("origin/")
    if not norm_base:
        raise RuntimeError("base_branch must be non-empty")
    try:
        has_origin = _run_git(wt, ["remote", "get-url", "origin"], timeout_sec=15).returncode == 0
        if has_origin:
            full_remote_ref = f"refs/remotes/origin/{norm_base}"
            refspec = f"+refs/heads/{norm_base}:{full_remote_ref}"
            with repo_git_admin_lock(wt):
                fetch_proc = _run_git(wt, ["fetch", "origin", refspec], timeout_sec=timeout_sec)
                if fetch_proc.returncode != 0:
                    detail = (fetch_proc.stderr or fetch_proc.stdout).strip() or f"rc={fetch_proc.returncode}"
                    raise RuntimeError(f"git fetch origin {norm_base} failed: {detail}")
                sha_proc = _run_git(wt, ["rev-parse", f"{full_remote_ref}^{{commit}}"], timeout_sec=15)
            base_ref = f"origin/{norm_base}"
        else:
            if _run_git(wt, ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{norm_base}"]).returncode == 0:
                base_ref = f"origin/{norm_base}"
            elif (
                _run_git(wt, ["rev-parse", "--verify", "--quiet", f"refs/heads/{norm_base}"]).returncode == 0
                or _run_git(wt, ["rev-parse", "--verify", "--quiet", f"{norm_base}^{{commit}}"]).returncode == 0
            ):
                base_ref = norm_base
            else:
                raise RuntimeError(f"Base branch ref not found in {wt}: {base_branch!r}")
            sha_proc = _run_git(wt, ["rev-parse", f"{base_ref}^{{commit}}"], timeout_sec=15)

        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            detail = (sha_proc.stderr or sha_proc.stdout).strip() or f"rc={sha_proc.returncode}"
            raise RuntimeError(f"Failed to resolve {base_ref} commit SHA: {detail}")
        base_sha = sha_proc.stdout.strip()

        anc_proc = _run_git(wt, ["merge-base", "--is-ancestor", base_sha, "HEAD"], timeout_sec=15)
        if anc_proc.returncode == 0:
            return True, base_sha, base_ref
        if anc_proc.returncode == 1:
            return False, base_sha, base_ref
        detail = (anc_proc.stderr or anc_proc.stdout).strip() or f"rc={anc_proc.returncode}"
        raise RuntimeError(f"git merge-base --is-ancestor {base_sha} HEAD failed: {detail}")
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git operation timed out in {wt}: {exc}") from exc
    except OSError as exc:
        raise RuntimeError(f"git operation failed in {wt}: {exc}") from exc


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
            capture_output=True,
            env=env,
            check=False,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return False, f"git credential fill timed out for {clean_host} after {timeout_sec}s"
    except OSError as exc:
        return False, f"git credential fill failed for {clean_host}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip() or f"rc={proc.returncode}"
        return False, f"git credential fill failed for {clean_host} ({detail}); run `gh auth setup-git`"
    kv = {
        k.strip(): v.strip()
        for ln in proc.stdout.decode("utf-8", errors="replace").splitlines()
        if "=" in ln
        for k, _, v in [ln.partition("=")]
    }
    if not kv.get("password"):
        return False, f"No git credential password resolved for {clean_host}; run `gh auth setup-git`"
    return True, f"git credential ready for {clean_host}"


def main_checkout(root: Path, wt: Path) -> Path:
    """Require exact Git checkouts of one non-bare repository, isolating wt from main."""
    root = root.expanduser().resolve(strict=True)
    wt = wt.resolve(strict=True)
    common, _ = resolve_repo_identity(root)
    if not common or resolve_repo_identity(wt)[0] != common:
        raise ValueError("Different repositories")
    proc = _run_git(root, ["worktree", "list", "--porcelain", "-z"])
    if proc.returncode or not proc.stdout.endswith("\0\0"):
        raise ValueError("Incomplete worktree list")
    records = [entry.split("\0") for entry in proc.stdout[:-2].split("\0\0")]
    if "bare" in records[0] or any(not row[0].startswith("worktree /") for row in records):
        raise ValueError("Missing main checkout")
    paths = [Path(row[0].removeprefix("worktree ")) for row in records]
    main = paths[0]
    if wt in (main, root) or any(paths.count(p) != 1 for p in (root, wt, main)):
        raise ValueError("Expected an independent worktree root")
    if main.resolve(strict=True) != main or resolve_repo_identity(main)[0] != common:
        raise ValueError("Main checkout no longer matches")
    for checkout in {main, root, wt}:
        top = _run_git(checkout, ["rev-parse", "--show-toplevel"])
        if top.returncode or top.stdout.removesuffix("\n") != str(checkout):
            raise ValueError("Redirected Git checkout")
    return main


def cleanup_fingerprint(wt: Path) -> str:
    """Cover staged objects and all checkout entries without opening files or following links."""
    index = _run_git(wt, ["ls-files", "--stage", "-z"])
    if index.returncode:
        raise ValueError("Unreadable worktree index")
    digest = hashlib.sha256(index.stdout.encode())

    def fail(exc: OSError) -> None:
        raise exc

    for parent, dirs, files, fd in os.fwalk(wt, onerror=fail):
        dirs.sort()
        for name in [".", *dirs, *sorted(files)]:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            metadata = (
                info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns,
            )
            digest.update(os.fsencode(parent) + b"\0" + os.fsencode(name) + b"\0")
            digest.update(repr(metadata).encode())
    return digest.hexdigest()


class GitError(RuntimeError):
    """Git command, checkout identity or setup failure."""


def retention_destination(wt: Path, expected: tuple[str, str]) -> Path:
    """Check the original checkout only. Git move changes paths and inode metadata."""
    def query(*args: str) -> str:
        proc = _run_git(wt, args)
        if proc.returncode:
            raise GitError("Cannot verify worktree for retention")
        return proc.stdout

    if expected != (query("rev-parse", "HEAD").strip(), cleanup_fingerprint(wt)):
        raise GitError("Worktree changed since cleanup started")
    if query("ls-files", "--others", "-z"):
        raise GitError("Worktree contains untracked files (including ignored files)")
    entries = query("ls-files", "-v", "-z").split("\0")
    if any(item[:1].islower() or item.startswith("S") for item in entries):
        raise GitError("Index contains assume-unchanged or skip-worktree entries")
    if query("--no-optional-locks", "status", "--porcelain"):
        raise GitError("Dirty worktree")
    dest = wt.with_name(wt.name + ".retained")
    if os.path.lexists(dest):
        raise GitError(f"Recovery path occupied: {dest}")
    return dest


def external_branch(wt: Path, base: str) -> str:
    branch = resolve_worktree_branch(wt)
    if not branch:
        raise GitError(f"Invalid or detached worktree: {wt}")
    if branch in {base.strip(), base.strip().removeprefix("origin/")}:
        raise GitError(f"Existing worktree must not be on base branch {branch!r}: {wt}")
    status = _run_git(wt, ["status", "--porcelain"])
    if status.returncode or status.stdout:
        raise GitError(f"Existing worktree has uncommitted changes: {wt}")
    return branch


@dataclass(frozen=True)
class WorktreeOwner:
    """Creation receipt outside the checkout plus a per-add marker Git removes with it."""

    root: Path
    run_id: str
    branch: str

    @property
    def path(self) -> Path:
        return self.root / ".worktrees" / f"factory-{self.run_id}"

    @property
    def receipt(self) -> Path:
        if not self.run_id or self.run_id in {".", ".."} or Path(self.run_id).name != self.run_id:
            raise GitError("Invalid worktree run ID")
        return self.root / ".factory" / "runs" / self.run_id / "worktree-owner.json"

    def check_destination(self) -> None:
        if self.receipt.resolve() != self.receipt or self.path.resolve() != self.path:
            raise GitError("Redirected worktree or receipt")

    def _identity(self, wt: Path) -> tuple[Path, dict]:
        self.check_destination()
        if wt != self.path or not wt.is_dir() or (wt / ".git").is_symlink():
            raise GitError("Unexpected factory checkout")
        common, _ = resolve_repo_identity(self.root)
        proc = _run_git(wt, ["rev-parse", "--absolute-git-dir", "--show-toplevel", "--abbrev-ref", "HEAD"])
        lines = proc.stdout.splitlines()
        if not common or proc.returncode or len(lines) != 3 or lines[1:] != [str(wt), self.branch]:
            raise GitError("Worktree path or branch changed")
        admin = Path(lines[0])
        if admin.resolve(strict=True) != admin or admin.parent != Path(common) / "worktrees":
            raise GitError("Unexpected Git administration directory")
        tree, git = wt.stat(), admin.stat()
        return admin, {
            "run_id": self.run_id, "branch": self.branch, "path": str(wt), "git_dir": str(admin),
            "tree_id": [tree.st_dev, tree.st_ino], "git_id": [git.st_dev, git.st_ino],
        }

    def record_creation(self) -> None:
        """Called only after our own successful Git add under the repository lock."""
        admin, identity = self._identity(self.path)
        nonce = secrets.token_hex(16)
        (admin / ("factory-owner-" + nonce)).touch(mode=0o600, exist_ok=False)
        RunStore.write_json_atomic(self.receipt, dict(identity, nonce=nonce))

    def verify(self, wt: Path) -> None:
        try:
            admin, identity = self._identity(wt)
            receipt = RunStore.read_json_strict(self.receipt)
            nonce = receipt.pop("nonce", None)
            if identity == receipt and isinstance(nonce, str) and len(nonce) == 32 and "/" not in nonce:
                marker = admin / ("factory-owner-" + nonce)
                if not marker.is_symlink() and marker.is_file():
                    return
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
            pass
        raise GitError("Worktree identity changed or creation receipt missing. Restore the original checkout.")
