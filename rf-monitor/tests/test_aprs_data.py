#!/usr/bin/env python3
"""APRS drill-down shows packets, not recordings.

APRS audio is only the 1200 Bd AFSK carrier; the useful payload is the AX.25
frame stored in episodes.decoded_summary. Guards:

  * the frame parser pulls source, destination, digipeater path, frame type and
    position out of the direwolf summary line;
  * frames are matched on the frequency the capture ran at, not episodes.freq_hz;
  * the watchlist links APRS to the packet view, never to the recording list;
  * non-APRS traffic at the same frequency does not leak into the packet table.

Run: python3 tests/test_aprs_data.py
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
        "bandwidth_hz": 100_000, "n_bins": 2, "peak_snr_db": 10.0, "mean_snr_db": 7.0,
        "delta_db": 0.0, "peak_rssi_db": 10.0, "floor_db": 0.0, "duty": 1.0, "score": 50.0,
        "band": None, "likely": None, "confidence": None, "class": "unexplained",
        "known_emitter": None, "features_json": None,
    }


def episode(*, blob_freq_mhz: float, freq_hz: int | None = None, demod_hz: int | None = None,
            decode_type: str | None = None, status: str = "decoded",
            summary: str | None = None, source: str | None = None) -> int:
    episode_id = int(store.upsert_blob(blob(blob_freq_mhz), 1_500_000)["id"])
    with store.connect() as conn:
        conn.execute(
            "UPDATE episodes SET freq_hz=?, demod_freq_hz=?, decode_type=?, decode_status=?,"
            " decoded_summary=?, source=?, first_seen='2026-11-12T17:41:46Z',"
            " last_seen='2026-11-12T17:41:46Z' WHERE id=?",
            (freq_hz, demod_hz, decode_type, status, summary, source, episode_id),
        )
        conn.commit()
    return episode_id


REAL_SUMMARY = (
    "NFM audio 5.0s @ 144.390 MHz (+10 dB; AFSK1200: fm N2ARC-0 to APJYC1-0 via WIDE1-1 "
    "UI^ pid=F0 =4019.39N/07438.29W+iGate o $[0xEF] [0xA8]B[0x88][0x93] [0xB2] U)"
)
parsed = signals_web.parse_ax25(REAL_SUMMARY)
check("source callsign", parsed.get("src") == "N2ARC-0", str(parsed.get("src")))
check("destination callsign", parsed.get("dst") == "APJYC1-0", str(parsed.get("dst")))
check("digipeater path", parsed.get("path") == "WIDE1-1", str(parsed.get("path")))
check("frame type", parsed.get("ftype") == "UI^", str(parsed.get("ftype")))
check("position latitude", parsed.get("lat") == "40°19.39′N", str(parsed.get("lat")))
check("position longitude", parsed.get("lon") == "74°38.29′W", str(parsed.get("lon")))
check("comment keeps text and hides binary tokens",
      "iGate" in (parsed.get("comment") or "") and "[0x" not in (parsed.get("comment") or ""),
      str(parsed.get("comment"))[:80])

ep_aprs = episode(blob_freq_mhz=144.39, freq_hz=144_390_000, demod_hz=144_390_000,
                  decode_type="aprs", summary=REAL_SUMMARY, source="watchlist-scanner")
# same frequency, but voice traffic - must not appear in the packet table
ep_voice = episode(blob_freq_mhz=144.5, freq_hz=144_500_000, demod_hz=144_500_000,
                   decode_type="voice", summary="NFM audio 5.0s @ 144.500 MHz (+9 dB)")
# APRS on a different channel - must not match 144.390
ep_other = episode(blob_freq_mhz=144.8, freq_hz=144_800_000, demod_hz=144_800_000,
                   decode_type="aprs", summary=REAL_SUMMARY.replace("144.390", "144.800"))

rows = signals_web.decode_records(144_390_000, "aprs")
ids = [row["id"] for row in rows]
check("one packet at 144.390", len(rows) == 1, f"got {len(rows)}")
check("voice episode excluded", ep_voice not in ids)
check("other-channel APRS excluded", ep_other not in ids)

page = signals_web.render_decode_data(144_390_000, "aprs", "APRS")
check("page title names APRS packets", "APRS PACKETS AT 144.390 MHz" in page)
check("page shows the callsigns", "N2ARC-0" in page and "APJYC1-0" in page)
check("page shows the digipeater path", "WIDE1-1" in page)
check("page shows the position", "40°19.39′N" in page)
check("page shows the comment", "iGate" in page)
check("page does not list audio recordings",
      "audio controls" not in page and "RECORDINGS AT" not in page)

rf_watchlist.add_entry(144_390_000, label="APRS", decoder="aprs")
aprs_entry = rf_watchlist.entry_for_freq(144_390_000)
wl = signals_web.render_watchlist()
check("watchlist links APRS to the packet view",
      f'/data?freq_hz=144390000' in wl and "decoder=aprs" in wl)
check("watchlist shows the packet count", "1 packets" in wl)
check("watchlist does not link APRS to recordings",
      f'/watchlist/{aprs_entry["id"]}/recordings' not in wl)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    raise SystemExit(1)
print("all checks passed")
