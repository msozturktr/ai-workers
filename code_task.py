#!/usr/bin/env python3
"""Hand a coding spec to an external coding agent (agy or opencode), safely.

Runs the agent inside <project>, enforces git/privacy/allow-list/timeout safety
rules, writes the full transcript to a state log, and prints a compact report
for an orchestrator to review via `git diff`.

Exit codes:
  0  ok
  2  refused by safety rule (or invalid arguments)
  3  agent failure or permission denied
  4  timeout
"""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import json
import os
import re
import signal
import subprocess
import sys
import time

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_AGENT_ERROR = 3
EXIT_TIMEOUT = 4

DEFAULT_MODELS = {
    "agy": "gemini-4-neon-high",
    "opencode": "openrouter/meta/muse-spark-1.3",
}
DEFAULT_TIMEOUT = 1800

ALWAYS_ALLOW = (
    "cat", "head", "tail", "grep", "ls", "wc", "find", "sed", "awk", "sort", "diff",
)
FORBIDDEN_COMMANDS = frozenset({"git", "rm", "curl", "wget", "sudo", "ssh", "scp"})
PRIVATE_OPENCODE_BLOCKED_SUBSTRS = ("contributor", ":free")

SKIP_DETECT_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "obj", "bin", "target", ".godot", ".import", ".next", "dist", "build",
})

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def private_paths_file() -> str:
    return os.path.expanduser("~/.config/ai-workers/private_paths")


def state_log_dir() -> str:
    return os.path.expanduser("~/.local/state/ai-workers/code_tasks")


def _extract_command_name(raw: str) -> str:
    tokens = raw.strip().split()
    if not tokens:
        return ""
    return os.path.basename(tokens[0]).lower()


def validate_extra_allow(extra_allow) -> tuple[list[str], str | None]:
    """Validate --allow entries against FORBIDDEN_COMMANDS.

    Returns (cleaned_commands, error_or_None).
    """
    cleaned = []
    for raw in extra_allow or ():
        cmd = raw.strip()
        if not cmd:
            return [], "refused: empty --allow value"
        name = _extract_command_name(cmd)
        if name in FORBIDDEN_COMMANDS:
            return [], f"refused: command '{name}' is forbidden in --allow"
        cleaned.append(cmd)
    return cleaned, None


def detect_project_commands(project_dir: str, max_depth: int = 2) -> list[str]:
    """Auto-detect build/test commands for agy from files in project_dir."""
    found = {
        "csproj": False,
        "godot": False,
        "node": False,
        "python": False,
        "cargo": False,
        "gradle": False,
    }
    root_abs = os.path.abspath(project_dir)

    for dirpath, dirnames, filenames in os.walk(root_abs):
        rel = os.path.relpath(dirpath, root_abs)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DETECT_DIRS and not d.startswith(".")
            ]

        for name in filenames:
            if not found["csproj"] and fnmatch.fnmatch(name, "*.csproj"):
                found["csproj"] = True
            if not found["godot"] and name == "project.godot":
                found["godot"] = True
            if not found["node"] and name == "package.json":
                found["node"] = True
            if not found["python"] and (
                name in ("pyproject.toml", "requirements.txt")
                or fnmatch.fnmatch(name, "*.py")
            ):
                found["python"] = True
            if not found["cargo"] and name == "Cargo.toml":
                found["cargo"] = True
            if not found["gradle"] and fnmatch.fnmatch(name, "build.gradle*"):
                found["gradle"] = True

    cmds: list[str] = []
    if found["csproj"]:
        cmds.append("dotnet")
    if found["godot"]:
        cmds.append("godot-dotnet")
    if found["node"]:
        cmds.extend(("npm", "npx", "node"))
    if found["python"]:
        cmds.append("python3")
    if found["cargo"]:
        cmds.append("cargo")
    if found["gradle"]:
        cmds.extend(("./gradlew", "gradle"))
    return cmds


def build_allow_list(project_dir: str, extra_allow=()) -> list[str]:
    """Return deduplicated allow-list: ALWAYS_ALLOW + auto-detected + extra_allow."""
    seen: set[str] = set()
    out: list[str] = []
    for c in (*ALWAYS_ALLOW, *detect_project_commands(project_dir), *extra_allow):
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def build_agy_settings(allowed_commands) -> str:
    payload = {"permissions": {"allow": [f"command({c})" for c in allowed_commands]}}
    return json.dumps(payload, separators=(",", ":"))


def is_path_inside(path: str, parent: str) -> bool:
    p_real = os.path.realpath(os.path.abspath(path))
    d_real = os.path.realpath(os.path.abspath(parent))
    try:
        return os.path.commonpath([p_real, d_real]) == d_real
    except ValueError:
        return False


