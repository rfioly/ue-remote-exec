#!/usr/bin/env python3
"""Bisect Unreal's Python Remote Execution discovery, one stage at a time.

Every failure in this protocol looks identical from the outside:

    Could not find an open Unreal Editor instance!

or, if you got further:

    RuntimeError: Remote party failed to attempt the command socket connection!

Those messages are printed after the *last* stage fails, so people spend weeks
guessing. This script runs each stage in isolation and prints which one broke,
so the answer is one line instead of one thread.

Usage:
    python diagnose-discovery.py
    python diagnose-discovery.py --join 0.0.0.0 --ttl 1
    python diagnose-discovery.py --iface 192.168.1.36     # non-default setups

Requires: Python 3.8+, no third-party packages, works on Windows/macOS/Linux.
Run it while the editor is open with *Edit > Project Settings > Plugins >
Python > Enable Remote Execution* ticked. Close anything else that might hold
UDP 6766 (a second client, a previous run of this script).

Exit codes:
    0  all eight stages passed (stage 0 plus the seven that follow)
    1  the network is fine, but no editor answered (settings / firewall / not running)
    2  the local socket is broken - the editor was never the problem

Stage 0 runs before all of them and answers the question that decides the rest:
does this platform let a socket bound to a specific address receive group
traffic? Windows does. Linux does not. That single difference is why the same
project settings work for one person and not the next.
"""

import argparse
import json
import socket
import struct
import sys
import time
import uuid

GROUP = "239.0.0.1"
PORT = 6766
MAGIC = "ue_py"
VERSION = 1

# 5.8 ships with these two, and they are the reason the defaults here are not
# 0.0.0.0: the editor's own socket is bound and joined on the loopback NIC only.
DEFAULT_BIND = "0.0.0.0"
DEFAULT_JOIN = "127.0.0.1"

OK = "ok  "
BAD = "FAIL"


def ping(source):
    return json.dumps(
        {"version": VERSION, "magic": MAGIC, "type": "ping", "source": source},
        separators=(",", ":"),
    ).encode()


def describe_platform():
    print(f"python           {sys.version.split()[0]} on {sys.platform}")
    print(f"SO_REUSEPORT     {hasattr(socket, 'SO_REUSEPORT')}")
    print(f"SO_REUSEADDR     {hasattr(socket, 'SO_REUSEADDR')}")
    print(f"IP_MULTICAST_IF  {hasattr(socket, 'IP_MULTICAST_IF')}")
    print(f"hostname         {socket.gethostname()}")
    try:
        _h, _a, ips = socket.gethostbyname_ex(socket.gethostname())
        print(f"local ipv4       {ips}")
    except OSError as exc:
        print(f"local ipv4       <lookup failed: {exc}>")
    print()


