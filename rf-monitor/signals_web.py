"""RF Monitor v2 - Signals views.

The main page (``/``) is a signals dashboard: one row per signal episode, grouped
into Strongest / per-type / Latest sections. ``/signals/table`` is the expandable,
filterable table behind every section header. ``/signals/<id>`` is the detail view
with the captured sample. The spectrum heatmap keeps living at ``/spectrum``.
"""

from __future__ import annotations

import csv
import html
import io
import json
import math
import os
import re
import shutil
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask

import signals_store as store
import rf_watchlist

router = APIRouter()
LOCAL_TZ = ZoneInfo("America/New_York")

# ADS-B aircraft have their own page. Left in the signal list they are 1,203 episodes a
# day - 39% of every row - which buried the signals this app exists to show.
EXCLUDED_SOURCE = "adsb-lane"

TYPE_SECTIONS: list[tuple[str, str, tuple[str, ...]]] = [
    ("voice", "VOICE", ("voice",)),
    ("music", "MUSIC", ("music",)),
    ("ism", "ISM SENSORS / RTL_433", ("ism",)),
    ("text", "AIRCRAFT / APRS / PAGER / DIGITAL TEXT",
     ("aircraft", "aprs", "pager", "ft8", "ft4", "acars", "ais")),
    ("satellite", "SATELLITE IMAGES", ("satellite",)),
]

SECTION_CHOICES = [
    ("strongest", "Strongest (today)"),
    ("latest", "Latest"),
    ("all", "Everything"),
    ("voice", "Voice"),
    ("music", "Music"),
    ("ism", "ISM sensors"),
    ("text", "Aircraft / APRS / pager / FT8 / FT4 / ACARS / AIS text"),
    ("satellite", "Satellite images"),
]

CSS = """
:root { color-scheme: dark; --bg:#101418; --panel:#171d22; --line:#2b353d; --text:#e7edf2;
        --muted:#9caab5; --hot:#ffca62; --accent:#63d2ff; --bad:#ff6f91; --good:#7fd88f; }
* { box-sizing:border-box; }
body { margin:0; font-family:Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif;
       background:var(--bg); color:var(--text); }
header { display:flex; align-items:center; justify-content:space-between; gap:16px; padding:10px 22px;
         border-bottom:1px solid var(--line); background:#12181d; position:sticky; top:0; z-index:5; }
header h1 { margin:0; font-size:19px; font-weight:650; letter-spacing:.2px; }
nav { display:flex; gap:6px; }
nav a { padding:7px 11px; font-size:13px; color:var(--text); text-decoration:none;
        border:1px solid #35424c; border-radius:6px; background:#172027; }
nav a:hover { border-color:var(--accent); }
nav a.active { color:var(--hot); border-color:#77613c; background:#20231f; }
main { padding:18px 22px 60px; max-width:1500px; }
.strip { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:18px; }
.stat { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:9px 14px; min-width:120px; }
.stat strong { display:block; font-size:20px; }
.stat span { color:var(--muted); font-size:12px; }
section.block { margin-bottom:22px; }
.blockHead { display:flex; align-items:baseline; justify-content:space-between; gap:12px;
             border-bottom:1px solid var(--line); padding-bottom:6px; margin-bottom:10px; }
.blockHead h2 { margin:0; font-size:14px; letter-spacing:.9px; color:var(--accent); font-weight:700; }
.blockHead .meta { color:var(--muted); font-size:12px; }
.blockHead a { color:var(--hot); font-size:12px; text-decoration:none; border:1px solid #77613c;
               border-radius:6px; padding:4px 9px; background:#20231f; }
.blockHead a:hover { border-color:var(--hot); }
table { width:100%; border-collapse:collapse; font-size:13px; }
th { text-align:left; font-weight:600; color:var(--muted); font-size:11.5px; letter-spacing:.6px;
     text-transform:uppercase; padding:6px 9px; border-bottom:1px solid var(--line); white-space:nowrap; }
th a { color:var(--muted); text-decoration:none; }
th a:hover { color:var(--accent); }
td { padding:7px 9px; border-bottom:1px solid #1e262c; vertical-align:top; }
tr.row { cursor:pointer; }
tr.row:hover td { background:#1b232a; }
td.num { font-variant-numeric:tabular-nums; white-space:nowrap; }
.freq { color:var(--hot); font-weight:600; font-variant-numeric:tabular-nums; }
.snr { color:var(--good); font-variant-numeric:tabular-nums; }
.pill { display:inline-block; border:1px solid #35424c; border-radius:999px; padding:1px 7px;
        font-size:11px; color:var(--text); background:#202a31; margin-left:6px; }
.pill.new { border-color:#77613c; color:var(--hot); background:#20231f; }
.pill.known { border-color:#3a4a58; color:var(--muted); }
.pill.dec { border-color:#2f6b4a; color:var(--good); }
.pill.pin { border-color:#77613c; color:var(--hot); background:#20231f; }
.empty { color:var(--muted); font-size:13px; padding:10px 2px; font-style:italic; }
form.filters { display:flex; flex-wrap:wrap; gap:10px; align-items:flex-end; background:var(--panel);
               border:1px solid var(--line); border-radius:8px; padding:12px; margin-bottom:16px; }
form.filters label { display:flex; flex-direction:column; gap:4px; font-size:11px; color:var(--muted);
                     text-transform:uppercase; letter-spacing:.5px; }
select,input,button { background:#202a31; color:var(--text); border:1px solid #35424c; border-radius:6px;
                      padding:6px 9px; font:inherit; font-size:13px; }
input[type=number] { width:104px; }
button { cursor:pointer; }
button:hover { border-color:var(--accent); }
.btn { display:inline-block; padding:6px 11px; border:1px solid #39758f; border-radius:6px;
       background:#1d4050; color:var(--text); text-decoration:none; font-size:13px; }
.pager { display:flex; gap:10px; align-items:center; margin-top:14px; color:var(--muted); font-size:12px; }
.detailGrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:14px 0 20px; }
.card { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:10px 12px; }
.card span { display:block; color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.5px; }
.card strong { display:block; font-size:16px; margin-top:3px; font-variant-numeric:tabular-nums; }
.panel { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:14px; margin-bottom:16px; }
.panel h3 { margin:0 0 10px; font-size:13px; letter-spacing:.7px; color:var(--accent); text-transform:uppercase; }
.evidence { margin:0; padding-left:18px; line-height:1.6; font-size:13.5px; }
.evidence li { margin-bottom:3px; }
img.spec { width:100%; max-width:1000px; border:1px solid var(--line); border-radius:8px; background:#0c1013; }
/* Custom audio player: Chrome collapses the native control set to a tiny pill
   in a narrow table cell, so the play triangle and time disappear. These
   controls are explicit and keep a 32 px play button no matter the cell width. */
.player { display:flex; align-items:center; gap:8px; margin:3px 0 6px; min-width:240px; }
.player .playBtn { width:32px; height:32px; flex:0 0 32px; padding:0; border-radius:50%;
                   border:1px solid #39758f; background:#1d4050; display:flex;
                   align-items:center; justify-content:center; }
.player .playBtn svg { width:13px; height:13px; fill:#e8eef2; }
.player .playBtn:hover { background:#24536b; border-color:var(--accent); }
.player .playBtn:disabled { opacity:.5; }
.player .time, .player .dur { font-size:12px; color:var(--muted); font-variant-numeric:tabular-nums;
                              flex:0 0 auto; }
.player .time { min-width:42px; text-align:right; }
.player .dur { min-width:42px; }
.player .seek { flex:1 1 110px; min-width:90px; padding:0; height:16px; border-color:#35424c;
                background:transparent; accent-color:var(--accent); }
audio { display:none; }
pre.text { background:#0c1013; border:1px solid var(--line); border-radius:8px; padding:10px;
           white-space:pre-wrap; word-break:break-word; font-size:13px; }
.kv { display:grid; grid-template-columns:220px 1fr; gap:4px 12px; font-size:13px; }
.kv div:nth-child(odd) { color:var(--muted); }
.muted { color:var(--muted); }
.labelRow { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; }
"""


# --------------------------------------------------------------------------- #
# audio player (explicit controls, not the browser's collapsible native set)
# --------------------------------------------------------------------------- #
PLAYER_JS = r"""
(() => {
  const PLAY = '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3.2 1.1 L10.4 6 L3.2 10.9 Z"/></svg>';
  const PAUSE = '<svg viewBox="0 0 12 12" aria-hidden="true"><rect x="2.6" y="1.4" width="2.6" height="9.2"/><rect x="6.8" y="1.4" width="2.6" height="9.2"/></svg>';
  const fmt = (s) => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0'); };
  document.querySelectorAll('.player').forEach((p) => {
    const btn = p.querySelector('.playBtn');
    const seek = p.querySelector('.seek');
    const time = p.querySelector('.time');
    const dur = p.querySelector('.dur');
    let au = null;
    const ensure = () => {
      if (!au) {
        au = new Audio(p.dataset.src);
        au.preload = 'none';
        au.addEventListener('loadedmetadata', () => { dur.textContent = fmt(au.duration); });
        au.addEventListener('timeupdate', () => {
          time.textContent = fmt(au.currentTime);
          if (au.duration) seek.value = (au.currentTime / au.duration) * 100;
        });
        au.addEventListener('ended', () => { btn.innerHTML = PLAY; btn.setAttribute('aria-label', 'Play'); seek.value = 0; });
        au.addEventListener('error', () => { dur.textContent = 'unavailable'; btn.disabled = true; });
      }
      return au;
    };
    btn.addEventListener('click', () => {
      const a = ensure();
      if (a.paused) {
        // A rejected play() is usually the browser's autoplay policy (no user
        // gesture), not a broken file - keep the file labelled and go back to Play.
        a.play().catch(() => { btn.innerHTML = PLAY; btn.setAttribute('aria-label', 'Play'); });
        btn.innerHTML = PAUSE;
        btn.setAttribute('aria-label', 'Pause');
      } else {
        a.pause();
        btn.innerHTML = PLAY;
        btn.setAttribute('aria-label', 'Play');
      }
    });
    seek.addEventListener('input', () => {
      const a = ensure();
      if (a.duration) a.currentTime = (seek.value / 100) * a.duration;
    });
  });
})();
"""


def audio_player(episode_id: int, name: str) -> str:
    """One explicit play button + seek bar + time readout."""
    src = esc(f"/signals/artifact/{int(episode_id)}/{name}")
    return (
        f'<div class="player" data-src="{src}">'
        '<button class="playBtn" type="button" aria-label="Play">'
        '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3.2 1.1 L10.4 6 L3.2 10.9 Z"/></svg>'
        '</button><span class="time">0:00</span>'
        '<input class="seek" type="range" min="0" max="100" value="0" step="0.1" aria-label="Seek">'
        '<span class="dur">--:--</span></div>'
    )


