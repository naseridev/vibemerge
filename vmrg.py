#!/usr/bin/env python3

from __future__ import annotations

import ast
import codecs
import json
import os
import re
import shutil
import sys
import tempfile
import time
from argparse import ArgumentParser, RawDescriptionHelpFormatter
from dataclasses import dataclass
from difflib import SequenceMatcher
from fnmatch import fnmatch
from pathlib import Path
from typing import Iterable

VERSION = "5.0.0"
MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_TOTAL_SIZE = 256 * 1024 * 1024
BINARY_SNIFF_BYTES = 8192
GITIGNORE_NAME = ".gitignore"
ALWAYS_IGNORED_DIRS = frozenset(
    {".git", "__pycache__", "node_modules", ".venv", "venv"}
)
PATCH_COVERAGE_WARN = 0.65

_T = "vm"
TAG_FILE_OPEN = f"<{_T}:file"
TAG_FILE_CLOSE = f"</{_T}:file>"
TAG_PATCH_OPEN = f"<{_T}:patch"
TAG_PATCH_CLOSE = f"</{_T}:patch>"
TAG_SEARCH_OPEN = f"<{_T}:search>"
TAG_SEARCH_CLOSE = f"</{_T}:search>"
TAG_REPLACE_OPEN = f"<{_T}:replace>"
TAG_REPLACE_CLOSE = f"</{_T}:replace>"
TAG_NO_CHANGES = f"<{_T}:no_changes />"
TAG_END = f"<{_T}:end />"

DRIVE_RE = re.compile(r"^[A-Za-z]:")
BLOCK_TAG_RE = re.compile(rf'^<{_T}:(?P<kind>file|patch)\s+path="(?P<path>[^"]+)"\s*>$')
SINGLE_TAG_RE = re.compile(
    rf'^<{_T}:(?P<kind>delete|mkdir|rmdir)\s+path="(?P<path>[^"]+)"\s*/?>$'
)
RENAME_TAG_RE = re.compile(
    rf'^<{_T}:rename\s+from="(?P<src>[^"]+)"\s+to="(?P<dst>[^"]+)"\s*/?>$'
)


def build_ai_directive() -> str:
    return (
        "================================================================================\n"
        "SYSTEM INSTRUCTION FOR AI (VibeMerge v5 Protocol)\n"
        "Your reply will be parsed and applied automatically to the project.\n"
        "Place every tag at column 0. Do NOT wrap the reply in markdown fences or add commentary.\n\n"
        "1. CREATE OR FULL-REPLACE A FILE (new files or >60% edits):\n"
        f'  <{_T}:file path="relative/path/file.ext">\n'
        "  ...complete file content...\n"
        f"  </{_T}:file>\n\n"
        "2. PATCH AN EXISTING FILE (targeted edits <60%):\n"
        f'  <{_T}:patch path="relative/path/file.ext">\n'
        f"  <{_T}:search>\n"
        "  exact existing lines copied verbatim with unique context\n"
        f"  </{_T}:search>\n"
        f"  <{_T}:replace>\n"
        "  replacement lines (empty to delete)\n"
        f"  </{_T}:replace>\n"
        f"  </{_T}:patch>\n\n"
        "3. RENAME / MOVE (pure move; follow with patch/file if editing):\n"
        f'  <{_T}:rename from="old/path" to="new/path" />\n\n'
        "4. DELETE FILE, CREATE EMPTY DIR, OR REMOVE DIR RECURSIVELY:\n"
        f'  <{_T}:delete path="relative/path/file.ext" />\n'
        f'  <{_T}:mkdir path="relative/empty/dir" />\n'
        f'  <{_T}:rmdir path="relative/dir" />\n\n'
        "5. OUTPUT ONLY CHANGED ITEMS. If no changes are needed:\n"
        f"  {TAG_NO_CHANGES}\n\n"
        "6. ALWAYS END YOUR REPLY WITH THIS EXACT FINAL LINE:\n"
        f"  {TAG_END}\n"
        "================================================================================\n\n"
    )


def continuation_directive(part: int) -> str:
    return (
        "================================================================================\n"
        f"VIBEMERGE CONTINUATION - PART {part}\n"
        "This file continues the same project from Part 1. All instructions apply.\n"
        "================================================================================\n\n"
    )


class VibeError(ValueError):
    pass


class Logger:
    COLORS = {
        "ok": "32",
        "warn": "33",
        "err": "31",
        "info": "36",
        "dim": "2",
        "bold": "1",
    }

    def __init__(self, quiet: bool = False, stream=None) -> None:
        self.quiet = quiet
        self.stream = stream or sys.stdout
        is_tty = hasattr(self.stream, "isatty") and self.stream.isatty()
        self.color = (
            is_tty and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
        )

    def paint(self, text: str, role: str) -> str:
        code = self.COLORS.get(role, "")
        return f"\033[{code}m{text}\033[0m" if self.color and code else text

    def header(self, title: str) -> None:
        if not self.quiet:
            print(f"\n{self.paint(title, 'bold')}", file=self.stream)

    def kv(self, key: str, value: str, role: str = "") -> None:
        if not self.quiet:
            val = self.paint(value, role) if role else value
            print(f"  {self.paint(key + ':', 'dim'):<24} {val}", file=self.stream)

    def item(self, tag: str, text: str, role: str = "dim") -> None:
        if not self.quiet:
            print(f"  {self.paint(tag, role)} {text}", file=self.stream)


