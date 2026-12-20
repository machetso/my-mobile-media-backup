"""Find services in the local network by mDNS (DNS-SD) without avahi – the Windows version of
`avahi-browse -rpt` (user request 2026-12-20: the Windows version gets the same abilities as the
Linux one; on Windows the phone app in backup mode and its "Backup requests from the computer" were
never found by name, only at their last address).

One question is sent from every network adapter of the computer (a computer with Wi-Fi, cable,
VPN … sends a multicast only on ONE of them otherwise – found 2026-12-20: Tailscale took it and no
device answered). The question asks for a direct answer (RFC 6762 §5.4 "QU" from a normal port,
§6.7): the answers come straight back to this program, no listening on port 5353 is needed (on
Windows the system already uses it). Answers without the address or port of a service are asked
for once more. No Qt here.
"""

import ipaddress
import socket
import struct
import time

GROUP = ("224.0.0.251", 5353)
PTR, A, TXT, SRV = 12, 1, 16, 33
QU = 0x8000            # "answer me directly" (unicast-response bit of the question class)


# =========================================================================== packets

def _name(text):
    out = b""
    for part in text.rstrip(".").split("."):
        raw = part.encode("utf-8")
        if not raw or len(raw) > 63:
            raise ValueError(f"bad DNS name {text!r}")
        out += bytes([len(raw)]) + raw
    return out + b"\0"


def query_packet(questions):
    """questions: [(name, type)] – every one with the QU bit."""
    body = b"".join(_name(n) + struct.pack("!HH", t, 1 | QU) for n, t in questions)
    return struct.pack("!HHHHHH", 0, 0, len(questions), 0, 0, 0) + body


def _read_name(data, pos, depth=0):
    """(name, position after the name) – follows compression pointers."""
    labels = []
    while True:
        if pos >= len(data) or depth > 20:
            raise ValueError("bad name")
        n = data[pos]
        if n == 0:
            return ".".join(labels), pos + 1
        if n & 0xC0 == 0xC0:
            if pos + 1 >= len(data):
                raise ValueError("bad pointer")
            ptr = ((n & 0x3F) << 8) | data[pos + 1]
            rest, _ = _read_name(data, ptr, depth + 1)
            if rest:
                labels.append(rest)
            return ".".join(labels), pos + 2
        labels.append(data[pos + 1:pos + 1 + n].decode("utf-8", "replace"))
        pos += 1 + n


def parse(data):
    """All records of an answer: [(name, type, value)] with value
    PTR: name · SRV: (port, target) · TXT: {key: value} · A: 'ip'. Broken packets give []."""
    try:
        _id, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", data[:12])
        if not flags & 0x8000:                      # a question (another computer asking), no answer
            return []
        pos = 12
        for _ in range(qd):
            _n, pos = _read_name(data, pos)
            pos += 4
        out = []
        for _ in range(an + ns + ar):
            name, pos = _read_name(data, pos)
            rtype, _cls, _ttl, size = struct.unpack("!HHIH", data[pos:pos + 10])
            pos += 10
            rdata, start, pos = data[pos:pos + size], pos, pos + size
            if rtype == PTR:
                out.append((name, PTR, _read_name(data, start)[0]))
            elif rtype == SRV and size >= 7:
                port = struct.unpack("!H", rdata[4:6])[0]
                out.append((name, SRV, (port, _read_name(data, start + 6)[0])))
            elif rtype == TXT:
                txt, i = {}, 0
                while i < len(rdata):
                    item = rdata[i + 1:i + 1 + rdata[i]].decode("utf-8", "replace")
                    i += 1 + rdata[i]
                    if "=" in item:
                        k, v = item.split("=", 1)
                        txt[k] = v
                out.append((name, TXT, txt))
            elif rtype == A and size == 4:
                out.append((name, A, socket.inet_ntoa(rdata)))
        return out
    except (ValueError, struct.error, IndexError):
        return []


# =========================================================================== network

def adapter_ips():
    """IPv4 addresses of this computer's adapters that can reach phones (no loopback, no
    self-assigned 169.254.x, no VPN/CGNAT 100.64/10 like Tailscale)."""
    ips = []
    try:
        ips += [i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    try:                      # the default route's address (no packet is sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    res = []
    for ip in ips:
        try:
            a = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local or a in ipaddress.IPv4Network("100.64.0.0/10"):
            continue
        if ip not in res:
            res.append(ip)
    return res


def _sockets(ips):
    socks = []
    for ip in ips or [""]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            if ip:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
            s.bind((ip, 0))
            s.setblocking(False)
            socks.append(s)
        except OSError:
            pass
    return socks


def _exchange(socks, packet, until):
    """Send `packet` on every socket; collect answers until `until`: [(records, sender ip)]."""
    import select
    for s in socks:
        try:
            s.sendto(packet, GROUP)
        except OSError:
            pass
    got = []
    while socks:
        left = until - time.monotonic()
        if left <= 0:
            break
        try:
            ready, _, _ = select.select(socks, [], [], min(left, 0.25))
        except (OSError, ValueError):
            break
        for s in ready:
            try:
                data, src = s.recvfrom(9000)
            except OSError:
                continue
            got.append((parse(data), src[0]))
    return got


def browse(service_type, timeout=3.0, ips=None, names=False):
    """Services of `service_type` (e.g. '_phonebkp._tcp'): list of (txt dict, 'ip:port'), like
    `avahi-browse -rpt`; names=True: (instance name, txt dict, 'ip:port'). IPv4 only."""
    full = service_type.rstrip(".") + ".local"
    socks = _sockets(adapter_ips() if ips is None else ips)
    try:
        end = time.monotonic() + timeout
        records, senders = [], {}
        for recs, src in _exchange(socks, query_packet([(full, PTR)]), end - timeout / 3):
            records += recs
            for name, typ, _v in recs:
                senders.setdefault(name.lower(), src)
        instances = {v for n, t, v in records if t == PTR and n.lower() == full.lower()}
        # SRV / TXT / A that were not in the first answers: ask for them once
        have = {(n.lower(), t) for n, t, _v in records}
        more = [(i, t) for i in instances for t in (SRV, TXT) if (i.lower(), t) not in have]
        targets = {v[1] for n, t, v in records if t == SRV}
        more += [(h, A) for h in targets if (h.lower(), A) not in have]
        if more and time.monotonic() < end:
            for recs, _src in _exchange(socks, query_packet(more[:20]), end):
                records += recs
        srv = {n.lower(): v for n, t, v in records if t == SRV}
        txt = {n.lower(): v for n, t, v in records if t == TXT}
        addr = {n.lower(): v for n, t, v in records if t == A}
        res = []
        for inst in sorted(instances):
            port, host = srv.get(inst.lower(), (None, None))
            if not port:
                continue
            # the host's address; else the address its own answer came from (it is the phone itself)
            ip = addr.get(host.lower()) or senders.get(inst.lower())
            if not ip:
                continue
            hit = (txt.get(inst.lower(), {}), f"{ip}:{port}")
            if all(r[-1] != hit[1] for r in res):
                short = inst[:-len(full) - 1] if inst.lower().endswith("." + full.lower()) else inst
                res.append((short,) + hit if names else hit)
        return res
    finally:
        for s in socks:
            s.close()
