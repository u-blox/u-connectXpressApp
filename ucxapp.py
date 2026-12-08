#!/usr/bin/env python3
"""ucxapp, the u-connectXpressApp launcher: build, run, test and find hardware on Windows, Linux (also WSL)
and STM32.

  ucxapp                                    build if needed and start the app (this OS)
  ucxapp COM13 --exec "dev.info"
  ucxapp --virtual nora-b26                 no hardware: the app on a simulated module (nora-w36, nora-b26, ...)
  ucxapp --linux                            Linux build; on Windows it runs inside WSL
  ucxapp --stm32-freertos --board f767 --build --flash --log
  ucxapp --stm32-zephyr --board h753 --build --flash --log
  ucxapp --wasm                             browser build (WebAssembly + Web Serial), served on 127.0.0.1:8098
  ucxapp COM13 --kiosk                      the web page full screen: Matter node, triggers, events (--wasm too)
  ucxapp --matter --build                   only the Matter plug-in for matter.* (host and browser builds include it)
  ucxapp --publish-web "new look"          build and test the browser site, commit app/web + app/wasm, push (Pages)
  ucxapp --detect                           find NORA modules, GNSS receivers, IMUs, modems and PPK2
  ucxapp --detect --test tests/hardware   hardware tests on what was found
  ucxapp --detect --detect-force          also ask every other port for a NORA model (boards with plain FTDI names)
  ucxapp --ports COM13,COM24 --test tests/hardware   tests on these modules (A, B, ...), no probing
  ucxapp --coverage                         line coverage of app/src from the offline tests (WSL on Windows)
  ucxapp --doctor                           first-run checks: tools, serial access, modules
  ucxapp --script examples/automation/smoke-test.ucx --junit report.xml

Arguments the launcher does not know go to the app (to pytest with --test); everything after "--" too.
Windows: ucxapp.cmd calls this script. Linux: ./ucxapp.py or python3 ucxapp.py.
"""

import argparse
import binascii
import concurrent.futures
import glob
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BIN = ROOT / "app" / "bin"
SIGNED = ROOT / "app" / "release" / "ucxapp-signed.exe"
IS_WINDOWS = platform.system() == "Windows"
# The app builds against the MERGED API (NORA-W36X + NORA-B26X + Thread + Channel Sounding), which only this branch
# of u-connectClient has; master lacks ucx_api/generated/MERGED and does not build the app.
SUBMODULE_BRANCH = "cmag_merged_api"

BOARDS = {
    "h753": ("nucleo_h753zi", "NUCLEO-H753ZI", "H7", "STM32CubeH7", "stm32h7"),
    "f767": ("nucleo_f767zi", "NUCLEO-F767ZI", "F7", "STM32CubeF7", "stm32f7"),
    "f439": ("nucleo_f439zi", "NUCLEO-F439ZI", "F4", "STM32CubeF4", "stm32f4"),
    "f407": ("f407_disc", "STM32F4DISCOVERY", "F4", "STM32CubeF4", "stm32f4"),
    "f401": ("nucleo_f401re", "NUCLEO-F401RE", "F4", "STM32CubeF4", "stm32f4"),
    "f446": ("nucleo_f446re", "NUCLEO-F446RE", "F4", "STM32CubeF4", "stm32f4"),
    # Lite builds (Wi-Fi + BT/GATT, no net/cert) for 128 KB flash.
    "f103": ("nucleo_f103rb", "NUCLEO-F103RB", "F1", "STM32CubeF1", "stm32f1"),
    "g071": ("nucleo_g071rb", "NUCLEO-G071RB", "G0", "STM32CubeG0", "stm32g0"),
}
# Kept and buildable with --board, but left out of --board all, --everything, CI and releases: their flash is
# full (128 KB lite boards, 512 KB f401/f446), so features grow on the larger boards. The goal is to bring every
# board back, with a minimal variant where the full app no longer fits.
PAUSED_BOARDS = ("g071", "f103", "f401", "f446")
ACTIVE_BOARDS = [b for b in BOARDS if b not in PAUSED_BOARDS]
# Zephyr only: f103 overflows its 128 KB flash.
PAUSED_ZEPHYR_BOARDS = ("f103",)
ZEPHYR_BOARDS = [b for b in ACTIVE_BOARDS if b not in PAUSED_ZEPHYR_BOARDS]
MEMORY_DOC = ROOT / "docs" / "STM32_MEMORY.md"

UBLOX_VID = 0x1546
FTDI_VID = 0x0403
PPK_VID, PPK_PID = 0x1915, 0xC00A   # Nordic Power Profiler Kit II
SNIFFER_PID = 0x522A                # nRF Sniffer for Bluetooth LE firmware (sniff.*)
FTDI_PIDS = {0x6010, 0x6011, 0x6014, 0x601C, 0x6015}
UBLOX_GNSS_PIDS = {0x01A4, 0x01A5, 0x01A6, 0x01A7, 0x01A8, 0x01A9}
GNSS_DESC = re.compile(r"gnss|gps|\b(?:zed|neo|max|lea|evk)-[a-z]?\d", re.IGNORECASE)

# Old verbs of the former u-connectClientAppWin.cmd, kept so existing habits and docs still work.
LEGACY = {
    "debug": ["--debug"], "build": ["--build"], "clean": ["--clean"], "rebuild": ["--rebuild"], "all": ["--all"],
    "signed": ["--signed"], "hid": ["--hid"], "selftest": ["--selftest"], "update": ["--update"],
    "make-release": ["--release"], "sign": ["--sign"], "help": ["--help"],
}


