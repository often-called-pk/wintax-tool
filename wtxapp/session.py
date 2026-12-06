"""This module holds the headless session for one WinTAX download and decode run.

Each RunSession writes a DEBUG log and a metrics file under its output folder.
The GUI calls this class. The module imports no GUI toolkit.
This module reuses the protocol and decode code in src/ without change.
"""
import contextlib
import io
import json
import logging
import platform
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

# python -I does not add the script folder to sys.path. Add the sibling src/ folder.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import decrypt_ztx  # noqa: E402
import wtx_client  # noqa: E402
import wtx_decode  # noqa: E402

from . import __version__  # noqa: E402

# ponytail: a sample blob is 90 MB and the size is unknown before the SET. Raise the floor if blobs grow.
MIN_FREE_BYTES = 1 << 30
# The results zip holds only files with these names. A file that a user put in these folders stays out.
ZIP_GLOBS = ("logs/wtx_*.log", "logs/run_*.json", "download/*/directory.bin",
             "download/*/laps/*/lap.bin", "download/*/laps/*/lapheader.bin", "download/*/laps/*/dltable.t04",
             "decoded/**/summary.csv")
# The hint after a failed download. The cause comes from the exception.
DOWNLOAD_HINT = "Check the cable, the ECU IP and the ECU power. Close WinTAX if it runs."


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def _safe(text):
    """Return text that is safe in a file name. The IP field and the beacon are not trusted."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


class _OneLine(logging.Formatter):
    """Write each record on one line. Newlines in a traceback become a vertical bar."""

    def format(self, record):
        return super().format(record).replace("\n", " | ")


class _Forward(logging.Handler):
    """Pass each record to a callback as a log event."""

    def __init__(self, fn):
        super().__init__(logging.DEBUG)
        self.fn = fn

    def emit(self, record):
        self.fn({"type": "log", "msg": self.format(record), "level": record.levelname})


def _lap_jobs(folder, out):
    """Return (input, output folder) for each lap under a folder.

    The input is a cableData.ztx file, or a folder that holds lap.bin, dltable.t04 and lapheader.bin (a download).
    A folder that holds a cableData.ztx file gives one job, for that file.
    A repeated lap name gets a suffix: Lap, Lap_2, Lap_3.
    """
    jobs, used = [], set()
    found = list(folder.rglob("cableData.ztx")) + [
        p.parent for p in folder.rglob("lap.bin")
        if (p.parent / "dltable.t04").is_file() and (p.parent / "lapheader.bin").is_file()
        and not (p.parent / "cableData.ztx").is_file()]
    for ztx in sorted(found):
        base = ztx.parent.name if ztx.is_file() else ztx.name
        name, k = base, 1
        while name in used:
            k += 1
            name = f"{base}_{k}"
        used.add(name)
        jobs.append((ztx, out / name))
    return jobs


def _check_disk(folder):
    """Raise OSError when the folder cannot take a new file, or when the disk has less than MIN_FREE_BYTES free.

    Call this before the SET. A failure then leaves the ECU unchanged.
    """
    with tempfile.TemporaryFile(dir=folder) as probe:  # The file goes away at once.
        probe.write(b"0")
        probe.flush()
    free = shutil.disk_usage(folder).free
    if free < MIN_FREE_BYTES:
        raise OSError(f"The disk of the output folder has {free >> 20} MB free. "
                      f"The download needs at least {MIN_FREE_BYTES >> 20} MB.")


class RunSession:
    """A RunSession logs, records metrics, downloads, decodes and packages one run.

    Use it as a context manager, or call close() when the run ends.
    """

    def __init__(self, output_dir, ecu_ip=wtx_client.ECU_IP_DEFAULT, on_event=None, cancel=None):
        self.dir = Path(output_dir).resolve()
        self.ecu_ip = ecu_ip
        self.on_event = on_event
        self.cancel = cancel  # A threading.Event. When it is set, a download stops and releases the ECU.
        self.metrics = {
            "app_version": __version__,
            "os": platform.platform(),
            "python": platform.python_version(),
            "frozen": bool(getattr(sys, "frozen", False)),
            "ecu_ip": ecu_ip,
            "started": _now(),
            "finished": None,
            "status": "ok",
            "phases": {},
            "download": {},
            "device": {},
        }
        # ponytail: file stamps have one-second resolution. Two sessions in one second share files.
        stamp = _stamp()
        logs = self.dir / "logs"
        for folder in (logs, self.dir / "download"):
            folder.mkdir(parents=True, exist_ok=True)
        self._metrics_path = logs / f"run_{stamp}.json"
        # Each session uses its own logger, so handlers of one run do not reach the next run.
        # ponytail: the logging registry keeps each logger. Fine for one run per click.
        self.log = logging.getLogger(f"wtxapp.run.{uuid.uuid4().hex}")
        self.log.setLevel(logging.DEBUG)
        self.log.propagate = False
        fmt = _OneLine("%(asctime)s %(levelname)s %(message)s")
        file_handler = logging.FileHandler(logs / f"wtx_{stamp}.log", encoding="utf-8")
        forward = _Forward(self._emit)
        for handler in (file_handler, forward):
            handler.setFormatter(fmt)
            self.log.addHandler(handler)
        m = self.metrics
        self.log.info("The environment is app=%s os=%s python=%s frozen=%s ecu_ip=%s started=%s.",
                      m["app_version"], m["os"], m["python"], m["frozen"], ecu_ip, m["started"])
        self._write_metrics()

    def _emit(self, event):
        """Pass one event to on_event. A callback error does not stop the run."""
        if self.on_event is None:
            return
        try:
            self.on_event(event)
        except Exception:
            # The callback owns its errors. Do not log here: the log calls this method again.
            pass

    def _write_metrics(self):
        self._metrics_path.write_text(json.dumps(self.metrics, indent=2), encoding="utf-8")

    def _error(self, msg, exc=None, hint=""):
        """Record a failed step. Set the status and the error, then log it and emit an error event.

        The event holds the message, the hint for the user, and the cause when exc exists.
        The log keeps the cause and the traceback.
        """
        kind, text = (type(exc).__name__, str(exc)) if exc else ("Error", msg)
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc else ""
        self.metrics["status"] = "error"
        self.metrics["error"] = {"type": kind, "msg": text, "traceback": tb}
        self.log.error(f"{msg} ({kind}: {text})" if exc else msg, exc_info=exc)
        self._emit({"type": "error", "msg": msg, "error": f"{kind}: {text}" if exc else "", "hint": hint})
        self._write_metrics()

    @contextlib.contextmanager
    def _phase(self, name):
        """Time one phase. Emit a phase event at the start and write the metrics at the end."""
        rec = self.metrics["phases"][name] = {"t_start": _now()}
        t0 = time.monotonic()
        self._emit({"type": "phase", "phase": name, "msg": f"The {name} phase started."})
        try:
            yield
        finally:
            rec.update(t_end=_now(), dur_s=round(time.monotonic() - t0, 3))
            self._write_metrics()

    def discover(self, timeout=5.0):
        """Read the ECU identity beacon. This call does not write to the ECU.

        Return the Beacon, or None when no beacon arrives in time.
        """
        with self._phase("discover"):
            try:
                beacon = wtx_client.listen_beacon(timeout)
            except socket.timeout:
                self.log.info("The beacon did not arrive within %.1f s. Check that the ECU is on the network.",
                              timeout)
                return None
            except OSError as e:
                self._error("The beacon could not be read.", e)
                return None
        self.metrics["device"] = {"name": beacon.name, "alias": beacon.alias, "state": beacon.state,
                                  "ip": beacon.ip, "netmask": beacon.netmask}
        self.log.info("The ECU reports name=%s alias=%s state=%s.", beacon.name, beacon.alias, beacon.state)
        self._write_metrics()
        return beacon

    # This method sends the SET that arms the ECU (wtx_client.download). Call it on a user action only.
    def download(self):
        """Download every lap from the ECU. Return the download folder, or None on failure.

        The client skips a lap that a later lap overwrote. A lap that fails does not stop the other laps.
        The metrics mark the download as confirmed when every lap that is not skipped is complete, the directory
        and the table ended on the end flag, and the ECU answered the release. Else they mark it partial.
        The session checks the disk first. A full or unwritable folder stops the call before the SET.
        """
        out = self.dir / "download" / _stamp()
        box = {"bytes": 0, "msg": "Reading the lap list"}
        try:
            _check_disk(out.parent)
        except OSError as e:
            self._error("The download did not start.", e,
                        "The ECU was not changed. Free some disk space or choose another output folder.")
            return None

        def on_file(i, n, fid, total):
            box.update(bytes=total, msg=f"Lap {i} of {n}" if fid else "Reading the lap list")

        def work():
            try:
                box["info"] = wtx_client.download(self.ecu_ip, str(out), on_file=on_file, cancel=self.cancel)
            except Exception as e:  # the calling thread re-raises it below
                box["exc"] = e

        # The transfer runs in a worker thread, so this thread can report progress.
        with self._phase("download"):
            t0 = time.monotonic()
            worker = threading.Thread(target=work, daemon=True)
            worker.start()
            self._poll(worker, box)
            dur = time.monotonic() - t0
            # The path is relative to the output folder. An absolute path holds the Windows user name.
            rel = out.relative_to(self.dir).as_posix()
            files, released = [], None  # None: no release ran, because the download stopped before the first SET
            try:
                if "exc" in box:
                    raise box["exc"]
                info = box["info"]
                files, released = info["files"], info["released"]
                done = [f for f in files if f["status"] == "ok"]
                if not done:
                    raise RuntimeError("The ECU sent no complete lap.")
            except Exception as e:
                files, released = getattr(e, "files", files), getattr(e, "released", released)
                self.metrics["download"] = {"out_dir": rel, "files": files, "released": released}
                self._log_laps(files, released)
                done = sum(f.get("status") == "ok" for f in files)
                self.log.info("%d complete lap(s) are in %s/laps.", done, rel)
                self._error("The download failed.", e, DOWNLOAD_HINT + (
                    f" {done} complete lap(s) are in {out / 'laps'}." if done else ""))
                return None
            n = info["n_expected"]
            confirmed = bool(len(done) == n and info["directory_end_flag"] and info["table_end_flag"] and released)
            size = info["total_bytes"]
            self.metrics["download"] = {
                # ponytail: bytes over the whole call, idle wait included. Time the last growth if that skews it.
                "bytes": size, "throughput_bps": size / max(dur, 1e-3),
                "out_dir": rel, "files": files, "n_expected": n, "released": released,
                "completeness": "confirmed" if confirmed else "partial",
            }
        skipped = sum(f["status"] == "skipped" for f in files)
        self.log.info("The download ended: %d of %d laps, %d bytes. %d overwritten lap(s) were skipped.",
                      len(done), n, size, skipped)
        self._log_laps(files, released)
        msg = f"Downloaded {len(done)} of {n} laps, {size:,} bytes."
        if skipped:
            msg += f" Skipped {skipped} overwritten lap(s)."
        if not confirmed:
            self.log.warning("The download can be partial: a lap failed, a transfer ended without the end flag, "
                             "or the release failed. Confirm the data against the ECU.")
            msg += " The ECU did not confirm that the data is complete."
        self._emit({"type": "done", "msg": msg, "path": str(out)})
        self._write_metrics()
        return str(out)

    def _log_laps(self, files, released):
        """Log each lap that failed or was skipped, and a release that failed."""
        for f in files:
            if f.get("status") == "failed":
                self.log.warning("Lap file %s failed (%s). The session has no lap.bin for it.", f["fid"], f.get("error"))
            elif f.get("status") == "skipped":
                self.log.info("Lap file %s was skipped (%s).", f["fid"], f.get("reason"))
        if released is False:
            self.log.warning("The release session failed. The ECU did not confirm that it left the download mode.")

    def _poll(self, worker, box):
        """Emit a progress event about every 0.2 s until the worker thread ends.

        The last event comes after the worker ends. A fast transfer therefore still reports progress.
        """
        last, t_last = 0, time.monotonic()
        while True:
            worker.join(0.2)
            alive = worker.is_alive()
            now = time.monotonic()
            size = box["bytes"]
            rate = (size - last) / max(now - t_last, 1e-3)
            self._emit({"type": "progress", "msg": box["msg"], "bytes": size, "rate_bps": rate})
            last, t_last = size, now
            if not alive:
                return

    def decode(self, input_path):
        """Decode one lap file, or every lap under a folder. Return the decoded folder, or None.

        Output goes to <output_dir>/decoded. A folder gives one subfolder per lap.
        The session logs a failed lap and skips it. It writes nothing inside input_path.
        """
        src = Path(input_path).resolve()
        out = self.dir / "decoded"
        with self._phase("decode"):
            if not str(input_path).strip():  # Path("") is the working folder. Do not walk it.
                self._error("The input path is empty. Choose a lap file or a folder.")
                return None
            # Refuse output inside an input folder. The input folder must stay unchanged.
            # An input file has no folder to protect: a new folder beside it is fine.
            if src.is_dir() and out.resolve().is_relative_to(src):
                self._error("The decode output folder is inside the input folder. Choose another output folder.")
                return None
            if src.is_dir():
                jobs = _lap_jobs(src, out)
            elif src.suffix.lower() == ".ztx":
                jobs = [(src, out)]
            else:
                jobs = []
            done = 0
            for ztx, dest in jobs:
                try:
                    self._decode_lap(ztx, dest)
                    done += 1
                except (Exception, SystemExit) as e:  # wtx_decode calls sys.exit on a bad lap
                    self.log.error("The session skipped lap %s after an error (%s: %s).", ztx, type(e).__name__, e,
                                   exc_info=e)
            if not done:
                self._error(f"The session decoded no lap from {src}. Check the path.")
                return None
        self._emit({"type": "done", "msg": f"The session decoded {done} of {len(jobs)} lap(s).", "path": str(out)})
        return str(out)

    def decrypt(self, input_path):
        """Decrypt one cableData.ztx file. Return the decrypted folder, or None.

        Output goes to <output_dir>/decrypted. The session writes nothing in the folder of the input file.
        """
        src = Path(input_path).resolve()
        out = self.dir / "decrypted"
        with self._phase("decrypt"):
            if not str(input_path).strip():  # Path("") is the working folder.
                self._error("The input path is empty. Choose a cableData.ztx file.")
                return None
            if src.is_dir():
                self._error("Decrypt needs one cableData.ztx file. Choose a file, not a folder.")
                return None
            if src.suffix.lower() != ".ztx":
                self._error("Decrypt needs a .ztx file. Choose a cableData.ztx file.")
                return None
            if out.resolve().is_relative_to(src.parent):  # The data folder must stay unchanged.
                self._error("The decrypt output folder is inside the folder of the input file. "
                            "Choose another output folder.")
                return None
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ok = decrypt_ztx.decrypt_ztx(src, out, decrypt_ztx.PASSWORD)
            self.log.info("The decrypt table follows: %s", buf.getvalue())
            if not ok:
                self._error("At least one member of the file failed the CRC check. The file can be damaged.")
                return None
        self._emit({"type": "done", "msg": f"The session decrypted {src.name} to {out}.", "path": str(out)})
        return str(out)

    def _decode_lap(self, ztx, dest):
        """Decode one lap into dest. Keep the check table in the log when a check fails."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = wtx_decode.main(ztx, dest)
        if rc:
            self.log.warning("Decode checks failed for %s. The decoder still wrote the files. "
                             "The check table follows: %s", ztx, buf.getvalue())
        else:
            self.log.info("The session decoded %s to %s.", ztx, dest)

    def package_results(self):
        """Zip the logs, the raw downloads and the decoded summaries that this app wrote. Return the zip path.

        The zip holds only files that match ZIP_GLOBS. The zip name holds the beacon alias, else the ECU IP.
        The user sends this zip back.
        Raise OSError when the zip cannot be written. The call then leaves no partial zip.
        """
        self._write_metrics()
        # ponytail: the beacon has no serial field. The zip name uses the beacon alias, else the ECU IP.
        tag = self.metrics["device"].get("alias", "").strip() or self.ecu_ip
        zip_path = self.dir / f"wtx_results_{_safe(tag)}_{_stamp()}.zip"
        part = zip_path.with_name(zip_path.name + ".part")
        files = sorted(p for g in ZIP_GLOBS for p in self.dir.glob(g) if p.is_file())
        try:
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in files:
                    zf.write(p, p.relative_to(self.dir).as_posix())
            part.replace(zip_path)
        finally:
            with contextlib.suppress(OSError):
                part.unlink()  # The rename removed it. After a failure this removes the partial zip.
        self.log.info("The session packed %d file(s) to %s.", len(files), zip_path.name)
        return str(zip_path)

    def close(self):
        """Write the final metrics and close the log handlers."""
        if self.metrics["finished"] is not None:
            return
        self.metrics["finished"] = _now()
        self.log.info("The run closed with status %s.", self.metrics["status"])
        self._write_metrics()
        for handler in list(self.log.handlers):
            self.log.removeHandler(handler)
            handler.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self._error("The run stopped with an error.", exc)
        self.close()
