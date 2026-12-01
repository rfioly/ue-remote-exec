# The 8192-byte bug in Unreal's own Python Remote Execution client

Unreal's **Python Remote Execution** channel lets any Python process drive a running
editor: enable two checkboxes, restart, send code over a socket, get stdout back. No
plugin, no C++ build.

It works. It is also the kind of API where you spend two afternoons on bugs that are
visible in the engine source and documented nowhere.

This post is about five of them. One of them — the first one — is a bug in **Epic's own
reference client**, it is reproducible in twenty lines, and as far as I can tell nobody
has written it down. I searched GitHub issues, Stack Overflow, dev.to and the Unreal
forums. If you know of a writeup, tell me and I will link it.

Everything below was measured on **UE 5.8.2 on Windows 10** against a live editor, and
re-measured on **Kali (kernel 7.1.5, Python 3.14)** against a stub editor when the point
was a platform difference. Paths are relative to your engine root. There is exactly one
section that I could not measure for lack of a Mac; it says so inside.

---

## First: Epic ships a working client, and the docs never mention it

Before any of the bugs, this is the thing that would have saved me the most time.

```
Engine/Plugins/Experimental/PythonScriptPlugin/Content/Python/remote_execution.py
```

649 lines. Pure standard library — `json`, `socket`, `threading`, `uuid`, `time`,
`logging`. No `import unreal`, no third-party dependency, importable by any Python
process on your machine. It has `RemoteExecutionConfig`, `RemoteExecution.start()`,
`open_command_connection()`, `run_command(command, unattended=True, exec_mode=...)`,
and a `remote_nodes` property listing every editor it can hear.

Search for it in the docs and you get nothing:

- The plugin's own `SphinxDocs/source/` contains four `.rst` files. `grep -i "remote"`
  across all of them returns zero hits.
- The page that documents *every other* way to run Python in the editor — console, `py`
  command, File menu, command line, `init_unreal.py`, startup scripts, Blueprints —
  has no section on remote execution at all.

So the only complete description of this protocol ships inside the engine, in a folder
nobody browses, and is referenced by nothing.

**If you are writing a client, read that file first.** It answers most of what follows
by construction, and it is the only place the retry counts and timeouts are written
down.

It also has a bug. That is the rest of this post.

---

## Trap 1: the reference client hangs on a message of exactly 8192 bytes

The command channel sends bare JSON, one object per `sendall`, **no delimiter and no
length header**. TCP is a byte stream, so you get whatever fragmentation and coalescing
the stack felt like that day. That much is well known — and it is why everyone writes
a brace-counting splitter.

What is not well known is how Epic's own client decides a message is complete:

```python
# remote_execution.py:451
def _receive_message(self, expected_type):
    data = b''
    while True:
        part = self._command_channel_socket.recv(DEFAULT_RECEIVE_BUFFER_SIZE)
        data += part
        if len(part) < DEFAULT_RECEIVE_BUFFER_SIZE:
            break
    ...
```

with

```python
# remote_execution.py:28
DEFAULT_RECEIVE_BUFFER_SIZE = 8192
```

The loop stops when a read returns **fewer than 8192 bytes**. That is not a framing
rule. It is a guess that happens to be right most of the time, and it fails in three
distinct ways, all measured by feeding a correctly-sized `command_result` through the
function:

**A. The message is exactly 8192 bytes and arrives in one read.**
`len(part) == 8192`, so the loop does not break, and the next `recv` blocks. There is
nothing left to read. **The client hangs until the socket times out.** No exception, no
log line — it just stops.

**B. The message is larger than 8192 and the stack split it at a bad place.**
If the first read returns 4096 — a perfectly ordinary thing for a loopback socket under
load — then `len(part) < 8192` is true immediately, the loop breaks after one read, and
`from_json_bytes` receives half a message:

```
Failed to deserialize JSON "...": Unterminated string starting at: line 1 column 135 (char 134)
```

**C. Two messages are queued back to back.**
Send two commands in a row and the second result can arrive in the same read:

```
Failed to deserialize JSON "...": Extra data: line 1 column 8193 (char 8192)
```

Glue any two messages together and you get the same thing:

