# WinTAX / Magneti Marelli F4 GEN2 download wire protocol

Client specification for downloading a recorded run off a Magneti Marelli F4 GEN2
ECU/data logger over Ethernet (UDP). It is written to be enough to implement a
downloader.

## Source and method

- Capture: `wintax-packet-capture.pcapng` (UDP only, 65.1 s, one complete download
  session, 147272 frames).
- Hosts:
  - PC (WinTAX): `192.168.111.75`
  - ECU / logger: `192.168.111.254`
  - Broadcast: `192.168.111.255` (and `255.255.255.255`)
- ECU identity: serial `H43001J58F200923`, name `SRG_927`, alias `F4_106`,
  ABS id `3012`, firmware `14.3.3.0_F4-GEN2-20230726-V25-CA v.1`, protocol/app
  version `22.10.6.6`.
- Decoded with `tshark` only. No captured payload was executed. All payload bytes
  were treated as data.

### Convention in this document

- `OBSERVED` = read directly from the capture and cross-checked.
- `INFERRED` = a reasonable reading of field meaning, not proven by the capture.
- Hex bytes are shown space-separated. `[name]` marks a variable field.
- Multi-byte integers: the control header length field is big-endian (BE). The
  download trailer byte-count field is big-endian. Some control-body and
  data-body values appear little-endian (LE); each is labelled where it matters.

## Ports and roles (OBSERVED)

| Port | Transport | Direction | Role |
|---|---|---|---|
| 60000 | UDP broadcast | PC -> 255.255.255.255 | Discovery probe (find device by serial) |
| 30001 | UDP broadcast | ECU:40001 -> .255 | ECU identity beacon (binary), ~1 Hz |
| 6969 | UDP broadcast | ECU:6969 -> .255 | ECU console log (ASCII) |
| 30000 | UDP unicast | PC:ephemeral <-> ECU:30000 | Control session (open/set/get/close) |
| 40000 | UDP unicast | ECU:40000 <-> PC:ephemeral | Bulk download stream + PC flow-control |

The PC receive port for the download in this capture is `54529`. It is ephemeral:
the ECU learns it from the source port of the PC flow-control packet (see Phase 3
and Phase 4). A client may use any UDP source port for that packet.

---

## Phase 0: ECU autonomous beacons (OBSERVED)

The ECU broadcasts without being asked. These start before any PC traffic
(first beacon at t=0.720 s, frame 9). Use them to find the ECU and to watch its
state. They are not requests and need no reply.

### 0.1 Identity beacon, UDP `192.168.111.254:40001 -> 192.168.111.255:30001`

120-byte payload, fixed layout:

```
offset  bytes                         meaning
0       10 01 03 36                   magic / message type
4       00 00 00 70                   body length = 112 (BE)
--- body (112 bytes) ---
8       00 03 02 00                   unknown A (INFERRED: subtype/flags)
12      05 00 00 51                   unknown B (INFERRED: counter/id)
16      c0 a8 6f fe                   ECU IPv4 = 192.168.111.254
20      ff ff ff 00                   netmask = 255.255.255.0
24      [32 bytes]                    name, NUL-padded       "SRG_927"
56      [32 bytes]                    alias, NUL-padded      "F4_106"
88      [32 bytes]                    live state, NUL-padded "(ABS=3012,TrigOut)"
```

Full example (frame 9):

```
10 01 03 36 00 00 00 70 00 03 02 00 05 00 00 51
c0 a8 6f fe ff ff ff 00 53 52 47 5f 39 32 37 00 ...(SRG_927)
46 34 5f 31 30 36 00 ...                          (F4_106)
28 41 42 53 3d 33 30 31 32 2c 54 72 69 67 4f 75 74 29 00 ... ((ABS=3012,TrigOut))
```

The live-state field changes with ECU mode (OBSERVED, three distinct values):

| State string | Beacons | When |
|---|---|---|
| `(ABS=3012,TrigOut)` | 9 | idle, before and after the transfer |
| `(ABS=3012,Download)` | 69 | during the transfer (first at t=6.720 s frame 96, last at t=62.425 s frame 146496) |
| `(ABS=3012,Init)` with alias `Alias undefined` | 1 | ECU re-initialising logging after the transfer (t=62.824 s frame 147251) |

