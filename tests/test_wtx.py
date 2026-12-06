#!/usr/bin/env python3
"""Offline checks of the wtx tool. They need no ECU. The capture check needs tshark, the pcap and the archive.

1. Every control frame the client sends equals the PC->ECU line in the Phase 2.2 block of
   docs/WIRE_PROTOCOL.md. The client accepts the ECU->PC replies of that block.
2. download() runs against a stand-in ECU on loopback. One control session runs per transfer
   (directory, table, each lap file) and a release session runs last. The output tree holds the
   files that WinTAX stores. Credits stop at the end flag. A lap file with a fault (lost page,
   repeated page, wrong sequence, silence, wrong file) gets the status "failed", leaves no lap.bin
   and does not stop the next lap file. An overwritten file is not requested. A cancel, a bad table
   and a failed release give the documented result. A page from another source is ignored.
3. The capture check runs the transfer code of the client over the reference pcap: 24 transfers pass
   the group checks. The client builds the control frames of the 25 sessions that WinTAX ran. The
   file transfers give the stored lap.bin, lapheader.bin and dltable.t04 of every lap that the
   archive holds. It prints SKIP when the pcap or tshark is missing.
4. decrypt, decode and batch refuse an output folder inside the data folder. That includes the
   default ./out when the working folder is the lap folder.

Run with: python3 -I tests/test_wtx.py
"""
import io
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import decrypt_ztx  # noqa: E402
import wtx  # noqa: E402
import wtx_client as c  # noqa: E402
import wtx_decode  # noqa: E402

# Spec lines like "f85  6.6268  PC->ECU  open    10 01 01 22 00 00 00 00" become {85: bytes}.
DOC = {int(n): bytes.fromhex(h.replace(" ", "")) for n, h in re.findall(
    r"^f(\d+)\s+[\d.]+\s+(?:PC->ECU|ECU->PC)\s+\S+\s+([0-9a-f ]+?)\s*$",
    (ROOT / "docs" / "WIRE_PROTOCOL.md").read_text(), re.M)}
OPEN, SET, VERSION, PORT, CLOSE = 85, 87, 89, 91, 153           # the PC->ECU frames the client sends
ACK = {OPEN: 86, SET: 88, VERSION: 90, PORT: 92, CLOSE: 154}    # the ECU->PC reply to each
assert set(ACK) | set(ACK.values()) <= DOC.keys(), "Phase 2.2 block not found in docs/WIRE_PROTOCOL.md"

# Control frames of the capture (OBSERVED, frames 151, 228, 229, 257, 18010 and 147245).
F = bytes.fromhex
GET_END = F("100103220000000c0400000802030000160a0606")
GET_POLL = F("100103220000000c0400000810030000160a0000")
GET_PORT_REQ = F("100103220000000c040000080400e4009c400000")
GET_PORT_REL = F("100103220000000c040000080400e60000000000")
GET_REQUEST = F("100103220000000c040000080601000500000005")
ITEM_TABLE_1329 = F("100103220000000c040000280200000531000000")
ITEM_FILE_2991 = F("100103220000000c040000280100000baf000000")
PCAP = Path(c.PCAP_DEFAULT)
ZTX_DIR = Path(wtx_decode.TEST_ZTX).parents[1]  # Run_713_R1_047


REPLY_CODE = {0x01: 0x07, 0x02: 0x08, 0x04: 0x09, 0x06: 0x0b, 0x10: 0x11}  # byte 4 of a get -> byte 4 of its reply (capture)
POLL_REPLY = F("100103220000000c1100000811030000160a0000")  # the capture has this reply to each poll


def ecu_reply(frame):
    """Return the ECU reply to a control frame, or None. The replies of a request session follow the capture."""
    op, body = frame[2], frame[8:]
    if op in (c.OP_OPEN, c.OP_SET, c.OP_CLOSE):
        return F("1001050000000008") + frame[:8]
    if body[4:6] == b"\x04\x00" and body[6] == 0xe4:  # port get of a request session: no reply
        return None
    if body[:4] == F("04000028"):  # item get: no reply
        return None
    return frame[:8] + b"\x11" + body[1:4] + bytes((REPLY_CODE[body[4]],)) + body[5:]