# --------------------------------------------------------------------------- #
# formatting helpers
# --------------------------------------------------------------------------- #
def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def mhz(hz: Any) -> str:
    try:
        value = float(hz) / 1e6
    except (TypeError, ValueError):
        return "-"
    return f"{value:,.3f}" if value < 1000 else f"{value:,.1f}"


def bw_text(hz: Any) -> str:
    try:
        value = float(hz)
    except (TypeError, ValueError):
        return "-"
    if value >= 1e6:
        return f"{value/1e6:.1f} MHz"
    return f"{value/1e3:.0f} kHz"


def snr_text(value: Any) -> str:
    try:
        return f"{float(value):+.1f} dB"
    except (TypeError, ValueError):
        return "-"


def when_text(row: dict[str, Any]) -> str:
    stamp = row.get("last_seen") or row.get("first_seen") or ""
    try:
        dt = store.parse_iso(stamp).astimezone(LOCAL_TZ)
    except Exception:
        return esc(stamp)
    today = datetime.now(LOCAL_TZ).date()
    if dt.date() == today:
        return dt.strftime("%H:%M")
    return dt.strftime("%b %d %H:%M")


def duration_text(row: dict[str, Any]) -> str:
    try:
        first = store.parse_iso(row["first_seen"])
        last = store.parse_iso(row["last_seen"])
    except Exception:
        return "-"
    seconds = max(0, int((last - first).total_seconds()))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds//60}m"
    return f"{seconds/3600:.1f}h"


def decode_text(row: dict[str, Any]) -> str:
    if row.get("decode_status") == "decoded" and row.get("decoded_summary"):
        return f'<span class="pill dec">decoded</span> {esc(row["decoded_summary"])[:110]}'
    status = row.get("decode_status") or "none"
    # "captured" alone used to mean both "not tried yet" and "tried, nothing there",
    # because the decode stage left the status untouched on a negative result. The
    # attempt rows are the truth: no attempt rows = genuinely pending.
    tried = int(row.get("attempt_count") or 0) > 0
    decoders = (row.get("attempt_decoders") or "").replace(",", ", ")
    if status in ("captured", "no_frame") and tried:
        return (f'<span class="muted">tried {esc(decoders)} · no frame</span>'
                if decoders else '<span class="muted">tried · no frame</span>')
    if status == "captured":
        return '<span class="muted">sample captured · decoder pending</span>'
    if status == "unavailable":
        return '<span class="muted">audio purged · undecodable</span>'
    if status == "failed":
        return '<span class="muted">capture failed</span>'
    return '<span class="muted">—</span>'


def shell(title: str, body: str, *, active: str = "signals", refresh: int = 0) -> str:
    meta_refresh = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""

    def nav_item(key: str, href: str, label: str) -> str:
        cls = "active" if key == active else ""
        return f'<a class="{cls}" href="{href}">{label}</a>'

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
{meta_refresh}<title>{esc(title)}</title><style>{CSS}</style></head>
<body>
<header>
  <h1>RF Monitor · Signals</h1>
  <nav>
    {nav_item("signals", "/", "Signals")}
    {nav_item("favorites", "/favorites", "★ Favorites")}
    {nav_item("spectrum", "/spectrum", "Spectrum")}
    {nav_item("watchlist", "/watchlist", "Watchlist")}
    {nav_item("adsb", "/adsb", "ADS-B")}
    {nav_item("health", "/ha-radio-health", "Radio Health")}
  </nav>
</header>
<main>{body}</main>
<script>{PLAYER_JS}</script>
</body></html>"""


# --------------------------------------------------------------------------- #
# shared table rendering
# --------------------------------------------------------------------------- #
def rows_table(rows: list[dict[str, Any]], *, sort: str | None = None, direction: str | None = None,
               params: dict[str, Any] | None = None, limit: int = 0, offset: int = 0,
               total: int | None = None) -> str:
    if not rows:
        return '<div class="empty">No signals match yet.</div>'

    params = dict(params or {})

    def head(label: str, key: str) -> str:
        if sort is None:
            return f"<th>{label}</th>"
        nxt = "asc" if (sort == key and direction != "asc") else "desc"
        arrow = " ▾" if sort == key and direction != "asc" else (" ▴" if sort == key else "")
        q = dict(params, sort=key, direction=nxt, offset=0)
        return f'<th><a href="/signals/table?{urlencode(q)}">{label}{arrow}</a></th>'

    out = [
        "<table><thead><tr>",
        head("Seen", "time"),
        head("Frequency", "freq"),
        head("Strength", "snr"),
        "<th>Bandwidth</th>",
        "<th>What I think it is</th>",
        "<th>Decode</th>",
        head("Duration", "duration"),
        "</tr></thead><tbody>",
    ]
    for row in rows:
        pills = ""
        if row.get("is_new"):
            pills += '<span class="pill new">NEW</span>'
        if row.get("class") == "known":
            pills += f'<span class="pill known">{esc(row.get("known_emitter") or "known band")}</span>'
        conf = row.get("confidence")
        conf_pill = f'<span class="pill">{esc(conf)}</span>' if conf else ""
        out.append(
            f'<tr class="row" onclick="location.href=\'/signals/{int(row["id"])}\'">'
            f'<td class="num">{when_text(row)}</td>'
            f'<td class="num freq">{mhz(row["freq_hz"])} MHz</td>'
            f'<td class="num snr">{snr_text(row.get("peak_snr_db"))}</td>'
            f'<td class="num">{bw_text(row.get("bandwidth_hz"))}</td>'
            f'<td>{esc(row.get("likely") or "unclassified")}{conf_pill}{pills}</td>'
            f"<td>{decode_text(row)}</td>"
            f'<td class="num">{duration_text(row)} <span class="muted">×{int(row.get("sightings") or 1)}</span></td>'
            "</tr>"
        )
    out.append("</tbody></table>")

    if limit and total is not None:
        shown_from = offset + 1 if rows else 0
        shown_to = offset + len(rows)
        prev_q = dict(params, offset=max(0, offset - limit), limit=limit)
        next_q = dict(params, offset=offset + limit, limit=limit)
        prev_link = (f'<a class="btn" href="/signals/table?{urlencode(prev_q)}">← previous</a>'
                     if offset > 0 else "")
        next_link = (f'<a class="btn" href="/signals/table?{urlencode(next_q)}">next →</a>'
                     if shown_to < total else "")
        out.append(
            f'<div class="pager"><span>{shown_from}–{shown_to} of {total}</span>{prev_link}{next_link}</div>'
        )
    return "".join(out)


def section_block(title: str, rows: list[dict[str, Any]], *, section_key: str, empty_note: str) -> str:
    body = rows_table(rows) if rows else f'<div class="empty">{esc(empty_note)}</div>'
    return (
        f'<section class="block"><div class="blockHead">'
        f"<h2>{esc(title)}</h2>"
        f'<div><span class="meta">{len(rows)} shown</span> '
        f'<a href="/signals/table?section={section_key}">View all →</a></div>'
        f"</div>{body}</section>"
    )


# --------------------------------------------------------------------------- #
# pages
# --------------------------------------------------------------------------- #
def storage_text() -> str:
    used = store.artifact_bytes()
    if used >= 1024 ** 3:
        return f"{used/1024**3:,.2f} GB"
    return f"{used/1e6:,.1f} MB"


def render_dashboard() -> str:
    counts = store.dashboard_counts(exclude_source=EXCLUDED_SOURCE)
    strongest = store.query_episodes(section="strongest", limit=10, sort="snr", direction="desc",
                                     exclude_source=EXCLUDED_SOURCE)
    latest = store.query_episodes(section="latest", limit=50, sort="time", direction="desc",
                                  exclude_source=EXCLUDED_SOURCE)

    blocks = [section_block("STRONGEST SIGNALS (ACTIVE TODAY, BY SNR)", strongest,
                            section_key="strongest",
                            empty_note="Nothing above the noise floor yet today.")]
    for key, title, types in TYPE_SECTIONS:
        rows = store.query_episodes(decode_types=list(types), limit=20, sort="time", direction="desc",
                                    exclude_source=EXCLUDED_SOURCE)
        blocks.append(section_block(title, rows, section_key=key,
                                    empty_note=f"No {title.lower()} decoded yet — decoder lands in the next phase."))
    blocks.append(section_block("LATEST (50)", latest, section_key="latest",
                                empty_note="No signals recorded yet."))

    last_scan = store.local_iso(counts["last_seen"]) if counts.get("last_seen") else "never"
    strip = f"""
<div class="strip">
  <div class="stat"><strong>{counts['today_total']}</strong><span>signals today</span></div>
  <div class="stat"><strong>{counts['today_new']}</strong><span>new vs last 7 days</span></div>
  <div class="stat"><strong>{counts['today_decoded']}</strong><span>decoded today</span></div>
  <div class="stat"><strong>{storage_text()}</strong><span>sample storage (cap {store.CAP_BYTES/1024**3:,.1f} GB)</span></div>
  <div class="stat"><strong style="font-size:13px">{esc(last_scan)}</strong><span>last scan (ET)</span></div>
</div>
<div class="muted" style="margin:-4px 0 14px;font-size:12px">
  ADS-B aircraft are not in this list — they live on the <a href="/adsb" style="color:var(--hot);text-decoration:none">ADS-B page</a>.
  Duration counts from when a signal was first heard, so a station active all week shows its lifetime, not today's time.
