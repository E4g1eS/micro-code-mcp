import os
import re
import subprocess
import sys
from pathlib import Path
from mcp.server.fastmcp import FastMCP

# Anchor all operations to WORKSPACE_ROOT (defaults to current working directory)
WORKSPACE_ROOT = Path(os.environ.get("WORKSPACE_ROOT", os.getcwd())).resolve()

MAX_OUTPUT_CHARS = 12_000
MAX_READ_LINES = 400
MAX_SEARCH_MATCHES = 100
IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache"}

mcp = FastMCP("minimal-coding-agent")


def _safe_path(rel_path: str) -> Path:
    """Resolve a relative path inside WORKSPACE_ROOT and block directory traversal."""
    target = (WORKSPACE_ROOT / rel_path).resolve()
    if target != WORKSPACE_ROOT and WORKSPACE_ROOT not in target.parents:
        raise ValueError(f"Access denied: '{rel_path}' resolves outside workspace root.")
    return target


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS, keep_tail: bool = False) -> str:
    """Truncate large tool responses while preserving the most useful portion."""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    if keep_tail:
        return f"... [{omitted} chars truncated] ...\n" + text[-limit:]
    return text[:limit] + f"\n... [{omitted} chars truncated] ..."


@mcp.tool()
def list_dir(path: str = ".", max_depth: int = 2) -> str:
    """List files and directories relative to the workspace root."""
    root = _safe_path(path)
    if not root.exists():
        return f"Error: Path '{path}' does not exist."
    if not root.is_dir():
        return f"Error: '{path}' is not a directory."

    lines: list[str] = []
    max_depth = max(1, min(max_depth, 5))

    def walk(current: Path, depth: int) -> None:
        if depth > max_depth or len(lines) >= 300:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except PermissionError:
            return

        for entry in entries:
            if entry.name in IGNORED_DIRS:
                continue
            rel = entry.relative_to(WORKSPACE_ROOT)
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"{rel}{suffix}")
            if entry.is_dir():
                walk(entry, depth + 1)

    walk(root, 1)
    if not lines:
        return "(empty directory)"
    return _truncate("\n".join(lines))


@mcp.tool()
def search(pattern: str, path: str = ".", is_regex: bool = False) -> str:
    """Search for text or regex matches across files in the workspace."""
    base = _safe_path(path)
    if not base.exists():
        return f"Error: Path '{path}' does not exist."

    try:
        rx = re.compile(pattern if is_regex else re.escape(pattern))
    except re.error as exc:
        return f"Regex error: {exc}"

    matches: list[str] = []
    files = [base] if base.is_file() else base.rglob("*")

    for file_path in files:
        if len(matches) >= MAX_SEARCH_MATCHES:
            break
        if not file_path.is_file():
            continue
        if any(part in IGNORED_DIRS for part in file_path.relative_to(WORKSPACE_ROOT).parts):
            continue

        try:
            content = file_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, PermissionError, OSError):
            continue

        rel = file_path.relative_to(WORKSPACE_ROOT)
        for idx, line in enumerate(content.splitlines(), start=1):
            if rx.search(line):
                matches.append(f"{rel}:{idx}: {line.strip()}")
                if len(matches) >= MAX_SEARCH_MATCHES:
                    break

    if not matches:
        return "No matches found."
    header = f"Found {len(matches)} match(es){' (limit reached)' if len(matches) == MAX_SEARCH_MATCHES else ''}:\n"
    return _truncate(header + "\n".join(matches))


@mcp.tool()
def read(path: str, start_line: int = 1, end_line: int = 200) -> str:
    """Read numbered lines from a file (capped at 400 lines per call)."""
    target = _safe_path(path)
    if not target.is_file():
        return f"Error: File '{path}' not found."

    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return f"Error: '{path}' is not a UTF-8 text file."

    total = len(lines)
    start = max(1, start_line)
    end = min(total, max(start, min(end_line, start + MAX_READ_LINES - 1)))

    numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
    header = f"File: {path} (lines {start}-{end} of {total})\n"
    return _truncate(header + "\n".join(numbered))


@mcp.tool()
def patch(path: str, target_block: str, replacement: str) -> str:
    """Replace an exact, unique text block in an existing file."""
    target = _safe_path(path)
    if not target.is_file():
        return f"Error: File '{path}' not found."
    if not target_block:
        return "Error: target_block must not be empty."

    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return f"Error: '{path}' is not a UTF-8 text file."

    occurrences = content.count(target_block)
    if occurrences == 0:
        return "Error: target_block not found. Check whitespace/indentation with read()."
    if occurrences > 1:
        return f"Error: target_block matched {occurrences} times. Include 2-3 more surrounding lines to make it unique."

    updated = content.replace(target_block, replacement, 1)
    target.write_text(updated, encoding="utf-8")
    return f"Successfully patched '{path}'."


@mcp.tool()
def run_test(test_path: str = "", filter_expr: str = "") -> str:
    """Run pytest inside the workspace and return the tail of test output."""
    cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short"]

    if test_path:
        target = _safe_path(test_path)
        if not target.exists():
            return f"Error: Test path '{test_path}' not found."
        cmd.append(str(target.relative_to(WORKSPACE_ROOT)))

    if filter_expr:
        if not re.fullmatch(r"[A-Za-z0-9_.\-\[\] ]+", filter_expr):
            return "Error: Invalid characters in filter_expr."
        cmd.extend(["-k", filter_expr])

    try:
        proc = subprocess.run(
            cmd,
            cwd=WORKSPACE_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return "Error: Test run timed out after 60 seconds."

    combined = (proc.stdout + "\n" + proc.stderr).strip()
    # Keep the tail so assertion failures and summary lines are preserved
    return f"Exit code: {proc.returncode}\n{_truncate(combined, keep_tail=True)}"


if __name__ == "__main__":
    mcp.run(transport="stdio")