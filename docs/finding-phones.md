# Finding wireless phones

```text
adapt find
adapt find --timeout 8
adapt find --serial SERIAL
adapt find --connect
adapt find --connect --serial SERIAL
adapt find --json
```

When Wireless debugging is turned on, an Android 11 or newer phone advertises its
current TLS connection port over multicast DNS (`_adb-tls-connect._tcp.local`).
On a computer with several network adapters (such as a VPN, WSL, Hyper-V, or
container bridge), `adb mdns services` and `adb devices` can miss those
advertisements because ADB listens on the wrong interface.

`adapt find` starts with the phones ADB already knows, then sends standard mDNS `PTR` queries on every non-loopback local IPv4
adapter at once, collects the replies, and shows each discovered phone with its
hardware serial, current address, port, and whether `adb devices` already lists
it in the `device` state.

## Discovery and duplicate advertisements

By default, `adapt find` listens for up to 5 seconds and re-sends its query once
per second (`--timeout` accepts 1 to 15 seconds). Once at least one matching
phone has answered and no new advertisement arrives for 2 seconds, discovery
finishes early.

When a phone's Wi-Fi connection or Wireless debugging port restarts before its
previous mDNS record expires, the network can hold two advertisements for the
same phone at the same time, such as `adb-SERIAL-AbC123._adb-tls-connect._tcp`
and `adb-SERIAL-AbC123 (2)._adb-tls-connect._tcp`. ADAPT extracts the hardware
serial `SERIAL` from both names, groups them as one phone, and orders the
newest-looking `(2)` entry first.

When a DNS reply carries an `A` record for the `SRV` target hostname, `adapt find`
uses that IPv4 address instead of the UDP packet's sender address, so replies
forwarded by a local NAT or mDNS relay still point to the phone. If no `A`
record is present, it uses the UDP sender address.

Only private (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), link-local
(`169.254.0.0/16`), and CGNAT (`100.64.0.0/10`) IPv4 addresses are accepted.
Public, loopback, multicast, and malformed records are ignored.

## Reconnecting paired phones

Without `--connect`, `adapt find` only inspects. It runs two guarded, read-only
ADB commands: `adb devices` to see which phones are already ready, and
`adb mdns services` for the phones ADB has discovered itself.

With `--connect`, ADAPT runs `adb connect ADDRESS:PORT` for each discovered
phone that `adb devices` does not already list as ready:

1. If a phone is already ready under USB, an mDNS transport, or its current
   `ADDRESS:PORT`, ADAPT leaves it alone and reports `already_ready`.
2. Otherwise, ADAPT tries the phone's newest advertisement first. Because
   `adb connect` exits with code `0` even when a connection is refused, ADAPT
   checks the command text for an exact connection confirmation.
3. If the first advertisement fails and the phone has an older advertisement in
   the same scan, ADAPT tries that fallback advertisement next and reports every
   attempt.

`--serial SERIAL` (or `-s SERIAL`) limits both discovery and `--connect` to a
single phone. Use it on a network you share with other people, so ADAPT connects
only to your own phone.

`adapt find` reconnects phones that have already been paired with your computer.
It never runs `adb pair`, never changes settings on the phone, and never stops
or restarts the shared ADB server on port 5037. For first-time pairing, use
`adapt pair --qr` or `adapt pair 192.0.2.10:PAIR_PORT` (where `192.0.2.10`
stands for your phone's local Wi-Fi or tailnet address). For remote peers across
networks where multicast discovery does not travel, see
[Tailscale mode](tailscale.md).

## JSON output and exit codes

`--json` writes a single JSON object with `"schema": 1` to stdout and nothing to
stderr. In `connections` below, `192.0.2.10` stands for a private, link-local,
or CGNAT IPv4 address observed on your network:

```json
{
  "schema": 1,
  "command": "find",
  "status": "ok",
  "connect_requested": true,
  "timeout_seconds": 5.0,
  "serial_filter": "SERIAL",
  "adapters": [
    "192.0.2.5"
  ],
  "phones": [
    {
      "serial": "SERIAL",
      "name": "adb-SERIAL-AbC123 (2)._adb-tls-connect._tcp",
      "address": "192.0.2.10",
      "port": 41234,
      "ready": false,
      "ready_transports": [],
      "advertisements": [
        {
          "name": "adb-SERIAL-AbC123 (2)._adb-tls-connect._tcp",
          "address": "192.0.2.10",
          "port": 41234
        }
      ]
    }
  ],
  "connections": [
    {
      "serial": "SERIAL",
      "status": "connected",
      "endpoint": "192.0.2.10:41234",
      "attempts": [
        {
          "name": "adb-SERIAL-AbC123 (2)._adb-tls-connect._tcp",
          "endpoint": "192.0.2.10:41234",
          "ok": true,
          "message": "connected to 192.0.2.10:41234"
        }
      ]
    }
  ]
}
```

Exit codes follow ADAPT's command conventions:

- `0`: discovery finished (without `--connect`), or every matched phone is now
  ready or connected (with `--connect`).
- `1`: `adb` was not found, `adb devices` failed, no matching phone was found
  when `--connect` was requested, or at least one `adb connect` attempt failed.
- `2`: invalid command options, such as a blank or malformed `--serial` value.
- `3`: the shared ADB server on port 5037 failed ADAPT's safety check (see
  [doctor](doctor.md)).

Failures include ADAPT's standard guidance on stderr in human mode and an
additive `failure` object in `--json` mode (see [help](help.md#failure-guidance)).
