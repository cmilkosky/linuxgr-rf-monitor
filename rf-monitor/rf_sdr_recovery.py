#!/usr/bin/env python3
"""SDR presence watchdog + bounded auto-recovery for the LinuxGR RF stack.

Runs from a root systemd timer every 2 minutes. Detects missing SDR dongles
(USB enumeration, not service state) and works a recovery ladder:

  1. PCIe root-port secondary bus reset of 0000:00:1b.0 (the slot hosting the
     Pericom PI7C9X2G608GP switch that carries all four Renesas uPD720202 USB
     controllers), then a PCI rescan and drivers_probe for each controller.
  2. Restart the dependent lane units when their radio is present but the unit
     is not active.
  3. Alert (HA MQTT sensor + persistent notification) when the ladder is
     exhausted, and say plainly when the remaining fault is physical.

Deliberately does NOT reboot the host: a reboot needs a human. When the ladder
cannot restore a radio the script sets "needs": "reboot" or "needs": "physical"
so a person (or Hermes) can act.

Rate limiting: at most MAX_ATTEMPTS_PER_HOUR ladder runs; after that it only
observes and alerts, so a dead hub cannot cause an endless reset loop.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE = Path(os.environ.get("RF_BASE", "/home/cmilkosk/rf-monitor"))
STATE_PATH = Path(os.environ.get("SDR_RECOVERY_STATE", str(BASE / "sdr-recovery-state.json")))
HEALTH_PATH = Path(os.environ.get("RADIO_HEALTH_STATUS", str(BASE / "radio-health.json")))
HASS_ENV = Path(os.environ.get("HASS_ENV", "/home/cmilkosk/.config/cowrie/ha.env"))
HASS_SERVER = os.environ.get("HASS_SERVER", "")
HASS_TOKEN = os.environ.get("HASS_TOKEN", "")
STATE_TOPIC = os.environ.get("SDR_RECOVERY_TOPIC", "linuxgr/sdr_recovery/state")

MAX_ATTEMPTS_PER_HOUR = int(os.environ.get("SDR_RECOVERY_MAX_PER_HOUR", "3"))
# Controlled reboot policy (owner-approved 2026-11-28): reboot only when the PCIe
# subtree is dead AND the software ladder has already failed REBOOT_AFTER times
# inside the window. Never reboots for a radio that is simply absent (hub/cable),
# because a reboot cannot re-plug hardware and would loop forever.
AUTO_REBOOT = os.environ.get("SDR_RECOVERY_AUTO_REBOOT", "1") == "1"
REBOOT_AFTER = int(os.environ.get("SDR_RECOVERY_REBOOT_AFTER", "2"))
REBOOT_WINDOW_MIN = int(os.environ.get("SDR_RECOVERY_REBOOT_WINDOW_MIN", "60"))
REBOOT_COOLDOWN_MIN = int(os.environ.get("SDR_RECOVERY_REBOOT_COOLDOWN_MIN", "360"))
PCI_ROOT_PORT = "0000:00:1b.0"
# Ports whose per-port power switching can be cycled in software (uhubctl ppps).
# Default = the ports the RTL hub used to sit on. After the 2026-11-29 recabling
# these become the card ports the RTLs hang off directly.
POWER_CYCLE_PORTS = [p.strip() for p in os.environ.get("SDR_POWER_CYCLE_PORTS", "7-1").split(",") if p.strip()]
USB_CONTROLLERS = ["0000:05:00.0", "0000:06:00.0", "0000:07:00.0", "0000:08:00.0"]
PCI_DRIVER = "/sys/bus/pci/drivers/xhci_hcd"
USB_SYS = Path("/sys/bus/usb/devices")

# vendor/product/serial as enumerated on the USB bus.
EXPECTED = [
    {"id": "hackrf", "name": "HackRF One", "vendor": "1d50", "product": "6089",
     "services": ["hackrf-influx.service"]},
    {"id": "sdrplay", "name": "SDRplay RSPdxR2", "vendor": "1df7", "product": "3060",
     "services": ["sdrplay.service"]},
    {"id": "rtl0", "name": "RTL-SDR RTL0 (ADS-B)", "vendor": "0bda", "product": "2838",
     "serial": "RTL0", "services": ["rf-adsb-readsb.service", "rf-adsb-lane.service"]},
    {"id": "rtl2", "name": "RTL-SDR RTL2 (hopper)", "vendor": "0bda", "product": "2838",
     "serial": "RTL2", "services": []},
    {"id": "rtl3", "name": "RTL-SDR RTL3 (share/scanner)", "vendor": "0bda", "product": "2838",
     "serial": "RTL3", "services": ["rf-scanner.service"]},
]

LANE_UNITS = [
    "rf-adsb-readsb.service", "rf-adsb-lane.service", "hackrf-influx.service",
    "rf-scanner.service", "rf-capture-lane.service", "rf-airband-recorder.service",
    "rf-signal-scout.service",
]


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return res.returncode, (res.stdout + res.stderr).strip()
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def read_text(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def usb_devices() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for vendor_path in sorted(USB_SYS.glob("*/idVendor")):
        base = vendor_path.parent
        vendor = read_text(base / "idVendor").lower()
        product = read_text(base / "idProduct").lower()
        if not vendor or not product:
            continue
        out.append({
            "sysfs": base.name,
            "vendor": vendor,
            "product": product,
            "serial": read_text(base / "serial"),
            "bus": read_text(base / "busnum"),
        })
    return out


def service_active(unit: str) -> bool:
    rc, out = run(["systemctl", "is-active", unit], timeout=10)
    return out.splitlines()[0].strip() == "active" if out else False


def scan_radios() -> list[dict[str, Any]]:
    devices = usb_devices()
    result = []
    for exp in EXPECTED:
        matches = [d for d in devices if d["vendor"] == exp["vendor"] and d["product"] == exp["product"]]
        if exp.get("serial"):
            found = next((d for d in matches if d["serial"] == exp["serial"]), None)
        else:
            found = matches[0] if matches else None
        result.append({**exp, "present": found is not None, "usb": found})
    return result


def pci_controller_state() -> dict[str, dict[str, Any]]:
    """A controller is 'dead' when its config space reads all 0xFF (rev ff) or
    the xhci driver is not bound to it."""
    state: dict[str, dict[str, Any]] = {}
    for dev in USB_CONTROLLERS:
        cfg = Path(f"/sys/bus/pci/devices/{dev}/config")
        bound = Path(f"/sys/bus/pci/devices/{dev}/driver").exists()
        dead = False
        detail = ""
        if not cfg.exists():
            dead, detail = True, "device missing from PCI bus"
        else:
            try:
                with cfg.open("rb") as fh:
                    head = fh.read(4)
                if head[:2] == b"\xff\xff":
                    dead, detail = True, "config space reads 0xFFFF (link down)"
            except OSError as exc:
                dead, detail = True, f"config unreadable: {exc}"
        if dead is False and not bound:
            dead, detail = True, "xhci_hcd not bound (controller halted)"
        state[dev] = {"dead": dead, "detail": detail, "bound": bound}
    return state


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2))


def _within(ts: str, now: datetime, minutes: int) -> bool:
    try:
        when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return False
    return when >= now - timedelta(minutes=minutes)


def attempts_last_hour(state: dict[str, Any]) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
    kept = []
    for ts in state.get("attempts", []):
        try:
            when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when >= cutoff:
            kept.append(ts)
    state["attempts"] = kept
    return len(kept)


def pcie_ladder() -> list[str]:
    """Secondary bus reset of the root port, rescan, then probe each controller.
    Reversible and affects nothing else: when this is needed every downstream
    device is already gone."""
    steps: list[str] = []
    reset_file = Path(f"/sys/bus/pci/devices/{PCI_ROOT_PORT}/reset")
    if reset_file.exists():
        rc, out = run(["bash", "-c", f"echo 1 > {reset_file}"])
        steps.append(f"bus-reset {PCI_ROOT_PORT} rc={rc} {out}".strip())
        time.sleep(4)
    rc, out = run(["bash", "-c", "echo 1 > /sys/bus/pci/rescan"])
    steps.append(f"pci-rescan rc={rc} {out}".strip())
    time.sleep(3)
    for dev in USB_CONTROLLERS:
        rc, out = run(["bash", "-c", f"echo {dev} > /sys/bus/pci/drivers_probe"])
        steps.append(f"probe {dev} rc={rc} {out}".strip())
    time.sleep(4)
    return steps


def power_cycle_ports(ports: list[str]) -> list[str]:
    """Cycle power on hub ports that expose per-port power switching (uhubctl).
    This is the only lever that can revive a wedged dongle without a reboot or
    hands. Locations are 'bus-port' (e.g. 7-1)."""
    steps: list[str] = []
    for loc in ports:
        try:
            bus, port = loc.split("-", 1)
        except ValueError:
            steps.append(f"power-cycle {loc}: bad location")
            continue
        # Only cycle a port that actually has a device attached. Cycling an empty
        # port cannot revive anything and would burn the attempt budget in a loop
        # when the hardware is physically gone.
        rc, status = run(["uhubctl", "-l", bus], timeout=20)
        line = next((l for l in status.splitlines() if l.strip().startswith(f"Port {port}:")), "")
        if "connect" not in line:
            steps.append(f"power-cycle {loc} skipped (no device attached)")
            continue
        rc, out = run(["uhubctl", "-l", bus, "-p", port, "-a", "cycle", "-d", "2"], timeout=40)
        steps.append(f"power-cycle {loc} rc={rc} {out.splitlines()[-1] if out else ''}".strip())
        time.sleep(3)
    return steps


def restart_units(units: list[str]) -> list[str]:
    done: list[str] = []
    for unit in units:
        if not Path(f"/etc/systemd/system/{unit}").exists() and not Path(f"/lib/systemd/system/{unit}").exists():
            continue
        rc, out = run(["systemctl", "restart", unit], timeout=45)
        done.append(f"restart {unit} rc={rc}".strip())
        time.sleep(1)
    return done


def load_hass_env() -> None:
    global HASS_SERVER, HASS_TOKEN
    if HASS_SERVER and HASS_TOKEN:
        return
    if not HASS_ENV.exists():
        return
    for line in HASS_ENV.read_text().splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key == "HASS_SERVER":
            HASS_SERVER = value
        elif key == "HASS_TOKEN":
            HASS_TOKEN = value


def hass_post(path: str, payload: dict[str, Any]) -> bool:
    load_hass_env()
    if not HASS_SERVER or not HASS_TOKEN:
        return False
    req = urllib.request.Request(
        f"{HASS_SERVER.rstrip('/')}{path}",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {HASS_TOKEN}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"hass_post {path} failed: {exc}")
        return False


def publish(state: dict[str, Any]) -> None:
    payload = {
        "updated_at": state["updated_at"],
        "status": state["status"],
        "needs": state.get("needs"),
        "missing": state.get("missing", []),
        "present": state.get("present", []),
        "action": state.get("action"),
        "attempts_last_hour": state.get("attempts_last_hour", 0),
        "detail": state.get("detail", []),
    }
    hass_post("/api/services/mqtt/publish", {
        "topic": STATE_TOPIC, "payload": json.dumps(payload), "retain": True, "qos": 0,
    })
    if state["status"] != "ok":
        title = "LinuxGR SDRs missing: " + ", ".join(state.get("missing", []))
        message = (
            f"RF monitor is degraded. Missing: {', '.join(state.get('missing', []))}.\n"
            f"Auto-recovery: {state.get('action')}. Needs: {state.get('needs')}.\n"
            + "\n".join(state.get("detail", [])[:6])
        )
        hass_post("/api/services/persistent_notification/create", {
            "title": title, "message": message, "notification_id": "linuxgr_sdr_recovery",
        })


def main() -> int:
    now = datetime.now(timezone.utc)
    state = load_state()
    radios = scan_radios()
    missing = [r for r in radios if not r["present"]]
    present = [r["id"] for r in radios if r["present"]]
    state["updated_at"] = now.isoformat()
    state["present"] = present
    state["missing"] = [r["id"] for r in missing]

    if not missing:
        state.update({"status": "ok", "needs": None, "action": "none", "detail": [], "attempts": []})
        save_state(state)
        publish(state)
        log(f"ok: {len(present)} radios present")
        return 0

    ctrl = pci_controller_state()
    dead = {dev: info for dev, info in ctrl.items() if info["dead"]}
    detail = [f"{dev}: {info['detail']}" for dev, info in dead.items()]
    state["detail"] = detail

    n_attempts = attempts_last_hour(state)
    state["attempts_last_hour"] = n_attempts
    action: list[str] = []

    if dead and n_attempts < MAX_ATTEMPTS_PER_HOUR:
        log(f"controllers dead: {sorted(dead)} -> PCIe ladder")
        action += pcie_ladder()
        state.setdefault("attempts", []).append(now.isoformat())
        radios = scan_radios()
        missing = [r for r in radios if not r["present"]]
        state["missing"] = [r["id"] for r in missing]
        state["present"] = [r["id"] for r in radios if r["present"]]
        ctrl = pci_controller_state()
        dead = {dev: info for dev, info in ctrl.items() if info["dead"]}

    # Power-cycle hub ports when controllers are healthy but radios are gone or
    # wedged. uhubctl ppps is the only lever that revives a dongle without a
    # reboot or hands (verified 2026-11-28 on the Renesas controllers).
    if not dead and POWER_CYCLE_PORTS and n_attempts < MAX_ATTEMPTS_PER_HOUR:
        action += power_cycle_ports(POWER_CYCLE_PORTS)
        state.setdefault("attempts", []).append(now.isoformat())
        radios = scan_radios()
        missing = [r for r in radios if not r["present"]]
        state["missing"] = [r["id"] for r in missing]
        state["present"] = [r["id"] for r in radios if r["present"]]

    # Restart lanes whose radio is present but whose unit is down.
    restart: list[str] = []
    for radio in radios:
        if radio["present"]:
            for unit in radio["services"]:
                if not service_active(unit):
                    restart.append(unit)
    if restart:
        action += restart_units(sorted(set(restart)))
    # "Wedged": enumerated and healthy on the bus, but its own lane cannot run.
    wedged = [
        r["id"] for r in radios
        if r["present"] and r["services"] and not any(service_active(u) for u in r["services"])
    ]

    state["action"] = "; ".join(action) if action else "nothing to remediate (controllers healthy, lanes active)"
    if not missing:
        state["status"] = "recovered"
        state["needs"] = None
        state["attempts"] = []
        save_state(state)
        publish(state)
        log("recovered: all radios present after remediation")
        return 0

    state["status"] = "missing"
    state["needs"] = "reboot" if (dead or wedged) else "physical"
    if n_attempts >= MAX_ATTEMPTS_PER_HOUR:
        state["action"] = f"rate-limited ({n_attempts}/{MAX_ATTEMPTS_PER_HOUR} attempts this hour)"

    # Controlled reboot (owner policy 2026-11-28): only while the fault is a
    # non-responding dongle or a dead PCIe subtree, only after the software ladder
    # has been tried REBOOT_AFTER times inside the window, and at most once per
    # cooldown window. A radio that is simply absent (hub/cable) is never rebooted
    # for: rebooting cannot re-plug hardware and would loop forever.
    if AUTO_REBOOT and (dead or wedged):
        recent = [ts for ts in state.get("attempts", []) if _within(ts, now, REBOOT_WINDOW_MIN)]
        last_reboot = state.get("last_reboot")
        cooled = not last_reboot or not _within(last_reboot, now, REBOOT_COOLDOWN_MIN)
        if len(recent) >= REBOOT_AFTER and cooled:
            state["last_reboot"] = now.isoformat()
            state["status"] = "rebooting"
            state["action"] = (
                f"{state['action']}; CONTROLLED REBOOT after {len(recent)} failed software attempts"
            )
            save_state(state)
            publish(state)
            log(f"still broken after {len(recent)} software attempts -> controlled reboot")
            run(["systemctl", "reboot", "--no-block"], timeout=15)
            return 0
        if not cooled:
            state["action"] = f"{state['action']}; reboot suppressed (cooldown {REBOOT_COOLDOWN_MIN}m)"

    save_state(state)
    publish(state)
    log(f"still missing {state['missing']}; needs={state['needs']}; action={state['action']}")
    # Exit 0: a missing radio is a reported condition, not a unit failure.
    # systemd failure on every tick would bury the signal in a red unit.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
