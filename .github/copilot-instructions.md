# u-connectXpressApp Build Instructions

## Project Overview

u-connectXpressApp is a command shell for testing u-connectXpress devices (NORA-W36, NORA-B26). It runs on Windows, Linux and as FreeRTOS firmware on STM32 boards (NUCLEO-H753ZI, NUCLEO-F767ZI, NUCLEO-F439ZI, NUCLEO-F401RE, NUCLEO-F446RE, STM32F4DISCOVERY, NUCLEO-F103RB and NUCLEO-G071RB as lite builds). It uses the u-connectClient library as a git submodule (branch `cmag_merged_api`, the one with the MERGED API; `master` does not build the app).

## Documentation

Always use the `u-blox-docs` MCP server (`.mcp.json`) to look up u-connectXpress AT commands, module behaviour and firmware details before answering or changing module-related code.

## Targets and Launcher

`ucxapp.py` is the one launcher for every target; `ucxapp.cmd` is only a thin Windows caller of it (type `.\ucxapp` in PowerShell, `./ucxapp.py` on Linux). `ucxapp-stm32.cmd` and `ucxapp.sh` just forward to it. The target is this OS unless a flag selects another one:

| Target | Command | Notes |
|---|---|---|
| Windows | `.\ucxapp` | Visual Studio 2022 + CMake |
| Linux | `./ucxapp.py` (or `.\ucxapp --linux` for WSL) | CMake + gcc, binary `app/bin/ucxapp` (Windows exe: `app/bin/ucxapp.exe`) |
| STM32 | `.\ucxapp --stm32-freertos [--board h753\|f767\|f439\|f407\|f401\|f446\|f103\|g071\|all] --build --flash --log` | H753 is the default; only official ST NUCLEO/Discovery boards are supported; f407 is the STM32F4DISCOVERY; f401/f446/f103/g071 are NUCLEO-64 boards (module on USART1 D8/D2); f401, f446, f103 and g071 are paused because their flash is full (`PAUSED_BOARDS`: not in `--board all`, `--everything`, CI or releases; `--board <name>` still builds each); features grow on h753/f767/f439/f407, and the goal is to bring every board back, with a minimal variant where the full app no longer fits; f103 and g071 are lite builds (`UCXAPP_LITE`: Wi-Fi + BT/GATT, no net/cert, no BT company/appearance/characteristic names, small buffers) for 20 KB RAM / 128 KB flash; needs the matching STM32Cube HAL (`STM32CUBEH7_PATH`, `STM32CUBEF7_PATH`, `STM32CUBEF4_PATH`, `STM32CUBEF1_PATH`, `STM32CUBEG0_PATH`); `--stm32` is the old name |
| STM32 Zephyr | `.\ucxapp --stm32-zephyr [--board h753\|...\|all] --build --flash --log` | `app/zephyr`, west + upstream Zephyr workspace (`ZEPHYR_BASE`, default `C:/zephyrproject/zephyr`); same boards and wiring as FreeRTOS (`app/zephyr/boards/<board>.overlay`, `.conf` for heap size); f103/g071 build lite (`UCXAPP_LITE`); Zephyr f103 is paused (overflows flash; `PAUSED_ZEPHYR_BOARDS`, `--board f103` still builds it) |
| Browser | `.\ucxapp --wasm [--build\|--clean\|--rebuild] [--run]` | WebAssembly (emsdk: `EMSDK`, `C:/emsdk` or `~/emsdk`; emcmake + Ninja) into `build/wasm/site`, served on 127.0.0.1:8098 with COOP/COEP; the module over Web Serial (`app/wasm/u_port_uart_webserial.c`, device `webserial`); `app/wasm/ucxapp-wasm.js` routes the page's `/api` and `/events` to `ucxapp_web_local_*`; GitHub Pages via `.github/workflows/pages.yml`; installable offline app (PWA): `app/wasm/manifest.webmanifest`, and `coi-serviceworker.js` caches the site network-first (its `FILES` list must match the files the site ships) |
| Matter plug-in | `.\ucxapp --matter [--build\|--clean\|--rebuild]` | `ucxmatter.dll` / `libucxmatter.so` next to the app, loaded by `matter.*` (`app/src/ucxapp_cmds_matter.c`); part of the default build: every host build and `--wasm` also build it when GCC is found (`matter_default` in `ucxapp.py`; `--no-matter` skips it, `--matter` builds only the plug-in), CI builds and tests it on every push and the release ships it for Windows (signed), Linux and the browser; the app still builds and runs without it; ucxapp stays the main app and owns the UART, the plug-in uses the app's AT client and gets a copy of every URC through the plain C interface `app/src/ucxapp_matter.h`; built from `matter/` with gn + ninja and GCC (MinGW-w64 on Windows, the Matter SDK does not build with MSVC); `gn.exe` and `ninja.exe` are in `matter/tools` (the binaries u-connectMatter uses, gn signed by u-blox: use these, never downloaded ones; Linux takes them from `../u-connectMatter/tools` or PATH); the SDK is the opt-in submodule `matter/connectedhomeip` (`update = none`, only a Matter build fetches it: one commit, about 150 MB; lint and repo walks skip it); `matter/patches` holds whole SDK files copied over the pinned SDK before every build (refused for another SDK commit), `matter/compat/windows` the POSIX headers MinGW lacks; the node's crypto is the app's mbedTLS 4 (`matter/mbedtls/BUILD.gn` builds `third-party/mbedtls` with the app's config, `chip_crypto = "psa"`), never the SDK's end-of-life 2.28; code comes from `../u-connectMatter` (the working reference); Windows first, keep Linux, STM32 (static link) and WebAssembly possible: nothing in the plug-in may bypass `ucxapp_matter.h`, and what the node stores goes through the app's secure store; tests: `tests/test_matter.py` (stand-in plug-in `tests/matter_stub`, built with the app), `tests/test_matter_plugin.py` (real plug-in on vucx), `tests/hardware/test_hw_matter.py`; details in the `ucx-matter-plugin` skill |

