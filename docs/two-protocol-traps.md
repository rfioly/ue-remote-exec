# Two traps in Unreal's Python Remote Execution, and the source lines that explain them

Unreal ships a way to run Python inside a running editor without writing a plugin:
**Python Remote Execution**. You enable two checkboxes in Project Settings, restart,
and from then on any Python process on the machine (or the LAN) can send code to
the editor and get stdout back.

It is genuinely useful. It is also documented almost entirely by example, and the
two examples everyone copies are the two things that go wrong first. Both of them
are visible in the engine source once you know where to look. This is that
walkthrough.

I built a client for this channel — [ue-remote-exec](https://github.com/rfioly/ue-remote-exec)
for the transport, [ue5-editor-agent](https://github.com/rfioly/ue5-editor-agent)
for the layer on top — and these are the two afternoons it cost me.

---

## Trap 1: the TCP connection goes backwards

Every "hello world" for this API looks roughly like: send a UDP ping, find the
editor, then connect to it on its command port and start talking.

That last step is wrong, and wrong in a way that produces no error message. The
socket just sits there.

The editor is not a server. **The editor is the TCP client.** Here is the line, from
`Engine/Plugins/Experimental/PythonScriptPlugin/Private/PythonScriptRemoteExecution.cpp:465`:

```cpp
if (!CommandChannelSocket->Connect(*CommandEndpoint.ToInternetAddr()))
```

`Connect`, not `Listen` and not `Accept`. The editor dials out.

So the handshake is:

1. **You** open a TCP listen socket on some local port. You are the server.
2. **You** send an `open_connection` datagram over UDP multicast, whose payload is
   `{"command_ip": "...", "command_port": <your port>}`.
3. **The editor** connects out to you. Now you have an accepted socket.
4. Only now can you send `command` frames and read `command_result` frames.

If you write `socket.connect((editor_ip, editor_port))` you will wait forever,
because nothing on the editor side is listening on that port — it is the port the
editor *would* connect from, in the abstract. The `open_connection` message is not
a greeting; it is you handing the editor your address.

Two consequences worth internalising:

- **The editor must be able to reach you.** On loopback that is automatic. Across a
  LAN it means your firewall has to allow an inbound connection to a process that
  is not running as a service, which is exactly the kind of thing corporate
  endpoint protection enjoys blocking.
- **Your client must hold the accept.** If you send `open_connection` and then do
  something slow before calling `accept()`, you are racing the editor's connect
  timeout. Do them in the right order and close the listen socket as soon as you
  have the connection.

---

## Trap 2: `MulticastBindAddress` is one value used as three

This is the one that made me think the feature was broken.

The discovery socket is built like this, from
`PythonScriptRemoteExecution.cpp:294-307`:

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

Read the three uses of the same variable:

| Call | What it means |
|---|---|
| `BoundToAddress` | the local address the socket binds to |
| `JoinedToGroup` | the interface used for `IP_ADD_MEMBERSHIP` |
| `WithMulticastInterface` | the egress interface for outgoing datagrams |

Bind address, join interface, and egress interface, all from one setting. And the
default value of that setting, in `PythonScriptPluginSettings.cpp:16`, is
**`127.0.0.1`** — even though the header describes it as `0.0.0.0`:

```cpp
RemoteExecutionMulticastBindAddress = TEXT("127.0.0.1");
```

```cpp
/** The adapter address that the UDP multicast socket should bind to,
    or 0.0.0.0 to bind to all adapters */
FString RemoteExecutionMulticastBindAddress;
```

Read those two together and the trap is complete: the comment describes the
supported value, the constructor picks a different one.

And there is a third layer, two lines below the first one in the same constructor:

```cpp
RemoteExecutionMulticastTtl = 0;
```

with this comment in the header, `PythonScriptPluginSettings.h:146`:

```cpp
/** The TTL that the UDP multicast socket should use
    (0 is limited to the local host, 1 is limited to the local subnet) */
```

**TTL 0 means the datagram never leaves the machine**, regardless of bind address.
So "remote" execution is, out of the box, machine-local on two independent
settings — the bind address and the TTL. To work across a LAN you have to change
both (bind `0.0.0.0`, TTL ≥ 1) and restart.

So on a default install:

- the discovery socket joins `239.0.0.1:6766` **on the loopback NIC only**, and
- every ping it sends goes out **on loopback only**.

A client that pings from its real NIC — the obvious thing to do, since the editor
is "on the network" — reaches nobody. No error, no reply, just silence. And if by
chance you are on the same machine, it works, which is why nobody notices.

**The fix in the client:** try loopback first. That sounds backwards (why would a
network feature use loopback?), but it is the only strategy that works against a
default 5.8 install. A client that starts with the machine's real IPv4 addresses
and works down will spend its whole timeout budget failing.

**The fix in the editor:** Project Settings → Plugins → Python → Advanced →
**Multicast Bind Address** = `0.0.0.0`, then restart. That is the configuration the
engine treats as "normal networking", and it is not the default.

### Two corollaries

**The pong is broadcast to the group, not unicast back to you.** In the source,
`BroadcastPongMessage` calls `BroadcastMessage`, which at line 427 does:

```cpp
BroadcastSocket->SendTo((uint8*)InMessage, ..., *BroadcastGroupAddr);
```

The editor does not remember who pinged it and does not reply to your address.
Which means:

- You must call `IP_ADD_MEMBERSHIP` yourself or you will never see a reply.
- You must bind **port 6766**, not a random port. Multicast delivery matches on
  *group address plus port*; a socket on an ephemeral port receives nothing no
  matter which group it joined.
- Binding 6766 alongside other processes is fine and expected — with `SO_REUSEADDR`
  the kernel delivers each datagram to every member of the group.

**On Windows you must kill `SIO_UDP_CONNRESET`.** Sending UDP to a port nobody is
listening on earns an ICMP port-unreachable. Windows turns that into
`WSAECONNRESET` (10054), delivered on the *next* `recvfrom` call — which is usually
your receive loop, which now dies with a confusing connection-reset error on a UDP
socket that has no connections.

```python
SIO_UDP_CONNRESET = 0x9800000C
sock.ioctl(SIO_UDP_CONNRESET, 0)
```

Leave that out and discovery works exactly once, then never again, which reads as
a flaky network rather than a bug in your code.

---

## Bonus: why the frames have no length prefix

The command channel sends bare JSON, one object per `Send`, no delimiter and no
length header. TCP is a byte stream, so you get whatever fragmentation and
coalescing the stack felt like: two objects in one `recv`, half an object in the
next.

The usual first attempt is to split on `}{`, which breaks the moment a
`command_result` carries output containing braces — and command results carry
*arbitrary program output*, so braces are guaranteed. The fix is to count braces
while tracking whether you are inside a string literal, honouring backslash
escapes, and to hand the unconsumed tail back to the caller:

```python
messages, remainder = extract_json_objects(buffer)
# remainder is an incomplete prefix; prepend it to the next read
```

That function is about forty lines and it is the part I would not want to
re-derive. It is in [ue-remote-exec](https://github.com/rfioly/ue-remote-exec) if
you want to read it rather than write it.

---

## One more thing: `success` is not success

`command_result` has a `success` field. It means *the Python did not raise*. It does
not mean the effect you wanted happened:

```python
# returns success: True, and changes nothing
actor.set_actor_label("")          # empty label is accepted and ignored
```

```python
# returns success: True; the setter returned False but the write landed
mat_ed.set_material_instance_scalar_parameter_value(mi, "Roughness", 0.8)
```

That second one is real, measured on 5.8.2: the setter returns `False`, and reading
the value back immediately afterwards gives `0.8`. So the only trustworthy signal
is a **read-back of the thing you changed**, not the return value and not the
`success` flag. Any tool built on this channel that reports success based on
`success` is reporting the absence of an exception.

---

## Summary

| Symptom | Cause | Fix |
|---|---|---|
| Client hangs on connect | Editor is the TCP client | Listen, send `open_connection`, accept |
| Discovery finds nothing | `MulticastBindAddress` = `127.0.0.1` | Ping from loopback first |
| Discovery works locally only | `MulticastTtl` = 0 | TTL ≥ 1 for LAN |
| Pong never arrives | Reply is broadcast to the group | Bind 6766, `IP_ADD_MEMBERSHIP` |
| Works once, then errors | ICMP → `WSAECONNRESET` | `ioctl(SIO_UDP_CONNRESET, 0)` |
| Frames get mixed up | No length prefix | Brace-counting splitter with remainder |
| "Success" with no effect | `success` only means no exception | Read back what you changed |

Everything above was verified against a live UE 5.8.2 editor on Windows, and the
clients are Apache-2.0 if you would rather read code than prose.

---

*If this saved you an afternoon: [ue5-editor-agent](https://github.com/rfioly/ue5-editor-agent)
is the project this came out of — 31 tools for driving the editor from an agent,
including a screenshot tool so the model can check its own work.*
