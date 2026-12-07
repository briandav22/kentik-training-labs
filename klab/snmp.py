"""SNMP for the NMS lab: turn on the host's own snmpd with a known community, and ask it one question.

The device in this lab is real: the student's Linux host, answering with its real CPU, memory and interfaces.
"""
import binascii
import os
import shutil
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

CONF = "/etc/snmp/snmpd.conf"
MARK = "# klab"
PROC = "/proc"                     # tests point this at a scratch folder
# Moving snmpd to 127.0.0.1 (Brian's lab host, Dec 7, 2026: its snmpd answered on every address, so none of the
# seven made-up devices could answer on UDP 161). snmpd adds every agentAddress line together and won't start if
# two of them clash, so the host's own lines are commented out, with OFF in front so `down` can put them back.
# snmpd reads a comment after an address as part of it, so the lab's line is marked by the line above it.
LISTEN_MARK = "# klab listen: snmpd answers on 127.0.0.1 only, so the lab's devices can answer on UDP 161"
OFF = "#klab off: "
LOCAL = "agentAddress udp:127.0.0.1:161"
COMMUNITY = "kentik-ro"            # what the host really answers to
WRONG_COMMUNITY = "netops-ro"      # what the customer's old document says
SYS_NAME = (1, 3, 6, 1, 2, 1, 1, 5, 0)


def installed() -> bool:
    return shutil.which("snmpd") is not None


def _lines() -> List[str]:
    try:
        with open(CONF) as f:
            return f.read().splitlines()
    except OSError:
        return []


def _restart() -> str:
    """Restart snmpd: systemctl where there is one, service on older hosts (Ubuntu 14.04 has upstart).
    Popen, not subprocess.run, which Python 3.4 doesn't have."""
    problem = "Neither systemctl nor service was found; restart snmpd yourself"
    for cmd in (["systemctl", "restart", "snmpd"], ["service", "snmpd", "restart"]):
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        except OSError:
            continue
        _, err = p.communicate()
        if p.returncode == 0:
            return ""
        problem = err.strip() or "couldn't restart snmpd"
    return problem


def _write(lines: List[str]) -> str:
    try:
        with open(CONF, "w") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as e:
        return "can't write %s: %s" % (CONF, e.strerror)
    return ""


def _drop_local(lines: List[str]) -> List[str]:
    """The file without the lab's own address (the mark and the line under it)."""
    out, skip = [], False
    for ln in lines:
        if skip and ln.strip() == LOCAL:
            skip = False
            continue
        skip = ln.strip() == LISTEN_MARK
        if not skip:
            out.append(ln)
    return out


def _local(lines: List[str]) -> List[str]:
    """The same file with snmpd answering on 127.0.0.1 only: the host's own agentAddress lines commented out and
    the lab's one added. Running it twice changes nothing more."""
    out = []
    for ln in _drop_local(lines):
        words = ln.split()
        if words and words[0].lower() == "agentaddress":
            ln = OFF + ln
        out.append(ln)
    return out + [LISTEN_MARK, LOCAL]


def _unlocal(lines: List[str]) -> List[str]:
    """The file as it was before _local."""
    return [ln[len(OFF):] if ln.startswith(OFF) else ln for ln in _drop_local(lines)]


def configure(on: bool) -> str:
    """Add or remove the lab's own lines in snmpd.conf (each ends with the klab mark). Returns a problem, or ''.
    Lab 11 also makes snmpd answer on 127.0.0.1 only: on every address it couldn't start next to the made-up
    devices. `down` puts the address back (restore_listen)."""
    lines = _lines()
    kept = [ln for ln in lines if not ln.rstrip().endswith(MARK)]
    if on:
        kept = _local(kept) + ["rocommunity %s 127.0.0.1  %s" % (COMMUNITY, MARK)]
    if kept == lines:
        return ""
    return _write(kept) or _restart()


# ------------------------------------------------------------------ who holds UDP 161

def _udp_inodes(port: int) -> Dict[str, List[str]]:
    """Local address -> socket inodes, for every IPv4 UDP socket on this port (from /proc/net/udp)."""
    found = {}
    try:
        with open(os.path.join(PROC, "net", "udp")) as f:
            rows = f.read().splitlines()[1:]
    except OSError:
        return found
    for row in rows:
        cols = row.split()
        if len(cols) < 10 or ":" not in cols[1]:
            continue
        hexip, hexport = cols[1].split(":")
        try:
            if int(hexport, 16) != port:
                continue
            ip = socket.inet_ntoa(int(hexip, 16).to_bytes(4, sys.byteorder))   # in the kernel's own byte order
        except (ValueError, OverflowError):
            continue
        found.setdefault(ip, []).append(cols[9])
    return found


def _owner(inodes: List[str]) -> Optional[Tuple[int, str]]:
    """The process (pid, name) with one of these sockets open, or None if none can be found (needs root)."""
    want = set("socket:[%s]" % i for i in inodes)
    try:
        pids = [n for n in os.listdir(PROC) if n.isdigit()]
    except OSError:
        return None
    for pid in pids:
        fds = os.path.join(PROC, pid, "fd")
        try:
            links = [os.readlink(os.path.join(fds, fd)) for fd in os.listdir(fds)]
        except OSError:
            continue
        if want.intersection(links):
            try:
                with open(os.path.join(PROC, pid, "comm")) as f:
                    return int(pid), f.read().strip()
            except OSError:
                return int(pid), "?"
    return None


