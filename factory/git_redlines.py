"""L1 Git redline scanning, conflict-marker detection, and verify-stamp helpers."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

_SAFE_ENV_SUFFIXES: tuple[str, ...] = (".example", ".sample")
_WILDCARDS: frozenset[str] = frozenset({"*", "?", "["})
_SECRET_SEG_RE = re.compile(r"^(?:\.env(?:\.[^/\\]+)?|\.config\.json|.*\.(?:pem|key))$", re.I)

GitBytesRunner = Callable[..., subprocess.CompletedProcess[bytes]]


@dataclass(frozen=True)
class RedlineViolation:
    kind: str
    paths: list[str]
    fingerprint: str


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
    return fnmatch.fnmatchcase(value, pattern) or fnmatch.fnmatchcase(
        value.lower(), pattern.lower()
    )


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
        if (
            _fnmatch_ci(norm, pat)
            or (
                pat.startswith("**/") and (_fnmatch_ci(norm, pat[3:]) or _fnmatch_ci(base, pat[3:]))
            )
            or ("/" not in pat and any(_fnmatch_ci(seg, pat) for seg in parts))
        ):
            return True
    return False


def _matches_ratchet_path(rel_path: str, ratchet_paths: Sequence[str]) -> bool:
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    for raw in ratchet_paths:
        target = _normalize_rel_path(raw)
        if target and (
            fnmatch.fnmatchcase(norm, target)
            if any(c in target for c in _WILDCARDS)
            else norm == target
        ):
            return True
    return False


def _hash_chunk(hasher: hashlib._Hash, tag: bytes, payload: bytes) -> None:
    hasher.update(tag + b":" + str(len(payload)).encode("ascii") + b":" + payload + b"\0")


def collect_diff_entries(
    worktree: Path, merge_base: str, run_git_bytes: GitBytesRunner
) -> list[tuple[str, str, str | None]]:
    entries: list[tuple[str, str, str | None]] = []
    raw = run_git_bytes(worktree, ["diff", "--name-status", "-M", "-z", merge_base]).stdout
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


def list_untracked_files(worktree: Path, run_git_bytes: GitBytesRunner) -> list[str]:
    out = run_git_bytes(worktree, ["ls-files", "--others", "--exclude-standard", "-z"]).stdout
    files = [
        _normalize_rel_path(t.decode("utf-8", errors="surrogateescape"))
        for t in out.split(b"\0")
        if t
    ]
    return sorted(f for f in files if f)


def check_conflict_markers(worktree: Path, run_git_bytes: GitBytesRunner) -> list[str]:
    wt, hits = Path(worktree), set()
    for args in (["diff", "--check"], ["diff", "--cached", "--check"]):
        for ln in (
            run_git_bytes(wt, args, check=False)
            .stdout.decode("utf-8", errors="replace")
            .splitlines()
        ):
            if "leftover conflict marker" in ln and (path := ln.split(":", 1)[0].strip()):
                hits.add(path)
    return sorted(hits)


def compute_ratchet_fingerprint(
    worktree: Path, merge_base: str, ratchet_paths: list[str], run_git_bytes: GitBytesRunner
) -> str:
    h = hashlib.sha256()
    for rel in sorted(ratchet_paths):
        rel_bytes = rel.encode("utf-8", errors="surrogateescape")
        base_proc = run_git_bytes(
            worktree, ["rev-parse", "--quiet", f"{merge_base}:{rel}"], check=False
        )
        base_blob = base_proc.stdout.strip() if base_proc.returncode == 0 else b"MISSING"
        _hash_chunk(h, b"RATCHET_BASE", rel_bytes + b"\0" + base_blob)
        full = worktree / rel
        if full.is_symlink():
            _hash_chunk(
                h,
                b"RATCHET_LINK",
                rel_bytes + b"\0" + os.readlink(full).encode("utf-8", errors="surrogateescape"),
            )
        elif full.is_file():
            _hash_chunk(h, b"RATCHET_FILE", rel_bytes + b"\0" + full.read_bytes())
        else:
            _hash_chunk(h, b"RATCHET_MISSING", rel_bytes)
    return h.hexdigest()


def scan_redlines(
    worktree: Path,
    merge_base: str,
    *,
    ratchet_paths: list[str],
    forbidden_globs: list[str],
    allowed_ratchet_fingerprint: str | None = None,
    run_git_bytes: GitBytesRunner,
) -> list[RedlineViolation]:
    wt = Path(worktree).resolve()
    forbidden_hits: set[str] = set()
    ratchet_hits: set[str] = set()
    for status, path1, path2 in collect_diff_entries(wt, merge_base, run_git_bytes):
        candidates = [p for p in (path1, path2) if p]
        if any(_matches_ratchet_path(p, ratchet_paths) for p in candidates):
            ratchet_hits.update(candidates)
        if status != "D":
            forbidden_hits.update(p for p in candidates if _is_forbidden_path(p, forbidden_globs))
    for rel in list_untracked_files(wt, run_git_bytes):
        if _matches_ratchet_path(rel, ratchet_paths):
            ratchet_hits.add(rel)
        if _is_forbidden_path(rel, forbidden_globs):
            forbidden_hits.add(rel)
    hist_out = run_git_bytes(
        wt,
        ["log", "--format=", "--name-only", "--diff-filter=d", "-z", "-m", f"{merge_base}..HEAD"],
    ).stdout
    for tok in hist_out.split(b"\0"):
        rel = _normalize_rel_path(tok.decode("utf-8", errors="surrogateescape").lstrip("\n"))
        if rel and _is_forbidden_path(rel, forbidden_globs):
            forbidden_hits.add(rel)
    violations: list[RedlineViolation] = []
    if forbidden_hits:
        sorted_forbidden = sorted(forbidden_hits)
        fp = hashlib.sha256(
            ("forbidden_path\0" + "\0".join(sorted_forbidden)).encode(
                "utf-8", errors="surrogateescape"
            )
        ).hexdigest()
        violations.append(
            RedlineViolation(kind="forbidden_path", paths=sorted_forbidden, fingerprint=fp)
        )
    if ratchet_hits:
        sorted_ratchet = sorted(ratchet_hits)
        fp_ratchet = compute_ratchet_fingerprint(wt, merge_base, sorted_ratchet, run_git_bytes)
        if allowed_ratchet_fingerprint is None or fp_ratchet != allowed_ratchet_fingerprint:
            violations.append(
                RedlineViolation(
                    kind="ratchet_modified", paths=sorted_ratchet, fingerprint=fp_ratchet
                )
            )
    return violations