A client should watch this field. The ECU enters `Download` about 0.09 s before the
first data page and leaves it when the transfer ends. This is the cleanest external
signal of transfer start and end.

### 0.2 Console log, UDP `192.168.111.254:6969 -> 192.168.111.255:6969`

ASCII text, one line per packet, NUL-terminated. Informational only, not required to
drive the download, but useful to confirm ECU actions. Format:
`HH:MM:SS.mmm (Tsk:NN) <SOURCE> <level> : <message>`.

Key lines (OBSERVED):

```
frame 94  t=6.658  00:00:16.533 (Tsk:0f) LOG-CTXT Info+ : Saving partial times, main file 8001
frame 95  t=6.707  00:00:16.547 (Tsk:0f)  LOGGER  Error : LOG_STOPPED
frame 147252 t=62.836 ... LOG_INIT Info+ : Disk usage is Wrap-around, default lap time is 0 seconds
frame 147255 t=63.016 ... INTERFTL Info+ : 188 valid channels out of 188 expected ( Table : 0 )
frame 147265 t=63.110 ... LOG-CTXT Info+ : Found valid partial times at file 0x8001 with cnt 0x027a
```

The logger stops recording (`LOG_STOPPED`) at the start of the transfer and
re-initialises at the end. The recording is a single wrap-around (circular) memory,
`main file 8001`. There is no per-lap file selection on the wire (see Phase 2).

---

## Phase 1: Discovery probe (OBSERVED)

The PC broadcasts a 37-byte probe to `255.255.255.255:60000`. It is repeated from a
fresh ephemeral source port each time (frames 53, 54, 55 at t~4.37 s; frames 177, 178
at t~8.96 s).

```
offset  bytes            meaning
0       00 64            magic = 0x0064
2       00 21            ASCII length = 0x21 = 33
4       [33 bytes ASCII] "SN=<serial>&MAC=undefined"
```

Example (frame 53), the ASCII is `SN=H43001J58F200923&MAC=undefined`:

```
00 64 00 21 53 4e 3d 48 34 33 30 30 31 4a 35 38 46 32 30 30 39 32 33
26 4d 41 43 3d 75 6e 64 65 66 69 6e 65 64
```

How the ECU is then addressed (OBSERVED):

- No reply to the probe was seen on port 60000 (no unicast to or from
  `192.168.111.254:60000` anywhere in the capture).
- The ECU is already beaconing its IPv4 address on `:30001` (Phase 0.1). The PC
  learns `192.168.111.254` from that beacon body, then talks unicast to
  `192.168.111.254:30000` (control) and receives the stream from
  `192.168.111.254:40000`.

So the probe is a fire-and-forget "is the device with this serial present" broadcast.
A client can skip it and read the `:30001` beacon directly to find the ECU and
confirm the serial/name. INFERRED: on networks where the beacon is absent, the probe
may prompt a reply; not observed here.

---

## Phase 2: Control session, UDP `PC:ephemeral <-> 192.168.111.254:30000` (OBSERVED)

Short request/response sessions. The PC opens a new ephemeral source port per session.
One session (the first, frame 85 onward) triggers the download. The others repeat
through the transfer (roughly every 1.4 s in the later half) and are status polls;
they are not required for the stream to continue.

### 2.1 Common frame format

```
offset  bytes        meaning
0       10 01        magic
2       [op]         opcode: 01 open, 02 set, 03 get, 04 close, 05 ack
3       [tag]        0x22 for PC requests and ECU get-replies; 0x00 for ECU acks
4       [len]        body length, 4 bytes BE
8       [body]       len bytes
```

- `op 01` open, `op 02` set, `op 04` close: the ECU replies with `op 05` ack.
- `op 03` get: the ECU replies with its own `op 03` message (not an ack).
- `op 05` ack: `tag=00`, `len=8`, body = the exact 8-byte header of the request being
  acknowledged.

### 2.2 The trigger sequence (frames 85-92, 151-154; session src port 57998)

This is the full session that starts the download. Times in seconds.