class EchoSock:
    """Stand-in socket for ControlSession: record the frames, answer like the ECU."""

    def __init__(self):
        self.sent, self.replies = [], []

    def sendto(self, frame, addr):
        self.sent.append(frame)
        r = ecu_reply(frame)
        if r is not None:
            self.replies.append(r)

    def recvfrom(self, n):
        if not self.replies:
            raise BlockingIOError
        return self.replies.pop(0), None

    def settimeout(self, t):
        pass

    def close(self):
        pass


def session_frames(kind, item=b"", port=c.DOWNLOAD_PORT):
    """Return the frames the client sends for one session: begin, end get, close."""
    s = c.ControlSession("127.0.0.1")
    s._sock.close()
    s._sock = EchoSock()
    s.begin(kind, item, port)
    s.finish()
    s.close()
    return s._sock.sent


def test_control_frames():
    sent = session_frames("dir")
    assert sent[:4] == [DOC[n] for n in (OPEN, SET, VERSION, PORT)] and sent[-1] == DOC[CLOSE]
    assert sent[4] == GET_END and len(sent) == 6
    assert int.from_bytes(c.SET_BODY[-2:], "big") == 5000
    req = session_frames("request", c.item_bytes(c.ITEM_TABLE, 1329))
    assert req[3:6] == [GET_PORT_REQ, ITEM_TABLE_1329, GET_REQUEST] and req[6:] == [GET_END, DOC[CLOSE]], req
    assert session_frames("request", c.item_bytes(c.ITEM_FILE, 2991))[4] == ITEM_FILE_2991
    assert session_frames("release", port=0)[3] == GET_PORT_REL
    assert ecu_reply(GET_POLL) == POLL_REPLY
    # A late poll reply waits in the socket. The end get skips it, so the close gets its own ack.
    s = c.ControlSession("127.0.0.1")
    s._sock.close()
    s._sock = EchoSock()
    s._sock.replies += [POLL_REPLY, POLL_REPLY]
    assert s.get(c.GET_END_BODY) == ecu_reply(GET_END)[8:]
    s.close()  # raises ProtocolError on a reply that is not its ack
    print("PASS  control frames equal the Phase 2.2 templates and the capture, a late poll reply is skipped")


# --- stand-in ECU on loopback --------------------------------------------------------------------
PAGE, PER_GROUP = 100, 3


def record(fid, run, lap, start, end):
    r = bytearray(bytes((fid & 0xff,)) * c.REC_LEN)
    r[:4] = c.REC_MAGIC
    struct.pack_into("<H", r, 124, 1)        # table id
    struct.pack_into("<H", r, 132, fid)
    r[136], r[140] = run, lap
    r[152:155] = (123456).to_bytes(3, "little")
    struct.pack_into("<II", r, 260, start, end)  # block range of the file
    return bytes(r)


def lap_data(fid, start, n):
    """Return a lap file: the first block header (signature, start block at offset 12), n bytes, the end block."""
    head = c.BLOCK_SIG + b"\x10" + struct.pack("<II", fid, start) + bytes(16)
    return head + bytes((fid,)) * n + c.END_BLOCK_SIG + b"\xff" * 24


START = {11: 100, 12: 200, 13: 300}  # start block of each file. Each file has 100 blocks.
RECS = [record(11, 1, 1, 100, 200), record(12, 1, 2, 200, 300), record(13, 2, 1, 300, 400)]
DIRECTORY = b"".join(RECS) + b"\xcd" * c.REC_LEN                         # an empty slot ends the list
TABLE_BODY = b"\x8c\x7e\x00\x0e\x00\x00\x00\xc8" + bytes(range(192))  # header holds the length 200
TABLE = TABLE_BODY + b"\xca" * 56
LAP = {fid: lap_data(fid, START[fid], n) for fid, n in ((11, 650), (12, 300), (13, 1000))}
LAP_BIN = {fid: data[:-c.END_BLOCK_LEN] for fid, data in LAP.items()}   # the end block is not in lap.bin
LAP_DIRS = {11: "11_run01_lap01", 12: "12_run01_lap02", 13: "13_run02_lap01"}


def groups_of(data):
    """Split data into groups of pages. The trailer of the last group has the end flag."""
    pages = [data[i:i + PAGE] for i in range(0, len(data), PAGE)]
    chunks = [pages[i:i + PER_GROUP] for i in range(0, len(pages), PER_GROUP)]
    out = []
    for k, ch in enumerate(chunks):
        flag = ((k & 3) << 6) | (c.FLAG_LAST if k == len(chunks) - 1 else 0)
        pk = [bytes((i + 1, 3, 0, 0x11)) + p for i, p in enumerate(ch)][::-1]  # pages out of order
        pk.append(bytes((len(ch) + 1, 3, 0, 0x12)) + struct.pack(">H", sum(map(len, ch))) + bytes((flag,)) + bytes(5))
        out.append(pk)
    return out


