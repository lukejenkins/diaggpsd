# diaggpsd

Live GNSS from a Qualcomm modem's **DIAG** stream — served to gpsd clients and
written as NMEA or RINEX. diaggpsd subscribes to a Qualcomm modem's GNSS DIAG log
records, decodes them, and makes the fixes and raw measurements available four
ways:

- **gpsd clients** — a gpsd-compatible JSON server on TCP 2947, so `gpspipe`,
  `cgps`, `xgps`, `gpsmon`, JOSM, and anything built on `libgps` just work.
- **NMEA** — GGA, RMC and GSA (and GSV on request) to stdout, a file, a TCP port
  or a pseudo-terminal, for modems with no NMEA output of their own.
- **Raw JSON** — one packet per line on stdout or a plain TCP port, for logging
  and custom tooling without the gpsd protocol overhead.
- **RINEX** — observation/navigation files for post-processing pipelines.

diaggpsd *feeds* gpsd clients by speaking the gpsd protocol; it is not the gpsd
daemon and does not replace it. It reads the modem directly over DIAG, so it
works where no kernel GPS driver or NMEA port is exposed.

## Layout

diaggpsd is one Python package, `diaggpsd`, under [`src/diaggpsd/`](https://github.com/lukejenkins/diaggpsd/tree/main/src/diaggpsd). Its
console commands (`diaggpsd`, `diaggpsd-diag-setup`, `diaggpsd-dlf-to-jsonl`,
`diaggpsd-dump-pos-report`, `diaggpsd-gnss-compare`) are the supported way to
run it; `python -m diaggpsd` starts the daemon too. The modules:

| Module | Role |
|--------|------|
| `diaggpsd.py` | the live daemon — argument parsing, DIAG subscription, main loop, gpsd/raw output |
| `gnss_packets.py` | thin re-export shim over the `diaggrok` GNSS parsers |
| `at.py` | AT-command interface for GNSS engine setup (Quectel-oriented) |
| `gpsd_server.py` | the gpsd JSON protocol server (TCP 2947) |
| `sky.py` | satellites in view, in gpsd's numbering, from the measurement reports |
| `nmea.py` | NMEA sentences and their outputs |
| `diag_setup.py` | DIAG log-mask setup helper |
| `dlf_to_jsonl.py` | offline: decode a DIAG capture to JSONL |
| `dump_pos_report.py` | offline: dump position reports from a live/captured stream |
| `gnss_compare.py` / `gnss_compare_ref_filter.py` | compare decoded fixes against a reference track |
| `rinex_writer.py` | RINEX observation/navigation output |
| `modem_profiles.py` | per-chipset NV/AT setup profiles |

## Dependencies

diaggpsd is first-party Python. At install time it pulls two sibling libraries
that hold the reverse-engineered pieces:

- **[diaggrok](https://github.com/lukejenkins/diaggrok)** — the DIAG GNSS
  log-record parsers (imported through `gnss_packets.py`).
- **[diagmunge](https://github.com/lukejenkins/diagmunge)** — the DIAG transport
  core (`DiagClient`) and replay.

The live AT-port path additionally needs **pyserial**, installed via the
optional `serial` extra. DIAG capture, replay, decode, RINEX, and the gpsd
server are all pyserial-free.

From [PyPI](https://pypi.org/project/diaggpsd/):

```bash
pip install diaggpsd             # daemon + gpsd server + offline tooling
pip install "diaggpsd[serial]"   # + the live AT-port path (pyserial)
```

diaggrok and diagmunge come from PyPI with it. Each PyPI version is the same
code as the GitHub tag of the same number (`diaggpsd==2026.12.23` is tag
`v2026.12.23`). From a clone, `pip install .` works the same way.

Requires Python 3.11+.

## Quick start

Two steps: `diaggpsd-diag-setup` prepares the modem once (NV items, the GNSS
session, AT commands), then `diaggpsd` streams. `diaggpsd` itself never sends AT
commands, so the AT options (`--at-port`, `--no-at`, `--cold-start`) belong to
the setup step.

### USB-connected modem

```bash
# One-time setup: enable GNSS logging and start the engine over AT.
diaggpsd-diag-setup --chipset sdx55 --diag-port /dev/ttyUSB0 --at-port /dev/ttyUSB2

# Stream to gpsd clients.
diaggpsd --diag-port /dev/ttyUSB0 --debug

# In another terminal:
gpspipe -w 127.0.0.1
```

`diaggpsd-diag-setup --list-profiles` lists the chipset profiles. Add
`--cold-start` to delete cached assistance, or `--no-at` when the GNSS engine is
already running or the AT path is unavailable. On QuecOpen builds the host-side
AT port is bridged to an SMD device node by an AP-side service; if that bridge
is stopped, AT commands can fail silently, so `--no-at` is the robust choice
there.

### Network-attached modem

A modem that relays its DIAG stream over the network is read without a serial
port. In the passive modes the device sets the log mask and `diaggpsd` never
writes one.

```bash
# The device pushes a DGE1-framed UDP stream (diagbarf):
diaggpsd --diag-port udp-listen:0.0.0.0:12399 --debug

# The device runs diag_socket_log and connects to this host:
diaggpsd --diag-port tcp --debug
#   on the modem: diag_socket_log -a <host_ip> -p 2500

# The device only listens, and diaggpsd connects to it. diagbarf sets the mask:
diaggpsd --diag-port tcp-connect:192.168.1.1
# A plain relay (diag_socket_log -l) sets no mask, so diaggpsd must:
diaggpsd --diag-port tcp-connect:192.168.1.1:5511 --mask own
```

## Transport modes

`--diag-port` is required. A serial port that another program has locked is
refused and left as it was.

| Mode | Invocation | Who sets the log mask |
|------|------------|-----------------------|
| USB / serial | `--diag-port /dev/ttyUSB0` | diaggpsd |
| TCP `diag_socket_log` | `--diag-port tcp` or `tcp:0.0.0.0:2500` | diaggpsd |
| TCP, connecting to a listener on the device | `--diag-port tcp-connect:HOST` (port 12399) or `tcp-connect:HOST:PORT` | the device; diaggpsd with `--mask own` |
| UDP, DGE1 framing (diagbarf) | `--diag-port udp-listen` or `udp-listen:0.0.0.0:12399` | the device |
| UDP, QMDL2 chunks (`diag_udp_fwd`) | `--diag-port udp` or `udp:0.0.0.0:2500` | the device |
| Raw USB interface (libusb) | `--diag-port usb:VID:PID[:IFACE[:SERIAL]]` | diaggpsd |
| diagbroker | `--diag-port broker` or `broker:127.0.0.1:2700` | the broker |

`--mask own` or `--mask none` overrides the last column. diaggpsd arms only the
log codes its enabled outputs need. While it owns the mask it also quiets the F3
and event masks it finds armed, and puts them back on exit.

When diaggpsd sets the log mask, it clears the mask again on exit with one
LOG_CONFIG DISABLE, draining queued frames for up to 10 s while it waits for
the ack. That also happens when the subscribe itself fails, for example when
a slow `diag_socket_log` tunnel backs up until a mask ack never arrives (exit
status 1). If no ack comes, the log says so; power-cycle the modem
(`AT+CFUN=1,1`) and send a zero log mask before the next run.

## Output modes

- **stdout JSON** (default) — one parsed packet per line
  (`PositionReport`, `GpsMeasurementReport`, `GlonassMeasurementReport`,
  `OemdreMeasurementReport`, `OemdreSvPolyReport`). Suppress with `--no-stdout`.
- **Raw TCP** — `--raw-port 5000` broadcasts the JSON lines to connected TCP
  clients.
- **gpsd server** (TCP 2947) — the standard gpsd JSON protocol. Disable with
  `--no-gpsd`, move with `--gpsd-port PORT`.
- **NMEA** — `--nmea-out TARGET` writes GGA, RMC and GSA. See below.
- **RINEX** — `--rinex-out PATH` writes a RINEX 3.04 observation file live.

The gpsd server and `--raw-port` listen on every interface by default, so anyone
on the network can read the position. `--gpsd-host 127.0.0.1` and
`--raw-host 127.0.0.1` limit them to this machine. A client that stops reading is
disconnected; it never holds up the others.

diaggpsd exits with status 0 when it is told to stop, 1 when the DIAG stream or an
output fails, and 2 for a usage error.

### NMEA

```bash
diaggpsd --diag-port /dev/ttyUSB0 --no-gpsd --nmea-out -                  # stdout
diaggpsd --diag-port /dev/ttyUSB0 --no-gpsd --nmea-out pty:/tmp/gps0      # then: gpsd -n /tmp/gps0
diaggpsd --diag-port /dev/ttyUSB0 --no-gpsd --nmea-out tcp:2948 --nmea-gsv
```

`TARGET` is `-`, `file:PATH`, `tcp:[HOST:]PORT` (this machine only unless HOST is
given) or `pty:LINK`, and may be repeated. GGA, RMC and GSA need a single log
code, which keeps the load low enough for a small host.

`--nmea-gsv` adds the satellites in view, one GSV group per constellation and
signal (NMEA 0183 v4.11 signal IDs, BeiDou under the `GB` talker). It needs the
satellite log codes too, so it is off by default.

- The altitude is the height above the WGS84 ellipsoid, with a geoid separation of
  0.0, because no geoid model ships here.
- C/N0 is the value in the DIAG log. On the modems compared it reads 4 to 5 dB
  below the modem's own NMEA.
- GGA's satellite count leaves out Galileo, whose count is not decoded.

## Offline decoding: input formats for `dlf_to_jsonl`

How a DIAG capture was produced determines how to decode it. Two on-disk formats
both commonly carry the `.dlf` extension but are **not** interchangeable:

| Source | On-disk format | Invocation |
|--------|----------------|------------|
| DLF writer | DLF records (per-record length/type header) | `dlf_to_jsonl capture.dlf out.jsonl` |
| raw HDLC dump | 0x7E-delimited HDLC byte stream (no DLF envelope) | `dlf_to_jsonl --format bin --verify-crc capture.dlf out.jsonl` |

Using DLF mode on a raw-HDLC file yields a near-zero parse rate (the 0x7E
delimiters do not form a valid DLF record header). DLF mode on a DLF file is
correct and needs no `--verify-crc` (a DLF record carries no HDLC framing or CRC).

## GPS lock notes

After start, the modem needs time to acquire satellites: typically 10–30 s
outdoors with fresh XTRA assistance, 1–10 min on a cold start with clear sky.
The first `PositionReport` with `pos_source=2` (Kalman fix) marks a usable
position; the gpsd server begins pushing TPV at that point.

## gpsd protocol subset

- `VERSION` on connect, `WATCH` to subscribe or unsubscribe, `DEVICES` and `DEVICE`.
- `TPV`, once per epoch. `mode`: 1 = no fix, 2 = 2D, 3 = 3D (Kalman or combined). A
  modem can log several solutions per epoch; the combined one is used when present.
- `SKY` with GPS, SBAS, GLONASS, Galileo and BeiDou satellites in gpsd's numbering
  (`gnssid`, `svid`, `PRN`). Galileo E5a and BeiDou B2a appear as extra entries with
  their own `sigid`.
- `POLL` returns the latest `TPV` and `SKY`, or nothing once they are over 5 s old.

## Comparing with a reference receiver

`diaggpsd-gnss-compare` checks a decoded capture against a gpsd recording of a
reference receiver. `--antenna separate` is for receivers that do not share an
antenna: it reports the mean offset and the scatter instead of a position limit.
`--nmea FILE` compares the decoded fix with the modem's own NMEA.

## License

Apache-2.0. See [LICENSE](https://github.com/lukejenkins/diaggpsd/blob/main/LICENSE) and [NOTICE](https://github.com/lukejenkins/diaggpsd/blob/main/NOTICE).