Secrets go through the secure store (`app/src/ucxapp_secure.c`, `UCXAPP_SECURE`): store-relative `*.key` files are sealed with AES-256-GCM in the `UCXS` format and short secrets use `ucxapp_secret_seal`; only the install key (`ucxapp.key`) is protected per platform (`ucxapp_platform_key_protect`: DPAPI on Windows, internal flash on STM32). Never write a private key or password to the store in plain text; see `docs/SECURITY.md`.

The command layer in `app/src/ucxapp_*.c` is portable; platform code lives in `ucxapp_platform_*.c`, `app/stm32_freertos/` and `app/zephyr/`.

Customer-facing skills for each target are in `.github/skills/`; `ucx-matter-plugin` there is the how-to for the Matter plug-in (build, run, layout, rules, SDK patches, tests) and `ucx-matter` covers how u-connectMatter (Matter over NORA-W36 / NORA-B26 / ALMA-W1) relates to ucxapp and u-connectClient. `ucx-xplorer-remote` pins the u-connectXplorer phone Remote Control protocol (`docs/REMOTE_CONTROL.md` in u-blox/u-connectXplorer) that `xplorer.*` and `perf.phone` use, with the `gh api` check for changes and what to update. `ucx-capture` covers BLE and Wi-Fi air captures: the nRF Sniffer (`sniff.*`) and the WLAN Pi (`wlanpi.*`), with Wireshark. Releases are built by `.github/workflows/release.yml` on `v*` tags (Windows, Linux, every STM32 board on FreeRTOS and Zephyr, and the WebAssembly site; every part is required: `--everything` builds Zephyr when a west workspace is found and WebAssembly when emsdk is installed, and `release.py` refuses a tree that misses any of them).

## Scope and priorities

- A feature belongs in ucxapp only if it demonstrates, tests, automates or integrates a u-connectXpress capability. GNSS, IMU and cellular stay supporting actors (bridges, demos); no generic serial terminal, file manager or IoT platform features.
- Prefer making existing commands solid (tests, docs, error messages) over adding new ones.
- Keep the web UI a thin view of the command layer; logic goes into C commands so the TUI, `--exec` and the web share it.

## Use the same scripts every time

