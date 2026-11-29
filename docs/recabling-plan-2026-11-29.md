# LinuxGR SDR recabling plan — 2026-11-29

Purpose: stop one card failure from taking every radio down, and keep a software
power-cycle lever for the dongles. Written after the 2026-11-26 PCIe/DPC event
(see `docs/` + skill `linuxgr-rf-monitor-ops/references/pcie-usb-sdr-outage.md`).

## Verified hardware facts (2026-11-29 10:10 EST)

| Fact | Value |
|---|---|
| Add-in card | StarTech **PEXUSB3S44V** — 1 Pericom PI7C9X2G608GP switch + 4 Renesas uPD720202 controllers (`05/06/07/08:00.0`) |
| Card's current slot | PCH root port `00:1b.0`, x2, 25 W slot limit |
| Free slot | `00:01.0` = **x16 slot #1, CPU-attached, empty** (`LnkSta: Width x0`), 75 W |
| Card port power switching | **ppps supported** on hubs 3,5,7,9 (USB2) and 4,6,8,10 (USB3) — `uhubctl -l 5 -p 2 -a cycle` verified |
| Onboard Intel hubs | **no ppps** (`uhubctl -l 1` → "No compatible devices detected") |
| Free onboard USB | `Bus 02` = USB 3.1 Gen2, 10 ports, **zero devices**; several `Bus 01` ports free |
| All radios are USB2 devices | HackRFs enumerate at `480` Mbps; RTLs likewise — the card's USB3 ports are wasted on them |

Current placement: HackRF `…a6c3` on **3-1**, HackRF `…22a7` on **5-1**, SDRplay
RSPdxR2 `24030B2D70` on onboard **1-10**. RTL0/RTL2/RTL3 are absent; their hub
(formerly `7-1`) is dead — power-cycling `7-1` did not revive it, so it is a
hub power/cable fault, not a latched controller.

## Target layouts

### Option A — isolation first (recommended if dongles reach the PC)
All RTL lanes leave the add-in card entirely. A card failure then costs only the
sweep and capture lanes; ADS-B, hopper and scanner survive.

| Radio | Serial | New location | Notes |
|---|---|---|---|
| RTL0 — ADS-B (readsb) | `RTL0` | onboard Intel USB2 rear port (Bus 01) | most valuable lane; onboard controller has been solid (GOES runs there) |
| RTL2 — hopper | `RTL2` | onboard Intel USB2 rear port (Bus 01, different port group) | no ppps here — recovery is service restart / PCI reset / reboot |
| RTL3 — share/scanner | `RTL3` | onboard **Bus 02** (USB3 rear port; runs at 480 Mbps) | keeps it off the same 480 Mbps bus as the others |
| HackRF sweep | `…a6c3` | card `3-1` (unchanged) | already working |
| HackRF capture/PortaPack | `…22a7` | card `5-1` (unchanged) | already working |
| SDRplay RSPdxR2 (GOES-19) | `24030B2D70` | onboard `1-10` (unchanged) | do not disturb a working path |

Bandwidth check: each radio ≈ 38 Mbps at 2.4 MS/s. RTL0+RTL2 on Bus 01 adds
~76 Mbps to a 480 Mbps bus already carrying the RSPdx — comfortable.

### Option B — recovery first (if dongles must stay near the card)
Keeps `ppps` on two of the three RTLs, at the cost of card dependency.

| Radio | New location | Notes |
|---|---|---|
| RTL0 | onboard Bus 01 (as Option A) | still off the card — never move ADS-B back onto it |
| RTL2 | card `7-1` direct, no external hub | ppps → watchdog can power-cycle it |
| RTL3 | card `9-1` direct (different controller than RTL2) | ppps → separate failure domain from RTL2 |

Set `SDR_POWER_CYCLE_PORTS=7-1,9-1` in `rf-sdr-recovery.service` for this option.

### Option C — dongles are far from the PC (hub must stay)
Do not use passive extension cables or chained hubs. Replace the dead hub with a
**powered hub that exposes per-port power switching** (it must show `ppps` in
`uhubctl`), fed from its own PSU, on card port `7-1`. Then set
`SDR_POWER_CYCLE_PORTS` to that hub's location(s). Keep RTL0 on an onboard port
regardless.

## Procedure (Option A shown; B/C change only the cable destinations)

1. Shut LinuxGR down cleanly (or use the COMET ATX switch once installed).
2. **Optional but recommended:** move the PEXUSB3S44V from the PCH x2 slot to the
   free CPU-attached **x16 slot #1**. This is also the discriminator test — if AER
   errors follow the card, replace the card; if they stay with `00:1b.0`, suspect
   the board.
3. Re-cable per the table. Prefer short, direct cables; no hub unless Option C.
4. Boot, then verify:

```bash
lsusb -t
for d in /sys/bus/usb/devices/*/serial; do
  echo "$(basename "$(dirname "$d")") $(sudo cat "$d")"
done | grep -iE 'rtl|hack|24030B2D70'
sudo uhubctl | grep -E 'Hub|Port 1: 0[25]'
systemctl is-active rf-adsb-readsb rf-adsb-lane hackrf-influx rf-scanner \
  rf-capture-lane rf-airband-recorder rf-signal-scout
sudo -u cmilkosk python3 -c \
  'import json;d=json.load(open("/home/cmilkosk/rf-monitor/radio-health.json"));print(d["status"], d["present_count"], "/", d["expected_count"])'
ls -l /home/cmilkosk/rf-monitor/signals/adsb/aircraft.json   # mtime must be <60 s old
```

5. Re-run the watchdog once and confirm it reports `recovered`:
   `sudo systemctl start rf-sdr-recovery.service && sudo journalctl -u rf-sdr-recovery -n 5 --no-pager`
6. Update `SDR_POWER_CYCLE_PORTS` in `/etc/systemd/system/rf-sdr-recovery.service`
   to the port(s) that now hold the dongles, then `systemctl daemon-reload`.

## What does not need to change
- Dongle selection is **serial-based** (`sdr-share.env`, lane units, `readsb --device RTL0`),
  so a replug cannot hand a lane the wrong radio.
- Lane unit names, ports and firewall rules are unaffected.

## Rollback
Move cables back; nothing in software pins a physical port. If a lane grabs the
wrong dongle, re-check the serial map first — never reorder by `rtl_test` index.

## Recovery ladder now implemented (matches this plan)
1. Presence check by USB serial every 2 min (`rf-sdr-recovery.timer`).
2. `uhubctl` per-port power cycle on `SDR_POWER_CYCLE_PORTS` (Renesas ports only;
   skipped when nothing is attached, so a dead hub cannot burn the attempt budget).
3. PCIe root-port secondary bus reset + rescan + `drivers_probe` when the subtree is dead.
4. Restart the affected lane units.
5. **Controlled reboot** when a dongle is non-responding or the subtree is dead and
   the software ladder has failed ≥2 times in an hour (max 1 reboot per 6 h).
   Never rebooted for: a radio that is simply absent (hub/cable) — that is reported
   as `needs: physical`.
6. HA notification + Telegram alert on every non-OK state.

## Open item
COMET KVM/ATX board for LinuxGR: once it is installed, the same ladder can add a
hard power-cycle rung for a wedged host (no BMC on this consumer board). Needs the
COMET's API endpoint and credentials to wire in.
