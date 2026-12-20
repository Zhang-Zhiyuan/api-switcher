"""Read-only Linux checks. Only fixed status codes leave the SSH host."""

import shlex


def runtime_command(port: int, home: str) -> str:
    # No login shell, shell startup files, config evaluation or temporary files.
    return ("command -v python3 >/dev/null 2>&1 || exit 127\n"
            f"python3 -I -B - {int(port)} {shlex.quote(home)} <<'PY'\n{RUNTIME_SCRIPT}\nPY")


RUNTIME_SCRIPT = r'''
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def managed_listener(proc, home, port):
    # A listening socket alone could belong to an unrelated proxy. Require
    # its inode on the managed process, including wildcard dual-stack binds.
    try:
        pid = int((home / ".config/api-switcher/ai-proxy.pid").read_text().strip())
        process = proc / str(pid)
        if pid <= 0 or process.stat().st_uid != os.getuid():
            return "unknown"
        args = (process / "cmdline").read_bytes().split(b"\0")
        if not args or not os.path.basename(args[0]).startswith((b"mihomo", b"clash")):
            return "unknown"
        if os.fsencode(home / ".config/mihomo") not in args:
            return "unknown"
        owned = set()
        for fd in (process / "fd").iterdir():
            try:
                owned.add(os.readlink(fd))
            except FileNotFoundError:
                continue
        for family, addresses in (("tcp", ("0100007F", "00000000")),
                                  ("tcp6", ("0" * 32, "0" * 16 + "FFFF00000100007F"))):
            table = proc / "net" / family
            if not table.exists():
                continue
            listeners = set()
            with table.open() as stream:
                for line in stream:
                    fields = line.split()
                    if len(fields) < 10 or fields[3] != "0A":
                        continue
                    address, _, number = fields[1].partition(":")
                    if address in addresses and int(number, 16) == port:
                        listeners.add("socket:[" + fields[9] + "]")
            if listeners:
                return "match" if listeners <= owned else "other"
        return "closed"
    except (OSError, ValueError):
        return "unknown"


def proxy_state(raw, port):
    # Do not print proxy URLs, environment values, command lines or paths.
    proxies = set()
    for pair in raw.split(b"\0"):
        key, _, value = pair.partition(b"=")
        key = key.lower()
        if key == b"no_proxy":
            for entry in value.lower().split(b","):
                host = entry.strip().partition(b":")[0]
                if host == b"*" or host.lstrip(b"*.") in (
                        b"api.openai.com", b"openai.com", b"chatgpt.com"):
                    return "bypass"
        if key in (b"https_proxy", b"all_proxy") and value.strip():
            proxies.add(value.strip().lower().rstrip(b"/"))
    if not proxies:
        return "missing"
    expected = {("http://" + host + ":" + str(port)).encode()
                for host in ("localhost", "127.0.0.1")}
    return "match" if proxies <= expected else "other"


def process_proxies(proc, port, codex_home):
    found = {"extension": set(), "app": set()}
    home_conflict = False
    try:
        entries = proc.iterdir()
        for item in entries:
            if not item.name.isdigit():
                continue
            try:
                if item.stat().st_uid != os.getuid():
                    continue
                name = (item / "comm").read_text().strip()
                if name not in ("codex", "node", "codex.exe"):
                    continue
                with (item / "cmdline").open("rb") as command:
                    args = command.read(16384).split(b"\0")
                if name == "node" and b"--type=extensionHost" in args and any(
                        b".vscode-server" in a or b".cursor-server" in a for a in args):
                    kind = "extension"
                elif name.startswith("codex") and b"app-server" in args:
                    kind = "app"
                else:
                    continue
                try:
                    with (item / "environ").open("rb") as stream:
                        raw = stream.read(262145)
                    if len(raw) > 262144:
                        found[kind].add("unknown")
                        continue
                    found[kind].add(proxy_state(raw, port))
                    if kind == "app":
                        value = next((pair[11:] for pair in raw.split(b"\0")
                                      if pair.startswith(b"CODEX_HOME=")), b"")
                        path = os.fsdecode(value) if value else str(Path.home() / ".codex")
                        home_conflict |= os.path.normpath(path) != codex_home
                except OSError:
                    found[kind].add("unknown")
            except (OSError, UnicodeError):
                continue
    except OSError:
        return {"extension": "unknown", "app": "unknown"}
    result = {key: ("absent" if not states else next(iter(states)) if len(states) == 1 else "mixed")
              for key, states in found.items()}
    if home_conflict:
        result["home"] = "other"
    return result


def login_state(home, codex_home):
    # Never send the CLI's output (even a masked API key) back over SSH.
    binary = shutil.which("codex")
    if not binary or not os.path.isabs(binary):
        return "unknown"
    try:
        status = subprocess.run([binary, "login", "status"], cwd=home,
                                env=dict(os.environ, CODEX_HOME=codex_home),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=5)
        return "present" if status.returncode == 0 else "unconfirmed"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def main():
    home = Path.home()
    proc = Path("/proc")
    port = int(sys.argv[1])
    configured = sys.argv[2] or os.environ.get("CODEX_HOME") or ".codex"
    for prefix in ("~/", "$HOME/", "${HOME}/"):
        if configured.startswith(prefix):
            configured = configured[len(prefix):]
            break
    codex_home = os.path.normpath(home / configured)
    result = process_proxies(proc, port, codex_home)
    result["login"] = login_state(home, codex_home)
    # Confirm ownership last, immediately before the network checks.
    result["listener"] = managed_listener(proc, home, port)
    print("codex-runtime\t" + json.dumps(result))


if __name__ == "__main__":
    main()
'''
