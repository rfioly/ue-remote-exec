"""
Talk to a running Unreal Engine 5 editor over its built-in Python Remote Execution
channel. No plugin, no C++, no project changes.
================================================================================

Prerequisites: in the editor, Project Settings -> Plugins -> Python, enable
"Enable Remote Execution?" and "Develop Mode", then restart the editor.

--------------------------------------------------------------------------------
Protocol
        (verbatim from UE 5.8's PythonScriptRemoteExecution.cpp comments, not
        guessed. Source:
        Engine/Plugins/Experimental/PythonScriptPlugin/Source/
        PythonScriptPlugin/Private/PythonScriptRemoteExecution.cpp)

Messages are UTF-8 JSON objects:
    {
        "version": 1,        // required, must equal 1
        "magic":   "ue_py",  // required
        "type":    "...",    // required
        "source":  "...",    // required, unique id of the sender (usually a GUID)
        "dest":    "...",    // optional, target node; empty means every node handles it
        "data":    ...       // optional, per-type payload
    }

Message types:
    "ping"             (UDP) discovery request
    "pong"             (UDP) discovery reply
        data: { user, machine, engine_version, engine_root,
                project_root, project_name }
    "open_connection"  (UDP) ask a node to connect to a TCP command server
        dest: the node that should connect out
        data: { command_ip, command_port }
    "close_connection" (UDP) ask a node to drop its TCP command connection
    "command"          (TCP) run remote Python
        dest: the node that should run it
        data: { command, unattended(bool), exec_mode(str) }
              exec_mode is EPythonCommandExecutionMode:
              "ExecuteFile" / "ExecuteStatement" / "EvaluateStatement"
    "command_result"   (TCP) the result
        data: { success(bool), command, result,
                output: [ { type: "Info"|"Warning"|"Error", output } ] }

The single most counter-intuitive part
--------------------------------------
The TCP direction is inverted. You do not connect to the editor -- the editor
connects to you:
    1. you listen on a local TCP port (you are the server)
    2. you send open_connection over UDP saying "connect to me at x:y"
    3. the editor connects out as a TCP client (in the source it is
       CommandChannelSocket->Connect(*CommandEndpoint.ToInternetAddr()))
    4. once connected you send "command" and it answers "command_result"

Why ping can return no pong
---------------------------
When the editor builds its multicast socket it does this:
    .BoundToAddress(MulticastBindAddress)
    .JoinedToGroup(MulticastGroupEndpoint.Address, MulticastBindAddress)
    .WithMulticastInterface(MulticastBindAddress)
One value is used as bind address, join interface *and* egress interface. In 5.8
that value defaults to 127.0.0.1, so the editor joins the group on the loopback
NIC only and nothing sent from a real NIC ever reaches it.

Two ways out:
  A. send outbound multicast on loopback too -- this library's default strategy,
     no configuration change needed, and the reason it works out of the box
  B. set Multicast Bind Address to 0.0.0.0 and restart the editor
--------------------------------------------------------------------------------

Usage:
    ue-remote discover                 find editors on the network
    ue-remote discover --raw           print the full reply JSON
    ue-remote exec "print('hi')"       run code in the editor
    ue-remote exec --file script.py
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import sys
import time
import uuid

MAGIC = "ue_py"
VERSION = 1
MULTICAST_GROUP = "239.0.0.1"
MULTICAST_PORT = 6766

# 0x9800000C = SIO_UDP_CONNRESET. Kept here as documentation of intent only --
# see _disable_udp_conn_reset() for why socket.ioctl() cannot be used.
SIO_UDP_CONNRESET = 0x9800000C


def _disable_udp_conn_reset(sock):
    """Tell Windows to stop reporting ICMP port-unreachable on this UDP socket.

    The obvious implementation does not work. CPython's socket.ioctl() accepts
    exactly three control codes -- SIO_RCVALL, SIO_KEEPALIVE_VALS and
    SIO_LOOPBACK_FAST_PATH -- and rejects everything else with
    ``ValueError: invalid ioctl command``. SIO_UDP_CONNRESET is not one of the
    three, so ``sock.ioctl(0x9800000C, 0)`` raises instead of doing anything,
    and the usual ``except OSError`` around it does not even catch it.

    So call WSAIoctl directly. Failure is tolerated: the receive loops already
    treat ConnectionResetError as "no data yet", which is all this was ever
    buying us.
    """
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:  # pragma: no cover - ctypes is always present on CPython
        return
    try:
        ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
        ws2.WSAIoctl.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p, ctypes.c_void_p,
        ]
        ws2.WSAIoctl.restype = ctypes.c_int
        disabled = wintypes.BOOL(False)
        returned = wintypes.DWORD(0)
        ws2.WSAIoctl(
            ctypes.c_void_p(int(sock.fileno())), SIO_UDP_CONNRESET,
            ctypes.byref(disabled), ctypes.sizeof(disabled),
            None, 0, ctypes.byref(returned), None, None,
        )
    except Exception:
        pass


def make_source_id() -> str:
    """A unique id for this node. The protocol says "usually a GUID", so use a GUID."""
    return str(uuid.uuid4()).upper()


def ping_payload(source: str) -> bytes:
    return json.dumps(
        {"version": VERSION, "magic": MAGIC, "type": "ping", "source": source},
        separators=(",", ":"),
    ).encode("utf-8")


def open_connection_payload(source: str, dest: str, command_ip: str, command_port: int) -> bytes:
    return json.dumps(
        {
            "version": VERSION,
            "magic": MAGIC,
            "type": "open_connection",
            "source": source,
            "dest": dest,
            "data": {"command_ip": command_ip, "command_port": command_port},
        },
        separators=(",", ":"),
    ).encode("utf-8")


def command_payload(source: str, dest: str, command: str,
                    exec_mode: str = "ExecuteFile", unattended: bool = True) -> bytes:
    return json.dumps(
        {
            "version": VERSION,
            "magic": MAGIC,
            "type": "command",
            "source": source,
            "dest": dest,
            "data": {"command": command, "unattended": unattended, "exec_mode": exec_mode},
        },
        separators=(",", ":"),
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# UDP: discovery
# ---------------------------------------------------------------------------
def make_multicast_socket(bind_addr: str, iface: str | None, group: str, port: int) -> socket.socket:
    """Build a UDP socket that can both send and receive multicast.

    Three things that must be right:

    1. Bind to the *multicast port* (6766). Multicast delivery matches on group
       address plus port, so binding a random port never receives a pong. Several
       processes may bind the same multicast port; with SO_REUSEADDR the kernel
       delivers each datagram to every member.

    2. Call IP_ADD_MEMBERSHIP. UE's pong goes back to the multicast group, not
       unicast to the requester (source: BroadcastPongMessage -> BroadcastMessage
       -> SendTo(BroadcastGroupAddr)). Without joining you receive nothing.

    3. The join interface must match the interface the editor sends its pong from.
       The editor uses MulticastBindAddress as bind address, join interface and
       egress interface, and with the 5.8 default of 127.0.0.1 it only uses
       loopback.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    _disable_udp_conn_reset(sock)

    sock.bind((bind_addr, port))

    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    except OSError:
        pass

    # join: imr_multiaddr + imr_interface
    mreq_iface = iface or "0.0.0.0"
    try:
        mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton(mreq_iface))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError as exc:
        print(f"    could not join {group} on {mreq_iface}: {exc}", file=sys.stderr)

    if iface:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
        except OSError as exc:
            print(f"    could not set multicast egress to {iface}: {exc}", file=sys.stderr)

    return sock


