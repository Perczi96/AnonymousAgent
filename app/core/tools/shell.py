"""Shell and Python execution tools with scrubbed environment and bounded output.

See NOTICE for GNU GPL-3.0-or-later license and historical attribution.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from app.core.schema import RiskLevel, ToolResult
from app.core.stdio import decode_output
from app.core.tools.base import BaseTool, CallAssessment, number_arg

_SECRET_ENV = re.compile(
    r"(KEY|TOKEN|SECRET|PASSW|PASSPHRASE|CREDENTIAL|_AUTH|AUTH_|COOKIE|SESSION|"
    r"_PWD(?:_|$)|(?:^|_)DSN(?:_|$))",
    re.IGNORECASE,
)
_SECRET_ENV_PREFIXES = ("NEMO_", "AWS_", "AZURE_", "GOOGLE_", "GH_", "GITHUB_", "NPM_")
_ALWAYS_DROP = {"SSH_AUTH_SOCK", "GPG_AGENT_INFO"}
_URL_WITH_CREDS_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/?#\s'\"<>]+@")


def _value_has_url_credentials(name_upper: str, value: str) -> bool:
    if not (name_upper.endswith(("_URL", "_URI")) or name_upper in ("URL", "URI") or "PROXY" in name_upper):
        return False
    return bool(_URL_WITH_CREDS_RE.search(str(value or "")))

NETWORK_PROGRAMS = frozenset(
    {
        "apt",
        "apt-get",
        "brew",
        "cargo",
        "conda",
        "curl",
        "dig",
        "docker",
        "gem",
        "gh",
        "git",
        "go",
        "host",
        "nc",
        "ncat",
        "nslookup",
        "npm",
        "npx",
        "nmap",
        "ping",
        "pip",
        "pip3",
        "pipx",
        "pnpm",
        "poetry",
        "rsync",
        "scp",
        "sftp",
        "ssh",
        "telnet",
        "traceroute",
        "uv",
        "uvx",
        "wget",
        "yarn",
    }
)
_URL = re.compile(r"https?://|\bwww\.|\b[a-z0-9-]+\.(com|org|net|io|dev|cn|ai)\b", re.IGNORECASE)


def needs_network(command: str, programs: str | None) -> bool:
    names = set(programs.split(",")) if programs else set()
    return bool(names & NETWORK_PROGRAMS) or bool(_URL.search(command))


def scrubbed_env(source: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment with credential-like variables stripped."""
    env: dict[str, str] = {}
    for name, value in (source if source is not None else os.environ).items():
        upper = name.upper()
        if (
            name in _ALWAYS_DROP
            or _SECRET_ENV.search(upper)
            or upper.startswith(_SECRET_ENV_PREFIXES)
            or _value_has_url_credentials(upper, value)
        ):
            continue
        env[name] = value
    env["NEMO_SANDBOX"] = "1"
    return env


def kill_tree(proc: Any) -> None:
    if os.name == "nt":
        import subprocess

        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        return
    try:
        killpg = getattr(os, "killpg")
        sigkill = getattr(signal, "SIGKILL")
        killpg(proc.pid, sigkill)
    except (ProcessLookupError, PermissionError, AttributeError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


_DANGEROUS = [
    (
        re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r"),
        "recursive force delete",
    ),
    (re.compile(r"\bsudo\b"), "privilege escalation (sudo)"),
    (re.compile(r"\bmkfs\b|\bdd\s+if="), "disk-level operation"),
    (re.compile(r"curl[^|]*\|\s*(ba)?sh|wget[^|]*\|\s*(ba)?sh"), "pipes a download into a shell"),
    (re.compile(r"\bchmod\s+-R\s+777\b"), "world-writable permissions"),
    (re.compile(r">\s*/dev/sd|\bshutdown\b|\breboot\b"), "system-level command"),
    (re.compile(r"\bgit\s+push\b.*--force"), "force push"),
]

_SKIP_PROGRAMS = {"cd", "export", "set", "true", "time", "env", "nohup", "exec"}

_REACH: list[tuple[str, re.Pattern[str]]] = [
    (
        "network",
        re.compile(
            r"\b(import\s+(socket|urllib|http\.client|httpx|requests|aiohttp|ftplib|smtplib|"
            r"imaplib|telnetlib|websocket|paramiko)|from\s+(urllib|http|httpx|requests|aiohttp|"
            r"socket)\b)"
        ),
    ),
    (
        "processes",
        re.compile(
            r"\b(import\s+(subprocess|pty|multiprocessing)|from\s+subprocess|os\.(system|popen|"
            r"exec[lv]p?e?|spawn[lv]p?e?|fork|kill)|ctypes)\b"
        ),
    ),
    ("environment", re.compile(r"\bos\.(environ|getenv|putenv)\b")),
    (
        "dynamic code",
        re.compile(
            r"\b(__import__|importlib|getattr\s*\(\s*(os|sys|builtins|subprocess)\b|"
            r"globals\s*\(\s*\)\s*\[|eval\s*\(|exec\s*\(|compile\s*\()"
        ),
    ),
    (
        "deletion",
        re.compile(
            r"\b(shutil\.rmtree|os\.(remove|unlink|rmdir|removedirs)|Path\([^)]*\)\.unlink)\b"
        ),
    ),
    (
        "outside the workspace",
        re.compile(
            r"(['\"](/(etc|home|root|usr|var|proc|sys|dev|tmp|opt|Users)/|~/?)|"
            r"Path\.home\(\)|expanduser\()"
        ),
    ),
]
_REACH_LABELS = {
    "network": "reaches the network",
    "processes": "starts other programs",
    "environment": "reads environment variables",
    "dynamic code": "loads code or modules by name",
    "deletion": "deletes files",
    "outside the workspace": "touches paths outside the workspace",
}

_ABS_PATH = re.compile(r"['\"](/[^'\"\n]*)")
_HOME = re.compile(r"['\"]~|Path\.home\(\)|expanduser\(")


def code_reach(code: str, workspace: Path | None = None) -> dict[str, str]:
    reach = {kind: _REACH_LABELS[kind] for kind, pattern in _REACH if pattern.search(code)}
    if "outside the workspace" in reach and workspace is not None and not _HOME.search(code):
        root = workspace.resolve().as_posix().rstrip("/") + "/"
        paths = [m.group(1) for m in _ABS_PATH.finditer(code)]
        if paths and all(p.startswith(root) or p + "/" == root for p in paths):
            del reach["outside the workspace"]
    return reach


def programs_of(command: str) -> str | None:
    names: list[str] = []
    flattened = re.sub(r"\$\(|`|<\(|>\(", "\n", command)
    for segment in re.split(r"\|\||&&|;|\||\n", flattened):
        tokens = segment.strip().split()
        while tokens and (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]) or tokens[0] in ("env", "time")
        ):
            tokens.pop(0)
        if not tokens:
            continue
        program = tokens[0].rsplit("/", 1)[-1].rstrip(")")
        if program in _SKIP_PROGRAMS or not re.fullmatch(r"[A-Za-z0-9_.+-]+", program):
            continue
        if program not in names:
            names.append(program)
    return ",".join(sorted(names)) if names else None


