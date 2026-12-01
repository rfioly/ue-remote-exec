# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.3.1] — 2026-12-01

Documentation only. No code changes.

### Documented

- **The macOS half of "no editor found" is not a multicast setting.** From
  macOS 15 on, Apple gates local network traffic behind a user permission, and
  the operation table in
  [TN3179](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy)
  lists *sending a UDP multicast* and *receiving an incoming UDP multicast* as
  both requiring it, while *listening for and accepting incoming TCP
  connections* does not. Both halves of this protocol are gated, independently.
  Terminal and SSH children are exempt from the permission and Finder-launched
  apps are not, the first datagram is denied rather than queued, and a
  very short-lived process may never be shown the prompt at all (FB16131937).
  That makes stage 6 of `diagnose-discovery.py` the discriminator: if the script
  run from a terminal sees the editor and your app does not, the app has the
  permission problem, not the network.
- This is the only claim in the article I could not measure — no Mac — and the
  section and README both say so explicitly. Everything else in it was measured
  on Windows 10 against a live 5.8.2 editor and on Kali 7.1.5 against a stub.
- The article now also separates the two fixes recorded in the BlenderTools
  threads, which are answers to two different problems: the multicast bind
  address (discovery) and a macOS TCC `file-read-data` denial on a symlinked
  plugin directory (not network at all). Neither fix transfers to the other
  machine, which is why that thread has been open since 2023.

## [0.3.0] — 2026-12-01

A diagnostic script, a sixth trap, and the measurement that explains the
longest-running bug report in this ecosystem.

### Added

- **`docs/diagnose-discovery.py`** — eight stages, standard library only, one
  file, no install, because it has to run inside a broken environment. Stages 0
  through 7 bisect discovery from "can this platform deliver a loopback group
  datagram at all" to "did the editor dial back over TCP". Exit code 2 means the
  local socket is broken, 1 means the network is fine and the editor did not
  answer, 0 means the protocol works and the bug is in your tool. Verified end to
  end on Windows 10 against a live UE 5.8.2 editor, and on Kali 7.1.5 against a
  stub editor, on the same day.
- `tests/test_diagnose.py` — nine tests that keep the script honest: it must
  speak the library's constants, must not send `dest: "*"`, must not call the
  dead ioctl, must import only the standard library, and its stage 0 verdict is
  cross-checked against a second, independently written measurement.
- `docs/diagnose-discovery.py` ships in the sdist and on GitHub, not in the
  wheel, because it is not a module.

### Fixed

- **`dest: "*"` matches no node.** `PassesReceiveFilter`
  (`PythonScriptRemoteExecution.cpp:122-125`) is
  `!Source.Equals(InNodeId) && (Dest.IsEmpty() || Dest.Equals(InNodeId))` — an
  empty `dest` means "everyone", a literal asterisk means "a node whose id is an
  asterisk". The first version of the diagnostic sent `"*"` and silently tested
  nothing. GitHub code search finds it in 31 repositories; the engine's own
  client never sends it.

### Documented

- **The sixth trap: the same bind address filters group delivery on Linux and
  does not on Windows.** Five repetitions per cell, same code, same group, only
  the receiving `bind()` address changing:

  | Receiver bound to | Windows 10 | Kali / Linux 7.1.5 |
  |---|---|---|
  | `0.0.0.0` | 5/5 | 5/5 |
  | `127.0.0.1` | 5/5 | **0/5** |
  | the machine's own NIC address | 0/5 | 0/5 |

  `IP_PKTINFO` shows the datagram's destination is `239.0.0.1` and its local
  address is `127.0.0.1`; Linux resolves that contradiction by dropping the
  packet, with no error, while `ss -ulpn` still shows the socket listening.
  `SO_REUSEADDR` versus `SO_REUSEPORT` changes nothing, and `ip maddr show lo`
  lists the membership either way. This is a mechanism, not a claim about every
  report in `EpicGames/BlenderTools#695` — but it produces exactly those
  symptoms, and it explains why the engine's `127.0.0.1` default survived: it
  works on the platform most people test on.
- README's "things that go wrong" went from four to five, and gained a "when
  discovery finds nothing" section with the script's real output.
- The long article gained an appendix documenting the script, the
  `IP_MULTICAST_IF`-is-accepted-but-unusable table, and why stage 7 must send an
  empty `dest`.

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

[0.3.1]: https://github.com/rfioly/ue-remote-exec/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/rfioly/ue-remote-exec/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/rfioly/ue-remote-exec/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/rfioly/ue-remote-exec/releases/tag/v0.1.0
