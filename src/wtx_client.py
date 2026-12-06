#!/usr/bin/env python3
"""Download a recorded run off a Magneti Marelli F4 GEN2 ECU over UDP.

This is a client for the user's own ECU. The wire protocol is documented in
docs/WIRE_PROTOCOL.md; the layout and byte values here follow that spec. Run
the module with no live ECU to execute the offline validation (see below).

Four parts, one per protocol phase:

1. Beacon listener (UDP :30001). Parse the 120-byte identity beacon and return
   the ECU IP, name, alias and live state (spec Phase 0.1).
2. Control session (ECU :30000). Frame is
   ``[10 01][op][tag][len: 4-byte BE][body]``. Run open, set, get-version and
   get-download-port with ack handling, as the trigger session in Phase 2.2.
3. Downloader (ECU :40000). WinTAX runs one control session per transfer: the
   directory, the table, then one session per lap file, then a release session
   that sets the port to 0. Each transfer sends its first credit from one
   data socket, receives data pages, reassembles them by page ordinal with the
   4-byte page header stripped, and sends one credit per group advancing the
   2-bit sequence (0x20, 0x60, 0xa0, 0xe0). The client checks each group against
   its trailer: page count, ordinals, byte count and sequence. Bit 0x20 of
   trailer byte 6 marks the last group of a transfer, so the client stops
   crediting there. While a transfer runs the client polls on the control
   session. The control session ends with a get and a close after the last
   group. The client does not request a file whose blocks a later file
   overwrote. A lap file that fails does not stop the other lap files.
4. Offline validation (the test). There is no live ECU here, so read the
   reference pcap with tshark, run the same page reassembly over the captured
   data pages and check the result against the stored plaintext download.
   tests/test_wtx.py also pins every control frame to the spec bytes and
   runs download() against a stand-in ECU on loopback.

download() writes the per-file layout of wtx_decode.load_members: lap.bin is the
file transfer minus its trailing 32-byte end block, lapheader.bin is the file's
directory record, dltable.t04 is the table transfer cut to the length in its
header. The LapSelector and validate_offline code below is the older single-blob
check of the 2991 transfer and stays for that check.

The stored artifact run713_download_plaintext.bin is WinTAX's ``lap.bin``: the
bulk channel data only. The spec (Phase 3.6) states the split of the stream into
dltable.t04 / lapheader.bin / lap.bin is structural and "cannot be proven from
the capture alone". Measured against the artifact, lap.bin is exactly the full
1024-byte channel-data pages, minus the single leading logger block-header page
(the first data page whose body starts ``00 01 00 00``). Every shorter page (the
33x400-byte directory records, the ``66 aa BD004`` checkpoint blocks, the final
short group) is logger metadata and is not channel data. See LapSelector; this
rule reproduces the artifact byte for byte.

Standard library only (plus tshark for the offline read). No scapy, no raw
AF_PACKET sockets: ordinary UDP sockets and struct are enough.
"""
from __future__ import annotations

import hashlib
import os
import socket
import struct
import subprocess
import sys
from collections import namedtuple
from pathlib import Path
import time

# --- protocol constants (spec: docs/WIRE_PROTOCOL.md) -----------------------
ECU_IP_DEFAULT = "192.168.111.254"
BEACON_PORT = 30001          # ECU identity beacon, broadcast
CONTROL_PORT = 30000         # control session, unicast
DOWNLOAD_PORT = 40000        # bulk stream + PC flow control, unicast

CONTROL_MAGIC = b"\x10\x01"  # control and beacon message magic
BEACON_MAGIC = b"\x10\x01\x03\x36"
BEACON_LEN = 120
BEACON_BODY_LEN = 112

OP_OPEN, OP_SET, OP_GET, OP_CLOSE, OP_ACK = 0x01, 0x02, 0x03, 0x04, 0x05
TAG_REQ = 0x22               # PC requests and ECU get-replies
TAG_ACK = 0x00               # ECU acks