class StandInEcu(threading.Thread):
    """Serve the directory, the table and the lap files on loopback. Log every control frame and credit.

    faults gives one fault for a transfer, {what: kind}:
    silent   no page at all                      drop     the first group loses a page
    dup      the first group repeats a page      seq      the second trailer has the wrong sequence
    stall    silence after the first group       wrongid  the first block header names another start block
    foreign  a page from another UDP port comes before each group (the client must ignore it)
    release=False makes the ECU answer the port get of the release session with an ack, which is no get reply.
    """

    def __init__(self, faults=None, delay=0.0, directory=DIRECTORY, table=TABLE, release=True):
        super().__init__()
        self.ctl, self.dat = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
        for s in (self.ctl, self.dat):
            s.bind(("127.0.0.1", 0))
        self.faults, self.delay, self.directory, self.table, self.release = faults or {}, delay, directory, table, release
        self.sessions = {}   # control source port -> frames, in order of the first frame
        self.credits = []    # (what the transfer serves, credit packet)
        self.extra = 0       # credits after the last group
        self.item, self.pending, self.queue, self.serving = None, None, [], None

    def serve(self, what, data):
        self.pending = what
        fault = self.faults.get(what)
        if fault == "wrongid":
            data = data[:12] + struct.pack("<I", 999) + data[16:]
        q = self.queue = [] if fault == "silent" else groups_of(data)
        if fault == "drop":
            del q[0][0]
        elif fault == "dup":
            q[0].insert(0, q[0][0])
        elif fault == "seq":
            q[1][-1] = q[1][-1][:6] + bytes((q[1][-1][6] ^ 0x40,)) + q[1][-1][7:]
        elif fault == "stall":
            del q[1:]

    def run(self):
        while True:
            ready = select.select([self.ctl, self.dat], [], [], 1.0)[0]
            if not ready:
                return  # the client is done
            for s in ready:
                pkt, peer = s.recvfrom(2048)
                if s is self.ctl:
                    self.on_control(pkt, peer)
                else:
                    self.on_credit(pkt, peer)

    def on_control(self, pkt, peer):
        self.sessions.setdefault(peer[1], []).append(pkt)
        body = pkt[8:]
        r = ecu_reply(pkt)
        if pkt[2] == c.OP_GET:
            if body[:4] == F("04000028"):
                self.item = (body[4], struct.unpack(">H", body[7:9])[0])
            elif body[4:6] == b"\x06\x01":
                kind, ident = self.item
                self.serve(("table", ident) if kind == c.ITEM_TABLE else ident,
                           self.table if kind == c.ITEM_TABLE else LAP[ident])
            elif body[4:7] == F("0400e2"):
                self.serve("dir", self.directory)
            elif body[4:7] == F("0400e6") and not self.release:
                r = F("1001050000000008") + pkt[:8]
        if r is not None:
            self.ctl.sendto(r, peer)

    def on_credit(self, pkt, peer):
        if self.pending is not None:
            self.serving, self.pending = self.pending, None
        self.credits.append((self.serving, pkt))
        if not self.queue:
            if self.serving not in self.faults:
                self.extra += 1
            return
        time.sleep(self.delay)
        if self.faults.get(self.serving) == "foreign":
            self.ctl.sendto(bytes((1, 3, 0, 0x11)) + b"not from the download port", peer)
        for p in self.queue.pop(0):
            self.dat.sendto(p, peer)


def run_download(ecu, out, **kw):
    saved = c.CONTROL_PORT, c.DOWNLOAD_PORT, c.POLL_S
    c.CONTROL_PORT, c.DOWNLOAD_PORT, c.POLL_S = ecu.ctl.getsockname()[1], ecu.dat.getsockname()[1], 0.04
    ecu.start()
    try:
        return c.download("127.0.0.1", str(out), recv_timeout=0.2, max_idle=2, **kw)
    finally:
        c.CONTROL_PORT, c.DOWNLOAD_PORT, c.POLL_S = saved
        ecu.join()
        ecu.ctl.close()
        ecu.dat.close()


def strip_polls(frames):
    return [f for f in frames if f != GET_POLL]