- Find hardware with `.\ucxapp --detect`: ports with their role, NORA modules, GNSS receiver (port and baud), IMU, cellular modem, Nordic Power Profiler Kit II (`ppk.*`, PPK2 ports are never probed by the other detectors), nRF Sniffer for BLE dongles (`sniff.*`, never probed either), the u-blox Matter hub (i.MX 93 console, `UCX_MATTER_HUB`), and the `UCX_*` test variables. Modules on boards whose USB name does not say NORA (plain FTDI) need `--detect-force`, which asks every other port for its model. `--detect --test tests/hardware` runs the hardware tests (split per area: device, wifi, net, ble, thread, bridges) on what it found.
- Do not write one-off probe, port-scan or test scripts (no temporary `.ps1`/`.py` files, no ad-hoc loops over COM ports). If the launcher, the app detectors (`gnss.detect`, `imu.detect`, `cell.detect`, `--list-modules`, `--list-ports`) or the tests miss something, improve them and add a test in `tests/`.
- New launcher features go into `ucxapp.py`, never into the `.cmd` callers.
- Do not create or run VS Code tasks (`tasks.json`) to run commands; run them in the terminal.

## Building

### Quick Build (Recommended)
```powershell
.\ucxapp
```
This auto-builds if needed and launches the application.

### Build Commands
```powershell
.\ucxapp                  # Release build if needed, then run
.\ucxapp --debug          # Debug build
.\ucxapp --clean          # clean build artifacts
.\ucxapp --rebuild        # reconfigure and rebuild from scratch
.\ucxapp --build --run    # build, then start
.\ucxapp --help           # all options
```

### Manual CMake Build
```powershell
cmake -S app -B build/windows -A x64
cmake --build build/windows --config Release
```

**DO NOT USE:**
- Direct Visual Studio builds without CMake configuration
- Building from wrong directory (must be from repo root)

## Project Structure

- `app/` - Main application source
  - `src/` - Command layer; `src/ucxapp_main.c` is the entry point
  - `CMakeLists.txt` - Build configuration
  - `bin/` - Build outputs (gitignored)
  - `release/` - Signed releases
  - `third-party/` - FTDI DLL, QR code generator
- `u-connectClient/` - AT command client library (git submodule)
- `sps/` - u-blox Serial Port Service (SPS) protocol, C/Python/C# clients and servers (reference submodule, not built)
- `matter/` - The ucxmatter plug-in: `src/` (the plug-in), `patches/` and `compat/` (Matter SDK fixes), `tools/` (gn, ninja), `connectedhomeip/` (Matter SDK, opt-in submodule); output in `build/matter` (Windows), `build/matter-linux`, `build/matter-wasm`
- `ucx-xmodem/` - u-blox XMODEM-1K firmware update reference in Python and C, the protocol behind `fw.flash` (reference submodule, not built)
- `build/windows`, `build/linux`, `build/stm32_<board>`, `build/zephyr_<board>` - CMake artifacts per target (gitignored)

## Submodule Management

```powershell
# Initialize submodule (first time)
git submodule update --init u-connectClient

# Update submodule to latest
.\ucxapp --update
```

## Code Style

- **Zero warnings**: every target (Windows, Linux, all STM32 boards) must build with no compiler warnings. Fix the code; only vendor HAL/FreeRTOS/CubeMX sources may be silenced (in `cmake/stm32.cmake`).
- C11 standard
- MSVC compiler with /W4 warning level
- Lines at most 120 characters (ruff E501; `ruff check .` must pass before a push)
- Talk to the u-connectXpress module through the u-connectClient API (`uCx*` functions), never raw AT strings (`uCxAtClientCmdBeginF`, `uCxAtClientExecSimpleCmdF`) when the API has the command. Raw AT is only for commands the API lacks (say why in a comment), the user's own `at` passthrough, and non-u-connectXpress devices (cellular modems).
- Functions prefixed with module name (e.g., `uCxAtClient_`)
- Use `_CRT_SECURE_NO_WARNINGS` for Windows APIs

## Testing

```powershell
# Static checks (ruff, shellcheck) and repo sanity checks
python -m pip install pytest ruff
.\ucxapp --test

# Hardware tests on the detected modules, GNSS receiver and IMU
.\ucxapp --detect --test tests/hardware

# Line coverage of app/src from the offline tests (gcov build in WSL), report in build/coverage.txt
.\ucxapp --coverage
```

CI (`.github/workflows/build.yml`) runs pytest and a Windows Release build on every push, the Matter plug-in on Windows and Linux (`matter.yml`), the browser app with the Matter node (`build-wasm`), and the offline app tests on a gcov build (job `c-coverage`, parallel with pytest-xdist; fails below 85% line coverage of `app/src`).