def collect(sock: socket.socket, targets: list[tuple[str, int]], duration: float,
            label: str = "") -> list[dict]:
    source = make_source_id()
    payload = ping_payload(source)
    for host, port in targets:
        try:
            sock.sendto(payload, (host, port))
        except OSError as exc:
            print(f"    send to {host}:{port} failed: {exc}", file=sys.stderr)

    replies: list[dict] = []
    seen = set()
    deadline = time.time() + duration
    while time.time() < deadline:
        sock.settimeout(max(0.05, deadline - time.time()))
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            break
        except ConnectionResetError:
            continue          # ICMP from an unrelated port; keep waiting
        except OSError:
            continue
        key = (addr, data)
        if key in seen:
            continue
        seen.add(key)
        entry = {"from": f"{addr[0]}:{addr[1]}", "raw": data.decode("utf-8", "replace")}
        try:
            entry["parsed"] = json.loads(entry["raw"])
        except json.JSONDecodeError:
            entry["parsed"] = None
        # drop our own ping bounced back by the multicast loop
        parsed = entry["parsed"]
        if isinstance(parsed, dict) and parsed.get("type") == "ping":
            continue
        replies.append(entry)
    return replies


def local_ipv4_addresses() -> list[str]:
    """Every local IPv4 address, so each can be tried as the join interface.

    Useful on machines with several virtual NICs, where the default may be the
    wrong one.
    """
    addresses = []
    try:
        _host, _aliases, ips = socket.gethostbyname_ex(socket.gethostname())
        addresses.extend(ips)
    except OSError:
        pass
    return [ip for ip in dict.fromkeys(addresses) if ip and not ip.startswith("169.254.")]


