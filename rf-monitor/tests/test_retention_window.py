#!/usr/bin/env python3
"""Retention window: keep ~RETENTION_DAYS of audio, favorites forever, and never
evict while a capture is being written.

Regression guard for three failures seen on LinuxGR on 2026-11-30:

  * the shared 1 GiB byte cap counted in-flight capture.part*.iq from the capture
    lane, so the tree swung 150 MB -> 1 GB every few minutes and whole episode
    directories (with the voice audio in them) were deleted on a phantom spike;
  * nothing guaranteed a month of audio: 333 of 355 voice-flagged episodes had no
    audio left, and the Signals page said "Audio was evicted by the cap";
  * favorites had to be the only way to keep a recording longer than that.

Run like the other suites: python3 tests/test_retention_window.py
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import time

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


def blob(freq_mhz: float) -> dict:
    freq = int(freq_mhz * 1e6)
    return {
        "freq_hz": freq, "low_hz": freq - 50_000, "high_hz": freq + 50_000,
        "bandwidth_hz": 100_000, "n_bins": 2, "peak_snr_db": 12.0, "mean_snr_db": 9.0,
        "delta_db": 0.0, "peak_rssi_db": 12.0, "floor_db": 0.0, "duty": 1.0, "score": 50.0,
        "band": None, "likely": None, "confidence": None, "class": "unexplained",
        "known_emitter": None, "features_json": None,
    }


def make_episode(freq_mhz: float, days_ago: float, size: int = 1000) -> int:
    """An episode whose last activity was `days_ago` days back, with one audio file."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                          time.gmtime(time.time() - days_ago * 86400))
    episode_id = int(store.upsert_blob(blob(freq_mhz), 1_500_000)["id"])
    with store.connect() as conn:
        conn.execute("UPDATE episodes SET first_seen=?, last_seen=? WHERE id=?",
                     (stamp, stamp, episode_id))
        conn.commit()
    directory = store.ARTIFACT_DIR / str(episode_id)
    directory.mkdir(parents=True, exist_ok=True)
    audio = directory / "audio-nfm.mp3"
    audio.write_bytes(b"x" * size)
    with store.connect() as conn:
        conn.execute("INSERT INTO artifacts (episode_id, kind, path, bytes, created_at)"
                     " VALUES (?,?,?,?,?)",
                     (episode_id, "audio-nfm", str(audio), size, stamp))
        conn.commit()
    return episode_id


def dir_exists(episode_id: int) -> bool:
    return (store.ARTIFACT_DIR / str(episode_id)).exists()


# --- fixtures ---------------------------------------------------------------
e_fresh = make_episode(150.000, 1)        # inside the window
e_stale = make_episode(151.000, 40)       # older than RETENTION_DAYS
e_kept = make_episode(152.000, 90)        # old, but favorited
store.set_pinned(e_kept, True)

check("default retention window is 30 days", store.RETENTION_DAYS == 30,
      str(store.RETENTION_DAYS))
check("fresh + stale + favorite are on disk", all(map(dir_exists, (e_fresh, e_stale, e_kept))))

# --- in-flight capture parts are not counted and stop the pass --------------
inflight = store.ARTIFACT_DIR / str(e_fresh) / "capture.part1.iq"
inflight.write_bytes(b"i" * 50_000)      # fresh mtime: lane is still writing

check("artifact_bytes ignores in-flight IQ", store.artifact_bytes() == 2000,
      f"got {store.artifact_bytes()} (3000 with the 50 kB part, 2000 settled unpinned)")
check("inflight_bytes sees the part", store.inflight_bytes() == 50_000,
      str(store.inflight_bytes()))

report = store.enforce_cap(cap_bytes=1500)
check("report flags the in-flight capture", report.get("skipped_inflight") == 1, str(report))
check("ceiling waits for the capture to finish", report.get("over_hard_cap") == 0, str(report))
check("age-based retention still evicts the stale episode", not dir_exists(e_stale))
check("fresh episode survives an in-flight pass", dir_exists(e_fresh))
check("report names retention as the reason", report.get("over_retention") == 1, str(report))
check("report exposes the cutoff", bool(report.get("retention_cutoff")), str(report.get("retention_cutoff")))

# --- settled pass: plan reports what retention would take -------------------
inflight.unlink()
plan = store.retention_plan()
check("plan no longer sees the evicted stale episode", plan.get("stale_with_files") == 0, str(plan))

report = store.enforce_cap()
check("favorite survives a 90-day-old timestamp", dir_exists(e_kept))
check("retention pass has nothing left to do", report.get("over_retention") == 0, str(report))
check("report names the window", report.get("retention_days") == 30, str(report))
check("report exposes the cutoff", bool(report.get("retention_cutoff")), str(report.get("retention_cutoff")))

with store.connect() as conn:
    purged = conn.execute("SELECT purged FROM artifacts WHERE episode_id=?", (e_stale,)).fetchone()[0]
check("evicted rows marked purged", int(purged) == 1, f"purged={purged}")  # from the in-flight pass
check("episode row survives eviction", store.get_episode(e_stale) is not None)

# --- emergency ceiling still works when the tree really is too big ----------
e_big1 = make_episode(160.000, 0.5, size=60_000)
e_big2 = make_episode(161.000, 0.4, size=60_000)
e_big3 = make_episode(162.000, 0.3, size=60_000)
report = store.enforce_cap(cap_bytes=100_000)
check("ceiling evicts fresh episodes when genuinely over", report.get("over_hard_cap", 0) >= 1, str(report))
check("ceiling leaves the tree under the limit", report.get("bytes", 10 ** 9) <= 100_000, str(report))
check("ceiling never touches the favorite", dir_exists(e_kept))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    sys.exit(1)
print("all retention-window checks passed")