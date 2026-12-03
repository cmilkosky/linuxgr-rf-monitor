#!/usr/bin/env python3
"""Watchlist drill-down: every recording stored for one frequency.

Guards the four ways this list can lie:

  * matching on episodes.freq_hz, which the blob tracker rewrites every sweep
    (one episode drifted 139 -> 140 -> 144 MHz) - the list would show clips that
    were never captured at the frequency the operator clicked;
  * mixing neighbouring channels: the airband is 25 kHz apart, so a 5 kHz window
    must not merge 122.725 with 122.750, or 120.700 with 120.800;
  * showing ADS-B aircraft rows, which have their own page and no audio;
  * pairing a transcript with the wrong clip - the transcript must come from the
    artifact stamped like the audio, not from the episode's newest capture.json.

Run: python3 tests/test_watchlist_recordings.py
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import signals_store as store  # noqa: E402
import rf_watchlist  # noqa: E402
import signals_web  # noqa: E402

_tmp = pathlib.Path(tempfile.mkdtemp())
store.SIGNALS_DIR = _tmp
store.DB_PATH = _tmp / "test-signals.db"
store.ARTIFACT_DIR = _tmp / "artifacts"
store.init_db()

FAILS: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}{(' — ' + detail) if detail else ''}")
    if not ok:
        FAILS.append(label)


def blob(freq_mhz: float) -> dict:
    freq = int(freq_mhz * 1e6)
    return {
        "freq_hz": freq, "low_hz": freq - 50_000, "high_hz": freq + 50_000,
        "bandwidth_hz": 100_000, "n_bins": 2, "peak_snr_db": 12.0, "mean_snr_db": 9.0,
        "delta_db": 0.0, "peak_rssi_db": 12.0, "floor_db": 0.0, "duty": 1.0, "score": 50.0,
        "band": None, "likely": None, "confidence": None, "class": "unexplained",
        "known_emitter": None, "features_json": None,
    }


def episode(*, blob_freq_mhz: float, freq_hz: int | None = None,
            demod_hz: int | None = None, capture_id: str | None = None,
            source: str | None = None, decode_type: str | None = None) -> int:
    episode_id = int(store.upsert_blob(blob(blob_freq_mhz), 1_500_000)["id"])
    with store.connect() as conn:
        conn.execute(
            "UPDATE episodes SET freq_hz=?, demod_freq_hz=?, capture_id=?, source=?,"
            " decode_type=?, first_seen='2026-12-02T12:00:00Z', last_seen='2026-12-02T12:00:00Z'"
            " WHERE id=?",
            (freq_hz, demod_hz, capture_id, source, decode_type, episode_id),
        )
        conn.commit()
    return episode_id


def artifact(episode_id: int, kind: str, name: str, stamp: str = "2026-12-02T12:04:51Z") -> pathlib.Path:
    directory = store.ARTIFACT_DIR / str(episode_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"x")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO artifacts (episode_id, kind, path, bytes, created_at, purged)"
            " VALUES (?,?,?,?,?,0)",
            (episode_id, kind, str(path), len(b"x"), stamp),
        )
        conn.commit()
    return path


# 1. episode freq_hz has drifted to 140 MHz, but the clip says 144.390 kHz.
ep_scanner = episode(blob_freq_mhz=140.0, freq_hz=140_000_000, demod_hz=144_390_000,
                     source="watchlist-scanner")
audio = artifact(ep_scanner, "audio-nfm", "audio-nfm-144390kHz-20261202T120451Z.mp3")
(audio.parent / "transcript-144390kHz-20261202T120451Z.txt").write_text("W1ABC>APRS:test frame")
# a transcript for a DIFFERENT clip in the same episode must not be picked up
artifact(ep_scanner, "transcript", "transcript-144390kHz-20261202T123000Z.txt",
         stamp="2026-12-02T12:30:00Z")

# 2. a different frequency in another episode
ep_airband = episode(blob_freq_mhz=120.7, freq_hz=120_700_000, demod_hz=120_700_000,
                     source="watchlist-scanner")
artifact(ep_airband, "audio-am", "audio-am-120700kHz-20261202T130000Z.mp3",
         stamp="2026-12-02T13:00:00Z")

# 3. a different VHF channel - outside the 5 kHz window
# (300 kHz away, so upsert_blob's spectral matching keeps it a separate episode)
ep_near = episode(blob_freq_mhz=144.7, freq_hz=144_700_000, demod_hz=144_700_000,
                  source="watchlist-scanner")
artifact(ep_near, "audio-nfm", "audio-nfm.mp3", stamp="2026-12-02T14:00:00Z")

# 4. ADS-B aircraft row with an audio artifact must stay out of the list
ep_adsb = episode(blob_freq_mhz=1090.0, freq_hz=1_090_000_000, demod_hz=1_090_000_000,
                  source="adsb-lane", decode_type="aircraft")
artifact(ep_adsb, "audio-am", "audio-am-1090000kHz-20261202T150000Z.mp3",
         stamp="2026-12-02T15:00:00Z")

# 5. classic capture: no filename kHz, no demod_freq_hz, frequency only in capture_id
ep_classic = episode(blob_freq_mhz=158.8, freq_hz=158_800_000, demod_hz=None,
                     capture_id="2026-12-02T16:00:00Z-158805000", source="capture-lane")
artifact(ep_classic, "audio-am", "audio-am.mp3", stamp="2026-12-02T16:00:00Z")

# 6. boundary: exactly 5 kHz off must still count
ep_edge = episode(blob_freq_mhz=144.395, freq_hz=144_395_000, demod_hz=144_395_000,
                  source="watchlist-scanner")
artifact(ep_edge, "audio-nfm", "audio-nfm-144395kHz-20261202T170000Z.mp3",
         stamp="2026-12-02T17:00:00Z")

total, rows = signals_web.recordings_at(144_390_000)
paths = {row["path"] for row in rows}
check("144.390 lists the scanner clip", str(audio) in paths)
check("144.390 lists the 5 kHz boundary clip",
      any(p.endswith("audio-nfm-144395kHz-20261202T170000Z.mp3") for p in paths))
check("144.390 does not list the 120.700 clip",
      ep_airband not in [row["episode_id"] for row in rows])
check("144.390 does not list the 144.700 clip",
      ep_near not in [row["episode_id"] for row in rows])
check("144.390 does not list the ADS-B aircraft clip",
      ep_adsb not in [row["episode_id"] for row in rows])
check("144.390 total is 2", total == 2, f"got {total}")

by_ep = {row["episode_id"]: row for row in rows}
check("drifted episode freq_hz did not decide the frequency",
      by_ep[ep_scanner]["recording_freq_hz"] == 144_390_000
      and by_ep[ep_scanner]["freq_from"] == "filename")
check("transcript is paired by capture stamp",
      "APRS:test frame" in signals_web._recording_heard(by_ep[ep_scanner])
      and "123000" not in signals_web._recording_heard(by_ep[ep_scanner]))

cap_total, cap_rows = signals_web.recordings_at(158_805_000)
check("capture_id fallback finds the 158.805 clip",
      cap_total == 1 and cap_rows[0]["freq_from"] == "capture id",
      f"got {cap_total}")

check("generic page renders the frequency and its rows",
      "RECORDINGS AT 144.390 MHz" in signals_web.render_recordings(144_390_000))
check("ADS-B page has no audio list for 1090",
      signals_web.recordings_at(1_090_000_000)[0] == 0)

rf_watchlist.add_entry(144_390_000, label="APRS", decoder="aprs")
aprs = rf_watchlist.entry_for_freq(144_390_000)
page = signals_web.render_watchlist()
check("watchlist links the APRS frequency to its recordings",
      f'/watchlist/{aprs["id"]}/recordings' in page)
check("watchlist reports the recording count",
      "2 recordings" in page)
adsb = rf_watchlist.entry_for_freq(1_090_000_000)
check("watchlist does not link ADS-B to recordings",
      f'/watchlist/{adsb["id"]}/recordings' not in page and 'href="/adsb"' in page)
check("radios table names the dedicated ADS-B dongle", "rtl-0" in page)
check("radios table names the fourth RTL", "rtl-4" in page and "95040746" in page)
check("radios table shows all six radios",
      all(name in page for name in ("hackrf-sweep", "hackrf-portapack", "rtl-0",
                                    "rtl-2", "rtl-3", "rtl-4")))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    raise SystemExit(1)
print("all checks passed")