def fail(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def require(tool, hint):
    if tool == "cmake":
        cmake_pinned()
    if shutil.which(tool) is None:
        fail(f"{tool} not found. {hint}")


# One CMake for every build, fetched once into tools/cmake (emsdk does not support 4.2.0 to 4.3.3)
CMAKE_VERSION = "4.4.5"
CMAKE_SHA256 = {   # Kitware's cmake-4.4.5-SHA-256.txt
    "windows-x86_64.zip": "326c826486d46a23cf9d5a1c9ee3a567d427bdd02c4a34071937a2a675cff004",
    "linux-x86_64.tar.gz": "ed85135c5a5135b45e50423cb406dea04ca3338da0b8ef3c9ede963559680be0",
    "linux-aarch64.tar.gz": "301d5063ab259577c1b57ce5490b1aab9ea5c56dc4c822f73499553dab94925f",
}
CMAKE_DIR = ROOT / "tools" / "cmake"


def cmake_pinned():
    """tools/cmake first on PATH; the CMake on PATH where there is no pinned one (other systems, offline)."""
    machine = platform.machine().lower()
    if IS_WINDOWS and machine in ("amd64", "x86_64"):
        kind = "windows-x86_64.zip"
    elif platform.system() == "Linux" and machine in ("x86_64", "aarch64", "arm64"):
        kind = "linux-x86_64.tar.gz" if machine == "x86_64" else "linux-aarch64.tar.gz"
    else:
        return
    name = f"cmake-{CMAKE_VERSION}-{kind.split('.')[0]}"
    bindir = CMAKE_DIR / name / "bin"
    if not (bindir / ("cmake.exe" if IS_WINDOWS else "cmake")).is_file():
        from urllib.request import urlopen
        url = f"https://github.com/Kitware/CMake/releases/download/v{CMAKE_VERSION}/cmake-{CMAKE_VERSION}-{kind}"
        print(f"Fetching CMake {CMAKE_VERSION} into {CMAKE_DIR.relative_to(ROOT)} (once) ...", flush=True)
        try:
            with urlopen(url, timeout=120) as r:
                data = r.read()
        except OSError as exc:
            if shutil.which("cmake") is None:
                fail(f"CMake {CMAKE_VERSION} could not be fetched ({exc}); install CMake from https://cmake.org/download/")
            print(f"WARNING: CMake {CMAKE_VERSION} could not be fetched ({exc}); using the CMake on PATH")
            return
        if hashlib.sha256(data).hexdigest() != CMAKE_SHA256[kind]:
            fail(f"{url} does not have the expected SHA-256")
        CMAKE_DIR.mkdir(parents=True, exist_ok=True)
        if kind.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                z.extractall(CMAKE_DIR)
        else:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
                t.extractall(CMAKE_DIR, filter="data")
    if str(bindir) not in os.environ["PATH"].split(os.pathsep):
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ["PATH"]


def check(cmd, what, **kw):
    print(">", " ".join(str(c) for c in cmd))
    if subprocess.call([str(c) for c in cmd], cwd=kw.pop("cwd", ROOT), **kw) != 0:
        fail(f"{what} failed")


def parse(argv):
    raw = []
    if "--" in argv:
        i = argv.index("--")
        argv, raw = argv[:i], argv[i + 1:]
    if argv and argv[0].lower() in LEGACY:
        head, argv = list(LEGACY[argv[0].lower()]), argv[1:]
        if head[0] in ("--clean", "--rebuild") and argv and argv[0].lower() in ("debug", "release"):
            head += ["--debug"] if argv[0].lower() == "debug" else []
            argv = argv[1:]
        argv = head + argv

    p = argparse.ArgumentParser(prog="ucxapp", description=__doc__, allow_abbrev=False,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_argument_group("target (default: this OS)")
    g.add_argument("--linux", action="store_true",
                   help="Linux build; on Windows run it inside WSL, or on --linux-host")
    g.add_argument("--linux-host", metavar="USER@HOST[:DIR]", default=os.environ.get("UCX_LINUX_HOST") or None,
                   help="run the Linux build, tests and app on this machine over SSH (key login); the working tree "
                        "is copied to DIR (default ~/ucxapp) first, changed files only (default: UCX_LINUX_HOST)")
    g.add_argument("--stm32-freertos", "--stm32", dest="stm32", action="store_true",
                   help="FreeRTOS firmware for STM32 boards (--stm32 is the old name)")
    g.add_argument("--stm32-zephyr", action="store_true",
                   help="Zephyr firmware for STM32 boards (west; ZEPHYR_BASE, UCXAPP_ZEPHYR_MODULES)")
    g.add_argument("--board", default="h753", choices=[*BOARDS, "all"],
                   help="STM32 board (default h753)")
    g.add_argument("--wasm", action="store_true",
                   help="browser build: the app as WebAssembly, the module over Web Serial (emsdk: EMSDK, C:/emsdk "
                        "or ~/emsdk); build/wasm/site, served on 127.0.0.1:8098 unless only --build/--clean")
    g.add_argument("--matter", action="store_true",
                   help="only the Matter plug-in (ucxmatter) behind matter.*: fetches the Matter SDK on first use "
                        "(one commit, about 150 MB), builds it with gn, ninja and GCC (MinGW-w64 on Windows) in "
                        "build/matter and puts it next to the app; then starts the app unless only --build/--clean. "
                        "Host and --wasm builds include it without this option")
    g.add_argument("--no-matter", action="store_true",
                   help="host and --wasm builds without the Matter plug-in (they build it when GCC is found)")
    g.add_argument("--zap", action="store_true",
                   help="with --matter: regenerate the data model code in matter/data_model from ucxmatter.zap (after "
                        "editing it with the ZAP tool; ZAP_INSTALL_PATH or ../u-connectMatter/tools/zap-*)")
    g.add_argument("--keylog", action="store_true",
                   help="with --matter: a debug plug-in that writes the node's session keys to the file "
                        "UCX_KEYLOG_FILE names, for Wireshark; never hand it on (matter.status says KEY LOG BUILD). "
                        "A build without this option has no such code")
    g = p.add_argument_group("build")
    g.add_argument("--build", action="store_true", help="build, then stop (add --run to start the app)")
    g.add_argument("--clean", action="store_true", help="remove build output")
    g.add_argument("--rebuild", action="store_true", help="clean, reconfigure and build")
    g.add_argument("--debug", action="store_true", help="Debug configuration (host builds)")
    g.add_argument("--all", action="store_true", help="build Debug and Release (Windows)")
    g.add_argument("--everything", action="store_true",
                   help="with --build/--rebuild/--clean: Windows, Linux (WSL), every STM32 board on FreeRTOS and, "
                        "when a Zephyr workspace is found, on Zephyr, and, when emsdk is installed, the WebAssembly "
                        "site in parallel, one table of results and warnings, then the offline tests")
    g.add_argument("--run", action="store_true", help="start the app after --build/--clean/--rebuild/--sign")
    g = p.add_argument_group("STM32")
    g.add_argument("--erase", action="store_true", help="erase the whole flash")
    g.add_argument("--recover", action="store_true", help="same as --erase (unlocks a stuck target)")
    g.add_argument("--flash", action="store_true", help="flash the built image over ST-Link")
    g.add_argument("--log", nargs="?", const="", metavar="PORT", help="console on the ST-Link VCP")
    g.add_argument("--put", metavar="FILE", help="copy a file to the board over the console (YMODEM, file.recv)")
    g.add_argument("--get", metavar="FILE", help="copy a file from the board over the console (YMODEM, file.send)")
    g.add_argument("--send", action="append", metavar="CMD",
                   help="run a command on the board's console and print its reply (until 2 s of quiet); "
                        "repeat for more; a long command (gatt.server.aio 600) goes on running on the board")
    g.add_argument("--port", "--ports", dest="ports", metavar="PORT[,PORT...]",
                   help="module ports in order A,B,C... for --detect/--test (no probing); the first one for the "
                        "app and --script; with --put/--get/--send the console port (default: the ST-Link VCP)")
    g = p.add_argument_group("run")
    g.add_argument("--signed", action="store_true", help="run app/release/ucxapp-signed.exe")
    g.add_argument("--hid", action="store_true", help="start in HID keyboard mode")
    g.add_argument("--virtual", nargs="?", const="nora-w36", choices=sorted(VIRTUAL), metavar="MODULE",
                   help="run on a simulated module, no hardware: " + ", ".join(sorted(VIRTUAL)) + " (default nora-w36)")
    g.add_argument("--kiosk", action="store_true",
                   help="the web page full screen in its kiosk view (Matter node, triggers, events): the app's "
                        "--kiosk (web.kiosk), or with --wasm the browser build opened in a kiosk window")
    g = p.add_argument_group("tools")
    g.add_argument("--detect", action="store_true", help="find NORA modules, GNSS receivers, IMUs, modems and PPK2")
    g.add_argument("--detect-force", action="store_true",
                   help="--detect that also asks every other serial port for its model (AT+GMM), for modules on "
                        "boards whose USB name does not say NORA (about 25 s)")
    g.add_argument("--test", action="store_true", help="run pytest (with --detect: on the detected hardware)")
    g.add_argument("--coverage", action="store_true",
                   help="gcov build (Linux; on Windows inside WSL), run pytest on it and report line coverage of "
                        "app/src to build/coverage.txt")
    g.add_argument("--selftest", action="store_true", help="check the workspace and the built executables")
    g.add_argument("--doctor", action="store_true",
                   help="--selftest plus Python, serial access and the attached modules (first-run troubleshooting)")
    g.add_argument("--script", metavar="FILE",
                   help="run a command script (one command per line, 'expect <regex>', 'expect-fail') and report "
                        "PASS/FAIL per step; ${NAME} takes environment variables")
    g.add_argument("--junit", metavar="FILE", help="with --script: also write a JUnit XML report")
    g.add_argument("--symbolize", nargs="+", metavar="ADDR",
                   help="function, file and line of addresses in app/bin/ucxapp-debug.exe from its PDB (Windows): "
                        "the app's frames of a gdb backtrace (with --base, the exe's load address) or fault "
                        "offsets from the Windows event log")
    g.add_argument("--base", default="0x140000000", metavar="ADDR",
                   help="with --symbolize: where the exe was loaded (default 0x140000000); smaller addresses are "
                        "offsets into the exe")
    g.add_argument("--update", action="store_true", help=f"update u-connectClient to {SUBMODULE_BRANCH}")
    g.add_argument("--sign", metavar="THUMBPRINT", help="sign the Release exe into app/release (Windows)")
    g.add_argument("--release", action="store_true", help="run scripts/release.py with the remaining arguments")
    g.add_argument("--web-preview", nargs="?", const=8099, type=int, metavar="PORT",
                   help="serve app/web/index.html on 127.0.0.1 (default port 8099) with this build's commands; "
                        "commands run in the host app without a module")
    g.add_argument("--publish-web", nargs="?", const="Web: update the browser site", metavar="MESSAGE",
                   help="build the WebAssembly site, run the web tests, commit app/web and app/wasm with MESSAGE and "
                        "push master; the pages workflow then deploys it to GitHub Pages")
    args, extra = p.parse_known_args(argv)
    args.detect = args.detect or args.detect_force
    if args.ports is not None:
        args.ports = [x.strip() for x in args.ports.split(",") if x.strip()]
        if not args.ports:
            p.error("--ports needs at least one port")
        if len(args.ports) > 26:
            p.error("--ports takes at most 26 ports (A..Z)")
    return args, extra + raw, argv


# ---- Host build (Windows / Linux) ----

def host_exe(debug):
    if not IS_WINDOWS:
        return BIN / "ucxapp"
    return BIN / ("ucxapp-debug.exe" if debug else "ucxapp.exe")


def symbolize(exe, base, addrs):
    """Prints function, file and line of each address in exe from its PDB through dbghelp. gdb reads the plug-in's
    DWARF but not MSVC's PDB, so the app's own frames of a gdb backtrace are bare addresses."""
    if not IS_WINDOWS:
        print("--symbolize: Windows only (on Linux gdb reads the app's symbols itself)")
        return 1
    if not exe.with_suffix(".pdb").exists():
        print(f"--symbolize: no {exe.with_suffix('.pdb').name}; build it with: .\\ucxapp --debug --build")
        return 1
    import ctypes
    from ctypes import wintypes as w

    class SymbolInfo(ctypes.Structure):
        _fields_ = [("SizeOfStruct", w.ULONG), ("TypeIndex", w.ULONG), ("Reserved", ctypes.c_uint64 * 2),
                    ("Index", w.ULONG), ("Size", w.ULONG), ("ModBase", ctypes.c_uint64), ("Flags", w.ULONG),
                    ("Value", ctypes.c_uint64), ("Address", ctypes.c_uint64), ("Register", w.ULONG),
                    ("Scope", w.ULONG), ("Tag", w.ULONG), ("NameLen", w.ULONG), ("MaxNameLen", w.ULONG),
                    ("Name", ctypes.c_char * 256)]

    class Line(ctypes.Structure):
        _fields_ = [("SizeOfStruct", w.DWORD), ("Key", ctypes.c_void_p), ("LineNumber", w.DWORD),
                    ("FileName", ctypes.c_char_p), ("Address", ctypes.c_uint64)]

    dbg, proc = ctypes.WinDLL("dbghelp"), ctypes.c_void_p(-1)
    dbg.SymLoadModuleEx.restype = ctypes.c_uint64
    dbg.SymLoadModuleEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p,
                                    ctypes.c_uint64, w.DWORD, ctypes.c_void_p, w.DWORD]
    dbg.SymFromAddr.argtypes = [ctypes.c_void_p, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p]
    dbg.SymGetLineFromAddr64.argtypes = [ctypes.c_void_p, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p]
    dbg.SymSetOptions(0x12)   # SYMOPT_UNDNAME | SYMOPT_LOAD_LINES
    dbg.SymInitialize(proc, None, False)
    if not dbg.SymLoadModuleEx(proc, None, str(exe).encode(), None, base, 0, None, 0):
        print(f"--symbolize: dbghelp cannot load {exe}")
        return 1
    for addr in addrs:
        at = addr if addr >= base else base + addr
        sym = SymbolInfo(SizeOfStruct=88, MaxNameLen=255)   # 88: sizeof(SYMBOL_INFO)
        line, disp, disp64 = Line(SizeOfStruct=ctypes.sizeof(Line)), w.DWORD(), ctypes.c_uint64()
        if not dbg.SymFromAddr(proc, at, ctypes.byref(disp64), ctypes.byref(sym)):
            print(f"{addr:#x}  ?")
            continue
        where = ""
        if dbg.SymGetLineFromAddr64(proc, at, ctypes.byref(disp), ctypes.byref(line)) and line.FileName:
            where = f"  {Path(line.FileName.decode()).name}:{line.LineNumber}"
        if not where and not disp64.value < sym.Size:   # past the nearest symbol (__ImageBase, padding)
            print(f"{addr:#x}  ?")
            continue
        print(f"{addr:#x}  {sym.Name.decode()}+{disp64.value:#x}{where}")
    dbg.SymCleanup(proc)
    return 0


def extra_dir():
    """The folder of an extra command pack (UCXAPP_EXTRA_DIR, see BUILDING.md) in CMake's form, "" for none."""
    path = os.environ.get("UCXAPP_EXTRA_DIR", "")
    return Path(path).resolve().as_posix() if path else ""


def extra_changed(cache):
    """True when the build folder was configured with another extra command pack than the one asked for now."""
    try:
        found = re.search(r"^UCXAPP_EXTRA_DIR:PATH=(.*)$", cache.read_text(errors="replace"), re.M)
    except OSError:
        return False
    return (found.group(1).strip() if found else "") != extra_dir()


def newest_source():
    files = [*(ROOT / "app" / "src").iterdir(), ROOT / "app" / "CMakeLists.txt"]
    # The u-connectClient parts the host build compiles, so a library update or fix also triggers a rebuild.
    lib = ROOT / "u-connectClient"
    for sub in ("src", "inc", "ucx_api", "ports/os", "ports/uart"):
        files += (lib / sub).rglob("*.[ch]")
    files += (lib / "ports").glob("*.h")
    if extra_dir():
        files += Path(extra_dir()).iterdir()
    return max(f.stat().st_mtime for f in files if f.is_file())


def stale(exe):
    return (not exe.exists() or newest_source() > exe.stat().st_mtime
            or extra_changed(build_dir() / "CMakeCache.txt"))


def build_dir():
    if IS_WINDOWS:
        return ROOT / "build" / "windows"
    # WSL on a Windows drive (/mnt/x) is slow; build on the Linux disk, the exe still goes to app/bin.
    if str(ROOT).startswith("/mnt/"):
        return Path.home() / "ucxapp-build"
    return ROOT / "build" / "linux"


def host_clean(configs):
    bd = build_dir()
    if IS_WINDOWS:
        for c in configs:
            if (bd / "CMakeCache.txt").exists():
                subprocess.call(["cmake", "--build", str(bd), "--config", c, "--target", "clean"], cwd=ROOT)
    else:
        shutil.rmtree(bd, ignore_errors=True)
        (BIN / "ucxapp").unlink(missing_ok=True)
    print("Cleaned", bd)


def cache_moved(cache, source=None):
    """True when the CMake cache was made in another folder, for other sources (repo moved or renamed) or by another
    CMake than the one on PATH (the pinned one in tools/cmake): its regeneration would mix two CMakes' modules."""
    try:
        text = cache.read_text(errors="replace")
    except OSError:
        return False
    m = re.search(r"^CMAKE_CACHEFILE_DIR:INTERNAL=(.*)$", text, re.M)
    src = re.search(r"^CMAKE_HOME_DIRECTORY:INTERNAL=(.*)$", text, re.M)
    made_by = re.search(r"^CMAKE_COMMAND:INTERNAL=(.*)$", text, re.M)
    cmake = shutil.which("cmake")
    return ((m is not None and Path(m.group(1).strip()).resolve() != cache.parent.resolve())
            or (src is not None and Path(src.group(1).strip()).resolve() != (source or ROOT / "app").resolve())
            or (made_by is not None and cmake is not None
                and Path(made_by.group(1).strip()).resolve() != Path(cmake).resolve()))


def host_build(configs, fresh=False):
    require("cmake", "Install CMake 3.15+ from https://cmake.org/download/ and add it to PATH.")
    if not (ROOT / "u-connectClient" / "u-connectClient.cmake").exists():
        check(["git", "submodule", "update", "--init", "u-connectClient"], "submodule init")
    bd = build_dir()
    cache = bd / "CMakeCache.txt"
    if cache_moved(cache):
        print("Build folder was configured for another path or by another CMake; reconfiguring")
        fresh = True
        shutil.rmtree(bd / "CMakeFiles", ignore_errors=True)
    if fresh:
        cache.unlink(missing_ok=True)
    extra = f"-DUCXAPP_EXTRA_DIR={extra_dir()}"
    if IS_WINDOWS and not cache.exists():
        if subprocess.call(["cmake", "-S", "app", "-B", str(bd), "-A", "x64", extra], cwd=ROOT) != 0:
            fail("CMake configure failed. Visual Studio 2022 with 'Desktop development with C++' is needed: "
                 "https://aka.ms/vs/17/release/vs_BuildTools.exe")
    elif IS_WINDOWS and (extra_changed(cache) or not (bd / "ucxapp.vcxproj").exists()):
        # Another extra command pack, or a build dir from before the exe was renamed; the cache keeps its platform.
        check(["cmake", "-S", "app", "-B", bd, extra], "CMake reconfigure")
    for c in configs:
        if not IS_WINDOWS:
            check(["cmake", "-S", "app", "-B", bd, f"-DCMAKE_BUILD_TYPE={c}", extra], "CMake configure")
        check(["cmake", "--build", bd, "--config", c, "--target", "ucxapp", "--parallel", str(os.cpu_count() or 4),
               *(["--clean-first"] if fresh else [])], f"{c} build")


def pick_exe(args):
    """The exe to start: builds when sources are newer; prefers the signed exe when it is at least as new."""
    config = "Debug" if args.debug else "Release"
    exe = host_exe(args.debug)
    if args.signed:
        if not SIGNED.exists():
            fail(f"{SIGNED.relative_to(ROOT)} missing, create it with --sign THUMBPRINT")
        return SIGNED
    use_signed = IS_WINDOWS and not args.debug and SIGNED.exists()
    if use_signed and not exe.exists() and newest_source() <= SIGNED.stat().st_mtime + 60:
        return SIGNED
    if stale(exe):
        host_build([config])
    matter_default(args, explicit=False)
    if use_signed and SIGNED.stat().st_mtime >= exe.stat().st_mtime:
        return SIGNED
    return exe


def wsl_serial_hint():
    try:
        if "microsoft" not in Path("/proc/version").read_text().lower():
            return
    except OSError:
        return
    if not glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"):
        print("NOTE: WSL sees no USB serial ports. Attach the EVK from Windows (admin PowerShell):\n"
              "  usbipd list; usbipd bind --busid <id>; usbipd attach --wsl --busid <id>")


# Not needed to build or test on Linux: reference-only submodules and the STM32Cube HALs (tens of thousands of files).
LINUX_HOST_SKIP = ("sps", "u-connectXpress", "u-connectClient/ports/extra")


def linux_host_split(spec):
    host, _, path = spec.partition(":")
    return host, path or "~/ucxapp"


def remote_path(path):
    return "~/" + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)


def linux_host_files():
    """{path: (source, to_lf)} for the working tree and its initialized submodules, as a Linux checkout has them."""
    repos, todo = [""], [""]
    while todo:
        repo = todo.pop()
        staged = subprocess.run(["git", "ls-files", "--stage", "-z"], cwd=ROOT / repo, capture_output=True).stdout
        for rec in staged.decode("utf-8", "replace").split("\0"):
            if rec.startswith("160000 "):
                sub = f"{repo}/{rec.partition(chr(9))[2]}".lstrip("/")
                if not sub.startswith(LINUX_HOST_SKIP) and (ROOT / sub / ".git").exists():
                    repos.append(sub)
                    todo.append(sub)
    files = {}
    for repo in repos:
        cwd = ROOT / repo
        listed = subprocess.run(["git", "ls-files", "--eol", "-z"], cwd=cwd, capture_output=True).stdout
        for rec in listed.decode("utf-8", "replace").split("\0"):
            info, _, name = rec.partition("\t")
            path = f"{repo}/{name}" if repo else name
            if name and (ROOT / path).is_file():
                files[path] = "i/lf" in info and "eol=crlf" not in info and "w/lf" not in info
        new = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=cwd,
                             capture_output=True).stdout
        for name in new.decode("utf-8", "replace").split("\0"):
            path = f"{repo}/{name}" if repo else name
            if name and (ROOT / path).is_file() and path not in files:
                files[path] = False
    return files


def linux_host_sync(spec):
    """Copy the working tree (uncommitted edits too) to spec = user@host[:dir]; only changed files after the first
    time. The local manifest and the remote .ucxapp-sync id must match, otherwise everything is     sent again."""
    require("ssh", "Install the OpenSSH client and set up key login: ssh-copy-id " + linux_host_split(spec)[0])
    host, path = linux_host_split(spec)
    manifest = ROOT / "build" / "linux-host" / (re.sub(r"[^\w.-]", "_", spec) + ".json")
    try:
        old = json.loads(manifest.read_text())
    except (OSError, ValueError):
        old = {"id": "", "files": {}}
    rid = subprocess.run(["ssh", "-o", "BatchMode=yes", host, f"cat {remote_path(path)}/.ucxapp-sync 2>/dev/null"],
                         capture_output=True, text=True)
    if rid.returncode == 255:
        fail(f"ssh {host} failed (key login needed: ssh-copy-id {host}): {rid.stderr.strip()}")
    known = old["files"] if old["id"] and rid.stdout.strip() == old["id"] else {}
    files = linux_host_files()
    stamps, changed = {}, []
    for name, to_lf in files.items():
        st = (ROOT / name).stat()
        stamps[name] = [st.st_mtime_ns, st.st_size]
        if known.get(name) != stamps[name]:
            changed.append((name, to_lf, st))
    gone = sorted(set(known) - set(files))
    new_id = uuid.uuid4().hex
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def add(name, data, mode=0o644, mtime=None):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            info.mtime = time.time() if mtime is None else mtime
            tar.addfile(info, io.BytesIO(data))
        for name, to_lf, st in changed:
            data = (ROOT / name).read_bytes()
            if to_lf:
                data = data.replace(b"\r\n", b"\n")
            add(name, data, 0o755 if name.endswith((".sh", ".py")) else 0o644, st.st_mtime)
        add(".ucxapp-deleted", "\n".join(gone).encode())
        add(".ucxapp-sync", new_id.encode())
    remote = (f"mkdir -p {remote_path(path)} && cd {remote_path(path)} && tar -xzf - && "
              "tr '\\n' '\\0' < .ucxapp-deleted | xargs -0 -r rm -f -- && rm -f .ucxapp-deleted")
    print(f"Syncing to {host}:{path}: {len(changed)} changed, {len(gone)} removed "
          f"({len(buf.getvalue()) // 1024} KB)")
    if subprocess.run(["ssh", "-o", "BatchMode=yes", host, remote], input=buf.getvalue()).returncode != 0:
        fail(f"copying the tree to {host} failed")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"id": new_id, "files": stamps}))
    return host, path


def linux_host_run(spec, forward):
    host, path = linux_host_sync(spec)
    tty = ["-t"] if sys.stdin.isatty() and sys.stdout.isatty() else []
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(os.environ.items())
                   if k.startswith("UCX_") and k != "UCX_LINUX_HOST")
    args = " ".join(shlex.quote(a) for a in forward)
    cmd = f"cd {remote_path(path)} && {env + ' ' if env else ''}python3 ucxapp.py {args}"
    return subprocess.call(["ssh", *tty, host, cmd])


def shown(path):
    """A path relative to the repo when it is inside it (UCX_APP_EXE may point anywhere, e.g. a coverage build)."""
    try:
        return str(Path(path).relative_to(ROOT))
    except ValueError:
        return str(path)


def run_app(exe, app_args):
    print("Starting", shown(exe), *app_args)
    if not IS_WINDOWS:
        wsl_serial_hint()
        os.chdir(ROOT)
        os.execv(str(exe), [str(exe), *app_args])
    # The app handles Ctrl-C itself; the launcher must not die and kill it.
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return subprocess.call([str(exe), *app_args], cwd=ROOT)
    finally:
        signal.signal(signal.SIGINT, old)


