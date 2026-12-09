"""
File tools backed by the pi coding agent's tool implementations.

Aster's own model calls `read` / `edit` / `write` / `grep` / `find` / `ls`;
this module forwards each call to a long-lived Node sidecar
(`tools/pi_bridge/pi_tools_server.mjs`) that runs the installed pi package's
tool code (@earendil-works/pi-coding-agent). Only pi's tools are loaded — no pi
agent loop, no second LLM, no sessions.

Why pi's tools instead of our own: exact-text `edit` with uniqueness checks,
line-windowed `read` with continuation offsets, ripgrep-backed `grep`, fd-backed
`find` that respect .gitignore, and output truncation that tells the model how
to continue. Rebuilding that in Python is what this avoids.

Safety rails added on top of pi (pi itself has none — it trusts its user):
  * secrets are never read or written (`secrets.yaml`, OAuth token files, .env);
  * nothing under a `.git` directory is written;
  * bigger default windows are trimmed for Aster's context (read 300 lines,
    grep 50 matches, find/ls 200 entries) — the model can ask for more.

When Node or the pi package is missing, `read` / `write` / `ls` fall back to the
old Python implementations and `edit` / `grep` / `find` return FAILED.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import shutil
import subprocess
import threading
from pathlib import Path

import config

PI_TOOL_NAMES = ("read", "edit", "write", "grep", "find", "ls")
_WRITE_TOOLS = {"edit", "write"}

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SERVER_JS = Path(__file__).resolve().parent / "pi_bridge" / "pi_tools_server.mjs"

_PROTECTED_NAMES = {
    "secrets.yaml", "google_token.json", "spotify_token.json", ".cache",
    ".env", "credentials.json", "token.json",
}

_CALL_TIMEOUT_S = 60.0
_START_TIMEOUT_S = 30.0


# ---------------------------------------------------------------------------
# Tool schemas (pi's own names, parameters and wording; read's default window
# adjusted to what the bridge actually applies).
# ---------------------------------------------------------------------------
def _schema(name: str, description: str, properties: dict, required: list) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


def tool_schemas() -> list[dict]:
    read_lines = int(getattr(config, "PI_READ_DEFAULT_LINES", 300))
    return [
        _schema(
            "read",
            f"Read the contents of a file. Without a limit, returns the first {read_lines} lines; "
            "the output ends with the offset to use to continue. Use offset/limit for large files. "
            "Use this instead of guessing what a file says.",
            {
                "path": {"type": "string", "description": "Path to the file to read (relative to the Aster folder, or absolute)"},
                "offset": {"type": "number", "description": "Line number to start reading from (1-indexed)"},
                "limit": {"type": "number", "description": "Maximum number of lines to read"},
            },
            ["path"],
        ),
        _schema(
            "edit",
            "Edit a single file using exact text replacement. Every edits[].oldText must match a unique, "
            "non-overlapping region of the original file. If two changes affect the same block or nearby "
            "lines, merge them into one edit instead of emitting overlapping edits. Read the file first so "
            "oldText is copied exactly.",
            {
                "path": {"type": "string", "description": "Path to the file to edit (relative or absolute)"},
                "edits": {
                    "type": "array",
                    "description": "One or more targeted replacements, each matched against the original file.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "oldText": {"type": "string", "description": "Exact text to replace; must be unique in the file."},
                            "newText": {"type": "string", "description": "Replacement text."},
                        },
                        "required": ["oldText", "newText"],
                    },
                },
            },
            ["path", "edits"],
        ),
        _schema(
            "write",
            "Write content to a file. Creates the file if it doesn't exist, OVERWRITES it if it does. "
            "Automatically creates parent directories. To change part of an existing file use edit instead.",
            {
                "path": {"type": "string", "description": "Path to the file to write (relative or absolute)"},
                "content": {"type": "string", "description": "Content to write to the file"},
            },
            ["path", "content"],
        ),
        _schema(
            "grep",
            "Search file contents for a pattern. Returns matching lines with file paths and line numbers. "
            "Respects .gitignore. Returns up to 50 matches unless limit is given.",
            {
                "pattern": {"type": "string", "description": "Search pattern (regex or literal string)"},
                "path": {"type": "string", "description": "Directory or file to search (default: the Aster folder)"},
                "glob": {"type": "string", "description": "Filter files by glob pattern, e.g. '*.py' or '**/*.md'"},
                "ignoreCase": {"type": "boolean", "description": "Case-insensitive search (default: false)"},
                "literal": {"type": "boolean", "description": "Treat pattern as a literal string instead of regex (default: false)"},
                "context": {"type": "number", "description": "Lines to show before and after each match (default: 0)"},
                "limit": {"type": "number", "description": "Maximum number of matches to return (default: 50)"},
            },
            ["pattern"],
        ),
        _schema(
            "find",
            "Search for files by glob pattern. Returns matching file paths relative to the search directory. "
            "Respects .gitignore. Use this when you don't know where a file is.",
            {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. '*.py', '**/*.json', or 'tools/**/*.py'"},
                "path": {"type": "string", "description": "Directory to search in (default: the Aster folder)"},
                "limit": {"type": "number", "description": "Maximum number of results (default: 200)"},
            },
            ["pattern"],
        ),
        _schema(
            "ls",
            "List directory contents, sorted alphabetically, with '/' after directories. Includes dotfiles.",
            {
                "path": {"type": "string", "description": "Directory to list (default: the Aster folder)"},
                "limit": {"type": "number", "description": "Maximum number of entries (default: 200)"},
            },
            [],
        ),
    ]


# ---------------------------------------------------------------------------
# Locating Node and the pi package
# ---------------------------------------------------------------------------
def _pi_package_dir() -> Path | None:
    configured = str(getattr(config, "PI_PACKAGE_DIR", "") or "").strip()
    candidates = []
    if configured:
        candidates.append(Path(configured))
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "npm" / "node_modules" / "@earendil-works" / "pi-coding-agent")
    for c in candidates:
        if (c / "dist" / "core" / "tools" / "index.js").is_file():
            return c
    npm = shutil.which("npm")
    if npm:
        try:
            root = subprocess.run([npm, "root", "-g"], capture_output=True, text=True, timeout=15).stdout.strip()
            c = Path(root) / "@earendil-works" / "pi-coding-agent"
            if (c / "dist" / "core" / "tools" / "index.js").is_file():
                return c
        except Exception:
            pass
    return None


def tools_cwd() -> Path:
    configured = str(getattr(config, "PI_TOOLS_CWD", "") or "").strip()
    return Path(configured) if configured else _REPO_ROOT


# ---------------------------------------------------------------------------
# Sidecar process
# ---------------------------------------------------------------------------
class _PiSidecar:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._next_id = 0
        self.unavailable_reason: str | None = None
        self.version: str | None = None

    def _start(self) -> None:
        node = shutil.which("node")
        if not node:
            raise RuntimeError("Node.js is not installed (node not on PATH)")
        pkg = _pi_package_dir()
        if pkg is None:
            raise RuntimeError("the pi coding agent package (@earendil-works/pi-coding-agent) is not installed")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            [node, str(_SERVER_JS), str(pkg), str(tools_cwd()), ",".join(PI_TOOL_NAMES)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, creationflags=flags,
        )
        self._lines = queue.Queue()
        proc = self._proc

        def _pump() -> None:
            for line in proc.stdout:
                self._lines.put(line)
            self._lines.put(None)

        threading.Thread(target=_pump, name="pi-tools-stdout", daemon=True).start()
        hello = self._read_line(_START_TIMEOUT_S)
        if not hello.get("ready"):
            raise RuntimeError(f"pi sidecar did not start: {hello}")
        self.version = hello.get("version")
        print(f"[Aster Files] pi tools ready (pi {self.version}): {', '.join(hello.get('tools', []))}")

    def _read_line(self, timeout: float) -> dict:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("pi sidecar did not answer in time")
        if line is None:
            raise RuntimeError("pi sidecar exited")
        return json.loads(line)

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def call(self, tool: str, args: dict) -> dict:
        with self._lock:
            for attempt in (1, 2):
                try:
                    if not self._alive():
                        self._start()
                    self._next_id += 1
                    rid = str(self._next_id)
                    self._proc.stdin.write(json.dumps({"id": rid, "tool": tool, "args": args}) + "\n")
                    self._proc.stdin.flush()
                    while True:
                        reply = self._read_line(_CALL_TIMEOUT_S)
                        if reply.get("id") == rid:
                            self.unavailable_reason = None
                            return reply
                except (RuntimeError, OSError, TimeoutError, json.JSONDecodeError) as e:
                    self.stop()
                    self.unavailable_reason = str(e)
                    # A write that timed out may have happened — never retry it blindly.
                    if attempt == 2 or tool in _WRITE_TOOLS or isinstance(e, TimeoutError):
                        raise
            raise RuntimeError("unreachable")


_SIDECAR = _PiSidecar()
atexit.register(_SIDECAR.stop)


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
def _resolve(path_arg: str | None) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(str(path_arg or "."))))
    if not p.is_absolute():
        p = tools_cwd() / p
    try:
        return p.resolve()
    except Exception:
        return p


def _guard(tool: str, args: dict) -> str | None:
    """Return a refusal message, or None when the call may proceed."""
    if tool in ("read", "edit", "write"):
        target = _resolve(args.get("path"))
        name = target.name.lower()
        if name in _PROTECTED_NAMES or name.startswith(".env"):
            return (f"FAILED — '{target.name}' holds credentials; Aster does not read or change it. "
                    "Ask Mohamed to edit it himself.")
        if tool in _WRITE_TOOLS and ".git" in {part.lower() for part in target.parts}:
            return "FAILED — files inside a .git folder are never edited directly. Use git through Mohamed."
    return None


def _with_defaults(tool: str, args: dict) -> dict:
    args = dict(args or {})
    if tool == "read" and args.get("limit") in (None, ""):
        args["limit"] = int(getattr(config, "PI_READ_DEFAULT_LINES", 300))
    elif tool == "grep" and args.get("limit") in (None, ""):
        args["limit"] = 50
    elif tool in ("find", "ls") and args.get("limit") in (None, ""):
        args["limit"] = 200
    for key in ("offset", "limit", "context"):
        if key in args and isinstance(args[key], str) and args[key].strip().isdigit():
            args[key] = int(args[key])
    return args


# ---------------------------------------------------------------------------
# Fallbacks (pi unavailable)
# ---------------------------------------------------------------------------
def _fallback(tool: str, args: dict, reason: str) -> str:
    from tools.system import list_directory_tree, read_local_file, write_local_file

    note = f"[pi file tools unavailable: {reason}; used the basic fallback]"
    if tool == "read":
        text = read_local_file(str(_resolve(args.get("path"))))
        lines = str(text).split("\n")
        start = max(0, int(args.get("offset") or 1) - 1)
        limit = int(args.get("limit") or 300)
        chunk = "\n".join(lines[start:start + limit])
        if start + limit < len(lines):
            chunk += f"\n\n[{len(lines) - start - limit} more lines in file. Use offset={start + limit + 1} to continue.]"
        return f"{chunk}\n{note}"
    if tool == "write":
        err = write_local_file(str(_resolve(args.get("path"))), args.get("content", ""))
        return f"FAILED — {err}" if err else f"Successfully wrote to {args.get('path')} {note}"
    if tool == "ls":
        return f"{list_directory_tree(str(_resolve(args.get('path'))))}\n{note}"
    return f"FAILED — {tool} needs the pi file tools, which are unavailable ({reason})."


# ---------------------------------------------------------------------------
# Entry point used by core.brain.execute_tool
# ---------------------------------------------------------------------------
def run_pi_tool(tool: str, args: dict | None) -> str:
    if tool not in PI_TOOL_NAMES:
        return f"FAILED — unknown file tool '{tool}'."
    args = _with_defaults(tool, args or {})
    refusal = _guard(tool, args)
    if refusal:
        return refusal
    try:
        reply = _SIDECAR.call(tool, args)
    except TimeoutError:
        return (f"FAILED — {tool} timed out after {int(_CALL_TIMEOUT_S)} s. "
                + ("Re-read the file before retrying: the change may or may not have been applied."
                   if tool in _WRITE_TOOLS else "Try a narrower path or pattern."))
    except Exception as e:
        return _fallback(tool, args, str(e))

    text = str(reply.get("text") or "").strip()
    if reply.get("image"):
        text = (f"{text}\n[This is an image file. Use re_examine_image with the file path "
                f"'{_resolve(args.get('path'))}' to look at it.]").strip()
    if not reply.get("ok"):
        return f"FAILED — {text or tool + ' failed'}"
    return text or "(no output)"


def sidecar_status() -> dict:
    return {
        "running": _SIDECAR._alive(),
        "version": _SIDECAR.version,
        "unavailable_reason": _SIDECAR.unavailable_reason,
        "package_dir": str(_pi_package_dir() or ""),
        "cwd": str(tools_cwd()),
    }