def holders(port: int = 161) -> Dict[str, Tuple[int, str]]:
    """Who holds this UDP port, by local address: {"0.0.0.0": (812, "snmpd")}. 0.0.0.0 is every address."""
    out = {}
    for ip, inodes in _udp_inodes(port).items():
        owner = _owner(inodes)
        out[ip] = owner or (0, "?")
    return out


def every_address(port: int = 161) -> Optional[Tuple[int, str]]:
    """The process holding this UDP port on every address (0.0.0.0), which no device can then share; or None."""
    return holders(port).get("0.0.0.0")


def _settled(want_local: bool, wait: float) -> bool:
    """Wait for snmpd to answer on 127.0.0.1 only (want_local), or just to run again."""
    end = time.time() + wait
    while True:
        held = holders()
        snmpds = [ip for ip, (_, name) in held.items() if name == "snmpd"]
        if want_local and snmpds == ["127.0.0.1"]:
            return True
        if not want_local and snmpds:
            return True
        if time.time() >= end:
            return False
        time.sleep(0.2)


def listen_local(wait: float = 5.0) -> str:
    """Make the host's snmpd answer on 127.0.0.1 only, so the devices can answer on their own addresses. If it
    still answers on every address afterwards (set somewhere else, such as snmpd's command line), the file goes
    back as it was. Returns a problem, or ''."""
    lines = _lines()
    if not lines:
        return "can't read %s" % CONF
    new = _local(lines)
    if new != lines:
        problem = _write(new) or _restart()
        if problem:
            return problem
    if _settled(True, wait):
        return ""
    _write(lines)
    _restart()
    return ("snmpd still answers on every address after %s said 127.0.0.1, so its address is set somewhere else "
            "(on Ubuntu 14.04, perhaps SNMPDOPTS in /etc/default/snmpd). %s is as it was." % (CONF, CONF))


def restore_listen() -> str:
    """Put back the addresses snmpd answered on before listen_local or lab 11. Returns a problem, or ''."""
    lines = _lines()
    old = _unlocal(lines)
    if old == lines:
        return ""
    return _write(old) or _restart()


# ------------------------------------------------------------------ one SNMPv2c GET, by hand

def _tlv(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 128:
        return bytes([tag, n]) + body
    size = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + body


def _int(v: int) -> bytes:
    return _tlv(0x02, v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big", signed=True))


def _oid(oid: Tuple[int, ...]) -> bytes:
    body = bytes([40 * oid[0] + oid[1]])
    for part in oid[2:]:
        chunk = [part & 0x7F]
        part >>= 7
        while part:
            chunk.append(0x80 | (part & 0x7F))
            part >>= 7
        body += bytes(reversed(chunk))
    return _tlv(0x06, body)


def get_request(community: str, oid: Tuple[int, ...] = SYS_NAME, request_id: int = 0x4B4C) -> bytes:
    varbinds = _tlv(0x30, _tlv(0x30, _oid(oid) + _tlv(0x05, b"")))
    pdu = _tlv(0xA0, _int(request_id) + _int(0) + _int(0) + varbinds)
    return _tlv(0x30, _int(1) + _tlv(0x04, community.encode()) + pdu)


def _read(buf: bytes, off: int) -> Tuple[int, bytes, int]:
    tag, n = buf[off], buf[off + 1]
    off += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[off:off + k], "big")
        off += k
    return tag, buf[off:off + n], off + n


def parse_value(reply: bytes) -> Optional[str]:
    """The first value in an SNMP response, as text. None if the reply isn't one we understand."""
    try:
        _, msg, _ = _read(reply, 0)
        off = 0
        for _ in range(2):                      # version, community
            _, _, off = _read(msg, off)
        tag, pdu, _ = _read(msg, off)
        if tag != 0xA2:
            return None
        off = 0
        for _ in range(3):                      # request id, error status, error index
            _, _, off = _read(pdu, off)
        _, vbl, _ = _read(pdu, off)
        _, vb, _ = _read(vbl, 0)
        _, _, off = _read(vb, 0)                # the OID
        tag, val, _ = _read(vb, off)
        if tag == 0x04:
            return val.decode(errors="replace")
        if tag in (0x02, 0x41, 0x42, 0x43):
            return str(int.from_bytes(val, "big"))
        return "(no such object)" if tag in (0x80, 0x81, 0x82) else binascii.hexlify(val).decode()   # not .hex(): 3.5+
    except (IndexError, ValueError):
        return None


def test(community: str, host: str = "127.0.0.1", port: int = 161, timeout: float = 2.0) -> Optional[str]:
    """Ask the host its name with this community. Returns the answer, or None if nothing came back."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(get_request(community), (host, port))
        return parse_value(s.recvfrom(65535)[0])
    except OSError:
        return None
    finally:
        s.close()