```
f85  6.6268  PC->ECU  open    10 01 01 22 00 00 00 00
f86  6.6276  ECU->PC  ack     10 01 05 00 00 00 00 08  10 01 01 22 00 00 00 00
f87  6.6278  PC->ECU  set     10 01 02 22 00 00 00 0c  04 00 00 00 00 00 00 00 00 00 13 88
f88  6.6284  ECU->PC  ack     10 01 05 00 00 00 00 08  10 01 02 22 00 00 00 0c
f89  6.6286  PC->ECU  get     10 01 03 22 00 00 00 0c  04 00 00 08 01 03 00 00 16 0a 06 06
f90  6.6293  ECU->PC  get-rep 10 01 03 22 00 00 00 0c  11 00 00 08 07 03 00 00 16 0a 06 06
f91  6.6294  PC->ECU  get     10 01 03 22 00 00 00 0c  04 00 00 08 04 00 e2 00 9c 40 00 00
f92  6.6338  ECU->PC  get-rep 10 01 03 22 00 00 00 0c  11 00 00 08 09 00 e2 00 00 00 00 00
   >>> PC sends first flow-control packet to ECU:40000 at t=6.6342 (frame 93) <<<
   >>> first data page at t=6.7263 (frame 97) <<<
f151 6.7680  PC->ECU  get     10 01 03 22 00 00 00 0c  04 00 00 08 02 03 00 00 16 0a 06 06
f152 6.7693  ECU->PC  get-rep 10 01 03 22 00 00 00 0c  11 00 00 08 08 03 00 00 16 0a 06 06
f153 6.7695  PC->ECU  close   10 01 04 22 00 00 00 00
f154 6.7701  ECU->PC  ack     10 01 05 00 00 00 00 08  10 01 04 22 00 00 00 00
```

The session closes at t=6.770 s, after the directory transfer ends at frame 150. This
session transfers only the directory. The rest of the download (t=23.7 s to 62.6 s)
uses 24 more control sessions, one for each item. A control session stays open while
its transfer runs. See Phase 6.

### 2.3 Decoded bodies

op 02 SET (frame 87), 12-byte body:

```
04 00 00 00 00 00 00 00 00 00 13 88
^^                            ^^^^^
param/selector 0x04           value 0x1388 = 5000 (BE 16-bit in the last 2 bytes)
```

- The value 5000 is byte-identical in the SET of every session (trigger and all polls).
- OBSERVED: 5000 is a constant session parameter, not a per-run selector.
- INFERRED: likely a timeout or transfer parameter in milliseconds. Exact meaning not
  proven.

op 03 GET, 12-byte body, request/reply pairs. The body is
`[dir] 00 00 [sel] [8-byte item]`, where `dir`=0x04 in a PC request and 0x11 in an ECU
reply (INFERRED), and `sel` selects what is read (INFERRED). Observed items:

1. Firmware/app version (frames 89/90):
   - req item `01 03 00 00 16 0a 06 06`, reply item `07 03 00 00 16 0a 06 06`.
   - Value `16 0a 06 06` = version `22.10.6.6` (0x16=22, 0x0a=10, 0x06=6, 0x06=6).
   - The byte before `03` is a transaction counter (01 in the first version GET, 02 in
     the later one; reply 07 then 08).

2. Download port (frames 91/92):
   - req item `04 00 e2 00 9c 40 00 00`, reply item `09 00 e2 00 00 00 00 00`.
   - `9c 40` = 0x9C40 = 40000, the ECU download port, present in the request and
     zeroed in the reply. INFERRED: the PC confirms/claims the download port; this GET
     immediately precedes stream start (frame 92 at t=6.6338, stream at t=6.6342).
   - `e2 00` (also `e4 00` in other sessions) is a transaction counter.
   - The counter is `e2 00` in the directory session and `e4 00` in each request
     session. The release session sends `e6 00` with port `00 00` (Phase 6).
   - In a request session the ECU sends no reply to the port GET.

3. Item request (request sessions only, e.g. frame 228). Corrected 2026-12-06: an
   earlier issue of this document called this GET a progress counter. It is the request
   that selects the item to transfer.
   - req body `04 00 00 28` + an 8-byte item. The ECU sends no reply to this GET.
   - Item `01 00 00 [id, u16 BE] 00 00 00` requests one lap file. Example: `01 00 00
     0b af 00 00 00` requests file 2991 (0x0BAF).
   - Item `02 00 00 [id, u16 BE] 00 00 00` requests the channel table. Example: `02 00
     00 05 31 00 00 00` requests table 1329 (0x0531).
   - The file id is the u16 LE at offset 132 of a directory record. The table id is the
     u16 LE at offset 124 (Phase 3.6).