def sessions_of(ecu):
    return [strip_polls(v) for v in ecu.sessions.values()]


def status_of(files):
    return [(f["fid"], f["status"]) for f in files]


def test_download_loopback():
    ecu = StandInEcu(delay=0.02, faults={12: "foreign"})  # The page from another port changes nothing.
    seen = []
    with tempfile.TemporaryDirectory() as d:
        info = run_download(ecu, Path(d) / "out", on_file=lambda *a: seen.append(a))
        out = Path(d) / "out"
        assert (out / "directory.bin").read_bytes() == DIRECTORY
        assert sorted(p.name for p in out.iterdir()) == ["directory.bin", "laps"], list(out.iterdir())
        names = sorted(p.name for p in (out / "laps").iterdir())
        assert names == sorted(LAP_DIRS.values()), names
        for fid, rec in zip((11, 12, 13), RECS):
            lapdir = out / "laps" / LAP_DIRS[fid]
            assert sorted(p.name for p in lapdir.iterdir()) == ["dltable.t04", "lap.bin", "lapheader.bin"]
            assert (lapdir / "lap.bin").read_bytes() == LAP_BIN[fid]              # end block stripped
            assert (lapdir / "lapheader.bin").read_bytes() == rec
            assert (lapdir / "dltable.t04").read_bytes() == TABLE_BODY            # padding cut by the header length
    assert info["files"] == [{"fid": fid, "run": run, "lap": lap, "status": "ok", "bytes": len(LAP[fid])}
                             for fid, run, lap in ((11, 1, 1), (12, 1, 2), (13, 2, 1))], info
    assert info["n_expected"] == 3 and info["directory_end_flag"] and info["table_end_flag"] and info["released"]
    assert info["total_bytes"] == len(DIRECTORY) + len(TABLE) + sum(map(len, LAP.values())), info
    assert seen and seen[-1][:3] == (3, 3, 13) and seen[-1][3] == info["total_bytes"], seen[-1]
    # Control frames: one session per transfer, the release session last.
    sess = sessions_of(ecu)
    assert len(sess) == 6, len(sess)
    assert sess[0] == session_frames("dir")
    assert sess[1] == session_frames("request", c.item_bytes(c.ITEM_TABLE, 1))
    for got, fid in zip(sess[2:5], (11, 12, 13)):
        assert got == session_frames("request", c.item_bytes(c.ITEM_FILE, fid)), fid
    assert sess[5] == session_frames("release", port=0) and sess[5][3] == GET_PORT_REL
    polls = [i for i, f in enumerate(list(ecu.sessions.values())[2]) if f == GET_POLL]
    assert polls and all(5 <= i for i in polls), polls  # polls sit after the request get, before the end get
    # Credits: one per group, 0x20/0x60/0xa0/0xe0 in turn, and none after the flag.
    assert ecu.extra == 0
    for what, data in (("dir", DIRECTORY), (("table", 1), TABLE), (11, LAP[11]), (12, LAP[12]), (13, LAP[13])):
        got = [p for w, p in ecu.credits if w == what]
        assert got == [c.credit_packet(i) for i in range(len(groups_of(data)))], what
    print("PASS  download() runs one session per transfer, strips the end block, releases last, "
          "ignores a page from another port")


def test_download_fail_soft():
    """A fault in file 12 fails that file only. Files 11 and 13 are complete and the release session runs."""
    words = {"silent": "no data", "drop": "trailer", "dup": "trailer", "seq": "trailer", "stall": "end flag",
             "wrongid": "not file 12"}
    for fault, word in words.items():
        ecu = StandInEcu(faults={12: fault})
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            info = run_download(ecu, out)
            assert status_of(info["files"]) == [(11, "ok"), (12, "failed"), (13, "ok")], (fault, info["files"])
            assert word in info["files"][1]["error"], (fault, info["files"][1])
            assert info["n_expected"] == 3 and info["released"], (fault, info)
            assert sorted(p.name for p in (out / "laps").iterdir()) == [LAP_DIRS[11], LAP_DIRS[13]], fault
            assert not list(out.rglob("*.part")), fault  # no partial file stays
            for fid in (11, 13):
                assert (out / "laps" / LAP_DIRS[fid] / "lap.bin").read_bytes() == LAP_BIN[fid], (fault, fid)
        sess = sessions_of(ecu)
        assert len(sess) == 6 and sess[-1] == session_frames("release", port=0), (fault, len(sess))  # 13 got a session
    print("PASS  a lap file with a fault (%s) fails alone: no lap.bin, the next file follows, release last"
          % ", ".join(words))