</div>"""
    return shell("RF Monitor · Signals", strip + "".join(blocks), active="signals", refresh=60)


def _parse_dt(value: str | None) -> str | None:
    if not value:
        return None
    try:
        naive = datetime.fromisoformat(value)
    except ValueError:
        return None
    if naive.tzinfo is None:
        naive = naive.replace(tzinfo=LOCAL_TZ)
    return store.to_iso(naive)


def _filter_args(
    section: str, decode_type: str, klass: str, band: str, fmin: str, fmax: str,
    dt_from: str, dt_to: str, min_snr: str, decoded: str, search: str,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"section": section if section in dict(SECTION_CHOICES) else "all"}
    if section in ("voice", "music", "ism", "satellite"):
        kwargs["decode_type"] = section
    elif section == "text":
        kwargs["decode_types"] = ["aircraft", "aprs", "pager", "ft8", "ft4", "acars", "ais"]
    if decode_type:
        kwargs["decode_type"] = decode_type
    if klass:
        kwargs["klass"] = klass
    if band:
        kwargs["band"] = band
    try:
        if fmin:
            kwargs["freq_min_hz"] = int(float(fmin) * 1e6)
        if fmax:
            kwargs["freq_max_hz"] = int(float(fmax) * 1e6)
    except ValueError:
        pass
    seen_after = _parse_dt(dt_from)
    seen_before = _parse_dt(dt_to)
    if seen_after:
        kwargs["seen_after"] = seen_after
    if seen_before:
        kwargs["seen_before"] = seen_before
    if min_snr:
        try:
            kwargs["min_snr"] = float(min_snr)
        except ValueError:
            pass
    if decoded in ("1", "true", "on", "yes"):
        kwargs["decoded_only"] = True
    if search:
        kwargs["search"] = search
    return kwargs


def render_table(
    section: str, decode_type: str, klass: str, band: str, fmin: str, fmax: str,
    dt_from: str, dt_to: str, min_snr: str, decoded: str, search: str,
    sort: str, direction: str, limit: int, offset: int,
) -> str:
    kwargs = _filter_args(section, decode_type, klass, band, fmin, fmax, dt_from, dt_to, min_snr, decoded, search)
    kwargs["exclude_source"] = EXCLUDED_SOURCE
    rows = store.query_episodes(**kwargs, sort=sort, direction=direction, limit=limit, offset=offset)
    total = store.count_episodes(**kwargs)

    params = {
        "section": section, "decode_type": decode_type, "class": klass, "band": band,
        "fmin": fmin, "fmax": fmax, "from": dt_from, "to": dt_to, "min_snr": min_snr,
        "decoded": decoded, "search": search, "sort": sort, "direction": direction, "limit": limit,
    }
    params = {k: v for k, v in params.items() if v not in (None, "")}

    def option_list(choices: list[tuple[str, str]], current: str) -> str:
        return "".join(
            f'<option value="{esc(v)}"{" selected" if v == current else ""}>{esc(l)}</option>'
            for v, l in choices
        )

    form = f"""
<form class="filters" method="get" action="/signals/table">
  <label>Section<select name="section">{option_list(SECTION_CHOICES, section)}</select></label>
  <label>Type<select name="decode_type">
    <option value=""{" selected" if not decode_type else ""}>any</option>
    {option_list([("voice","voice"),("music","music"),("ism","ism"),("aircraft","aircraft"),
                  ("aprs","aprs"),("pager","pager"),("satellite","satellite"),
                  ("ft8","ft8"),("ft4","ft4"),("acars","acars"),("ais","ais")], decode_type)}
  </select></label>
  <label>Class<select name="class">
    <option value=""{" selected" if not klass else ""}>any</option>
    {option_list([("unexplained","unexplained"),("known","known band")], klass)}
  </select></label>
  <label>Band contains<input name="band" value="{esc(band)}" placeholder="FM, Wi-Fi…" size="12" /></label>
  <label>Freq min (MHz)<input type="number" step="0.001" name="fmin" value="{esc(fmin)}" /></label>
  <label>Freq max (MHz)<input type="number" step="0.001" name="fmax" value="{esc(fmax)}" /></label>
  <label>Seen from<input type="datetime-local" name="from" value="{esc(dt_from)}" /></label>
  <label>Seen to<input type="datetime-local" name="to" value="{esc(dt_to)}" /></label>
  <label>Min SNR (dB)<input type="number" step="0.5" name="min_snr" value="{esc(min_snr)}" /></label>
  <label>Search<input name="search" value="{esc(search)}" placeholder="text…" size="14" /></label>
  <label>Rows<select name="limit">{option_list([("25","25"),("50","50"),("100","100"),("250","250")], str(limit))}</select></label>
  <label>&nbsp;<span><input type="checkbox" name="decoded" value="1"{" checked" if decoded in ("1","true","on","yes") else ""} /> decoded only</span></label>
  <input type="hidden" name="sort" value="{esc(sort)}" />
  <input type="hidden" name="direction" value="{esc(direction)}" />
  <button type="submit">Apply</button>
  <a class="btn" href="/signals/export.csv?{urlencode(params)}">Export CSV</a>
</form>"""

    body = f"""
<div class="blockHead"><h2>SIGNALS TABLE</h2>
  <div class="meta">{total} matching · showing {len(rows)}</div></div>
{form}
{rows_table(rows, sort=sort, direction=direction, params=params, limit=limit, offset=offset, total=total)}
"""
    return shell("RF Monitor · Signals table", body, active="signals")


def _capture_stamp_local(stamp: str) -> str:
    """'20261113T000502Z' (capture.json) -> '2026-11-13 19:05:02 EST'."""
    try:
        return (datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
                .replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)
                .strftime("%Y-%m-%d %H:%M:%S %Z"))
    except Exception:
        return stamp


# --------------------------------------------------------------------------- #
# recordings at one frequency (watchlist drill-down)
# --------------------------------------------------------------------------- #
# A recording's frequency is NOT episodes.freq_hz: the blob tracker rewrites that
# column every sweep (one episode drifted 139 -> 140 -> 144 MHz), so matching a
# watchlist entry on it would list recordings that were never captured there.
# The truth is in the artifact itself, in this order:
#   filename kHz   audio-am-144390kHz-20261202T120451Z.mp3, acars-130425khz-...
#   demod_freq_hz  what the episode was tuned to at capture time
#   capture_id     classic captures end in the Hz they ran at (...Z-144000000)
# episodes.freq_hz is only a last resort and is labelled as such on the page.
_KHZ_IN_NAME = re.compile(r"-(\d{3,7})kHz-", re.IGNORECASE)
_STAMP_IN_NAME = re.compile(r"-(\d{8}T\d{6}Z)\.")
_CAPTURE_HZ_SUFFIX = re.compile(r"-(\d{6,10})$")

# 5 kHz is wider than a recording's tuning error and narrower than the 25 kHz
# channel spacing in the airband, so 122.725 and 122.750 do not merge.
REC_TOLERANCE_HZ = int(os.environ.get("RF_RECORDINGS_TOL_HZ", "5000"))
REC_MODES = {"audio-am": "AM", "audio-nfm": "NFM", "audio-wfm": "WFM", "audio-12500": "ACARS 12.5 kHz"}


def _is_adsb(row: dict[str, Any]) -> bool:
    return row.get("source") == EXCLUDED_SOURCE or row.get("decode_type") == "aircraft"


def _recording_freq_hz(row: dict[str, Any]) -> tuple[int | None, str]:
    """(frequency the recording was captured at, where that came from)."""
    name = Path(row["path"]).name
    match = _KHZ_IN_NAME.search(name)
    if match:
        return int(match.group(1)) * 1000, "filename"
    if row.get("demod_freq_hz"):
        return int(row["demod_freq_hz"]), "capture"
    match = _CAPTURE_HZ_SUFFIX.search(str(row.get("capture_id") or ""))
    if match:
        return int(match.group(1)), "capture id"
    if row.get("freq_hz"):
        return int(row["freq_hz"]), "episode freq (can drift)"
    return None, ""


def _audio_artifact_rows() -> list[dict[str, Any]]:
    """Every stored audio artifact with the episode fields needed to date it."""
    with store.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT a.id AS artifact_id, a.episode_id, a.kind, a.path, a.bytes, a.created_at,"
            " e.freq_hz, e.demod_freq_hz, e.capture_id, e.decode_type, e.decode_status,"
            " e.decoded_summary, e.likely, e.voice_verdict, e.voice_speech_pct,"
            " e.voice_max_prob, e.source"
            " FROM artifacts a JOIN episodes e ON e.id = a.episode_id"
            " WHERE a.purged = 0 AND a.kind LIKE 'audio-%'"
            " ORDER BY a.created_at DESC, a.id DESC")]


def recordings_at(freq_hz: int, *, tol_hz: int | None = None,
                  limit: int = 200) -> tuple[int, list[dict[str, Any]]]:
    """All audio recordings captured at one frequency, newest first.

    Returns (total matched, up to `limit` rows). ADS-B aircraft rows are excluded:
    they have their own page and never carry audio.
    """
    tol = REC_TOLERANCE_HZ if tol_hz is None else int(tol_hz)
    matched: list[dict[str, Any]] = []
    for row in _audio_artifact_rows():
        if _is_adsb(row):
            continue
        hz, how = _recording_freq_hz(row)
        if hz is None or abs(hz - int(freq_hz)) > tol:
            continue
        row["recording_freq_hz"] = hz
        row["freq_from"] = how
        matched.append(row)
    return len(matched), matched[:max(1, int(limit))]


def _recording_transcript(row: dict[str, Any]) -> str:
    """The transcript written for THIS clip, matched on the capture stamp.

    Scanner segments write transcript-<kHz>-<stamp>.txt next to the audio with the
    same <stamp>, so the text belongs to the file the player serves. Episode-level
    capture.json only describes the newest capture and would mislabel older clips.
    """
    stamp = _STAMP_IN_NAME.search(Path(row["path"]).name)
    if not stamp:
        return ""
    for candidate in Path(row["path"]).parent.glob(f"transcript-*{stamp.group(1)}.txt"):
        try:
            return candidate.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
    return ""


def _size_text(num: int | None) -> str:
    try:
        value = float(num or 0)
    except (TypeError, ValueError):
        return "-"
    if value >= 1e6:
        return f"{value / 1e6:.1f} MB"
    return f"{value / 1e3:.0f} kB"


def _recording_heard(row: dict[str, Any]) -> str:
    """What the lane heard in this clip: transcript, decoded frame, or VAD verdict."""
    text = _recording_transcript(row)
    if text:
        return f'<span class="pill dec">transcript</span> {esc(text[:220])}'
    if row.get("decode_status") == "decoded" and row.get("decoded_summary"):
        return f'<span class="pill dec">{esc(row.get("decode_type") or "decoded")}</span> ' \
               f'{esc(row["decoded_summary"])[:220]}'
    verdict = (row.get("voice_verdict") or "").lower()
    label = {
        "voice": f'voice {float(row.get("voice_speech_pct") or 0):.0f}% of frames',
        "uncertain": "voice uncertain",
        "none": "no voice detected",
    }.get(verdict, "")
    if label:
        return f'<span class="pill">{esc(label)}</span>'
    return f'<span class="muted">{esc(row.get("likely") or "not classified")}</span>'


def render_recordings(freq_hz: int, label: str = "", limit: int = 200) -> str:
    total, rows = recordings_at(freq_hz, limit=limit)
    heading = f"{mhz(freq_hz)} MHz"
    title_line = f"<b>{esc(label)}</b>" if label else ""

    if rows:
        body_rows = "".join(
            f'<tr><td class="num">{esc(store.local_iso(row["created_at"]) if row.get("created_at") else "-")}</td>'
            f'<td class="num">{mhz(row["recording_freq_hz"])} MHz</td>'
            f'<td>{esc(REC_MODES.get(row["kind"], row["kind"]))}</td>'
            f'<td class="num">{_size_text(row.get("bytes"))}</td>'
            f'<td>{_recording_heard(row)}</td>'
            f'<td>{audio_player(row["episode_id"], Path(row["path"]).name)}'
            f'<a class="btn" href="/signals/{int(row["episode_id"])}">signal page</a></td></tr>'
            for row in rows
        )
        table = (
            "<table><thead><tr><th>Recorded (ET)</th><th>Frequency</th><th>Mode</th>"
            "<th>Size</th><th>What it heard</th><th>Listen</th></tr></thead>"
            f"<tbody>{body_rows}</tbody></table>"
        )
    else:
        table = ('<div class="empty">No audio stored at this frequency yet. Either no lane has '
                 'captured it since its last pass, or the audio was evicted by the '
                 f'{store.RETENTION_DAYS}-day retention window.</div>')

    shown = "" if total <= len(rows) else (
        f' · newest {len(rows)} shown · '
        f'<a href="/recordings?{urlencode({"freq_hz": freq_hz, "label": label, "limit": min(1000, total)})}">'
        f'show all {total}</a>'
    )
    body = f"""
