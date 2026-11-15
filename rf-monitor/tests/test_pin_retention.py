#!/usr/bin/env python3
"""Favorites are exempt from the artifact cap.

Regression guard for two things at once:

  * the cap used to evict strictly oldest-first with no way to keep a recording,
    so a capture the operator cared about was deleted as readily as a blank radar
    dwell (the audio went, the transcript row survived, and the detail page then
    claimed the signal "has not been picked up by the characterizer");
  * pinned bytes must not count toward the cap, otherwise every favorite would
    push the unpinned tree over the limit and evict other recordings faster.

Run like the other suites: python3 tests/test_pin_retention.py
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import signals_store as store  # noqa: E402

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


def blob(freq_mhz: float, snr: float = 12.0, width_hz: int = 100_000) -> dict:
    freq = int(freq_mhz * 1e6)
    return {
        "freq_hz": freq, "low_hz": freq - width_hz // 2, "high_hz": freq + width_hz // 2,
        "bandwidth_hz": width_hz, "n_bins": 2, "peak_snr_db": snr, "mean_snr_db": snr - 3,
        "delta_db": 0.0, "peak_rssi_db": snr, "floor_db": 0.0, "duty": 1.0, "score": 50.0,
        "band": None, "likely": None, "confidence": None, "class": "unexplained",
        "known_emitter": None, "features_json": None,
    }


def make_episode(freq_mhz: float, first_seen: str, size: int = 1000) -> int:
    """An episode with one artifact dir of `size` bytes and one registered file."""
    episode_id = int(store.upsert_blob(blob(freq_mhz), 1_500_000)["id"])
    with store.connect() as conn:
        conn.execute("UPDATE episodes SET first_seen=?, last_seen=?, decode_status='decoded',"
                     " decoded_summary='test transcript' WHERE id=?",
                     (first_seen, first_seen, episode_id))
        conn.commit()
    directory = store.ARTIFACT_DIR / str(episode_id)
    directory.mkdir(parents=True, exist_ok=True)
    audio = directory / "audio-nfm.wav"
    audio.write_bytes(b"x" * size)
    with store.connect() as conn:
        conn.execute("INSERT INTO artifacts (episode_id, kind, path, bytes, created_at)"
                     " VALUES (?,?,?,?,?)",
                     (episode_id, "audio-nfm", str(audio), size, first_seen))
        conn.commit()
    return episode_id


e_old = make_episode(154.430, "2026-11-15T05:00:00Z")
e_mid = make_episode(155.100, "2026-11-15T05:10:00Z")
e_new = make_episode(156.800, "2026-11-15T05:20:00Z")

# 1) pinning works and is visible through the store
check("set_pinned returns True for a real episode", store.set_pinned(e_old, True) is True)
check("set_pinned returns False for a missing episode", store.set_pinned(999_999, True) is False)
check("pinned_ids contains the favorite", store.pinned_ids() == {e_old},
      f"got {sorted(store.pinned_ids())}")

# 2) pinned bytes are excluded from the cap measurement
check("artifact_bytes counts only the unpinned tree", store.artifact_bytes() == 2000,
      f"got {store.artifact_bytes()} (expected 2000 of 3000 on disk)")
check("pinned_bytes reports the favorite separately", store.pinned_bytes() == 1000,
      f"got {store.pinned_bytes()}")

# 3) enforce_cap evicts the oldest *unpinned* episode and leaves the favorite alone
report = store.enforce_cap(cap_bytes=1500)
check("cap reports the favorite", report.get("pinned_episodes") == 1, str(report))
check("cap reports pinned bytes separately", report.get("pinned_bytes") == 1000, str(report))
check("cap stayed under the limit", report.get("bytes", 10 ** 9) <= 1500, str(report))
check("pinned dir survives on disk", (store.ARTIFACT_DIR / str(e_old) / "audio-nfm.wav").is_file())
check("older unpinned dir was evicted", not (store.ARTIFACT_DIR / str(e_mid)).exists())
check("newer unpinned dir survives", (store.ARTIFACT_DIR / str(e_new) / "audio-nfm.wav").is_file())

with store.connect() as conn:
    pinned_purged = conn.execute("SELECT purged FROM artifacts WHERE episode_id=?", (e_old,)).fetchone()[0]
    mid_purged = conn.execute("SELECT purged FROM artifacts WHERE episode_id=?", (e_mid,)).fetchone()[0]
check("pinned artifact row still marked live", int(pinned_purged) == 0, f"purged={pinned_purged}")
check("evicted artifact row marked purged", int(mid_purged) == 1, f"purged={mid_purged}")

# 4) the episode row survives eviction and says what was lost
evicted = store.get_episode(e_mid)
check("evicted episode row survives", evicted is not None)
check("evicted episode reports its purged artifacts",
      bool(evicted and evicted.get("purged")), str((evicted or {}).get("purged")))
check("favorite episode reports no purged artifacts", not (store.get_episode(e_old) or {}).get("purged"))

# 5) unfavoriting releases the episode back to the cap
store.set_pinned(e_old, False)
check("unfavorite clears pinned_at", (store.get_episode(e_old) or {}).get("pinned_at") is None)
# e_mid was evicted above, so the survivors are the ex-favorite and e_new: 2000 bytes.
check("unfavorite returns the bytes to the working set", store.artifact_bytes() == 2000,
      f"got {store.artifact_bytes()}")

# 6) favorites list carries size and file counts for the UI
store.set_pinned(e_old, True)
rows = store.pinned_episodes()
first = rows[0] if rows else {}
check("pinned_episodes lists the favorite", [int(r["id"]) for r in rows] == [e_old],
      str([int(r["id"]) for r in rows]))
check("pinned_episodes reports size", int(first.get("bytes") or 0) == 1000,
      str(first.get("bytes")))
check("pinned_episodes reports file count", int(first.get("files") or 0) == 1,
      str(first.get("files")))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    sys.exit(1)
print("all pin-retention checks passed")