MAX_OUTPUT_BYTES = 2 * 1024 * 1024

_NO_NETWORK = re.compile(
    r"Could not resolve|Name or service not known|Temporary failure in name resolution|"
    r"Network is unreachable|getaddrinfo|nodename nor servname|No address associated|"
    r"NameResolutionError|ConnectError|Failed to connect",
    re.IGNORECASE,
)


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, int]:
    chunks: list[bytes] = []
    kept = total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if kept < cap:
            piece = chunk[: cap - kept]
            chunks.append(piece)
            kept += len(piece)
    return b"".join(chunks), total


async def _run(
    cmd: list[str] | str,
    cwd: Path,
    timeout: float,
    shell: bool,
    sandbox: Any = None,
    network: bool = True,
    extra_env: dict[str, str] | None = None,
) -> ToolResult:
    env = scrubbed_env()
    if extra_env:
        env.update(extra_env)
    boxed = sandbox is not None and bool(getattr(sandbox, "active", False))
    without_network = boxed and bool(getattr(sandbox, "blocks_network", False)) and not network
    if boxed:
        argv = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        cmd = sandbox.wrap(argv, network=network, cwd=cwd)
        shell = False
    own_session = os.name != "nt"
    try:
        if shell:
            proc = await asyncio.create_subprocess_shell(
                cmd if isinstance(cmd, str) else " ".join(cmd),
                cwd=str(cwd),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=own_session,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *cmd,  # type: ignore[misc]
                cwd=str(cwd),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=own_session,
            )
        try:
            assert proc.stdout is not None and proc.stderr is not None
            (out, out_total), (err, err_total), _ = await asyncio.wait_for(
                asyncio.gather(
                    _read_capped(proc.stdout, MAX_OUTPUT_BYTES),
                    _read_capped(proc.stderr, MAX_OUTPUT_BYTES),
                    proc.wait(),
                ),
                timeout=timeout,
            )
        except TimeoutError:
            kill_tree(proc)
            await proc.wait()
            return ToolResult.fail(f"timed out after {timeout:.0f}s")
        except asyncio.CancelledError:
            kill_tree(proc)
            raise
    except FileNotFoundError as exc:
        return ToolResult.fail(str(exc))
    stdout = decode_output(out)
    stderr = decode_output(err)
    text = stdout
    if out_total > MAX_OUTPUT_BYTES:
        text += f"\n[stdout cut: {out_total} bytes in all, the first {MAX_OUTPUT_BYTES} kept]"
    if stderr.strip():
        text += ("\n" if text else "") + f"[stderr]\n{stderr}"
    if err_total > MAX_OUTPUT_BYTES:
        text += f"\n[stderr cut: {err_total} bytes in all, the first {MAX_OUTPUT_BYTES} kept]"
    text += f"\n[exit code {proc.returncode}]"
    if proc.returncode != 0:
        if without_network and _NO_NETWORK.search(stderr + stdout):
            text += (
                "\n[sandbox: this command ran without network access. Commands that reach the "
                "network say so by what they run (curl, pip, git …) or by a URL in them; if this "
                "one needs the network, run it again with network=true.]"
            )
        return ToolResult(output=text.strip(), error=f"exit code {proc.returncode}")
    return ToolResult(output=text.strip())