def sign(thumbprint):
    if not IS_WINDOWS:
        fail("--sign needs Windows (signtool and the certificate token)")
    sys.path.insert(0, str(ROOT / "scripts"))
    from release import find_signtool

    exe = host_exe(False)
    if not exe.exists():
        fail(f"{exe.relative_to(ROOT)} missing, build it first (--rebuild)")
    tool = find_signtool()
    check([tool, "sign", "/sha1", thumbprint, "/tr", "http://timestamp.digicert.com", "/td", "sha256",
           "/fd", "sha256", exe], "signing (is the certificate token inserted?)")
    check([tool, "verify", "/pa", exe], "signature verification")
    SIGNED.parent.mkdir(exist_ok=True)
    shutil.copy2(exe, SIGNED)
    print("Signed:", SIGNED.relative_to(ROOT))
    plugin = matter_plugin()
    if plugin.exists():
        # the app loads the plug-in from its own folder: the signed exe gets a signed copy next to it
        signed = SIGNED.parent / plugin.name
        shutil.copy2(plugin, signed)
        check([tool, "sign", "/sha1", thumbprint, "/tr", "http://timestamp.digicert.com", "/td", "sha256",
               "/fd", "sha256", signed], "signing the Matter plug-in")
        check([tool, "verify", "/pa", signed], "signature verification of the Matter plug-in")
        print("Signed:", signed.relative_to(ROOT))


def host(args, extra):
    configs = ["Debug", "Release"] if args.all else ["Debug" if args.debug else "Release"]
    if args.clean or args.rebuild:
        host_clean(configs if (args.debug or args.all or args.rebuild) else ["Debug", "Release"])
    if args.build or args.rebuild or args.all:
        host_build(configs, fresh=args.rebuild)
        matter_default(args, explicit=True)
    if args.sign:
        sign(args.sign)
    if (args.build or args.clean or args.rebuild or args.all or args.sign) and not args.run:
        return 0
    if args.virtual and os.environ.get("UCX_APP_EXE"):   # the tests' own exe: never rebuild app/bin under them
        return run_virtual(Path(os.environ["UCX_APP_EXE"]), args.virtual, extra)
    exe = pick_exe(args)
    extra = [*extra, "--exec", "hid.setup", "--shell"] if args.hid else extra
    extra = [*extra, "--kiosk"] if args.kiosk else extra
    if args.virtual:
        return run_virtual(exe, args.virtual, extra)
    return run_app(exe, extra)


# The browser's virtual modules (app/wasm/v*.json) and the vucx profile each is made from.
VIRTUAL = {"nora-w36": "nora-w36.yaml", "nora-b26": "nora-b26-ble.yaml",
           "nora-b26-thread": "nora-b26-ble-thread.yaml", "alma-w1": "alma-w1-thread.yaml"}


def run_virtual(exe, name, app_args):
    """Starts the vucx simulator of `name` on a free TCP port and the app on it (tcp:127.0.0.1:PORT)."""
    try:
        import yaml  # noqa: F401  (vucx reads its profiles with it)
    except ImportError:
        fail(f"--virtual needs PyYAML: {sys.executable} -m pip install pyyaml")
    sim = subprocess.Popen([sys.executable, "-m", "harness.vucx", "--tcp", "0", VIRTUAL[name]], cwd=ROOT / "tests",
                           stdout=subprocess.PIPE, text=True)
    try:
        port = (sim.stdout.readline() or "").strip()
        if not port.startswith("tcp:"):
            fail(f"the {name} simulator did not start")
        print(f"Simulated {name} on {port}", flush=True)
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)   # the app handles Ctrl-C itself
        try:
            print("Starting", shown(exe), port, *app_args, flush=True)
            return subprocess.call([str(exe), port, *app_args], cwd=ROOT)
        finally:
            signal.signal(signal.SIGINT, old)
    finally:
        sim.terminate()
        sim.wait(timeout=5)


# ---- Hardware detection ----

def classify(vid, pid, desc):
    d = desc.lower()
    if (vid == PPK_VID and pid == PPK_PID) or "ppk2" in d:
        return "PPK2"
    if (vid == PPK_VID and pid == SNIFFER_PID) or "nrf sniffer" in d:
        return "nRF Sniffer"
    if "stlink" in d or "st-link" in d:
        return "STM32 console"
    if "bluetooth" in d or "active management" in d:
        return "skip"
    if (vid == UBLOX_VID and pid in UBLOX_GNSS_PIDS) or GNSS_DESC.search(desc):
        return "GNSS"
    if vid == FTDI_VID and pid in FTDI_PIDS:
        return "EVK (FTDI)"
    if vid == UBLOX_VID:
        return "u-blox"
    if any(k in d for k in ("ch340", "cp210", "witmotion", "pl2303")):
        return "USB-UART (IMU/GNSS?)"
    return ""


def list_ports(exe):
    """(name, description, role) for every serial port; pyserial when installed, else the app's --list-ports."""
    try:
        from serial.tools import list_ports as lp

        return [(p.device, p.description or "", classify(p.vid, p.pid, p.description or "")) for p in lp.comports()]
    except ImportError:
        out = app_output(exe, "--list-ports", timeout=20)
        ports = []
        for line in out.splitlines():
            m = re.match(r"(\S+)\s+(?:available|no access)\s*(.*)", line)
            if m:
                ports.append((m.group(1), m.group(2), classify(None, None, m.group(2))))
        return ports


