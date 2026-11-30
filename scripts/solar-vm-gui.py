#!/usr/bin/env python3
"""
Solar VM — pick Solar for Y1 or Y2, fetch that family's ROM, boot the matching
AVD, install the Solar payload out of the ROM, then drive it with an on-screen
clickwheel.

Layman: one window to choose Y1 or Y2, one dial window to spin and click.

Tech: the shipped ROM is MTK (MT6572 / MT6582: boot.img, lk.bin, system.img) and
cannot boot inside the AVD, so "run the patched ROM" here means: read the Solar
APKs the ROM carries in /system/app straight out of system.img (debugfs,
read-only, no root) and install them into the AVD pinned to that family. Same
family pin the CLI scripts use: persist.solar.device_family=y1|y2.

Those APKs carry libwolfssl.so for ARM only, so on an x86 AVD the launcher dies
in WolfClient.<clinit>. The loader therefore builds that one library from the
vendored wolfSSL source (restoring the files the trimmed import is missing) for
the AVD's ABI and drops it in the app's nativeLibraryDirectory — which is why a
first Y1/Y2 load can take a few minutes on top of the ROM download.

Input contract — keep in sync with the launcher (do not "improve" these):
  wheel up/down -> DPAD_UP(19) / DPAD_DOWN(20)   Y1InputKeys.isWheelUp/Down
  top           -> BACK(4)
  bottom        -> SPACE(62)    EmulatorInputMap: SPACE -> MEDIA_PLAY_PAUSE
  left          -> S(47)        EmulatorInputMap: S     -> MEDIA_PREVIOUS
  right         -> D(32)        EmulatorInputMap: D     -> MEDIA_NEXT
  centre        -> ENTER(66)    EmulatorInputMap: ENTER -> DPAD_CENTER
Geometry constants mirror com.solar.launcher.phone.PhoneClickWheel.

Usage:
  ./scripts/solar-vm-gui.py
  ./scripts/solar-vm-gui.py --self-check     # geometry + key table, no emulator
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CACHE = Path(os.environ.get("SOLAR_VM_CACHE", Path.home() / ".cache" / "solar-vm"))

ROM_URL = "https://github.com/thesolarproject/solar/releases/latest/download/{name}"

# Pinned in solar-rom/vendor/wolfius/README-SOLAR.md — used only to restore files the
# vendored (trimmed) wolfSSL import is missing, so the ROM's JNI lib can be built for x86.
WOLFSSL_COMMIT = "ac01707f552c611fbd135cc723b2682b3e7f80f2"

# PhoneClickWheel constants (app/src/main/java/com/solar/launcher/phone/PhoneClickWheel.java).
CENTER_FRAC = 0.32
CARDINAL_HALF_DEG = 35.0
NOTCH_RADIANS = 0.28

# Keycodes from EmulatorInputMap / Y1InputKeys (see module docstring).
KEYS = {
    "wheel_up": 19,
    "wheel_down": 20,
    "top": 4,
    "bottom": 62,
    "left": 47,
    "right": 32,
    "center": 66,
}


@dataclass(frozen=True)
class Family:
    key: str
    label: str
    rom: str
    api: int
    sysimg: str
    avd: str


FAMILIES = {
    "y1": Family("y1", "Y1", "rom.zip", 17,
                 "system-images;android-17;default;x86", "solar_y1_480x360"),
    "y2": Family("y2", "Y2", "rom_y2.zip", 19,
                 "system-images;android-19;default;x86", "solar_y2_480x360"),
}


# --------------------------------------------------------------------------- #
# wheel geometry (pure, unit-checked)
# --------------------------------------------------------------------------- #

def zone_at(dx: float, dy: float, radius: float) -> str:
    """Classify a point relative to the wheel centre. Mirrors PhoneClickWheel.zoneAt."""
    if radius <= 0:
        return "center"
    dist = math.hypot(dx, dy)
    if dist <= radius * CENTER_FRAC:
        return "center"
    if dist > radius * 1.05:
        return "ring"
    deg_from_north = math.degrees(math.atan2(dy, dx)) + 90.0
    deg_from_north %= 360.0
    for cardinal, zone in ((0.0, "top"), (90.0, "right"),
                           (180.0, "bottom"), (270.0, "left")):
        delta = abs(deg_from_north - cardinal)
        if delta > 180:
            delta = 360 - delta
        if delta <= CARDINAL_HALF_DEG:
            return zone
    return "ring"


def angle_delta(prev: tuple[float, float], cur: tuple[float, float]) -> float:
    """Signed radians between two points; positive = clockwise on screen (= wheel down)."""
    d = math.atan2(cur[1], cur[0]) - math.atan2(prev[1], prev[0])
    while d > math.pi:
        d -= 2 * math.pi
    while d < -math.pi:
        d += 2 * math.pi
    return d


def notches(accumulated: float) -> list[str]:
    """Key names for every whole notch in accumulated radians (wheel down = +)."""
    count = int(abs(accumulated) / NOTCH_RADIANS)
    name = "wheel_down" if accumulated > 0 else "wheel_up"
    return [name] * count


def remaining(accumulated: float) -> float:
    whole = int(abs(accumulated) / NOTCH_RADIANS) * NOTCH_RADIANS
    return math.copysign(abs(accumulated) - whole, accumulated)


# --------------------------------------------------------------------------- #
# host plumbing: SDK, java, adb, debugfs
# --------------------------------------------------------------------------- #

def sdk_dir() -> Path:
    for candidate in (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
                      Path.home() / "Android/Sdk", Path("/opt/android-sdk")):
        if candidate and (Path(candidate) / "platform-tools/adb").exists():
            return Path(candidate)
    raise RuntimeError("no Android SDK found — set ANDROID_HOME to a dir with platform-tools")


def java_home() -> str:
    """scripts/env.sh pins a dev-box JDK path; sdkmanager dies on it off that box."""
    current = os.environ.get("JAVA_HOME")
    if current and Path(current, "bin/java").exists():
        return current
    java = subprocess.run(["which", "java"], capture_output=True, text=True).stdout.strip()
    if not java:
        raise RuntimeError("no java on PATH — sdkmanager/avdmanager need a JDK")
    return str(Path(os.path.realpath(java)).parent.parent)


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["JAVA_HOME"] = java_home()
    sdk = sdk_dir()
    env["ANDROID_HOME"] = env["ANDROID_SDK_ROOT"] = str(sdk)
    env["PATH"] = os.pathsep.join([str(sdk / "platform-tools"), str(sdk / "emulator"),
                                   str(sdk / "cmdline-tools/latest/bin"),
                                   env["JAVA_HOME"] + "/bin", env.get("PATH", "")])
    return env


def adb_devices() -> list[str]:
    out = subprocess.run([str(sdk_dir() / "platform-tools/adb"), "devices"],
                         capture_output=True, text=True).stdout
    return [line.split("\t")[0] for line in out.splitlines()[1:] if "\tdevice" in line]


# --------------------------------------------------------------------------- #
# input fan-out to adb
# --------------------------------------------------------------------------- #

class KeySender(threading.Thread):
    """Serialises adb keyevents off the Tk thread (one `input keyevent` per notch)."""

    def __init__(self, serial: str):
        super().__init__(daemon=True)
        self.adb = str(sdk_dir() / "platform-tools/adb")
        self.serial = serial
        self.q: queue.Queue[int | None] = queue.Queue()

    def send(self, key: int) -> None:
        self.q.put(key)

    def run(self) -> None:
        while True:
            code = self.q.get()
            if code is None:
                return
            try:
                subprocess.run([self.adb, "-s", self.serial, "shell", "input", "keyevent",
                                str(code)], capture_output=True, timeout=20)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# the loader (runs on a worker thread, reports through the queue)
# --------------------------------------------------------------------------- #

class Loader:
    def __init__(self, family: Family, say):
        self.family = family
        self.say = say

    def run(self) -> str:
        try:
            sdk = sdk_dir()
            self._ensure_packages(sdk)
            rom = self._fetch_rom()
            apks = self._extract_apks(rom)
            avd = self._ensure_avd(sdk)
            serial = self._boot(sdk, avd)
            abi = self._install(sdk, serial, apks)
            launcher = next((a for a in apks if a.name.startswith("com.solar.launcher")), None)
            self._ensure_native_bridge(sdk, serial, launcher, abi)
            self._launch(sdk, serial)
            return serial
        except Exception as exc:  # surfaced in the window, not a traceback dump
            raise RuntimeError(str(exc)) from exc

    # -- sdk ---------------------------------------------------------------
    def _ensure_packages(self, sdk: Path) -> None:
        sdkm = sdk / "cmdline-tools/latest/bin/sdkmanager"
        if not sdkm.exists():
            raise RuntimeError(f"missing {sdkm} — install Android cmdline-tools first")
        self.say(f"Checking SDK packages for API {self.family.api}…")
        subprocess.run([str(sdkm), "--licenses"], input="y\n" * 40, text=True,
                       capture_output=True, env=child_env(), timeout=600)
        proc = subprocess.run(
            [str(sdkm), "--install", "platform-tools", "emulator", self.family.sysimg],
            input="y\n" * 40, text=True, capture_output=True, env=child_env(), timeout=3600)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            raise RuntimeError("sdkmanager failed: " + " / ".join(tail))
        self.say("  SDK ready")

    # -- rom ---------------------------------------------------------------
    def _fetch_rom(self) -> Path:
        dest = CACHE / self.family.rom
        if dest.exists() and dest.stat().st_size > 50_000_000:
            self.say(f"Using cached {dest.name} ({dest.stat().st_size / 1e6:.0f} MB)")
            return dest
        url = ROM_URL.format(name=self.family.rom)
        self.say(f"Downloading {self.family.rom} for {self.family.label}…")
        CACHE.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "solar-vm/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            got, last = 0, -10
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                pct = int(got * 100 / total) if total else 0
                if pct >= last + 10:
                    last = pct
                    self.say(f"  {pct}%  {got / 1e6:.0f} / {total / 1e6:.0f} MB")
        part.replace(dest)
        self.say(f"  saved {dest}")
        return dest

    def _extract_apks(self, rom: Path) -> list[Path]:
        out = CACHE / "apks" / self.family.key
        cached = sorted(out.glob("*.apk"))
        if cached:
            self.say(f"Reusing {len(cached)} APK(s) from {out}")
            return cached

        self.say("Reading system.img (debugfs, read-only)…")
        work = CACHE / "rom" / self.family.key
        work.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(rom) as zf:
            member = next((n for n in zf.namelist() if Path(n).name == "system.img"), None)
            if member is None:
                raise RuntimeError(f"{rom.name} has no system.img")
            zf.extract(member, work)
        img = _desparse(work / member, self.say)

        found: list[tuple[str, str]] = []
        for folder in ("/app", "/priv-app"):
            for line in _debugfs(img, f"ls -l {folder}").splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                name = parts[-1]
                if name.lower().endswith(".apk") and re.search(r"solar|y1bridge", name, re.I):
                    found.append((folder, name))
        if not found:
            raise RuntimeError("no Solar APK found in system.img /app or /priv-app")

        out.mkdir(parents=True, exist_ok=True)
        apks: list[Path] = []
        for folder, name in found:
            dest = out / name
            msg = _debugfs(img, f"dump {folder}/{name} {dest}")
            if dest.exists() and dest.stat().st_size > 0:
                apks.append(dest)
                self.say(f"  {name}  {dest.stat().st_size / 1e6:.1f} MB")
            else:
                self.say(f"  skip {name}: {msg.strip().splitlines()[0] if msg.strip() else 'dump failed'}")
        # The image is ~800 MB and only the APKs are reused next run.
        shutil.rmtree(work, ignore_errors=True)
        if not apks:
            raise RuntimeError("could not dump any Solar APK out of system.img")
        return apks

    # -- avd ---------------------------------------------------------------
    def _ensure_avd(self, sdk: Path) -> str:
        emu = sdk / "emulator/emulator"
        avdm = sdk / "cmdline-tools/latest/bin/avdmanager"
        existing = subprocess.run([str(emu), "-list-avds"], capture_output=True,
                                  text=True, env=child_env()).stdout.split()
        if self.family.avd in existing:
            self.say(f"AVD {self.family.avd} present")
            return self.family.avd

        self.say(f"Creating AVD {self.family.avd} (480×360, API {self.family.api})…")
        proc = subprocess.run([str(avdm), "create", "avd", "-n", self.family.avd,
                               "-k", self.family.sysimg, "--force"],
                              input="no\n", text=True, capture_output=True,
                              env=child_env(), timeout=900)
        if proc.returncode != 0:
            raise RuntimeError("avdmanager failed: " +
                               (proc.stderr or proc.stdout).strip().splitlines()[-1])
        cfg = Path.home() / ".android/avd" / f"{self.family.avd}.avd/config.ini"
        if cfg.exists():
            want = {"hw.lcd.width": "480", "hw.lcd.height": "360", "hw.lcd.density": "160",
                    "hw.keyboard": "yes", "hw.ramSize": "1024", "hw.cpu.ncore": "2"}
            lines = cfg.read_text().splitlines()
            seen = set()
            for i, line in enumerate(lines):
                key = line.split("=", 1)[0]
                if key in want:
                    lines[i] = f"{key}={want[key]}"
                    seen.add(key)
            lines += [f"{k}={v}" for k, v in want.items() if k not in seen]
            cfg.write_text("\n".join(lines) + "\n")
        return self.family.avd

    # -- boot --------------------------------------------------------------
    def _boot(self, sdk: Path, avd: str) -> str:
        adb = str(sdk / "platform-tools/adb")
        running = self._running_serial(adb, avd)
        if running:
            self.say(f"Reusing running {avd} on {running}")
            self._wait_boot(adb, running)
            return running

        emu = str(sdk / "emulator/emulator")
        before = set(adb_devices())
        log = CACHE / f"{avd}.log"
        CACHE.mkdir(parents=True, exist_ok=True)
        self.say(f"Starting {avd}…")
        with open(log, "wb") as fh:
            subprocess.Popen([emu, "-avd", avd, "-no-snapshot-save", "-gpu",
                              "swiftshader_indirect", "-memory", "1024", "-cores", "2",
                              "-no-audio"],
                             stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, env=child_env())
        serial = ""
        deadline = _now() + 240
        while _now() < deadline and not serial:
            new = [s for s in adb_devices() if s.startswith("emulator-") and s not in before]
            if new:
                serial = new[0]
                break
            _sleep(2)
        if not serial:
            raise RuntimeError(f"emulator never attached — see {log}")
        self._wait_boot(adb, serial)
        return serial

    @staticmethod
    def _wait_boot(adb: str, serial: str, timeout: float = 300) -> None:
        """Stock Y1/Y2 images leave sys.boot_completed unset after a reboot, so
        bootanim exit counts too (same rule as solar-rom's device_booted())."""
        probe = ("echo b=$(getprop sys.boot_completed) "
                 "a=$(getprop service.bootanim.exit) "
                 "i=$(getprop init.svc.bootanim)")
        deadline = _now() + timeout
        while _now() < deadline:
            out = subprocess.run([adb, "-s", serial, "shell", probe], capture_output=True,
                                 text=True).stdout
            if "b=1" in out or "a=1" in out or "i=stopped" in out:
                return
            _sleep(2)
        raise RuntimeError(f"{serial} never finished booting")

    @staticmethod
    def _running_serial(adb: str, avd: str) -> str:
        """Serial of an already-booted emulator for this AVD (a second copy can't boot)."""
        for serial in sorted(adb_devices()):
            if not serial.startswith("emulator-"):
                continue
            name = subprocess.run([adb, "-s", serial, "emu", "avd", "name"],
                                  capture_output=True, text=True, timeout=30)
            first = name.stdout.strip().splitlines()[0] if name.stdout.strip() else ""
            if first == avd:
                return serial
        return ""

    # -- install / launch --------------------------------------------------
    def _install(self, sdk: Path, serial: str, apks: list[Path]) -> str:
        adb = str(sdk / "platform-tools/adb")
        abi = subprocess.run([adb, "-s", serial, "shell", "getprop", "ro.product.cpu.abi"],
                             capture_output=True, text=True).stdout.strip()
        launcher = next((apk for apk in apks if apk.name.startswith("com.solar.launcher")), None)
        libs = zipfile.ZipFile(launcher).namelist() if launcher else []
        payload_abis = sorted({name.split("/")[1] for name in libs
                               if name.startswith("lib/") and name.count("/") >= 2})
        self.say(f"Emulator ABI {abi}; ROM launcher ABIs {', '.join(payload_abis) or 'none'}")
        if libs and f"lib/{abi}/libwolfssl.so" not in libs:
            self.say(f"  the ROM has no {abi} libwolfssl — a bridge will be built for it")
        self.say(f"Installing {len(apks)} Solar package(s) on {serial}…")
        for apk in apks:
            proc = subprocess.run([adb, "-s", serial, "install", "-r", str(apk)],
                                  capture_output=True, text=True, timeout=300)
            ok = "Success" in (proc.stdout + proc.stderr)
            self.say(f"  {apk.name}: {'ok' if ok else (proc.stdout + proc.stderr).strip()[:120]}")
        subprocess.run([adb, "-s", serial, "shell", "svc power stayon true"],
                       capture_output=True, timeout=30)
        return abi

    # -- native bridge -----------------------------------------------------
    def _ensure_native_bridge(self, sdk: Path, serial: str, launcher: Path | None,
                              avd_abi: str) -> bool:
        """The ROM launcher links ARM-only libwolfssl; on an x86 AVD, build and install it."""
        if launcher is None or not avd_abi.startswith("x86"):
            return False
        # The APK ships x86 dirs for its other libs; libwolfssl is the ARM-only one.
        if f"lib/{avd_abi}/libwolfssl.so" in zipfile.ZipFile(launcher).namelist():
            return False
        adb = str(sdk / "platform-tools/adb")
        app_lib = self._app_lib_dir(adb, serial)
        for path in ([f"{app_lib}/libwolfssl.so"] if app_lib else []) + ["/system/lib/libwolfssl.so"]:
            if self._device_has(adb, serial, path):
                self.say(f"  x86 libwolfssl already installed ({path})")
                return True
        self.say(f"ROM has no {avd_abi} libwolfssl — building one from the vendored source…")
        lib = self._build_bridge(sdk, avd_abi)
        self.say(f"  built {lib.name} ({lib.stat().st_size // 1024} KB, {avd_abi})")
        if not self._push_bridge(adb, serial, lib):
            self.say("  could not install the x86 lib — the launcher will trip its JNI load")
            return False
        self.say("  native lib in place — Solar's JNI load resolves now")
        return True

    @staticmethod
    def _app_lib_dir(adb: str, serial: str) -> str:
        """The launcher's own nativeLibraryDirectory (…/data/app-lib/com.solar.launcher-1)."""
        pm = subprocess.run([adb, "-s", serial, "shell", "pm path com.solar.launcher"],
                            capture_output=True, text=True, timeout=60).stdout
        apk = next((l.split(":", 1)[-1].strip() for l in pm.splitlines() if ".apk" in l), "")
        return "/data/app-lib/" + Path(apk).name[:-len(".apk")] if apk else ""

    @staticmethod
    def _device_has(adb: str, serial: str, path: str) -> bool:
        out = subprocess.run([adb, "-s", serial, "shell", f"[ -f {path} ] && echo yes"],
                             capture_output=True, text=True, timeout=60).stdout
        return "yes" in out

    def _build_bridge(self, sdk: Path, abi: str) -> Path:
        out = CACHE / "native" / abi / "libwolfssl.so"
        if out.exists():
            return out
        ndk = self._find_ndk(sdk)
        src = CACHE / "wolfius-src"
        if not (src / "wolfssl/src/ssl_misc.c").exists():
            self._stage_wolfius(src)
        build = CACHE / "native" / abi / "build"
        proc = subprocess.run([str(ndk / "ndk-build"), "NDK_PROJECT_PATH=.",
                               "NDK_APPLICATION_MK=./Application-solar.mk",
                               f"APP_ABI={abi}", "APP_PLATFORM=android-19",
                               f"NDK_OUT={build}/obj", f"NDK_LIBS_OUT={build}/libs", "-j4"],
                              cwd=src, capture_output=True, text=True,
                              env=child_env(), timeout=1800)
        lib = build / "libs" / abi / "libwolfssl.so"
        if proc.returncode != 0 or not lib.exists():
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            raise RuntimeError("wolfSSL build failed: " + " / ".join(tail))
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(lib, out)
        shutil.rmtree(build / "obj", ignore_errors=True)  # intermediates are ~100 MB
        return out

    def _find_ndk(self, sdk: Path) -> Path:
        for candidate in sorted((sdk / "ndk").glob("*/ndk-build"), reverse=True):
            return candidate.parent
        sdkm = sdk / "cmdline-tools/latest/bin/sdkmanager"
        self.say("  no NDK with ndk-build — installing ndk;21.4.7075529 (~4 GB, one time)…")
        subprocess.run([str(sdkm), "--install", "ndk;21.4.7075529"], input="y\n" * 10,
                       text=True, capture_output=True, env=child_env(), timeout=3600)
        for candidate in sorted((sdk / "ndk").glob("*/ndk-build"), reverse=True):
            return candidate.parent
        raise RuntimeError("no NDK with ndk-build available")

    def _stage_wolfius(self, dest: Path) -> None:
        """Copy the vendored JNI tree, then restore the sources the upstream build needs."""
        vendored = REPO / "solar-rom/vendor/wolfius/jni"
        if not vendored.exists():
            raise RuntimeError(f"missing vendored sources: {vendored}")
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(vendored, dest, ignore=shutil.ignore_patterns("obj", "libs"))
        self.say("  vendored wolfSSL is a trimmed import — restoring missing files…")
        api = "https://api.github.com/repos/wolfSSL/wolfssl/contents"
        raw = f"https://raw.githubusercontent.com/wolfSSL/wolfssl/{WOLFSSL_COMMIT}"
        fetched = 0
        for sub in ("src", "wolfcrypt/src"):
            for item in json.loads(_http(f"{api}/{sub}?ref={WOLFSSL_COMMIT}")):
                if item.get("type") != "file":
                    continue
                path = dest / "wolfssl" / sub / item["name"]
                if path.exists():
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_http(f"{raw}/{sub}/{item['name']}"))
                fetched += 1
        self.say(f"  fetched {fetched} upstream file(s) at {WOLFSSL_COMMIT[:7]}")

    def _push_bridge(self, adb: str, serial: str, lib: Path) -> bool:
        """Install into the app's own native lib dir first — no /system remount needed."""
        subprocess.run([adb, "-s", serial, "root"], capture_output=True, timeout=60)
        _sleep(2)
        subprocess.run([adb, "-s", serial, "wait-for-device"], capture_output=True, timeout=120)
        libdir = self._app_lib_dir(adb, serial)
        if libdir:
            subprocess.run([adb, "-s", serial, "shell", f"mkdir -p {libdir}"],
                           capture_output=True, timeout=60)
            proc = subprocess.run([adb, "-s", serial, "push", str(lib),
                                   f"{libdir}/libwolfssl.so"],
                                  capture_output=True, text=True, timeout=300)
            subprocess.run([adb, "-s", serial, "shell",
                            f"chmod 644 {libdir}/libwolfssl.so; "
                            f"chown $(stat -c '%u:%g' {libdir}) {libdir}/libwolfssl.so"],
                           capture_output=True, timeout=60)
            if "1 file pushed" in (proc.stdout + proc.stderr):
                self.say(f"  installed into {libdir}")
                return True

        remount = subprocess.run([adb, "-s", serial, "remount"], capture_output=True,
                                 text=True, timeout=120)
        if "succeeded" not in (remount.stdout + remount.stderr).lower():
            self.say("  /system is not remounted rw and app-lib push failed")
            return False
        proc = subprocess.run([adb, "-s", serial, "push", str(lib),
                               "/system/lib/libwolfssl.so"],
                              capture_output=True, text=True, timeout=300)
        subprocess.run([adb, "-s", serial, "shell", "chmod 644 /system/lib/libwolfssl.so"],
                       capture_output=True, timeout=60)
        if "1 file pushed" in (proc.stdout + proc.stderr):
            self.say("  installed into /system/lib")
            return True
        return False

    def _launch(self, sdk: Path, serial: str) -> None:
        adb = str(sdk / "platform-tools/adb")
        for cmd in (["setprop", "persist.solar.device_family", self.family.key],
                    ["am", "force-stop", "com.solar.launcher"],
                    ["am", "start", "-n", "com.solar.launcher/.MainActivity"]):
            subprocess.run([adb, "-s", serial, "shell", *cmd], capture_output=True, timeout=60)
        self.say(f"Solar for {self.family.label} launched on {serial}")
        if self._reached_foreground(adb, serial):
            self.say(f"Solar for {self.family.label} is on screen — clickwheel is live.")
            self.say("Drag the ring to scroll; the four pads and centre click.")
        else:
            self.say("Clickwheel is still live, but the launcher is not in the foreground.")

    def _reached_foreground(self, adb: str, serial: str) -> bool:
        """Confirm the launcher actually drew — 'am start' succeeding proves nothing."""
        deadline = _now() + 45
        while _now() < deadline:
            dump = subprocess.run([adb, "-s", serial, "shell", "dumpsys", "window"],
                                  capture_output=True, text=True, timeout=60).stdout
            focus = next((l.strip() for l in dump.splitlines() if "mCurrentFocus" in l), "")
            if "com.solar.launcher" in focus and "Error" not in focus:
                self.say(f"  foreground: {focus.split('=', 1)[-1].strip()}")
                return True
            if "Application Error" in focus or "not responding" in focus:
                break
            _sleep(3)
        log = subprocess.run([adb, "-s", serial, "logcat", "-d", "-t", "500"],
                             capture_output=True, text=True, timeout=60).stdout
        reason = next((l.strip() for l in log.splitlines()
                       if "FATAL EXCEPTION" in l or "UnsatisfiedLinkError" in l), "")
        self.say("  launcher never reached the foreground" + (f" — {reason}" if reason else ""))
        return False