def test_download_skips_overwritten():
    # File 11 had blocks 250..350. The later files 12 and 13 use those blocks now, so file 11 is overwritten.
    directory = b"".join((record(11, 1, 1, 250, 350), RECS[1], RECS[2])) + b"\xcd" * c.REC_LEN
    assert [r["overwritten"] for r in c.parse_directory(directory)] == [True, False, False]
    assert not any(r["overwritten"] for r in c.parse_directory(DIRECTORY))  # ranges that touch do not overlap
    ecu = StandInEcu(directory=directory)
    seen = []
    with tempfile.TemporaryDirectory() as d:
        info = run_download(ecu, Path(d) / "out", on_file=lambda *a: seen.append(a))
        assert sorted(p.name for p in (Path(d) / "out" / "laps").iterdir()) == [LAP_DIRS[12], LAP_DIRS[13]]
    assert status_of(info["files"]) == [(11, "skipped"), (12, "ok"), (13, "ok")], info["files"]
    assert info["files"][0]["reason"] == "overwritten" and info["n_expected"] == 2, info
    assert seen[-1][:3] == (2, 2, 13), seen[-1]  # progress counts the requested files only
    sess = sessions_of(ecu)
    assert len(sess) == 5, len(sess)  # dir, table, 12, 13, release: no session for 11
    assert not any(c.item_bytes(c.ITEM_FILE, 11) in f for s in sess for f in s)
    print("PASS  a file that a later file overwrote is not requested and has the status skipped")


def test_download_cancel():
    ecu = StandInEcu(delay=0.02)
    cancel = threading.Event()
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "out"
        try:
            run_download(ecu, out, cancel=cancel, on_file=lambda i, n, fid, total: fid == 12 and cancel.set())
        except c.DownloadError as e:
            err = e
        else:
            raise AssertionError("no error")
        assert isinstance(err.__cause__, c.Cancelled) and "file 12" in str(err) and "1 of 3" in str(err), str(err)
        assert status_of(err.files) == [(11, "ok"), (12, "failed")] and err.released is True, err.files
        assert err.files[1]["error"] == "cancelled", err.files
        assert sorted(p.name for p in (out / "laps").iterdir()) == [LAP_DIRS[11]]
    sess = sessions_of(ecu)
    assert len(sess) == 5 and sess[-1] == session_frames("release", port=0), len(sess)  # dir, table, 11, 12, release
    print("PASS  a cancel stops the download and the release session still runs")


def test_download_release_failure():
    ecu = StandInEcu(release=False)
    with tempfile.TemporaryDirectory() as d:
        info = run_download(ecu, Path(d) / "out")
    assert status_of(info["files"]) == [(11, "ok"), (12, "ok"), (13, "ok")] and info["released"] is False, info
    print("PASS  a failed release session gives released False")


def test_download_bad_table():
    for cut in (7, len(TABLE) + 1):  # less than the header, more than the transfer
        table = TABLE[:4] + struct.pack(">I", cut) + TABLE[8:]
        try:
            c.cut_table(table)
        except c.ProtocolError:
            continue
        raise AssertionError(cut)
    assert c.cut_table(TABLE) == TABLE_BODY and c.cut_table(TABLE[:4] + struct.pack(">I", 8) + TABLE[8:]) == TABLE[:7] + b"\x08"
    ecu = StandInEcu(table=TABLE[:4] + struct.pack(">I", 7) + TABLE[8:])
    with tempfile.TemporaryDirectory() as d:
        try:
            run_download(ecu, Path(d) / "out")
        except c.DownloadError as e:
            assert "stopped at table" in str(e) and e.files == [] and e.released is True, str(e)
        else:
            raise AssertionError("no error")
    sess = sessions_of(ecu)
    assert len(sess) == 3 and sess[-1] == session_frames("release", port=0), len(sess)  # dir, table, release
    print("PASS  a table with a bad length stops the download, the release session runs")


def test_download_no_folder():
    """The output folder cannot be made. The call fails before the first control frame: the ECU is not armed."""
    ecu = StandInEcu()
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "out").write_text("a file, not a folder")
        try:
            run_download(ecu, Path(d) / "out")
        except OSError:
            pass
        else:
            raise AssertionError("no error")
    assert ecu.sessions == {} and ecu.credits == [], ecu.sessions
    print("PASS  a missing output folder stops the download before the first SET")