4. Request confirm (request sessions only, e.g. frames 229/230):
   - req item `06 01 00 05 00 00 00 05`, reply item `0b 01 e4 00 00 00 00 00`.
   - The PC sends it after the item request and before the first credit. This is the
     only GET in the request that gets a reply. INFERRED: it starts the transfer of the
     requested item.

5. Status poll (during long transfers, e.g. frame 18010):
   - req item `10 03 00 00 16 0a 00 00`, sent about once per second on the open control
     session while the transfer runs. INFERRED: a keep-alive or status read.

### 2.4 Run / lap selection (OBSERVED, corrected 2026-12-06)

There is no lap name or run name anywhere on the wire. The strings `dltable`,
`lap.bin`, `lapheader`, `.t04`, `.bin` do not appear in any frame. The PC selects lap
files by number:

1. The directory session (Phase 2.2) returns the directory. The directory has one
   400-byte record for each lap file in the logger memory.
2. The PC reads the file id of each record (u16 LE at offset 132).
3. The PC runs one request session for each file (Phase 6). The item request (Phase 2.3
   item 3) holds the file id.

In the capture, the directory lists files 2981 to 3012. WinTAX requested only files
2991 to 3012. INFERRED: WinTAX skips the files that it downloaded before.

In each session, the first PC flow-control packet to `ECU:40000` starts the stream
(frame 93 in the directory session, Phase 4).

---

## Phase 3: Download stream, UDP `192.168.111.254:40000 -> PC:54529` (OBSERVED)

The ECU streams fixed-structure pages. The PC paces the stream with one small
flow-control packet per group (Phase 4). 87928 data pages and 29316 trailer pages were
sent; the reassembled payload is about 90 MB.

### 3.1 Page header (4 bytes, every ECU page)

```
offset  byte     meaning
0       [ord]    ordinal within the group: 01, 02, 03 for data; next value for the trailer
1       03       stream id (constant; INFERRED)
2       00       reserved (constant)
3       [kind]   0x11 = data page, 0x12 = group trailer
```

Data length of a page = `udp.length - 12` (8 UDP header + 4 page header). It varies by
page: 1024 bytes for a full data page (`udp.length` 1036), 400 bytes for a directory
record (`udp.length` 412), and smaller for the last page of a logical block.

### 3.2 Groups and the trailer

The stream is sent in groups. A group = up to three data pages (ordinals 01, 02, 03,
kind 0x11) followed by one trailer (kind 0x12). The trailer ordinal =
(number of data pages in the group) + 1.

Trailer body (12 bytes total):

```
offset  bytes      meaning
0       [ord]      04 for a full 3-page group; 03 for a 2-page group; 02 for a 1-page group
1       03 00 12   stream id, reserved, kind=trailer
4       [cnt]      2-byte BE = total DATA bytes in this group's data pages
6       [seq]      sequence byte, normally (seq2bit << 6): 00, 40, 80, c0
7       00
8       00 00 00 00
```

`cnt` verification (OBSERVED): directory group 3 x 400 = 1200 = 0x04B0; full data group
3 x 1024 = 3072 = 0x0C00; final group 936 + 32 = 968 = 0x03C8.

Trailer ordinal distribution over the whole transfer (OBSERVED): ord 04 x 29301
(full groups), ord 03 x 10 (two-page groups), ord 02 x 5 (one-page groups). Totals are
exact: 29301*3 + 10*2 + 5*1 = 87928 data pages, 29316 trailers, 29316 PC flow-control
packets.

### 3.3 Reassembly rule

1. For each group, read data pages in ascending ordinal order (01, then 02, then 03).
2. Append each page's data bytes (`udp.length - 12`, strip the 4-byte page header).
3. Append groups in arrival order.
4. Stop at end-of-transfer (Phase 3.5).

The three ordinals in a group are distinct, sequential pages, not repeats (OBSERVED:
the 33 leading 400-byte pages are 33 distinct records; consecutive 1024-byte groups
differ). There is no checksum or CRC in the page or trailer.

