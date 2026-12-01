"""Tests for the pure parts of the protocol, plus a real socket round trip.

The interesting cases are the ones that actually bit during development:
  - JSON framing without a length prefix
  - braces and escaped quotes inside string values
  - partial reads must be carried over, not dropped
"""

import json
import socket
import sys

import ue_remote_exec as ure


def test_ping_payload_matches_the_engine_format():
    raw = ure.ping_payload("ABC-123")
    assert isinstance(raw, bytes)
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed == {"version": 1, "magic": "ue_py", "type": "ping", "source": "ABC-123"}


def test_open_connection_payload_carries_the_command_endpoint():
    parsed = json.loads(ure.open_connection_payload("ME", "THEM", "127.0.0.1", 57510))
    assert parsed["type"] == "open_connection"
    assert parsed["dest"] == "THEM"
    assert parsed["data"] == {"command_ip": "127.0.0.1", "command_port": 57510}


def test_command_payload_sets_unattended_by_default():
    """unattended must be True, or a modal dialog in the editor hangs the call."""
    parsed = json.loads(ure.command_payload("ME", "THEM", "print(1)"))
    assert parsed["data"]["unattended"] is True
    assert parsed["data"]["exec_mode"] == "ExecuteFile"


def test_payloads_are_compact_json():
    """Separators are stripped: the engine's frames are bare JSON, one per send."""
    raw = ure.ping_payload("X").decode("utf-8")
    assert ", " not in raw and '": ' not in raw


def test_source_ids_are_guids_and_unique():
    a, b = ure.make_source_id(), ure.make_source_id()
    assert a != b
    assert len(a) == 36 and a.count("-") == 4


def test_extract_json_objects_splits_two_concatenated_objects():
    a = json.dumps({"type": "command_result", "data": {"success": True}}).encode()
    b = json.dumps({"type": "command_result", "data": {"success": False}}).encode()
    objects, rest = ure.extract_json_objects(a + b)
    assert len(objects) == 2
    assert objects[0]["data"]["success"] is True
    assert objects[1]["data"]["success"] is False
    assert rest == b""


def test_extract_json_objects_keeps_a_partial_object_for_later():
    whole = json.dumps({"type": "command_result", "data": {"output": ["x" * 50]}}).encode()
    cut = len(whole) // 2
    objects, rest = ure.extract_json_objects(whole[:cut])
    assert objects == []
    assert rest == whole[:cut]

    objects, rest = ure.extract_json_objects(rest + whole[cut:])
    assert len(objects) == 1
    assert rest == b""


def test_extract_json_objects_ignores_braces_inside_strings():
    """This is why framing counts braces instead of splitting on a delimiter.

    A command_result whose `result` is a dict-shaped string used to swallow the
    rest of the stream.
    """
    payload = {"type": "command_result", "data": {"result": "{not really a brace"}}
    raw = json.dumps(payload).encode()
    objects, rest = ure.extract_json_objects(raw)
    assert len(objects) == 1
    assert objects[0]["data"]["result"] == "{not really a brace"
    assert rest == b""


def test_extract_json_objects_handles_escaped_quotes():
    """Escaped quotes inside a string must not flip the in_string flag early."""
    payload = {"type": "command_result", "data": {"result": 'he said \\"hi\\"'}}
    raw = json.dumps(payload).encode()
    objects, rest = ure.extract_json_objects(raw)
    assert len(objects) == 1
    assert objects[0]["data"]["result"] == 'he said \\"hi\\"'
    assert rest == b""


def test_extract_json_objects_drops_malformed_json_instead_of_raising():
    objects, _rest = ure.extract_json_objects(b'{"broken": }')
    assert objects == []


def test_build_strategies_tries_loopback_first():
    """5.8 defaults MulticastBindAddress to 127.0.0.1, so loopback must come first
    or nothing is ever discovered on a default install."""
    strategies = ure.build_strategies()
    assert strategies[0][1] == "127.0.0.1"
    assert strategies[1][1] == "127.0.0.1"
    assert all(len(s) == 3 for s in strategies)


def test_format_result_surfaces_output_entries():
    text = ure.format_result({
        "success": False,
        "result": "Traceback ...",
        "output": [{"type": "Error", "output": "boom"}, {"type": "Info", "output": "hi"}],
    })
    assert "success : False" in text
    assert "[Error] boom" in text
    assert "[Info] hi" in text