**Coverage goal: 100% of `app/src`** (88% in CI, the limit is 85%; `build/coverage.txt` locally, the `c-coverage` job log otherwise). Stability comes before new features: every change should raise coverage or keep it level, and new code ships with tests that cover it. Lowest files first: `ucxapp_platform_posix.c` (66%), sniff and `ucxapp_capture.c` (the nRF Sniffer and WLAN Pi paths need fake tools, `tests/capture_fake.py`), `ucxapp_main.c`, then snake, `u_webserver.c`, stream, tui and dtls. Reach module-only code offline through recorded AT and URC traffic, malformed input and the `tests/test_stress.py` style. Code that only real hardware can reach is covered by `tests/hardware`. Stress tests (`-m stress`) check that nothing leaks (sockets, links, memory) after long runs. The soak test (`-m soak`, `tests/hardware/test_soak.py`) keeps one module on Wi-Fi for `UCX_SOAK_HOURS` (default 1; run 24 before a release), checks uptime, gateway ping, sockets and links every `UCX_SOAK_INTERVAL_S` (default 600) and writes `build/soak.csv`.

**Tests must pass 100%**, offline and hardware alike. A failing test is a bug to fix in the app or the test (state left over from an earlier test, a race, a wrong timeout) before anything is committed or released. Never hide a failure with `skip`, `xfail`, a looser assert or a retry loop; a test may only skip when its hardware or setting is missing. A test that passes alone but fails in the full run is a cleanup bug: every test must start from a known state (reboot the modules it uses).

Visual feedback matters, but keep it short: `pyproject.toml` makes pytest print one line per test with its `[ NN%]` progress, short tracebacks and a failures-only summary. Do not add `-q` (it turns this back into bare dots), and do not add `-vv`, `-s` or `-rs` (they flood the output with detail and skip reasons) unless you are debugging one test. Long-running commands and scripts should likewise show what they are doing and how far along they are, in a line or two per step rather than a wall of text.

New code goes into `app/src/` as separate command modules. Add worked examples for new commands to `kExamples` in `app/src/ucxapp_cmds_examples.c` (shown by `<group>.example`). Long usage strings with top-level `|` alternatives are printed one alternative per line by `help`.

```powershell
# Workspace and executable checks
.\ucxapp --selftest

# Firmware update
.\ucxapp COM13 --exec "fw.flash <file>"
```

## Commits

Do not add a `Co-authored-by: Copilot` trailer (or any other AI co-author trailer) to commit messages.

## Release Process

`python scripts/release.py` (or `.\ucxapp --release`) rebuilds, signs, tags and uploads; `--dry-run` only builds and signs. Signing alone: `.\ucxapp --rebuild --sign CERT_THUMBPRINT`.

## Performance Priorities

- Latency and throughput are the main requirements for every bridge (UART, UDP, TCP, BLE, CAN, GNSS, IMU). Batch per datagram or write, avoid per-byte calls, and never block a data path with a long sleep (idle polls use 1 ms).
- AT and DATA run over UART or SPI (u-connectClient). Keep the transport behind the port layer so the command code in `app/src/` stays the same for both.
- CAN frames use the fixed 17-byte record in `app/src/ucxapp_can.h` (ts_ms, id, dlc, data[8]), batched per UDP datagram. CAN code stays out of the AT, UART and `hw.*` paths; `ucxapp_cmds_can.c` owns the controller and `can.bridge`. Backends: bxCAN/FDCAN (FreeRTOS) and Zephyr CAN on STM32 boards, SocketCAN on Linux (`can.open can0`, e.g. a CANable), an emulated loopback elsewhere. On boards the bridge runs in its own task and the URC hooks only set flags.

## Version Numbering

- Format: `MAJOR.MINOR.PATCH.BUILD` (e.g., 3.2.0.260219)
- BUILD = YYMMDD (CalVer, auto-generated from build date)
- Major.Minor.Patch follows UCX API version

## Platform Requirements

- Windows 10/11 (64-bit)
- Visual Studio 2022 Build Tools
- CMake 3.15+
- Python 3.10+ (launcher and tests)
- FTDI USB device or UART connection to a NORA module
- STM32 builds: Arm GNU toolchain, Ninja, STM32CubeProgrammer
