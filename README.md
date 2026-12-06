# VibeMerge

A lightweight, transactional code-merging utility for consolidating source files into a single AI-ready bundle and applying the AI's response back onto your project. Zero external dependencies.

## Features

- **Universal Text Merging:** Automatically detects and skips binary files while supporting UTF-8, UTF-16, and empty files (e.g., `__init__.py`).
- **XML-Style AI Protocol (`v5`):** Uses clean `<vm:...>` tags that modern LLMs generate reliably without colliding with Markdown code fences or diff markers.
- **Full Filesystem Operations:** Supports full file creation/replacement (`<vm:file>`), targeted search-and-replace patches (`<vm:patch>`), moves/renames (`<vm:rename>`), file deletions (`<vm:delete>`), and directory management (`<vm:mkdir>`, `<vm:rmdir>`).
- **Transactional Apply with Rollback:** Stages all operations in memory first and backs up modified targets before writing. If any step fails, all changes are rolled back automatically.
- **Dry-Run Previews (`-n`):** Preview every file creation, patch, rename, deletion, and line diff before touching disk.
- **Truncation Protection:** Rejects incomplete AI replies missing the mandatory `<vm:end />` closing tag.
- **Git-Compatible `.gitignore` Engine:** Discovers `.gitignore` (or custom `-i` files) at every directory level with proper anchoring, directory-only rules, and `!` negation.
- **Context Splitting (`--split`):** Splits large repositories into token-budgeted parts using byte-weighted token estimation.
- **Safety & Diagnostics:** Enforces symlink-safe path traversal checks, validates Python (`ast.parse`) and JSON syntax, detects the project root automatically, and reports total lines and `+added / -removed` line diffs.

## Requirements

- Python 3.10 or higher
- Standard library only (no `pip` packages required)

## Installation

### Linux / macOS

```bash
git clone https://github.com/naseridev/vibemerge.git
cd vibemerge
mkdir -p ~/.local/bin
cp vmrg.py ~/.local/bin/vmrg
chmod +x ~/.local/bin/vmrg
```

Ensure `~/.local/bin` is in your `PATH`, then verify with `vmrg -v`.

### Windows (PowerShell)

Place `vmrg.py` in a folder on your `Path` (e.g., `C:\tools`) alongside a `vmrg.cmd` wrapper:

```bat
@python "%~dp0vmrg.py" %*
```

## Usage

```bash
vmrg [OPTIONS] PATH [PATH ...]
```

### Common Examples

Merge a project directory into `project_merged.txt`:

```bash
vmrg ./my_project
```

Bundle a project with AI round-trip instructions and an embedded task:

```bash
vmrg ./my_project -a -m "fix the authentication bug"
```

Read the task from stdin and prepend a custom system prompt:

```bash
cat task.txt | vmrg ./my_project -a -s system_prompt.txt -m -
```

Split a large codebase into ~120k-token chunks:

```bash
vmrg ./my_project -a --split 120000 -o bundle.txt
```

Preview an AI response without modifying files:

```bash
vmrg ai_reply.txt -u --dry-run
```

Apply an AI response onto the auto-detected project root (or pass `-o` explicitly):

```bash
vmrg ai_reply.txt -u
vmrg ai_reply.txt -u -o ./my_project
```

## Options

| Option | Description |
|--------|-------------|
| `-o, --output PATH` | Output file path when merging (default: `<name>_merged.txt`), or target directory when applying with `-u` |
| `-u, --unmerge` | Parse an AI reply (or merged bundle) and apply changes to the project |
| `-n, --dry-run` | Preview staged changes and line diffs without modifying disk (requires `-u`) |
| `-a, --ai` | Prepend the VibeMerge v5 AI round-trip protocol instructions |
| `-i, --ignore FILE` | Custom ignore file name or path (default: `.gitignore`) |
| `-s, --system FILE` | Prepend a custom system prompt read from `FILE` |
| `-m, --message TEXT` | Append a `TASK` block at the end of the output (use `-` to read from stdin) |
| `--split TOKENS` | Split merged output into numbered parts of approximately `TOKENS` tokens each |
| `-q, --quiet` | Suppress informational output |
| `-v, --version` | Display version information |

`-u` cannot be combined with merge-only flags (`-a`, `-i`, `-s`, `-m`, `--split`).

## AI Round-Trip Protocol

When run with `-a`, VibeMerge instructs the AI to reply using top-level `<vm:...>` tags and end with `<vm:end />`:

```xml
<vm:file path="src/health.py">
def check() -> bool:
    return True
</vm:file>

<vm:patch path="src/app.py">
<vm:search>
def greet(name: str) -> str:
    return f"hello {name}"
</vm:search>
<vm:replace>
def greet(name: str) -> str:
    return f"hi {name}"
</vm:replace>
</vm:patch>

<vm:rename from="src/legacy.py" to="src/archive/legacy.py" />
<vm:delete path="src/unused.py" />
<vm:mkdir path="assets/cache" />
<vm:rmdir path="src/deprecated" />
<vm:end />
```

- **Full vs. Partial Edits:** `<vm:file>` is used for new files or large rewrites (>60% changed); `<vm:patch>` is used for targeted edits. Multiple `<vm:search>`/`<vm:replace>` pairs are allowed per `<vm:patch>` block and are matched simultaneously against the file before applying.
- **No-Op Replies:** If no changes are needed, the AI outputs `<vm:no_changes />` followed by `<vm:end />`.
- **Safety Guarantees:** Any missing `<vm:end />`, non-unique or overlapping patch hunk, path escaping the target directory (including via symlinks), or OS write error aborts the entire transaction and leaves the project untouched.

## Limits & Exit Codes

- **Size Limits:** 10 MB max per individual text file; 256 MB max total per merge.
- **Exit Codes:** `0` success, `1` runtime/validation error, `2` invalid CLI arguments, `130` interrupted by user (`Ctrl+C`).