def app_output(exe, *app_args, timeout):
    try:
        r = subprocess.run([str(exe), *app_args], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        print(f"  ({' '.join(app_args)} timed out after {timeout} s)")
        return ""


def module_ports(list_modules_output):
    """Port names from `--list-modules`; log lines such as '[..][DBG ] Loaded FTDI DLL' are ignored."""
    return re.findall(r"^\s*(COM\d+|/dev/\S+)\s*$", list_modules_output, re.MULTILINE)


def find_gnss(exe):
    """(port, baud, details) of the receiver gnss.detect reports first, or None."""
    out = app_output(Path(exe), "--exec", "gnss.detect", timeout=240)
    m = re.search(r"^\s*(COM\d+|/dev/[^\s:(]+)[^\n]*?GNSS at (\d+) baud:?\s*(.*)$", out, re.MULTILINE)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def find_imu(exe):
    """(port, baud, kind) of the IMU imu.detect reports first, or None."""
    out = app_output(Path(exe), "--exec", "imu.detect", timeout=240)
    m = re.search(r"^\s*(COM\d+|/dev/[^\s:(]+)[^\n]*?:\s+(\S[^\n]*?) IMU at (\d+) baud", out, re.MULTILINE)
    return (m.group(1), m.group(3), m.group(2)) if m else None


def find_cell(exe):
    """(port, baud, maker and model) of the cellular modem cell.detect reports first, or None.

    cell.detect also powers on the SARA-R5 of an XPLR-IOT-1 through its NORA-B1 shell."""
    out = app_output(Path(exe), "--exec", "cell.detect", timeout=240)
    m = re.search(r"^\s*(COM\d+|/dev/[^\s:(]+)[^\n]*?: AT module at (\d+) baud: (.*)$", out, re.MULTILINE)
    return (m.group(1), m.group(2), m.group(3).strip()) if m else None


def find_ppk(exe):
    """(port, "", details) of the first Nordic Power Profiler Kit II ppk.detect reports, or None (no baud: USB)."""
    out = app_output(Path(exe), "--exec", "ppk.detect", timeout=60)
    m = re.search(r"^\s*(COM\d+|/dev/[^\s:(]+)[^\n]*?: (Power Profiler Kit II[^\n]*)$", out, re.MULTILINE)
    return (m.group(1), "", m.group(2).strip()) if m else None


HUB_CONSOLE = (0x1A86, 0x55D2)   # WCH CH342: the first of its two ports is the i.MX 91/93 kit's Linux console
HUB_PROMPT = re.compile(r"\b(u-blox-hub-[\w-]+) login:|root@(u-blox-hub-[\w-]+):")


def hub_name(console_text):
    """The u-blox Matter hub's host name from what its console printed (login prompt or root shell), or None."""
    m = HUB_PROMPT.search(console_text)
    return (m.group(1) or m.group(2)) if m else None


def find_matter_hub():
    """(port, host name) of a u-blox Matter hub (i.MX 91/93 kit with chip-tool) on its serial console, or None.

    Only the first port of a CH342 is asked, with one Enter: a login prompt or a root shell answers with the name.
    Windows often reports no USB location for that first port; such a port is asked too."""
    try:
        import serial
        from serial.tools import list_ports as lp
    except ImportError:
        return None
    for p in sorted(lp.comports(), key=lambda p: p.device):
        if (p.vid, p.pid) != HUB_CONSOLE or (p.location and not p.location.endswith(".0")):
            continue
        try:
            with serial.Serial(p.device, 115200, timeout=0.2) as console:
                console.reset_input_buffer()
                console.write(b"\n")
                text, deadline = "", time.time() + 2
                while time.time() < deadline and hub_name(text) is None:
                    text += console.read(512).decode(errors="replace")
        except (OSError, serial.SerialException):
            continue
        if hub_name(text):
            return p.device, hub_name(text)
    return None


def detect(exe, ports=None, force=False):
    """Prints what is attached and returns the matching UCX_* test variables; ports overrides the module search.

    force also probes every other port with dev.info and keeps those that answer with a NORA model."""
    env = {}
    print("Serial ports:")
    serial_ports = list_ports(exe)
    for name, desc, role in serial_ports:
        print(f"  {name:<14} {role:<22} {desc}")

    modules = ports or module_ports(app_output(exe, "--list-modules", timeout=30))
    print("NORA modules" + (" (--ports):" if ports else " (probing every port):" if force else ":"))
    with concurrent.futures.ThreadPoolExecutor() as pool:
        infos = list(pool.map(lambda p: app_output(exe, p, "--exec", "dev.info", timeout=60), modules))
        if force and not ports:
            others = [n for n, _, role in serial_ports if role not in ("skip", "PPK2", "nRF Sniffer")
                      and n not in modules]
            for port, info in zip(others, pool.map(lambda p: app_output(exe, p, "--exec", "dev.info", timeout=60),
                                                   others), strict=True):
                if re.search(r"\bNORA-[A-Z0-9]", info):
                    modules.append(port)
                    infos.append(info)
    if not ports:
        # Wi-Fi modules (NORA-W*) first, so UCX_PORT_A/B can run the Wi-Fi tests whatever order the OS lists them in
        pairs = sorted(zip(modules, infos, strict=True), key=lambda pi: "NORA-W" not in pi[1])
        modules, infos = [p for p, _ in pairs], [i for _, i in pairs]
    answering = []
    for port, info in zip(modules, infos, strict=True):
        m = re.search(r"\b(NORA-[A-Z0-9]+[\w-]*)", info)
        v = re.search(r"Firmware Version:\s*(\S+)", info)
        if m or ports:
            answering.append(port)
        name = m.group(1) + (f" ({v.group(1)})" if v else "") if m else \
            "(no answer to dev.info: not used by the tests, power-cycle it)"
        print(f"  {port:<14} {name}")
    env.update(port_env(answering))
    if not modules:
        print("  none")

    print("GNSS (gnss.detect):")
    gnss = find_gnss(exe)
    if gnss:
        env["UCX_GNSS_PORT"], env["UCX_GNSS_BAUD"] = gnss[0], gnss[1]
        print(f"  {gnss[0]} at {gnss[1]} baud {gnss[2]}")
    else:
        print("  none")

    print("IMU (imu.detect):")
    imu = find_imu(exe)
    if imu:
        env["UCX_IMU_PORT"], env["UCX_IMU_BAUD"] = imu[0], imu[1]
        print(f"  {imu[0]} {imu[2]} at {imu[1]} baud")
    else:
        print("  none")

    print("Cellular (cell.detect):")
    cell = find_cell(exe)
    if cell:
        env["UCX_CELL_PORT"], env["UCX_CELL_BAUD"] = cell[0], cell[1]
        print(f"  {cell[0]} {cell[2]} at {cell[1]} baud")
    else:
        print("  none")

    print("Power Profiler Kit II (ppk.detect):")
    ppk = find_ppk(exe)
    if ppk:
        env["UCX_PPK_PORT"] = ppk[0]
        print(f"  {ppk[0]} {ppk[2]}")
    else:
        print("  none")

    print("nRF Sniffer for Bluetooth LE (sniff.start):")
    sniffers = [n for n, _, role in serial_ports if role == "nRF Sniffer"]
    print("  " + (", ".join(sniffers) if sniffers else "none"))

    print("Matter hub (i.MX 91/93 with chip-tool, commissions the node in the Matter tests):")
    hub = find_matter_hub()
    if hub:
        env["UCX_MATTER_HUB"] = hub[0]
        print(f"  {hub[0]} {hub[1]}")
    else:
        print("  none")

    stm32 = [n for n, _, role in serial_ports if role == "STM32 console"]
    if stm32:
        env["UCX_STM32_PORT"] = stm32[0]   # file.recv / file.send over the board's console (test_stm32_files.py)

    if env:
        print("Test variables:")
        for k, v in env.items():
            print(f'  $env:{k} = "{v}"' if IS_WINDOWS else f"  export {k}={v}")
    print("Wi-Fi for the tests:")
    for line in wifi_summary():
        print(f"  {line}")
    return env


def port_env(ports):
    """UCX_PORT_A, UCX_PORT_B, ... in the given order."""
    return {f"UCX_PORT_{chr(ord('A') + i)}": port for i, port in enumerate(ports[:26])}


def wifi_summary():
    """Lines saying which Wi-Fi the hardware tests will join."""
    profiles = ROOT / "storage" / "ucxapp.wifi"
    last = ROOT / "storage" / "ucxapp.wifilast"
    if os.environ.get("UCX_WIFI_SSID"):
        password = "set" if os.environ.get("UCX_WIFI_PASS") else "not set"
        return [f"UCX_WIFI_SSID={os.environ['UCX_WIFI_SSID']} (UCX_WIFI_PASS {password})"]
    if profiles.is_file() and profiles.read_text(encoding="utf-8", errors="replace").strip():
        text = profiles.read_text(encoding="utf-8", errors="replace")
        names = [line.split("\t")[0] for line in text.splitlines() if "\t" in line]
        used = last.read_text(encoding="utf-8", errors="replace").strip() if last.is_file() else ""
        return [f"UCX_WIFI_SSID not set: using saved profiles {', '.join(names)} (wifi.profile.auto"
                f"{', last used ' + used if used else ''})"]
    return ["none: set UCX_WIFI_SSID and UCX_WIFI_PASS, or run wifi.connect <ssid> <password> once to save a profile"]


def pytest_python():
    """The repo's own .venv (made and filled from tests/requirements.txt when needed), so the tests never depend on
    what a system or MSYS2 Python happens to have; a venv that no longer runs (moved repo) is made again."""
    venv = ROOT / ".venv"
    if not IS_WINDOWS and str(ROOT).startswith("/mnt/"):
        # WSL on a Windows checkout: .venv is the Windows one, never clear it from here.
        venv = Path.home() / ".ucxapp-venv"
    py = venv / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")
    if py.exists() and subprocess.call([py, "-c", ""], stderr=subprocess.DEVNULL) != 0:
        shutil.rmtree(venv, ignore_errors=True)
    if not py.exists():
        print(f"creating {venv} for the tests")
        check([sys.executable, "-m", "venv", "--clear", venv], "venv (on Linux: sudo apt install python3-venv)")
    if subprocess.call([py, "-c", "import pytest, yaml, xdist, cryptography"], stderr=subprocess.DEVNULL) != 0:
        print("installing tests/requirements.txt into .venv")
        check([py, "-m", "pip", "install", "-q", "-r", ROOT / "tests" / "requirements.txt"], "pytest install")
    return str(py)


def run_tests(pytest_args, found, forced=None):
    """found fills in what the environment leaves unset; forced (--ports) always wins."""
    py = pytest_python()
    env = dict(os.environ)
    for k, v in found.items():
        env.setdefault(k, v)
    env.update(forced or {})
    return subprocess.call([py, "-m", "pytest", *(pytest_args or ["tests"])], cwd=ROOT, env=env)


def coverage(pytest_args):
    """Instrumented Linux build, the offline tests on it, then line coverage per app/src file."""
    require("cmake", "Install CMake 3.15+.")
    require("gcov", "Install gcc (gcov comes with it).")
    bd = build_dir().parent / ("ucxapp-coverage" if str(ROOT).startswith("/mnt/") else "coverage")
    check(["cmake", "-S", "app", "-B", bd, "-DCMAKE_BUILD_TYPE=Debug", "-DUCXAPP_COVERAGE=ON"], "CMake configure")
    check(["cmake", "--build", bd, "--target", "ucxapp", "--parallel", str(os.cpu_count() or 4)], "coverage build")
    for old in bd.rglob("*.gcda"):
        old.unlink()
    if not (bd / "ucxapp").is_file():
        fail(f"instrumented exe not found: {bd / 'ucxapp'}")
    absent = {k: "" for k in ("UCX_PORT_A", "UCX_PORT_B", "UCX_GNSS_PORT", "UCX_IMU_PORT", "UCX_CELL_PORT",
                              "UCX_PPK_PORT", "UCX_STM32_PORT", "UCX_MATTER_HUB")}
    # Only tests that run the app add C coverage; the repo checks crawl /mnt (slow 9P in WSL).
    partial = bool(pytest_args)
    pytest_args = pytest_args or ["tests", "-m", "app", "-p", "no:cacheprovider", "-v"]
    py = pytest_python()
    # Workers for ~60% of the cores: every test also runs the app and the virtual devices, more workers only contend.
    if "-n" not in pytest_args and subprocess.call([py, "-c", "import xdist"], stderr=subprocess.DEVNULL) == 0:
        pytest_args = [*pytest_args, "-n", str(max(2, (os.cpu_count() or 4) * 3 // 5))]
    env = {**absent, "UCX_APP_EXE": str(bd / "ucxapp"), "PYTHONUNBUFFERED": "1"}
    rc = run_tests(pytest_args, env)

    src = (ROOT / "app" / "src").resolve()
    files = {}
    for gcda in bd.rglob("*.gcda"):
        out = subprocess.run(["gcov", "-n", "-o", str(gcda.parent), str(gcda)], cwd=bd, capture_output=True,
                             text=True, errors="replace").stdout
        for name, pct, total in re.findall(r"File '([^']+)'\nLines executed:([\d.]+)% of (\d+)", out):
            path = Path(name) if Path(name).is_absolute() else (bd / name)
            if path.resolve().parent == src:
                files[path.name] = (round(float(pct) * int(total) / 100), int(total))
    if not files:
        fail("no coverage data; did the app tests run? (they need the app built and not skipped)")
    rows = [f"{n:<32} {hit:>6}/{total:<6} {100 * hit / total:6.1f}%"
            for n, (hit, total) in sorted(files.items(), key=lambda kv: kv[1][0] / kv[1][1])]
    hit = sum(h for h, _ in files.values())
    total = sum(t for _, t in files.values())
    rows.append(f"{'TOTAL':<32} {hit:>6}/{total:<6} {100 * hit / total:6.1f}%")
    report = ROOT / "build" / ("coverage_partial.txt" if partial else "coverage.txt")
    report.parent.mkdir(exist_ok=True)
    report.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print("\n".join(rows))
    print("Report:", report)
    # The same gcovr check as the c-coverage CI job (its parser rejects gcov's negative hit counts, GCC bug 68080).
    if shutil.which("gcovr"):
        gc = subprocess.call(["gcovr", "-r", str(ROOT), "--filter", "app/src/", "--object-directory", str(bd),
                              "--gcov-ignore-parse-errors", "negative_hits.warn_once_per_file",
                              "--txt", "--fail-under-line", "85"], cwd=ROOT)
        rc = rc or gc
    else:
        print("gcovr not found: the CI coverage gate (c-coverage job) was not checked here; pip install gcovr")
    return rc


# ---- STM32 ----

def stm32_tools():
    if IS_WINDOWS:
        extra = [Path(r"C:\Program Files\CMake\bin"),
                 Path(r"C:\Program Files\Arm\GNU Toolchain mingw-w64-x86_64-arm-none-eabi\bin"),
                 ROOT.parent / "u-connectMatter" / "tools"]
        os.environ["PATH"] = os.pathsep.join([*(str(d) for d in extra if d.is_dir()), os.environ["PATH"]])
    for _, _, family, hal_dir, portdir in BOARDS.values():
        var = f"STM32CUBE{family}_PATH"
        if os.environ.get(var):
            continue
        candidates = [ROOT / "u-connectClient" / "ports" / "extra" / portdir / hal_dir,
                      ROOT.parent / "u-connectMatter" / "u-connectClient" / "ports" / "extra" / portdir / hal_dir,
                      ROOT.parent / hal_dir]
        hal = next((c for c in candidates if (c / "Drivers").is_dir()), None)
        if hal is not None:
            os.environ[var] = str(hal)


def programmer():
    win = Path(r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe")
    found = shutil.which("STM32_Programmer_CLI") or (str(win) if win.exists() else None)
    if found is None:
        fail("STM32CubeProgrammer not found (STM32_Programmer_CLI)")
    return found


def find_stlink(prog, board_name):
    """ST-Link serial number of the probe whose board name matches; the list has an SN line before each name."""
    out = subprocess.run([prog, "-l", "st"], capture_output=True, text=True, errors="replace").stdout
    last = None
    serials = []
    for line in out.splitlines():
        key, _, value = line.partition(":")
        value = value.replace(" ", "")
        if "ST-LINK SN" in key:
            last = value
            serials.append(value)
        elif "Board Name" in key and value == board_name:
            return last
    # Older ST-Link/V2 probes (e.g. on the STM32F4DISCOVERY) report no board name.
    return serials[0] if len(serials) == 1 else None


def stm32_build(board, family, hal_dir, portdir, bd):
    for tool in ("cmake", "ninja", "arm-none-eabi-gcc"):
        require(tool, "See .github/skills/ucx-stm32/SKILL.md for the STM32 toolchain.")
    hal = os.environ.get(f"STM32CUBE{family}_PATH")
    if hal is None:
        fail(f"{hal_dir} not found. Set STM32CUBE{family}_PATH or run: "
             f"git -C u-connectClient submodule update --init ports/extra/{portdir}/{hal_dir}")
    src = ROOT / "app" / "stm32_freertos"
    if cache_moved(bd / "CMakeCache.txt", src):
        print(f"{bd.name} was configured for another source folder or by another CMake; reconfiguring")
        for name in ("CMakeCache.txt", "build.ninja"):
            (bd / name).unlink(missing_ok=True)
        shutil.rmtree(bd / "CMakeFiles", ignore_errors=True)
    if not (bd / "build.ninja").exists():
        toolchain = ROOT / "u-connectClient" / "cmake" / "arm-none-eabi-gcc.cmake"
        check(["cmake", "-G", "Ninja", "-S", src, "-B", bd,
               f"-DCMAKE_TOOLCHAIN_FILE={toolchain.as_posix()}", f"-DSTM32_BOARD={board}",
               f"-DSTM32_HAL_PATH={Path(hal).as_posix()}", "-DCMAKE_BUILD_TYPE=Release"], "CMake configure")
    check(["cmake", "--build", bd], "STM32 build")


def stm32_usage(board):
    """(flash used, flash size, RAM used, RAM size) in bytes from the .map regions and the ELF sections."""
    elf = ROOT / "build" / "bin" / f"ucxapp_{board}.elf"
    mapfile = elf.with_suffix(".map")
    if not elf.exists() or not mapfile.exists() or shutil.which("arm-none-eabi-size") is None:
        return None
    regions = []
    in_cfg = False
    for line in mapfile.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Memory Configuration"):
            in_cfg = True
        elif in_cfg and line.startswith("Linker script and memory map"):
            break
        elif in_cfg:
            m = re.match(r"(\S+)\s+0x([0-9a-fA-F]+)\s+0x([0-9a-fA-F]+)", line)
            if m and m.group(1) != "*default*":
                regions.append((int(m.group(2), 16), int(m.group(3), 16)))
    out = subprocess.run(["arm-none-eabi-size", "-A", "-d", str(elf)], capture_output=True, text=True).stdout
    sections = {}
    for line in out.splitlines():
        m = re.match(r"(\.\S+)\s+(\d+)\s+(\d+)", line)
        if m and int(m.group(2)):
            sections[m.group(1)] = (int(m.group(2)), int(m.group(3)))

    def region(addr):
        return next((r for r in regions if r[0] <= addr < r[0] + r[1]), None)

    flash_r = region(sections.get(".isr_vector", (0, 0x08000000))[1]) or region(0x08000000)
    ram_r = region(sections[".bss"][1]) if ".bss" in sections else None
    if flash_r is None or ram_r is None:
        return None
    flash = sum(s for s, a in sections.values() if region(a) == flash_r) + sections.get(".data", (0, 0))[0]
    ram = sum(s for s, a in sections.values() if region(a) == ram_r)
    return flash, flash_r[1], ram, ram_r[1]


def usage_row(key, usage):
    board, name = BOARDS[key][:2]
    flash, flash_size, ram, ram_size = usage
    return (f"| `{key}` | {name} | {flash // 1024} KB | {flash_size // 1024} KB | {100 * flash / flash_size:.0f}% "
            f"| {ram // 1024} KB | {ram_size // 1024} KB | {100 * ram / ram_size:.0f}% |")


def record_usage(results, quiet=False):
    """Print the usage and keep the per-board table in docs/STM32_MEMORY.md up to date."""
    rows = {}
    if MEMORY_DOC.exists():
        for line in MEMORY_DOC.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\| `(\w+)` \|", line)
            if m and m.group(1) in BOARDS:
                rows[m.group(1)] = line
    for key, usage in results.items():
        row = usage_row(key, usage)
        if not quiet:
            print("Memory:", row)
        rows[key] = row
    table = "\n".join(rows[k] for k in BOARDS if k in rows)
    MEMORY_DOC.parent.mkdir(exist_ok=True)
    MEMORY_DOC.write_text(
        "# STM32 flash and RAM usage\n\n"
        "Updated by `ucxapp --stm32-freertos --build` (Release builds). RAM includes the static FreeRTOS heap\n"
        "(`configTOTAL_HEAP_SIZE`, set per board in `app/stm32_freertos/CMakeLists.txt`), so free RAM is the "
        "headroom left\n"
        "after that heap. Flash is code, read-only data and the initial values of `.data`.\n\n"
        "| Board | Name | Flash used | Flash size | Flash % | RAM used | RAM size | RAM % |\n"
        "|---|---|---|---|---|---|---|---|\n" + table + "\n", encoding="utf-8")
    update_readme_memory({k: rows[k] for k in BOARDS if k in rows})


README = ROOT / "README.md"
README_MEMORY = re.compile(r"(<!-- memory -->\n)(.*?)(<!-- /memory -->)", re.S)
HOST_TARGETS = (("win", "Windows x64", "ucxapp.exe"), ("linux", "Linux x64", "ucxapp"))


def update_readme_memory(new_rows):
    """Replace rows in the README memory table between <!-- memory --> and <!-- /memory -->."""
    text = README.read_text(encoding="utf-8")
    m = README_MEMORY.search(text)
    if m is None:
        return
    rows = {}
    for line in m.group(2).splitlines():
        k = re.match(r"\| `(\w+)` \|", line)
        if k:
            rows[k.group(1)] = line
    rows.update(new_rows)
    order = [h[0] for h in HOST_TARGETS] + list(BOARDS)
    table = ("| Target | Name | Flash used | Flash size | Flash % | RAM used | RAM size | RAM % |\n"
             "|---|---|---|---|---|---|---|---|\n" + "\n".join(rows[k] for k in order if k in rows) + "\n")
    README.write_text(text[:m.start(2)] + table + text[m.end(2):], encoding="utf-8")


def host_usage(keys):
    """{key: (exe bytes, peak RAM bytes after start)} from app.memory (offline) for the Windows and Linux builds."""
    usage = {}
    for key, _, file in HOST_TARGETS:
        exe = BIN / file
        if key not in keys or not exe.is_file() or (key == "win" and not IS_WINDOWS) or (
                key == "linux" and IS_WINDOWS and not shutil.which("wsl")):
            continue
        cmd = ["wsl", "./app/bin/ucxapp"] if key == "linux" and IS_WINDOWS else [str(exe)]
        try:
            out = subprocess.run([*cmd, "--offline", "--exec", "app.memory"], cwd=ROOT, capture_output=True,
                                 text=True, errors="replace", timeout=60, stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"App RAM peak\s+size:\s*\S+\s+used:\s*(\d+)([MG]?)", out)
        if m is None:
            continue
        usage[key] = (exe.stat().st_size, int(m.group(1)) * {"": 1, "M": 1 << 20, "G": 1 << 30}[m.group(2)])
    return usage


def host_row(key, usage):
    name = next(h[1] for h in HOST_TARGETS if h[0] == key)
    return f"| `{key}` | {name} | {usage[0] / (1 << 20):.1f} MB | - | - | {usage[1] / (1 << 20):.1f} MB | - | - |"


def stm32_log(port, name=None):
    if not port and name:
        port = stm32_console_port(None, name)
    if IS_WINDOWS:
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
               str(ROOT / "app" / "stm32_freertos" / "stm32tool.ps1"), "-Action", "log",
               *(["-Port", port] if port else [])]
        return subprocess.call(cmd, cwd=ROOT)
    port = port or next(iter(sorted(glob.glob("/dev/serial/by-id/*STLINK*") + glob.glob("/dev/serial/by-id/*STM*"))),
                        None)
    if port is None:
        fail("no ST-Link VCP found, pass it: --log /dev/ttyACM0")
    return subprocess.call([sys.executable, "-m", "serial.tools.miniterm", port, "115200"])


# ---- YMODEM over the STM32 console (file.recv / file.send on the board) ----

YM_SOH, YM_STX, YM_EOT, YM_ACK, YM_NAK, YM_CAN, YM_C = 0x01, 0x02, 0x04, 0x06, 0x15, 0x18, ord("C")


def ymodem_packet(seq, data, size=1024):
    data = bytes(data).ljust(size, b"\x1a")
    seq &= 0xFF
    return (bytes([YM_STX if size == 1024 else YM_SOH, seq, 0xFF - seq]) + data
            + binascii.crc_hqx(data, 0).to_bytes(2, "big"))


def ymodem_header(name, size):
    body = f"{name}\0{size}".encode() if name else b""
    return ymodem_packet(0, body.ljust(128, b"\0"), 128)


def _ym_wait(ser, wanted, seconds):
    """wanted or NAK; other bytes are skipped; None on timeout."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        b = ser.read(1)
        if b and b[0] in (wanted, YM_NAK):
            return b[0]
        if b and b[0] in (YM_CAN, 0x03):
            raise RuntimeError("cancelled by the board")
    return None


def _ym_send_packet(ser, pkt):
    for _ in range(10):
        ser.write(pkt)
        if _ym_wait(ser, YM_ACK, 10) == YM_ACK:
            return
    ser.write(bytes([YM_CAN] * 5))
    raise RuntimeError("no ACK from the board")


def ymodem_send(ser, name, data, progress=None):
    if _ym_wait(ser, YM_C, 60) != YM_C:
        raise RuntimeError("the board did not start the transfer")
    _ym_send_packet(ser, ymodem_header(name, len(data)))
    if _ym_wait(ser, YM_C, 10) != YM_C:
        raise RuntimeError("the board did not ask for data")
    for seq, off in enumerate(range(0, len(data), 1024), start=1):
        chunk = data[off:off + 1024]
        _ym_send_packet(ser, ymodem_packet(seq, chunk, 128 if len(chunk) <= 128 else 1024))
        if progress:
            progress(off + len(chunk), len(data))
    _ym_send_packet(ser, bytes([YM_EOT]))
    if _ym_wait(ser, YM_C, 10) == YM_C:
        _ym_send_packet(ser, ymodem_header("", 0))


def _ym_read_packet(ser):
    """(seq, data), 'eot', 'bad' or None on timeout."""
    end = time.monotonic() + 1
    while True:
        b = ser.read(1)
        if not b:
            if time.monotonic() >= end:
                return None
            continue
        if b[0] == YM_EOT:
            return "eot"
        if b[0] == YM_CAN:
            raise RuntimeError("cancelled by the board")
        if b[0] in (YM_SOH, YM_STX):
            break
    n = 128 if b[0] == YM_SOH else 1024
    rest = ser.read(n + 4)
    if len(rest) < n + 4 or rest[0] != 0xFF - rest[1]:
        return "bad"
    if rest[2 + n:] != binascii.crc_hqx(rest[2:2 + n], 0).to_bytes(2, "big"):
        return "bad"
    return rest[0], rest[2:2 + n]


def ymodem_recv(ser, progress=None):
    """(name, data) of one file."""
    name, size, out, seq = None, -1, bytearray(), 0
    expect_header, after_eot, errors = True, False, 0
    ser.write(bytes([YM_C]))
    while True:
        p = _ym_read_packet(ser)
        if p is None or p == "bad":
            errors += 1
            if errors >= (60 if name is None else 10):
                ser.write(bytes([YM_CAN] * 5))
                raise RuntimeError("timeout" if p is None else "too many bad blocks")
            ser.write(bytes([YM_C if expect_header and p is None else YM_NAK]))
            continue
        if p == "eot":
            ser.write(bytes([YM_ACK]))
            if not expect_header:
                ser.write(bytes([YM_C]))
                expect_header, after_eot = True, True
            continue
        pseq, data = p
        if expect_header:
            if pseq != 0:
                ser.write(bytes([YM_NAK]))
                continue
            ser.write(bytes([YM_ACK]))
            fields = data.split(b"\0")
            if after_eot:
                return name, bytes(out)
            if not fields[0]:
                raise RuntimeError("the board sent no file")
            name = fields[0].decode(errors="replace")
            digits = fields[1].split(b" ")[0] if len(fields) > 1 else b""
            size = int(digits) if digits.isdigit() else -1
            ser.write(bytes([YM_C]))
            expect_header, seq, errors = False, 1, 0
            continue
        if pseq == (seq - 1) & 0xFF:
            ser.write(bytes([YM_ACK]))
            continue
        if pseq != seq:
            ser.write(bytes([YM_CAN] * 5))
            raise RuntimeError(f"block {pseq} out of order (expected {seq})")
        out += data
        if size >= 0:
            del out[size:]
        seq, errors = (seq + 1) & 0xFF, 0
        ser.write(bytes([YM_ACK]))
        if progress:
            progress(len(out), size)


def _ym_progress(done, total):
    print(f"\r  {done} / {total if total >= 0 else '?'} bytes", end="", flush=True)


def stm32_console_port(port, name=None):
    """The given port, else the VCP of the ST-Link on board `name` (matched by serial number), else the first one."""
    if port:
        return port
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        fail("finding the ST-Link console needs pyserial: python -m pip install pyserial")
    found = [p for p in lp.comports() if classify(p.vid, p.pid, p.description or "") == "STM32 console"]
    if not found:
        fail("no ST-Link console found, pass it: --port COM5")
    sn = find_stlink(programmer(), name) if name and len(found) > 1 else None
    match = [p.device for p in found if sn and (p.serial_number or "").upper() == sn.upper()]
    if sn and not match:
        fail(f"no ST-Link console found for {name}, pass it: --log COM5")
    return match[0] if match else found[0].device


def stm32_transfer(args):
    import serial

    name = BOARDS[args.board][1] if args.board in BOARDS else None
    port = stm32_console_port(args.ports[0] if args.ports else None, name)
    path = Path(args.put or args.get)
    if args.put and not path.is_file():
        fail(f"{path} not found")
    command = f"file.recv {path.name}" if args.put else f"file.send {path.name}"
    with serial.Serial(port, 115200, timeout=1) as ser:
        ser.write(b"\r")
        time.sleep(0.3)
        ser.reset_input_buffer()
        ser.write(command.encode() + b"\r")
        text = b""
        end = time.monotonic() + 10
        while b"ymodem: ready" not in text or not text.endswith(b"\n"):
            text += ser.read(1)
            if b"ERROR" in text and text.endswith(b"\n") or time.monotonic() > end:
                fail(f"{port}: {command} did not start: {text.decode(errors='replace').strip()}")
        try:
            if args.put:
                data = path.read_bytes()
                ymodem_send(ser, path.name, data, _ym_progress)
            else:
                _, data = ymodem_recv(ser, _ym_progress)
                path.write_bytes(data)
        except RuntimeError as e:
            print()
            fail(f"{command}: {e}")
        print()
        reply = b""
        end = time.monotonic() + 5
        while not re.search(rb"(file\.(recv|send): .*|ERROR.*)\r?\n", reply) and time.monotonic() < end:
            reply += ser.read(1)
    reply = reply.decode(errors="replace").strip()
    print(reply.splitlines()[-1] if reply else "(no reply from the board)")
    print(f"{path}: {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}")
    return 0 if "ERROR" not in reply else 1


def stm32_send(args, quiet=2.0, limit=60.0):
    """Each --send command on the board's console; its reply until `quiet` seconds without output."""
    import serial

    name = BOARDS[args.board][1] if args.board in BOARDS else None
    port = stm32_console_port(args.ports[0] if args.ports else None, name)
    failed = False
    with serial.Serial(port, 115200, timeout=0.1) as ser:
        ser.write(b"\r")
        time.sleep(0.5)
        ser.reset_input_buffer()
        for command in args.send:
            ser.write(command.encode() + b"\r")
            text, last, start = b"", time.monotonic(), time.monotonic()
            while time.monotonic() - last < quiet and time.monotonic() - start < limit:
                chunk = ser.read(256)
                if chunk:
                    text, last = text + chunk, time.monotonic()
            reply = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text.decode(errors="replace")).replace("\r", "")
            print(f"{port}> {command}\n{reply.strip()}")
            failed |= "ERROR" in reply
    return 1 if failed else 0


ALL_PROBLEM = re.compile(r"warning( C\d+)?:|error( C\d+| MSB\d+)?:|undefined reference|overflowed|FAILED:"
                         r"|CMake Error|^ERROR:")


def all_problem_line(line):
    """Compiler/linker line without directories and code offsets, so repeats collapse into one."""
    line = re.sub(r"^.*?ld(\.exe)?: ", "", line.strip())
    line = re.sub(r"(?:[A-Za-z]:)?[^\s:]*[/\\]", "", line)
    return re.sub(r":\d+:\(\.text[^)]*\)", "", line)


def all_progress(path):
    """(done, total, problem lines) from a child build log."""
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    steps = re.findall(r"^\[(\d+)/(\d+)\]", text, re.M)
    done, total = (int(steps[-1][0]), int(steps[-1][1])) if steps else (0, 0)
    problems = list(dict.fromkeys(all_problem_line(ln) for ln in text.splitlines() if ALL_PROBLEM.search(ln)))
    return done, total, problems


def stm32_all(args):
    if args.erase or args.recover or args.log is not None or args.send:
        fail("--board all supports only --clean, --build, --rebuild and --flash")
    flags = [f for f, on in (("--clean", args.clean), ("--build", args.build), ("--rebuild", args.rebuild),
                             ("--flash", args.flash)) if on]
    if not flags:
        fail("--board all needs --build, --clean, --rebuild or --flash")
    return build_many(args, {b: ["--stm32", "--board", b, *flags] for b in ACTIVE_BOARDS})


def wsl_works():
    """WSL is installed and a distribution starts: an installed WSL can still fail to start (a policy, a broken
    virtual machine service), and every Linux step would then fail the same way."""
    if not shutil.which("wsl"):
        return False
    try:
        return subprocess.run(["wsl", "-e", "true"], capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def everything(args):
    flags = [f for f, on in (("--clean", args.clean), ("--build", args.build), ("--rebuild", args.rebuild)) if on]
    if not flags:
        fail("--everything needs --build, --clean or --rebuild")
    host_flags = [*flags, *(["--no-matter"] if args.no_matter else [])]   # the builds with a Matter node
    jobs = {"win": host_flags} if IS_WINDOWS else {}
    jobs["linux"] = ["--linux", *host_flags]
    if IS_WINDOWS and not args.linux_host and not wsl_works():
        del jobs["linux"]
        print("WSL not found or it does not start (wsl -e true) and no --linux-host, skipping the Linux build")
    stm32_tools()
    jobs.update({b: ["--stm32", "--board", b, *flags] for b in ACTIVE_BOARDS})
    if zephyr_available():
        jobs.update({f"z-{b}": ["--stm32-zephyr", "--board", b, *flags] for b in ZEPHYR_BOARDS})
    else:
        print("Zephyr workspace or west not found, skipping the Zephyr builds")
    if emsdk_env(required=False):
        jobs["wasm"] = ["--wasm", *host_flags]
    else:
        print("Emscripten (emsdk) not found, skipping the optional WebAssembly build")
    if (args.build or args.rebuild) and not args.no_matter and (matter_gcc() or "wasm" in jobs):
        # the host, Linux and browser jobs each build a Matter node from one SDK checkout: fetch and patch it once,
        # before they run side by side
        matter_fetch()
        matter_patch()
        matter_python()
    rc = build_many(args, jobs)
    if args.clean and not (args.build or args.rebuild):
        return rc
    print("\nOffline tests (pytest, no hardware):")
    out = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "--ignore=tests/hardware"],
                         cwd=ROOT, capture_output=True, text=True, errors="replace")
    (ROOT / "build" / "all_tests.log").write_text(out.stdout + out.stderr, encoding="utf-8")
    lines = [ln for ln in out.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))]
    print("\n".join(["  " + ln for ln in lines[:20]] + ["  " + (out.stdout.strip().splitlines() or ["no output"])[-1]]))
    return rc or out.returncode