### 3.4 Flow control (summary; bytes in Phase 4)

Lock-step, one PC flow-control packet per group:

```
PC credit (seq N) -> ECU sends data pages 01..03 + trailer (seq N) -> PC credit (seq N+1) -> ...
```

- The PC sends the first credit to start (frame 93), before any data.
- After that the PC sends the next credit when it has received the group (OBSERVED
  mid-stream: trailer, then credit ~0.15 ms later, then the next group ~0.7 ms later).
- The 2-bit sequence lets each side detect a dropped group. Counts are clean in this
  capture (no loss), so retransmission behaviour was not observed. INFERRED: on loss,
  the side that sees a sequence gap re-requests or re-sends; a client should at least
  time out and re-send the last credit.

### 3.5 End of transfer (OBSERVED)

The transfer ends with a short final group (frames 147232-147234):

```
f147232  ECU->PC  len 948  01 03 00 11 ... (data page, ordinal 01, 936 data bytes)
f147233  ECU->PC  len 44   02 03 00 11 66 aa 42 44 30 30 34 ff ff ... (ordinal 02, 32 data bytes)
f147234  ECU->PC  len 20   03 03 00 12 03 c8 e0 00 00 00 00 00 (trailer, ordinal 03)
```

End-of-transfer signals, in order of reliability:

1. The ECU leaves the `Download` beacon state (last `Download` beacon t=62.425 s) and
   re-initialises logging (console `LOG_INIT` from t=62.836 s). Watch the `:30001`
   beacon state field.
2. A short final group: the trailer ordinal is `03` (or `02`), meaning fewer than
   three data pages. The PC then sends no further credit, so the stream stops.
3. Corrected 2026-12-06: the last trailer of every transfer has bit 0x20 set in its
   `seq` byte. Examples: `a0` for the directory, `20` for the table, `e0` here. Normal
   trailers hold only the sequence in bits 6 and 7 (`00`, `40`, `80`, `c0`). In all 24
   transfers of the capture, the flag is on the last group only.

Use signal 3 to end each transfer. When the client reads the flag, it stops crediting.
Keep a receive timeout as a backstop. Signal 1 marks the end of the whole download,
after the release session (Phase 6). It does not mark the end of one transfer, because
the beacon stays in `Download` between transfers. Short groups (signal 2) also occur
inside a transfer, so signal 2 cannot end a transfer alone.

### 3.6 How the bytes map to dltable.t04 / lapheader.bin / lap.bin

Corrected 2026-12-06 (PROVEN). The file names are never sent on the wire. Each
transfer carries one item, and each item maps to one stored member:

| Transfer | Content on the wire | Stored member |
|---|---|---|
| Directory (directory session) | 400-byte records that start `12 00 90 01`, then empty slots of `0xCD` and `0xCA` | Each record is the `lapheader.bin` of one lap file |
| Table (item type 02) | The channel table, then `0xCA` padding | `dltable.t04` = the transfer cut to the length in bytes 4 to 7 (u32 BE): 13440 of 13696 bytes |
| Lap file (item type 01) | 50 ms `BD004` blocks, then one 32-byte end block (`66 aa 42 44 30 30 34 ff`, then fill) | `lap.bin` = the transfer without the end block |

Proof: the capture transfers for file 2991 give three members that are byte-identical
to the members of the stored `Run_713_R1_047/Lap_00002991_00927/cableData.ztx`. The
other 21 files of the capture have no stored copy in the archive.

The 628-byte `66 aa BD004` pages that an earlier issue called checkpoint blocks are the
first page of each lap-file transfer. The 32-byte `66 aa BD004 ff` pages are the end
blocks.

Directory record fields (little-endian):

| Offset | Size | Field | Status |
|---|---|---|---|
| 124 | u16 | Table id, used in the type 02 item request | PROVEN by the capture requests |
| 132 | u16 | File id, used in the type 01 item request | PROVEN by the capture requests |
| 136 | u8 | Run number | INFERRED |
| 140 | u8 | Lap number in the run | INFERRED |
| 152 | u24 | Lap time in units of 0.1 ms | INFERRED |
| 260, 264 | u24 | First and last logger memory block | INFERRED |