# Exact control bodies from the Phase 2.2 trigger session (OBSERVED frames).
SET_BODY = bytes.fromhex("040000000000000000001388")      # value 0x1388 = 5000
GET_VERSION_BODY = bytes.fromhex("0400000801030000160a0606")
GET_PORT_BODY = bytes.fromhex("040000080400e2009c400000")  # 0x9c40 = port 40000
PORT_COUNTER = {"dir": 0xe2, "request": 0xe4, "release": 0xe6}  # byte 6 of the port get
GET_END_BODY = bytes.fromhex("0400000802030000160a0606")   # last get before close
GET_POLL_BODY = bytes.fromhex("0400000810030000160a0000")  # keep-alive during a transfer
POLL_REPLY_CODE = b"\x11"    # byte 4 of the reply to a poll. The other get replies have 07, 08, 09 or 0b there.
GET_REQUEST_BODY = bytes.fromhex("040000080601000500000005")  # follows the item
ITEM_TABLE, ITEM_FILE = 0x02, 0x01
POLL_S = 1.0                 # capture shows about one poll per second
FLAG_LAST = 0x20             # trailer byte 6: last group of the transfer
END_BLOCK_LEN = 32           # trailer of a file transfer, not channel data
END_BLOCK_SIG = bytes.fromhex("66aa4244303034ff")
BLOCK_SIG = END_BLOCK_SIG[:7]  # 66 aa "BD004": start of each logger block header
MAX_GROUP_PAGES = 64         # the capture has 3 data pages per group at most
REC_LEN, REC_MAGIC = 400, bytes.fromhex("12009001")  # directory record

PAGE_KIND_DATA = 0x11        # page header byte 3: data page
PAGE_KIND_TRAILER = 0x12     # page header byte 3: group trailer
PAGE_HEADER_LEN = 4          # [ord][03][00][kind]

# PC flow-control credit: fixed header then the sequence byte 0x20|(seq<<6).
CREDIT_HEADER = b"\x00\x03\x03\xf2"
CREDIT_SEQ_BYTES = (0x20, 0x60, 0xa0, 0xe0)  # 2-bit sequence 0,1,2,3

# lap.bin selection (see module docstring).
LAP_PAGE_LEN = 1024
LAP_HEADER_SIG = b"\x00\x01\x00\x00"

# Offline test fixtures.
HERE = os.path.dirname(os.path.abspath(__file__))
_MOTOR = os.path.dirname(os.path.dirname(HERE))              # .../Motorsports
PCAP_DEFAULT = os.path.join(_MOTOR, "wintax-packet-capture.pcapng")
EXPECTED_DEFAULT = os.path.join(
    HERE, "..", "artifacts", "run713_download_plaintext.bin")


# === Part 1: identity beacon ================================================
Beacon = namedtuple("Beacon", "ip name alias state netmask")


def parse_beacon(data: bytes) -> Beacon:
    """Parse a 120-byte identity beacon payload (spec Phase 0.1).

    Raise ValueError if the magic or length is wrong.
    """
    if len(data) != BEACON_LEN or data[:4] != BEACON_MAGIC:
        raise ValueError("not an F4 GEN2 identity beacon")
    body_len = struct.unpack_from(">I", data, 4)[0]
    if body_len != BEACON_BODY_LEN:
        raise ValueError("unexpected beacon body length %d" % body_len)
    ip = socket.inet_ntoa(data[16:20])
    netmask = socket.inet_ntoa(data[20:24])
    field = lambda off: data[off:off + 32].split(b"\x00", 1)[0].decode("latin1")
    return Beacon(ip, field(24), field(56), field(88), netmask)