def format_bytes(size: int) -> str:
    val = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{size} B"


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    utf8_len = len(text.encode("utf-8"))
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return max(1, (ascii_chars // 4) + ((utf8_len - ascii_chars) // 2))


def count_lines(text: str) -> int:
    return len(text.splitlines())


def diff_line_counts(old_text: str | None, new_text: str | None) -> tuple[int, int]:
    old_lines = normalize_newlines(old_text).splitlines() if old_text else []
    new_lines = normalize_newlines(new_text).splitlines() if new_text else []
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in SequenceMatcher(
        None, old_lines, new_lines
    ).get_opcodes():
        if tag in ("replace", "insert"):
            added += j2 - j1
        if tag in ("replace", "delete"):
            removed += i2 - i1
    return added, removed


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def self_paths() -> set[Path]:
    paths: set[Path] = set()
    candidates = [getattr(sys.modules[__name__], "__file__", None)]
    if sys.argv:
        candidates.append(sys.argv[0])
    for item in candidates:
        if item:
            try:
                paths.add(Path(item).resolve())
            except OSError:
                pass
    return paths


def sanitize_rel_path(raw: str) -> Path | None:
    cleaned = DRIVE_RE.sub("", raw.strip().strip("\"'`").replace("\\", "/")).lstrip("/")
    parts = [
        seg.strip() for seg in cleaned.split("/") if seg.strip() and seg.strip() != "."
    ]
    if not parts or any(seg == ".." or "\x00" in seg for seg in parts):
        return None
    return Path(*parts)


def is_safe_inside(dest: Path, root: Path) -> bool:
    try:
        resolved_root = root.resolve()
        if not dest.resolve(strict=False).is_relative_to(resolved_root):
            return False
        cur = resolved_root
        for part in dest.relative_to(root).parts:
            cur = cur / part
            if cur.is_symlink() and not cur.resolve(strict=False).is_relative_to(
                resolved_root
            ):
                return False
        return True
    except (OSError, ValueError):
        return False


def read_text_file(path: Path) -> str | None:
    try:
        size = path.stat().st_size
        if size > MAX_FILE_SIZE:
            return None
        if size == 0:
            return ""
        raw = path.read_bytes()
    except OSError:
        return None

    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return None

    if b"\x00" in raw[:BINARY_SNIFF_BYTES]:
        return None

    encoding = "utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf-8"
    return raw.decode(encoding, errors="replace")


def validate_syntax(rel: Path, content: str) -> str | None:
    if not content.strip():
        return None
    ext = rel.suffix.lower()
    if ext == ".py":
        try:
            ast.parse(content)
        except SyntaxError as exc:
            return f"Python syntax error at line {exc.lineno}: {exc.msg}"
        except (ValueError, RecursionError):
            return "Python parse failure"
    elif ext == ".json":
        try:
            json.loads(content)
        except ValueError as exc:
            return f"Invalid JSON: {exc}"
    return None


def under_git(path: Path) -> bool:
    cur = path.resolve()
    return any((p / ".git").exists() for p in (cur, *cur.parents))


def atomic_write(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".vm_tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def copy_snapshot(src: Path, dest: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dest, symlinks=True)
    else:
        shutil.copy2(src, dest)


@dataclass(frozen=True)
class IgnorePattern:
    pattern: str
    negated: bool
    dir_only: bool
    anchored: bool


def load_ignore_file(path: Path) -> tuple[IgnorePattern, ...]:
    if not path.is_file():
        return ()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()

    patterns: list[IgnorePattern] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated or line.startswith("\\"):
            line = line[1:]
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        anchored = line.startswith("/") or "/" in line
        line = line.lstrip("/")
        if line:
            patterns.append(IgnorePattern(line, negated, dir_only, anchored))
    return tuple(patterns)


class IgnoreEngine:
    def __init__(self, ignore_arg: str | None = None) -> None:
        self.filename = Path(ignore_arg).name if ignore_arg else GITIGNORE_NAME
        self.scoped_rules: list[tuple[Path, tuple[IgnorePattern, ...]]] = []
        self.loaded: set[Path] = set()
        self.global_patterns: tuple[IgnorePattern, ...] = ()

        if ignore_arg:
            explicit = Path(ignore_arg).resolve()
            if explicit.is_file():
                self.global_patterns = load_ignore_file(explicit)
                self.loaded.add(explicit)

    def register_root(self, directory: Path) -> None:
        if self.global_patterns:
            self.scoped_rules.append((directory, self.global_patterns))
        self.load_dir(directory)

    def load_dir(self, directory: Path) -> None:
        candidate = directory / self.filename
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        if resolved in self.loaded:
            return
        patterns = load_ignore_file(candidate)
        if patterns:
            self.loaded.add(resolved)
            self.scoped_rules.append((directory, patterns))

    def is_ignored(self, path: Path, is_dir: bool) -> bool:
        verdict = False
        name = path.name
        for scope, patterns in self.scoped_rules:
            if not path.is_relative_to(scope):
                continue
            rel = path.relative_to(scope).as_posix()
            for pat in patterns:
                if pat.dir_only and not is_dir:
                    continue
                if pat.anchored:
                    matched = fnmatch(rel, pat.pattern) or fnmatch(
                        rel, f"{pat.pattern}/*"
                    )
                else:
                    matched = (
                        fnmatch(name, pat.pattern)
                        or fnmatch(rel, pat.pattern)
                        or fnmatch(rel, f"*/{pat.pattern}")
                    )
                if matched:
                    verdict = not pat.negated
        return verdict


def render_tree(rel_paths: Iterable[str]) -> str:
    tree: dict = {}
    for rel in sorted(rel_paths):
        node = tree
        parts = rel.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part + "/", {})
        node[parts[-1]] = None

    lines: list[str] = []

    def walk(node: dict, depth: int) -> None:
        for name in sorted(k for k, v in node.items() if v is not None):
            lines.append("  " * depth + name)
            walk(node[name], depth + 1)
        for name in sorted(k for k, v in node.items() if v is None):
            lines.append("  " * depth + name)

    walk(tree, 0)
    return (
        "================================================================================\n"
        "PROJECT STRUCTURE\n"
        + "\n".join(lines)
        + "\n================================================================================\n\n"
    )


def default_output_path(paths: list[str]) -> Path:
    first = Path(paths[0]).resolve()
    base = first.stem if first.is_file() else first.name
    safe = (
        "".join(c if (c.isalnum() or c in "-_") else "_" for c in base).strip("_")
        or "vibemerge"
    )
    return (Path.cwd() / f"{safe}_merged.txt").resolve()


class MergeEngine:
    def __init__(
        self,
        paths: list[str],
        output: str | None,
        ignore: str | None,
        ai_format: bool,
        system_file: str | None,
        message: str | None,
        split_tokens: int | None,
        quiet: bool,
    ) -> None:
        self.raw_paths = paths
        self.output = Path(output).resolve() if output else default_output_path(paths)
        self.ignore = IgnoreEngine(ignore)
        self.ai_format = ai_format
        self.system_file = Path(system_file).resolve() if system_file else None
        self.message = message
        self.split_tokens = split_tokens
        self.log = Logger(quiet)

    def _is_excluded(self, path: Path, excluded: set[Path]) -> bool:
        part_prefix = f"{self.output.stem}_part"
        return path in excluded or (
            path.parent == self.output.parent
            and path.suffix == self.output.suffix
            and path.stem.startswith(part_prefix)
        )

    def _collect_entries(self) -> list[tuple[Path, str]]:
        resolved = [Path(p).resolve() for p in self.raw_paths]
        for p in resolved:
            if not p.exists():
                raise VibeError(f"Path does not exist: {p}")

        if len(resolved) == 1 and resolved[0].is_dir():
            common_base = resolved[0]
        else:
            parents = [p if p.is_dir() else p.parent for p in resolved]
            try:
                common_base = Path(os.path.commonpath([str(p) for p in parents]))
            except ValueError:
                common_base = Path.cwd().resolve()

        excluded = self_paths() | {self.output}
        if self.system_file:
            excluded.add(self.system_file)

        candidates: list[Path] = []
        seen: set[Path] = set()

        for p in resolved:
            if p.is_file():
                if not self._is_excluded(p, excluded) and p not in seen:
                    seen.add(p)
                    candidates.append(p)
            elif p.is_dir():
                self.ignore.register_root(p)
                for root_str, dirs, filenames in os.walk(p):
                    root_path = Path(root_str)
                    if root_path != p:
                        self.ignore.load_dir(root_path)
                    dirs[:] = sorted(
                        d
                        for d in dirs
                        if d not in ALWAYS_IGNORED_DIRS
                        and not self.ignore.is_ignored(root_path / d, is_dir=True)
                    )
                    for fname in sorted(filenames):
                        fpath = root_path / fname
                        if (
                            fpath not in seen
                            and not self._is_excluded(fpath, excluded)
                            and not self.ignore.is_ignored(fpath, is_dir=False)
                        ):
                            seen.add(fpath)
                            candidates.append(fpath)

        entries: list[tuple[Path, str]] = []
        total_bytes = 0
        for fpath in candidates:
            try:
                fsize = fpath.stat().st_size
            except OSError:
                continue
            if total_bytes + fsize > MAX_TOTAL_SIZE:
                self.log.item(
                    "!", "Total size limit reached; remaining files skipped", "warn"
                )
                break
            try:
                rel = fpath.relative_to(common_base).as_posix()
            except ValueError:
                rel = fpath.name
            entries.append((fpath, rel))
            total_bytes += fsize

        return sorted(entries, key=lambda item: item[1])

    def _read_preamble(self, rels: Iterable[str]) -> str:
        pieces: list[str] = []
        if self.system_file:
            try:
                text = self.system_file.read_text(
                    encoding="utf-8", errors="replace"
                ).strip()
            except OSError as exc:
                raise VibeError(f"Cannot read system file {self.system_file}: {exc}")
            if text:
                pieces.append(f"{text}\n\n")
        if self.ai_format:
            pieces.append(build_ai_directive())
        pieces.append(render_tree(rels))
        return "".join(pieces)

    def _read_task_block(self) -> str:
        if not self.message:
            return ""
        text = sys.stdin.read().strip() if self.message == "-" else self.message.strip()
        if not text:
            return ""
        return (
            "\n================================================================================\n"
            f"TASK\n{text}\n"
            "================================================================================\n"
        )

    def _part_path(self, index: int) -> Path:
        if not self.split_tokens:
            return self.output
        return self.output.with_name(
            f"{self.output.stem}_part{index}{self.output.suffix}"
        )

    def run(self) -> list[Path]:
        start = time.monotonic()
        valid_files: list[tuple[str, str]] = []
        total_bytes = 0
        total_lines = 0

        for fpath, rel in self._collect_entries():
            content = read_text_file(fpath)
            if content is None:
                continue
            content = normalize_newlines(content)
            valid_files.append((rel, content))
            total_bytes += len(content.encode("utf-8"))
            total_lines += count_lines(content)

        if not valid_files:
            raise VibeError("No valid text files found to merge.")

        self.output.parent.mkdir(parents=True, exist_ok=True)
        preamble = self._read_preamble(rel for rel, _ in valid_files)
        task_block = self._read_task_block()

        sections: list[tuple[str, int]] = []
        for rel, content in valid_files:
            body = (
                content if (not content or content.endswith("\n")) else content + "\n"
            )
            block = f'{TAG_FILE_OPEN} path="{rel}">\n{body}{TAG_FILE_CLOSE}\n\n'
            sections.append((block, estimate_tokens(block)))

        chunks: list[list[str]] = [[]]
        current_tokens = estimate_tokens(preamble)
        for block, tok in sections:
            if (
                self.split_tokens
                and chunks[-1]
                and current_tokens + tok > self.split_tokens
            ):
                chunks.append([])
                current_tokens = estimate_tokens(continuation_directive(len(chunks)))
            chunks[-1].append(block)
            current_tokens += tok

        parts: list[Path] = []
        total_tokens = 0
        for idx, chunk in enumerate(chunks, 1):
            path = self._part_path(idx)
            header = preamble if idx == 1 else continuation_directive(idx)
            footer = task_block if idx == len(chunks) else ""
            full_text = header + "".join(chunk) + footer + f"\n{TAG_END}\n"
            path.write_text(full_text, encoding="utf-8", newline="\n")
            total_tokens += estimate_tokens(full_text)
            parts.append(path)

        elapsed = time.monotonic() - start
        self.log.header("MERGE COMPLETE")
        self.log.kv("Files merged", f"{len(valid_files):,}", "ok")
        self.log.kv("Total lines", f"{total_lines:,}")
        self.log.kv("Total size", format_bytes(total_bytes))
        self.log.kv("Est. tokens", f"~{total_tokens:,}")
        self.log.kv("Elapsed", f"{elapsed:.2f}s")
        for p in parts:
            self.log.kv("Output", str(p), "info")
        return parts


@dataclass(frozen=True)
class Operation:
    kind: str
    path: str
    dest_path: str = ""
    content: str = ""
    hunks: tuple[tuple[str, str], ...] = ()


def strip_outer_fence(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    if (
        end - start >= 2
        and lines[start].lstrip().startswith("```")
        and lines[end - 1].strip() == "```"
    ):
        return lines[start + 1 : end - 1]
    return lines[start:end]


def parse_patch_body(lines: list[str], rel: str) -> tuple[tuple[str, str], ...]:
    hunks: list[tuple[str, str]] = []
    i, n = 0, len(lines)

    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        if lines[i] != TAG_SEARCH_OPEN:
            raise VibeError(
                f"PATCH {rel}: unexpected line outside {TAG_SEARCH_OPEN}: {lines[i]!r}"
            )
        i += 1
        search_lines: list[str] = []
        while i < n and lines[i] != TAG_SEARCH_CLOSE:
            search_lines.append(lines[i])
            i += 1
        if i >= n:
            raise VibeError(f"PATCH {rel}: missing {TAG_SEARCH_CLOSE}")
        i += 1

        while i < n and not lines[i].strip():
            i += 1
        if i >= n or lines[i] != TAG_REPLACE_OPEN:
            raise VibeError(
                f"PATCH {rel}: expected {TAG_REPLACE_OPEN} after {TAG_SEARCH_CLOSE}"
            )
        i += 1
        replace_lines: list[str] = []
        while i < n and lines[i] != TAG_REPLACE_CLOSE:
            replace_lines.append(lines[i])
            i += 1
        if i >= n:
            raise VibeError(f"PATCH {rel}: missing {TAG_REPLACE_CLOSE}")
        i += 1

        search = "\n".join(search_lines)
        if not search.strip():
            raise VibeError(f"PATCH {rel}: empty {TAG_SEARCH_OPEN} block")
        hunks.append((search, "\n".join(replace_lines)))

    if not hunks:
        raise VibeError(f"PATCH {rel}: contains no hunks")
    return tuple(hunks)


def parse_reply(text: str) -> tuple[list[Operation], bool, bool]:
    lines = strip_outer_fence(normalize_newlines(text).split("\n"))
    ops: list[Operation] = []
    has_end = False
    no_changes = False
    i, n = 0, len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if stripped == TAG_END:
            has_end = True
            i += 1
            continue
        if stripped == TAG_NO_CHANGES:
            no_changes = True
            i += 1
            continue

        m_block = BLOCK_TAG_RE.match(line)
        if m_block:
            kind, raw_path = m_block.group("kind"), m_block.group("path")
            close_tag = TAG_FILE_CLOSE if kind == "file" else TAG_PATCH_CLOSE
            i += 1
            body_lines: list[str] = []
            while i < n and lines[i] != close_tag:
                body_lines.append(lines[i])
                i += 1
            if i >= n:
                raise VibeError(f"Unclosed <{_T}:{kind}> block for {raw_path!r}")
            i += 1

            if kind == "file":
                content = "\n".join(body_lines) + "\n" if body_lines else ""
                ops.append(Operation(kind="file", path=raw_path, content=content))
            else:
                ops.append(
                    Operation(
                        kind="patch",
                        path=raw_path,
                        hunks=parse_patch_body(body_lines, raw_path),
                    )
                )
            continue

        m_single = SINGLE_TAG_RE.match(line)
        if m_single:
            ops.append(
                Operation(kind=m_single.group("kind"), path=m_single.group("path"))
            )
            i += 1
            continue

        m_rename = RENAME_TAG_RE.match(line)
        if m_rename:
            ops.append(
                Operation(
                    kind="rename",
                    path=m_rename.group("src"),
                    dest_path=m_rename.group("dst"),
                )
            )
            i += 1
            continue

        i += 1

    return ops, has_end, no_changes


def find_line_anchored(text: str, search: str) -> list[tuple[int, int]]:
    matches: list[tuple[int, int]] = []
    start, slen, tlen = 0, len(search), len(text)
    while True:
        idx = text.find(search, start)
        if idx == -1:
            break
        end = idx + slen
        if (idx == 0 or text[idx - 1] == "\n") and (end == tlen or text[end] == "\n"):
            matches.append((idx, end))
        start = idx + 1
    return matches


def apply_hunks(
    original: str, hunks: tuple[tuple[str, str], ...], rel: str
) -> tuple[str, float]:
    text = normalize_newlines(original)
    located: list[tuple[int, int, str]] = []

    for idx, (search, replace) in enumerate(hunks, 1):
        hits = find_line_anchored(text, search)
        if not hits:
            raise VibeError(f"PATCH {rel}: hunk {idx} does not match current file")
        if len(hits) > 1:
            raise VibeError(
                f"PATCH {rel}: hunk {idx} matches {len(hits)} places (must be unique)"
            )
        located.append((hits[0][0], hits[0][1], replace))

    located.sort(key=lambda item: item[0])
    for prev, curr in zip(located, located[1:]):
        if prev[1] > curr[0]:
            raise VibeError(f"PATCH {rel}: overlapping search hunks detected")

    coverage = sum(end - start for start, end, _ in located) / max(1, len(text))
    result = text

    for start, end, replace in reversed(located):
        if replace == "":
            if end < len(result) and result[end] == "\n":
                end += 1
            elif start > 0 and result[start - 1] == "\n":
                start -= 1
            result = result[:start] + result[end:]
        else:
            result = result[:start] + replace + result[end:]

    if result and not result.endswith("\n"):
        result += "\n"
    return result, coverage


def detect_project_root(
    reply_files: list[Path], rel_paths: list[Path]
) -> tuple[Path, int]:
    if not rel_paths:
        raise VibeError(
            "No relative paths found; pass target directory explicitly with -o."
        )

    candidates: list[Path] = []
    seen: set[Path] = set()

    def add(p: Path) -> None:
        try:
            r = p.resolve()
        except OSError:
            return
        if r not in seen and r.is_dir():
            seen.add(r)
            candidates.append(r)

    cwd = Path.cwd().resolve()
    add(cwd)
    for rf in reply_files:
        add(rf.parent)
        for anc in rf.parent.parents:
            add(anc)
    try:
        for child in cwd.iterdir():
            if child.is_dir() and child.name not in ALWAYS_IGNORED_DIRS:
                add(child)
    except OSError:
        pass

    scored = [
        (hits, root)
        for root in candidates
        if (hits := sum(1 for rel in rel_paths if (root / rel).exists())) > 0
    ]
    if not scored:
        raise VibeError(
            "Could not auto-detect project root. Run from inside the project or specify -o."
        )

    best = max(s for s, _ in scored)
    winners = [r for s, r in scored if s == best]
    if len(winners) > 1:
        listed = "\n  ".join(str(w) for w in winners)
        raise VibeError(
            f"Ambiguous project root ({best} matched in multiple dirs):\n  {listed}\nUse -o."
        )
    return winners[0], best


class ApplyEngine:
    def __init__(
        self, paths: list[str], output: str | None, dry_run: bool, quiet: bool
    ) -> None:
        self.reply_paths = [Path(p).resolve() for p in paths]
        self.output = Path(output).resolve() if output else None
        self.dry_run = dry_run
        self.log = Logger(quiet)
        self.target: Path = Path.cwd()
        self.virtual_files: dict[Path, str | None] = {}
        self.dir_events: list[tuple] = []
        self.staged: list[dict] = []
        self.stats = {
            k: 0
            for k in (
                "created",
                "updated",
                "patched",
                "renamed",
                "deleted",
                "dirs",
                "unchanged",
                "warnings",
                "lines_added",
                "lines_removed",
            )
        }

    def _resolve_disk(self, path: Path) -> Path | None:
        cur = path
        for ev in reversed(self.dir_events):
            if ev[0] == "mv":
                _, old, new = ev
                if cur == new or cur.is_relative_to(new):
                    cur = old / cur.relative_to(new)
                elif cur == old or cur.is_relative_to(old):
                    return None
            elif ev[0] == "rm" and (cur == ev[1] or cur.is_relative_to(ev[1])):
                return None
        return cur

    def _vread(self, dest: Path) -> str | None:
        if dest in self.virtual_files:
            return self.virtual_files[dest]
        disk = self._resolve_disk(dest)
        return read_text_file(disk) if disk is not None and disk.is_file() else None

    def _vexists_file(self, dest: Path) -> bool:
        if dest in self.virtual_files:
            return self.virtual_files[dest] is not None
        disk = self._resolve_disk(dest)
        return disk is not None and disk.is_file()

    def _vexists_dir(self, dest: Path) -> bool:
        if any(
            v is not None and dest in k.parents for k, v in self.virtual_files.items()
        ):
            return True
        cur = dest
        for ev in reversed(self.dir_events):
            if ev[0] == "mk" and (cur == ev[1] or ev[1].is_relative_to(cur)):
                return True
            if ev[0] == "rm" and (cur == ev[1] or cur.is_relative_to(ev[1])):
                return False
            if ev[0] == "mv":
                _, old, new = ev
                if cur == new or cur.is_relative_to(new):
                    cur = old / cur.relative_to(new)
                elif cur == old or cur.is_relative_to(old):
                    return False
        return cur.is_dir()

    def _check_safe(self, raw: str) -> tuple[Path, Path]:
        rel = sanitize_rel_path(raw)
        if rel is None:
            raise VibeError(f"Unsafe path rejected: {raw!r}")
        dest = self.target / rel
        if not is_safe_inside(dest, self.target):
            raise VibeError(f"Path escapes target directory: {raw!r}")
        return rel, dest

    def _stage_log(self, tag: str, text: str, role: str) -> None:
        self.staged.append({"do": "log", "tag": tag, "text": text, "role": role})

    def _warn_syntax(self, rel: Path, content: str) -> None:
        err = validate_syntax(rel, content)
        if err:
            self.stats["warnings"] += 1
            self._stage_log("!", f"{rel}: {err}", "warn")

    def _stage_all(self, ops: list[Operation]) -> None:
        for op in ops:
            if op.kind == "rename":
                self._stage_rename(op.path, op.dest_path)
                continue
            rel, dest = self._check_safe(op.path)
            if op.kind == "file":
                self._stage_file(rel, dest, op.content)
            elif op.kind == "patch":
                self._stage_patch(rel, dest, op.hunks)
            elif op.kind == "delete":
                self._stage_delete(rel, dest)
            elif op.kind == "mkdir":
                self._stage_mkdir(rel, dest)
            elif op.kind == "rmdir":
                self._stage_rmdir(rel, dest)

    def _stage_file(self, rel: Path, dest: Path, content: str) -> None:
        self._warn_syntax(rel, content)
        existing = self._vread(dest)
        if existing is not None and normalize_newlines(existing) == content:
            self.stats["unchanged"] += 1
            self._stage_log("=", f"{rel} (unchanged)", "dim")
            return
        added, removed = diff_line_counts(existing, content)
        is_new = existing is None
        self.staged.append(
            {
                "do": "write",
                "dest": dest,
                "content": content,
                "tag": "+" if is_new else "~",
                "text": f"{'created' if is_new else 'updated'} {rel}",
                "role": "ok" if is_new else "info",
                "stat": "created" if is_new else "updated",
                "added": added,
                "removed": removed,
            }
        )
        self.virtual_files[dest] = content

    def _stage_patch(
        self, rel: Path, dest: Path, hunks: tuple[tuple[str, str], ...]
    ) -> None:
        current = self._vread(dest)
        if current is None:
            raise VibeError(f"PATCH target does not exist: {rel}")
        new_text, coverage = apply_hunks(current, hunks, str(rel))
        if coverage > PATCH_COVERAGE_WARN:
            self.stats["warnings"] += 1
            self._stage_log(
                "!", f"{rel}: patch covers {int(coverage * 100)}% of file", "warn"
            )
        if new_text == normalize_newlines(current):
            self.stats["unchanged"] += 1
            self._stage_log("=", f"{rel} (unchanged)", "dim")
            return
        added, removed = diff_line_counts(current, new_text)
        self._warn_syntax(rel, new_text)
        self.staged.append(
            {
                "do": "write",
                "dest": dest,
                "content": new_text,
                "tag": "~",
                "text": f"patched {rel} ({len(hunks)} hunk(s))",
                "role": "info",
                "stat": "patched",
                "added": added,
                "removed": removed,
            }
        )
        self.virtual_files[dest] = new_text

    def _stage_delete(self, rel: Path, dest: Path) -> None:
        if not self._vexists_file(dest):
            self.stats["unchanged"] += 1
            self._stage_log("=", f"{rel} (already absent)", "dim")
            return
        existing = self._vread(dest)
        _, removed = diff_line_counts(existing, None)
        self.staged.append(
            {
                "do": "delete",
                "dest": dest,
                "tag": "-",
                "text": f"deleted {rel}",
                "role": "warn",
                "stat": "deleted",
                "removed": removed,
            }
        )
        self.virtual_files[dest] = None

    def _stage_mkdir(self, rel: Path, dest: Path) -> None:
        if self._vexists_file(dest):
            raise VibeError(f"MKDIR conflict: a file already exists at {rel}")
        if self._vexists_dir(dest):
            self.stats["unchanged"] += 1
            return
        self.staged.append(
            {
                "do": "mkdir",
                "dest": dest,
                "tag": "+",
                "text": f"mkdir {rel}/",
                "role": "ok",
                "stat": "dirs",
            }
        )
        self.dir_events.append(("mk", dest))

    def _stage_rmdir(self, rel: Path, dest: Path) -> None:
        if self._vexists_file(dest):
            raise VibeError(f"RMDIR conflict: {rel} is a file, not a directory")
        if not self._vexists_dir(dest):
            self.stats["unchanged"] += 1
            return
        self.staged.append(
            {
                "do": "rmdir",
                "dest": dest,
                "tag": "-",
                "text": f"rmdir {rel}/",
                "role": "warn",
                "stat": "dirs",
            }
        )
        for key in list(self.virtual_files):
            if key.is_relative_to(dest):
                self.virtual_files[key] = None
        self.dir_events.append(("rm", dest))

    def _stage_rename(self, raw_src: str, raw_dst: str) -> None:
        old_rel, src = self._check_safe(raw_src)
        new_rel, dst = self._check_safe(raw_dst)

        if self._vexists_file(src):
            content = self._vread(src)
            self.staged.append(
                {
                    "do": "move",
                    "src": src,
                    "dest": dst,
                    "tag": "~",
                    "text": f"renamed {old_rel} -> {new_rel}",
                    "role": "info",
                    "stat": "renamed",
                }
            )
            self.virtual_files[dst] = content
            self.virtual_files[src] = None
        elif self._vexists_dir(src):
            if self._vexists_file(dst) or self._vexists_dir(dst):
                raise VibeError(
                    f"RENAME conflict: destination {new_rel} already exists"
                )
            self.staged.append(
                {
                    "do": "move",
                    "src": src,
                    "dest": dst,
                    "tag": "~",
                    "text": f"renamed dir {old_rel}/ -> {new_rel}/",
                    "role": "info",
                    "stat": "dirs",
                }
            )
            for key in list(self.virtual_files):
                if key.is_relative_to(src):
                    self.virtual_files[dst / key.relative_to(src)] = (
                        self.virtual_files.pop(key)
                    )
            self.dir_events.append(("mv", src, dst))
        else:
            raise VibeError(f"RENAME source does not exist: {old_rel}")

    def _record_op_stats(self, op: dict) -> None:
        if "stat" in op:
            self.stats[op["stat"]] += 1
        self.stats["lines_added"] += op.get("added", 0)
        self.stats["lines_removed"] += op.get("removed", 0)

    def _execute(self) -> None:
        if self.dry_run:
            for op in self.staged:
                self.log.item(op["tag"], op["text"], op["role"])
                self._record_op_stats(op)
            return

        undo_stack: list = []
        with tempfile.TemporaryDirectory(prefix="vibemerge_tx_") as bak_root:
            bak_dir = Path(bak_root)
            bak_idx = 0

            def snap(p: Path) -> Path:
                nonlocal bak_idx
                bak_idx += 1
                target = bak_dir / f"b_{bak_idx}"
                copy_snapshot(p, target)
                return target

            try:
                for op in self.staged:
                    kind = op["do"]
                    if kind == "log":
                        self.log.item(op["tag"], op["text"], op["role"])
                        continue

                    if kind == "write":
                        dest = op["dest"]
                        if dest.exists():
                            s = snap(dest)
                            undo_stack.append(lambda d=dest, b=s: shutil.copy2(b, d))
                        else:
                            undo_stack.append(lambda d=dest: d.unlink(missing_ok=True))
                        atomic_write(dest, op["content"])

                    elif kind == "delete":
                        dest = op["dest"]
                        s = snap(dest)
                        undo_stack.append(lambda d=dest, b=s: shutil.copy2(b, d))
                        dest.unlink()

                    elif kind == "mkdir":
                        dest = op["dest"]
                        dest.mkdir(parents=True, exist_ok=True)
                        undo_stack.append(
                            lambda d=dest: d.rmdir() if d.is_dir() else None
                        )

                    elif kind == "rmdir":
                        dest = op["dest"]
                        s = snap(dest)
                        undo_stack.append(
                            lambda d=dest, b=s: shutil.copytree(b, d, symlinks=True)
                        )
                        shutil.rmtree(dest)

                    elif kind == "move":
                        src, dest = op["src"], op["dest"]
                        ov = snap(dest) if dest.exists() else None
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(dest))

                        def undo_move(s=src, d=dest, b=ov) -> None:
                            shutil.move(str(d), str(s))
                            if b is not None:
                                copy_snapshot(b, d)

                        undo_stack.append(undo_move)

                    self.log.item(op["tag"], op["text"], op["role"])
                    self._record_op_stats(op)

            except Exception as exc:
                self.log.item("!", f"Apply failed ({exc}); rolling back...", "err")
                for undo in reversed(undo_stack):
                    try:
                        undo()
                    except OSError:
                        pass
                raise VibeError(f"Transaction aborted and rolled back: {exc}") from exc

    def run(self) -> dict[str, int]:
        start = time.monotonic()
        all_ops: list[Operation] = []

        for rp in self.reply_paths:
            if not rp.is_file():
                raise VibeError(f"Reply file not found: {rp}")
            ops, has_end, no_changes = parse_reply(
                rp.read_text(encoding="utf-8", errors="replace")
            )
            if no_changes and not ops:
                self.log.kv("Result", f"No changes required ({rp.name})", "ok")
                continue
            if not ops:
                raise VibeError(f"No valid <{_T}:...> operations found in {rp.name}")
            if not has_end:
                raise VibeError(
                    f"{rp.name} is missing {TAG_END}. Reply appears truncated; nothing applied."
                )
            all_ops.extend(ops)

        if not all_ops:
            return self.stats

        if self.output:
            if self.output.exists() and not self.output.is_dir():
                raise VibeError(f"Target must be a directory: {self.output}")
            self.target = self.output
            if not self.dry_run:
                self.target.mkdir(parents=True, exist_ok=True)
            detected_note = None
        else:
            rels = [
                r for op in all_ops if (r := sanitize_rel_path(op.path)) is not None
            ]
            self.target, score = detect_project_root(self.reply_paths, rels)
            detected_note = f"{self.target} ({score} matched)"

        self.log.header(
            "DRY RUN (NO FILES MODIFIED)" if self.dry_run else "APPLYING CHANGES"
        )
        if detected_note:
            self.log.kv("Detected root", detected_note, "info")
        self.log.kv("Target", str(self.target))
        if not under_git(self.target):
            self.log.kv(
                "Warning", "Target directory is not under Git version control", "warn"
            )

        self._stage_all(all_ops)
        self._execute()

        elapsed = time.monotonic() - start
        self.log.header("SUMMARY")
        for key in (
            "created",
            "updated",
            "patched",
            "renamed",
            "deleted",
            "dirs",
            "unchanged",
        ):
            if self.stats[key]:
                self.log.kv(
                    key.capitalize(),
                    str(self.stats[key]),
                    "ok" if key == "created" else "info",
                )
        if self.stats["lines_added"] or self.stats["lines_removed"]:
            self.log.kv(
                "Lines",
                f"+{self.stats['lines_added']:,} / -{self.stats['lines_removed']:,}",
                "info",
            )
        if self.stats["warnings"]:
            self.log.kv("Warnings", str(self.stats["warnings"]), "warn")
        self.log.kv("Elapsed", f"{elapsed:.2f}s")
        return self.stats


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        description=f"VibeMerge v{VERSION} - Transactional AI round-trip code merger",
        formatter_class=RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            '  %(prog)s ./my_project -a -m "refactor auth middleware"\n'
            "  %(prog)s ./my_project -a --split 120000 -o bundle.txt\n"
            "  %(prog)s ai_reply.txt -u --dry-run\n"
            "  %(prog)s ai_reply.txt -u -o ./my_project"
        ),
    )
    parser.add_argument(
        "paths", nargs="+", help="Files/dirs to merge, or AI reply file(s) with -u"
    )
    parser.add_argument(
        "-o", "--output", help="Output file (merge) or target directory (-u)"
    )
    parser.add_argument(
        "-u", "--unmerge", action="store_true", help="Apply AI reply back to project"
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying disk (-u)",
    )
    parser.add_argument(
        "-a",
        "--ai",
        action="store_true",
        help="Include AI round-trip protocol instructions",
    )
    parser.add_argument(
        "-i",
        "--ignore",
        metavar="FILE",
        help="Ignore file name/path (default: .gitignore)",
    )
    parser.add_argument(
        "-s", "--system", metavar="FILE", help="Prepend system prompt from file"
    )
    parser.add_argument(
        "-m", "--message", help="Append TASK block (use '-' to read from stdin)"
    )
    parser.add_argument(
        "--split",
        type=int,
        metavar="TOKENS",
        help="Split output into parts of ~TOKENS tokens",
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress non-error output"
    )
    parser.add_argument(
        "-v", "--version", action="version", version=f"%(prog)s {VERSION}"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.unmerge and any(
        (args.ai, args.ignore, args.system, args.message, args.split)
    ):
        parser.error(
            "-u/--unmerge cannot be combined with merge flags (-a, -i, -s, -m, --split)"
        )
    if not args.unmerge and args.dry_run:
        parser.error("-n/--dry-run is only valid with -u/--unmerge")
    if args.split is not None and args.split <= 0:
        parser.error("--split must be a positive integer")

    try:
        if args.unmerge:
            ApplyEngine(args.paths, args.output, args.dry_run, args.quiet).run()
        else:
            MergeEngine(
                paths=args.paths,
                output=args.output,
                ignore=args.ignore,
                ai_format=args.ai,
                system_file=args.system,
                message=args.message,
                split_tokens=args.split,
                quiet=args.quiet,
            ).run()
        return 0
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except VibeError as exc:
        err_log = Logger(stream=sys.stderr)
        print(err_log.paint(f"Error: {exc}", "err"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