def stage_0_bind_filters():
    """Does *this* platform filter multicast by bind address?

    This is the one difference that makes the same settings work on your machine
    and fail on someone else's. Windows hands a group datagram to a member socket
    regardless of what it bound; Linux drops it unless the socket is bound to
    0.0.0.0 or to the interface the datagram actually arrived on.

    Two sockets, two ephemeral ports (so this never fights the editor for 6766),
    both joined on loopback, one datagram each. Returns the recommended --bind.
    """
    results = {}
    for label, bind_addr in (("0.0.0.0", "0.0.0.0"), ("127.0.0.1", "127.0.0.1")):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_addr, 0))
            port = sock.getsockname()[1]
            mreq = struct.pack("4s4s", socket.inet_aton(GROUP),
                               socket.inet_aton("127.0.0.1"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(0.5)
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                              socket.inet_aton("127.0.0.1"))
                time.sleep(0.05)
                tx.sendto(b"x", (GROUP, port))
            finally:
                tx.close()
            try:
                sock.recvfrom(16)
                results[label] = True
            except (socket.timeout, ConnectionResetError):
                results[label] = False
        except OSError:
            results[label] = None
        finally:
            sock.close()

    if results.get("0.0.0.0") is False:
        print("[FAIL] 0 this machine cannot deliver a loopback group datagram at all")
        print("         Multicast is off, blocked, or the kernel has rp_filter set")
        print("         to drop it. Nothing below will work; fix networking first.")
        return None

    if results.get("127.0.0.1"):
        print("[ok  ] 0 bind address does not filter group traffic here "
              "(Windows-like)")
        return DEFAULT_BIND

    print("[ok  ] 0 this platform filters group traffic by bind address (Linux-like)")
    print("         bind 0.0.0.0 -> received, bind 127.0.0.1 -> dropped.")
    print("         So --bind 127.0.0.1 can never work here, whatever the editor")
    print("         settings say. Using --bind 0.0.0.0.")
    return "0.0.0.0"


def stage_1_bind(bind_addr):
    """The editor binds the group port too. On BSD/macOS two sockets on the same
    port need SO_REUSEPORT, not SO_REUSEADDR; Windows has no SO_REUSEPORT at all."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            used = "SO_REUSEPORT"
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            used = "SO_REUSEADDR"
        sock.bind((bind_addr, PORT))
    except OSError as exc:
        sock.close()
        print(f"[{BAD}] 1 bind {bind_addr}:{PORT} -> {exc}")
        print("         Something else already owns UDP 6766 - a second copy of")
        print("         your tool, another client, or this script running twice.")
        return None
    print(f"[{OK}] 1 bind {bind_addr}:{PORT} (as {used})")
    return sock


def stage_2_join(sock, iface):
    """IP_ADD_MEMBERSHIP. The editor broadcasts its pong to the *group*, so
    without this you will never see a reply even if the editor answered."""
    addr = iface or "0.0.0.0"
    try:
        mreq = struct.pack("4s4s", socket.inet_aton(GROUP), socket.inet_aton(addr))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError as exc:
        print(f"[{BAD}] 2 join {GROUP} on {addr} -> {exc}")
        print("         that interface cannot do multicast, or does not exist.")
        print("         On macOS try 0.0.0.0; loopback is not always multicast-capable.")
        return False
    print(f"[{OK}] 2 join {GROUP} on {addr}")
    return True


def stage_3_ttl(sock, ttl):
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
    except OSError as exc:
        print(f"[{BAD}] 3 IP_MULTICAST_TTL = {ttl} -> {exc}")
        return
    note = "  (machine-local: default in 5.8)" if ttl == 0 else ""
    print(f"[{OK}] 3 IP_MULTICAST_TTL = {ttl}{note}")


def stage_4_loopback(sock):
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    except OSError as exc:
        print(f"[{BAD}] 4 IP_MULTICAST_LOOP -> {exc}")
        return
    print(f"[{OK}] 4 IP_MULTICAST_LOOP = 1")


def stage_5_iface(sock, iface):
    """This one returns success on interfaces that cannot route multicast, and
    then drops every packet. A green line here is not proof - stage 6 is."""
    if not iface:
        print(f"[{OK}] 5 IP_MULTICAST_IF = <kernel default>")
        return True
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
    except OSError as exc:
        print(f"[{BAD}] 5 IP_MULTICAST_IF = {iface} -> {exc}")
        print("         127.0.0.1 is not a valid outgoing multicast interface")
        print("         on some systems. Use 0.0.0.0 to let the kernel choose.")
        return False
    back = sock.getsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, 4)
    print(f"[{OK}] 5 IP_MULTICAST_IF = {iface} (readback {socket.inet_ntoa(back)})")
    print("         accepted != usable: if stage 6 fails, try 0.0.0.0 here.")
    return True


def stage_6_send_self(sock, source, wait=2.0):
    """Send a ping to the group. Two things can come back:

    - our own ping, because IP_MULTICAST_LOOP echoes it (proves the packet left)
    - a pong from the editor (proves discovery works, full stop)

    Returns the node id if an editor answered, True if only the loopback copy
    came back, and False if nothing did.
    """
    try:
        sock.sendto(ping(source), (GROUP, PORT))
    except OSError as exc:
        print(f"[{BAD}] 6 send to {GROUP}:{PORT} -> {exc}")
        return False
    deadline = time.time() + wait
    saw_loopback = False
    while time.time() < deadline:
        sock.settimeout(max(0.05, deadline - time.time()))
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            break
        except ConnectionResetError:
            # Windows reports ICMP port-unreachable here. Harmless for multicast.
            continue
        except OSError:
            continue
        try:
            msg = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            continue
        if msg.get("magic") != MAGIC:
            continue
        kind = msg.get("type")
        if kind == "ping":
            saw_loopback = True
        elif kind == "pong" and msg.get("source"):
            info = msg.get("data") or {}
            print(f"[{OK}] 6 AN EDITOR ANSWERED from {addr[0]}:{addr[1]}")
            print(f"         node_id      {msg['source']}")
            for key in ("project_root", "project_name", "engine_version"):
                if info.get(key):
                    print(f"         {key:<12} {info[key]}")
            return msg["source"]
    if saw_loopback:
        print(f"[{OK}] 6 loopback works: our own ping came back")
        print("         The socket is configured correctly. No editor answered,")
        print("         which is stage 7's problem, not the network's.")
        return True
    print(f"[{BAD}] 6 sent a ping to {GROUP}:{PORT}, nothing came back")
    print("         No loopback copy either, so the packet never left the socket.")
    print("         That is stages 2-5, not the editor.")
    return False


def stage_7_listen_editor(sock, source, node_id, seconds=5.0):
    """Discovery is only half of it. The editor dials *you* over TCP.

    The `dest` field matters and gets this wrong constantly: it is checked by
    PassesReceiveFilter (`!Source.Equals(InNodeId) && (Dest.IsEmpty() ||
    Dest.Equals(InNodeId))`), so a destination of "*" matches no node and is
    silently dropped. It must be the node id from the pong, or empty to
    broadcast.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen(1)
        listener.settimeout(0.5)
    except OSError as exc:
        listener.close()
        print(f"[{BAD}] 7 cannot listen on TCP -> {exc}")
        return False

    open_msg = json.dumps(
        {"version": VERSION, "magic": MAGIC, "type": "open_connection",
         "source": source, "dest": node_id or "",
         "data": {"command_ip": "127.0.0.1", "command_port": port}},
        separators=(",", ":"),
    ).encode()

    deadline = time.time() + seconds
    next_send = 0.0
    try:
        while time.time() < deadline:
            if time.time() >= next_send:
                try:
                    sock.sendto(open_msg, (GROUP, PORT))
                except OSError:
                    pass
                next_send = time.time() + 0.5
            try:
                conn, addr = listener.accept()
            except socket.timeout:
                continue
            conn.close()
            print(f"[{OK}] 7 the editor dialled back from {addr[0]}:{addr[1]}")
            print("         TCP direction confirmed: the editor is the client,")
            print("         so you must be listening before you ask.")
            return True
    finally:
        listener.close()

    print(f"[{BAD}] 7 listening on 127.0.0.1:{port}, but no editor dialled back")
    print(f"         sent  dest={node_id or '<empty = broadcast>'}")
    print("         If stage 6 found no editor, fix that first. Otherwise check")
    print("         the firewall, or that nothing is blocking inbound TCP.")
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", default=None,
                    help=f"address to bind UDP {PORT} on (default: detected by stage 0, "
                         f"which falls back to {DEFAULT_BIND})")
    ap.add_argument("--join", default=DEFAULT_JOIN,
                    help=f"interface to join the group on (default {DEFAULT_JOIN}, "
                         "which is what 5.8 uses; try 0.0.0.0 if that fails)")
    ap.add_argument("--iface", default=None,
                    help=f"outgoing multicast interface (default: same as --join)")
    ap.add_argument("--ttl", type=int, default=1,
                    help="multicast TTL (default 1; 5.8 ships with 0 = machine-local only)")
    ap.add_argument("--seconds", type=float, default=5.0,
                    help="how long to wait for the editor to dial back")
    args = ap.parse_args(argv)

    iface = args.iface if args.iface is not None else args.join
    source = str(uuid.uuid4())

    print("=" * 72)
    print("Unreal Python Remote Execution - discovery bisect")
    print("=" * 72)
    describe_platform()

    detected = stage_0_bind_filters()
    if detected is None:
        return 2
    bind_addr = args.bind or detected
    print()

    sock = stage_1_bind(bind_addr)
    if sock is None:
        return 2
    node_id = None
    try:
        if not stage_2_join(sock, args.join):
            return 2
        stage_3_ttl(sock, args.ttl)
        stage_4_loopback(sock)
        if not stage_5_iface(sock, iface):
            return 2
        found = stage_6_send_self(sock, source)
        if found is False:
            return 2
        if found is not True:
            node_id = found
        print()
        if not stage_7_listen_editor(sock, source, node_id, args.seconds):
            return 1
    finally:
        sock.close()

    print()
    print("All eight stages passed. The protocol works on this machine.")
    print("If your tool still fails, the bug is in the tool, not the network.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