The directory session of the capture sent 33 slots: 32 records and one empty slot. The
directory session of the first live run (ECU `SRG_1121`, 2026-12-06) sent 2285 slots:
30 records and 2255 empty slots (914000 bytes). The cause of the difference is not
known. A client reads records until the first slot that does not start `12 00 90 01`.

---

## Phase 4: PC back-channel, UDP `PC:54529 -> 192.168.111.254:40000` (OBSERVED)

The only bytes the PC sends on the download channel. One 12-byte packet per group.

```
offset  bytes      meaning
0       00 03 03 f2  fixed header (stream id 3, kind 0xf2 = credit)
4       [seq]        0x20 | (seq2bit << 6):  20, 60, a0, e0
5       00 00 00 00 00 00 00   (7 zero bytes)
```

Exactly four distinct packets exist in the whole capture (OBSERVED), cycling the 2-bit
sequence 0,1,2,3:

```
00 03 03 f2 20 00 00 00 00 00 00 00   seq 0   (count 7336)
00 03 03 f2 60 00 00 00 00 00 00 00   seq 1   (count 7334)
00 03 03 f2 a0 00 00 00 00 00 00 00   seq 2   (count 7326)
00 03 03 f2 e0 00 00 00 00 00 00 00   seq 3   (count 7320)
```

Cadence (OBSERVED):

- First credit (frame 93, seq 0) at t=6.6342 s, right after the control port GET, and
  before any data. This is what starts the stream. Its UDP source port (54529) is the
  address the ECU streams to.
- Then one credit per received group. At steady state the group cycle is about 1.1 to
  1.2 ms (credit about 0.15 ms after the trailer, next group about 0.7 ms after the
  credit). Average group rate about 524 groups/s; average data rate about 1570 data
  pages/s (about 2500/s peak).
- The sequence increments by 1 (mod 4) on each credit. The trailer of the group that a
  credit triggers carries the same 2-bit sequence in its `seq` byte (credit
  `0x20|seq<<6` -> trailer `seq<<6`).
- After the final trailer the PC sends no credit. Stopping credits is how the transfer
  ends cleanly.

---

## Phase 5: Timing, timeouts, and what a client must replicate

Observed timing (one session, lossless local capture):

| Event | Time (s) | Frame |
|---|---|---|
| First ECU identity beacon | 0.720 | 9 |
| First discovery probe | 4.370 | 53 |
| Trigger control session open | 6.627 | 85 |
| Port GET reply (stream about to start) | 6.634 | 92 |
| First PC credit to :40000 | 6.634 | 93 |
| ECU beacon enters `Download` | 6.720 | 96 |
| First data page | 6.726 | 97 |
| Logger `LOG_STOPPED` (console) | 6.707 | 95 |
| Last data/trailer (end of transfer) | 62.601 | 147234 |
| ECU beacon leaves `Download`, re-init | 62.4 to 62.8 | 146496+ |

There is an about 0.09 s gap between the first credit and the first data page: the ECU
stops logging and prepares the dump. A client must tolerate this initial delay.

What a client must replicate to be accepted by the ECU. Corrected 2026-12-06: the steps
below give one transfer. A full download runs one control session for each item. Phase 6
gives the full sequence.

1. Learn the ECU IPv4 from the `:30001` beacon (or send the `:60000` serial probe
   first; a reply was not observed, so do not depend on one).
2. Open a control session to `ECU:30000` from an ephemeral port and run the sequence:
   `open (op01)`, `set (op02)` with the 12-byte body ending `13 88`, `get (op03)`
   version, `get (op03)` with `9c 40` (download port 40000). Use magic `10 01`, tag
   `0x22`, 4-byte BE length, and expect `op05` acks (for open/set/close) and `op03`
   replies (for get).
3. Immediately send the first flow-control packet `00 03 03 f2 20 00 ...` from the UDP
   port you want the data on, to `ECU:40000`. This both starts the stream and tells the
   ECU where to send it.
4. For each group received (data pages until a trailer `.. .. .. 12`), send the next
   flow-control packet with the sequence byte advanced (`20 -> 60 -> a0 -> e0 -> 20`).
   Keep the 2-bit sequence in step with the trailer.