def build_many(args, jobs):
    """Runs ucxapp.py once per job in parallel, logs to build/all_<name>.log, prints one table."""
    (ROOT / "build").mkdir(exist_ok=True)
    procs = {}
    start = time.monotonic()
    for b, job in jobs.items():
        log = open(ROOT / "build" / f"all_{b}.log", "w", encoding="utf-8")
        procs[b] = (subprocess.Popen([sys.executable, __file__, *job], cwd=ROOT,
                                     stdout=log, stderr=subprocess.STDOUT,
                                     env={**os.environ, "UCXAPP_ALL_CHILD": "1"}), log)
    tty = sys.stdout.isatty()
    ended = {}
    while len(ended) < len(procs):
        cells = []
        for b, (proc, log) in procs.items():
            if b not in ended and proc.poll() is not None:
                log.close()
                ended[b] = (proc.returncode, time.monotonic() - start)
                if not tty:
                    print(f"[{b}] {'done' if proc.returncode == 0 else 'FAILED'} after {ended[b][1]:.0f} s",
                          flush=True)
            done, total, _ = all_progress(ROOT / "build" / f"all_{b}.log")
            state = ("ok" if ended[b][0] == 0 else "FAIL") if b in ended else (f"{done}/{total}" if total else "...")
            cells.append(f"{b} {state}")
        if tty:
            print(f"\r{time.monotonic() - start:4.0f} s  " + "  ".join(cells) + "\033[K", end="", flush=True)
        if len(ended) < len(procs):
            time.sleep(1)
    if tty:
        print()

    usage = {}
    if args.build or args.rebuild:
        usage = {b: u for b in jobs if b in BOARDS and (u := stm32_usage(BOARDS[b][0])) is not None}
        host = host_usage(jobs)
    else:
        host = {}
    print(f"\n{'target':6} {'result':7} {'time':>6} {'warn':>5} {'flash':>12} {'ram':>12}")
    failed = False
    report = []
    for b in jobs:
        rc, secs = ended[b]
        _, _, problems = all_progress(ROOT / "build" / f"all_{b}.log")
        warns = sum("warning:" in p for p in problems)
        u = usage.get(b)
        flash = f"{u[0] // 1024}K {100 * u[0] / u[1]:3.0f}%" if u else "-"
        ram = f"{u[2] // 1024}K {100 * u[2] / u[3]:3.0f}%" if u else "-"
        if b in host:
            flash, ram = (f"{v / (1 << 20):.1f}M     " for v in host[b])
        print(f"{b:6} {'ok' if rc == 0 else 'FAILED':7} {secs:5.0f}s {warns:5} {flash:>12} {ram:>12}")
        failed |= rc != 0
        if problems:
            report.append((b, problems))
    for b, problems in report:
        print(f"\n--- {b} (build/all_{b}.log)")
        for p in problems[:20]:
            print("  " + p)
        if len(problems) > 20:
            print(f"  ... {len(problems) - 20} more")
    if usage:
        record_usage(usage, quiet=True)
    if host:
        update_readme_memory({k: host_row(k, u) for k, u in host.items()})
    print(f"\n{'FAILED' if failed else 'All targets OK'}"
          f"{'' if failed or report else ', zero warnings'} in {time.monotonic() - start:.0f} s")
    return 1 if failed else 0


def stm32(args, extra):
    if extra:
        fail(f"unknown STM32 argument(s): {' '.join(extra)}")
    if not (args.clean or args.build or args.rebuild or args.erase or args.recover or args.flash
            or args.log is not None or args.put or args.get or args.send):
        fail("--stm32-freertos needs --build, --rebuild, --clean, --erase, --recover, --flash, --log, --put, --get "
             "or --send")
    if args.put and args.get:
        fail("use --put or --get, not both")
    if (args.put or args.get or args.send) and not (args.clean or args.build or args.rebuild or args.erase
                                                    or args.recover or args.flash or args.log is not None):
        rc = stm32_transfer(args) if args.put or args.get else 0
        return rc or (stm32_send(args) if args.send else 0)
    stm32_tools()
    if args.board == "all":
        return stm32_all(args)
    board, name, family, hal_dir, portdir = BOARDS[args.board]
    bd = ROOT / "build" / f"stm32_{args.board}"
    image = ROOT / "build" / "bin" / f"ucxapp_{board}.bin"
    if args.clean or args.rebuild:
        shutil.rmtree(bd, ignore_errors=True)
        for f in image.parent.glob(f"ucxapp_{board}.*"):
            f.unlink()
        print("Cleaned", bd.relative_to(ROOT))
    if args.build or args.rebuild:
        stm32_build(board, family, hal_dir, portdir, bd)
        print("Built", image.relative_to(ROOT))
        usage = stm32_usage(board)
        if usage is not None and not os.environ.get("UCXAPP_ALL_CHILD"):
            record_usage({args.board: usage})
        elif usage is not None:
            print("Memory:", usage_row(args.board, usage))
    if args.erase or args.recover:
        check([programmer(), "-c", "port=SWD", "mode=UR", "reset=HWrst", "-e", "all"], "erase")
    if args.flash:
        stm32_flash(name, image)
    if args.put or args.get:
        if args.flash:
            time.sleep(3)   # let the board boot and mount its files
        rc = stm32_transfer(args)
        if rc or (args.log is None and not args.send):
            return rc
    if args.send:
        if args.flash and not (args.put or args.get):
            time.sleep(3)   # let the board boot
        rc = stm32_send(args)
        if rc or args.log is None:
            return rc
    if args.log is not None:
        return stm32_log(args.log, name)
    return 0


def stm32_flash(name, image):
    if not image.exists():
        fail(f"{image.relative_to(ROOT)} missing, add --build")
    prog = programmer()
    sn = find_stlink(prog, name)
    if sn is None:
        fail(f"no ST-Link found for {name}")
    print(f"Flashing {name} via ST-Link {sn}")
    check([prog, "-c", "port=SWD", f"sn={sn}", "mode=UR", "reset=HWrst", "-d", image, "0x08000000", "-v",
           "-rst"], "flash")


def zephyr_bases():
    upstream = [Path("C:/zephyrproject/zephyr"), Path.home() / "zephyrproject" / "zephyr"]
    return [str(p) for p in upstream if (p / "VERSION").is_file()] or sorted(glob.glob("C:/ncs/v*/zephyr"))[::-1]


def zephyr_available():
    return bool(shutil.which("west")) and bool(os.environ.get("ZEPHYR_BASE") or zephyr_bases())


