#!/usr/bin/env python3
"""Audio rows use explicit player controls, not the browser's native set.

Chrome collapses <audio controls> to a tiny pill inside a narrow table cell, so
the play triangle and time disappear (operator saw only a dash and kebab). Guards:

  * recordings rows render a 32 px play button, time readout, seek bar, duration;
  * no native <audio controls> element is emitted anywhere;
  * PLAYER_JS ships in every page and wires play/pause, seek and time updates;
  * the detail page uses the same player.

Run: python3 tests/test_audio_player.py
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import signals_store as store  # noqa: E402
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


episode_id = int(store.upsert_blob(blob(120.7), 1_500_000)["id"])
with store.connect() as conn:
    conn.execute("UPDATE episodes SET freq_hz=120700000, demod_freq_hz=120700000,"
                 " decode_status='decoded', decoded_summary='AM audio 5.0s @ 120.700 MHz (+12 dB)'"
                 " WHERE id=?", (episode_id,))
    conn.commit()

name = "audio-am-120700kHz-20261203T211920Z.mp3"
artifact_path = pathlib.Path(store.ARTIFACT_DIR) / str(episode_id) / name
artifact_path.parent.mkdir(parents=True, exist_ok=True)
artifact_path.write_bytes(b"\xff\xfb\x90\x00" * 400)
with store.connect() as conn:
    conn.execute("INSERT INTO artifacts (episode_id, kind, path, bytes, created_at, purged)"
                 " VALUES (?, 'audio-am', ?, ?, '2026-12-03T21:19:20Z', 0)",
                 (episode_id, str(artifact_path), artifact_path.stat().st_size))
    conn.commit()

page = signals_web.render_recordings(120_700_000)
check("row renders a player block", 'class="player"' in page)
check("play button present", 'class="playBtn"' in page)
check("play button is an SVG triangle", '<svg viewBox="0 0 12 12"' in page and "M3.2 1.1" in page)
check("time readout present", 'class="time"' in page and ">0:00<" in page)
check("seek bar present", 'class="seek"' in page and 'type="range"' in page)
check("duration readout present", 'class="dur"' in page and "--:--" in page)
check("audio source points at the artifact",
      f'data-src="/signals/artifact/{episode_id}/{name}"' in page)
check("no native audio controls emitted", "<audio controls" not in page)
check("player script shipped", "querySelectorAll('.player')" in page and "new Audio(" in page)
check("script wires play/pause",
      "a.paused" in page and "btn.innerHTML = PLAY" in page and "btn.innerHTML = PAUSE" in page)
check("script wires seek", "a.currentTime = (seek.value / 100) * a.duration" in page)

episode = store.get_episode(episode_id)
detail = signals_web.render_detail(episode)
check("detail page uses the same player", 'class="playBtn"' in detail and "<audio controls" not in detail)

wl = signals_web.render_watchlist()
check("every page carries the player script", "querySelectorAll('.player')" in wl)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    raise SystemExit(1)
print("all checks passed")