def _http(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "solar-vm/1.0"})
    with urllib.request.urlopen(request, timeout=120) as resp:
        return resp.read()


def _now() -> float:
    import time
    return time.time()


def _sleep(seconds: float) -> None:
    import time
    time.sleep(seconds)


def _debugfs(img: Path, request: str) -> str:
    proc = subprocess.run(["debugfs", "-R", request, str(img)],
                          capture_output=True, text=True, timeout=180)
    return proc.stdout + proc.stderr


def _desparse(img: Path, say) -> Path:
    with open(img, "rb") as fh:
        magic = fh.read(4)
    if magic != b"\x3a\xff\x26\xed":
        return img
    say("  sparse system.img — converting with simg2img")
    raw = img.with_suffix(".raw.img")
    subprocess.run(["simg2img", str(img), str(raw)], check=True, timeout=1800)
    return raw


# --------------------------------------------------------------------------- #
# clickwheel window
# --------------------------------------------------------------------------- #

class ClickWheel:
    RADIUS = 185
    PAD = 90

    def __init__(self, master, sender: KeySender, family: Family, serial: str):
        import tkinter as tk

        self.tk = tk
        self.sender = sender
        self.family = family
        self.acc = 0.0
        self.last: tuple[float, float] | None = None
        self.zone = "ring"
        self.dragged = False
        self.flash: str | None = None

        size = 2 * self.RADIUS + 2 * self.PAD
        self.win = tk.Toplevel(master)
        self.win.title(f"Solar {family.label} clickwheel — {serial}")
        self.win.configure(bg="#111315")
        self.win.resizable(False, False)
        self.canvas = tk.Canvas(self.win, width=size, height=size, bg="#111315",
                                highlightthickness=0)
        self.canvas.pack()
        self.cx = self.cy = size / 2
        self._draw()

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.win.bind("<Escape>", lambda _e: self.win.destroy())

    def _draw(self) -> None:
        c, r = self.canvas, self.RADIUS
        c.create_oval(self.cx - r, self.cy - r, self.cx + r, self.cy + r,
                      fill="#191c1f", outline="#3a4148", width=2)
        self.ring = c.create_oval(self.cx - r * 0.86, self.cy - r * 0.86,
                                  self.cx + r * 0.86, self.cy + r * 0.86,
                                  outline="#2c333a", width=18)
        self.disc = c.create_oval(self.cx - r * CENTER_FRAC, self.cy - r * CENTER_FRAC,
                                  self.cx + r * CENTER_FRAC, self.cy + r * CENTER_FRAC,
                                  fill="#242a30", outline="#4cc2ff", width=2)
        labels = (
            ("TOP", "BACK", self.cx, self.cy - r * 0.66),
            ("BOTTOM", "PLAY / PAUSE", self.cx, self.cy + r * 0.66),
            ("LEFT", "PREV", self.cx - r * 0.66, self.cy),
            ("RIGHT", "NEXT", self.cx + r * 0.66, self.cy),
        )
        for head, sub, x, y in labels:
            c.create_text(x, y - 8, text=head, fill="#e8eef4", font=("TkDefaultFont", 11, "bold"))
            c.create_text(x, y + 9, text=sub, fill="#8b98a5", font=("TkDefaultFont", 9))
        c.create_text(self.cx, self.cy, text="OK", fill="#e8eef4",
                      font=("TkDefaultFont", 12, "bold"))
        c.create_text(self.cx, 2 * self.RADIUS + 2 * self.PAD - 26,
                      text="drag the ring to scroll · Esc closes", fill="#5c6874",
                      font=("TkDefaultFont", 9))

    def _flash_ring(self) -> None:
        self.canvas.itemconfigure(self.ring, outline="#4cc2ff")
        if self.flash:
            self.win.after_cancel(self.flash)
        self.flash = self.win.after(120, lambda: self.canvas.itemconfigure(self.ring, outline="#2c333a"))

    def _press(self, event) -> None:
        self.last = (event.x - self.cx, event.y - self.cy)
        self.zone = zone_at(*self.last, self.RADIUS)
        self.acc = 0.0
        self.dragged = False

    def _motion(self, event) -> None:
        if self.last is None:
            return
        cur = (event.x - self.cx, event.y - self.cy)
        step = angle_delta(self.last, cur)
        self.last = cur
        if abs(step) < 0.01:
            return
        self.acc += step
        for name in notches(self.acc):
            self.sender.send(KEYS[name])
            self.dragged = True
            self._flash_ring()
        self.acc = remaining(self.acc)

    def _release(self, _event) -> None:
        if not self.dragged and self.zone in ("top", "bottom", "left", "right", "center"):
            self.sender.send(KEYS[self.zone])
            self._flash_ring()
        self.last = None