def zephyr_env():
    """ZEPHYR_BASE and extra modules; prefers an upstream west workspace (C:/zephyrproject, ~/zephyrproject),
    then the newest NCS under C:/ncs with C:/ncs/extra/hal_stm32."""
    if not os.environ.get("ZEPHYR_BASE"):
        bases = zephyr_bases()
        if not bases:
            fail("ZEPHYR_BASE not set and no Zephyr tree found (C:/zephyrproject/zephyr, ~/zephyrproject/zephyr)")
        os.environ["ZEPHYR_BASE"] = bases[0]
    modules = os.environ.get("UCXAPP_ZEPHYR_MODULES")
    if modules is None:
        # Upstream workspaces get hal_stm32 from west.yml; NCS needs it as an extra module.
        hal = Path(os.environ["ZEPHYR_BASE"]).parent.parent / "extra" / "hal_stm32"
        modules = hal.as_posix() if (hal / "zephyr" / "module.yml").is_file() else ""
    require("west", "Install west (pip install west) and a Zephyr workspace (west init C:\\zephyrproject)")
    print("Zephyr:", os.environ["ZEPHYR_BASE"])
    if not yaml_has_libyaml():
        print("Note: PyYAML has no libyaml C loader, the Zephyr configure runs about 6x slower; "
              "fix: python -m pip install --upgrade pyyaml")
    return modules


def yaml_has_libyaml():
    try:
        import yaml
    except ImportError:
        return True
    return bool(getattr(yaml, "__with_libyaml__", False))


def zephyr_board(key):
    """Zephyr's name for a BOARDS key; only the F4 Discovery differs from the FreeRTOS name."""
    return {"f407": "stm32f4_disco"}.get(key, BOARDS[key][0])


def zephyr(args, extra):
    if extra:
        fail(f"unknown Zephyr argument(s): {' '.join(extra)}")
    if not (args.clean or args.build or args.rebuild or args.flash or args.log is not None):
        fail("--stm32-zephyr needs --build, --rebuild, --clean, --flash or --log")
    if args.board == "all":
        if args.log is not None:
            fail("--board all supports only --clean, --build, --rebuild and --flash")
        flags = [f for f, on in (("--clean", args.clean), ("--build", args.build), ("--rebuild", args.rebuild),
                                 ("--flash", args.flash)) if on]
        return build_many(args, {f"z-{b}": ["--stm32-zephyr", "--board", b, *flags] for b in ZEPHYR_BOARDS})
    boards = sorted(p.stem for p in (ROOT / "app" / "zephyr" / "boards").glob("*.overlay"))
    board, name = zephyr_board(args.board), BOARDS[args.board][1]
    if board not in boards:
        fail(f"--stm32-zephyr supports {', '.join(boards)} (app/zephyr/boards)")
    bd = Path("build") / f"zephyr_{args.board}"
    image = ROOT / bd / "zephyr" / "zephyr.bin"
    if args.clean or args.rebuild:
        shutil.rmtree(ROOT / bd, ignore_errors=True)
        print("Cleaned", bd)
    if (ROOT / bd).is_dir() and not (ROOT / bd / "build.ninja").exists():
        # An interrupted configure leaves a tree west reuses but ninja cannot load.
        shutil.rmtree(ROOT / bd, ignore_errors=True)
    if args.build or args.rebuild:
        require("cmake", "Install CMake from https://cmake.org/download/")
        modules = zephyr_env()
        # Relative paths: west fails when the source and the current directory are on different drives.
        check(["west", "build", "--no-sysbuild", "-p", "auto", "-b", board, "-d", bd.as_posix(), "app/zephyr",
               *(["--", f"-DEXTRA_ZEPHYR_MODULES={modules}"] if modules else [])], "Zephyr build")
        print("Built", image.relative_to(ROOT))
    if args.flash:
        stm32_flash(name, image)
    if args.log is not None:
        return stm32_log(args.log, name)
    return 0


# ---- Browser build (WebAssembly) ----

WASM_DIR = ROOT / "build" / "wasm"
WASM_PORT = 8098
EMSDK_DIRS = ("C:/emsdk", Path.home() / "emsdk")


def emsdk_env(required=True):
    """Puts emsdk's Emscripten on PATH unless emcmake is already there (emsdk_env was sourced); False if not found."""
    if shutil.which("emcmake"):
        return True
    for d in (os.environ.get("EMSDK"), *EMSDK_DIRS):
        if d and (Path(d) / "upstream" / "emscripten").is_dir():
            d = Path(d)
            nodes = sorted((d / "node").glob("*/bin")) + sorted((d / "node").glob("*"))
            os.environ["EMSDK"] = d.as_posix()
            os.environ.setdefault("EM_CONFIG", str(d / ".emscripten"))
            os.environ["PATH"] = os.pathsep.join([str(d / "upstream" / "emscripten"),
                                                   *(str(n) for n in nodes[-1:]), os.environ["PATH"]])
            return True
    if required:
        fail("Emscripten not found: install emsdk (git clone https://github.com/emscripten-core/emsdk C:/emsdk, "
             "emsdk install latest, emsdk activate latest) or set EMSDK")
    return False


def wasm_build(node=True):
    emsdk_env()
    require("cmake", "Install CMake from https://cmake.org/download/")
    require("ninja", "Install Ninja (winget install Ninja-build.Ninja)")
    # the Matter node is linked in (a browser loads no plug-in file); --no-matter leaves it out
    lib = MATTER_WASM_LIB.as_posix() if node else ""
    check([shutil.which("emcmake"), "cmake", "-S", "app", "-B", WASM_DIR, "-G", "Ninja",
           "-DCMAKE_BUILD_TYPE=Release", f"-DUCXAPP_MATTER_LIB={lib}", f"-DUCXAPP_EXTRA_DIR={extra_dir()}"], "emcmake")
    check(["cmake", "--build", WASM_DIR], "WebAssembly build")
    print("Built", shown(WASM_DIR / "site"), "with the Matter node" if node else "without the Matter node",
          *([f"and the extra command pack {extra_dir()}"] if extra_dir() else []))


def wasm_server(site, port):
    """The site with the headers threads need (COOP/COEP); localhost counts as secure for Web Serial."""
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def end_headers(self):
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
            self.send_header("Cache-Control", "no-cache")
            super().end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, directory=str(site)))
    server.daemon_threads = True
    return server


def kiosk_browser():
    """The browser command for a kiosk window: UCXAPP_BROWSER as given, else Edge, Chrome, Chromium or Firefox."""
    env = os.environ.get("UCXAPP_BROWSER")
    if env:
        return shlex.split(env, posix=not IS_WINDOWS), True
    if IS_WINDOWS:
        for exe in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
                path = Path(os.environ.get(var, "")) / exe
                if os.environ.get(var) and path.exists():
                    return [str(path)], True
        return None, False
    for name in ("chromium", "chromium-browser", "google-chrome", "microsoft-edge", "firefox"):
        path = shutil.which(name)
        if path:
            return [path], name != "firefox"
    return None, False


