"""Whether a loopback TCP listener belongs to the current account.

Loopback ports are shared by every local account, so a listener on 127.0.0.1
is not necessarily this user's process. Work insights checks its Ollama port and
the native clients check Token Meter's own port before sending text or the API
token. Standard library only: the Linux tray and scripts/open-dashboard load
this file directly by path.
"""

import ipaddress
import os
import struct
import subprocess
import sys


def _family(host):
    return "IPv6" if ipaddress.ip_address(host).version == 6 else "IPv4"


def lsof_listener_owned(host, port):
    """macOS: lsof filtered by our UID lists only this account's listeners.

    Matches the configured address, or a wildcard of the same address family.
    Without root, lsof cannot see other accounts' sockets, so a more specific
    bind by another account over this user's wildcard is a documented residual.
    """
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-u", str(os.getuid()), "-iTCP:{}".format(int(port)),
             "-sTCP:LISTEN", "-Ftn"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode not in (0, 1):
        return None
    family = _family(host)
    kind = ""
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("t"):
            kind = line[1:]
        elif line.startswith("n"):
            address = line[1:].rpartition(":")[0]
            if kind == family and address in (host, "[{}]".format(host), "*"):
                return True
            # macOS IPv6 wildcard sockets are dual-stack by default and accept IPv4 connections.
            if family == "IPv4" and kind == "IPv6" and address in ("*", "[::ffff:{}]".format(host)):
                return True
    return False


def proc_address(hex_address):
    raw = bytes.fromhex(hex_address)
    # /proc/net prints each 32-bit word in host (little-endian) order.
    words = b"".join(struct.pack(">I", struct.unpack("<I", raw[i:i + 4])[0]) for i in range(0, len(raw), 4))
    return ipaddress.ip_address(words)


def proc_listener_owned(host, port, uid=None):
    """Linux: /proc/net lists every account's listeners.

    The kernel routes a connection to an exact-address listener before any
    wildcard, so when an exact match exists only its owners count. Otherwise
    every wildcard that could receive the connection must be ours.
    """
    target = ipaddress.ip_address(host)
    mapped = ipaddress.ip_address("::ffff:" + host) if target.version == 4 else None
    uid = os.getuid() if uid is None else uid
    exact, wildcard = [], []
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii") as table:
                rows = table.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 8 or fields[3] != "0A":
                continue
            address, _, port_hex = fields[1].partition(":")
            try:
                if int(port_hex, 16) != int(port):
                    continue
                local = proc_address(address)
                if local == target or (mapped is not None and local == mapped):
                    exact.append(int(fields[7]))
                elif local.is_unspecified and (local.version == target.version or local.version == 6):
                    wildcard.append(int(fields[7]))
            except ValueError:
                continue
    owners = exact or wildcard
    if not owners:
        return False
    return all(owner == uid for owner in owners)


_WINDOWS_PROBE = r"""
$ErrorActionPreference = 'Stop'
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$rows = @(Get-NetTCPConnection -LocalAddress '{host}' -LocalPort {port} -State Listen -ErrorAction SilentlyContinue)
if ($rows.Count -eq 0) {{ 'none'; exit }}
foreach ($row in $rows) {{
  $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($row.OwningProcess)"
  $owner = if ($process) {{ Invoke-CimMethod -InputObject $process -MethodName GetOwnerSid }} else {{ $null }}
  if (-not $owner -or $owner.Sid -ne $me) {{ 'other'; exit }}
}}
'mine'
"""


def windows_listener_owned(host, port):
    """Windows: every listener on the port must run under this account's SID."""
    script = _WINDOWS_PROBE.format(host=str(ipaddress.ip_address(host)), port=int(port))
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
            input=script.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    answer = result.stdout.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    return {"mine": True, "other": False, "none": False}.get(answer[0].strip())


def listener_owned_by_current_user(host, port):
    """True when the listener at host:port runs as this account; False when not; None if unknown."""
    if sys.platform == "darwin":
        return lsof_listener_owned(host, port)
    if sys.platform.startswith("linux"):
        return proc_listener_owned(host, port)
    if os.name == "nt":
        return windows_listener_owned(host, port)
    return None