```
Failed to deserialize JSON "...": Extra data: line 1 column 241 (char 240)
```

### Why you should care even if you wrote your own client

Because this is the shape most people copy. The correct rule is **structural, not
size-based**: parse incrementally and stop when you have a complete JSON value, keeping
the leftover bytes for the next read. Counting braces works, provided you track whether
you are inside a string literal and honour backslash escapes — command results carry
*arbitrary program output*, so braces inside strings are guaranteed:

```python
messages, remainder = extract_json_objects(buffer)
# remainder is an incomplete prefix; prepend it to the next read
```

That function is about forty lines, and it handles the 8192 boundary, the mid-message
split and the back-to-back case without special-casing any of them, because it never
looks at sizes. It is in [ue-remote-exec](https://github.com/rfioly/ue-remote-exec) if
you would rather read it than write it.

---

## Trap 2: the TCP connection goes backwards

Every "hello world" for this API says: send a UDP ping, find the editor, then connect to
it on its command port. The last step is wrong, and wrong in a way that produces no
error message — the socket just sits there.

The editor is not a server. **The editor is the TCP client.** From
`PythonScriptRemoteExecution.cpp:465`:

```cpp
if (!CommandChannelSocket->Connect(*CommandEndpoint.ToInternetAddr()))
```

`Connect`, not `Listen` and not `Accept`. The editor dials out. So:

1. **You** open a TCP listen socket on some local port.
2. **You** send an `open_connection` datagram over UDP multicast whose payload is
   `{"command_ip": "...", "command_port": <your port>}`.
3. **The editor** connects out to you. Now you have an accepted socket.
4. Only now can you send `command` frames and read `command_result` frames.

`open_connection` is not a greeting. It is you handing the editor your address.

### How long "forever" actually is: thirty seconds

The reference client writes down the number, and it is worth copying:

```python
# remote_execution.py:486
def _try_accept(self, broadcast_connection):
    '''
    Wait to accept a connection on the TCP based command connection. This makes 6
    attempts to receive a connection, waiting for 5 seconds between each attempt
    (30 seconds total).
    '''
    for _n in range(6):
        broadcast_connection.broadcast_open_connection(self._remote_node_id)
        try:
            self._command_channel_socket = self._command_listen_socket.accept()[0]
            ...
        except _socket.timeout:
            continue
    raise RuntimeError('Remote party failed to attempt the command socket connection!')
```

Six attempts, five seconds each, **thirty seconds** — and it re-sends `open_connection`
before *every* attempt, not once. If your client sends one `open_connection` and then
waits on a single `accept()`, and the editor is slow to spin up its TCP thread, you lose.
Re-send on every accept timeout.

Two consequences worth internalising:

- **The editor must be able to reach you.** On loopback that is automatic. Across a LAN
  it means your firewall has to allow an inbound connection to a process that is not
  running as a service — exactly the kind of thing corporate endpoint protection enjoys
  blocking.
- **Your client must hold the accept.** Do not send `open_connection` and then do
  something slow before calling `accept()`; you are racing a five-second window.

---

## Trap 3: `MulticastBindAddress` is one value used as three

This part has been written about before — `sam-david/unreal-mcp` PR #2 is the best
treatment I have found, including a measurement table for which addresses work. I am
including it because it takes two more switches to make the picture complete, and one of
them nobody mentions.

The discovery socket is built like this, from `PythonScriptRemoteExecution.cpp:294-307`:

```cpp
BroadcastSocket = FUdpSocketBuilder(TEXT("PythonRemoteExecutionBroadcastSocket"))
    .AsReusable()
    .BoundToAddress(MulticastBindAddress)                                  // 297
    .BoundToPort(MulticastGroupEndpoint.Port)                              // 298
    .JoinedToGroup(MulticastGroupEndpoint.Address, MulticastBindAddress)   // 300
    .WithMulticastLoopback()
    .WithSendBufferSize(...)
    .WithReceiveBufferSize(...)
    .WithMulticastTtl(PythonScriptPluginSettings->RemoteExecutionMulticastTtl)
    .WithMulticastInterface(MulticastBindAddress);                         // 307
```

Three uses of one variable:

| Call | What it actually means |
|---|---|
| `BoundToAddress` | the local address the socket binds to |
| `JoinedToGroup` | the interface used for `IP_ADD_MEMBERSHIP` |
| `WithMulticastInterface` | the egress interface for outgoing datagrams |

Bind address, join interface and egress interface, all from one setting. Its default,
`PythonScriptPluginSettings.cpp:16`, is **`127.0.0.1`** — while the header describes it
as `0.0.0.0`:

```cpp
RemoteExecutionMulticastBindAddress = TEXT("127.0.0.1");
```

```cpp
/** The adapter address that the UDP multicast socket should bind to,
    or 0.0.0.0 to bind to all adapters */
FString RemoteExecutionMulticastBindAddress;
```

The comment describes the supported value; the constructor picks a different one.

### The second switch nobody mentions

Two lines below, in the same constructor:

```cpp
RemoteExecutionMulticastTtl = 0;
```

with this comment in the header, `PythonScriptPluginSettings.h:146`:

```cpp
/** The TTL that the UDP multicast socket should use
    (0 is limited to the local host, 1 is limited to the local subnet) */
```

**TTL 0 means the datagram never leaves the machine**, regardless of bind address. So
"remote" execution is machine-local on **two independent settings**, and changing the
bind address alone does not make it work across a LAN. You need both, and a restart.

On a default install:

- the discovery socket joins `239.0.0.1:6766` **on the loopback NIC only**, and
- every ping it sends goes out **on loopback only**.

A client that pings from its real NIC — the obvious thing to do, since the editor is "on
the network" — reaches nobody. No error, no reply, just silence. And if you happen to be
on the same machine, it works, which is why nobody notices until they try to drive a
build server from a laptop.

**Client fix:** try loopback first. That sounds backwards, but it is the only strategy
that works against a default install; a client that starts with the machine's real IPv4
addresses and works down will spend its whole timeout budget failing.

**Editor fix:** Project Settings → Plugins → Python → Advanced → **Multicast Bind
Address** = `0.0.0.0`, **Multicast TTL** = `1`, restart.

### The comment in the engine's own copy says the wrong thing

This one is worth a paragraph because it is the reason so many people try the wrong
value first. Here is the constant as it ships in the engine you just installed
(`Content/Python/remote_execution.py:26`):

```python
DEFAULT_MULTICAST_BIND_ADDRESS = '127.0.0.1'   # ... or 0.0.0.0 to bind to all adapters
```

And here is the same line in the copy vendored inside
[EpicGames/BlenderTools](https://github.com/EpicGames/BlenderTools/blob/main/send2ue/dependencies/remote_execution.py#L27),
which is Epic's own repository:

```python
DEFAULT_MULTICAST_BIND_ADDRESS = '127.0.0.1'   # ... or 127.0.0.1 to bind to all adapters
```

`0.0.0.0` became `127.0.0.1`. The sentence now says "set it to the value it already
has". Four repositories on GitHub carry that corrupted line verbatim — they vendored
from BlenderTools, not from the engine. So a user who reads the copy they can actually
find is told that the one setting that fixes their problem is a no-op.

The behaviour is unchanged (`'127.0.0.1'` is the default either way, and the code below
it has the same three uses), but the comment is the only documentation this setting has
ever had. That is how a one-word typo turns into a decade of "have you tried 0.0.0.0?"
threads where half the answers are "I tried, it didn't work".

### The pong is broadcast to the group, not unicast back to you

`BroadcastPongMessage` calls `BroadcastMessage`, which at line 427 does:

```cpp
BroadcastSocket->SendTo((uint8*)InMessage, ..., *BroadcastGroupAddr);
```

The editor does not remember who pinged it. Therefore:

- You must call `IP_ADD_MEMBERSHIP` yourself or you will never see a reply.
- You must bind **port 6766**, not an ephemeral port. Multicast delivery matches on
  *group address plus port*.
- Binding 6766 alongside other processes is fine — with `SO_REUSEADDR` the kernel
  delivers each datagram to every member of the group.

### The same bind address filters group traffic on Linux and does not on Windows

This one is not in any of the threads I read, including the ones that quote measurement
tables, and it explains the shape of the complaints: the same settings behave differently
on different operating systems.

A receiver binds a local address, then joins the group on loopback, then someone sends one
datagram to `239.0.0.1`. Five repeats per cell, both machines on real hardware, `send`
always from loopback so only the bind address varies:

| Receiver bind | Windows 10 | Linux (Kali, kernel 7.1.5) |
|---|---|---|
| `0.0.0.0` | 5/5 | 5/5 |
| `127.0.0.1` | **5/5** | **0/5** |
| the machine's own NIC address | 0/5 | 0/5 |

Windows ignores the bind address and delivers to the group member anyway. Linux does not:
the socket is bound to `127.0.0.1`, the datagram's destination is `239.0.0.1`, and the
kernel drops it. `IP_PKTINFO` shows exactly that:

```
destination address of the datagram = 239.0.0.1
local address (spec_dst)            = 127.0.0.1
```

`socket.SO_REUSEADDR` versus `SO_REUSEPORT` makes no difference to any of this — I ran the
matrix both ways and got the same numbers, and so does `ip maddr show lo`, which lists
`239.0.0.1` as joined either way. Membership is not the problem. The bind is.

**Why this matters for the setting described above.** `RemoteExecutionMulticastBindAddress`
defaults to `127.0.0.1`, and feeds `BoundToAddress` as well as `JoinedToGroup` and
`WithMulticastInterface`. On Windows that combination works — which is why the default has
survived. On Linux the identical configuration binds the discovery socket to `127.0.0.1`
and then never receives a single group datagram, while every other stage of the setup
looks correct: the membership is joined, `ss -ulpn` shows the socket listening, and
nothing logs an error.

I am not claiming that every "works on Windows, not on Linux" report in the BlenderTools
thread has this cause — several of them are people whose editor never started its socket
at all. I am claiming that this is a mechanism that produces exactly that symptom, from
exactly those defaults, and that it is invisible unless you vary the bind address and
nothing else.

**Fix:** set Multicast Bind Address to `0.0.0.0` on Linux. See the appendix for a script
that tells you which trap you are actually at.

### On macOS the same symptom has a second, unrelated cause

The BlenderTools threads end with two different people reporting success, and they had
fixed two different things. One changed the bind address
([`poly-hammer/BlenderTools#19`](https://github.com/poly-hammer/BlenderTools/issues/19),
`jack-yao91`: *"The addon wasn't working until I changed the multicast bind address to
`0.0.0.0` in both the unreal project and the `remote_execution.py`"*). The other had a
**file** permission denial, not a network one — macOS was blocking UnrealEditor from
reading the plugin directory the addon had been symlinked into:

```
System Policy: UnrealEditor(2036) deny(1) file-read-data
  /Users/.../BlenderTools/send2ue/dependencies
```

Copying that directory into the engine's `Content/Python/` fixed it. Neither was wrong,
and neither fix carries over to the other's machine.

There is a third possibility in the same area that neither thread mentions, and it is
documented by Apple rather than by Epic
([TN3179](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy)):
**macOS 15 and later gate local network traffic behind a user permission**, the way iOS
has since 14. From the operation table in that note:

| Operation | Requires local network permission |
|---|---|
| Sending a UDP multicast | **yes** |
| Receiving an incoming UDP multicast | **yes** |
| Listening for and accepting incoming TCP connections | no |
| Making an outgoing TCP connection | yes |

Both halves of this protocol are gated. Four consequences, all of them from that note:

1. **The first datagram is denied, not queued.** *"If the system presents a local network
   alert in response to one of your local network operations, it may deny the operation
   immediately, before the user has responded to the alert."* A discovery loop that sends
   one ping and gives up loses that ping even after the user clicks Allow.

2. **The exemption depends on how the process was started, not on what it is.** *"Command
   line tools run from Terminal or over SSH, including any child processes they spawn"*
   are exempt. Blender launched from Finder is not. This is exactly the shape of the
   reports in that thread: `netstat` shows the editor listening on `127.0.0.1:6766`, the
   address is right, and the client still receives nothing.

3. **A short-lived process may never see a prompt.** The note lists a known issue
   (FB16131937) where *"macOS fails to display the local network alert when a process with
   a very short lifespan performs a local network operation"*. A diagnostic that runs for
   two seconds, prints "no editor found", and exits can be reporting a denial it was never
   asked about — no dialog, no log line.

4. **There is no per-app reset you can rely on.** The note says the ability to remove
   individual entries from the Local Network list arrived later than the permission itself;
   on the versions where it is missing, you change user accounts or restore a snapshot to
   test a decision again.

The script in the appendix is a command-line tool, so on macOS it is exempt where your app
is not. **Stage 6 answering while your own tool does not is the signature of this problem,
not of a broken network.** The fix is System Settings → Privacy & Security → Local
Network.

I have no Mac, so this section is sourced rather than measured — the only one in this post
where that is true. What I can contribute is the discriminating observation, which is what
stage 6 gives you.

---

## Trap 4: `ioctl(SIO_UDP_CONNRESET, 0)` is dead code, and the problem it "fixes" mostly does not exist

Nearly every Python client for this protocol, mine included, contains this:

```python
SIO_UDP_CONNRESET = 0x9800000C
sock.ioctl(SIO_UDP_CONNRESET, 0)   # "stops Windows from raising ConnectionResetError"
```

**It does not work.** CPython's `socket.ioctl()` accepts exactly three control codes —
`SIO_RCVALL`, `SIO_KEEPALIVE_VALS`, `SIO_LOOPBACK_FAST_PATH` — and there is no
`socket.SIO_UDP_CONNRESET` constant to reach for. Pass `0x9800000C` and you get:

```
ValueError: invalid ioctl command 2550136844
```

If your `except` clause is `except OSError`, as most are, that `ValueError` propagates
and kills the process. If your `except` is wide enough to swallow `ValueError` too — as
mine was — the line becomes a no-op that has never done anything, sitting under a
comment that is a lie you inherited from someone else.

Worse: **for this protocol the concern is largely imaginary.** `WSAECONNRESET` is
delivered in response to an ICMP port-unreachable, and ICMP port-unreachable is
generated by a **unicast** datagram to a closed port. Discovery sends to the multicast
group. Measured on Windows 10:

| What you send | What comes back |
|---|---|
| Multicast to `239.0.0.1:6766`, nobody listening | your own packet (multicast loopback), **no ICMP** |
| Multicast, `IP_MULTICAST_LOOP=0`, nobody listening | clean timeout, **no ICMP** |
| Unicast to `127.0.0.1:6766`, nobody listening | `ConnectionResetError: [WinError 10054]` |
| Unicast to `127.0.0.1:59999`, nobody listening | `ConnectionResetError: [WinError 10054]` |

So a discovery loop that only ever sends to the group will never see this error. What
actually keeps such a loop alive is the one-line handler on the receive side:

```python
try:
    data, addr = sock.recvfrom(65535)
except ConnectionResetError:   # Windows: ICMP port-unreachable surfacing on recv
    continue
except OSError:
    continue
```

If you genuinely need the ioctl — you have a unicast path, or you mix discovery with a
direct probe — you have to go through `WSAIoctl`, because CPython will not do it for you:

```python
import ctypes
from ctypes import wintypes

SIO_UDP_CONNRESET = 0x9800000C
_ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
_ws2.WSAIoctl.argtypes = [
    ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p, ctypes.c_void_p,
]
_ws2.WSAIoctl.restype = ctypes.c_int

def disable_udp_conn_reset(sock):
    enable = wintypes.BOOL(False)
    returned = wintypes.DWORD(0)
    rc = _ws2.WSAIoctl(
        ctypes.c_void_p(sock.fileno()), SIO_UDP_CONNRESET,
        ctypes.byref(enable), ctypes.sizeof(enable),
        None, 0, ctypes.byref(returned), None, None,
    )
    if rc != 0:
        raise ctypes.WinError(ctypes.get_last_error())
```

Measured: `WSAIoctl` returns `0`, `GetLastError` is `0`, and the subsequent
`ConnectionResetError` disappears.

---

## Trap 5: `success` is not success

`command_result` has a `success` field. It means *the Python did not raise*. It does not
mean the effect you wanted happened:

```python
# returns success: True, and changes nothing

actor.set_actor_label("")          # empty label is accepted and ignored
```

```python
# returns success: True; the setter returned False but the write landed

mat_ed.set_material_instance_scalar_parameter_value(mi, "Roughness", 0.8)
```

The second one is real, measured on 5.8.2: the setter returns `False`, and reading the
value back immediately afterwards gives `0.8`. The return value is not a reliability
signal either.

There is a third variant, worse than both because it looks like it worked: **writing a
parameter name that does not exist silently succeeds.** On a material instance whose
only scalar parameter is `Roughness`:

```python
mat_ed.set_material_instance_scalar_parameter_value(mi, "Roughness_", 1.0)  # returns False
mat_ed.get_material_instance_scalar_parameter_value(mi, "Roughness_")      # returns 1.0
```

`1.0` is the default, not an error. A typo round-trips as a successful write of a value
you never set. Enumerate the parameter names first
(`get_scalar_parameter_names` on the parent material) and reject unknown names *before*
writing.

The only trustworthy signal in this protocol is a **read-back of the thing you changed**,
compared against what you asked for. Not the return value, not `success`. Any tool built
on this channel that reports success from `success` is reporting the absence of an
exception.

---

## Appendix: a script that tells you which of the five you hit

Reading five traps and guessing which one you hit is a bad use of an afternoon. The
symptoms overlap: "no editor found" has at least four causes above, and the error message
is the same for all of them.

[`docs/diagnose-discovery.py`](https://github.com/rfioly/ue-remote-exec/blob/main/docs/diagnose-discovery.py)
bisects it. Standard library only, no install, one file — it has to run inside whatever
broken environment you are already in, so it cannot depend on anything:

```bash
curl -sO https://raw.githubusercontent.com/rfioly/ue-remote-exec/main/docs/diagnose-discovery.py
python diagnose-discovery.py
```

It runs eight stages in order and stops being informative at the first failure, which is
the answer:

| Stage | What it proves |
|---|---|
| 0 | Whether this platform filters group delivery by bind address (the Linux/Windows split above) |
| 1 | UDP 6766 can be bound at all, and with which reuse flag |
| 2 | `IP_ADD_MEMBERSHIP` succeeds on the interface you named |
| 3 | `IP_MULTICAST_TTL` is readable and non-zero |
| 4 | `IP_MULTICAST_LOOP` is on |
| 5 | `IP_MULTICAST_IF` is accepted **and** reports the address you set (it lies — see below) |
| 6 | A ping actually leaves the socket and comes back; if an editor is running, it prints its `node_id` and `project_root` |
| 7 | An `open_connection` gets a TCP dial-back, proving the direction of Trap 2 on your machine |

Exit code `2` means your own socket is broken and the editor was never involved. `1` means
the network is fine and the editor did not answer. `0` means the protocol works on this
machine and the bug is in your tool.

Two things it does that are worth copying into whatever you build:

**It checks that `IP_MULTICAST_IF` was *usable*, not just *accepted*.** On Windows,
`setsockopt` returns success and `getsockopt` echoes the address back for interfaces that
cannot carry the datagram. Measured on one machine, same socket, only the outbound
interface changing:

| Outbound interface | `setsockopt` | Read back | Loopback copies received |
|---|---|---|---|
| `127.0.0.1` | ok | `127.0.0.1` | **0** |
| `0.0.0.0` | ok | `0.0.0.0` | 1 |
| real NIC `192.168.1.36` | ok | `192.168.1.36` | 1 |
| Hyper-V `192.168.17.1` | ok | `192.168.17.1` | **0** |
| nonexistent `192.0.2.99` | `WSAEADDRNOTAVAIL` | — | — |

A successful `setsockopt` and a matching `getsockopt` prove nothing. Stage 6 is the only
stage in this protocol that does, which is why the script sends before it declares
victory.

**Stage 7 sends `dest: ""`, not `dest: "*"`.** `FPythonScriptRemoteExecution::PassesReceiveFilter`
(`PythonScriptRemoteExecution.cpp:122-125`) is `!Source.Equals(InNodeId) && (Dest.IsEmpty() || Dest.Equals(InNodeId))` — an
empty `dest` means "everyone", and a literal `"*"` means "a node whose id is literally
asterisk", which matches nothing. A wildcard there produces a diagnostic that silently
tests nothing, which is worse than no diagnostic. GitHub code search finds `"dest":"*"` in
31 repositories, and the engine's own client never sends it.

I ran it on both platforms before writing this: eight of eight stages pass on Windows 10
against a live UE 5.8.2 editor, and on Kali with a stub editor that speaks the same
protocol. It is the only claim in this article I could test end to end on a real engine.

---

## Summary

| Symptom | Cause | Fix |
|---|---|---|
| Client hangs on a large result | Reference client breaks on `len(part) < 8192` | Parse by structure, not by size |
| `Unterminated string` / `Extra data` in logs | Same, when the message splits badly | Keep the remainder, prepend on next read |
| Client hangs on connect | Editor is the TCP client | Listen, send `open_connection`, accept |
| Accept times out after 30s | Editor retries 6 × 5s | Re-send `open_connection` on each timeout |
| Discovery finds nothing | `MulticastBindAddress` = `127.0.0.1` | Ping from loopback first |
| Discovery finds nothing on Linux only | Receiver bound a specific address | Bind `0.0.0.0`; group traffic is filtered by bind address |
| Discovery finds nothing on macOS only, and the same settings work when launched from Terminal | macOS 15 local network permission (multicast send **and** receive are gated) | System Settings → Privacy & Security → Local Network |
| Discovery works locally only | `RemoteExecutionMulticastTtl` = 0 | Bind `0.0.0.0` **and** TTL ≥ 1, restart |
| Pong never arrives | Reply is broadcast to the group | Bind 6766, `IP_ADD_MEMBERSHIP` |
| `ConnectionResetError` on a UDP socket | ICMP from a **unicast** send | `except ConnectionResetError: continue` on recv |
| `ioctl(SIO_UDP_CONNRESET, 0)` raises `ValueError` | CPython supports three ioctls only | `WSAIoctl` via ctypes, or do not send unicast |
| "Success" with no effect | `success` only means no exception | Read back what you changed |
| Write to a typo'd parameter silently "works" | Unknown names return the default | Enumerate names first |

### What is actually new here

Being straight with you about the state of the art:

- **Trap 2** (TCP direction) has been described in several places.
- **Trap 3** (bind address) is best covered by
  [sam-david/unreal-mcp PR #2](https://github.com/sam-david/unreal-mcp/pull/2), which
  also has a cleaner measurement table. Three parts I have not seen elsewhere: the TTL as
  an independent second switch (`RemoteExecutionMulticastTtl = 0`, so "remote" execution
  is host-local until you change it too), the corrupted comment in the BlenderTools copy
  (where at least four other repositories vendored it from), and the platform split two
  sections up — the same bind address filters group delivery on Linux and does not on
  Windows, measured five times per cell on both.
- **The macOS section** is the one place where the BlenderTools threads already have both
  answers, in the same thread, from two different people, neither of whom knew about the
  other's. What is missing there is not a fix but a way to tell the two apart, and the
  Apple note that explains a third possibility nobody in those threads raised: multicast
  send *and* receive both require local network permission from macOS 15 on, so "the
  editor is listening and I still get nothing" has a documented cause that has nothing to
  do with multicast settings at all. I have no Mac; that part is sourced, not measured,
  and I say so in the section.
- **Trap 1** (the 8192 framing bug in Epic's own client) I could not find written down
  anywhere. GitHub code search for the constant in a remote-execution context returns
  nothing relevant, and no issue in any of the Unreal MCP repositories mentions 8192.
- **Trap 4** (`ioctl` dead code): the constant appears in a few hundred repositories, the
  majority written as this non-functional call. One comment in one repo
  (`NathanNeurotic/PS2-Servers`) gets it exactly right; nobody has written it up in the
  Unreal context.
- **Trap 5** is folklore among people who have been bitten, but rarely written down.

---

*This came out of [ue5-editor-agent](https://github.com/rfioly/ue5-editor-agent) — 31
tools for driving the editor from an agent, including a screenshot tool so the model can
check its own work. The transport is [ue-remote-exec](https://github.com/rfioly/ue-remote-exec),
Apache-2.0, zero dependencies.*