def build_strategies() -> list[tuple[str, str | None, str]]:
    """(bind address, join interface, description). Loopback first: 5.8 binds there."""
    strategies: list[tuple[str, str | None, str]] = [
        ("0.0.0.0", "127.0.0.1", "bind all + join on loopback (5.8 default BindAddress=127.0.0.1)"),
        ("127.0.0.1", "127.0.0.1", "bind loopback + join on loopback"),
        ("0.0.0.0", None, "bind all + system default join (BindAddress=0.0.0.0)"),
    ]
    for ip in local_ipv4_addresses():
        strategies.append(("0.0.0.0", ip, f"bind all + join on {ip}"))
    return strategies


def discover(group: str = MULTICAST_GROUP, port: int = MULTICAST_PORT,
             timeout: float = 3.0, verbose: bool = False) -> list[dict]:
    print("=" * 70)
    print("UE5 Python Remote Execution discovery")
    print(f"group: {group}:{port}")
    print("=" * 70)

    replies: list[dict] = []
    for bind_addr, iface, desc in build_strategies():
        print(f"\n[strategy] {desc}")
        print(f"   bind {bind_addr}:{port}, join {iface or 'default'}")
        try:
            sock = make_multicast_socket(bind_addr, iface, group, port)
        except OSError as exc:
            print(f"   socket failed: {exc}")
            continue
        try:
            round_replies = collect(sock, [(group, port)], timeout)
        finally:
            sock.close()
        if round_replies:
            print(f"   [ok] {len(round_replies)} reply/replies")
            replies = round_replies
            break
        print("   no reply")

    print()
    if not replies:
        print("No reply at all [x]")
        print()
        print("Check, in order:")
        print("  1. Is the editor running?")
        print("  2. Project Settings -> Plugins -> Python -> Enable Remote Execution?")
        print("     Ticked? Did you restart the editor afterwards?")
        print("  3. [Most effective] Set Multicast Bind Address to 0.0.0.0, restart.")
        print("     Reason: the engine uses one BindAddress as bind address, join")
        print("     interface and egress interface. With the 127.0.0.1 default it only")
        print("     joins on loopback and only sends from loopback, which external tools")
        print("     rarely match.")
        print("  4. Confirm Multicast Group Endpoint is 239.0.0.1:6766")
        print("  5. Turn off VPNs and virtual NICs -- they steal multicast")
        return []

    print(f"Found {len(replies)} reply/replies [ok]")
    for index, reply in enumerate(replies, 1):
        print()
        print(f"--- reply {index} from {reply['from']} ---")
        parsed = reply["parsed"]
        if parsed is None:
            print(f"  (not valid JSON) {reply['raw'][:500]}")
            continue
        print(f"  type   : {parsed.get('type')}")
        print(f"  source : {parsed.get('source')}   <- use this as `dest` later")
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        for key in ("project_name", "engine_version", "engine_root", "project_root",
                    "machine", "user"):
            if key in data:
                print(f"  {key:<15} = {data[key]}")
        if verbose:
            print("  full JSON:")
            print(json.dumps(parsed, ensure_ascii=False, indent=4))

    print()
    print("=" * 70)
    print("Next: pass the source above as dest to open_connection so the editor")
    print("connects back to your local TCP port.")
    print("=" * 70)
    return replies


# ---------------------------------------------------------------------------
# TCP: the command channel
#
# The direction is inverted: the editor is the TCP client, we are the server.
#   1. listen on a local TCP port
#   2. send open_connection over UDP: "connect to me at x:y"
#   3. the editor connects out (source: CommandChannelSocket->Connect(...))
#   4. send "command", receive "command_result"
#
# Frames have no length prefix and no terminator -- just bare JSON, one object at
# a time (the engine sends exactly Strlen bytes of the JSON). So messages are
# split by brace balancing, because TCP coalesces and fragments.
# ---------------------------------------------------------------------------