def _bind_udp(port: int, broadcast: bool = False) -> socket.socket:
    """UDP socket bound to every interface on ``port``, address-reuse on."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    if broadcast:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", port))
    return s


def listen_beacon(timeout: float = 5.0) -> Beacon:
    """Wait for one identity beacon and return the ECU identity.

    Raise socket.timeout if no beacon arrives within ``timeout`` seconds.
    """
    with _bind_udp(BEACON_PORT) as s:
        s.settimeout(timeout)
        while True:
            data, _ = s.recvfrom(2048)
            try:
                return parse_beacon(data)
            except ValueError:
                continue  # some other packet on the port; keep waiting


# === Part 2: control session ================================================
def build_frame(op: int, tag: int, body: bytes = b"") -> bytes:
    """Build a control frame: magic, op, tag, 4-byte BE length, body."""
    return CONTROL_MAGIC + bytes((op, tag)) + struct.pack(">I", len(body)) + body


def parse_frame(data: bytes):
    """Split a control frame into (op, tag, body). Raise ValueError on bad magic."""
    if len(data) < 8 or data[:2] != CONTROL_MAGIC:
        raise ValueError("not a control frame")
    op, tag = data[2], data[3]
    length = struct.unpack_from(">I", data, 4)[0]
    return op, tag, data[8:8 + length]


class ControlSession:
    """One control session to ECU :30000 from an ephemeral source port.

    The ECU acks open/set/close with op 05 (body = the request's 8-byte header)
    and answers get with its own op 03 reply (spec Phase 2.1).
    """

    def __init__(self, ecu_ip: str, timeout: float = 5.0):
        self._timeout = timeout
        self._addr = (ecu_ip, CONTROL_PORT)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("", 0))  # fresh ephemeral port per session
        self._sock.settimeout(timeout)

    def _send(self, op: int, tag: int, body: bytes = b"") -> bytes:
        frame = build_frame(op, tag, body)
        self._sock.sendto(frame, self._addr)
        return frame

    def _recv(self):
        data, _ = self._sock.recvfrom(2048)
        return parse_frame(data)

    def _request_ack(self, op: int, body: bytes = b""):
        """Send open/set/close and verify the op 05 ack echoes the request header."""
        frame = self._send(op, TAG_REQ, body)
        rop, rtag, rbody = self._recv()
        if rop != OP_ACK or rtag != TAG_ACK or rbody != frame[:8]:
            raise ProtocolError("bad ack for op %#x" % op)

    def open(self):
        self._request_ack(OP_OPEN)

    def set(self):
        """Send the SET (value 5000). This writes to the ECU."""
        self._request_ack(OP_SET, SET_BODY)

    def close(self):
        self._request_ack(OP_CLOSE)

    def get(self, body: bytes, reply: bool = True) -> bytes:
        """Send a get (op 03). With reply, return the ECU reply body (op 03, not an ack).

        The ECU sends no reply to the port get of a request session or to its item get.
        """
        self._send(OP_GET, TAG_REQ, body)
        if not reply:
            return b""
        rop, _rtag, rbody = self._recv()
        # A late reply to a poll is not the reply to this get. Skip it, so the next replies stay aligned.
        while rop == OP_GET and body != GET_POLL_BODY and rbody[4:5] == POLL_REPLY_CODE:
            rop, _rtag, rbody = self._recv()
        if rop != OP_GET:
            raise ProtocolError("get reply op was %#x, expected 0x03" % rop)
        return rbody

    def get_version(self) -> bytes:
        return self.get(GET_VERSION_BODY)

    def drain(self):
        """Discard replies that wait in the socket (replies to the polls)."""
        self._sock.settimeout(0)
        try:
            while True:
                self._sock.recvfrom(2048)
        except (BlockingIOError, socket.timeout):
            pass
        finally:
            self._sock.settimeout(self._timeout)

    def begin(self, kind: str, item: bytes = b"", port: int = DOWNLOAD_PORT):
        """Run the start of one control session as WinTAX does (spec Phase 2.2).

        kind is "dir", "request" or "release". A request session sends the item
        after the port get and then the request get. The other kinds read the
        reply to the port get.
        """
        self.open()
        self.set()
        self.get_version()
        body = bytes.fromhex("04000008 0400".replace(" ", "")) + bytes((PORT_COUNTER[kind], 0)) \
            + struct.pack(">H", port) + b"\0\0"
        if kind == "request":
            self.get(body, reply=False)
            self.get(b"\x04\x00\x00\x28" + item, reply=False)
            self.get(GET_REQUEST_BODY)
        else:
            self.get(body)

    def poll(self):
        self.get(GET_POLL_BODY, reply=False)
        self.drain()

    def finish(self):
        """Send the last get. The close follows when the session exits."""
        self.drain()
        self.get(GET_END_BODY)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.close()
        except (OSError, ProtocolError):
            pass
        self._sock.close()


class ProtocolError(Exception):
    pass


class Cancelled(Exception):
    """The caller set the cancel event."""


class DownloadError(Exception):
    """The download stopped. ``files`` holds the status of each lap file. ``released`` is the result of the release."""

    def __init__(self, msg, files, released=False):
        super().__init__(msg)
        self.files = files
        self.released = released


# === Part 3: reassembly core + downloader ===================================
def credit_packet(seq2bit: int) -> bytes:
    """Build the 12-byte PC flow-control credit for 2-bit sequence 0..3."""
    return CREDIT_HEADER + bytes((CREDIT_SEQ_BYTES[seq2bit & 3],)) + b"\x00" * 7


def iter_data_pages(payloads):
    """Reassemble per spec Phase 3.3.

    ``payloads`` is an iterable of ECU page UDP payloads (each at least 4 bytes:
    the page header ``[ord][03][00][kind]``). Yield each data page's bytes
    (header stripped) ordered by ordinal within its group; groups come in
    arrival order. Trailer pages (kind 0x12) only delimit groups and are not
    channel bytes, so they are not yielded.
    """
    group = []  # (ordinal, data_bytes) for the current group
    for p in payloads:
        if len(p) < PAGE_HEADER_LEN:
            continue
        kind = p[3]
        if kind == PAGE_KIND_DATA:
            group.append((p[0], p[PAGE_HEADER_LEN:]))
        elif kind == PAGE_KIND_TRAILER:
            group.sort(key=lambda t: t[0])
            for _, d in group:
                yield d
            group = []
    if group:  # defensive: a capture cut mid-group still flushes its pages
        group.sort(key=lambda t: t[0])
        for _, d in group:
            yield d


class LapSelector:
    """WinTAX lap.bin structural selection (spec Phase 3.6; see module docstring).

    Keep full 1024-byte channel-data pages. Drop the single leading logger
    block-header page (the first data page whose body starts ``00 01 00 00``).
    Drop every shorter page (directory records, ``66 aa BD004`` checkpoint
    blocks, the final short group): those are logger metadata, not channel data.
    Stateful, so use one instance per stream.
    """

    def __init__(self):
        self._header_dropped = False

    def take(self, data: bytes) -> bool:
        if len(data) != LAP_PAGE_LEN:
            return False
        if not self._header_dropped and data[:4] == LAP_HEADER_SIG:
            self._header_dropped = True
            return False
        return True


def item_bytes(kind: int, ident: int) -> bytes:
    """Item of a request session: kind byte (table 2, file 1), 2 zero bytes, BE16 id, 3 zero bytes."""
    return bytes((kind, 0, 0)) + struct.pack(">H", ident) + b"\0\0\0"


def parse_directory(buf: bytes) -> list:
    """Return one dict per 400-byte lap record. Stop at the first block that is no record.

    The ECU fills the rest of the directory with 0xCD/0xCA blocks. A record holds the block range
    [start, end) of its file. "overwritten" is True when a later record has a range that overlaps:
    the logger memory is a ring, and the later file replaced blocks of this file.
    """
    recs = []
    for o in range(0, len(buf) - REC_LEN + 1, REC_LEN):
        r = buf[o:o + REC_LEN]
        if r[:4] != REC_MAGIC:
            break
        recs.append({"fid": struct.unpack_from("<H", r, 132)[0], "tableid": struct.unpack_from("<H", r, 124)[0],
                     "run": r[136], "lap": r[140], "laptime": int.from_bytes(r[152:155], "little"),
                     "start": int.from_bytes(r[260:263], "little"), "end": int.from_bytes(r[264:267], "little"),
                     "raw": r})
    for i, r in enumerate(recs):
        r["overwritten"] = any(q["start"] < r["end"] and r["start"] < q["end"] for q in recs[i + 1:])
    return recs


def cut_table(table: bytes) -> bytes:
    """Cut the table transfer to the length in its header (bytes 4..7, BE). 0xCA padding follows it.

    Raise ProtocolError when the length is less than the 8-byte header or more than the transfer.
    """
    cut = int.from_bytes(table[4:8], "big")
    if not 8 <= cut <= len(table):
        raise ProtocolError("The table header gives the length %d, but the transfer has %d bytes." % (cut, len(table)))
    return table[:cut]


def _drain_udp(sock):
    sock.settimeout(0)
    try:
        while True:
            sock.recv(2048)
    except (BlockingIOError, socket.timeout):
        pass


def _transfer(sock, addr, ctl, f, recv_timeout, max_idle, tick, cancel=None):
    """Run one transfer on the data socket and write the reassembled bytes to f.

    Send the first credit, then one credit per group. Stop after the group whose
    trailer has FLAG_LAST. Poll on the control session. The idle timeout is the
    backstop: re-send the credit, then give up. Return (bytes written, ended on flag).
    Raise ProtocolError when a group does not agree with its trailer. Raise Cancelled
    when the cancel event is set.
    """
    _drain_udp(sock)
    sock.settimeout(recv_timeout)
    sock.sendto(credit_packet(0), addr)
    seq, group, n, idle = 0, [], 0, 0
    next_poll = time.monotonic() + POLL_S
    while True:
        if cancel is not None and cancel.is_set():
            raise Cancelled("The download was cancelled.")
        if time.monotonic() >= next_poll:
            ctl.poll()
            next_poll = time.monotonic() + POLL_S
        try:
            pkt, src = sock.recvfrom(2048)
        except socket.timeout:
            idle += 1
            if idle >= max_idle:
                return n, False
            # Drop the partial group. If the ECU sends the group again, no page repeats.
            # If the ECU sends only the rest, the trailer check fails the transfer.
            group = []
            sock.sendto(credit_packet(seq), addr)
            continue
        if src != addr or len(pkt) < PAGE_HEADER_LEN:
            continue  # not a page from the download port of the ECU
        idle = 0
        kind = pkt[3]
        if kind == PAGE_KIND_DATA:
            group.append((pkt[0], pkt[PAGE_HEADER_LEN:]))
            if len(group) > MAX_GROUP_PAGES:
                raise ProtocolError("A page group has more than %d pages." % MAX_GROUP_PAGES)
        elif kind == PAGE_KIND_TRAILER:
            group.sort(key=lambda t: t[0])
            # The trailer holds the page count plus 1, the byte count (BE16) and the 2-bit sequence.
            if (len(pkt) < 7 or pkt[0] != len(group) + 1 or [o for o, _ in group] != list(range(1, len(group) + 1))
                    or sum(len(d) for _, d in group) != int.from_bytes(pkt[4:6], "big")
                    or pkt[6] & 0xc0 != seq << 6):
                raise ProtocolError("A page group does not agree with its trailer after %d bytes: "
                                    "a page is lost, repeated or out of sequence." % n)
            for _, d in group:
                f.write(d)
                n += len(d)
            group = []
            tick(n)
            if pkt[6] & FLAG_LAST:
                return n, True
            seq = (seq + 1) & 3
            sock.sendto(credit_packet(seq), addr)  # credit the next group


def download(ecu_ip: str, out_dir: str, on_file=None, recv_timeout: float = 2.0,
             max_idle: int = 5, cancel=None) -> dict:
    """Download every lap on the ECU into out_dir, as WinTAX does.

    One control session per transfer: directory, table, one per lap file. After the
    first session a release session always runs at the end, also after an error. Output:
    directory.bin and laps/<fid>_run<RR>_lap<LL>/{dltable.t04,lap.bin,lapheader.bin}.
    A file that a later file overwrote is not requested (status "skipped"). A lap file
    that fails gets the status "failed" and leaves no lap.bin. The next lap file follows.
    on_file(i, n, fid, bytes_so_far) reports progress from this thread. cancel is a
    threading.Event. When it is set, the download stops and the release session runs.
    Return {"files", "n_expected", "total_bytes", "directory_end_flag", "table_end_flag",
    "released"}. "files" has one entry per directory record: {fid, run, lap, status, bytes},
    plus "error" when the status is "failed" and "reason" when it is "skipped". The status
    "ok" means that the transfer ended on the end flag and passed every check.
    "n_expected" counts the records that are not skipped. "released" is True when the
    release session got its replies. Raise DownloadError when the directory or the table
    fails, or on cancel. The lap files that are complete stay on disk.
    """
    out = Path(out_dir)
    (out / "laps").mkdir(parents=True, exist_ok=True)  # before the first SET: a failure here leaves the ECU unchanged
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("", 0))  # the source port here becomes the ECU's return port
    addr = (ecu_ip, DOWNLOAD_PORT)
    info = {"files": [], "n_expected": 0, "total_bytes": 0, "directory_end_flag": False, "table_end_flag": False,
            "released": False}
    stage, cause = "directory", None
    try:
        def run(kind, item, path, fid=0, i=1, n_files=0):
            """One control session and one transfer into path. Return the byte count and the flag."""
            base = info["total_bytes"]
            tick = (lambda n: on_file(i, n_files, fid, base + n)) if on_file else (lambda n: None)
            with ControlSession(ecu_ip) as ctl:
                ctl.begin(kind, item)
                with open(path, "wb") as f:
                    n, flag = _transfer(sock, addr, ctl, f, recv_timeout, max_idle, tick, cancel)
                if n == 0:
                    raise ProtocolError("The ECU sent no data.")
                ctl.finish()
            info["total_bytes"] += n
            return n, flag

        _, info["directory_end_flag"] = run("dir", b"", out / "directory.bin")
        # ponytail: loads the directory, 914 KB on the live ECU. Stream it if it grows past MBs.
        recs = parse_directory((out / "directory.bin").read_bytes())
        if not recs:
            raise ProtocolError("The directory holds no lap record.")
        todo = sum(not r["overwritten"] for r in recs)
        info["n_expected"] = todo
        stage = "table"
        tmp = out / "table.tmp"
        _, info["table_end_flag"] = run("request", item_bytes(ITEM_TABLE, recs[0]["tableid"]), tmp, 0, 1, todo)
        table = tmp.read_bytes()  # ponytail: table is about 14 KB. Stream it if it grows past MBs.
        tmp.unlink()
        table = cut_table(table)
        i = 0
        for r in recs:
            entry = {"fid": r["fid"], "run": r["run"], "lap": r["lap"], "status": "skipped", "bytes": 0}
            info["files"].append(entry)
            if r["overwritten"]:
                entry["reason"] = "overwritten"
                continue
            i += 1
            stage = "file %d" % r["fid"]
            d = out / "laps" / ("%d_run%02d_lap%02d" % (r["fid"], r["run"], r["lap"]))
            part = d / "lap.bin.part"
            entry["status"] = "failed"
            try:
                d.mkdir(exist_ok=True)
                n, flag = run("request", item_bytes(ITEM_FILE, r["fid"]), part, r["fid"], i, todo)
                if not flag:
                    raise ProtocolError("The ECU stopped the transfer after %d bytes, before the end flag." % n)
                with open(part, "r+b") as f:
                    head = f.read(END_BLOCK_LEN)
                    # The first block header holds the start block of the file. The directory record holds it too.
                    if n < END_BLOCK_LEN or head[:7] != BLOCK_SIG or int.from_bytes(head[12:16], "little") != r["start"]:
                        raise ProtocolError("The data is not file %d: the first block header is %s."
                                            % (r["fid"], head.hex()))
                    f.seek(n - END_BLOCK_LEN)
                    if f.read(len(END_BLOCK_SIG)) == END_BLOCK_SIG:
                        f.truncate(n - END_BLOCK_LEN)
                (d / "dltable.t04").write_bytes(table)
                (d / "lapheader.bin").write_bytes(r["raw"])
                part.replace(d / "lap.bin")  # last: a lap.bin on disk is a complete lap
                entry.update(status="ok", bytes=n)
            except Cancelled:
                entry["error"] = "cancelled"
                raise
            except Exception as e:  # this lap failed: the next lap gets a new session
                entry["error"] = "%s: %s" % (type(e).__name__, e)
            finally:
                if entry["status"] != "ok":
                    part.unlink(missing_ok=True)
                    try:
                        d.rmdir()  # only an empty folder goes away
                    except OSError:
                        pass
    except Exception as e:
        cause = e
    finally:
        info["released"] = _release(ecu_ip)
        sock.close()
    if cause is not None:
        raise DownloadError("The download stopped at %s after %d of %d lap files (%s: %s)." % (
            stage, sum(f["status"] == "ok" for f in info["files"]), info["n_expected"], type(cause).__name__, cause),
            info["files"], info["released"]) from cause
    return info


def _release(ecu_ip) -> bool:
    """Run the release session. It lets the ECU return to logging. Return False when it fails."""
    try:
        with ControlSession(ecu_ip) as ctl:
            ctl.begin("release", port=0)
            ctl.finish()
        return True
    except Exception:
        return False


# === Part 4: offline validation =============================================
def iter_pcap_pages(pcap: str, ecu_ip: str, src_port: int = DOWNLOAD_PORT):
    """Stream ECU download-stream page payloads from a pcap via tshark.

    One UDP payload per yielded value, in capture (frame) order. Streamed, so a
    multi-GB capture never loads into memory.
    """
    cmd = ["tshark", "-r", pcap,
           "-Y", "udp.srcport==%d && ip.src==%s" % (src_port, ecu_ip),
           "-T", "fields", "-e", "udp.payload"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=1 << 20,
                            text=True)
    try:
        for line in proc.stdout:
            line = line.strip()
            if line:
                yield bytes.fromhex(line)
    finally:
        proc.stdout.close()
        if proc.wait() != 0:
            raise RuntimeError("tshark failed on %s" % pcap)


def _sha256_file(path: str) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def validate_offline(pcap: str, expected: str,
                     ecu_ip: str = ECU_IP_DEFAULT) -> bool:
    """Reassemble the captured stream and compare lap.bin to the stored artifact.

    Print the raw-blob and lap.bin sizes and sha256, then PASS or FAIL. Return
    True on a byte-identical match. One streaming pass over the capture feeds
    both the raw-blob hash and the lap.bin selection.
    """
    raw = hashlib.sha256()
    lap = hashlib.sha256()
    raw_len = lap_len = raw_pages = lap_pages = 0
    selector = LapSelector()
    for d in iter_data_pages(iter_pcap_pages(pcap, ecu_ip)):
        raw.update(d)
        raw_len += len(d)
        raw_pages += 1
        if selector.take(d):
            lap.update(d)
            lap_len += len(d)
            lap_pages += 1

    exp_size, exp_sha = _sha256_file(expected)
    lap_sha = lap.hexdigest()
    ok = (lap_len == exp_size and lap_sha == exp_sha)

    print("raw reassembly (every data page, spec Phase 3.3):")
    print("  pages %d  bytes %d  sha256 %s" % (raw_pages, raw_len, raw.hexdigest()))
    print("lap.bin extract (1024-byte channel pages minus leading header):")
    print("  pages %d  bytes %d  sha256 %s" % (lap_pages, lap_len, lap_sha))
    print("expected run713_download_plaintext.bin:")
    print("  bytes %d  sha256 %s" % (exp_size, exp_sha))
    print("PASS" if ok else "FAIL")
    return ok


# === self-checks (pin the framing against the spec's OBSERVED bytes) ========
def _selftest():
    # Beacon round-trip (spec Phase 0.1 fields).
    b = (BEACON_MAGIC + struct.pack(">I", BEACON_BODY_LEN)
         + bytes.fromhex("0003020005000051")
         + socket.inet_aton("192.168.111.254") + socket.inet_aton("255.255.255.0")
         + b"SRG_927".ljust(32, b"\x00") + b"F4_106".ljust(32, b"\x00")
         + b"(ABS=3012,TrigOut)".ljust(32, b"\x00"))
    assert len(b) == BEACON_LEN
    bc = parse_beacon(b)
    assert bc.ip == "192.168.111.254" and bc.name == "SRG_927"
    assert bc.alias == "F4_106" and bc.state == "(ABS=3012,TrigOut)"

    # Control frames against the Phase 2.2 trigger-session bytes.
    assert build_frame(OP_OPEN, TAG_REQ) == bytes.fromhex("1001012200000000")
    assert build_frame(OP_SET, TAG_REQ, SET_BODY) == bytes.fromhex(
        "100102220000000c040000000000000000001388")
    assert build_frame(OP_GET, TAG_REQ, GET_PORT_BODY) == bytes.fromhex(
        "100103220000000c040000080400e2009c400000")
    assert parse_frame(bytes.fromhex("100105000000000810010122"
                                     "00000000"))[0] == OP_ACK

    # Credit packets (spec Phase 4).
    assert credit_packet(0) == bytes.fromhex("000303f22000000000000000")
    assert credit_packet(1) == bytes.fromhex("000303f26000000000000000")
    assert credit_packet(3) == bytes.fromhex("000303f2e000000000000000")

    # Reassembly core: two tiny groups, out-of-order ordinals, trailer dropped.
    pages = [b"\x02\x03\x00\x11BB", b"\x01\x03\x00\x11AA",
             b"\x03\x03\x00\x12____",            # trailer
             b"\x01\x03\x00\x11CC", b"\x02\x03\x00\x12__"]
    assert list(iter_data_pages(pages)) == [b"AA", b"BB", b"CC"]

    # LapSelector drops the leading header and short pages only.
    sel = LapSelector()
    assert sel.take(LAP_HEADER_SIG + b"\x00" * 1020) is False  # leading header
    assert sel.take(b"\xff" * 1024) is True                     # channel page
    assert sel.take(LAP_HEADER_SIG + b"\x00" * 1020) is True    # later header kept
    assert sel.take(b"\x00" * 400) is False                     # directory record


if __name__ == "__main__":
    _selftest()
    pcap = sys.argv[1] if len(sys.argv) > 1 else PCAP_DEFAULT
    expected = sys.argv[2] if len(sys.argv) > 2 else EXPECTED_DEFAULT
    sys.exit(0 if validate_offline(pcap, os.path.abspath(expected)) else 1)