def test_transfer_group_checks():
    """Each trailer check of _transfer stops a bad group. A group with no trailer stays bounded."""
    addr = ("ecu", 1)

    def page(ordinal, data=b"abcd"):
        return bytes((ordinal, 3, 0, 0x11)) + data

    def trailer(pages, size, flag=c.FLAG_LAST):
        return bytes((pages + 1, 3, 0, 0x12)) + struct.pack(">H", size) + bytes((flag,)) + bytes(5)

    def run(pkts, max_idle=1):
        sock, f = mock.Mock(), io.BytesIO()
        sock.recv.side_effect = BlockingIOError
        sock.recvfrom.side_effect = [p if p is socket.timeout else (p, addr) for p in pkts] + [socket.timeout]
        return c._transfer(sock, addr, mock.Mock(), f, 0.1, max_idle, lambda n: None), f.getvalue(), sock

    assert run([page(2, b"cd"), page(1, b"ab"), trailer(2, 4)])[:2] == ((4, True), b"abcd")
    bad = {"ordinals": [page(1), page(1), page(3), trailer(3, 12)],
           "byte count": [page(1), page(2, b"abc"), trailer(2, 8)],
           "page count": [page(1), page(2), trailer(3, 8)],
           "sequence": [page(1), trailer(1, 4, 0x40 | c.FLAG_LAST)],
           "short trailer": [page(1), trailer(1, 4)[:6]],
           "no trailer": [page(1)] * (c.MAX_GROUP_PAGES + 2)}
    for name, pkts in bad.items():
        try:
            run(pkts)
        except c.ProtocolError:
            continue
        raise AssertionError(name)
    # Silence after one page: the client sends the credit again and drops the partial group.
    # The ECU then sends the full group. No page is written twice.
    (n, flag), data, sock = run([page(1), socket.timeout, page(1), page(2, b"efgh"), trailer(2, 8)], max_idle=2)
    assert (n, flag, data) == (8, True, b"abcdefgh"), (n, flag, data)
    assert [call.args[0] for call in sock.sendto.call_args_list] == [c.credit_packet(0)] * 2
    print("PASS  each trailer check stops a bad group, a group of more than %d pages stops the transfer"
          % c.MAX_GROUP_PAGES)


# --- capture check ---------------------------------------------------------------------------------
class CaptureSock:
    """Stand-in data socket for _transfer. recvfrom gives the next ECU page of the capture.

    It reads the tshark lines one at a time, so the 100 MB capture stays out of memory.
    The PC control frames that pass go to self.sessions, one list per control session.
    """

    addr = ("capture", c.DOWNLOAD_PORT)

    def __init__(self, lines):
        self.lines, self.sessions = lines, []

    def recvfrom(self, n):
        for line in self.lines:
            port, _, hexs = line.rstrip("\n").partition("\t")
            if not hexs:
                continue
            pkt = bytes.fromhex(hexs)
            if port == "40000":
                return pkt, self.addr
            if pkt[:8] == F("1001012200000000"):
                self.sessions.append([])
            self.sessions[-1].append(pkt)
        raise socket.timeout  # the capture ended

    def recv(self, n):
        raise BlockingIOError  # no old page waits

    def sendto(self, pkt, addr):
        pass

    def settimeout(self, t):
        pass