5. Reassemble pages by ordinal, append groups in order (Phase 3.3).
6. Detect end-of-transfer (Phase 3.5): the 0x20 flag in the trailer `seq` byte. Then
   stop sending credits.
7. INFERRED but advisable: if no data arrives within a short timeout after a credit,
   re-send the same credit. The capture shows no loss, so the exact retransmission
   contract is not proven.

Inferred/open items a client should treat with care:

- SET value 5000 (0x1388): constant here; meaning not proven.
- Control GET `sel` bytes and transaction counters: field meaning inferred.
- Retransmission and loss recovery: not exercised in this capture.

---

## Phase 6: Full multi-file download (verified against the capture, 2026-12-06)

A full download is a sequence of control sessions. Each session opens a new ephemeral
control port. All transfers use the same data port (54529 in the capture). The credit
sequence starts again at `20` in each transfer.

Every session starts with `open`, `set` (5000) and GET version
`01 03 00 00 16 0a 06 06`. Every session ends with GET version `02 03 00 00 16 0a 06 06`
and `close`. The middle part depends on the session type:

1. Directory session (one for each download, frames 85 to 154):
   1. GET port `04 00 e2 00 9c 40 00 00`. Read the reply.
   2. Send the first credit. Receive the directory until the 0x20 flag.
2. Table session (one for each download, frames 221 to 260):
   1. GET port `04 00 e4 00 9c 40 00 00`. The ECU sends no reply.
   2. GET item request with item `02 00 00 [table id] 00 00 00`. The ECU sends no reply.
   3. GET `06 01 00 05 00 00 00 05`. Read the reply.
   4. Send the first credit. Receive the table until the 0x20 flag. Send the status poll
      about once per second while the transfer runs.
3. Lap-file session (one for each file, from frame 261): the same steps as the table
   session, with item `01 00 00 [file id] 00 00 00`.
4. Release session (one for each download, from frame 147239):
   1. GET port `04 00 e6 00 00 00 00 00` (port 0). Read the reply.
   2. INFERRED: port 0 tells the ECU that the download is complete. The ECU then
      leaves the `Download` state and starts logging again (Phase 0.1).

Lap selection. The logger memory is a ring, so the directory can list lap files that
the logger wrote over. A record is overwritten when a later record uses some of the
same memory blocks (offsets 260 and 264). The client does not request an overwritten
file. It records the file as skipped. INFERRED: this rule explains 9 of the 10 files
that WinTAX skipped in the capture (2981 to 2987, 2989, 2990). WinTAX also skipped file
2988, which the rule does not mark. On the first live directory, the rule marks 11 of
30 files.

Checks on each transfer. The wire has no checksum. The client makes these checks:

1. For each group, the trailer ordinal is the number of data pages plus 1.
2. The data page ordinals are 1 to k with no gap and no repeat.
3. The byte count in the trailer (u16 BE at bytes 4 and 5) is the sum of the page data.
4. Bits 6 and 7 of the trailer `seq` byte hold the sequence of the last credit.
5. The first block of a lap file starts `66 aa 42 44 30 30 34`, and its block counter
   (u32 LE at offset 12) is the start block of the directory record (offset 260).

All 24 transfers of the capture pass checks 1 to 4. All 22 lap files pass check 5. The
lap id at offset 8 of the first block is not a usable check: in 19 of 22 files it is
the id of the previous lap, because the first block starts in that lap. When
a lap fails a check, the client records the lap as failed and continues with the next
lap. A failure of the directory or the table stops the download. The release session
runs in all cases.

`src/wtx_client.py` builds control frames that are byte-identical to all 25 sessions of
the capture. The status polls are not part of this comparison. The tests check this
offline when the capture is present.

The first live run (2026-12-06, ECU `SRG_1121`) used a client that ran only the
directory session. It received only the directory (914000 bytes) and no lap data. The
run ended after about 4 s. INFERRED: the ECU left the `Download` state on its own,
because the idle timeout of that client needs at least 10 s.

Open items:

- The multi-file client has not run on a live ECU yet.
- The meaning of the SET value 5000 is not proven. INFERRED: a timeout in milliseconds.
- The client copies one table into every lap folder. This is correct for the capture,
  which has one table id for all records. A directory with more than one table id needs one
  table session for each id.