def kiosk_open(url):
    """Opens url full screen in its own browser profile, so kiosk mode applies while the browser is already open."""
    cmd, chromium = kiosk_browser()
    if cmd is None:
        print(f"no browser found (Edge, Chrome, Chromium or Firefox; or set UCXAPP_BROWSER): open {url} full screen")
        return False
    profile = Path(os.environ.get("TEMP" if IS_WINDOWS else "TMPDIR", "/tmp")) / "ucxapp-kiosk-wasm"
    args = ["--kiosk", url]
    if chromium:
        args += ["--no-first-run", "--no-default-browser-check", f"--user-data-dir={profile}"]
        if "msedge" in cmd[0].lower():
            args.append("--edge-kiosk-type=fullscreen")
    subprocess.Popen([*cmd, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"kiosk: {url} (Alt+F4 closes it)")
    return True


def wasm_serve(site, port, kiosk=False):
    server = wasm_server(site, port)
    print(f"u-connectXpressApp in the browser: http://127.0.0.1:{port}/  (Chrome or Edge; Ctrl+C stops)")
    if kiosk:
        kiosk_open(f"http://127.0.0.1:{port}/#kiosk=window")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def wasm_node_stale():
    return not MATTER_WASM_LIB.exists() or MATTER_WASM_LIB.stat().st_mtime < matter_sources()


def wasm(args, extra):
    if extra:
        fail(f"unknown --wasm argument(s): {' '.join(extra)}")
    site = WASM_DIR / "site"
    if args.clean or args.rebuild:
        shutil.rmtree(WASM_DIR, ignore_errors=True)
        print("Cleaned", WASM_DIR.relative_to(ROOT))
        if args.matter:
            shutil.rmtree(MATTER_WASM, ignore_errors=True)
            print("Cleaned", MATTER_WASM.relative_to(ROOT))
    # the Matter node is part of the site (--no-matter builds without it): brought up to date by every build, and
    # before a plain start when its sources changed
    if not args.no_matter and (args.build or args.rebuild or (not args.clean and wasm_node_stale())):
        matter_wasm_build()
    node = [] if args.no_matter or not MATTER_WASM_LIB.exists() else [MATTER_WASM_LIB]
    page = max(f.stat().st_mtime for f in [ROOT / "app" / "web" / "index.html", *(ROOT / "app" / "wasm").iterdir(),
                                           *(ROOT / "app" / "web" / "public").iterdir(), *node])
    built = site / "ucxapp.wasm"
    if args.build or args.rebuild or (not args.clean and (not built.exists()
                                                         or max(newest_source(), page) > built.stat().st_mtime
                                                         or extra_changed(WASM_DIR / "CMakeCache.txt"))):
        wasm_build(bool(node))
    if (args.build or args.clean or args.rebuild) and not args.run:
        return 0
    return wasm_serve(site, WASM_PORT, args.kiosk)


# ---- Matter plug-in (ucxmatter) ----

MATTER_DIR = ROOT / "matter"
MATTER_SDK = MATTER_DIR / "connectedhomeip"
MATTER_BUILD = ROOT / "build" / ("matter" if IS_WINDOWS else "matter-linux")
# The node for the browser ("ucxapp --wasm --matter"): a static library and the list of its C names
MATTER_WASM = ROOT / "build" / "matter-wasm"
MATTER_WASM_LIB = MATTER_WASM / "libucxmatter.a"
MATTER_WASM_SYMBOLS = MATTER_DIR / "compat" / "wasm" / "ucxm_symbols.h"
# names the SDK tests with #ifndef to let a platform replace them: a macro for one hides its declaration
MATTER_WASM_HOOKS = {"chipAbort", "chipDie"}
# The folders of the SDK the node is built from (gn files, sources, headers, the code generators), for Windows,
# Linux and the browser alike; the rest (examples, docs, other vendors' platforms) is never downloaded.
# third_party/jsoncpp: only its BUILD.gn, which gn reads; its sources are not built into the node.
MATTER_SDK_DIRS = ("build", "config", "examples/common", "scripts", "src", "zzz_generated",
                   *(f"third_party/{p}" for p in ("nlassert", "nlio", "nlfaultinjection", "uriparser", "pigweed",
                                                  "jsoncpp")))
# The SDK's own submodules the plug-in builds with; the rest is never fetched.
# Not its mbedTLS: the node uses the app's (third-party/mbedtls, matter/mbedtls/BUILD.gn).
MATTER_SDK_PARTS = ("nlassert", "nlio", "uriparser", "pigweed")
MATTER_MODEL = MATTER_DIR / "data_model" / "ucxmatter.zap"
MINGW_DIRS = (r"C:\msys64\ucrt64\bin", r"C:\msys64\mingw64\bin", r"C:\mingw64\bin", r"C:\mingw-w64\mingw64\bin")
# gn for Linux, built from source (matter_gn_from_source): the version of matter/tools/gn.exe
GN_COMMIT = "7498ca2e5e24b509ce679604ff46768f12098d48"
GN_POSITION = 2322
GN_SOURCE = ROOT / "build" / "gn"


def matter_plugin():
    return BIN / ("ucxmatter.dll" if IS_WINDOWS else "libucxmatter.so")


def matter_sources():
    """Newest change to what the plug-in is built from. Not the SDK: it is pinned, and patched from matter/patches."""
    files = [ROOT / "app" / "src" / "ucxapp_matter.h"]
    for sub in MATTER_DIR.iterdir():
        if sub.name not in ("connectedhomeip", "tools"):
            files += [sub] if sub.is_file() else [f for f in sub.rglob("*") if f.is_file()]
    return max(f.stat().st_mtime for f in files if f.is_file())


def matter_gcc():
    """Is the compiler of the plug-in installed? (MinGW-w64 on Windows: the Matter SDK does not build with MSVC)"""
    return shutil.which("g++") is not None or (IS_WINDOWS and any((Path(d) / "g++.exe").is_file()
                                                                  for d in MINGW_DIRS))


def matter_default(args, explicit):
    """Matter is part of the host build: the plug-in is built with the app unless --no-matter. The app does not
    need it, so a machine without GCC still builds and runs (an explicit build says what is missing), and a plain
    start whose plug-in build fails starts the app without it. The tests' own exe is never built for."""
    if args.no_matter or os.environ.get("UCX_APP_EXE"):
        return
    plugin = matter_plugin()
    if not explicit and plugin.exists() and plugin.stat().st_mtime >= matter_sources():
        return
    if not matter_gcc():
        if explicit:
            print("Matter plug-in not built: g++ not found" + (" (install MSYS2 from https://www.msys2.org/ and in "
                  "it: pacman -S mingw-w64-ucrt-x86_64-gcc)" if IS_WINDOWS else " (sudo apt install g++)")
                  + "; matter.* needs it, everything else works (--no-matter hides this)")
        return
    print("Building the Matter plug-in (--no-matter skips it) ...", flush=True)
    try:
        matter_build()
    except SystemExit:
        if explicit:
            raise
        print("The Matter plug-in did not build: starting without it (matter.* needs it; "
              "ucxapp --matter --build shows the error again)")


def matter_fetch():
    """The Matter SDK: .gitmodules says update = none, so only this fetches it. Only the pinned commit (no history)
    and only MATTER_SDK_DIRS of it, then MATTER_SDK_PARTS, each one commit deep: about 150 MB instead of 1.5 GB."""
    require("git", "Install Git from https://git-scm.com/downloads")
    if not (MATTER_SDK / ".git").exists():
        commit = git_out("ls-files", "-s", "matter/connectedhomeip").split()[1]
        url = git_out("config", "-f", ".gitmodules", "--get", "submodule.matter/connectedhomeip.url")
        print(f"Fetching the Matter SDK {commit[:10]} (one commit, only the folders the plug-in builds from) ...",
              flush=True)
        MATTER_SDK.mkdir(parents=True, exist_ok=True)
        sdk = ["git", "-C", MATTER_SDK]
        check([*sdk, "init", "-q"], "Matter SDK fetch")
        check([*sdk, "remote", "add", "origin", url], "Matter SDK fetch")
        check([*sdk, "sparse-checkout", "set", "--cone", *MATTER_SDK_DIRS], "Matter SDK fetch")
        check([*sdk, "fetch", "--depth", "1", "--filter=blob:none", "origin", commit], "Matter SDK fetch")
        check([*sdk, "checkout", "-q", "--detach", "FETCH_HEAD"], "Matter SDK fetch")
        # the release tag of the commit, which one commit deep does not bring: the plug-in's version (git describe)
        for line in git_out("-C", str(MATTER_SDK), "ls-remote", "--tags", "origin").splitlines():
            sha, _, ref = line.partition("\t")
            if sha == commit and ref.startswith("refs/tags/"):
                check([*sdk, "tag", ref.removeprefix("refs/tags/").removesuffix("^{}"), commit], "Matter SDK tag")
                break
    for part in MATTER_SDK_PARTS:
        if not (MATTER_SDK / "third_party" / part / "repo" / ".git").exists():
            check(["git", "submodule", "update", "--init", "--depth", "1", f"third_party/{part}/repo"],
                  f"Matter SDK {part} fetch", cwd=MATTER_SDK)


def matter_patch():
    """matter/patches mirrors the SDK tree: whole files of the pinned SDK version with the fixes GCC on Windows
    needs (from u-connectMatter). Copied over the SDK's files when they differ; every target builds through here."""
    root = MATTER_DIR / "patches"
    pinned = git_out("ls-files", "-s", "matter/connectedhomeip").split()
    head = git_out("-C", str(MATTER_SDK), "rev-parse", "HEAD")
    if len(pinned) > 1 and head != pinned[1]:
        # whole files of one SDK version over another would silently undo that version's changes
        fail(f"the Matter SDK checkout is {head[:10]}, matter/patches is made for {pinned[1][:10]}: run "
             "git submodule update --checkout matter/connectedhomeip, or redo the patches for the new SDK")
    changed = 0
    for src in sorted(f for f in root.rglob("*") if f.is_file()):
        dst = MATTER_SDK / src.relative_to(root)
        if not dst.is_file() or dst.read_bytes() != src.read_bytes():
            shutil.copyfile(src, dst)
            changed += 1
    if changed:
        print(f"Patched {changed} Matter SDK file(s) from matter/patches")


def matter_tool(name):
    """gn and ninja: matter/tools first, then the u-connectMatter checkout next to this one, then PATH; gn for
    Linux is built from its source when none is found (matter/tools has the Windows binaries only)."""
    exe = name + (".exe" if IS_WINDOWS else "")
    for d in (MATTER_DIR / "tools", ROOT.parent / "u-connectMatter" / "tools", GN_SOURCE / "out"):
        if (d / exe).is_file():
            return d / exe
    if shutil.which(name) is None:
        if name == "gn" and not IS_WINDOWS:
            return matter_gn_from_source()
        fail(f"{name} not found: put {exe} into matter/tools or on PATH")
    return Path(shutil.which(name))


def matter_gn_from_source():
    """gn built from its source at the commit of matter/tools/gn.exe, once, into build/gn: the same gn on every
    platform and no downloaded binary. Needs git, g++ and ninja."""
    require("git", "Install Git (sudo apt install git)")
    require("g++", "Install GCC (sudo apt install g++)")
    ninja = matter_tool("ninja")
    print(f"Building gn {GN_POSITION} ({GN_COMMIT[:12]}) from source into {GN_SOURCE.relative_to(ROOT)} (once) ...",
          flush=True)
    if not (GN_SOURCE / ".git").exists():
        GN_SOURCE.mkdir(parents=True, exist_ok=True)
        gn = ["git", "-C", GN_SOURCE]
        check([*gn, "init", "-q"], "gn fetch")
        check([*gn, "remote", "add", "origin", "https://gn.googlesource.com/gn"], "gn fetch")
        check([*gn, "fetch", "--depth", "1", "origin", GN_COMMIT], "gn fetch")
        check([*gn, "checkout", "-q", "--detach", "FETCH_HEAD"], "gn fetch")
    env = dict(os.environ, CXX=os.environ.get("CXX", "g++"), LD=os.environ.get("LD", "g++"),
               AR=os.environ.get("AR", "ar"))
    # gen.py reads the version from the history, which a one-commit clone does not have: the header is written here
    check([sys.executable, GN_SOURCE / "build" / "gen.py", "--no-last-commit-position"], "gn configure",
          cwd=GN_SOURCE, env=env)
    (GN_SOURCE / "out" / "last_commit_position.h").write_text(
        "#ifndef OUT_LAST_COMMIT_POSITION_H_\n#define OUT_LAST_COMMIT_POSITION_H_\n"
        f"#define LAST_COMMIT_POSITION_NUM {GN_POSITION}\n"
        f'#define LAST_COMMIT_POSITION "{GN_POSITION} ({GN_COMMIT[:12]})"\n'
        "#endif  // OUT_LAST_COMMIT_POSITION_H_\n")
    check([ninja, "-C", GN_SOURCE / "out", "gn"], "gn build", env=env)
    return GN_SOURCE / "out" / "gn"


def matter_env():
    """The environment for gn and ninja: GCC on PATH (the Matter SDK does not build with MSVC)."""
    env = dict(os.environ)
    if IS_WINDOWS:
        mingw = next((d for d in MINGW_DIRS if (Path(d) / "g++.exe").is_file()), None)
        if mingw is not None:
            env["PATH"] = mingw + os.pathsep + env["PATH"]
        elif shutil.which("g++") is None:
            fail("g++ not found: install MSYS2 (https://www.msys2.org/) and in it "
                 "pacman -S mingw-w64-ucrt-x86_64-gcc")
    else:
        require("g++", "Install GCC (sudo apt install g++)")
    return env


def matter_python():
    """The Python that runs the SDK's build scripts, with the modules they import (installed the first time).
    On Windows it is a virtual environment in build/: the SDK's build makes an environment of its own from this
    Python and fails when the two are on different drives."""
    python = sys.executable
    if IS_WINDOWS:
        venv = ROOT / "build" / "matter-python"
        python = str(venv / "Scripts" / "python.exe")
        if not Path(python).is_file():
            check([sys.executable, "-m", "venv", venv], "Python environment for the Matter SDK build")
    if subprocess.call([python, "-c", "import python_path, jinja2, lark, setuptools"], stderr=subprocess.DEVNULL) != 0:
        # setuptools: the SDK's own build environment is made with it, and a fresh environment has none
        check([python, "-m", "pip", "install", "setuptools", "-r",
               MATTER_SDK / "scripts" / "setup" / "requirements.build.txt"], "Matter SDK build modules")
    return python


def matter_zap():
    """The node's data model: ucxmatter.zap (edited with the ZAP tool) becomes ucxmatter.matter and the generated
    code under matter/data_model/ucxmatter. All of it is checked in, so a build needs no ZAP tool; it is laid out
    as the SDK's chip_code_pre_generated_directory expects it, with the SDK folder given as that directory."""
    matter_fetch()
    matter_patch()
    zap = os.environ.get("ZAP_INSTALL_PATH") or next(
        (str(d) for d in (ROOT.parent / "u-connectMatter" / "tools" / n for n in ("zap-win-x64", "zap-linux-x64"))
         if (d / ("zap-cli.exe" if IS_WINDOWS else "zap-cli")).is_file()), None)
    if zap is None:
        fail("the ZAP tool was not found: set ZAP_INSTALL_PATH to the folder with zap-cli "
             "(https://github.com/project-chip/zap/releases)")
    env = dict(matter_env(), ZAP_INSTALL_PATH=zap)
    python = matter_python()
    out = MATTER_MODEL.with_suffix("")
    shutil.rmtree(out, ignore_errors=True)
    generated = out / "zap" / "app-templates" / "zap-generated"
    generated.mkdir(parents=True)
    generate = [python, MATTER_SDK / "scripts" / "tools" / "zap" / "generate.py", "--no-prettify-output"]
    check([*generate, MATTER_MODEL], "ZAP: ucxmatter.matter", env=env)
    check([*generate, "-t", "src/app/zap-templates/app-templates.json", "-o", generated, MATTER_MODEL],
          "ZAP: generated code", env=env)
    check([python, MATTER_SDK / "scripts" / "codegen.py", "--generator", "cpp-app", "--output-dir",
           out / "codegen" / "cpp-app", MATTER_MODEL.with_suffix(".matter")], "data model code", env=env)
    print("Generated", out.relative_to(ROOT))


def matter_ninja(out, gn_args, cflags, env, what):
    """gn (when its arguments changed) and ninja for the node in the build folder out."""
    gn, ninja = matter_tool("gn"), matter_tool("ninja")
    python = matter_python()   # ninja runs the SDK's build scripts with it too
    sdk = git_out("-C", str(MATTER_SDK), "describe", "--tags", "--always") or "unknown"
    # the data model code is checked in next to its .zap file (matter_zap), which is where the SDK looks with
    # its own folder as the directory of pre-generated code
    gn_args = f'ucxm_sdk_version="{sdk}" chip_code_pre_generated_directory="{MATTER_SDK.as_posix()}" {gn_args}'
    # what the plug-in is made of, for app.sbom: the commits of the SDK and of its parts that are linked in
    for name, repo in (("sdk", MATTER_SDK), ("mbedtls", ROOT / "third-party" / "mbedtls"),
                       *((p, MATTER_SDK / "third_party" / p / "repo") for p in ("pigweed", "nlassert", "nlio"))):
        commit = git_out("-C", str(repo), "rev-parse", "--short=12", "HEAD") or "unknown"
        gn_args += f' ucxm_{name}_commit="{commit}"'
    gn_args += f" target_cflags={json.dumps(cflags)}"
    stamp = out / "ucxapp_args.txt"
    if not (out / "build.ninja").exists() or not stamp.exists() or stamp.read_text() != gn_args:
        check([gn, "gen", out, f"--root={MATTER_DIR}", f"--script-executable={python}", f"--args={gn_args}"],
              "gn", env=env)
        stamp.write_text(gn_args)
    check([ninja, "-C", out, "ucxmatter"], what, env=env)


def matter_build(keylog=False):
    matter_fetch()
    matter_patch()
    # for every SDK source: it tests macros of platforms this build does not have, and its log callback type
    # carries a format attribute that std::atomic<> cannot keep
    cflags = ["-Wno-undef", "-Wno-ignored-attributes"]
    if keylog:
        cflags.append("-DUCX_KEYLOG=1")   # matter/patches/src/crypto/PSASessionKeystore.cpp
    gn_args = ""
    if IS_WINDOWS:
        # matter/compat/windows: the POSIX headers the SDK includes and MinGW lacks, for every SDK source
        compat = Path(os.path.relpath(MATTER_DIR / "compat" / "windows", MATTER_BUILD)).as_posix()
        cflags.append(f"-I{compat}")
        gn_args = 'target_os="win" target_cpu="x64"'
    matter_ninja(MATTER_BUILD, gn_args, cflags, matter_env(), "Matter plug-in build")
    built = MATTER_BUILD / matter_plugin().name
    plugin = matter_plugin()
    if not plugin.exists() or plugin.stat().st_mtime < built.stat().st_mtime:
        BIN.mkdir(exist_ok=True)
        shutil.copy2(built, plugin)
    print("Built", plugin.relative_to(ROOT))


def matter_wasm_names(lib):
    """The C names (functions and data, nothing C++ mangles) the node's library defines."""
    out = subprocess.run([shutil.which("emnm"), "--defined-only", "--extern-only", "--format=just-symbols",
                          str(lib)], capture_output=True, text=True)
    if out.returncode != 0:
        fail(f"emnm {lib.name} failed: {out.stderr.strip()}")
    return {n for n in out.stdout.split() if re.fullmatch(r"[A-Za-z]\w*", n) and n not in MATTER_WASM_HOOKS}


def matter_wasm_build():
    """The node for the browser, build/matter-wasm/libucxmatter.a: the plug-in's sources and the Matter SDK built
    by Emscripten, for the app's WebAssembly build to link in (a browser loads no library at run time).
    The node uses the app's mbedTLS (the same source and config, linked once). The app has a u-connectXpress API
    of its own, of another version: every C name the node defines
    gets the prefix ucxm_ (matter/compat/wasm/ucxm_symbols.h, included into every source), so that neither side
    ever calls the other's code. The list is checked in; it is brought up to date here when the node's names
    changed, and the node then builds once more."""
    emsdk_env()
    matter_fetch()
    matter_patch()
    tools = {n: Path(shutil.which(n)).as_posix() for n in ("emcc", "em++", "emar")}
    gn_args = ('custom_toolchain="custom" target_os="emscripten" target_cpu="wasm32" is_clang=true '
               f'target_cc="{tools["emcc"]}" target_cxx="{tools["em++"]}" target_ar="{tools["emar"]}"')
    # threads in the browser are shared memory: every object must be built for it; -W as in matter_build
    cflags = ["-pthread", "-Wno-undef", "-Wno-ignored-attributes",
              "-include", Path(os.path.relpath(MATTER_WASM_SYMBOLS, MATTER_WASM)).as_posix()]
    for final in (False, True):
        matter_ninja(MATTER_WASM, gn_args, cflags, dict(os.environ), "Matter node build for the browser")
        defined = matter_wasm_names(MATTER_WASM_LIB)
        new = {n for n in defined if not n.startswith("ucxm")}
        known = set(re.findall(r"^#define (\w+) ucxm_\1$", MATTER_WASM_SYMBOLS.read_text(encoding="ascii"), re.M))
        # a name the node no longer defines must lose its prefix, or the node calls a ucxm_ name nobody has
        stale = {n for n in known if "ucxm_" + n not in defined}
        if not new and not stale:
            break
        if final:
            fail(f"the node's names do not match {MATTER_WASM_SYMBOLS.name}: "
                 f"{', '.join(sorted(new | stale)[:8])}")
        names = sorted(new | (known - stale))
        head, _, tail = MATTER_WASM_SYMBOLS.read_text(encoding="ascii").partition("#define UCXM_SYMBOLS_H\n")
        MATTER_WASM_SYMBOLS.write_text(head + "#define UCXM_SYMBOLS_H\n\n"
                                       + "".join(f"#define {n} ucxm_{n}\n" for n in names)
                                       + "\n#endif /* UCXM_SYMBOLS_H */\n", encoding="ascii", newline="\n")
        print(f"{MATTER_WASM_SYMBOLS.relative_to(ROOT)}: {len(new)} new and {len(stale)} stale name(s), "
              f"{len(names)} in all; building the node with them (commit the file)", flush=True)
    print("Built", MATTER_WASM_LIB.relative_to(ROOT))


def matter(args, extra):
    if args.zap:
        matter_zap()
    if args.clean or args.rebuild:
        shutil.rmtree(MATTER_BUILD, ignore_errors=True)
        matter_plugin().unlink(missing_ok=True)
        print("Cleaned", MATTER_BUILD.relative_to(ROOT))
    if args.build or args.rebuild or not args.clean:
        matter_build(args.keylog)
    if (args.build or args.clean or args.rebuild or args.zap) and not args.run:
        return 0
    return host(argparse.Namespace(**{**vars(args), "build": False, "clean": False, "rebuild": False}), extra)


WEB_PATHS = ("app/web", "app/wasm")


def git_out(*cmd):
    return subprocess.run(["git", *cmd], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def publish_web(message):
    require("git", "Install Git from https://git-scm.com/downloads")
    branch = git_out("rev-parse", "--abbrev-ref", "HEAD")
    if branch != "master":
        fail(f"GitHub Pages deploys from master, this is {branch}")
    matter_wasm_build()   # the site as Pages builds it: with the Matter node
    wasm_build()
    check([sys.executable, "-m", "pytest", "tests/test_wasm.py", "tests/test_webpage.py", "-p", "no:cacheprovider"],
          "web tests")
    check(["git", "add", "--", *WEB_PATHS], "git add")
    if subprocess.call(["git", "diff", "--cached", "--quiet", "--", *WEB_PATHS], cwd=ROOT):
        check(["git", "commit", "-m", message, "--", *WEB_PATHS], "git commit")
    else:
        print("No changes in", ", ".join(WEB_PATHS))
    check(["git", "push", "origin", "master"], "git push")
    m = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?$", git_out("remote", "get-url", "origin"))
    where = f"https://{m[1].lower()}.github.io/{m[2]}/" if m else "GitHub Pages"
    print(f"Pushed; the pages workflow deploys {where} in a few minutes")
    return 0


# ---- Workspace tools ----

def update():
    require("git", "Install Git from https://git-scm.com/downloads")
    sub = ROOT / "u-connectClient"
    if not (sub / ".git").exists():
        check(["git", "submodule", "update", "--init", "u-connectClient"], "submodule init")
    else:
        check(["git", "-C", sub, "fetch", "origin"], "fetch")
        check(["git", "-C", sub, "checkout", SUBMODULE_BRANCH], "checkout")
        check(["git", "-C", sub, "pull", "origin", SUBMODULE_BRANCH], "pull")
    subprocess.call(["git", "submodule", "status"], cwd=ROOT)
    print("Commit the new submodule reference with: git add u-connectClient; git commit")
    return 0


def selftest():
    errors = 0
    for rel in ("u-connectClient/src", "u-connectClient/inc", "u-connectClient/ucx_api/generated",
                "u-connectClient/src/u_cx_at_client.c", "app/src/ucxapp_main.c", "app/CMakeLists.txt",
                "app/stm32_freertos/CMakeLists.txt", "app/zephyr/CMakeLists.txt", "README.md"):
        ok = (ROOT / rel).exists()
        errors += not ok
        print(f"[{'OK' if ok else 'ERROR'}] {rel}")
    headers = len(list((ROOT / "u-connectClient" / "ucx_api" / "generated").rglob("u_cx_*.h")))
    print(f"[{'OK' if headers > 10 else 'WARNING'}] {headers} generated UCX API headers")
    for exe in (host_exe(False), host_exe(True), SIGNED):
        if exe.exists():
            out = app_output(exe, "-v", timeout=10).strip()
            errors += not out
            print(f"[{'OK' if out else 'ERROR'}] {exe.relative_to(ROOT)}: {out or 'does not run'}")
        else:
            print(f"[INFO] {exe.relative_to(ROOT)} not built")
    stm32_tools()
    for tool in ("cmake", "git", "ninja", "arm-none-eabi-gcc"):
        print(f"[{'OK' if shutil.which(tool) else 'INFO'}] {tool} {'found' if shutil.which(tool) else 'not on PATH'}")
    for _, _, family, _, _ in BOARDS.values():
        var = f"STM32CUBE{family}_PATH"
        print(f"[{'OK' if os.environ.get(var) else 'INFO'}] {var} {os.environ.get(var) or 'not set'}")
    print("Selftest passed" if errors == 0 else f"Selftest: {errors} error(s)")
    return 1 if errors else 0


def json_results(output):
    """The JSON result objects of an app run with --json; other lines (driver logs) are ignored."""
    results = []
    for line in output.splitlines():
        if line.startswith('{"command":'):
            try:
                results.append(json.loads(line))
            except ValueError:
                pass
    return results


def doctor():
    errors = selftest()
    print("Doctor:")
    ok = sys.version_info >= (3, 10)
    errors += not ok
    print(f"[{'OK' if ok else 'ERROR'}] Python {platform.python_version()} (3.10+ needed)")
    try:
        import serial  # noqa: F401
        print("[OK] pyserial installed")
    except ImportError:
        print("[INFO] pyserial missing (optional, better port names): pip install pyserial")
    if not IS_WINDOWS:
        groups = subprocess.run(["id", "-Gn"], capture_output=True, text=True).stdout.split()
        ok = "dialout" in groups or os.geteuid() == 0
        errors += not ok
        print(f"[{'OK' if ok else 'ERROR'}] serial access"
              f"{'' if ok else ': add yourself to dialout: sudo usermod -aG dialout $USER, then log in again'}")
        wsl_serial_hint()
    exe = host_exe(False)
    if not exe.exists():
        print("[INFO] app not built; ports and modules not checked (run: ucxapp --build)")
        return 1 if errors else 0
    ports = list_ports(exe)
    print(f"[{'OK' if ports else 'WARNING'}] {len(ports)} serial port(s)")
    modules = module_ports(app_output(exe, "--list-modules", timeout=30))
    if not modules:
        print("[WARNING] no NORA module found: check the USB cable, the EVK power and the FTDI driver")
    for port in modules:
        res = json_results(app_output(exe, port, "--json", "--exec", "dev.caps", timeout=30))
        caps = next((r for r in res if r["command"] == "dev.caps"), None)
        if caps and caps["success"]:
            d = caps.get("data", {})
            print(f"[OK] {port}: {d.get('model', '?')} firmware {d.get('firmware', '?')}, Wi-Fi {d.get('wi_fi', '?')}")
        else:
            errors += 1
            print(f"[ERROR] {port}: no answer ({caps['error'] if caps else 'no output'}); "
                  "is another program using the port, or is the module in bootloader mode?")
    print("Doctor: no problems found" if errors == 0 else f"Doctor: {errors} problem(s)")
    return 1 if errors else 0


def parse_script(path):
    """[(command, [expect regex...], expect_fail)] from a script file."""
    steps = []
    if not Path(path).is_file():
        fail(f"{path}: script not found")
    for n, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("expect ", "expect-fail")):
            if not steps:
                fail(f"{path}:{n}: '{line}' before the first command")
            if line == "expect-fail":
                steps[-1][2] = True
            else:
                steps[-1][1].append(line[len("expect "):].strip())
            continue
        steps.append([line, [], False])
    if not steps:
        fail(f"{path}: no commands")
    if len(steps) > 64:
        fail(f"{path}: {len(steps)} commands, the app takes at most 64 per run")
    return steps


def write_junit(path, name, cases):
    from xml.sax.saxutils import escape, quoteattr

    failures = sum(1 for c in cases if c[1] == "FAIL")
    skipped = sum(1 for c in cases if c[1] == "SKIP")
    out = [f'<testsuite name={quoteattr(name)} tests="{len(cases)}" failures="{failures}" skipped="{skipped}">']
    for command, status, detail in cases:
        out.append(f"  <testcase name={quoteattr(command)}>")
        if status == "FAIL":
            out.append(f"    <failure message={quoteattr(detail)}/>")
        elif status == "SKIP":
            out.append("    <skipped/>")
        out.append(f"    <system-out>{escape(detail)}</system-out>")
        out.append("  </testcase>")
    out.append("</testsuite>")
    Path(path).write_text("\n".join(out) + "\n", encoding="utf-8")


def run_script(exe, path, app_args, junit=None):
    steps = parse_script(path)
    cmd = [str(exe), *app_args, "--json"]
    for command, _, _ in steps:
        cmd += ["--exec", command]
    r = subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    results = json_results(r.stdout)
    if results and results[0]["command"].startswith("dev.connect") and not steps[0][0].startswith("dev.connect"):
        connect = results.pop(0)
        if not connect["success"]:
            print(f"connect: {connect.get('error', '')}")
    cases = []
    stopped = False
    for i, (command, expects, expect_fail) in enumerate(steps):
        res = results[i] if i < len(results) and not stopped else None
        if res is None:
            cases.append((command, "SKIP", "not run (an earlier command failed)"))
            continue
        text = "\n".join(res["output"])
        problems = []
        if res["success"] == expect_fail:
            problems.append(f"expected failure, got {res['code']}" if expect_fail else
                            f"{res['code']}: {res.get('error', '')}")
        problems += [f"no match for '{e}'" for e in expects if not re.search(e, text, re.MULTILINE)]
        cases.append((command, "FAIL" if problems else "PASS", "; ".join(problems) or text))
        # The app stops at the first failing command; an expected failure stops it too.
        stopped = not res["success"]
    for command, status, detail in cases:
        print(f"{status:<5} {command}" + (f"\n      {detail}" if status == "FAIL" else ""))
    passed = sum(1 for c in cases if c[1] == "PASS")
    print(f"{passed}/{len(cases)} passed")
    if junit:
        write_junit(junit, Path(path).stem, cases)
        print("JUnit report:", junit)
    return 0 if passed == len(cases) else 1


def compose(name, values, raw):
    """Command line from form fields, as ucxapp_ui_compose() builds it in the app."""
    while values and values[-1] == "":
        values = values[:-1]
    if raw:
        return " ".join([name] + values)
    parts = [name]
    for v in values:
        if v == "" or any(c in v for c in ' \t"'):
            v = '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
        parts.append(v)
    return " ".join(parts)


def web_preview(exe, port):
    """app/web/index.html on this PC with the command lists of this build (web.export); every command runs in a
    fresh host app without a module, so host commands work and module commands report that no module answers."""
    import queue
    import secrets
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    # a private export, held in memory: a second preview (or its test) must not pull the files from under this one
    with tempfile.TemporaryDirectory() as tmp:
        out = subprocess.run([str(exe), "--offline", "--exec", f'web.export "{Path(tmp).as_posix()}"'],
                             capture_output=True, text=True, errors="replace", timeout=60)
        files = {f.stem: f.read_bytes() for f in Path(tmp).glob("*.json")}
    if "groups" not in files:
        fail(f"web.export failed:\n{out.stdout}{out.stderr}")
    commands = [c for k in sorted(files) if k.startswith("commands-") for c in json.loads(files[k].decode("utf-8"))]
    danger = {c["n"] for c in commands if c.get("d")}
    token = secrets.token_hex(6)
    clients, lock, busy = [], threading.Lock(), threading.Lock()

    def broadcast(name, data):
        with lock:
            for c in clients:
                c.put((name, data))

    def execute(line):
        rc = -1
        try:
            proc = subprocess.Popen([str(exe), "--offline", "--exec", line], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            for text in proc.stdout:
                broadcast("out", json.dumps(text))
            rc = proc.wait()
        finally:
            busy.release()
        broadcast("done", str(rc))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, body, ctype="application/json", code=200, headers=()):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for h in headers:
                self.send_header(*h)
            self.end_headers()
            self.wfile.write(data)

        def authorized(self, q):
            cookie = dict(p.strip().split("=", 1) for p in self.headers.get("Cookie", "").split(";") if "=" in p)
            given = self.headers.get("X-Token") or cookie.get("ucxt") or q.get("t", [""])[0]
            return secrets.compare_digest(given, token)

        def json_file(self, name):
            self.reply(files.get(name, b"[]"))

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/":
                return self.reply((ROOT / "app" / "web" / "index.html").read_bytes(), "text/html")
            if u.path == "/icon.svg":
                return self.reply((ROOT / "app" / "web" / "icon.svg").read_bytes(), "image/svg+xml")
            if not self.authorized(q):
                return self.reply("token required", "text/plain", 403)
            group = q.get("g", [""])[0]
            if u.path == "/api/groups":
                self.reply(files["groups"],
                           headers=[("Set-Cookie", f"ucxt={token}; Path=/; HttpOnly; SameSite=Strict")])
            elif u.path == "/api/commands":
                self.json_file(f"commands-{group}")
            elif u.path == "/api/examples":
                self.json_file(f"examples-{group}")
            elif u.path == "/api/find":
                text = q.get("q", [""])[0].lower()
                hits = [c for c in commands if (c["n"].startswith(text) if "p" in q
                                                else text in c["n"].lower() or text in c["h"].lower())]
                self.reply(json.dumps(hits[:60]))
            elif u.path == "/api/complete":
                line = q.get("q", [""])[0].replace("\\", "\\\\").replace('"', '\\"')
                out = subprocess.run([str(exe), "--offline", "--exec", f'app.complete "{line}"'], capture_output=True,
                                     text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                     timeout=30).stdout
                m = re.search(r"^(\d+) match(?:es)?: (.*)$", out, re.M)
                rest = out[m.end():].lstrip("\r\n").splitlines() if m else []
                self.reply(json.dumps({"l": m.group(2) if m else "", "n": int(m.group(1)) if m else 0,
                                       "c": rest[0].strip() if m and int(m.group(1)) > 1 and rest else ""}))
            elif u.path == "/api/files":
                self.reply("[]")
            elif u.path == "/api/version":
                out = subprocess.run([str(exe), "--offline", "--exec", "app.version"], capture_output=True,
                                     text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                     timeout=30).stdout
                line = next((x.strip() for x in out.splitlines() if "u-connectXpressApp" in x), "")
                self.reply(json.dumps({"v": line}))
            elif u.path == "/events":
                self.events()
            else:
                self.reply("not in the preview", "text/plain", 404)

        def events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            mine = queue.Queue()
            mine.put(("state", json.dumps("Preview | no module")))
            with lock:
                clients.append(mine)
            try:
                while True:
                    try:
                        name, data = mine.get(timeout=15)
                    except queue.Empty:
                        name, data = "ka", ""
                    self.wfile.write(f"event: {name}\ndata: {data}\n\n".encode())
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                with lock:
                    clients.remove(mine)

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query, keep_blank_values=True)
            if not self.authorized(q):
                return self.reply("token required", "text/plain", 403)
            if u.path != "/api/exec":
                return self.reply("not in the preview", "text/plain", 404)
            name = q.get("cmd", [""])[0].strip()
            if not name or name.startswith("web."):
                return self.reply("command not allowed", "text/plain", 400)
            if name.split()[0] in danger and "y" not in q:
                return self.reply("confirm", "text/plain", 428)
            values = [q[f"a{i}"][0] for i in range(8) if f"a{i}" in q]
            line = compose(name, values, "r" in q) if values else name
            if not busy.acquire(blocking=False):
                return self.reply("busy", "text/plain", 409)
            threading.Thread(target=execute, args=(line,), daemon=True).start()
            self.reply("accepted", "text/plain")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"{len(commands)} commands from {exe.name}; page: http://127.0.0.1:{server.server_address[1]}/#t={token}"
          "  (Ctrl+C stops)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def main(argv):
    args, extra, parsed_argv = parse(argv)
    if args.linux_host:
        os.environ["UCX_LINUX_HOST"] = args.linux_host
    if args.ports and not (args.detect or args.test or args.put or args.get or args.send):
        extra = [args.ports[0], *extra]
    if args.release:
        return subprocess.call([sys.executable, str(ROOT / "scripts" / "release.py"), *extra], cwd=ROOT)
    if args.update:
        return update()
    if args.selftest:
        return selftest()
    if args.symbolize:
        return symbolize(host_exe(True), int(args.base, 16), [int(a, 16) for a in args.symbolize])
    if args.doctor:
        return doctor()
    if args.publish_web is not None:
        return publish_web(args.publish_web)
    if args.web_preview is not None:
        if os.environ.get("UCX_APP_EXE"):
            return web_preview(Path(os.environ["UCX_APP_EXE"]), args.web_preview)
        exe = host_exe(args.debug)
        if stale(exe):
            host_build(["Debug" if args.debug else "Release"])
        return web_preview(exe, args.web_preview)
    if args.script:
        if os.environ.get("UCX_APP_EXE"):   # the tests point at the exe they built (e.g. the coverage build)
            return run_script(Path(os.environ["UCX_APP_EXE"]), args.script, extra, args.junit)
        exe = host_exe(args.debug)
        if stale(exe):
            host_build(["Debug" if args.debug else "Release"])
        return run_script(exe, args.script, extra, args.junit)
    if args.everything:
        return everything(args)
    explicit_host = any(a == "--linux-host" or a.startswith("--linux-host=") for a in parsed_argv)
    if args.linux_host and (explicit_host or ((args.linux or args.coverage) and IS_WINDOWS)):
        forward, skip = [], False
        for a in parsed_argv:
            if skip or a == "--linux" or a.startswith("--linux-host="):
                skip = False
                continue
            if a == "--linux-host":
                skip = True
                continue
            forward.append(a)
        if "--" in argv:
            forward += argv[argv.index("--"):]
        return linux_host_run(args.linux_host, forward)
    if (args.linux or args.coverage) and IS_WINDOWS:
        require("wsl", "Install WSL with: wsl --install")
        forward = [a for a in parsed_argv if a != "--linux"]
        if "--" in argv:
            forward += argv[argv.index("--"):]
        return subprocess.call(["wsl", "--cd", str(ROOT), "--", "python3", "ucxapp.py", *forward])
    if args.stm32:
        return stm32(args, extra)
    if args.stm32_zephyr:
        return zephyr(args, extra)
    if args.wasm:
        return wasm(args, extra)
    if args.matter:
        return matter(args, extra)
    if args.coverage:
        return coverage(extra)
    found = {}
    if args.detect or args.test:
        # Detection and tests use the development exe, never an older signed one.
        exe = host_exe(args.debug)
        if stale(exe):
            host_build(["Debug" if args.debug else "Release"])
        if args.detect:
            found = detect(exe, args.ports, args.detect_force)
            if not args.test:
                return 0 if found else 1
            # Empty = detected as absent, so the tests do not probe the ports again.
            for key in ("UCX_PORT_A", "UCX_PORT_B", "UCX_GNSS_PORT", "UCX_IMU_PORT", "UCX_CELL_PORT", "UCX_PPK_PORT",
                        "UCX_STM32_PORT", "UCX_MATTER_HUB"):
                found.setdefault(key, "")
        if not (args.detect or args.ports) and "hardware" not in " ".join(extra):
            # Plain --test is offline; hardware tests run only with --detect or --ports.
            extra = [*(extra or ["tests"]), "--ignore=tests/hardware"]
        forced = {"UCX_PORT_A": "", "UCX_PORT_B": "", **port_env(args.ports)} if args.ports else None
        return run_tests(extra, {**found, "UCX_APP_EXE": str(exe)}, forced)
    return host(args, extra)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
