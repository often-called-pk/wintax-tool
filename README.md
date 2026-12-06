# WinTAX / Marelli F4 telemetry tool

Read the team's stored telemetry and download recordings off the Marelli F4 GEN2 ECU, into open formats, without WinTAX. This works on the user's own data, own ECU, and own licensed software.

## What it does

- Decrypts the stored encrypted lap files (`cableData.ztx`).
- Decodes the 188 channels into per-channel samples with correct rates and scaling. It writes 186 series, because the two power-box byte pairs are merged into combined currents.
- Exports to MATLAB `.mat` and CSV.
- Downloads every lap off the ECU over Ethernet (client coded to the captured protocol, validated offline).

## Run the GUI

The desktop app puts the download and decode functions in a window.

The simplest way checks the requirements and opens the GUI in one step. On Linux
or macOS run `./start.sh`. On Windows double-click `start.bat`. The script builds
a local `.venv`, installs numpy and scipy, runs the tests, then opens the window.
Pass `--no-tests` to skip the tests, or `--no-gui` to set up without a launch.

From source, for a developer who already has the dependencies:

```
cd <repo folder>
python3 -m wtxapp
```

This needs Python 3, numpy, and scipy. A window titled "WinTAX ECU Downloader"
opens. The command `python3 run_app.py` does the same thing.

As a Windows exe, for the people you ship the app to:

1. Build `WinTAX-ECU-Downloader.exe` one time. See `docs/BUILD.md`.
2. The user double-clicks the exe. The exe needs no Python install.

For the window itself, see `docs/USER_GUIDE.md`. It covers the ECU IP field, the
output folder, Test connection, Download, and Package to send. The Advanced tab
has Decode and Decrypt.

## Layout

- `src/decrypt_ztx.py` : decrypt a `cableData.ztx` into its three members.
- `src/wtx_decode.py` : decode a lap into channels, export MAT and CSV.
- `src/wtx_client.py` : the ECU download client (beacon, control trigger, credited download).
- `src/wtx.py` : one CLI over all of the above.
- `src/wtx_fileformat.py` : the channel-table parser used by the decoder.
- `tests/test_wtx.py` : offline tests for the control frames, the download, and the output-path guard.
- `docs/FILE_FORMAT.md` : the lap file format.
- `docs/WIRE_PROTOCOL.md` : the ECU download protocol.
- `docs/DECRYPT.md` : the ZipCrypto key and method.
- `artifacts/` : the plaintext download reassembled from the packet capture.
- `wtxapp/` : the desktop GUI app, with the session core and the Tkinter window.
- `run_app.py`, `wtxapp.spec`, `build_windows.bat` : the exe entry, the PyInstaller spec, and the build script.
- `docs/USER_GUIDE.md` : how a user runs the window. `docs/BUILD.md` : how to build the exe.

## Usage

```
python3 -I src/wtx.py decode  <cableData.ztx> [outdir]     # one lap to MAT and CSV
python3 -I src/wtx.py batch   <Data dir> <outdir>          # decode the whole archive
python3 -I src/wtx.py decrypt <cableData.ztx> [outdir]     # just decrypt the members
python3 -I src/wtx.py download <outdir>                    # download every lap on the ECU
```

If you omit the output directory, `decode` writes to `./out`. The tool refuses to write inside the data tree, so it never touches your archive.

## How it works, in brief

- A stored lap is `cableData.ztx`, a ZipCrypto ZIP (password `K3z5GjD7`, one key for all 897 laps) holding `dltable.t04` (the channel table), `lap.bin` (the samples), and `lapheader.bin`.
- `lap.bin` is a chain of 50 ms blocks, each a 32-byte header plus a packed payload. Types are float32, int32, int16, and uint8. Rates run from 200 Hz down to 1 Hz. See `docs/FILE_FORMAT.md`.
- The download is connected UDP. The ECU beacons its identity on port 30001. The client runs one control session on port 30000 for each item: the lap directory, the channel table, then each lap file. It receives each item on port 40000 with a lock-step credit for each group. A last session releases the ECU. See `docs/WIRE_PROTOCOL.md`, Phase 6.
- A download writes `directory.bin` and one folder for each lap under `laps/`. Each lap folder holds `dltable.t04`, `lap.bin` and `lapheader.bin`, the same three files as a stored `cableData.ztx`. `decode` accepts a lap folder in place of a `.ztx`. The GUI Decode accepts the whole download folder.

## Confidence

The decode is validated by 15 checks: cross-channel identities, rates that match the team's own export configs, GPS that decodes to real coordinates with plausible speed and distance on moving laps, and power-box currents that sum correctly. All 897 archived laps decode with an exact size fit.

## Limits

- A few channels are left raw, with code notes: the unconfigured CAN receive registers, some GPS auxiliaries that the logger stored truncated, and the power-box status bits.
- The tests compare the multi-file download offline with the packet capture. The client control frames are byte-identical to all 25 sessions of the capture. Lap 2991 from the capture gives the same three files as the stored lap 2991. The multi-file download has not run on a live ECU yet.
- A live run needs the ECU on the network and your go-ahead. Each session writes a setting to the ECU, and the ECU stops its logger while the download runs.
- The first live run (2026-12-06) used the old single-session client. It received only the lap directory and no lap data. The multi-file download also requests the lap data.