def build_prompt(spec_path: str, project_dir: str) -> str:
    return (
        f"Implement the spec in {spec_path}. Read it first. "
        f"Work only inside {project_dir}. Do not commit or push. "
        f"Shell commands are pre-approved by name only: run each command on its own "
        f"(no cd, &&, ;, | or subshells); a non-approved command aborts the whole run. "
        f"When done, reply with changed files and a short summary."
    )


def build_command(backend: str, model: str, prompt: str, project_dir: str,
                  spec_path: str, allowed_commands) -> list[str]:
    if backend == "agy":
        cmd = [
            "agy",
            "-p", prompt,
            "--model", model,
            "--mode", "accept-edits",
            "--settings", build_agy_settings(allowed_commands),
        ]
        if not is_path_inside(spec_path, project_dir):
            cmd.extend(["--add-dir", os.path.dirname(spec_path)])
        return cmd
    if backend == "opencode":
        return ["opencode", "run", "-m", model, prompt]
    raise ValueError(f"unsupported backend: {backend}")


def load_private_paths(path: str | None = None) -> list[str]:
    cfg = path if path is not None else private_paths_file()
    try:
        with open(cfg, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return []
    out: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.append(os.path.abspath(os.path.expanduser(line)))
    return out


def is_private_project(project_dir: str, *, force_private: bool = False,
                       force_public: bool = False,
                       paths_file: str | None = None) -> bool:
    if force_public:
        return False
    if force_private:
        return True
    proj_abs = os.path.abspath(os.path.expanduser(project_dir))
    proj_real = os.path.realpath(proj_abs)
    for prefix in load_private_paths(paths_file):
        pref_real = os.path.realpath(prefix)
        for p, pref in ((proj_abs, prefix), (proj_real, pref_real)):
            try:
                if os.path.commonpath([p, pref]) == pref:
                    return True
            except ValueError:
                continue
    return False


def check_privacy(project_dir: str, backend: str, model: str, *,
                  force_private: bool = False, force_public: bool = False,
                  paths_file: str | None = None) -> str | None:
    """Return refusal message if privacy rule blocks this run, else None."""
    if not is_private_project(
        project_dir,
        force_private=force_private,
        force_public=force_public,
        paths_file=paths_file,
    ):
        return None
    if backend == "opencode":
        low = model.lower()
        for sub in PRIVATE_OPENCODE_BLOCKED_SUBSTRS:
            if sub in low:
                return (
                    f"refused: private project cannot use opencode model '{model}' "
                    f"(contains '{sub}' — those providers may train on prompts)"
                )
    return None


def is_git_work_tree(project_dir: str) -> bool:
    try:
        r = subprocess.run(
            ["git", "-C", project_dir, "rev-parse", "--is-inside-work-tree"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def git_status_porcelain(project_dir: str) -> list[str]:
    try:
        r = subprocess.run(
            ["git", "-C", project_dir, "status", "--porcelain"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if r.returncode != 0:
        return []
    return [line for line in r.stdout.splitlines() if line.strip()]


def git_diff_stat(project_dir: str) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", project_dir, "diff", "--stat"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    return r.stdout.rstrip() if r.returncode == 0 else ""


def _porcelain_path(line: str) -> str:
    return line[3:] if len(line) >= 4 else line.strip()


def new_untracked_files(status_before: list[str], status_after: list[str]) -> list[str]:
    dirty_before = {_porcelain_path(line) for line in status_before}
    out: list[str] = []
    for line in status_after:
        if line.startswith("?? "):
            path = _porcelain_path(line)
            if path not in dirty_before:
                out.append(path)
    return out


def detect_jetski_permission_error(output: str) -> bool:
    """Detect headless agy failure when an unlisted shell command was blocked."""
    if not output:
        return False
    low = output.lower()
    return (
        "jetski: no output produced" in low
        and ('required the "command" permission' in low or "permission" in low)
    )


def make_log_path(project_dir: str, now: datetime.datetime | None = None,
                  log_dir: str | None = None) -> str:
    ts = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.basename(os.path.normpath(project_dir)) or "root"
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    directory = log_dir if log_dir is not None else state_log_dir()
    path = os.path.join(directory, f"{ts}-{safe_base}.log")
    if not os.path.exists(path):
        return path
    pid = os.getpid()
    path = os.path.join(directory, f"{ts}-{safe_base}-{pid}.log")
    idx = 1
    while os.path.exists(path):
        path = os.path.join(directory, f"{ts}-{safe_base}-{pid}-{idx}.log")
        idx += 1
    return path


def summary_path_for(log_path: str) -> str:
    base, ext = os.path.splitext(log_path)
    return f"{base}.json" if ext == ".log" else f"{log_path}.json"


def write_summary(
    log_path: str,
    *,
    project_dir: str,
    backend: str,
    model: str,
    duration_s: float,
    status: str,
    exit_code: int,
    diff_stat: str = "",
    new_files: list[str] | None = None,
    ts: str | None = None,
) -> str | None:
    """Write <same-name>.json summary next to log_path. Never raises on I/O errors."""
    summary_path = summary_path_for(log_path)
    project = os.path.basename(os.path.normpath(project_dir)) or "root"
    payload = {
        "ts": ts or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project_dir": project_dir,
        "project": project,
        "backend": backend,
        "model": model,
        "duration_s": round(float(duration_s), 3),
        "status": status,
        "exit_code": int(exit_code),
        "diff_stat": diff_stat or "",
        "new_files": list(new_files or []),
        "log_path": log_path,
    }
    try:
        os.makedirs(os.path.dirname(summary_path), exist_ok=True)
        tmp = f"{summary_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, summary_path)
        return summary_path
    except OSError:
        return None


def _kill_process_group(proc, grace: float = 5.0) -> None:
    """Terminate the agent's process group (SIGTERM, then SIGKILL)."""
    pid = getattr(proc, "pid", None)
    if pid is not None and hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            proc.terminate()
    else:
        proc.terminate()

    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass

    if pid is not None and hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            proc.kill()
    else:
        proc.kill()

    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass


def run_agent(cmd: list[str], cwd: str, log_path: str,
              timeout: float) -> tuple[int | None, bool, str | None]:
    """Run agent in its own process group, streaming stdout+stderr to log_path.

    Returns (returncode_or_None, timed_out, launch_error_or_None).
    """
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8", errors="replace") as log_f:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError:
            msg = f"{cmd[0]}: executable not found"
            log_f.write(msg + "\n")
            return None, False, msg
        except OSError as e:
            msg = f"failed to launch {cmd[0]}: {e}"
            log_f.write(msg + "\n")
            return None, False, msg

        try:
            rc = proc.wait(timeout=timeout)
            return rc, False, None
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            return None, True, None
        except KeyboardInterrupt:
            _kill_process_group(proc)
            raise


def fetch_agy_usage(timeout: float = 15.0) -> list[str]:
    try:
        r = subprocess.run(
            ["agy", "usage"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        return [f"(agy usage unavailable: {e})"]
    raw = ANSI_RE.sub("", r.stdout or "")
    lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
    if not lines and r.stderr:
        err = ANSI_RE.sub("", r.stderr).strip()
        if err:
            return [f"(agy usage failed: {err.splitlines()[0]})"]
    return lines or ["(no output)"]


def format_report(*, backend: str, model: str, duration: float, exit_code: int,
                  status_text: str, agent_output: str, in_git: bool,
                  diff_stat: str, untracked: list[str], log_path: str,
                  agy_usage_lines: list[str] | None = None) -> str:
    lines = [
        f"backend: {backend}",
        f"model: {model}",
        f"duration: {duration:.1f}s",
        f"status: {status_text} (exit {exit_code})",
        f"log: {log_path}",
        "",
        "--- agent output (last 15 lines) ---",
    ]
    out_lines = agent_output.splitlines()[-15:]
    lines.extend(out_lines if out_lines else ["(no output)"])

    lines.extend(["", "--- git diff --stat ---"])
    if not in_git:
        lines.append("(skipped: not a git work tree)")
    elif diff_stat:
        lines.append(diff_stat)
    else:
        lines.append("(none)")

    lines.extend(["", "--- new untracked files ---"])
    if not in_git:
        lines.append("(skipped: not a git work tree)")
    elif untracked:
        lines.extend(untracked)
    else:
        lines.append("(none)")

    if backend == "agy" and agy_usage_lines is not None:
        lines.extend(["", "--- agy usage ---"])
        lines.extend(agy_usage_lines)

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="code_task.py",
        description="Hand a coding spec to an external coding agent (agy or opencode), safely.",
    )
    p.add_argument("--dir", required=True, dest="project_dir", metavar="PROJECT",
                   help="Target project directory")
    p.add_argument("--spec", required=True, dest="spec_path", metavar="SPEC.md",
                   help="Path to the specification file")
    p.add_argument("--backend", choices=("agy", "opencode"), default="agy",
                   help="Agent backend (default: agy)")
    p.add_argument("--model", default=None, metavar="M",
                   help="Model ID (defaults per backend)")
    p.add_argument("--allow", action="extend", nargs="+", default=[], metavar="CMD",
                   help="Extra shell commands to allow for agy")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC",
                   help=f"Agent timeout in seconds (default: {DEFAULT_TIMEOUT})")
    priv = p.add_mutually_exclusive_group()
    priv.add_argument("--private", action="store_true",
                      help="Treat project as private")
    priv.add_argument("--public", action="store_true",
                      help="Treat project as public (overrides private_paths)")
    p.add_argument("--allow-no-git", action="store_true",
                   help="Allow running in a directory that is not a git work tree")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    project_dir = os.path.abspath(os.path.expanduser(args.project_dir))
    spec_path = os.path.abspath(os.path.expanduser(args.spec_path))
    backend = args.backend
    model = args.model or DEFAULT_MODELS[backend]

    def _refuse(msg: str) -> int:
        print(msg, file=sys.stderr)
        lp = make_log_path(project_dir)
        try:
            os.makedirs(os.path.dirname(lp), exist_ok=True)
            with open(lp, "w", encoding="utf-8", errors="replace") as f:
                f.write(msg + "\n")
            write_summary(
                lp,
                project_dir=project_dir,
                backend=backend,
                model=model,
                duration_s=0.0,
                status="refused",
                exit_code=EXIT_REFUSED,
                diff_stat="",
                new_files=[],
            )
        except OSError:
            pass
        return EXIT_REFUSED

    if not os.path.isdir(project_dir):
        return _refuse(f"refused: project directory not found: {project_dir}")
    if not os.path.isfile(spec_path):
        return _refuse(f"refused: spec file not found: {spec_path}")
    if args.timeout <= 0:
        return _refuse(f"refused: --timeout must be positive: {args.timeout}")

    extra_allow, allow_err = validate_extra_allow(args.allow)
    if allow_err:
        return _refuse(allow_err)

    priv_err = check_privacy(
        project_dir,
        backend,
        model,
        force_private=args.private,
        force_public=args.public,
    )
    if priv_err:
        return _refuse(priv_err)

    in_git = is_git_work_tree(project_dir)
    if not in_git and not args.allow_no_git:
        return _refuse(
            f"refused: {project_dir} is not a git work tree (pass --allow-no-git to override)"
        )

    status_before: list[str] = []
    if in_git:
        status_before = git_status_porcelain(project_dir)
        if status_before:
            print("Warning: git working tree is dirty before run:", file=sys.stderr)
            for line in status_before:
                print(f"  {line}", file=sys.stderr)

    allowed = build_allow_list(project_dir, extra_allow) if backend == "agy" else []
    prompt = build_prompt(spec_path, project_dir)
    cmd = build_command(backend, model, prompt, project_dir, spec_path, allowed)
    log_path = make_log_path(project_dir)

    t0 = time.monotonic()
    rc, timed_out, launch_err = run_agent(cmd, project_dir, log_path, args.timeout)
    duration = time.monotonic() - t0

    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            agent_output = f.read()
    except OSError:
        agent_output = ""

    if timed_out:
        exit_code = EXIT_TIMEOUT
        status_code = "timeout"
        status_text = f"timeout after {args.timeout:g}s"
    elif launch_err:
        exit_code = EXIT_AGENT_ERROR
        status_code = "agent_error"
        status_text = f"agent failed: {launch_err}"
    elif backend == "agy" and detect_jetski_permission_error(agent_output):
        exit_code = EXIT_AGENT_ERROR
        status_code = "permission"
        status_text = "permission denied: needs --allow"
    elif rc != 0:
        exit_code = EXIT_AGENT_ERROR
        status_code = "agent_error"
        status_text = f"agent failed (agent exit {rc})"
    else:
        exit_code = EXIT_OK
        status_code = "ok"
        status_text = "ok"

    diff_stat = ""
    untracked: list[str] = []
    if in_git:
        diff_stat = git_diff_stat(project_dir)
        status_after = git_status_porcelain(project_dir)
        untracked = new_untracked_files(status_before, status_after)

    # agy aborts the whole run on the first unlisted command, often its final "run the tests"
    # step after all edits are done: say so, so the reviewer checks the diff instead of retrying.
    if status_code == "permission" and (diff_stat.strip() or untracked):
        status_text += " (changes were made before the abort: review the diff and run the tests)"

    write_summary(
        log_path,
        project_dir=project_dir,
        backend=backend,
        model=model,
        duration_s=duration,
        status=status_code,
        exit_code=exit_code,
        diff_stat=diff_stat,
        new_files=untracked,
    )

    agy_usage_lines = fetch_agy_usage() if backend == "agy" else None

    print(format_report(
        backend=backend,
        model=model,
        duration=duration,
        exit_code=exit_code,
        status_text=status_text,
        agent_output=agent_output,
        in_git=in_git,
        diff_stat=diff_stat,
        untracked=untracked,
        log_path=log_path,
        agy_usage_lines=agy_usage_lines,
    ))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
