#!/usr/bin/env python3
"""Stored audio is the 64 kbps MP3, not the 96 kB/s PCM master.

A 5 s scanner clip used to land on disk four times over: a stamped WAV, a plain
WAV copy, a stamped MP3 and a plain MP3 copy - ~1.28 MB for five seconds of
audio, of which 960 kB was 48 kHz PCM that nothing re-decodes (ASR transcribes a
temp WAV before the artifact is written). With a 1 GiB cap over the whole tree
that PCM was most of the storage bill.

This suite drives rf_scanner.record() for real and checks what survives on disk,
in the artifact ledger and in capture.json, in both modes:

  RF_SCANNER_KEEP_WAV unset/0 -> MP3 only, WAV deleted, ledger points at the MP3
  RF_SCANNER_KEEP_WAV=1       -> PCM master kept as well

Run on LinuxGR (needs numpy + ffmpeg): python3 tests/test_wav_storage.py
"""

from __future__ import annotations

import importlib
import json
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

import signals_store as store  # noqa: E402

FAILS: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}{(' — ' + detail) if detail else ''}")
    if not ok:
        FAILS.append(label)


def fresh_store() -> pathlib.Path:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="rf-wavtest-"))
    store.SIGNALS_DIR = tmp
    store.DB_PATH = tmp / "test-signals.db"
    store.ARTIFACT_DIR = tmp / "artifacts"
    store.init_db()
    return tmp


def clip(seconds: float = 1.0) -> np.ndarray:
    t = np.arange(int(48_000 * seconds)) / 48_000.0
    return (0.3 * np.sin(2 * np.pi * 800 * t)).astype(np.float32)


def run_record(scanner, freq_hz: int = 154_430_000) -> int:
    entry = {"label": "test channel", "decoder": "airband", "bandwidth_hz": 12_500,
             "freq_hz": freq_hz, "mode": "nfm"}
    level = {"snr_db": 12.0, "floor_db": -80.0, "peak_db": 12.0, "channel_db": -68.0}
    return scanner.record(entry, freq_hz, level, clip(), "nfm", None,
                          {"text": "unit test transmission",
           "speech": [{"language_probability": 0.97}]}, [], None, 0)


# ---- mode 1: MP3 only (the default) -----------------------------------------
os.environ.pop("RF_SCANNER_KEEP_WAV", None)
import rf_scanner  # noqa: E402

rf_scanner = importlib.reload(rf_scanner)
fresh_store()
ep = run_record(rf_scanner)
out = store.ARTIFACT_DIR / str(ep)
wavs = sorted(p.name for p in out.glob("*.wav"))
mp3s = sorted(p.name for p in out.glob("*.mp3"))

check("default mode deletes the PCM master", wavs == [], f"wavs={wavs}")
check("default mode keeps exactly one MP3 per name", len(mp3s) == 2, f"mp3s={mp3s}")
check("plain audio-<mode>.mp3 exists for the console", "audio-nfm.mp3" in mp3s, str(mp3s))

plain = out / "audio-nfm.mp3"
stamped = [p for p in out.glob("audio-nfm-*.mp3")]
check("plain MP3 is a hardlink, not a second copy",
      bool(stamped) and plain.stat().st_ino == stamped[0].stat().st_ino,
      f"nlink={plain.stat().st_nlink if plain.exists() else '-'}")

rows = [(r["kind"], r["path"], r["bytes"]) for r in
        store.connect().execute("SELECT kind, path, bytes FROM artifacts"
                                " WHERE episode_id=? AND kind LIKE 'audio%'", (ep,)).fetchall()]
check("ledger has one audio row", len(rows) == 1, str(rows))
check("ledger points at the MP3", bool(rows) and rows[0][1].endswith(".mp3"), str(rows))
check("ledger bytes match the MP3 on disk",
      bool(rows) and rows[0][2] == plain.stat().st_size, str(rows))
check("MP3 is ~12x smaller than the PCM would have been",
      bool(rows) and rows[0][2] < 60_000, f"{rows[0][2] if rows else 0} B for 1.0 s")

bundle = json.loads((out / "capture.json").read_text())
check("capture.json says no wav was kept", bundle["audio"]["nfm"]["wav"] is None,
      str(bundle["audio"]))
check("capture.json names the MP3", bundle["audio"]["nfm"]["mp3"] == "audio-nfm.mp3",
      str(bundle["audio"]))
check("transcript still written", any(p.suffix == ".txt" for p in out.iterdir()),
      str([p.name for p in out.iterdir()]))

# ---- mode 2: keep the PCM master --------------------------------------------
os.environ["RF_SCANNER_KEEP_WAV"] = "1"
rf_scanner = importlib.reload(rf_scanner)
fresh_store()
ep2 = run_record(rf_scanner)
out2 = store.ARTIFACT_DIR / str(ep2)
wavs2 = sorted(p.name for p in out2.glob("*.wav"))
check("KEEP_WAV=1 keeps the stamped PCM master",
      any(n.startswith("audio-nfm-") and n.endswith(".wav") for n in wavs2), str(wavs2))
rows2 = [r["path"] for r in store.connect().execute(
    "SELECT path FROM artifacts WHERE episode_id=? AND kind LIKE 'audio%'", (ep2,)).fetchall()]
check("KEEP_WAV=1 registers the WAV", bool(rows2) and rows2[0].endswith(".wav"), str(rows2))
bundle2 = json.loads((out2 / "capture.json").read_text())
check("KEEP_WAV=1 names the wav in capture.json",
      bundle2["audio"]["nfm"]["wav"] == "audio-nfm.wav", str(bundle2["audio"]))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    sys.exit(1)
print("all wav-storage checks passed")