def test_multicast_socket_binds_the_group_port_and_can_be_closed():
    """The socket has to bind the multicast port itself -- delivery matches on
    group address plus port, so a random port receives nothing."""
    sock = ure.make_multicast_socket("127.0.0.1", "127.0.0.1", ure.MULTICAST_GROUP, 0)
    try:
        port = sock.getsockname()[1]
        assert port > 0
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0
    finally:
        sock.close()


def test_collect_returns_empty_when_nobody_answers():
    sock = ure.make_multicast_socket("127.0.0.1", "127.0.0.1", ure.MULTICAST_GROUP, 0)
    try:
        replies = ure.collect(sock, [("127.0.0.1", sock.getsockname()[1])], 0.15)
    finally:
        sock.close()
    assert replies == []


def test_main_without_a_subcommand_does_not_crash():
    """A bare invocation should fall back to discover and exit non-zero when
    nothing is found, rather than blowing up on a missing attribute."""
    import contextlib
    import io

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = ure.main([])
    except SystemExit as exc:            # argparse rejecting empty argv would be a bug
        raise AssertionError(f"main([]) exited via SystemExit({exc.code})") from exc
    assert code in (0, 1)
    assert "discovery" in buf.getvalue()


def test_module_entry_point_reuses_the_package_main():
    """`python -m ue_remote_exec` must call the same main, not a copy of it."""
    import importlib

    mod = importlib.import_module("ue_remote_exec.__main__")
    assert mod.main is ure.main


def test_cli_reports_a_missing_editor_without_a_traceback():
    """The common failure is "no editor running". That is one line and exit 1,
    not a stack dump -- the CLI is the first thing a new user runs.

    The test does not need a real editor: it asserts the *shape* of the failure,
    so a regression to an uncaught RuntimeError gets caught here instead of in
    someone's terminal.
    """
    import contextlib
    import io

    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        try:
            code = ure.main(["exec", "print(1)", "--port", "1"])
        except RuntimeError as exc:
            raise AssertionError(f"main raised RuntimeError instead of returning: {exc}") from exc
    text = err.getvalue()
    assert code == 1
    assert "Traceback" not in text
    assert "Is the editor running" in text


def test_the_source_never_uses_the_ioctl_that_cannot_work():
    """socket.ioctl() rejects SIO_UDP_CONNRESET, so the call must not come back.

    Regression guard: the original code was `sock.ioctl(SIO_UDP_CONNRESET, 0)`
    wrapped in `except (OSError, AttributeError, ValueError)`, which meant it
    silently did nothing for its entire life.
    """
    import pathlib
    source = pathlib.Path(ure.__file__).read_text(encoding="utf-8")
    offenders = [
        line.strip()
        for line in source.splitlines()
        if "ioctl(" in line and "SIO_UDP_CONNRESET" in line and not line.strip().startswith("#")
    ]
    assert not offenders, "socket.ioctl() cannot do this; use WSAIoctl: %r" % offenders


def test_disable_udp_conn_reset_tolerates_any_socket():
    """It must never raise, even if the platform branch does nothing."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ure._disable_udp_conn_reset(sock)
    finally:
        sock.close()


def test_extract_json_objects_takes_bytes_not_str():
    """Calling it with str raises AttributeError inside; document the contract."""
    payload = b'{"a":1}'
    objects, leftover = ure.extract_json_objects(payload)
    assert objects == [{"a": 1}] and leftover == b""
    try:
        ure.extract_json_objects('{"a":1}')
    except AttributeError:
        pass
    else:
        raise AssertionError("expected AttributeError for str input")


def test_extract_json_objects_survives_any_chunking_of_a_8192_byte_message():
    """Epic's client stops on `len(part) < 8192`; ours must not care about size.

    The reference implementation in remote_execution.py reads with recv(8192)
    and treats "fewer bytes than the buffer size" as end-of-message. A result
    that is exactly 8192 bytes therefore never terminates. Feed the same frame
    in every awkward chunking and confirm we always get exactly one object.
    """
    frame = json.dumps(
        {"type": "command_result", "data": "x" * 8192}
    ).encode("utf-8")
    assert len(frame) > 8192, "the point of this test is a frame larger than the buffer"

    for chunk in (1, 7, 4096, 8192, 8191, 100000):
        pending = b""
        found = []
        for i in range(0, len(frame), chunk):
            objects, pending = ure.extract_json_objects(pending + frame[i:i + chunk])
            found.extend(objects)
        assert len(found) == 1, "chunk=%d produced %d objects" % (chunk, len(found))
        assert pending == b"", "chunk=%d left %d bytes behind" % (chunk, len(pending))
        assert found[0]["data"] == "x" * 8192