<div class="blockHead"><h2>RECORDINGS AT {esc(heading)}</h2>
  <div class="meta">{total} stored{shown}</div></div>
<div class="panel"><h3>{title_line or "Everything captured here"}</h3>{table}
  <div class="muted" style="font-size:12.5px">One row per audio artifact. Frequency is the
  frequency the clip was captured at (filename kHz, then the capture's own tuning) within
  ±{REC_TOLERANCE_HZ / 1000:.1f} kHz — not the episode's mutable <i>freq_hz</i>, which the sweep
  rewrites. ADS-B aircraft rows are excluded; they live on the ADS-B page. Audio is kept for
  {store.RETENTION_DAYS} days from its last activity.</div>
  <div class="labelRow"><a class="btn" href="/watchlist">← back to watchlist</a>
  <a class="btn" href="/signals/table?fmin={freq_hz / 1e6:.3f}&fmax={freq_hz / 1e6:.3f}">related signals in the table</a></div>
</div>"""
    return shell(f"RF Monitor · recordings at {heading}", body, active="watchlist")


# --------------------------------------------------------------------------- #
# decoded data at one frequency (APRS / AX.25 packets)
# --------------------------------------------------------------------------- #
# APRS is packet data: the audio is just the 1200 Bd AFSK carrier, so a
# recordings list is the wrong drill-down. The decoder already stores the frame
# text in episodes.decoded_summary, e.g.
#   NFM audio 5.0s @ 144.390 MHz (+10 dB; AFSK1200: fm N2ARC-0 to APJYC1-0 via
#   WIDE1-1 UI^ pid=F0 =4019.39N/07438.29W+iGate ...)
# so parse the frame out and show packets, not clips.
APRS_FRAME_IN_SUMMARY = re.compile(r"AFSK\d+\s*:\s*(?P<frame>.+?)\)?\s*$", re.IGNORECASE)
AX25_HEADER = re.compile(r"^fm\s+(?P<src>\S+)\s+to\s+(?P<dst>\S+)\s+via\s+(?P<path>\S+)\s+(?P<ftype>\S+)")
APRS_POSITION = re.compile(
    r"[=!](?P<lat>\d{2})(?P<latmin>\d{2}\.\d{2})(?P<ns>[NS])/"
    r"(?P<lon>\d{3})(?P<lonmin>\d{2}\.\d{2})(?P<ew>[EW])"
)
# direwolf prints non-printable frame bytes as [0xEF] tokens, and a truncated
# summary can end mid-token ([0xD) - strip both, plus stray \xNN and backslashes.
AX25_BINARY_TOKEN = re.compile(r"\[0x[0-9A-Fa-f]{0,2}\]?|\\x[0-9A-Fa-f]{0,2}|\\\\")

DATA_DECODERS = {"aprs": "APRS packets"}


def parse_ax25(summary: str) -> dict[str, Any]:
    """Source, destination, digipeater path, frame type and payload from one frame."""
    match = APRS_FRAME_IN_SUMMARY.search(str(summary or ""))
    if not match:
        return {}
    frame = match.group("frame").rstrip(")")
    parsed: dict[str, Any] = {"frame": frame, "payload": frame}
    header = AX25_HEADER.match(frame)
    if header:
        parsed.update(src=header.group("src"), dst=header.group("dst"),
                      path=header.group("path"), ftype=header.group("ftype"))
        parsed["payload"] = frame[header.end():].strip()
    payload = parsed["payload"]
    position = APRS_POSITION.search(payload)
    if position:
        parsed["lat"] = f"{int(position.group('lat'))}°{position.group('latmin')}′{position.group('ns')}"
        parsed["lon"] = f"{int(position.group('lon'))}°{position.group('lonmin')}′{position.group('ew')}"
        comment = AX25_BINARY_TOKEN.sub("·", payload[position.end():].lstrip("+-> ").strip())
        parsed["comment"] = re.sub(r"(·\s*)+$", "", re.sub(r"·{2,}", "·", comment)).strip()
    return parsed


def decode_records(freq_hz: int, decoder: str, *, tol_hz: int | None = None) -> list[dict[str, Any]]:
    """Decoded frames of one type stored at one frequency, newest first."""
    tol = REC_TOLERANCE_HZ if tol_hz is None else int(tol_hz)
    with store.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT e.id, e.freq_hz, e.demod_freq_hz, e.decode_type, e.decode_status,"
            " e.decoded_summary, e.peak_snr_db, e.first_seen, e.last_seen, e.source,"
            " (SELECT COUNT(*) FROM artifacts a WHERE a.episode_id = e.id AND a.purged = 0"
            "    AND a.kind LIKE 'audio-%') AS clips"
            " FROM episodes e"
            " WHERE e.decode_type = ? AND e.decode_status = 'decoded'"
            "   AND (abs(COALESCE(e.demod_freq_hz, -1) - ?) <= ?"
            "        OR abs(COALESCE(e.freq_hz, -1) - ?) <= ?)"
            " ORDER BY e.last_seen DESC",
            (decoder, int(freq_hz), tol, int(freq_hz), tol))]


def render_decode_data(freq_hz: int, decoder: str, label: str = "") -> str:
    rows = decode_records(freq_hz, decoder)
    clips, _ = recordings_at(freq_hz, limit=1)
    heading = f"{mhz(freq_hz)} MHz"
    title = DATA_DECODERS.get(decoder, decoder.upper())
    label_line = f"<b>{esc(label)}</b> — " if label else ""
    callsigns = sorted({parse_ax25(r.get("decoded_summary") or "").get("src") or "?"
                        for r in rows})

    if rows:
        body_rows = []
        for row in rows:
            parsed = parse_ax25(row.get("decoded_summary") or "")
            where = ""
            if parsed.get("lat"):
                where = f"{parsed['lat']} {parsed['lon']}"
            detail = parsed.get("comment") or parsed.get("payload") or ""
            body_rows.append(
                f'<tr><td class="num">{esc(store.local_iso(row["first_seen"]))}</td>'
                f'<td class="num"><b>{esc(parsed.get("src") or "?")}</b></td>'
                f'<td class="num">{esc(parsed.get("dst") or "?")}</td>'
                f'<td class="num">{esc(parsed.get("path") or "—")}</td>'
                f'<td>{esc(parsed.get("ftype") or "—")}</td>'
                f'<td>{esc(where)}{(" · " + esc(detail[:160])) if detail else ""}</td>'
                f'<td class="num">{snr_text(row.get("peak_snr_db"))}</td>'
                f'<td><a class="btn" href="/signals/{int(row["id"])}">signal page</a></td></tr>'
            )
        table = (
            "<table><thead><tr><th>Recorded (ET)</th><th>From</th><th>To</th><th>Via</th>"
            "<th>Frame</th><th>Position / content</th><th>SNR</th><th></th></tr></thead>"
            f"<tbody>{''.join(body_rows)}</tbody></table>"
        )
        heard = f" · heard: {esc(', '.join(callsigns))}" if callsigns else ""
    else:
        table = ('<div class="empty">No decoded frames stored for this frequency yet. '
                 'The lane captured audio but nothing parsed into a packet.</div>')
        heard = ""

    body = f"""
<div class="blockHead"><h2>{esc(title.upper())} AT {esc(heading)}</h2>
  <div class="meta">{len(rows)} decoded packet(s) · {clips} audio capture(s) at this frequency{heard}</div></div>
<div class="panel"><h3>{label_line or "Packets heard here"}</h3>{table}
  <div class="muted" style="font-size:12.5px">One row per decoded frame, newest first. The audio
  behind it is only the 1200 Bd AFSK carrier, so it is not listed as a recording. Frames are matched
  on the frequency they were captured at (±{REC_TOLERANCE_HZ / 1000:.1f} kHz). The watchlist scanner
  dwells ~5 s per ~40 s cycle, so short APRS bursts are easily missed: a dedicated long-dwell
  listener on one dongle hears far more than these passes do.</div>
  <div class="labelRow"><a class="btn" href="/watchlist">← back to watchlist</a></div>
</div>"""
    return shell(f"RF Monitor · {title} at {heading}", body, active="watchlist")



def render_detail(episode: dict[str, Any]) -> str:
    artifacts = {a["kind"]: a for a in episode.get("artifacts", [])}
    features = {}
    if episode.get("features_json"):
        try:
            features = json.loads(episode["features_json"])
        except Exception:
            features = {}

    # peak_snr_db is measured against the spectrum-wide floor; recover that floor
    # exactly from the absolute level so the sentence cannot misstate the baseline.
    global_floor = None
    try:
        global_floor = float(episode["peak_rssi_db"]) - float(episode["peak_snr_db"])
    except (TypeError, ValueError, KeyError):
        pass
    evidence = [
        (f"Averages {snr_text(episode.get('peak_snr_db'))} above the spectrum noise floor "
         f"({global_floor:.1f} dB) across {int(episode.get('n_bins') or 1)} × 500 kHz bins; "
         f"this bin's own 6 h median is {episode.get('floor_db'):.1f} dB.")
        if global_floor is not None and episode.get("floor_db") is not None else "",
        f"Occupied roughly {bw_text(episode.get('bandwidth_hz'))} across {int(episode.get('n_bins') or 1)} × 1 MHz sweep bin(s).",
        f"On-air {float(episode.get('duty') or 0)*100:.0f}% of the observation window "
        f"({'continuous carrier' if float(episode.get('duty') or 0) >= 0.5 else 'intermittent bursts'}).",
        f"Seen {int(episode.get('sightings') or 1)} sweep passes between "
        f"{store.local_iso(episode['first_seen'])} and {store.local_iso(episode['last_seen'])} ET.",
        "Not matched to a known broadcast / Wi-Fi / cellular block." if episode.get("class") == "unexplained"
        else f"Inside a known block: {episode.get('known_emitter') or episode.get('band')}.",
        "Not heard at this frequency in the previous 7 days." if episode.get("is_new")
        else "Heard at this frequency before (not new).",
    ]
    if features.get("traits"):
        evidence.append("Measured traits: " + ", ".join(features["traits"]) + ".")
    if features.get("spectral_flatness") is not None:
        evidence.append(
            f"Spectral flatness {features['spectral_flatness']} "
            f"(higher = more noise/spread, lower = cleaner carrier)."
        )
    evidence_html = "".join(f"<li>{esc(e)}</li>" for e in evidence if e)

    media: list[str] = []
    if "png" in artifacts:
        media.append(
            f'<div class="panel"><h3>Spectrogram sample</h3>'
            f'<img class="spec" src="/signals/artifact/{int(episode["id"])}/spectrum.png" alt="spectrogram" /></div>'
        )
    audio_bits = []
    capture_bundle: dict[str, Any] = {}
    for mode, label in (("audio-am", "AM"), ("audio-nfm", "NFM"), ("audio-wfm", "WFM")):
        if mode in artifacts:
            path = Path(artifacts[mode]["path"])
            name = path.name
            # capture.json is written in the same call as the audio it names, so the
            # transcript in it belongs to the clip this player is serving.
            if not capture_bundle:
                try:
                    capture_bundle = json.loads((path.parent / "capture.json").read_text())
                except (OSError, ValueError):
                    capture_bundle = {}
            audio_bits.append(
                f'<div><strong>{label}</strong> demodulated audio'
                f'{audio_player(episode["id"], name)}</div>'
            )
    if audio_bits:
        media.append('<div class="panel"><h3>Audio sample</h3>' + "".join(audio_bits) +
                     '<div class="muted" style="font-size:12px">Static or noise instead of voice means the signal is '
                     'digital, encrypted, or not an audio modulation.</div></div>')
        cap_stamp = (capture_bundle.get("transcript_capture_started_at")
                     or (capture_bundle.get("capture") or {}).get("started_at") or "")
        asr_meta = capture_bundle.get("asr") or {}
        transcript = str(capture_bundle.get("transcript") or "").strip()
        if transcript:
            body_html = f'<pre class="text">{esc(transcript)}</pre>'
        elif asr_meta.get("reason"):
            body_html = (f'<div class="muted">no speech decoded in this capture '
                         f'({esc(asr_meta["reason"])}) — the audio above is kept anyway.</div>')
        else:
            body_html = '<div class="muted">no transcript stored for this capture.</div>'
        when = f"capture {esc(_capture_stamp_local(cap_stamp))}" if cap_stamp else "this capture"
        lang_p = asr_meta.get("language_probability")
        conf = (f" · language {esc(str(asr_meta.get('language') or '?'))}"
                f" p={esc(str(lang_p))}") if lang_p is not None else ""
        media.append(f'<div class="panel"><h3>Transcript</h3>'
                     f'<div class="muted" style="font-size:12px">{when}{conf}</div>'
                     f'{body_html}</div>')
    if "iq" in artifacts:
        name = Path(artifacts["iq"]["path"]).name
        media.append(f'<div class="panel"><h3>Raw IQ</h3><a class="btn" href="/signals/artifact/{int(episode["id"])}/{esc(name)}">'
                     f'download {esc(name)}</a></div>')
    if not media:
        purged = episode.get("purged") or []
        if purged:
            purged_mb = sum(int(p.get("bytes") or 0) for p in purged) / 1e6
            media.append(
                f'<div class="panel"><h3>Sample</h3><div class="empty">'
                f'Audio was evicted — {len(purged)} files ({purged_mb:.1f} MB) were deleted, so '
                f'this capture cannot be played back. Unfavorited audio is kept for '
                f'{store.RETENTION_DAYS} days after its last activity (or until the '
                f'{store.HARD_CAP_BYTES / 1e9:.1f} GB emergency ceiling is hit). The transcript '
                f'below survived because it is a database row. Favorite a recording to keep it '
                f'past the retention window.'
                f'</div></div>'
            )
        else:
            media.append('<div class="panel"><h3>Sample</h3><div class="empty">No capture stored for this signal yet — '
                         'it has not been picked up by the characterizer.</div></div>')

    # Same-frequency history: this episode is one capture, the operator usually wants
    # every clip/frame captured at that frequency. Keyed on the capture tuning, not freq_hz.
    # APRS is packet data - point at the packet view, not the audio list.
    detail_freq = int(episode.get("demod_freq_hz") or episode.get("freq_hz") or 0)
    detail_decoder = (episode.get("decode_type") or "").lower()
    if detail_freq:
        if detail_decoder in DATA_DECODERS:
            frames = decode_records(detail_freq, detail_decoder)
            if len(frames) > 1:
                media.append(
                    f'<div class="panel"><h3>Packets at this frequency</h3>'
                    f'<a class="btn" href="/data?{urlencode({"freq_hz": detail_freq, "decoder": detail_decoder})}">'
                    f'all {len(frames)} decoded {esc(DATA_DECODERS[detail_decoder])} at {mhz(detail_freq)} MHz →</a>'
                    f'<div class="muted" style="font-size:12px">Same-frequency packet history, not just '
                    f'this episode.</div></div>'
                )
        else:
            same_total, _ = recordings_at(detail_freq, limit=1)
            if same_total > 1:
                media.append(
                    f'<div class="panel"><h3>Recordings at this frequency</h3>'
                    f'<a class="btn" href="/recordings?{urlencode({"freq_hz": detail_freq})}">'
                    f'all {same_total} recordings at {mhz(detail_freq)} MHz →</a>'
                    f'<div class="muted" style="font-size:12px">Same-frequency history across '
                    f'episodes, not just this one.</div></div>'
                )

    if episode.get("decode_status") == "decoded":
        media.append(f'<div class="panel"><h3>Decoded</h3><pre class="text">{esc(episode.get("decoded_summary"))}</pre></div>')

    attempts = episode.get("attempts") or []
    attempt_rows = "".join(
        f"<tr><td>{esc(a.get('decoder'))}</td><td>{esc(a.get('status'))}</td>"
        f"<td>{esc(a.get('detail'))}</td><td class='num'>{esc(store.local_iso(a.get('started_at')))}</td></tr>"
        for a in attempts
    ) or "<tr><td colspan='4' class='muted'>no decode attempts yet</td></tr>"

    labels = episode.get("labels") or []
    label_html = "".join(
        f'<div class="muted">labeled <b>{esc(l["label"])}</b> {esc(l.get("note") or "")} · {esc(store.local_iso(l["created_at"]))}</div>'
        for l in labels
    ) or '<div class="muted">not labeled yet</div>'

    grid = f"""
<div class="detailGrid">
  <div class="card"><span>Frequency</span><strong>{mhz(episode['freq_hz'])} MHz</strong></div>
  <div class="card"><span>Strength (in-band avg)</span><strong>{snr_text(episode.get('peak_snr_db'))}</strong></div>
  <div class="card"><span>Bandwidth</span><strong>{bw_text(episode.get('bandwidth_hz'))}</strong></div>
  <div class="card"><span>Score</span><strong>{float(episode.get('score') or 0):.0f}/100</strong></div>
  <div class="card"><span>On-air</span><strong>{float(episode.get('duty') or 0)*100:.0f}%</strong></div>
  <div class="card"><span>Sightings</span><strong>{int(episode.get('sightings') or 1)}</strong></div>
  <div class="card"><span>Class</span><strong>{esc(episode.get('class'))}</strong></div>
  <div class="card"><span>First seen</span><strong style="font-size:12px">{esc(store.local_iso(episode['first_seen']))}</strong></div>
  <div class="card"><span>Last seen</span><strong style="font-size:12px">{esc(store.local_iso(episode['last_seen']))}</strong></div>
</div>"""

    verdict = f"""
<div class="panel"><h3>What I think it is</h3>
  <div style="font-size:17px;margin-bottom:6px">{esc(episode.get('likely') or 'unclassified RF energy')}
    <span class="pill">{esc(episode.get('confidence') or 'low')}</span>
    {f'<span class="pill new">NEW</span>' if episode.get('is_new') else ''}
  </div>
  <div class="muted" style="font-size:12.5px">Band: {esc(episode.get('band') or 'unmatched')} · 
    {esc(episode.get('known_emitter') or 'not a known emitter')}</div>
</div>
<div class="panel"><h3>Why this was flagged</h3><ul class="evidence">{evidence_html}</ul></div>"""

    label_form = f"""
<div class="panel"><h3>Label this signal</h3>
  <form method="post" action="/signals/{int(episode['id'])}/label">
    <div class="labelRow">
      <select name="label">
        <option value="known">known emitter — stop reporting it</option>
        <option value="notable">notable — keep, worth watching</option>
        <option value="ignore">ignore — suppress this frequency</option>
      </select>
      <input name="note" placeholder="note (e.g. neighbour's weather station)" size="34" />
      <button type="submit">Save label</button>
    </div>
  </form>{label_html}
</div>"""

    already = rf_watchlist.entry_for_freq(int(episode["freq_hz"]))
    if already:
        already_html = (f'<span class="muted" style="font-size:12.5px">already on the watchlist · '
                        f'radio {esc(already.get("radio") or "unassigned")} · '
                        f'{"enabled" if already.get("enabled") else "disabled"}</span>')
    else:
        already_html = ""
    episode_id = int(episode["id"])
    episode_dir = store.ARTIFACT_DIR / str(episode_id)
    has_files = episode_dir.is_dir() and any(episode_dir.iterdir())
    if episode.get("pinned"):
        pin_state = (f'<span class="pill pin">★ favorited</span> '
                     f'<span class="muted" style="font-size:12.5px">pinned '
                     f'{esc(store.local_iso(episode.get("pinned_at") or ""))} · kept forever, exempt from retention</span>')
        pin_action = (f'<a class="btn" href="/signals/{episode_id}/pin?on=0&amp;back=/signals/{episode_id}">'
                      f'remove from favorites</a>')
    else:
        pin_state = (f'<span class="muted" style="font-size:12.5px">not favorited — audio is kept '
                     f'{store.RETENTION_DAYS} days after last activity</span>')
        pin_action = (f'<a class="btn" href="/signals/{episode_id}/pin?on=1&amp;back=/signals/{episode_id}">'
                      f'★ favorite this recording</a>')
    bundle_html = (f'<a class="btn" href="/signals/{episode_id}/bundle">download bundle (.tar.gz)</a>'
                   if has_files else
                   '<span class="muted" style="font-size:12.5px">nothing on disk to download</span>')
    favorite_panel = f"""
<div class="panel"><h3>Favorite</h3>
  <div style="margin-bottom:6px">{pin_state}</div>
  <div class="labelRow">{pin_action} {bundle_html}</div>
  <div class="muted" style="font-size:12.5px">Favorites are never evicted by the {store.RETENTION_DAYS}-day retention window or the emergency ceiling, and their bytes are not counted against it. Download the bundle to move a keeper off this host.</div>
</div>"""

    promote_panel = f"""
<div class="panel"><h3>Watch this frequency?</h3>
  <div class="muted" style="font-size:12.5px">Add {esc(mhz(episode.get('freq_hz')))} to the watchlist and give it a parked radio if one is free. A frequency with no free radio is still recorded, so nothing is lost.</div>
  <div class="labelRow"><a class="btn" href="/watchlist/promote?episode_id={int(episode['id'])}">Add to watchlist</a>{already_html}</div>
</div>"""

    body = f"""
<div class="blockHead"><h2>SIGNAL #{int(episode['id'])}</h2>
  <div class="meta"><a href="/signals/table?section=all" style="color:var(--hot);text-decoration:none">← back to all signals</a></div></div>
{grid}{verdict}{''.join(media)}
<div class="panel"><h3>Decode attempts</h3>
  <table><thead><tr><th>Decoder</th><th>Status</th><th>Detail</th><th>When</th></tr></thead>
  <tbody>{attempt_rows}</tbody></table>
</div>
{favorite_panel}
{promote_panel}
{label_form}"""
    return shell(f"RF Monitor · signal #{episode['id']}", body, active="signals")


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
@router.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return render_dashboard()


@router.get("/signals", response_class=HTMLResponse)
def signals_root() -> RedirectResponse:
    return RedirectResponse("/", status_code=307)


@router.get("/signals/table", response_class=HTMLResponse)
def signals_table(
    section: str = Query("all"),
    decode_type: str = Query(""),
    klass: str = Query("", alias="class"),
    band: str = Query(""),
    fmin: str = Query(""),
    fmax: str = Query(""),
    dt_from: str = Query("", alias="from"),
    dt_to: str = Query("", alias="to"),
    min_snr: str = Query(""),
    decoded: str = Query(""),
    search: str = Query(""),
    sort: str = Query("time"),
    direction: str = Query("desc"),
    limit: int = Query(50, ge=5, le=250),
    offset: int = Query(0, ge=0),
) -> str:
    return render_table(section, decode_type, klass, band, fmin, fmax, dt_from, dt_to,
                        min_snr, decoded, search, sort, direction, limit, offset)


@router.get("/signals/export.csv")
def signals_export(
    section: str = Query("all"),
    decode_type: str = Query(""),
    klass: str = Query("", alias="class"),
    band: str = Query(""),
    fmin: str = Query(""),
    fmax: str = Query(""),
    dt_from: str = Query("", alias="from"),
    dt_to: str = Query("", alias="to"),
    min_snr: str = Query(""),
    decoded: str = Query(""),
    search: str = Query(""),
    sort: str = Query("time"),
    direction: str = Query("desc"),
) -> Response:
    kwargs = _filter_args(section, decode_type, klass, band, fmin, fmax, dt_from, dt_to, min_snr, decoded, search)
    kwargs["exclude_source"] = EXCLUDED_SOURCE
    rows = store.query_episodes(**kwargs, sort=sort, direction=direction, limit=250, offset=0)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["id", "first_seen_utc", "last_seen_utc", "freq_mhz", "bandwidth_hz",
                     "peak_snr_db", "floor_db", "duty", "class", "likely", "confidence",
                     "decode_type", "decode_status", "decoded_summary", "sightings", "score", "is_new"])
    for row in rows:
        writer.writerow([
            row["id"], row["first_seen"], row["last_seen"], f"{row['freq_hz']/1e6:.6f}",
            row["bandwidth_hz"], row["peak_snr_db"], row["floor_db"], row["duty"], row["class"],
            row["likely"], row["confidence"], row["decode_type"], row["decode_status"],
            row["decoded_summary"], row["sightings"], row["score"], row["is_new"],
        ])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="rf-signals.csv"'},
    )


@router.get("/signals/artifact/{episode_id}/{name}")
def signals_artifact(episode_id: int, name: str) -> FileResponse:
    base = (store.ARTIFACT_DIR / str(int(episode_id))).resolve()
    target = (base / Path(name).name).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(404, "artifact not found")
    return FileResponse(target)


@router.get("/signals/{episode_id}", response_class=HTMLResponse)
def signals_detail(episode_id: int) -> HTMLResponse:
    episode = store.get_episode(int(episode_id))
    if episode is None:
        raise HTTPException(404, "signal not found")
    return HTMLResponse(render_detail(episode))


# --------------------------------------------------------------------------- #
# favorites - keepers that the artifact cap must not touch
# --------------------------------------------------------------------------- #
def _bundle_response(episode_ids: list[int], filename: str) -> FileResponse:
    """tar.gz of the given episode artifact dirs, removed after the response is sent."""
    tmpdir = Path(tempfile.mkdtemp(prefix="rf-bundle-"))
    out = tmpdir / filename
    added = 0
    with tarfile.open(out, "w:gz") as tar:
        for eid in episode_ids:
            directory = store.ARTIFACT_DIR / str(int(eid))
            if directory.is_dir():
                tar.add(directory, arcname=str(int(eid)))
                added += 1
    if not added:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise HTTPException(404, "nothing on disk for those episodes")
    return FileResponse(out, media_type="application/gzip", filename=filename,
                        background=BackgroundTask(lambda: shutil.rmtree(tmpdir, ignore_errors=True)))


@router.get("/signals/{episode_id}/pin")
def signals_pin(episode_id: int, on: int = Query(1), back: str = Query("")) -> RedirectResponse:
    if not store.set_pinned(int(episode_id), bool(on)):
        raise HTTPException(404, "signal not found")
    target = back if back.startswith("/signals") or back == "/favorites" else f"/signals/{int(episode_id)}"
    return RedirectResponse(target, status_code=303)


@router.get("/signals/{episode_id}/bundle")
def signals_bundle(episode_id: int) -> FileResponse:
    episode = store.get_episode(int(episode_id))
    if episode is None:
        raise HTTPException(404, "signal not found")
    freq_khz = int(round(int(episode["freq_hz"]) / 1e3))
    return _bundle_response([int(episode_id)], f"rf-ep{int(episode_id)}-{freq_khz}kHz.tar.gz")


@router.get("/favorites/bundle")
def favorites_bundle() -> FileResponse:
    ids = [int(row["id"]) for row in store.pinned_episodes()]
    if not ids:
        raise HTTPException(404, "no favorites pinned")
    return _bundle_response(ids, "rf-favorites.tar.gz")


@router.get("/favorites", response_class=HTMLResponse)
def favorites_page() -> str:
    rows = store.pinned_episodes()
    total = sum(int(r.get("bytes") or 0) for r in rows)
    files = sum(int(r.get("files") or 0) for r in rows)
    if rows:
        body_rows = "".join(
            f"<tr><td>★</td>"
            f"<td><a href=\"/signals/{int(r['id'])}\">#{int(r['id'])}</a></td>"
            f"<td class='num'>{esc(mhz(r['freq_hz']))} MHz</td>"
            f"<td>{esc(r.get('likely') or r.get('class') or '')}</td>"
            f"<td class='num'>{esc(store.local_iso(r.get('pinned_at') or ''))}</td>"
            f"<td class='num'>{int(r.get('files') or 0)}</td>"
            f"<td class='num'>{int(r.get('bytes') or 0) / 1e6:.1f} MB</td>"
            f"<td><a class=\"btn\" href=\"/signals/{int(r['id'])}/bundle\">download</a> "
            f"<a class=\"btn\" href=\"/signals/{int(r['id'])}/pin?on=0&amp;back=/favorites\">unfavorite</a></td></tr>"
            for r in rows
        )
        table = ("<table><thead><tr><th></th><th>Signal</th><th>Frequency</th><th>Likely</th>"
                 "<th>Pinned</th><th>Files</th><th>Size</th><th></th></tr></thead>"
                 f"<tbody>{body_rows}</tbody></table>")
        download_all = (f'<a class="btn" href="/favorites/bundle">download all {len(rows)} as .tar.gz</a>')
    else:
        table = ('<div class="empty">No favorites yet — open any signal and press '
                 '“★ favorite this recording”.</div>')
        download_all = ""
    body = f"""
<div class="blockHead"><h2>FAVORITES</h2><div class="meta">{len(rows)} pinned · {files} files · {total / 1e6:.1f} MB</div></div>
<div class="panel"><h3>Kept recordings</h3>{table}
  <div class="labelRow">{download_all}</div>
  <div class="muted" style="font-size:12.5px">Pinned episodes are exempt from the {store.RETENTION_DAYS}-day retention window and the {store.HARD_CAP_BYTES / 1e9:.1f} GB emergency ceiling, and their bytes are not counted against either, so a favorite never pushes another recording out. They still occupy disk — download the bundle and move it if you want the recording off this host.</div>
</div>"""
    return shell("RF Monitor · favorites", body, active="favorites")


@router.post("/signals/{episode_id}/label")
def signals_label(episode_id: int, request: Request, label: str = Query("known"), note: str = Query("")) -> RedirectResponse:
    if label not in ("known", "notable", "ignore"):
        raise HTTPException(400, "unknown label")
    store.add_label(int(episode_id), label, note or None)
    return RedirectResponse(f"/signals/{int(episode_id)}", status_code=303)


# --------------------------------------------------------------------------- #
# watchlist
# --------------------------------------------------------------------------- #
def _recording_counts(freqs: list[int]) -> dict[int, int]:
    """Recordings stored per watchlist frequency, from one pass over the audio tree."""
    counts = {int(f): 0 for f in freqs}
    if not counts:
        return counts
    tol = REC_TOLERANCE_HZ
    for row in _audio_artifact_rows():
        if _is_adsb(row):
            continue
        hz, _how = _recording_freq_hz(row)
        if hz is None:
            continue
        for freq in counts:
            if abs(hz - freq) <= tol:
                counts[freq] += 1
    return counts


def render_watchlist(message: str = "") -> str:
    rf_watchlist.seed_defaults()
    entries = rf_watchlist.list_entries()
    radios = rf_watchlist.radio_status()
    counts = _recording_counts([int(e["freq_hz"]) for e in entries
                                if (e.get("decoder") or "").lower() != "adsb"])

    def serving(r: dict[str, Any]) -> str:
        assigned = r.get("assigned") or []
        if not assigned:
            return "—"
        labels = ", ".join(esc(x.get("label") or f"{float(x['freq_hz']) / 1e6:.3f} MHz")
                           for x in assigned[:3])
        extra = f" +{len(assigned) - 3} more" if len(assigned) > 3 else ""
        return labels + extra

    radio_rows = "".join(
        f"<tr><td>{esc(r['name'])}</td><td>{esc(r['kind'])}</td><td>{esc(r['duty'])}</td>"
        f"<td>{esc(r.get('serial') or '—')}</td><td>{esc(r.get('role') or '')}</td>"
        f"<td>{serving(r)}</td>"
        f"<td>{'free' if r['free'] else ('in use' if r.get('assigned') else 'not a parked slot')}</td></tr>"
        for r in radios
    )

    def freq_cell(e: dict[str, Any]) -> str:
        decoder = (e.get("decoder") or "").lower()
        if decoder == "adsb":
            return (f'<td class="num">{esc(mhz(e["freq_hz"]))}'
                    f'<div class="muted" style="font-size:11.5px"><a href="/adsb">aircraft list →</a></div></td>')
        if decoder == "aprs":
            packets = decode_records(int(e["freq_hz"]), "aprs")
            query = {"freq_hz": int(e["freq_hz"]), "decoder": "aprs"}
            if e.get("label"):
                query["label"] = e["label"]
            return (f'<td class="num"><a href="/data?{urlencode(query)}">{esc(mhz(e["freq_hz"]))} MHz</a>'
                    f'<div class="muted" style="font-size:11.5px">{len(packets)} packets</div></td>')
        n = counts.get(int(e["freq_hz"]), 0)
        return (f'<td class="num"><a href="/watchlist/{int(e["id"])}/recordings">{esc(mhz(e["freq_hz"]))} MHz</a>'
                f'<div class="muted" style="font-size:11.5px">{n} recordings</div></td>')

    if entries:
        entry_rows = "".join(
            "<tr>"
            + f"<td>{e['id']}</td>"
            + freq_cell(e)
            + f"<td>{esc(e['label'] or '')}</td>"
            + f"<td>{esc(e['decoder'] or '')}</td><td>{esc(e['mode'])}</td>"
            + f"<td>{esc(e['radio'] or 'unassigned')}</td><td>{'yes' if e['enabled'] else 'no'}</td>"
            + f'<td class="muted">{esc((e["notes"] or "")[:80])}</td>'
            + f'<td><a class="btn" href="/watchlist/{e["id"]}/toggle">{ "disable" if e["enabled"] else "enable" }</a> '
            + f'<a class="btn" href="/watchlist/{e["id"]}/remove">remove</a></td></tr>'
            for e in entries
        )
        entry_table = (
            "<table><thead><tr><th>#</th><th>Frequency</th><th>Label</th><th>Decoder</th><th>Mode</th>"
            "<th>Radio</th><th>On</th><th>Notes</th><th></th></tr></thead>"
            f"<tbody>{entry_rows}</tbody></table>"
        )
    else:
        entry_table = ('<div class="muted">Nothing on the watchlist yet — open any signal and use '
                       '“Add to watchlist”.</div>')

    message_html = f'<div class="panel"><b>{esc(message)}</b></div>' if message else ""
    body = f"""
<div class="blockHead"><h2>WATCHLIST</h2><div class="meta">{len(entries)} entries</div></div>
{message_html}
<div class="panel"><h3>Frequencies to listen to</h3>{entry_table}
  <div class="muted" style="font-size:12.5px">Click a frequency to see what is stored for it —
  recordings for voice/weather channels, packets for APRS (±{REC_TOLERANCE_HZ / 1000:.1f} kHz, matched on the
  frequency each capture ran at). ADS-B goes to the aircraft page instead; APRS is packet data, so its audio
  carrier is not listed as a recording.</div>
</div>
<div class="panel"><h3>Add a frequency by hand</h3>
  <form method="get" action="/watchlist/add" class="labelRow">
    <input name="freq_mhz" placeholder="frequency in MHz, e.g. 144.390" size="26" />
    <input name="label" placeholder="label (optional)" size="30" />
    <button type="submit">Add</button>
  </form>
</div>
<div class="panel"><h3>Radios</h3>
  <table><thead><tr><th>Radio</th><th>Kind</th><th>Duty</th><th>Serial</th><th>Role in the house</th>
  <th>Watchlist entries naming it</th><th>State</th></tr></thead>
  <tbody>{radio_rows}</tbody></table>
  <div class="muted" style="font-size:12.5px">Duty is what a radio can be asked to do: <i>parked</i> means
  it can be held on one frequency, <i>scan</i>/<i>capture</i> are sweep-side jobs, <i>adsb</i> is the dedicated
  1090 MHz dongle, <i>share</i> is an on-demand LAN <code>rtl_tcp</code> feed. A parked entry needs a radio with
  duty <i>parked</i>; when none is free the entry is still recorded, with no radio — intent kept, lane not
  pretended. Serial is the USB identity the lanes actually pin, so a replug cannot move a role to the wrong
  dongle. “Naming it” is intent, not proof: the scanner serves every enabled parked entry in turn.</div>
</div>"""
    return shell("RF Monitor · watchlist", body, active="watchlist")



@router.get("/watchlist", response_class=HTMLResponse)
def watchlist_page(message: str = Query("")) -> str:
    return render_watchlist(message)


@router.get("/watchlist/promote")
def watchlist_promote(episode_id: int = Query(...)) -> RedirectResponse:
    try:
        entry = rf_watchlist.promote_episode(int(episode_id))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    note = entry.get("radio") or "no free radio yet"
    return RedirectResponse("/watchlist?" + urlencode({"message": f"{entry.get('label')} → {note}"}), status_code=303)


@router.get("/watchlist/add")
def watchlist_add(freq_mhz: str = Query(...), label: str = Query("")) -> RedirectResponse:
    try:
        freq_hz = int(round(float(freq_mhz) * 1_000_000))
    except ValueError:
        raise HTTPException(400, "freq_mhz must be a number")
    if not 1_000_000 <= freq_hz <= 6_000_000_000:
        raise HTTPException(400, "frequency outside the radio's range")
    entry = rf_watchlist.add_entry(freq_hz, label=label.strip() or None, origin="manual")
    note = entry.get("radio") or "no free radio yet"
    return RedirectResponse("/watchlist?" + urlencode({"message": f"{entry.get('label')} → {note}"}), status_code=303)


@router.get("/watchlist/{entry_id}/toggle")
def watchlist_toggle(entry_id: int) -> RedirectResponse:
    entry = rf_watchlist.toggle_entry(int(entry_id))
    if entry is None:
        raise HTTPException(404, "no such watchlist entry")
    return RedirectResponse("/watchlist?" + urlencode(
        {"message": f"{entry.get('label')} now {'enabled' if entry['enabled'] else 'disabled'}"}), status_code=303)


@router.get("/watchlist/{entry_id}/remove")
def watchlist_remove(entry_id: int) -> RedirectResponse:
    entry = rf_watchlist.get_entry(int(entry_id))
    if entry is None:
        raise HTTPException(404, "no such watchlist entry")
    rf_watchlist.remove_entry(int(entry_id))
    return RedirectResponse("/watchlist?" + urlencode({"message": f"removed {entry.get('label')}"}), status_code=303)


@router.get("/watchlist/{entry_id}/recordings")
def watchlist_recordings(entry_id: int) -> RedirectResponse:
    """Drill-down: every recording stored for this watchlist frequency.

    ADS-B has no audio recordings - clicking it should land on the aircraft page,
    not on an empty list. APRS is packet data, so it lands on the packet view.
    """
    entry = rf_watchlist.get_entry(int(entry_id))
    if entry is None:
        raise HTTPException(404, "no such watchlist entry")
    decoder = (entry.get("decoder") or "").lower()
    if decoder == "adsb":
        return RedirectResponse("/adsb", status_code=303)
    if decoder in DATA_DECODERS:
        query: dict[str, Any] = {"freq_hz": int(entry["freq_hz"]), "decoder": decoder}
        if entry.get("label"):
            query["label"] = entry["label"]
        return RedirectResponse("/data?" + urlencode(query), status_code=303)
    query = {"freq_hz": int(entry["freq_hz"])}
    if entry.get("label"):
        query["label"] = entry["label"]
    return RedirectResponse("/recordings?" + urlencode(query), status_code=303)


@router.get("/data", response_class=HTMLResponse)
def data_page(freq_hz: int = Query(...), decoder: str = Query(...), label: str = Query("")) -> str:
    decoder_key = decoder.strip().lower()
    if decoder_key not in DATA_DECODERS:
        raise HTTPException(400, f"no data view for decoder '{decoder_key}'")
    if not 1_000_000 <= int(freq_hz) <= 6_000_000_000:
        raise HTTPException(400, "frequency outside the radio's range")
    return render_decode_data(int(freq_hz), decoder_key, label.strip())


@router.get("/recordings", response_class=HTMLResponse)
def recordings_page(freq_hz: int = Query(...), label: str = Query(""),
                    limit: int = Query(200)) -> str:
    if not 1_000_000 <= int(freq_hz) <= 6_000_000_000:
        raise HTTPException(400, "frequency outside the radio's range")
    return render_recordings(int(freq_hz), label=label.strip(),
                             limit=max(1, min(1000, int(limit))))


# --------------------------------------------------------------------------- #
# ADS-B page: aircraft on a radar plot, from dump1090's own JSON
# --------------------------------------------------------------------------- #
ADSB_JSON = Path(os.environ.get("RF_ADSB_JSON", "/home/cmilkosk/rf-monitor/signals/adsb/aircraft.json"))
SITE_CONFIG = Path(os.environ.get("RF_SITE_CONFIG", str(Path.home() / ".config" / "rf-site.json")))


def site_coords() -> dict[str, float] | None:
    """Receiver position, kept in a 0600 file outside the repo (never committed)."""
    try:
        data = json.loads(SITE_CONFIG.read_text())
        return {"latitude": float(data["latitude"]), "longitude": float(data["longitude"])}
    except Exception:
        return None


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def adsb_snapshot() -> dict[str, Any]:
    site = site_coords()
    try:
        payload = json.loads(ADSB_JSON.read_text())
    except Exception as exc:
        return {"ok": False, "error": f"aircraft.json unreadable: {exc}", "aircraft": []}
    aircraft = []
    for entry in payload.get("aircraft", []):
        if not isinstance(entry, dict):
            continue
        row = {
            "hex": entry.get("hex"),
            "flight": (entry.get("flight") or "").strip(),
            "altitude": entry.get("altitude") or entry.get("alt_baro"),
            # readsb emits gs/r/t, dump1090-mutability emitted speed/ground_speed
            "ground_speed": entry.get("ground_speed") or entry.get("gs"),
            "registration": entry.get("r"),
            "type": entry.get("t"),
            "track": entry.get("track"),
            "squawk": entry.get("squawk"),
            "seen": entry.get("seen"),
            "lat": entry.get("lat"),
            "lon": entry.get("lon"),
        }
        if site and isinstance(row["lat"], (int, float)) and isinstance(row["lon"], (int, float)):
            row["distance_km"] = round(_distance_km(site["latitude"], site["longitude"], row["lat"], row["lon"]), 1)
            row["bearing_deg"] = round(_bearing_deg(site["latitude"], site["longitude"], row["lat"], row["lon"]), 1)
        aircraft.append(row)
    positioned = [a for a in aircraft if a.get("distance_km") is not None]
    return {
        "ok": True,
        "site": bool(site),
        "generated": utcnow_stamp(),
        "messages": payload.get("messages"),
        "count": len(aircraft),
        "positioned": len(positioned),
        "max_range_km": max((a["distance_km"] for a in positioned), default=0.0),
        "aircraft": aircraft,
    }


def utcnow_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@router.get("/api/adsb/live")
def api_adsb_live() -> JSONResponse:
    return JSONResponse(adsb_snapshot())


def render_adsb() -> str:
    body = """
<div class="blockHead"><h2>ADS-B · 1090 MHz</h2><div class="meta" id="stamp">loading…</div></div>
<div class="panel" id="notice" style="display:none"></div>
<div style="display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start">
  <div class="panel" style="flex:0 0 auto">
    <canvas id="radar" width="720" height="720" style="max-width:100%;height:auto"></canvas>
    <div class="muted" style="font-size:12.5px;margin-top:6px">North up · rings at 25/50/100/200 km · dot size = altitude · label = callsign</div>
  </div>
  <div class="panel" style="flex:1 1 380px;min-width:320px">
    <h3>Aircraft</h3>
    <div style="max-height:660px;overflow:auto">
      <table><thead><tr><th>Flight</th><th>Reg</th><th>Type</th><th>Alt</th><th>GS</th><th>Dist</th><th>Brg</th></tr></thead>
      <tbody id="rows"></tbody></table>
    </div>
  </div>
</div>
<script>
const RINGS = [25, 50, 100, 200];
let scaleMax = 100;

function draw(data) {
  const c = document.getElementById('radar');
  const ctx = c.getContext('2d');
  const W = c.width, H = c.height, cx = W / 2, cy = H / 2;
  const cs = getComputedStyle(document.documentElement);
  const fg = (cs.getPropertyValue('--foreground') || '#ddd').trim();
  const muted = (cs.getPropertyValue('--muted-foreground') || '#888').trim();
  const accent = (cs.getPropertyValue('--accent') || '#3fa9f5').trim();
  const border = (cs.getPropertyValue('--border') || '#444').trim();
  ctx.clearRect(0, 0, W, H);

  const positioned = data.aircraft.filter(a => a.distance_km != null);
  const maxSeen = positioned.reduce((m, a) => Math.max(m, a.distance_km), 0);
  scaleMax = Math.max(50, Math.min(200, Math.ceil(maxSeen / 50) * 50));
  const radiusPx = (W / 2) - 34;
  const pxPerKm = radiusPx / scaleMax;

  ctx.strokeStyle = border; ctx.fillStyle = muted;
  ctx.font = '12px system-ui, sans-serif'; ctx.textAlign = 'center';
  RINGS.forEach(km => {
    if (km > scaleMax) return;
    const r = km * pxPerKm;
    ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();
    ctx.fillText(km + ' km', cx, cy - r - 4);
  });
  ctx.beginPath(); ctx.moveTo(cx - radiusPx, cy); ctx.lineTo(cx + radiusPx, cy);
  ctx.moveTo(cx, cy - radiusPx); ctx.lineTo(cx, cy + radiusPx); ctx.stroke();
  ['N','E','S','W'].forEach((label, i) => {
    const ang = (i * Math.PI) / 2 - Math.PI / 2;
    ctx.fillText(label, cx + Math.cos(ang) * (radiusPx + 16), cy + Math.sin(ang) * (radiusPx + 16) + 4);
  });

  positioned.forEach(a => {
    const brg = a.bearing_deg * Math.PI / 180;
    const r = a.distance_km * pxPerKm;
    const x = cx + Math.sin(brg) * r;
    const y = cy - Math.cos(brg) * r;
    const alt = a.altitude || 0;
    const size = alt > 30000 ? 6 : alt > 15000 ? 5 : 4;
    ctx.fillStyle = accent;
    ctx.beginPath(); ctx.arc(x, y, size, 0, Math.PI * 2); ctx.fill();
    if (a.flight) {
      ctx.fillStyle = fg; ctx.textAlign = 'left';
      ctx.fillText(a.flight, x + size + 3, y + 4);
    }
  });

  ctx.fillStyle = fg; ctx.textAlign = 'center';
  ctx.beginPath(); ctx.arc(cx, cy, 3, 0, Math.PI * 2); ctx.fill();

  document.getElementById('stamp').textContent =
    `${data.count} aircraft · ${data.positioned} positioned · max ${data.max_range_km} km · ${data.messages} msgs · ${data.generated}`;
  const rows = positioned.slice().sort((a, b) => a.distance_km - b.distance_km).map(a =>
    `<tr><td>${a.flight || '·'}</td><td class="muted">${a.registration || ''}</td>` +
    `<td class="muted">${a.type || ''}</td>` +
    `<td>${a.altitude != null ? Math.round(a.altitude).toLocaleString() + ' ft' : '·'}</td>` +
    `<td>${a.ground_speed != null ? Math.round(a.ground_speed) + ' kt' : '·'}</td>` +
    `<td>${a.distance_km} km</td><td>${Math.round(a.bearing_deg)}°</td></tr>`).join('');
  document.getElementById('rows').innerHTML = rows || '<tr><td colspan="7" class="muted">no positioned aircraft</td></tr>';

  const notice = document.getElementById('notice');
  if (!data.site) {
    notice.style.display = 'block';
    notice.innerHTML = '<b>Site coordinates not configured</b> — range and bearing need the receiver position. Create <code>~/.config/rf-site.json</code> with latitude/longitude.';
  } else if (data.ok === false) {
    notice.style.display = 'block'; notice.textContent = data.error;
  } else { notice.style.display = 'none'; }
}

async function tick() {
  try {
    const res = await fetch('/api/adsb/live', {cache: 'no-store'});
    draw(await res.json());
  } catch (e) {
    document.getElementById('stamp').textContent = 'feed unavailable';
  }
}
tick(); setInterval(tick, 5000);
</script>"""
    return shell("RF Monitor · ADS-B", body, active="adsb")


@router.get("/adsb/radar", response_class=HTMLResponse)
def adsb_radar_page() -> str:
    return render_adsb()


def render_adsb_map() -> str:
    """tar1090 (upstream, maintained) embedded - map, clickable aircraft, photos.

    Chose to reuse tar1090 rather than grow our own map: it already does aircraft
    selection, a details panel, registration/route lookups and planespotters
    photos, and it reads dump1090-mutability's aircraft.json directly. The radar
    view stays at /adsb/radar as the offline-friendly fallback.
    """
    body = """
<div class="blockHead"><h2>ADS-B · 1090 MHz map</h2>
  <div class="meta">tar1090 · click any aircraft for details and a photo ·
    <a href="/adsb/radar" style="color:var(--hot);text-decoration:none">radar view →</a></div></div>
<iframe id="map" title="tar1090 map" style="width:100%;height:calc(100vh - 150px);min-height:520px;border:1px solid var(--border);border-radius:8px;background:#000"></iframe>
<script>
  // Same origin on purpose: this app serves tar1090 itself on this port. Port 80 is
  // not reachable from the LAN (ufw allows only 22/61208/8099), so pointing at
  // http://<host>/tar1090/ left an empty black frame on every other machine.
  document.getElementById('map').src = '/tar1090/';
</script>"""
    return shell("RF Monitor · ADS-B map", body, active="adsb")


@router.get("/adsb", response_class=HTMLResponse)
def adsb_page() -> str:
    return render_adsb_map()


# --------------------------------------------------------------------------- #
# JSON API
# --------------------------------------------------------------------------- #
@router.get("/api/signals/sections")
def api_sections() -> JSONResponse:
    counts = store.dashboard_counts()
    payload: dict[str, Any] = {
        "counts": counts,
        "storage": {"bytes": store.artifact_bytes(), "cap_bytes": store.CAP_BYTES},
        "strongest": store.query_episodes(section="strongest", limit=10, sort="snr", direction="desc"),
        "latest": store.query_episodes(section="latest", limit=50, sort="time", direction="desc"),
        "sections": {},
    }
    for key, _title, types in TYPE_SECTIONS:
        payload["sections"][key] = store.query_episodes(decode_types=list(types), limit=20,
                                                        sort="time", direction="desc")
    return JSONResponse(payload)


@router.get("/api/signals/health")
def api_health() -> JSONResponse:
    counts = store.dashboard_counts()
    last = counts.get("last_seen")
    stale = True
    if last:
        age = (datetime.now(store.LOCAL_TZ).astimezone(store.LOCAL_TZ) -
               store.parse_iso(last).astimezone(store.LOCAL_TZ)).total_seconds()
        stale = age > 300
    return JSONResponse({
        "ok": not stale,
        "db": str(store.DB_PATH),
        "episodes": counts.get("today_total"),
        "last_seen": last,
        "stale": stale,
        "artifact_bytes": store.artifact_bytes(),
        "cap_bytes": store.CAP_BYTES,
    })


@router.get("/api/signals/{episode_id}")
def api_episode(episode_id: int) -> JSONResponse:
    episode = store.get_episode(int(episode_id))
    if episode is None:
        raise HTTPException(404, "signal not found")
    return JSONResponse(episode)