class EditorNode:
    """A discovered editor node."""

    def __init__(self, node_id: str, data: dict):
        self.node_id = node_id
        self.data = data or {}

    @property
    def project_name(self) -> str:
        return self.data.get("project_name", "?")

    def __str__(self) -> str:
        return f"{self.project_name} ({self.node_id})"


def find_editor(group: str = MULTICAST_GROUP, port: int = MULTICAST_PORT,
                timeout: float = 3.0) -> EditorNode | None:
    """Return the first reachable editor node, or None."""
    for bind_addr, iface, _desc in build_strategies():
        try:
            sock = make_multicast_socket(bind_addr, iface, group, port)
        except OSError:
            continue
        try:
            replies = collect(sock, [(group, port)], timeout)
        finally:
            sock.close()
        for reply in replies:
            parsed = reply.get("parsed") or {}
            if parsed.get("type") == "pong" and parsed.get("source"):
                return EditorNode(parsed["source"], parsed.get("data") or {})
    return None


def extract_json_objects(buffer: bytes) -> tuple[list[dict], bytes]:
    """Split complete JSON objects out of a byte stream.

    Returns (objects, leftover bytes). No delimiter is used, so braces are counted.
    Braces inside strings and escape characters must be skipped, otherwise a JSON
    value containing '{' throws the count off.
    """
    objects: list[dict] = []
    text = buffer.decode("utf-8", "replace")
    depth = 0
    in_string = False
    escaped = False
    start = -1

    consumed = 0
    for index, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = index
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    chunk = text[start:index + 1]
                    try:
                        objects.append(json.loads(chunk))
                    except json.JSONDecodeError:
                        pass
                    consumed = index + 1
                    start = -1

    remainder = text[consumed:].encode("utf-8") if consumed else buffer
    return objects, remainder


class EditorSession:
    """One full remote-execution session: discover, let the editor connect back,
    send a command, read the result."""

    def __init__(self, group: str = MULTICAST_GROUP, port: int = MULTICAST_PORT,
                 command_ip: str = "127.0.0.1", timeout: float = 3.0,
                 verbose: bool = True):
        self.group = group
        self.multicast_port = port
        self.command_ip = command_ip
        self.timeout = timeout
        self.verbose = verbose

        self.source = make_source_id()
        self.node: EditorNode | None = None
        self.udp: socket.socket | None = None
        self.server: socket.socket | None = None
        self.conn: socket.socket | None = None
        self.command_port: int | None = None
        self._rx_buffer = b""

    # -- lifecycle -------------------------------------------------------
    def __enter__(self) -> "EditorSession":
        self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _log(self, text: str) -> None:
        """Progress goes to stderr, always.

        This module is used by both a CLI and an MCP server. For the MCP server,
        stdout *is* the protocol channel -- one stray log line and the client
        decides the server is broken. Library code writes results to stdout and
        diagnostics to stderr.
        """
        if self.verbose:
            print(text, file=sys.stderr, flush=True)

    def connect(self) -> EditorNode:
        """Discover the editor, start a TCP server, send open_connection, accept."""
        # 1) UDP: needed both to send open_connection and to keep receiving multicast
        last_error = None
        for bind_addr, iface, desc in build_strategies():
            try:
                sock = make_multicast_socket(bind_addr, iface, self.group, self.multicast_port)
            except OSError as exc:
                last_error = exc
                continue
            try:
                replies = collect(sock, [(self.group, self.multicast_port)], self.timeout)
            except OSError as exc:
                last_error = exc
                sock.close()
                continue
            node = None
            for reply in replies:
                parsed = reply.get("parsed") or {}
                if parsed.get("type") == "pong" and parsed.get("source"):
                    node = EditorNode(parsed["source"], parsed.get("data") or {})
                    break
            if node:
                self.udp = sock
                self.node = node
                self._log(f"  strategy: {desc}")
                break
            sock.close()
        if self.node is None or self.udp is None:
            raise RuntimeError(f"no running UE editor found ({last_error or 'no reply'})")

        self._log(f"  found editor: {self.node}")

        # 2) TCP server: let the OS pick the port so nothing else collides
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((self.command_ip, 0))
        self.server.listen(1)
        self.command_port = self.server.getsockname()[1]
        self.server.settimeout(15.0)
        self._log(f"  local TCP server: {self.command_ip}:{self.command_port}")

        # 3) ask the editor to connect back
        payload = open_connection_payload(self.source, self.node.node_id,
                                          self.command_ip, self.command_port)
        self.udp.sendto(payload, (self.group, self.multicast_port))
        self._log("  open_connection sent, waiting for the editor ...")

        try:
            self.conn, addr = self.server.accept()
        except socket.timeout as exc:
            raise RuntimeError(
                "timed out waiting for the editor to connect. Likely causes: a modal "
                "dialog is open in the editor, or open_connection never arrived "
                "(check the multicast settings)."
            ) from exc
        self.conn.settimeout(120.0)
        self._log(f"  [ok] editor connected from {addr[0]}:{addr[1]}")
        return self.node

    def close(self) -> None:
        for sock in (self.conn, self.server, self.udp):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self.conn = self.server = self.udp = None

    # -- execution -------------------------------------------------------
    def run(self, code: str, exec_mode: str = "ExecuteFile",
            timeout: float = 120.0) -> dict:
        """Send one `command`, return the `data` of its `command_result`."""
        if self.conn is None:
            raise RuntimeError("not connected yet -- call connect() first")

        payload = command_payload(self.source, self.node.node_id, code, exec_mode)
        self.conn.sendall(payload)

        deadline = time.time() + timeout
        while time.time() < deadline:
            self.conn.settimeout(max(0.1, deadline - time.time()))
            try:
                chunk = self.conn.recv(65536)
            except socket.timeout:
                break
            except OSError as exc:
                raise RuntimeError(f"failed reading the command result: {exc}") from exc
            if not chunk:
                raise RuntimeError("the editor closed the connection")
            self._rx_buffer += chunk
            messages, self._rx_buffer = extract_json_objects(self._rx_buffer)
            for message in messages:
                if message.get("type") == "command_result":
                    return message.get("data") or {}
        raise RuntimeError(f"timed out waiting for command_result ({timeout}s)")


