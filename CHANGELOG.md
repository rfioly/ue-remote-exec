# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.0] — 2026-12-01

Correctness and documentation. Nine new tests, no API changes.

### Fixed

- **`sock.ioctl(SIO_UDP_CONNRESET, 0)` was dead code.** CPython's
  `socket.ioctl()` supports exactly three control codes — `SIO_RCVALL`,
  `SIO_KEEPALIVE_VALS`, `SIO_LOOPBACK_FAST_PATH` — and raises
  `ValueError: invalid ioctl command 2550136844` for anything else. The call was
  wrapped in `except (OSError, AttributeError, ValueError)`, so it raised and
  was swallowed on every invocation since 0.1.0. Replaced with a direct
  `WSAIoctl` call through `ctypes`, which does return `0`. Failure is still
  tolerated: `except ConnectionResetError: continue` in the receive loop is what
  actually keeps discovery alive, and always was.

### Changed

- **`docs/two-protocol-traps.md` → `docs/remote-execution-traps.md`**, and two
  traps became five. The new first trap is, as far as I can find, written down
  nowhere else: Epic's own client
  (`Engine/Plugins/Experimental/PythonScriptPlugin/Content/Python/remote_execution.py`,
  649 lines of pure stdlib that the plugin's `SphinxDocs` never mentions) decides
  a frame is complete when `recv(8192)` returns fewer than 8192 bytes. A
  `command_result` of exactly 8192 bytes hangs it forever; an awkward split gives
  `Unterminated string`; two queued results give `Extra data`.
- **README's "things that go wrong" section went from two to four**, and dropped
  the claim that `SIO_UDP_CONNRESET` is what keeps the receive loop alive. ICMP
  port-unreachable comes from *unicast* sends; discovery only ever sends to the
  multicast group, so that error was never going to arrive.

### Added

- `tests/test_protocol.py` grew four tests: the ioctl line must not come back,
  `_disable_udp_conn_reset()` must never raise, `extract_json_objects()` takes
  `bytes`, and a frame larger than 8192 bytes must parse identically under every
  chunking from 1 byte to 100 KB.

[0.2.0]: https://github.com/rfioly/ue-remote-exec/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/rfioly/ue-remote-exec/releases/tag/v0.1.0