def test_capture():
    if not PCAP.is_file() or not shutil.which("tshark"):
        print("SKIP  capture check: pcap or tshark missing")
        return
    cmd = ["tshark", "-r", str(PCAP), "-Y", "udp.dstport==30000 || udp.srcport==40000", "-T", "fields",
           "-e", "udp.srcport", "-e", "udp.payload"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1 << 20)
    sock = CaptureSock(proc.stdout)

    def transfer():
        """Run the transfer code of the client over the next transfer of the capture. It checks every group."""
        f = io.BytesIO()
        n, flag = c._transfer(sock, sock.addr, mock.Mock(), f, 0, 1, lambda n: None)
        assert n and flag, "a transfer of the capture did not end on the end flag"
        return f.getvalue()

    try:
        recs = c.parse_directory(transfer())
        table = c.cut_table(transfer())
        todo = [r for r in recs if not r["overwritten"]]
        assert len(recs) == 32 and recs[0]["tableid"] == 1329
        # The skip rule keeps 2988 and 2991..3012. WinTAX did not request 2988: the cause is not known.
        assert [r["fid"] for r in todo] == [2988] + list(range(2991, 3013)), [r["fid"] for r in todo]
        files = todo[1:]  # the 22 files that WinTAX requested
        # Files: wire to lap.bin, lapheader.bin and dltable.t04, against the stored archive.
        matched = 0
        for r in files:
            raw = transfer()
            # The lap id check of download(): signature, then the start block of the directory record.
            assert raw[:7] == c.BLOCK_SIG and int.from_bytes(raw[12:16], "little") == r["start"], r["fid"]
            assert raw[-c.END_BLOCK_LEN:].startswith(c.END_BLOCK_SIG), r["fid"]
            stored = sorted(ZTX_DIR.glob("Lap_%08d_*/cableData.ztx" % r["fid"]))
            if not stored:
                continue
            m = wtx_decode.load_members(stored[0])
            assert raw[:-c.END_BLOCK_LEN] == m["lap.bin"], r["fid"]
            assert r["raw"] == m["lapheader.bin"] and table == m["dltable.t04"], r["fid"]
            matched += 1
        try:  # Read the rest of the capture: the end of the last file session and the release session.
            sock.recvfrom(0)
        except socket.timeout:
            pass
        else:
            raise AssertionError("the capture has a data page after the last file")
    finally:
        proc.stdout.close()
        rc = proc.wait()
    assert rc == 0, "tshark failed"
    # Control frames: the client builds what WinTAX sent, apart from the polls.
    sess = sock.sessions
    assert len(sess) == 25, len(sess)
    kinds = [("dir", b"", 40000), ("request", c.item_bytes(c.ITEM_TABLE, 1329), 40000)]
    kinds += [("request", c.item_bytes(c.ITEM_FILE, r["fid"]), 40000) for r in files] + [("release", b"", 0)]
    for i, (frames, (kind, item, port)) in enumerate(zip(sess, kinds)):
        assert strip_polls(frames) == session_frames(kind, item, port), i
    print("PASS  capture: 24 transfers pass the group checks, 25 sessions have the client frames, "
          "%d of 22 files equal the stored archive" % matched)
    if not matched:
        print("SKIP  archive laps missing under %s" % ZTX_DIR)


def test_outdir_guard():
    def refused(argv):
        try:
            wtx.main(argv)
        except SystemExit as e:
            return str(e.code).startswith("ERROR: the output folder")
        return False

    here = Path.cwd()
    with tempfile.TemporaryDirectory() as d:
        d = Path(d).resolve()
        data, lap, work = d / "data", d / "data" / "Lap_1", d / "work"
        lap.mkdir(parents=True)
        work.mkdir()
        ztx = str(lap / "cableData.ztx")  # absent on purpose: the guard must fire before any read
        for cmd in ("decode", "decrypt"):
            assert refused([cmd, ztx, str(lap)]) and refused([cmd, ztx, str(lap / "a" / "b")])
        assert refused(["batch", str(data), str(data / "out")]) and refused(["batch", str(data), str(data)])
        assert refused(["batch", str(data), str(lap / ".." / "o")])  # dotdot does not hide it
        try:
            os.chdir(lap)
            assert refused(["decode", "cableData.ztx"]) and refused(["decrypt", "cableData.ztx"])  # default ./out
        finally:
            os.chdir(here)
        assert sorted(p.name for p in d.rglob("*")) == ["Lap_1", "data", "work"]  # nothing was written
        assert wtx.outdir_for(str(work / "o"), lap) == work / "o"
        assert decrypt_ztx._dst(work, "lap.bin") == work / "lap.bin"
        for name in ("../x", "a/../../x", "/tmp/x"):  # A member name must not leave the output folder.
            try:
                decrypt_ztx._dst(work, name)
            except ValueError:
                continue
            raise AssertionError(name)
        try:
            os.chdir(work)
            assert wtx.outdir_for(None, lap) == work / "out"  # the default is <cwd>/out
        finally:
            os.chdir(here)
    print("PASS  decrypt, decode and batch refuse an output folder inside the data")


if __name__ == "__main__":
    test_control_frames()
    test_download_loopback()
    test_download_fail_soft()
    test_download_skips_overwritten()
    test_download_cancel()
    test_download_release_failure()
    test_download_bad_table()
    test_download_no_folder()
    test_transfer_group_checks()
    test_capture()
    test_outdir_guard()