def format_result(data: dict) -> str:
    """Turn `command_result` data into readable text."""
    lines = []
    lines.append(f"success : {data.get('success')}")
    result = data.get("result")
    if result:
        lines.append(f"result  : {result}")
    output = data.get("output") or []
    if output:
        lines.append("output  :")
        for entry in output:
            lines.append(f"  [{entry.get('type')}] {entry.get('output')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ue-remote",
        description="Talk to a running UE5 editor (Python Remote Execution)",
    )
    sub = parser.add_subparsers(dest="command")

    p_find = sub.add_parser("discover", help="discovery only: print the editor info")
    p_find.add_argument("--raw", action="store_true")

    p_exec = sub.add_parser("exec", help="run Python inside the editor")
    p_exec.add_argument("code", nargs="?", help="the Python to run")
    p_exec.add_argument("--file", help="read the code from a file")
    p_exec.add_argument("--mode", default="ExecuteFile",
                        choices=["ExecuteFile", "ExecuteStatement", "EvaluateStatement"])
    p_exec.add_argument("--timeout", type=float, default=120.0)

    for sub_parser in (p_find, p_exec):
        sub_parser.add_argument("--group", default=MULTICAST_GROUP)
        sub_parser.add_argument("--port", type=int, default=MULTICAST_PORT)

    args = parser.parse_args(argv)
    # no subcommand: fall back to discover so a bare invocation still does something
    if not args.command:
        args.command = "discover"
        args.raw = False
        args.group = MULTICAST_GROUP
        args.port = MULTICAST_PORT

    if args.command == "discover":
        replies = discover(args.group, args.port, 3.0, getattr(args, "raw", False))
        return 0 if replies else 1

    # exec
    code = args.code
    if args.file:
        with open(args.file, "r", encoding="utf-8") as handle:
            code = handle.read()
    if not code:
        print("nothing to run. Usage: ue-remote exec \"print('hi')\"")
        return 2

    try:
        with EditorSession(args.group, args.port, verbose=True) as session:
            data = session.run(code, args.mode, args.timeout)
    except RuntimeError as exc:
        # A missing editor is the common case, not an exceptional one: say so in
        # one line and exit 1 instead of dumping a traceback at the user.
        print(f"\n{exc}", file=sys.stderr)
        print("  Is the editor running, and is 'Enable Remote Execution' on in "
              "Project Settings -> Plugins -> Python?", file=sys.stderr)
        return 1

    print()
    print("=" * 70)
    print(format_result(data))
    print("=" * 70)
    return 0 if data.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
