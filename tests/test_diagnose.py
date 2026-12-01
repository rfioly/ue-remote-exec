"""Guards for docs/diagnose-discovery.py.

That script is the one thing in this repository people are meant to *run* on a
machine that is broken, so it cannot be tested against an editor. What can be
tested is that it stays honest:

- it speaks the same constants as the library, so a copy-paste edit in one place
  does not silently make the script diagnose the wrong port
- it does not contain the traps it warns about (`dest="*"`, the dead ioctl)
- stage 0 actually measures something, and its verdict agrees with a second,
  independently written measurement of the same question
- it imports nothing outside the standard library, because it has to run inside
  someone else's broken virtualenv

Written as module-level functions because that is what tests/run_all.py collects.
"""

import ast
import contextlib
import importlib.util
import io
import json
import pathlib
import socket
import struct
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
SCRIPT = ROOT / "docs" / "diagnose-discovery.py"

sys.path.insert(0, str(ROOT))
import ue_remote_exec as ure  # noqa: E402


def _load_script():
    spec = importlib.util.spec_from_file_location("diagnose_discovery", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _independent_bind_filter_verdict():
    """A second implementation of the stage 0 question, written separately.

    Binds two throwaway sockets to ephemeral ports, joins the group on loopback
    with each, and sends one datagram from loopback. Returns True when binding a
    specific address still receives group traffic (Windows), False when it does
    not (Linux), None when this machine cannot do loopback multicast at all.
    """
    def receives(bind_addr):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            rx.bind((bind_addr, 0))
            port = rx.getsockname()[1]
            rx.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                struct.pack("4s4s",
                            socket.inet_aton(ure.MULTICAST_GROUP),
                            socket.inet_aton("127.0.0.1")),
            )
            rx.settimeout(0.5)
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                              socket.inet_aton("127.0.0.1"))
                time.sleep(0.05)
                tx.sendto(b"x", (ure.MULTICAST_GROUP, port))
            finally:
                tx.close()
            try:
                rx.recvfrom(16)
                return True
            except (socket.timeout, ConnectionResetError):
                return False
        finally:
            rx.close()

    if not receives("0.0.0.0"):
        return None
    return receives("127.0.0.1")


def test_script_exists_and_is_where_the_docs_say_it_is():
    assert SCRIPT.is_file(), f"missing {SCRIPT}"


def test_it_speaks_the_same_port_and_group_as_the_library():
    mod = _load_script()
    assert mod.GROUP == ure.MULTICAST_GROUP, mod.GROUP
    assert mod.PORT == ure.MULTICAST_PORT, mod.PORT
    assert mod.MAGIC == ure.MAGIC, mod.MAGIC
    assert mod.VERSION == ure.VERSION, mod.VERSION


def test_the_ping_it_sends_is_one_the_editor_would_answer():
    mod = _load_script()
    payload = json.loads(mod.ping("abc"))
    assert payload["magic"] == "ue_py", payload
    assert payload["version"] == 1, payload
    assert payload["type"] == "ping", payload
    assert payload["source"] == "abc", payload


def test_it_does_not_open_connections_with_a_wildcard_dest():
    """`dest: "*"` matches no node -- PassesReceiveFilter compares it against the
    node id. A diagnostic that sends "*" silently tests nothing."""
    source = SCRIPT.read_text(encoding="utf-8")
    assert '"dest": "*"' not in source, "wildcard dest survived"
    assert "'dest': '*'" not in source, "wildcard dest survived"


def test_it_does_not_call_the_ioctl_that_cannot_work():
    source = SCRIPT.read_text(encoding="utf-8")
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert ".ioctl(" not in stripped, f"dead ioctl call survived: {line!r}"


def test_it_imports_only_the_standard_library():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    stdlib = set(getattr(sys, "stdlib_module_names", ()))
    if not stdlib:
        return          # python < 3.10, cannot enumerate stdlib
    extra = sorted(names - stdlib)
    assert not extra, f"third-party imports: {extra}"


def test_stage_0_returns_a_verdict_and_agrees_with_a_second_measurement():
    mod = _load_script()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        verdict = mod.stage_0_bind_filters()

    independent = _independent_bind_filter_verdict()
    if independent is None:
        assert verdict is None, (
            "script claims a verdict on a machine that cannot do loopback multicast"
        )
        return

    assert verdict is not None, "script gave up but loopback multicast works"
    assert verdict == "0.0.0.0", (
        f"stage 0 recommended {verdict!r}; 0.0.0.0 is the only address that "
        f"works on both platforms"
    )
    assert buf.getvalue().strip(), "stage 0 printed no verdict"


def test_stage_0_says_the_opposite_things_on_the_two_platforms():
    """The message has to name the platform class, otherwise the operator cannot
    tell "this is normal here" from "something is wrong"."""
    source = SCRIPT.read_text(encoding="utf-8")
    assert "Windows-like" in source, "stage 0 does not label the Windows case"
    assert "Linux-like" in source, "stage 0 does not label the Linux case"


def test_help_works_without_touching_the_network():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr[:400]
    assert "--bind" in proc.stdout, proc.stdout[:400]
    assert "--join" in proc.stdout, proc.stdout[:400]