# --------------------------------------------------------------------------- #
# main window
# --------------------------------------------------------------------------- #

class SolarVmApp:
    def __init__(self):
        import tkinter as tk
        from tkinter import scrolledtext

        self.tk = tk
        self.root = tk.Tk()
        self.root.title("Solar VM — load Solar for the Y1 or Y2")
        self.root.geometry("760x560")
        self.root.configure(bg="#111315")
        self.q: queue.Queue[tuple] = queue.Queue()
        self.wheel: ClickWheel | None = None
        self.busy = False

        tk.Label(self.root, text="Load Solar", bg="#111315", fg="#e8eef4",
                 font=("TkDefaultFont", 20, "bold")).pack(pady=(22, 2))
        tk.Label(self.root, text="Pick a family — its ROM downloads, its emulator boots, "
                                "its clickwheel opens.",
                 bg="#111315", fg="#8b98a5").pack(pady=(0, 18))

        row = tk.Frame(self.root, bg="#111315")
        row.pack()
        self.buttons = []
        for key in ("y1", "y2"):
            fam = FAMILIES[key]
            btn = tk.Button(row, text=f"Solar for the {fam.label}", width=24, height=3,
                            bg="#1e2429", fg="#e8eef4", activebackground="#4cc2ff",
                            activeforeground="#0b0d0f", relief="flat", cursor="hand2",
                            font=("TkDefaultFont", 12, "bold"),
                            command=lambda f=fam: self._start(f))
            btn.pack(side="left", padx=12)
            self.buttons.append(btn)

        self.status = tk.Label(self.root, text="Idle", bg="#111315", fg="#4cc2ff",
                               anchor="w")
        self.status.pack(fill="x", padx=24, pady=(18, 6))

        self.log = scrolledtext.ScrolledText(self.root, height=16, bg="#0b0d0f", fg="#c9d3dc",
                                             insertbackground="#c9d3dc", relief="flat",
                                             font=("TkFixedFont", 9))
        self.log.pack(fill="both", expand=True, padx=24, pady=(0, 10))
        self.log.configure(state="disabled")

        tk.Label(self.root,
                 text="The shipped ROM is MTK firmware, so it can't boot in an AVD — its Solar "
                      "APKs are installed into the family-pinned emulator instead. Their "
                      "libwolfssl.so is ARM-only, so the loader builds an x86 copy from the "
                      "vendored wolfSSL source on first run (a few extra minutes).",
                 bg="#111315", fg="#5c6874", wraplength=700, justify="left").pack(
                     fill="x", padx=24, pady=(0, 14))

        self.root.after(100, self._drain)

    # -- plumbing ----------------------------------------------------------
    def say(self, text: str) -> None:
        self.q.put(("log", text))

    def _drain(self) -> None:
        try:
            while True:
                kind, *rest = self.q.get_nowait()
                if kind == "log":
                    self._append(rest[0])
                elif kind == "status":
                    self.status.configure(text=rest[0])
                elif kind == "wheel":
                    self._open_wheel(*rest)
                elif kind == "done":
                    self._finish()
                elif kind == "error":
                    self._finish()
                    self.status.configure(text=rest[0], fg="#ff6b6b")
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def _append(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _start(self, family: Family) -> None:
        if self.busy:
            return
        self.busy = True
        for btn in self.buttons:
            btn.configure(state="disabled")
        self.status.configure(text=f"Loading Solar for the {family.label}…", fg="#4cc2ff")
        self._append(f"\n=== Solar for the {family.label} ===")
        loader = Loader(family, self.say)
        threading.Thread(target=self._work, args=(loader, family), daemon=True).start()

    def _work(self, loader: Loader, family: Family) -> None:
        try:
            serial = loader.run()
            self.q.put(("wheel", family, serial))
            self.q.put(("status", f"Solar for the {family.label} running on {serial}"))
        except Exception as exc:
            self.q.put(("error", f"Failed: {exc}"))
        finally:
            self.q.put(("done",))

    def _finish(self) -> None:
        self.busy = False
        for btn in self.buttons:
            btn.configure(state="normal")

    def _open_wheel(self, family: Family, serial: str) -> None:
        if self.wheel is not None:
            self.wheel.win.destroy()
        self.wheel = ClickWheel(self.root, KeySender(serial), family, serial)
        x = self.root.winfo_rootx() + self.root.winfo_width() + 12
        self.wheel.win.geometry(f"+{max(x, 40)}+{self.root.winfo_rooty()}")
        self._append(f"Clickwheel: wheel→DPAD {KEYS['wheel_up']}/{KEYS['wheel_down']}, "
                     f"top→{KEYS['top']}, bottom→{KEYS['bottom']}, "
                     f"left→{KEYS['left']}, right→{KEYS['right']}, centre→{KEYS['center']}")

    def run(self) -> None:
        self.root.mainloop()


# --------------------------------------------------------------------------- #
# self-check
# --------------------------------------------------------------------------- #

def self_check() -> int:
    r = 100.0
    cases = [((0, 0), "center"), ((0, -0.7 * r), "top"), ((0.7 * r, 0), "right"),
             ((0, 0.7 * r), "bottom"), ((-0.7 * r, 0), "left"),
             ((0.5 * r, -0.5 * r), "ring"), ((0.15 * r, 0.15 * r), "center")]
    for (dx, dy), want in cases:
        got = zone_at(dx, dy, r)
        assert got == want, f"zone_at({dx},{dy}) = {got}, want {want}"

    clockwise = angle_delta((0.0, -r), (r, 0.0))   # 12 o'clock → 3 o'clock
    assert clockwise > 0, "clockwise drag must be positive (wheel down)"
    counter = angle_delta((r, 0.0), (0.0, -r))
    assert counter < 0, "counter-clockwise must be negative (wheel up)"

    steps = notches(NOTCH_RADIANS * 2.5)
    assert steps == ["wheel_down", "wheel_down"], steps
    assert remaining(NOTCH_RADIANS * 2.5) < NOTCH_RADIANS
    assert notches(-NOTCH_RADIANS * 1.1) == ["wheel_up"]

    assert KEYS == {"wheel_up": 19, "wheel_down": 20, "top": 4, "bottom": 62,
                    "left": 47, "right": 32, "center": 66}, KEYS
    assert {f.key for f in FAMILIES.values()} == {"y1", "y2"}
    assert FAMILIES["y1"].rom == "rom.zip" and FAMILIES["y2"].rom == "rom_y2.zip"

    print("self-check OK: zones, notch direction, keycodes, ROM names")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Solar Y1/Y2 VM launcher + clickwheel")
    parser.add_argument("--self-check", action="store_true",
                        help="verify wheel geometry and key table without an emulator")
    args = parser.parse_args()
    if args.self_check:
        return self_check()
    SolarVmApp().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