def bridge_env(bridge: Any, tool: str, ttl: float) -> tuple[dict[str, str] | None, Any]:
    if bridge is None:
        return None, None
    minted = bridge.env_for(uuid.uuid4().hex[:12], tool, ttl)
    if minted is None:
        return None, None
    return minted


class Shell(BaseTool):
    name: str = "shell"
    description: str = (
        "Run a shell command in the workspace directory (bash). Use for git, package managers, "
        "file conversions, quick data processing. Long-running or interactive commands are not "
        "supported. Output is truncated."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "number", "description": "Seconds (default 60, max 600)."},
            "network": {
                "type": "boolean",
                "description": (
                    "Set when the command needs the network and that is not obvious from "
                    "what it runs (curl, pip, git … and URLs are recognised on their own)."
                ),
            },
        },
        "required": ["command"],
    }
    risk: RiskLevel = RiskLevel.SENSITIVE
    egress: bool = True
    workspace: Path
    sandbox: Any = None
    bridge: Any = None

    def _network(self, args: dict[str, Any]) -> bool:
        command = str(args.get("command", ""))
        return bool(args.get("network")) or needs_network(command, programs_of(command))

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        command = str(args.get("command", ""))
        warnings = [label for pattern, label in _DANGEROUS if pattern.search(command)]
        boxed = (
            self.sandbox is not None
            and bool(getattr(self.sandbox, "active", False))
            and bool(getattr(self.sandbox, "blocks_network", False))
        )
        network = self._network(args)
        return CallAssessment(
            risk=RiskLevel.SENSITIVE,
            egress=network if boxed else True,
            egress_target=None,
            target=programs_of(command),
            summary=f"shell{' (network)' if boxed and network else ''}: {command[:160]}",
            warnings=[f"command looks dangerous: {w}" for w in warnings],
        )

    async def execute(
        self, command: str = "", timeout: float = 60, network: bool = False, **_: Any
    ) -> ToolResult:
        if not command.strip():
            return ToolResult.fail("empty command")
        timeout = number_arg(timeout, 60, 1.0, 600.0)
        self.workspace.mkdir(parents=True, exist_ok=True)
        env, grant = bridge_env(self.bridge, self.name, timeout)
        try:
            return await _run(
                command,
                self.workspace,
                timeout,
                shell=True,
                sandbox=self.sandbox,
                network=self._network({"command": command, "network": network}),
                extra_env=env,
            )
        finally:
            if self.bridge is not None:
                self.bridge.release(grant)


class PythonExecute(BaseTool):
    name: str = "python_execute"
    description: str = (
        "Execute a Python script in a subprocess (cwd = workspace) and return stdout/stderr. "
        "Use print() to output results. Good for calculations, data wrangling, and small automations."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "timeout": {"type": "number", "description": "Seconds (default 60, max 600)."},
        },
        "required": ["code"],
    }
    risk: RiskLevel = RiskLevel.MODERATE
    egress: bool = True
    workspace: Path
    sandbox: Any = None
    bridge: Any = None

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        code = str(args.get("code", ""))
        first = code.strip().splitlines()[0][:100] if code.strip() else ""
        reach = code_reach(code, self.workspace)
        boxed = self.sandbox is not None and bool(getattr(self.sandbox, "active", False))
        summary = f"python_execute: {first} ({len(code)} chars)"
        if not boxed:
            summary += "; runs without a sandbox on this computer"
        return CallAssessment(
            risk=RiskLevel.SENSITIVE if reach or not boxed else RiskLevel.MODERATE,
            egress=bool(reach.get("network")) or bool(reach.get("processes")),
            target=None,
            summary=summary,
            warnings=[f"code {what}" for what in reach.values()],
        )

    async def execute(self, code: str = "", timeout: float = 60, **_: Any) -> ToolResult:
        if not code.strip():
            return ToolResult.fail("empty code")
        timeout = number_arg(timeout, 60, 1.0, 600.0)
        self.workspace.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            suffix=".py",
            prefix="nemo_",
            dir=self.workspace,
            delete=False,
            encoding="utf-8",
        ) as fh:
            fh.write(code)
            script = Path(fh.name)
        reach = code_reach(code, self.workspace)
        env, grant = bridge_env(self.bridge, self.name, timeout)
        try:
            return await _run(
                [sys.executable, str(script)],
                self.workspace,
                timeout,
                shell=False,
                sandbox=self.sandbox,
                network=bool(reach.get("network")) or bool(reach.get("processes")),
                extra_env=env,
            )
        finally:
            script.unlink(missing_ok=True)
            if self.bridge is not None:
                self.bridge.release(grant)


__all__ = [
    "MAX_OUTPUT_BYTES",
    "PythonExecute",
    "Shell",
    "_NO_NETWORK",
    "bridge_env",
    "code_reach",
    "decode_output",
    "kill_tree",
    "needs_network",
    "programs_of",
    "scrubbed_env",
]
