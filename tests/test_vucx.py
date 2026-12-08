"""The app against vucx, the virtual u-connectXpress module (a pty on Linux/WSL, TCP on Windows; ucxapp --coverage)."""

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.app

# The app keeps profiles and settings in storage/ under its working directory; run it in a scratch directory so the
# virtual networks never land in the repo's storage, where the hardware tests would try them.
_CWD = None


@pytest.fixture(autouse=True, scope="module")
def _scratch_cwd(tmp_path_factory):
    global _CWD
    _CWD = tmp_path_factory.mktemp("vucx-cwd")
    yield
    _CWD = None


@pytest.fixture
def vucx():
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("basic.yaml")
    module.start()
    yield module
    module.stop()


def _run(exe, port, *commands, timeout=60, cwd=None):
    args = [str(exe), port]
    for command in commands:
        args += ["--exec", command]
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, errors="replace",
                          stdin=subprocess.DEVNULL, cwd=cwd or _CWD)


def test_empty_module_answers_only_setup(app_exe):
    from harness.vucx import Vucx

    module = Vucx()
    try:
        out = _run(app_exe, module.start(), "at +GMM")
    finally:
        module.stop()
    assert "ATE0" in module.log and "AT+GMM" in module.log, module.log
    assert "ERROR" in out.stdout, out.stdout


def test_at_mode_drops_a_typed_at_word(app_exe, vucx):
    # The web AT box sends "at <line>"; in AT mode that must not reach the module as "at ati9".
    _run(app_exe, vucx.port, "at", "at +GMM", "at ati9")
    assert "AT+GMM" in vucx.log and "ati9" in vucx.log, vucx.log
    assert "at +GMM" not in vucx.log and "at ati9" not in vucx.log, vucx.log
    assert not any("web.stop" in line for line in vucx.log), vucx.log   # exit cleanup is not sent as AT


def test_ati9_is_sent_as_typed_and_answered_in_any_case(app_exe):
    from harness.vucx import Vucx, load

    module = Vucx(load("nora-w36.yaml"))
    try:
        out = _run(app_exe, module.start(), "at ati9", "at ATI9")
    finally:
        module.stop()
    assert "ati9" in module.log and "ATI9" in module.log and "ATati9" not in module.log, module.log
    assert out.stdout.count(',"UCX-') == 2, out.stdout


def test_dev_info_shows_profile_identity(app_exe, vucx):
    out = _run(app_exe, vucx.port, "dev.info")
    assert out.returncode == 0, out.stdout
    assert "NORA-W36" in out.stdout and "3.5.0-0" in out.stdout, out.stdout


def test_reboot_waits_for_startup_event(app_exe, vucx):
    out = _run(app_exe, vucx.port, "dev.reboot")
    assert "AT+CPWROFF" in vucx.log, vucx.log
    assert "module rebooted" in out.stdout, out.stdout
    assert "module restarted (+STARTUP)" not in out.stdout, out.stdout   # dev.reboot restores the settings itself


def test_a_reboot_without_its_ok_still_counts_when_the_module_starts(app_exe, vucx):
    """A module busy leaving Wi-Fi reboots without answering AT+CPWROFF: its +STARTUP is the answer."""
    vucx.commands["AT+CPWROFF"] = [""]
    out = _run(app_exe, vucx.port, "dev.reboot")
    assert "module rebooted" in out.stdout and "reboot failed" not in out.stdout, out.stdout
    assert vucx.log.count("AT+CPWROFF") == 1, vucx.log
    assert "ATE0" in vucx.log[vucx.log.index("AT+CPWROFF"):], vucx.log


def test_a_restart_the_app_did_not_ask_for_gets_echo_off_again(app_exe, vucx):
    """A +STARTUP (reset button, watchdog, a raw AT+CPWROFF) puts echo back on: the next command turns it off."""
    out = _run(app_exe, vucx.port, "at AT+CPWROFF", "dev.info", "dev.info")
    assert out.returncode == 0, out.stdout
    after = vucx.log[vucx.log.index("AT+CPWROFF"):]
    assert "ATE0" in after and "AT+USYEE=1" in after, vucx.log
    assert out.stdout.count("module restarted (+STARTUP)") == 1, out.stdout


def test_dev_crash_shows_the_stored_record(app_exe, vucx):
    out = _run(app_exe, vucx.port, "dev.crash")
    assert out.returncode == 0, out.stdout
    assert '+USYCI:"Assert","","u_buffer.c",267,"3.5.0-0"' in out.stdout, out.stdout
    assert "no crash information" not in out.stdout, out.stdout


def test_unknown_command_reports_error(app_exe, vucx):
    out = _run(app_exe, vucx.port, "at +UNKNOWN")
    assert "ERROR" in out.stdout, out.stdout


@pytest.fixture
def wifi_module():
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("wifi.yaml")
    module.start()
    yield module
    module.stop()


def test_wifi_scan_lists_networks_strongest_first(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.scan")
    assert out.returncode == 0, out.stdout + str(wifi_module.log)
    assert out.stdout.index("vucx-net") < out.stdout.index("vucx-far"), out.stdout


def test_wifi_radio_warns_and_uses_world_until_regdomain_is_chosen(app_exe, wifi_module, tmp_path, monkeypatch):
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, "wifi.scan", cwd=tmp_path)
    assert out.returncode == 0, out.stdout
    assert out.stdout.count("WARNING: no Wi-Fi regulatory domain chosen, using 'world'") == 1, out.stdout
    assert "wifi.regdomain <world|etsi|" in out.stdout, out.stdout
    assert "vucx-net" in out.stdout, out.stdout
    assert "AT+UWRD=0" in wifi_module.log, wifi_module.log
    assert not (tmp_path / "storage" / "ucxapp.regdomain").exists()


def test_wifi_regdomain_once_unlocks_the_radio(app_exe, wifi_module, tmp_path, monkeypatch):
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, "wifi.regdomain fcc", "wifi.scan", "wifi.connect vucx-net secret123",
               "wifi.ap.enable vucxap secret123", cwd=tmp_path)
    assert "regulatory domain" not in out.stdout, out.stdout
    assert (tmp_path / "storage" / "ucxapp.regdomain").read_text() == "fcc"
    assert wifi_module.log.count("AT+UWRD=2") == 4, wifi_module.log
    assert "vucx-net" in out.stdout, out.stdout


def test_wifi_saved_regdomain_wins_over_environment(app_exe, wifi_module, tmp_path, monkeypatch):
    monkeypatch.setenv("UCX_REGDOMAIN", "etsi")
    (tmp_path / "storage").mkdir()
    (tmp_path / "storage" / "ucxapp.regdomain").write_text("fcc")
    _run(app_exe, wifi_module.port, "wifi.scan", cwd=tmp_path)
    assert "AT+UWRD=2" in wifi_module.log and "AT+UWRD=1" not in wifi_module.log, wifi_module.log


def test_wifi_regdomain_from_environment(app_exe, wifi_module, tmp_path, monkeypatch):
    monkeypatch.setenv("UCX_REGDOMAIN", "etsi")
    out = _run(app_exe, wifi_module.port, "wifi.scan", cwd=tmp_path)
    assert out.returncode == 0, out.stdout
    assert "AT+UWRD=1" in wifi_module.log, wifi_module.log


def test_wifi_regdomain_show_notes_when_unset(app_exe, wifi_module, tmp_path, monkeypatch):
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, "wifi.regdomain", cwd=tmp_path)
    assert out.returncode == 0, out.stdout
    assert "regdomain=world" in out.stdout and "not chosen yet" in out.stdout, out.stdout
    assert "Where are you located?" in out.stdout and " 2  fcc    USA" in out.stdout, out.stdout


@pytest.mark.parametrize("choice, name, value", [("2", "fcc", 2), ("Europe", "etsi", 1), ("JAPAN", "mkk", 5),
                                                 ("new-zealand", "nz", 4), ("10", "br", 10), ("world", "world", 0)])
def test_wifi_regdomain_by_number_or_place(app_exe, wifi_module, tmp_path, monkeypatch, choice, name, value):
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, f"wifi.regdomain {choice}", cwd=tmp_path)
    assert out.returncode == 0, out.stdout
    assert (tmp_path / "storage" / "ucxapp.regdomain").read_text() == name
    assert f"AT+UWRD={value}" in wifi_module.log, wifi_module.log


@pytest.mark.parametrize("choice", ["mars", "11", "-1", "2x"])
def test_wifi_regdomain_unknown_place_shows_the_list(app_exe, wifi_module, tmp_path, monkeypatch, choice):
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, f"wifi.regdomain {choice}", cwd=tmp_path)
    assert out.returncode != 0, out.stdout
    assert f"'{choice}' is not a region" in out.stdout and "Where are you located?" in out.stdout, out.stdout
    assert not (tmp_path / "storage" / "ucxapp.regdomain").exists()


def test_wifi_radio_without_region_carries_on(app_exe, wifi_module, tmp_path, monkeypatch):
    """--exec never waits for an answer: it warns, uses 'world' and runs the next command."""
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, "wifi.scan", "dev.info", cwd=tmp_path)
    assert "Choose 0-10" not in out.stdout, out.stdout
    assert out.returncode == 0 and "WARNING: no Wi-Fi regulatory domain chosen" in out.stdout, out.stdout
    assert "NORA-W36" in out.stdout.split("WARNING: no Wi-Fi regulatory domain chosen")[1], out.stdout


def test_dev_caps_shows_region_and_wifi_features(app_exe, wifi_module, tmp_path, monkeypatch):
    monkeypatch.delenv("UCX_REGDOMAIN", raising=False)
    out = _run(app_exe, wifi_module.port, "dev.caps", "wifi.regdomain etsi", "dev.caps", cwd=tmp_path)
    assert out.returncode == 0 and out.stdout.count("regdomain=") == 1, out.stdout
    first, second = out.stdout.split("regdomain=")
    assert re.search(r"^Region:\s+unset$", first, re.M) and "wifi.regdomain (pick where you are)" in first, first
    assert re.search(r"^Region:\s+etsi$", second, re.M) and re.search(r"^Sockets:\s+yes$", second, re.M), second
    assert re.search(r"^Wi-Fi:\s+yes$", second, re.M), second


def test_dev_caps_ble_only_module_hides_wifi(app_exe):
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("nora-b26.yaml")
    try:
        out = _run(app_exe, module.start(), "dev.caps", "wifi.scan")
    finally:
        module.stop()
    assert re.search(r"^Wi-Fi:\s+no$", out.stdout, re.M) and re.search(r"^GATT:\s+yes$", out.stdout, re.M), out.stdout
    for hidden in ("Sockets:", "MQTT:", "Region:", "Wi-Fi features"):
        assert hidden not in out.stdout, out.stdout
    assert "wifi.scan needs Wi-Fi; this module has Bluetooth LE only" in out.stdout, out.stdout


def test_thread_module_caps_and_network(app_exe):
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("nora-b26-thread.yaml")
    try:
        out = _run(app_exe, module.start(), "dev.caps", "thread.network new", "thread.start 5",
                   "thread.status", "thread.network", "thread.type", "thread.addr", "thread.neighbors",
                   "thread.counters", "thread.scan", "thread.join j01nme 5", "thread.dataset")
    finally:
        module.stop()
    assert re.search(r"^Thread:\s+yes$", out.stdout, re.M), out.stdout
    assert "AT+UTHDSN" in module.log and "AT+UTHE=1" in module.log, module.log
    assert "Thread up" in out.stdout and re.search(r"^Role:\s+leader$", out.stdout, re.M), out.stdout
    assert "vucx-mesh" in out.stdout and "dead00beef00cafe" in out.stdout, out.stdout
    assert "sleepy (polls its parent every 2000 ms)" in out.stdout, out.stdout
    assert "fd00" in out.stdout and "1 neighbour(s)" in out.stdout, out.stdout
    assert re.search(r"attach attempts\s+3", out.stdout) and re.search(r"tx frames\s+120", out.stdout), out.stdout
    assert "counter 30" not in out.stdout and "1 network(s)" in out.stdout, out.stdout
    assert 'AT+UTHJS="J01NME"' in module.log and "Joined" in out.stdout, out.stdout + str(module.log)
    assert "0e080000000000010000000300000f" in out.stdout, out.stdout


def test_thread_refused_without_thread_firmware(app_exe):
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("nora-b26.yaml")
    try:
        out = _run(app_exe, module.start(), "dev.caps", "thread.status")
    finally:
        module.stop()
    assert re.search(r"^Thread:\s+no$", out.stdout, re.M), out.stdout
    assert "thread.status needs Thread; this module has no Thread firmware" in out.stdout, out.stdout


def _summary(exe, profile, cwd, *before):
    from harness.vucx import Vucx

    module = Vucx(profile)
    try:
        out = _run(exe, module.start(), *before, "dev.summary", cwd=cwd)
    finally:
        module.stop()
    assert out.returncode == 0, out.stdout
    return out.stdout.split("Module:")[-1]


def _store(tmp_path, **files):
    (tmp_path / "storage").mkdir(exist_ok=True)
    for name, text in files.items():
        (tmp_path / "storage" / f"ucxapp.{name}").write_text(text + "\n")


def test_dev_summary_of_a_connected_wifi_module(app_exe, tmp_path, monkeypatch):
    pytest.importorskip("yaml")
    monkeypatch.setenv("UCX_REGDOMAIN", "etsi")
    _store(tmp_path, **{"wifilast.virtual": "home", "blelast.virtual": "tag"})
    out = _summary(app_exe, "wifi.yaml", tmp_path, "wifi.connect vucx-net secret123")
    assert "NORA-W36, firmware 3.5.0" in out, out
    assert re.search(r"^Radios:\s+Wi-Fi, Bluetooth LE$", out, re.M), out
    assert re.search(r"^Wi-Fi:\s+.*IP 192\.168\.1\.50$", out, re.M), out
    assert "Update:" not in out and "Thread:" not in out and "Wi-Fi 'home'" not in out, out
    assert re.search(r"^Last used:\s+BLE 'tag' \(bt\.profile\.auto\)$", out, re.M), out


def test_dev_summary_notes_old_firmware_and_last_used(app_exe, tmp_path):
    pytest.importorskip("yaml")
    from harness.vucx import load

    profile = load("basic.yaml")
    profile["identity"] = {**profile.get("identity", {}), "version": "3.2.0-0"}
    _store(tmp_path, **{"wifilast.virtual": "home", "blelast.virtual": "tag"}, fwlatest="NORA-W36-3.4.0.zip")
    out = _summary(app_exe, profile, tmp_path)
    assert re.search(r"^Update:\s+firmware 3\.5\.0 is out, update with fw\.update$", out, re.M), out
    assert "Last used:        Wi-Fi 'home' (wifi.profile.auto), BLE 'tag' (bt.profile.auto)" in out, out
    assert "Open:" not in out, out


def test_a_virtual_module_keeps_its_own_last_used(app_exe, tmp_path):
    """The networks and peers of a virtual module (vucx, the browser's) do not exist for a real one: a virtual
    module neither shows nor overwrites what a real module used last, so a real module never tries them."""
    pytest.importorskip("yaml")
    _store(tmp_path, wifilast="office", blelast="sensor")
    out = _summary(app_exe, "wifi.yaml", tmp_path, "wifi.connect vucx-net secret123", "wifi.disconnect")
    assert "Last used:        Wi-Fi 'vucx-net' (wifi.profile.auto)\n" in out, out
    assert "office" not in out and "sensor" not in out, out
    assert (tmp_path / "storage" / "ucxapp.wifilast").read_text() == "office\n"
    assert (tmp_path / "storage" / "ucxapp.wifilast.virtual").read_text().startswith("vucx-net")


def test_dev_summary_uses_the_release_fw_update_found(app_exe, tmp_path):
    pytest.importorskip("yaml")
    _store(tmp_path, fwlatest="NORA-B26-9.9.1.zip")
    out = _summary(app_exe, "nora-b26.yaml", tmp_path)
    assert re.search(r"^Radios:\s+Bluetooth LE$", out, re.M), out
    assert "firmware 9.9.1 is out" in out and "Wi-Fi" not in out and "Last used" not in out, out


def test_dev_summary_of_a_thread_leader(app_exe, tmp_path):
    pytest.importorskip("yaml")
    from harness.vucx import load

    profile = load("nora-b26-thread.yaml")
    profile["commands"]["AT+UTHE?"] = ["+UTHE:1", "OK"]
    out = _summary(app_exe, profile, tmp_path)
    assert re.search(r"^Radios:\s+Bluetooth LE, Thread$", out, re.M), out
    assert re.search(r"^Thread:\s+leader$", out, re.M), out


def test_thread_usage_errors(app_exe):
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("nora-b26-thread.yaml")
    port = module.start()
    try:
        for bad in ("thread.network x 99 1 00 00", "thread.dataset 0g", "thread.join ABC", "thread.type fast",
                    "thread.srp add _x._udp 0 i"):
            out = _run(app_exe, port, bad)
            assert "AT+UTHNC=" not in module.log and "AT+UTHJS=" not in module.log, (bad, module.log)
            assert out.returncode != 0 or "ERROR" in out.stdout or "Usage" in out.stdout, (bad, out.stdout)
    finally:
        module.stop()


def test_wifi_connect_status_disconnect(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net secret123", "wifi.status", "wifi.disconnect")
    assert any(c.startswith("AT+UWSC=") for c in wifi_module.log), wifi_module.log
    assert "AT+UWSDC" in wifi_module.log, wifi_module.log
    assert "192.168.1.50" in out.stdout, out.stdout + str(wifi_module.log)


def test_conn_status_shows_the_wifi_link(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net secret123", "conn.status raw")
    lines = [s for s in out.stdout.splitlines() if s.startswith(("m|", "w|"))]
    assert any(s.startswith("m|") for s in lines), out.stdout
    assert any(s.startswith("w|vucx-net|") and "192.168.1.50" in s for s in lines), out.stdout


def test_conn_status_table_lists_every_link(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net secret123",
               "sock.open tcp", "sock.connect 0 example.com 80", "conn.status", "conn.status raw")
    assert out.returncode == 0, out.stdout
    assert re.search(rf"^module\s+NORA-W36 \S+ on {re.escape(wifi_module.port)}, up ", out.stdout, re.M), out.stdout
    assert "  wifi    vucx-net" in out.stdout and "  sock 0  tcp conn" in out.stdout, out.stdout


def test_wifi_status_after_disconnect_says_not_connected(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net secret123", "wifi.disconnect", "wifi.status")
    assert "wifi: disconnected" in out.stdout, out.stdout


def test_wifi_wrong_password_fails_fast_with_a_hint(app_exe, wifi_module):
    start = time.monotonic()
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net wrongpass")
    assert out.returncode != 0, out.stdout
    assert "wrong password" in out.stdout, out.stdout
    assert time.monotonic() - start < 15, "should not wait for the connect timeout"
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net secret123")
    assert out.returncode == 0 and "Connected to 'vucx-net'" in out.stdout, out.stdout

def test_at_trace_hides_wifi_password(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "app.log.at.on", "wifi.connect vucx-net secret123", "app.log.at.off")
    assert "AT+UWSSW=" in out.stdout, out.stdout
    assert "secret123" not in out.stdout and '"****"' in out.stdout, out.stdout


def test_wifi_survey_gives_a_verdict(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.connect vucx-net secret123", "wifi.survey 2 example.com")
    assert "Signal:" in out.stdout and "Stability:" in out.stdout, out.stdout + str(wifi_module.log)
    assert re.search(r"^Verdict:\s+(EXCELLENT|GOOD|FAIR|POOR) - ", out.stdout, re.MULTILINE), out.stdout


def test_socket_open_connect_list_close(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "sock.open tcp", "sock.connect 0 example.com 80", "sock.list",
               "sock.close 0")
    log = wifi_module.log
    assert any(c.startswith("AT+USOCR=") for c in log), log
    assert any(c.startswith("AT+USOC=") for c in log), log
    assert any(c.startswith("AT+USOCL=") for c in log), log
    assert out.returncode == 0, out.stdout + str(log)


def test_socket_list_skips_the_stale_entry_of_nora_w36_3_6(app_exe, wifi_module):
    # NORA-W36 3.6.0 can keep listing "+USOST:0,0,0" (protocol 0) after a socket closed
    wifi_module.commands["AT+USOST?"] = ["+USOST:0,6,2", "+USOST:0,0,0", "OK"]
    out = _run(app_exe, wifi_module.port, "sock.list", "conn.status")
    assert "AT+USOST?" in wifi_module.log, wifi_module.log
    assert "1 socket(s)" in out.stdout and "UDP" not in out.stdout, out.stdout
    assert "sock 0  udp" not in out.stdout, out.stdout


def test_wifi_ap_enable_status_disable_on_the_virtual_module(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.ap.enable vucxap secret123 11",
               "wifi.ap.status", "wifi.ap.disable")
    assert out.returncode == 0, out.stdout + str(wifi_module.log)
    assert "Access point enabled: ssid='vucxap' channel=11 WPA2" in out.stdout, out.stdout
    assert "ssid=vucxap channel=6" in out.stdout, out.stdout
    assert "ip=192.168.0.1" in out.stdout and "subnet=255.255.255.0" in out.stdout, out.stdout
    assert "station AA:BB:CC:DD:EE:01" in out.stdout and "1 station(s)" in out.stdout, out.stdout
    assert "Access point disabled" in out.stdout, out.stdout
    assert any(c.startswith("AT+UWAPA") for c in wifi_module.log), wifi_module.log
    assert any(c.startswith("AT+UWAPD") for c in wifi_module.log), wifi_module.log


def test_wifi_ap_hidden_sets_the_hidden_ssid_flag_and_shows_it(app_exe, wifi_module):
    wifi_module.commands["AT+UWAPCP?"] = ['+UWAPCP:"vucx,ap",6,1', "OK"]
    out = _run(app_exe, wifi_module.port, "wifi.ap.enable vucxap secret123 6 hidden", "wifi.ap.status")
    assert out.returncode == 0, out.stdout + str(wifi_module.log)
    assert 'AT+UWAPCP="vucxap",6,1' in wifi_module.log, wifi_module.log
    assert "WPA2, hidden (not in beacons" in out.stdout and "H:true" in out.stdout, out.stdout
    assert "channel=6 hidden" in out.stdout, out.stdout


def test_wifi_ap_status_shows_no_hidden_flag_on_firmware_before_3_6(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.ap.status")      # the profile answers +UWAPCP:"vucxap",6
    assert out.returncode == 0, out.stdout
    assert re.search(r"^ssid=vucxap channel=6$", out.stdout, re.M), out.stdout


def test_wifi_ap_hidden_on_firmware_before_3_6(app_exe, wifi_module):
    wifi_module.commands['AT+UWAPCP="vucxap",6,1'] = ["ERROR"]
    out = _run(app_exe, wifi_module.port, "wifi.ap.enable vucxap secret123 6 hidden")
    assert out.returncode == 1, out.stdout
    assert "cannot hide the SSID (needs firmware 3.6.0 or later)" in out.stdout, out.stdout
    assert "AT+UWAPA" not in wifi_module.log, wifi_module.log


def test_wifi_ap_disconnects_a_busy_station_and_tries_again(app_exe, wifi_module):
    wifi_module.commands["AT+UWAPA"] = ["ERROR"]
    out = _run(app_exe, wifi_module.port, "wifi.ap.enable vucxap secret123 6")
    assert out.returncode == 1, out.stdout
    assert "the Wi-Fi station is busy, disconnecting it" in out.stdout, out.stdout
    assert "ERROR: failed to activate AP" in out.stdout, out.stdout
    assert wifi_module.log.count("AT+UWAPA") >= 2 and "AT+UWSDC" in wifi_module.log, wifi_module.log


@pytest.mark.parametrize("args", ["wifi.ap.enable vucxap secret123 6 shown", "wifi.ap.enable a b c d e"])
def test_wifi_ap_enable_usage(app_exe, wifi_module, args):
    out = _run(app_exe, wifi_module.port, args)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(c.startswith("AT+UWAP") for c in wifi_module.log), wifi_module.log


def test_wifi_ap_refuses_a_short_password_before_touching_the_module(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "wifi.ap.enable vucxap short")
    assert out.returncode == 1, out.stdout
    assert "password must be at least 8 characters" in out.stdout, out.stdout
    assert not any(c.startswith("AT+UWAP") for c in wifi_module.log), wifi_module.log


@pytest.mark.parametrize("channel", ["0", "14", "six"])
def test_wifi_ap_rejects_a_bad_channel(app_exe, wifi_module, channel):
    out = _run(app_exe, wifi_module.port, f"wifi.ap.enable vucxap secret123 {channel}")
    assert out.returncode != 0, out.stdout
    assert "wifi.ap.enable" in out.stdout, out.stdout   # usage
    assert not any(c.startswith("AT+UWAPA") for c in wifi_module.log), wifi_module.log


def test_net_dns_resolves(app_exe, wifi_module):
    out = _run(app_exe, wifi_module.port, "net.dns example.com")
    assert "93.184.216.34" in out.stdout, out.stdout + str(wifi_module.log)


# Whole command groups against a module that answers OK to what it does not know: no crash, no hang.
SCENARIOS = {
    "dev": ["dev.info", "dev.caps", "dev.status", "dev.uptime", "dev.stack", "dev.crash", "dev.diagnose example.com"],
    "wifi": ["wifi.scan", "wifi.connect 1 secret123", "wifi.status", "wifi.rssi 2 0", "wifi.ip",
             "wifi.ip 192.168.1.50 255.255.255.0 192.168.1.1 8.8.8.8", "wifi.ip dhcp", "wifi.roaming",
             "wifi.roaming on", "wifi.regdomain", "wifi.ap.enable vucxap secret123 6", "wifi.ap.status",
             "wifi.ap.disable", "wifi.eap net ca cert key me", "wifi.peap net user pw ca", "wifi.disconnect"],
    "net": ["net.ping example.com 2", "net.ntp status", "net.ntp server 0 pool.ntp.org", "net.ntp on",
            "net.ntp off", "net.iperf server tcp", "net.iperf stop", "net.iperf client 192.168.1.10 udp 1",
            "http.get http://example.com 50", "http.post http://example.com/p a=1", "wifi.portal check"],
    "sock": ["sock.open tcp", "sock.connect 0 example.com 80", "sock.send 0 hello", "sock.read 0 64 1",
             "sock.list", "sock.close 0", "sock.open udp", "sock.bind 0 5000",
             "sock.sendto 0 192.168.1.10 5000 hi", "sock.recvfrom 0 64 1", "sock.mcast 0 join 224.0.0.251",
             "sock.mcast 0 join ff02::fb", "sock.mcast 0 leave 224.0.0.251", "sock.listen 0 8000",
             "sock.accept 1", "sock.tls 0 ca", "sock.close all"],
    "mdns": ["mdns.status", "mdns.hostname", "mdns.hostname vucx", "mdns.on", "mdns.on vucx 2",
             "mdns.add _http._tcp 80 \"vucx dashboard\" path=/ fw=3.5.0", "mdns.add _matterc._udp 5540 VP=65521+32769",
             "mdns.txt 0 CM 1", "mdns.txt 0 remove CM", "mdns.txt 0 clear", "mdns.status", "mdns.remove 0",
             "mdns.remove all", "mdns.off"],
    "mqtt": ["mqtt.connect broker.local 1883", "mqtt.subscribe a/# 1", "mqtt.publish a/b hello",
             "mqtt.read 1", "mqtt.unsubscribe a/#", "mqtt.disconnect"],
    "cert": ["cert.list", "cert.info myca"],
    "bt": ["bt.scan", "bt.scan full", "bt.connect 1", "bt.list", "bt.pairing on", "bt.iocap yesno",
           "bt.security sc", "bt.defaults secure", "bt.defaults", "bt.autoconfirm off", "bt.confirm yes",
           "bt.passkey 123456", "bt.bonds", "bt.unbond all", "bt.profile.add vucx C0:FF:EE:00:11:22",
           "bt.profile.list", "bt.profile.connect vucx", "bt.profile.auto", "bt.disconnect 0",
           "bt.adv", "bt.adv 0B16F6FF000F001234567800", "bt.adv 02010605094E4F5241 broadcast",
           "bt.adv interval 100 200", "bt.adv on", "bt.adv off"],
    "gatt-client": ["bt.connect C0:FF:EE:00:11:22", "gatt.services 0", "gatt.chars 0", "gatt.read 0 18",
                    "gatt.write 0 18 0102", "gatt.write 0 18 text:hi norsp", "gatt.writelong 0 18 0102030405",
                    "gatt.subscribe 0 18 notify", "gatt.listen", "gatt.listen 1", "gatt.listen off",
                    "gatt.client.hrs 0", "gatt.client.cts 0", "gatt.client.ess 0", "gatt.client.lns 0",
                    "gatt.client.aio 0", "gatt.client.bas 0", "gatt.client.dis 0", "gatt.client.ras 0",
                    "gatt.client.nus 0", "gatt.client.sps 0", "gatt.client.witmotion 0", "gatt.client.wps 0",
                    "gatt.wps 0 status", "gatt.send 0 nus hello", "gatt.sps.credits 0 10"],
    "gatt-server": ["gatt.server.hrs", "gatt.server.cts", "gatt.server.ess", "gatt.server.lns",
                    "gatt.server.aio", "gatt.server.bas", "gatt.server.ras", "gatt.server.nus",
                    "gatt.server.sps", "gatt.server.wps", "gatt.server.list", "gatt.server.set hrs.measurement 0048",
                    "gatt.server.notify 0 hrs.measurement 0048", "gatt.server.indicate 0 hrs.measurement 0048",
                    "gatt.server.demo 0 hrs 1", "gatt.server.hostchar 180F 2A19 12",
                    "gatt.server.readresp 0 01", "gatt.server.writeresp 0", "gatt.server.error 0 read 2",
                    "gatt.server.servicechanged 0 1 100"],
    "hid": ["hid.setup", "hid.status", "hid.key a ctrl shift", "hid.text Hello", "hid.mouse 10 -5 1",
            "hid.click left double", "hid.media volup", "hid.client 0", "hid.client off"],
    "web": ["web.status", "web.start 8080 tok", "web.status", "web.stop"],
    "ancs": ["ancs.on", "ancs.sub 0", "ancs.list", "ancs.show 42", "ancs.action 42 pos", "ancs.off"],
    "notify": ["notify.on", "notify.list", "notify.action 1 dismiss", "notify.off"],
    "coap": ["coap.get 192.168.1.10 5683 temp"],
    "time": ["app.time", "app.time sync module", "app.time push", "app.time set 2026-10-27T12:00:00"],
    "cert-more": ["cert.remove myca"],
}


@pytest.fixture
def nora():
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("nora-w36.yaml")
    module.start()
    yield module
    module.stop()


def test_example_runs_a_module_only_dangerous_command_on_the_virtual_module(app_exe, nora, tmp_path):
    out = _run(app_exe, nora.port, "examples dev 2", cwd=tmp_path)
    assert out.returncode == 0, out.stdout
    assert "module reset to factory settings and rebooted" in out.stdout, out.stdout
    assert "AT+USYFR" in nora.log, nora.log[-10:]


@pytest.mark.parametrize("group", SCENARIOS)
def test_command_group_runs_against_module(app_exe, nora, group):
    # net: three HTTP requests each wait 15 s for a response event the profile does not send
    out = _shell(app_exe, nora.port, SCENARIOS[group], timeout=90 if group == "net" else 30, log=nora.log)
    assert out.returncode in (0, 1), (f"rc={out.returncode}\n{out.stdout[-3000:]}\n{out.stderr[-2000:]}\n"
                                      f"last AT: {nora.log[-10:]}")
    assert len(nora.log) > 3, nora.log
    errors = [line for line in out.stdout.splitlines() if re.search(r"\bERROR\b|(?<!\b0 )\b[Ff]ailed\b", line)]
    assert not errors, "\n".join(errors) + f"\nlast AT: {nora.log[-10:]}"


def test_gatt_decoders_print_fixed_point_values(app_exe, tmp_path):
    """ESS, LNS and WitMotion values are decoded without floating point (no %f on STM32), negatives included."""
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    wit = "5561" + "0040" + "00C0" + "0008" + "0000" + "0100" + "FFFF" + "0040" + "0080" + "0000"
    profile = tmp_path / "decoders.yaml"
    profile.write_text(
        "include: [nora-w36.yaml]\n"
        "peer:\n"
        "  start: 100\n"
        "  services:\n"
        '    - {uuid: "181A", chars: [["2A6E", R, "E6FB"], ["2A6F", R, "9411"]]}\n'
        '    - {uuid: "1819", chars: [["2A67", R, "040040253321805B40F8"]]}\n'   # flags 4, 55.7, -13.0
        f'    - {{uuid: "FFE5", chars: [["FFE4", R, "{wit}"]]}}\n', encoding="utf-8")
    module = Vucx(str(profile))
    module.start()
    try:
        out = _shell(app_exe, module.port, ["bt.connect C0:FF:EE:00:11:22", "gatt.client.ess 0", "gatt.client.lns 0",
                                            "gatt.client.witmotion 0"], log=module.log)
    finally:
        module.stop()
    assert "[ESS] Temperature: -10.50 C" in out.stdout, out.stdout[-3000:]
    assert "[ESS] Humidity: 45.00 %" in out.stdout, out.stdout[-3000:]
    assert "[LNS] lat=55.7000000 lon=-13.0000000 (flags 0x0004)" in out.stdout, out.stdout[-3000:]
    assert re.search(r"\[WIT\] acc +8\.000 +-8\.000 +1\.000 g  gyro +0\.00 +0\.06 +-0\.06 dps  "
                     r"roll +90\.00 pitch -180\.00 yaw +0\.00 deg", out.stdout), out.stdout[-3000:]


def test_mdns_service_with_txt_records(app_exe, nora):
    out = _shell(app_exe, nora.port, ["mdns.on nora 2", "mdns.add _http._tcp 80 \"vucx dashboard\" path=/ fw=3.5.0",
                                      "mdns.status", "mdns.txt 0 remove fw", "mdns.remove all", "mdns.off"],
                 log=nora.log)
    assert out.returncode == 0, out.stdout + out.stderr
    log = nora.log
    assert 'AT+UMDHN="nora"' in log and "AT+UMDE=1" in log and "AT+UMDE=0" in log, log
    assert 'AT+UMDSA="_http",0,80,"vucx dashboard"' in log, log
    assert 'AT+UMDTRA=0,"path","/"' in log and 'AT+UMDTRA=0,"fw","3.5.0"' in log, log
    assert 'AT+UMDTRR=0,"fw"' in log and "AT+UMDSR=0" in log, log
    assert "mDNS up: vucx.local" in out.stdout, out.stdout          # the profile's +UEMDU and host name
    assert "Service 0 added: vucx dashboard._http._tcp port 80" in out.stdout, out.stdout
    assert re.search(r"^ 0  vucx dashboard\._http\._tcp port 80\n      path=/$", out.stdout, re.M), out.stdout
    assert "1 service(s) removed" in out.stdout and "mDNS responder off" in out.stdout, out.stdout


def test_mdns_usage_errors_send_nothing(app_exe, nora):
    for bad in ("mdns.add http 80", "mdns.add _http._tcp 0", "mdns.add _http._tcp 80 inst =novalue",
                "mdns.txt 0", "mdns.remove x", "mdns.on 1 2 3"):
        out = _run(app_exe, nora.port, bad)
        assert out.returncode != 0 and "usage:" in out.stdout.lower(), (bad, out.stdout)
    assert not any(c.startswith("AT+UMD") for c in nora.log), nora.log


def _nora_with(urcs=None, **commands):
    from harness.vucx import Vucx, load

    profile = load("nora-w36.yaml")
    profile["commands"].update(commands)
    profile["urcs"].update(urcs or {})
    module = Vucx(profile)
    module.start()
    return module


def test_mdns_name_conflict_is_reported(app_exe):
    pytest.importorskip("yaml")
    module = _nora_with(urcs={"AT+UMDE=1": ["+UEMDU", '+UEMDCD:0,"nora","nora-2"']})
    try:
        out = _shell(app_exe, module.port, ["mdns.on nora 2", "mdns.status"], log=module.log)
    finally:
        module.stop()
    assert out.returncode == 0, out.stdout + out.stderr
    assert "Name conflict:  host name 'nora' was in use, renamed to 'nora-2'" in out.stdout, out.stdout
    assert "mDNS up: vucx.local" in out.stdout, out.stdout     # the client still gets every other URC


def test_http_tls_options(app_exe, nora):
    out = _shell(app_exe, nora.port, ["http.get https://srv.local/x 10 ca=myca",
                                      "http.post https://srv.local/p t=1 ca=myca cert=dev key=devkey",
                                      "http.post https://srv.local/p key=v", "http.get https://srv.local/x 10"],
                 timeout=90, log=nora.log)
    tls = [c for c in nora.log if c.startswith("AT+UHTCTLS=")]
    assert tls == ['AT+UHTCTLS=0,3,"myca"',     'AT+UHTCTLS=0,3,"myca","dev","devkey"', "AT+UHTCTLS=0,1",
                       "AT+UHTCTLS=0,1"], tls       # a body like key=v stays the body; options never carry over
    for bad in ("http.get https://srv.local/x cert=dev key=devkey", "http.get https://srv.local/x key=k",
                "http.post https://srv.local/p t=1 ca="):
        out = _run(app_exe, nora.port, bad)
        assert out.returncode != 0 and "usage:" in out.stdout.lower(), (bad, out.stdout)


def test_mqtt_last_will_is_set_and_cleared(app_exe, nora):
    out = _shell(app_exe, nora.port, ["mqtt.will dev/status offline qos=1 retain", "mqtt.will off",
                                      "mqtt.will dev/status", "mqtt.will a b qos=3", "mqtt.will"], log=nora.log)
    wills = [c for c in nora.log if c.startswith("AT+UMQLWT=")]
    assert wills == ['AT+UMQLWT=0,"dev/status","offline",1,1', 'AT+UMQLWT=0,"",""', "AT+UMQLWT=0"], wills
    assert "last will set" in out.stdout and "last will cleared" in out.stdout, out.stdout
    assert out.stdout.lower().count("usage:") == 2, out.stdout


def test_light_sleep_on_nora_w36_needs_bluetooth_off(app_exe, nora):
    out = _run(app_exe, nora.port, "dev.power sleep")
    assert out.returncode != 0 and "needs Bluetooth off" in out.stdout, out.stdout
    assert "AT+UPMS" not in nora.log, nora.log
    module = _nora_with(**{"AT+UBTM?": ["+UBTM:0", "OK"]})
    try:
        out = _run(app_exe, module.port, "dev.power sleep")
    finally:
        module.stop()
    assert out.returncode == 0 and "Wi-Fi links stay up" in out.stdout, out.stdout
    assert "AT+UPMS" in module.log, module.log


def test_sock_mcast_expands_ipv6_and_rejects_unicast(app_exe, nora):
    out = _shell(app_exe, nora.port, ["sock.open udp", "sock.bind 0 5353", "sock.mcast 0 join 224.0.0.251",
                                      "sock.mcast 0 join ff02::fb", "sock.mcast 0 leave ff02::fb",
                                      "sock.mcast 0 join 192.168.1.1", "sock.close 0"], log=nora.log)
    log = nora.log
    assert "AT+USOMG=0,1,224.0.0.251" in log, log
    assert "AT+USOMG=0,1,[ff02:0000:0000:0000:0000:0000:0000:00fb]" in log, log
    assert "AT+USOMG=0,0,[ff02:0000:0000:0000:0000:0000:0000:00fb]" in log, log
    assert not any("192.168.1.1" in c for c in log), log
    assert "socket 0 joined ff02::fb" in out.stdout and "is not a multicast group" in out.stdout, out.stdout


def test_sock_close_all_is_not_taken_for_the_current_socket(app_exe, nora):
    """With a socket open, "all" is the word alternative of "[handle] | all", not text after the current handle."""
    out = _shell(app_exe, nora.port, ["sock.open tcp", "sock.close all"], log=nora.log)
    assert out.returncode == 0 and "usage:" not in out.stdout, out.stdout
    assert "closed 1 socket(s)" in out.stdout and "AT+USOCL=0" in nora.log, (out.stdout, nora.log)

def test_bt_adv_shows_sets_and_validates(app_exe, nora):
    out = _shell(app_exe, nora.port, ["bt.adv", "bt.adv 0B16F6FF000F001234567800",
                                      "bt.adv 02010605094E4F5241 broadcast", "bt.adv interval 100 200",
                                      "bt.adv 0B16F6FF", "bt.adv 0102", "bt.adv on", "bt.adv off"], log=nora.log)
    log = nora.log
    assert "AT+UBTADL=0B16F6FF000F001234567800" in log, log
    assert "AT+UBTADL=02010605094E4F5241,2" in log, log
    assert "AT+UBTALS=160,320" in log and "AT+UBTAL" in log and "AT+UBTALD" in log, log
    assert not any(c in ("AT+UBTADL=0B16F6FF", "AT+UBTADL=0102") for c in log), log
    assert "Interval:      100-150 ms" in out.stdout and "Type:          connectable" in out.stdout, out.stdout
    assert "0B16F6FF000F001234567800 (12 bytes)" in out.stdout, out.stdout
    assert "runs past the data" in out.stdout, out.stdout
    assert "advertising interval 100-200 ms" in out.stdout, out.stdout


def test_cert_upload_list_and_info(app_exe, nora, tmp_path):
    import base64

    pem = tmp_path / "myca.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\n" + base64.b64encode(bytes(range(48))).decode() +
                   "\n-----END CERTIFICATE-----\n")
    out = _shell(app_exe, nora.port, [f"cert.upload ca {pem} myca", "cert.list", "cert.info myca",
                                      "cert.info nosuch", f"cert.upload key {pem} k pw"], log=nora.log)
    assert out.returncode in (0, 1), out.stdout + out.stderr
    assert "myca" in out.stdout and "sha256:" in out.stdout and "1024 bytes" in out.stdout


def _nmea(body):
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}\r\n"


NMEA = "".join(_nmea(s) for s in (
    "GNRMC,123519.00,A,5546.1234,N,01301.5678,E,0.10,45.0,271026,,,A",
    "GNGGA,123519.00,5546.1234,N,01301.5678,E,1,08,0.9,45.0,M,40.0,M,,",
    "GNGSA,A,3,01,02,03,04,05,06,07,08,,,,,1.5,0.9,1.2",
    "GPGSV,2,1,08,01,45,090,40,02,30,180,35,03,60,270,42,04,15,045,20",
    "GPGSV,2,2,08,05,50,120,38,06,25,200,30,07,70,300,45,08,10,010,15",
    "GNVTG,45.0,T,,M,0.10,N,0.19,K,A",
    "GNGLL,5546.1234,N,01301.5678,E,123519.00,A,A",
))


def _wit(kind, *values):
    import struct

    frame = bytes([0x55, kind]) + struct.pack("<4h", *values)
    return frame + bytes([sum(frame) & 0xFF])


def _shell(exe, port, commands, timeout=30, log=None):
    try:
        return subprocess.run([str(exe), port, "--shell"], input="\n".join(commands) + "\n",
                              capture_output=True, text=True, timeout=timeout, errors="replace", cwd=_CWD)
    except subprocess.TimeoutExpired as e:
        text = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        pytest.fail(f"hung after {timeout} s:\n{text[-3000:]}\nlast AT: {(log or [])[-15:]}")


def test_gnss_commands_on_a_virtual_receiver(app_exe, nora, tmp_path):
    from harness.vucx import Feeder

    gnss = Feeder(NMEA, 0.2)
    port = gnss.start()
    try:
        out = _shell(app_exe, nora.port, [
            f"gnss.open {port} 9600", "gnss.status", "gnss.sats", "gnss.watch 2",
            f"gnss.log {tmp_path / 'g.nmea'}", "gnss.status", "gnss.log off", "gnss.send $PUBX,00",
            "gnss.send b5 62 06 04", "gnss.send ubx 06 08 e8030100", "gnss.restart cold", "gnss.rate 5",
            "gnss.bridge status", "gnss.bridge tcps 2947", "gnss.bridge status", "gnss.bridge off",
            "gnss.bridge udpc 192.168.1.10 10110", "gnss.bridge off", "gnss.bridge ble nus", "gnss.bridge off",
            "gnss.close", "gnss.status"])
    finally:
        gnss.stop()
    assert out.returncode in (0, 1), out.stdout[-3000:]
    assert "5546" in out.stdout or "55.7" in out.stdout, out.stdout[-3000:]


def test_gnss_runs_several_bridges_at_once(app_exe, nora):
    """Up to 4 bridges side by side on one receiver, numbered, stopped one by one; a fifth is refused. The old names
    tcp and udp still work as tcps and udpc."""
    from harness.vucx import Feeder

    gnss = Feeder(NMEA, 0.2)
    port = gnss.start()
    try:
        out = _shell(app_exe, nora.port, [
            f"gnss.open {port} 9600", "gnss.bridge tcps 2947", "gnss.bridge udp 192.168.1.10 10110",
            "gnss.bridge ble nus", "gnss.bridge status", "gnss.bridge off 2", "gnss.bridge status",
            "gnss.bridge udps 9000", "gnss.bridge tcp 2948", "bridge.list", "gnss.status",
            "gnss.bridge udps 9001"])
    finally:
        gnss.stop()
    text = out.stdout
    assert out.returncode == 1, text[-3000:]
    for n, kind in ((1, "TCP server port 2947"), (2, "UDP port 10110"), (3, "BLE Nordic UART")):
        assert f"bridge {n}: {kind}" in text, text[-3000:]
    assert "bridge 2 stopped" in text, text[-3000:]
    after_off = text.split("bridge 2 stopped", 1)[1]
    first_status = after_off.split("bridge 3: BLE", 1)[0]
    assert "bridge 2:" not in first_status, text[-3000:]
    assert "bridge 2: UDP port 0" in after_off and "bridge 4: TCP server port 2948" in after_off, text[-3000:]
    assert "4 bridges are already running on the gnss (gnss.bridge off <n> first)" in text, text[-3000:]
    assert text.count("bridge 1: TCP server port 2947") >= 4, text[-3000:]   # status twice, bridge.list, gnss.status


def test_ntrip_bridge_checks_every_correction_frame(app_exe, nora):
    """The profile's caster sends RTCM, SPARTN (CRC-8/16/24/32, encrypted, 32-bit time tag) and UBX frames, junk
    and one RTCM frame with a broken CRC; gnss.bridge status counts good and bad frames of each kind."""
    from harness.vucx import Feeder

    gnss = Feeder(NMEA, 0.2)
    port = gnss.start()
    try:
        out = _shell(app_exe, nora.port, [
            f"gnss.open {port} 9600", "gnss.bridge ntrip caster.local 2101 MP", "gnss.watch 3",
            "gnss.bridge status", "gnss.bridge off"], log=nora.log)
    finally:
        gnss.stop()
    text = out.stdout
    assert re.search(r"\(RTCM 2 \(1 bad\), SPARTN 4, UBX 1, \d+ bytes outside frames\)", text), text[-3000:]


def _pointperfect(app_exe, *steps, urcs=None, **answers):
    """Runs the steps on a receiver next to a NORA-W36 whose broker hands out one SPARTN frame per poll. A step
    is its commands and what the module's AT log must show before the next step starts (None: nothing to wait
    for). Returns the output, the exit code and the AT log."""
    from harness import corrections
    from harness.vucx import Feeder

    frame = corrections.spartn(1, bytes(range(40))).decode("latin-1")
    answers.setdefault("AT+UMQRB=*", [['+UMQRB:0,"/pp/ip/eu"\x01' + frame, "OK"], ["ERROR"]])
    module = _nora_with(urcs=urcs, **answers)
    gnss = Feeder(NMEA, 0.2)
    proc = subprocess.Popen([str(app_exe), module.port, "--shell"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace", cwd=_CWD)
    try:
        proc.stdin.write(f"gnss.open {gnss.start()} 9600\n")
        for commands, seen in steps:
            proc.stdin.write("\n".join(commands) + "\n")
            proc.stdin.flush()
            deadline = time.time() + 30
            while seen is not None and not seen(list(module.log)):
                assert time.time() < deadline, "\n".join(c for c in module.log if "UMQ" in c)
                time.sleep(0.05)
        out, _ = proc.communicate(timeout=30)
    finally:
        proc.kill()
        gnss.stop()
        module.stop()
    return out, proc.returncode, module.log


def _count(prefix, n):
    return lambda log: sum(cmd.startswith(prefix) for cmd in log) >= n


def test_pointperfect_bridge_feeds_mqtt_corrections_to_the_receiver(app_exe):
    """gnss.bridge pointperfect: MQTT over TLS with the thing's certificate, key and CA, the key topic and the
    region's correction topic subscribed, every message checked and passed to the receiver; the module's one MQTT
    connection carries one such bridge."""
    pytest.importorskip("yaml")
    text, _, log = _pointperfect(
        app_exe, (["gnss.bridge pointperfect thing-1 us"], _count("AT+UMQRB=", 2)),   # a message, then none left
        (["gnss.bridge status", "gnss.bridge pointperfect thing-2", "gnss.bridge off", "gnss.bridge status"], None))
    assert "MQTT pp.services.u-blox.com:8883 as thing-1, messages on /pp/ubx/0236/ip /pp/ip/us go to the receiver" \
        in text, text[-3000:]
    assert "MQTT pp.services.u-blox.com:8883, connected, 1 messages (50 bytes) to the receiver (SPARTN 1)" in text, \
        text[-3000:]
    assert "ERROR: an MQTT bridge is already running (the module has one MQTT connection)" in text, text[-3000:]
    assert "bridge: off" in text.split("bridge stopped")[-1], text[-3000:]
    assert 'AT+UMQCP=0,"pp.services.u-blox.com",8883,"thing-1"' in log, log
    assert any(cmd.startswith("AT+UMQTLS=0,") and cmd.endswith('"pointperfect-ca","pointperfect","pointperfect-key"')
               for cmd in log), log
    assert [cmd for cmd in log if cmd.startswith("AT+UMQS=")] == ['AT+UMQS=0,0,"/pp/ubx/0236/ip",1',
                                                                 'AT+UMQS=0,0,"/pp/ip/us",1'], log
    assert log.index("AT+UMQDC=0") > log.index('AT+UMQS=0,0,"/pp/ip/us",1'), log   # stopped: the broker is left


@pytest.mark.parametrize("answers, urcs, message", [
    ({"AT+UMQTLS=*": ["ERROR"]}, None,
     "ERROR: cannot set up MQTT over TLS (upload thing, thing-key and thing-ca with cert.upload)"),
    ({"AT+UMQC=*": ["ERROR"]}, None, "ERROR: no MQTT connection to pp.services.u-blox.com:8883"),
    ({}, {"AT+UMQS=*": []}, "ERROR: cannot subscribe to /pp/ubx/0236/ip"),
])
def test_pointperfect_bridge_says_what_failed(app_exe, answers, urcs, message):
    """Certificates missing on the module, a broker that refuses and a topic the thing may not have: each ends
    the command with its own hint and leaves no bridge and no MQTT connection behind."""
    pytest.importorskip("yaml")
    text, _, log = _pointperfect(app_exe, (["gnss.bridge pointperfect client eu thing", "gnss.bridge status"], None),
                                 urcs=urcs, **answers)
    assert message in text and "bridge: off" in text, text[-3000:]
    assert ("AT+UMQDC=0" in log) == ("TLS" not in message), log   # connected or connecting: disconnect


def test_pointperfect_bridge_reconnects_after_the_broker_drops_it(app_exe):
    """The broker closes the connection: the bridge says so, shows 'reconnecting', connects and subscribes again
    by itself and corrections flow as before."""
    pytest.importorskip("yaml")
    text, _, log = _pointperfect(
        app_exe, (["gnss.bridge pointperfect thing-1"], _count("AT+UMQRB=", 2)),
        (["gnss.bridge status"], _count("AT+UMQRB=", 4)),          # dropped after the first read; read again
        (["gnss.bridge status", "gnss.bridge off"], None),
        urcs={"AT+UMQRB=*": {"after": 0.3, "lines": ["+UEMQDC:0,0"], "times": 1}})
    lost = text.index("gnss bridge: MQTT connection to pp.services.u-blox.com lost, reconnecting")
    again = text.index("gnss bridge: MQTT reconnected to pp.services.u-blox.com")
    assert lost < again, text[-3000:]
    assert "MQTT pp.services.u-blox.com:8883, connected, 2 messages (100 bytes)" in text[again:], text[-3000:]
    assert sum(cmd.startswith("AT+UMQC=") for cmd in log) == 2, log
    assert sum(cmd.startswith("AT+UMQS=") for cmd in log) == 4, log


@pytest.mark.parametrize("command", ["gnss.bridge pointperfect", "gnss.bridge pointperfect thing mars",
                                     "gnss.bridge pointperfect thing eu bad/cert", "gnss.bridge pointperfect th;ng"])
def test_pointperfect_bridge_refuses_bad_arguments(app_exe, command):
    pytest.importorskip("yaml")
    text, code, log = _pointperfect(app_exe, ([command], None))
    assert code == 1 and "usage: gnss.bridge" in text.lower(), text[-3000:]
    assert not any(cmd.startswith("AT+UMQ") for cmd in log), log


def test_hw_bridges_share_the_stream_until_the_last_one_stops(app_exe, nora):
    """hw.bridge keeps its stream while one bridge is left; only one BLE bridge per stream."""
    out = _shell(app_exe, nora.port, [
        "hw.bridge udps 7000", "hw.bridge ble nus", "hw.bridge status", "hw.bridge off 1", "hw.bridge status",
        "hw.bridge off", "hw.bridge status", "hw.bridge tcps", "hw.bridge ble nus", "hw.bridge ble sps"])
    text = out.stdout
    assert out.returncode == 1, text[-3000:]
    assert "bridge 1: UDP port 0" in text and "bridge 2: BLE Nordic UART" in text, text[-3000:]
    assert "bridge 1 stopped" in text and "bridge 2 stopped" not in text, text[-3000:]
    assert text.count("bridge: off") == 1, text[-3000:]
    assert "ERROR: a BLE bridge is already running on the hw" in text, text[-3000:]


def test_hw_bridge_answers_command_lines_from_a_udp_peer(app_exe):
    """Lines from a UDP peer run as hw commands, each answered with OK/ERR to the sender; a write that changes a
    pin is also reported as an EVT line; a line that fills the 200-byte buffer is dropped without an answer."""
    pytest.importorskip("yaml")
    from harness.vucx import Vucx, load

    profile = load("nora-w36.yaml")
    profile["sockets"]["bursts"] = {7000: ["gpio.write 3 1\r\ngpio.read 3\nnope\ngpio.read\n" + "x" * 200 + "\n\n"]}
    module = Vucx(profile)
    module.start()
    try:
        _shell(app_exe, module.port, ["hw.bridge udps 7000", "app.wait 1500", "hw.bridge off"], log=module.log)
        text = b"".join(data for command, data in module.payloads if command.startswith("AT+USOSTB=")).decode()
    finally:
        module.stop()
    assert "OK " in text and "EVT gpio 3 1\n" in text, text
    assert "ERR unknown command 'nope'\n" in text and "ERR usage: gpio.read <pin>\n" in text, text
    assert "x" * 20 not in text and text.count("\n") == 5, text


def test_demo_tour_ranges_a_tag_and_ends_with_a_ble_link(app_exe, tmp_path):
    """demo runs the tour on a virtual ALMA-W1; the finder case shows Channel Sounding and leaves its link up, so
    the Connections view still has a BLE node when the demo ends."""
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx("alma-w1-thread.yaml")
    try:
        out = _run(app_exe, module.start(), "demo", "bt.list", timeout=400, cwd=tmp_path)
    finally:
        module.stop()
    m = re.search(r"demo: \d+ use cases, (\d+) of (\d+) examples ran to the end", out.stdout)
    assert m and m.group(1) == m.group(2), out.stdout[-3000:]
    assert "=== finder (4) ===" in out.stdout, out.stdout[-3000:]
    # the Matter node is commissioned over Bluetooth LE on the Thread module too, when the plug-in is built
    plugin = Path(app_exe).parent / ("ucxmatter.dll" if os.name == "nt" else "libucxmatter.so")
    assert ("=== matter (5) ===" if plugin.exists() else "=== matter: skipped") in out.stdout, out.stdout[-3000:]
    assert re.search(r"readings, [\d.]+\.\.[\d.]+ m", out.stdout), out.stdout[-3000:]
    assert "[trigger] near: fired by hand -> hw.led on" in out.stdout, out.stdout[-3000:]
    assert "> bt.bond 0" in out.stdout and "CS needs authentication" not in out.stdout   # comments are not echoed
    assert any(c.startswith("AT+UBTCSM=2") for c in module.log), module.log[-15:]
    assert re.search(r"^\d+ connection\(s\)", out.stdout.split("examples ran to the end")[-1], re.M), out.stdout[-800:]


@pytest.mark.parametrize("profile, gaps", [("nora-b26.yaml", "no Thread firmware"),
                                          ("nora-b26-thread.yaml", "has no Wi-Fi")])
def test_thread_gateway_shows_what_the_module_lacks(app_exe, profile, gaps):
    pytest.importorskip("yaml")
    from harness.vucx import Vucx

    module = Vucx(profile)
    try:
        out = _run(app_exe, module.start(), "usecase.check gateway")
    finally:
        module.stop()
    assert re.search(rf"^\s*\[gap\].*{gaps}", out.stdout, re.M), out.stdout


def test_cell_commands_on_a_virtual_modem(app_exe, nora):
    from harness.vucx import Vucx

    modem = Vucx("cell.yaml")
    port = modem.start()
    try:
        out = _shell(app_exe, nora.port, [
            f"cell.open {port}", "cell.status", "cell.at AT+CSQ", "cell.apn", "cell.apn internet ip",
            "cell.attach", "cell.attach on", "cell.ping example.com", "cell.bridge status", "cell.attach off",
            "cell.close", "cell.status"])
    finally:
        modem.stop()
    assert out.returncode in (0, 1), out.stdout[-3000:]
    assert any(c.startswith("AT+CSQ") for c in modem.log), modem.log


def test_cell_ping_summary_and_failures(app_exe, nora):
    from harness.vucx import Vucx

    lost = [f'+UUPING: {i},32,"quiet.example","45.79.112.203",115,-1' for i in range(1, 5)]
    for urc, want in ((None, r"^4 sent, 4 received, average 23 ms$"),
                      (lost, r"^ERROR: no reply from quiet\.example \(4 sent; the host may not answer ping\)$"),
                      (["+UUPINGER: 17"], r"^ERROR: ping failed, \+UUPINGER 17 \(no data context: cell\.attach on\)$")):
        modem = Vucx("cell.yaml")
        if urc is not None:
            modem.urcs["AT+UPING=*"] = urc
        port = modem.start()
        try:
            out = _shell(app_exe, nora.port, [f"cell.open {port}", "cell.ping quiet.example"], timeout=60)
        finally:
            modem.stop()
        text = re.sub(r"^(ucxapp> )+", "", out.stdout, flags=re.M)
        assert re.search(want, text, re.M), text[-2000:]


def test_cell_mqtt_by_the_modems_own_client(app_exe, nora):
    """cell.mqtt.*: the broker set and logged in to (AT+UMQTT, AT+UMQTTC=1), the text published as binary after the
    ">" prompt with its qos and retain (more than a command line holds), a result URC of 0 is a failure with the
    modem's reason, no publish before a login; with TLS the CA, client certificate and key imported (AT+USECMNG) into
    a security profile the login uses, port 8883 by default, and a key never printed."""
    from harness.vucx import Vucx

    ca, cert, key = "cellmqtt-ca.pem", "cellmqtt-c.pem", "cellmqtt-k.pem"   # short: a shell line is 255 characters
    pems = ((ca, "CERTIFICATE-----\nCA\n-----END CERTIFICATE"), (cert, "CERTIFICATE-----\nME\n-----END CERTIFICATE"),
            (key, "PRIVATE KEY-----\nSECRETKEY\n-----END PRIVATE KEY"))
    for p, body in pems:
        with open(os.path.join(_CWD, p), "w", newline="\n") as f:
            f.write(f"-----BEGIN {body}-----\n")
    keyed = open(os.path.join(_CWD, key), "rb").read()
    modem = Vucx("cell.yaml")
    modem.prompts += ["AT+UMQTTC=9,*", "AT+USECMNG=0,*"]
    modem.urcs.update({"AT+UMQTTC=0": ["+UUMQTTC: 0,1"], "AT+UMQTTC=1": ["+UUMQTTC: 1,1"],
                       "AT+UMQTTC=9,1,1,*": ["+UUMQTTC: 9,1"], "AT+UMQTTC=9,0,0,*": ["+UUMQTTC: 9,0"]})
    modem.commands["AT+UMQTTER"] = ["+UMQTTER: 13,0", "OK"]
    port = modem.start()
    long = "z" * 200   # more than the 100 bytes a command line held in hex mode
    try:
        out = _shell(app_exe, nora.port, [
            f"cell.open {port}", "cell.mqtt.publish a/b hi", "cell.mqtt.connect test.example 1884 id=node-1",
            'cell.mqtt.publish a/b qos=1 retain {"x":1} y', f"cell.mqtt.publish a/b qos=1 retain {long}",
            "cell.mqtt.publish a/b no", "cell.mqtt.disconnect",
            f"cell.mqtt.connect secure.example id=node-2 ca={ca} cert={cert}",
            f"cell.mqtt.connect secure.example id=node-2 ca={ca} cert={cert} key={key}", "cell.close"], timeout=60)
    finally:
        modem.stop()
        for p in (ca, cert, key):
            os.remove(os.path.join(_CWD, p))
    text = re.sub(r"^(ucxapp> )+", "", out.stdout, flags=re.M)
    assert "ERROR: not connected (cell.mqtt.connect first)" in text, text[-2000:]
    assert "Connected to test.example:1884 as node-1 over cellular\n" in text, text[-2000:]
    assert "Published 9 bytes on a/b" in text and "Published 200 bytes on a/b" in text, text[-2000:]
    assert "(+UMQTTER: 13,0)" in text, text[-2000:]
    assert 'AT+UMQTT=0,"node-1"' in modem.log and 'AT+UMQTT=2,"test.example",1884' in modem.log, modem.log
    assert ('AT+UMQTTC=9,1,1,"a/b",9', b'{"x":1} y') in modem.payloads, modem.payloads
    assert ('AT+UMQTTC=9,1,1,"a/b",200', long.encode()) in modem.payloads
    assert "AT+UMQTTC=0" in modem.log and "AT+UMQTT=11,0" in modem.log
    assert "ERROR: cert= and key= go together" in text
    assert "Connected to secure.example:8883 as node-2 over cellular (TLS)" in text, text[-2000:]
    assert (f'AT+USECMNG=0,2,"ucxapp-mqtt-key",{len(keyed)}', keyed) in modem.payloads
    for line in ('AT+USECPRF=0,0,1', 'AT+USECPRF=0,3,"ucxapp-mqtt-ca"', 'AT+USECPRF=0,5,"ucxapp-mqtt-cert"',
                 'AT+USECPRF=0,6,"ucxapp-mqtt-key"', 'AT+USECPRF=0,10,"secure.example"', "AT+UMQTT=11,1,0",
                 'AT+UMQTT=2,"secure.example",8883'):
        assert line in modem.log, (line, modem.log)
    assert "SECRETKEY" not in out.stdout + out.stderr


def test_cell_status_and_attach_on_a_denied_sara_r5(app_exe, nora):
    from harness.vucx import Vucx

    modem = Vucx("cell.yaml")
    # a real SARA-R5 names only the model in ATI; this SIM is refused (XPLR-IOT-1 eSIM not activated)
    modem.commands.update({
        "ATI": ["SARA-R510S-01B-00", "OK"],
        "AT+CEREG?": ["+CEREG: 0,3", "OK"],
        "AT+CREG?": ["+CREG: 0,0", "OK"],
        "AT+COPS?": ["+COPS: 0", "OK"],
        "AT+CGATT?": ["+CGATT: 0", "OK"],
        "AT+CEER": ['+CEER: "EMM cause",15,"No suitable cells in tracking area"', "OK"],
        "AT+CGPADDR*": ['+CGPADDR: 1,"0.0.0.0 0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0"', "OK"],
    })
    port = modem.start()
    try:
        out = _shell(app_exe, nora.port, [f"cell.open {port}", "cell.status", "cell.attach on"], log=modem.log)
    finally:
        modem.stop()
    assert "cellular module open on" in out.stdout and "u-blox SARA-R510S-01B-00" in out.stdout, out.stdout[-3000:]
    assert re.search(r"^Network:\s+denied$", out.stdout, re.M), out.stdout[-3000:]
    assert "EMM cause 15 No suitable cells in tracking area" in out.stdout, out.stdout[-3000:]
    assert re.search(r"^Operator:\s+none$", out.stdout, re.M), out.stdout[-3000:]
    assert re.search(r"^IP:\s+none$", out.stdout, re.M), out.stdout[-3000:]
    assert "ERROR: not attached: denied" in out.stdout and "attached, IP" not in out.stdout, out.stdout[-3000:]


def test_cell_status_shows_operator_and_ip_of_a_registered_modem(app_exe, nora):
    from harness.vucx import Vucx

    modem = Vucx("cell.yaml")
    modem.commands["AT+CGPADDR*"] = ['+CGPADDR: 1,"0.0.0.0 32.1.13.184.0.0.0.0.0.0.0.0.0.0.0.1"', "OK"]
    port = modem.start()
    try:
        out = _shell(app_exe, nora.port, [f"cell.open {port}", "cell.status", "cell.attach on"], log=modem.log)
    finally:
        modem.stop()
    assert re.search(r"^Network:\s+registered \(home\)$", out.stdout, re.M), out.stdout[-3000:]
    assert re.search(r"^Operator:\s+vucx telecom$", out.stdout, re.M), out.stdout[-3000:]
    assert re.search(r"^IP:\s+32\.1\.13\.184(\.0){11}\.1$", out.stdout, re.M), out.stdout[-3000:]
    assert "attached, IP 32.1.13.184" in out.stdout, out.stdout[-3000:]


def test_cell_everyday_commands_on_a_virtual_sara_r5(app_exe, nora):
    from harness.vucx import Vucx

    modem = Vucx("cell.yaml")
    port = modem.start()
    try:
        out = _shell(app_exe, nora.port, [
            f"cell.open {port}", "cell.info", "cell.signal", "cell.operator", "cell.operator scan",
            "cell.operator 24099", "cell.operator auto", "cell.radio", "cell.radio off", "cell.radio on",
            "cell.radio reboot", "cell.rat", "cell.rat ltem nbiot", "cell.profile", "cell.profile europe",
            "cell.pin 1234", "cell.attach on", "cell.attach off"], timeout=90, log=modem.log)
    finally:
        modem.stop()
    text = re.sub(r"^(ucxapp> )+", "", out.stdout, flags=re.M)
    assert re.search(r"^Model:\s+SARA-R510M8S$", text, re.M), text
    assert re.search(r"^IMEI:\s+351234567890123$", text, re.M), text
    assert re.search(r"^ICCID:\s+89460112345678901234$", text, re.M), text
    assert re.search(r"^RSSI:\s+-73 dBm \(CSQ 20\)$", text, re.M), text
    assert re.search(r"^RSRP:\s+-91 dBm \(good\)$", text, re.M) and re.search(r"^RSRQ:\s+-10\.0 dB$", text, re.M), text
    assert re.search(r"^Operator:\s+vucx telecom$", text, re.M), text
    assert re.search(r"^Selection:\s+automatic$", text, re.M), text
    assert re.search(r"^\s+24099\s+vucx telecom\s+LTE/LTE-M\s+current$", text, re.M), text
    assert re.search(r"^\s+24001\s+Other net\s+NB-IoT\s+available$", text, re.M) and "2 network(s) found" in text, text
    assert "radio: on" in text and "radio off (airplane mode)" in text and "modem restarted" in text, text
    assert re.search(r"^RAT:\s+ltem nbiot$", text, re.M) and "ltem nbiot (set; registering again)" in text, text
    assert "MNO profile: 90 (global)" in text and "SIM already unlocked" in text, text
    assert "attached, IP 10.0.0.5" in text and "detached" in text, text
    log = modem.log
    assert 'AT+COPS=1,2,"24099"' in log and "AT+COPS=0" in log and "AT+CFUN=4" in log and "AT+CFUN=16" in log, log
    rat = log.index("AT+URAT=7,8")
    assert log[rat - 1] == "AT+CFUN=0" and log[rat + 1] == "AT+CFUN=1", log
    prof = log.index("AT+UMNOPROF=100")
    assert log[prof - 1] == "AT+CFUN=0" and log[prof + 1] == "AT+CFUN=16", log
    assert "AT+UPSD=0,100,1" in log and log.index("AT+UPSDA=0,3") > log.index("AT+UPSD=0,100,1"), log
    assert "AT+UPSDA=0,4" in log, log
    assert not any(c.startswith("AT+CPIN=") for c in log), log


def test_cell_u_blox_commands_refuse_other_makers(app_exe, nora):
    from harness.vucx import Vucx

    modem = Vucx("cell.yaml")
    modem.commands.update({"ATI": ["Quectel", "BG95-M3", "OK"], "AT+CGMI": ["Quectel", "OK"]})
    port = modem.start()
    try:
        out = _shell(app_exe, nora.port, [f"cell.open {port}", "cell.rat ltem", "cell.profile global"], log=modem.log)
    finally:
        modem.stop()
    assert out.stdout.count("ERROR: only for u-blox modules (this is 'Quectel')") == 2, out.stdout[-3000:]
    assert not any(c.startswith(("AT+URAT", "AT+UMNOPROF", "AT+CFUN=0")) for c in modem.log), modem.log


def test_can_bridge_cell_reconnects_a_dropped_link(app_exe, nora):
    from harness.vucx import Vucx

    modem = Vucx("cell.yaml")
    modem.urcs["AT+USODL=*"] = {"after": 2, "lines": ["NO CARRIER"], "times": 1}
    port = modem.start()
    proc = subprocess.Popen([str(app_exe), nora.port, "--shell"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    try:
        proc.stdin.write(f"cell.open {port}\ncell.connect caster.local 2101\ncan.bridge cell\n")
        proc.stdin.flush()
        deadline = time.time() + 20
        while time.time() < deadline and sum(c.startswith("AT+USODL=") for c in modem.log) < 2:
            time.sleep(0.2)
        time.sleep(0.5)
        out, _ = proc.communicate("can.bridge status\ncan.bridge off\n", timeout=30)
    finally:
        proc.kill()
        modem.stop()
    assert "can bridge: cellular link on" in out and "reconnected" in out, out[-3000:]
    assert "cellular, 1 reconnect(s)" in out, out[-3000:]
    assert sum(c.startswith("AT+USODL=") for c in modem.log) == 2, modem.log
    assert sum(c.startswith('AT+USOCO=0,"caster.local",2101') for c in modem.log) == 2, modem.log
    assert "AT+USOCL=0" in modem.log, modem.log


def test_can_bridge_cell_needs_a_data_link(app_exe, nora):
    out = _shell(app_exe, nora.port, ["can.bridge cell", "can.bridge status"]).stdout
    assert "no cellular data link (use cell.connect first)" in out, out[-2000:]


def test_cfg_save_diff_load_round_trip(app_exe, tmp_path):
    from harness.vucx import Vucx

    module = Vucx("nora-w36.yaml")
    port = module.start()
    try:
        out = _run(app_exe, port, "cfg.show", "cfg.save a.cfg", "cfg.diff a.cfg", "cfg.load a.cfg nostore",
                   cwd=tmp_path)
    finally:
        module.stop()
    saved = (tmp_path / "storage" / "a.cfg").read_text()
    assert out.returncode == 0, out.stdout
    assert 'AT+UBTLN="vucx"' in out.stdout and 'AT+UBTLN="vucx"' in saved, (out.stdout, saved)
    assert "NORA-W36" in saved and "no differences" in out.stdout.lower(), out.stdout
    assert "0 applied" in out.stdout and "AT&W" not in module.log, out.stdout


def test_cfg_load_writes_only_changed_known_settings(app_exe, tmp_path):
    from harness.vucx import Vucx

    (tmp_path / "storage").mkdir()
    (tmp_path / "storage" / "b.cfg").write_text('AT+UBTLN="other"\nAT+UBTM=3\nAT+CPWROFF\nAT+GMM\n')
    module = Vucx("nora-w36.yaml")
    port = module.start()
    try:
        out = _run(app_exe, port, "cfg.load b.cfg", "cfg.diff b.cfg", cwd=tmp_path)
    finally:
        module.stop()
    assert 'AT+UBTLN="other"' in module.log and "AT&W" in module.log, module.log
    assert "AT+UBTM=3" not in module.log and "AT+CPWROFF" not in module.log, module.log
    assert "1 applied" in out.stdout and "1 unchanged" in out.stdout and "2 skipped" in out.stdout, out.stdout


def test_at_trace_show_and_replay(app_exe, wifi_module, tmp_path):
    out = _run(app_exe, wifi_module.port, "at.trace t.trace", "wifi.connect vucx-net secret123", "dev.info",
               "at.trace.stop", "at.trace.show t.trace", "at.replay t.trace", cwd=tmp_path)
    trace = (tmp_path / "storage" / "t.trace").read_text()
    assert out.returncode == 0, out.stdout
    assert "\n# start " in trace and " TX AT+GMM" in trace and " RX OK" in trace, trace
    assert "secret123" not in trace and "****" in trace, trace
    assert "Wi-Fi network up" in out.stdout and "slowest" in out.stdout.lower(), out.stdout
    assert "0 different" in out.stdout or "differ" not in out.stdout, out.stdout


def test_at_trace_to_pcapng(app_exe, wifi_module, tmp_path):
    from harness import pcapng

    out = _run(app_exe, wifi_module.port, "at.trace t.pcapng", "wifi.connect vucx-net secret123", "at.trace.stop",
               cwd=tmp_path)
    assert out.returncode == 0 and "Wireshark pcapng" in out.stdout, out.stdout
    _, frames = pcapng.read(tmp_path / "storage" / "t.pcapng")
    payloads = b"".join(f["payload"] for f in frames)
    assert f"{len(frames)} lines written" in out.stdout, out.stdout
    assert b"secret123" not in payloads and b"****" in payloads, payloads
    assert any(f["out"] and f["payload"].startswith(b"AT+UWS") for f in frames), payloads
    assert frames[0]["ts"] > 1_600_000_000_000, frames[0]


@pytest.mark.parametrize("proto,host", [("udp", "192.168.1.20"), ("tcp", "example.com")])
def test_perf_rtt_and_tput_over_the_echo(app_exe, proto, host):
    from harness.vucx import Vucx

    module = Vucx("nora-w36.yaml")   # the profile with the echo network behind AT+USO*
    port = module.start()
    try:
        out = _run(app_exe, port, f"perf.latency {proto} {host} 7 5 64", f"perf.throughput {proto} {host} 7 2 128",
                   "sock.list")
    finally:
        module.stop()
    assert out.returncode == 0, out.stdout + str(module.log)
    assert "5 sent, 5 received, 0 lost" in out.stdout and "rtt min" in out.stdout, out.stdout
    assert "0.0% not echoed" in out.stdout and "pattern 0x00-0xFF: 0 breaks" in out.stdout, out.stdout
    assert "0 socket(s)" in out.stdout, out.stdout
    # The s-center data pump pattern: one 0x00-0xFF counter running on across every packet sent.
    sent = [data for cmd, data in module.payloads if cmd.startswith(("AT+USOWB=", "AT+USOSTB="))]
    stream = b"".join(sent[5:])   # the tput packets, after the 5 rtt ones
    assert sent[0] == bytes(range(64)) and len(stream) >= 256, sent[:2]
    assert stream == bytes(i & 0xFF for i in range(len(stream))), stream[:300]


def test_perf_sps_needs_a_connection(app_exe, vucx):
    out = _run(app_exe, vucx.port, "perf.latency sps 2")
    assert out.returncode != 0 and "no Bluetooth connection" in out.stdout, out.stdout

def test_bt_addr_name_and_filter(app_exe, nora):
    out = _shell(app_exe, nora.port, ["bt.addr", "bt.name", "bt.name MySensor", "bt.addr 54:F8:2A:14:C9:EF",
                                      "bt.addr a:b:c:d:e:f,public",
                                      "bt.filter", "bt.filter 0 9 4E:4F:52:41", "bt.filter 1 0xFF 0102",
                                      "bt.filter 2 9 NORA-W36", "bt.filter 0 clear", "bt.filter clear"], log=nora.log)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "C0:FF:EE:00:11:44" in out.stdout and "vucx" in out.stdout, out.stdout
    assert '"NORA"' in out.stdout and "2 data filter(s)" in out.stdout, out.stdout
    assert '"NORA-W36"' in out.stdout and "all data filters cleared" in out.stdout, out.stdout
    sent = nora.log
    assert 'AT+UBTLN="MySensor"' in sent and "AT+USYLA=0,54F82A14C9EF" in sent and "AT&W" in sent, sent
    assert "AT+USYLA=0,0A0B0C0D0E0F" in sent, sent
    assert "AT+UBTDFD=0,9,4E4F5241" in sent and "AT+UBTDFD=1,255,0102" in sent, sent
    assert "AT+UBTDFD=2,9,4E4F52412D573336" in sent and '"NORA-W36"' in out.stdout, sent
    assert sum(cmd.startswith("AT+UBTDFD=") and cmd.endswith(",0,") for cmd in sent) == 11, sent


@pytest.mark.parametrize("args", ["bt.filter 10 9 41", "bt.filter 0 9 0x4G", "bt.filter 0 9 ABCDEFGHIJK",
                                  "bt.filter 0 300 41", "bt.filter 0 9 0102030405060708090A0B",
                                  "bt.filter 0 9", "bt.addr 11:22:33", "bt.name a b", "bt.addr 11:22:33:44:55:66x",
                                  "bt.addr 11:22:33:44:55:66,other", "bt.addr 11:22:33:44:5566",
                                  "bt.addr 111:22:33:44:55:66", "bt.addr :11:22:33:44:55"])
def test_bt_filter_addr_name_usage(app_exe, nora, args):
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(cmd.startswith(("AT+UBTDFD=", "AT+USYLA=0,", "AT+UBTLN=")) for cmd in nora.log), nora.log


def test_bt_phy_uses_the_typed_api(app_exe, nora):
    entries = {"AT+UBTCS4?": ["+UBTCS4:12", "OK"], "AT+UBTCS5?": ["+UBTCS5:4", "OK"],
               "AT+UBTPHYR=3": ["+UBTPHYR:3,4,4", "OK"], "AT+UBTCS4=*": ["OK"], "AT+UBTCS5=*": ["OK"],
               "AT+UBTPHYR=*": ["OK"]}
    rest = {k: v for k, v in nora.commands.items() if k not in entries}
    nora.commands.clear()
    nora.commands.update(entries)
    nora.commands.update(rest)
    nora.urcs["AT+UBTPHYR=3,2,2"] = ["+UEBTPHYU:3,0,2,2"]       # the peer agreed to 2M
    nora.urcs["AT+UBTPHYR=3,4,4"] = ["+UEBTPHYU:3,26,1,1"]      # HCI 0x1A: unsupported remote feature
    out = _shell(app_exe, nora.port, ["bt.phy coded", "bt.phy", "bt.phy 3", "bt.phy 3 2m", "bt.phy 3 coded"],
                 log=nora.log)
    assert out.returncode != 0, out.stdout + out.stderr
    assert "preferred PHY Coded on new links, set and stored" in out.stdout, out.stdout
    assert "preferred PHY: tx Coded S2, rx Coded" in out.stdout, out.stdout
    assert "connection 3: tx Coded, rx Coded" in out.stdout, out.stdout
    assert "connection 3: tx 2M, rx 2M" in out.stdout, out.stdout
    assert "ERROR: PHY update on connection 3 failed (HCI status 0x1A: the peer does not support it)" in out.stdout, \
        out.stdout
    sent = nora.log
    assert "AT+UBTCS4=4" in sent and "AT+UBTCS5=4" in sent and "AT&W" in sent, sent
    assert "AT+UBTPHYR=3,2,2" in sent and "AT+UBTPHYR=3,4,4" in sent, sent


def test_bt_phy_without_an_update_event_says_so(app_exe, nora):
    nora.commands["AT+UBTPHYR=*"] = ["OK"]
    out = _shell(app_exe, nora.port, ["bt.phy 2 1m"], log=nora.log)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "connection 2: 1M PHY requested, no result from the module within 5 s" in out.stdout, out.stdout


def test_bt_phy_coded_on_a_module_without_it_points_at_the_nora_b26(app_exe, nora):
    nora.commands["AT+UBTCS4=4"] = ["ERROR"]
    out = _shell(app_exe, nora.port, ["bt.phy coded"], log=nora.log)
    assert out.returncode != 0, out.stdout + out.stderr
    assert "ERROR: set the preferred PHY failed" in out.stdout, out.stdout
    assert "Coded PHY needs a NORA-B26" in out.stdout, out.stdout


@pytest.mark.parametrize("args", ["bt.phy fast", "bt.phy 3 auto", "bt.phy 3 4g", "bt.phy coded 2m", "bt.phy 1 2 3"])
def test_bt_phy_usage(app_exe, nora, args):
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(cmd.startswith(("AT+UBTCS4=", "AT+UBTCS5=", "AT+UBTPHYR=")) for cmd in nora.log), nora.log


def test_command_result_survives_a_urc_whose_handler_sends_at(app_exe, nora):
    """A +UEBTUC (pairing confirmation) arrives inside the answer to AT+UBTIOC; auto-confirm answers it with
    AT+UBTUC from the URC handler, which the AT client runs right after the command. bt.defaults secure must report
    its own result, not the handler's (the client once returned the status of the last command run, or 2147483647
    when that one was still in progress on another thread)."""
    nora.commands["AT+UBTIOC=2"] = ["+UEBTUC:C0FFEE001122p,123456", "OK"]
    nora.commands["AT+UBTUC=C0FFEE001122p,1"] = ["ERROR"]
    out = _shell(app_exe, nora.port, ["bt.defaults secure"], log=nora.log)
    assert out.returncode == 0, out.stdout
    assert "secure connections with legacy fallback" in out.stdout, out.stdout
    assert "[BT] ERROR: could not confirm pairing" in out.stdout, out.stdout   # the handler's own failure
    assert "could not apply" not in out.stdout, out.stdout
    assert "AT+UBTUC=C0FFEE001122p,1" in nora.log, nora.log


def test_bt_cs_sets_reflector_and_explains_a_module_without_it(app_exe, nora):
    out = _shell(app_exe, nora.port, ["bt.cs on", "bt.cs off"], log=nora.log)
    assert out.returncode == 0 and "Channel Sounding on: reflector" in out.stdout, out.stdout
    assert "Channel Sounding off" in out.stdout, out.stdout
    assert "AT+UBTCSM=1" in nora.log and "AT+UBTCSM=0" in nora.log and "AT&W" in nora.log, nora.log
    # the W36 profile has no mode to read back, as a real NORA-W36
    out = _shell(app_exe, nora.port, ["bt.cs"], log=nora.log)
    assert out.returncode != 0 and "needs a NORA-B26 or NORA-B27" in out.stdout, out.stdout
    out = _shell(app_exe, nora.port, ["bt.cs maybe"], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout


def test_bt_fixed_passkey_sets_reads_and_clears_it_with_raw_at(app_exe, nora):
    nora.commands["AT+UBTFPK=*"] = ["OK"]
    nora.commands["AT+UBTFPK?"] = ["+UBTFPK:1", "OK"]
    out = _shell(app_exe, nora.port, ["bt.fixedpasskey 004711", "bt.fixedpasskey", "bt.fixedpasskey random"],
                 log=nora.log)
    assert out.returncode == 0, out.stdout
    assert "passkey: fixed 004711; the peer types it" in out.stdout, out.stdout
    assert "passkey: fixed (the module never shows it)" in out.stdout, out.stdout
    assert "passkey: random for each pairing" in out.stdout, out.stdout
    assert "not stored: the module reads it at boot" in out.stdout, out.stdout
    assert "AT+UBTFPK=1,4711" in nora.log and "AT+UBTFPK=0" in nora.log, nora.log
    assert "AT&W" not in nora.log, nora.log


@pytest.mark.parametrize("args", ["bt.fixedpasskey 1000000", "bt.fixedpasskey -1", "bt.fixedpasskey pin",
                                  "bt.fixedpasskey 1 2", "bt.fixedpasskey 0x10"])
def test_bt_fixed_passkey_usage(app_exe, nora, args):
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(cmd.startswith("AT+UBTFPK") for cmd in nora.log), nora.log


@pytest.mark.parametrize("args", ["bt.fixedpasskey", "bt.fixedpasskey 123456"])
def test_bt_fixed_passkey_on_firmware_before_3_6(app_exe, nora, args):
    nora.commands["AT+UBTFPK?"] = ["ERROR"]
    nora.commands["AT+UBTFPK=*"] = ["ERROR"]
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0, out.stdout
    assert "needs firmware 3.6.0 or later" in out.stdout, out.stdout


def test_bt_passkey_with_a_leading_zero_is_decimal(app_exe, nora):
    nora.commands["AT+UBTIOC=3"] = ["+UEBTUPE:C0FFEE001122p", "OK"]
    out = _shell(app_exe, nora.port, ["bt.iocap keyboard", "bt.passkey 012345"], log=nora.log)
    assert "[BT] passkey requested for" in out.stdout, out.stdout
    assert "AT+UBTUPE=C0FFEE001122p,1,12345" in nora.log, nora.log


def test_bt_iocap_chosen_by_hand_survives_connect_and_bond(app_exe, nora):
    """bt.connect (keyboard+display for a central) and bt.bond (Just Works) must not overwrite bt.iocap."""
    out = _shell(app_exe, nora.port, ["bt.iocap keyboard", "bt.connect C0:FF:EE:00:11:22", "bt.bond 0 1"],
                 log=nora.log)
    iocaps = [cmd for cmd in nora.log if cmd.startswith("AT+UBTIOC=")]
    assert iocaps == ["AT+UBTIOC=3"], out.stdout + str(nora.log)


def test_mqtt_connect_with_login_and_tls(app_exe, nora):
    out = _shell(app_exe, nora.port, ["mqtt.connect broker.local user=me pass=pw ca=myca cert=dev key=devkey",
                                      "mqtt.connect broker.local 1884 id=plant7 tls", "mqtt.connect"], log=nora.log)
    assert out.returncode == 0, out.stdout + out.stderr
    sent = nora.log
    login = [cmd for cmd in sent if cmd.startswith('AT+UMQCP=0,"broker.local",8883,"ucxapp-')]
    assert login and login[0].endswith(',"me","pw"'), sent
    assert 'AT+UMQTLS=0,3,"myca","dev","devkey"' in sent, sent
    assert 'AT+UMQCP=0,"broker.local",1884,"plant7"' in sent and "AT+UMQTLS=0,3" in sent, sent
    assert "AT+UMQTLS=0,0" in sent, sent
    assert "user me, TLS with client certificate" in out.stdout, out.stdout
    assert "TLS (server not verified)" in out.stdout, out.stdout


def test_mqtt_publish_qos_and_retain(app_exe, nora):
    out = _shell(app_exe, nora.port, ["mqtt.publish home/door qos=1 retain open", "mqtt.publish a/b qos is fine",
                                      "mqtt.publish a/b qos=3 x"], log=nora.log)
    pubs = [cmd for cmd in nora.log if cmd.startswith("AT+UMQPB=")]
    assert pubs[0].startswith('AT+UMQPB=0,1,1,"home/door"'), pubs
    assert pubs[1].startswith('AT+UMQPB=0,0,0,"a/b"') and len(pubs) == 2, pubs
    assert "published 4 bytes to home/door (qos 1, retained)" in out.stdout, out.stdout
    assert "published 11 bytes to a/b (qos 0)" in out.stdout, out.stdout


@pytest.mark.parametrize("args", ["mqtt.connect h cert=c key=k", "mqtt.connect h ca=a cert=c",
                                  "mqtt.connect h pass=pw", "mqtt.connect h id=", "mqtt.connect h 1883 x",
                                  "mqtt.connect h 70000", "mqtt.connect h color=red"])
def test_mqtt_connect_usage(app_exe, nora, args):
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(cmd.startswith(("AT+UMQCP=", "AT+UMQTLS=")) for cmd in nora.log), nora.log


def test_dev_power_levels_sleep_and_deep_sleep(app_exe, nora):
    out = _shell(app_exe, nora.port, ["dev.power", "dev.power save 1 2000", "dev.power save 0", "dev.power sleep",
                                      "dev.power wake", "dev.power deep", "dev.power deep uart"], log=nora.log)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "power save level 0 (off" in out.stdout and "idle timeout 2000 ms" in out.stdout, out.stdout
    assert "light sleep" in out.stdout and "awake" in out.stdout and "UART RX pin" in out.stdout, out.stdout
    sent = nora.log
    for cmd in ("AT+UPMPSL=1", "AT+UPMPSTO=2000", "AT+UPMPSL=0", "AT&W", "AT", "AT+UPMDS", "AT+UPMDS=2"):
        assert cmd in sent, (cmd, sent)


def test_dev_power_auto_and_state(app_exe, nora):
    out = _shell(app_exe, nora.port, ["dev.power auto", "dev.status", "dev.power auto 60", "dev.power auto off",
                                      "dev.power"], log=nora.log)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "after 30 s idle" in out.stdout and "after 60 s idle" in out.stdout, out.stdout
    assert "Power:            power save" in out.stdout and "power save off" in out.stdout, out.stdout
    assert "state: active" in out.stdout, out.stdout
    sent = nora.log
    for cmd in ("AT+UPMPSTO=30000", "AT+UPMPSTO=60000", "AT+UPMPSL=0"):
        assert cmd in sent, (cmd, sent)


@pytest.mark.parametrize("args", ["dev.power auto 0", "dev.power auto x", "dev.power auto 3601", "dev.power auto 5 6"])
def test_dev_power_auto_usage(app_exe, nora, args):
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(cmd.startswith("AT+UPM") for cmd in nora.log), nora.log


@pytest.mark.parametrize("args", ["dev.power save 2", "dev.power save 1 0", "dev.power save", "dev.power deep gpio",
                                  "dev.power sleep now", "dev.power nap"])
def test_dev_power_usage(app_exe, nora, args):
    out = _shell(app_exe, nora.port, [args], log=nora.log)
    assert out.returncode != 0 and "usage" in out.stdout.lower(), out.stdout
    assert not any(cmd.startswith("AT+UPM") for cmd in nora.log), nora.log


def test_bt_connect_by_name_scans_with_a_filter(app_exe, nora):
    # a name not in range: first 10 bytes on AD type 9 in slot 9, scan, slot 9 restored, then an error
    out = _shell(app_exe, nora.port, ["bt.connect vucx-hrs-sensor"], log=nora.log)
    assert out.returncode != 0 and 'scanning for "vucx-hrs-s"' in out.stdout, out.stdout
    assert "name of a device in range" in out.stdout, out.stdout
    sent = nora.log
    name = sent.index("AT+UBTDFD=9,9,767563782D6872732D73")
    scan = next(i for i, cmd in enumerate(sent) if cmd.startswith("AT+UBTD=") and i > name)
    restore = sent.index("AT+UBTDFD=9,0,")
    assert name < scan < restore and not any(cmd.startswith("AT+UBTC=") for cmd in sent), sent
    # the device's own name: filtered scan, slot 9 restored, then connect to the device found
    # (the virtual module always lists a link to it, so the app answers "already connected")
    first = len(nora.log)
    out = _shell(app_exe, nora.port, ["bt.connect vucx-hrs"], log=nora.log)
    sent = nora.log[first:]
    assert out.returncode == 0 and "connecting to vucx-hrs (C0:FF:EE:00:11:22)" in out.stdout, out.stdout
    assert sent.index("AT+UBTDFD=9,9,767563782D687273") < sent.index("AT+UBTDFD=9,0,"), sent


LINK = ["+UBTCL:0,C0FFEE001122p", "OK"]


@pytest.mark.parametrize("after_connect, retried, ok", [
    ([LINK, ["OK"], LINK, LINK], True, True),                         # dropped once, then holds
    ([LINK, ["OK"]], True, False),                                    # every attempt drops
])
def test_bt_connect_retries_a_link_that_drops_right_away(app_exe, nora, after_connect, retried, ok):
    """A connect request the peer never heard is reported up and then dropped; bt.connect tries again."""
    nora.setters["AT+UBTC=*"] = {"link": "asked"}
    entries = {"AT+UBTCL [link=asked]": after_connect, "AT+UBTCL": ["OK"]}
    rest = {k: v for k, v in nora.commands.items() if k not in entries}
    nora.commands.clear()
    nora.commands.update({**entries, **rest})
    out = _shell(app_exe, nora.port, ["bt.connect C0:FF:EE:00:11:22", "gatt.services"], log=nora.log)
    attempts = sum(cmd.startswith("AT+UBTC=") for cmd in nora.log)
    assert ("retrying (2/3)" in out.stdout) == retried, out.stdout
    if ok:
        assert attempts == 2 and "connection 0 (current)" in out.stdout and "service(s)" in out.stdout, out.stdout
    else:
        assert attempts == 3 and "dropped right after connecting 3 times" in out.stdout, out.stdout
        assert "connection 0 (current)" not in out.stdout and "no BLE connection open" in out.stdout, out.stdout


def test_gatt_server_reboots_the_module_once_before_its_first_service(app_exe, nora):
    """The module keeps old services until a restart; a second run must not stack duplicates."""
    out = _shell(app_exe, nora.port, ["gatt.server.bas", "gatt.server.nus"], log=nora.log)
    assert "AT+CPWROFF" in nora.log, (nora.log, out.stdout)
    reboot = nora.log.index("AT+CPWROFF")
    first = next(i for i, cmd in enumerate(nora.log) if cmd.startswith("AT+UBTGS="))
    assert nora.log.count("AT+CPWROFF") == 1 and reboot < first, nora.log
    assert out.stdout.count("GATT server starts clean") == 1, out.stdout


def test_gnss_bridge_refuses_bad_arguments_and_serves_tls(app_exe, tmp_path):
    """Every malformed bridge form prints the usage; a TLS bridge needs its certificate, reports a second start as
    the running bridge, shows TLS in the status, and bridge.off stops every bridge of every source."""
    from harness.vucx import Feeder, Vucx

    gnss = Feeder(NMEA, 0.2)
    port = gnss.start()
    module = Vucx("nora-w36.yaml")
    bad = ["off x", "tls 0", "tls 2947 server extra", "tcpc host 0", "udpc host 1 0", "udps 0",
           "ble custom 6E400001B5A3F393E0A9E50E24DCCA9E 6E400002B5A3F393E0A9E50E24DCCA9E zz", "ble foo",
           f"uart {port} 0"]
    try:
        out = subprocess.run([str(app_exe), module.start(), "--shell"], input="\n".join([
            "bridge.list", f"gnss.open {port} 9600", "gnss.bridge off 1", *(f"gnss.bridge {b}" for b in bad),
            "gnss.bridge tls 2947 nocert", f"gnss.bridge uart {port}", f"gnss.bridge tcpc {'h' * 200} 80",
            "utils.tls.ca.create", "utils.tls.server.create server 192.168.1.50",
            "gnss.bridge tls 2947 server clientauth", "gnss.bridge tls 2947 server clientauth", "gnss.bridge udps 9000",
            "gnss.bridge status", "bridge.off", "gnss.bridge status", "gnss.close"]) + "\n",
            capture_output=True, text=True, timeout=60, errors="replace", cwd=tmp_path).stdout
    finally:
        module.stop()
        gnss.stop()
    assert "no sources open (gnss.open" in out, out[-3000:]
    assert "ERROR: no bridge 1 on the gnss (see gnss.bridge status)" in out, out[-3000:]
    assert out.count("usage: gnss.bridge") == len(bad), out[-3000:]
    assert "ERROR: TLS certificate 'nocert'" in out, out[-3000:]
    assert "ERROR: that is the port of the gnss itself" in out, out[-3000:]
    assert "ERROR: host name too long" in out, out[-3000:]
    assert "TLS with certificate 'server', client certificate required" in out, out[-3000:]
    assert "gnss.bridge tls 2947 server clientauth is already running as bridge 1" in out, out[-3000:]
    assert "bridge 1: TCP server (TLS) port 2947, 0 client(s)" in out, out[-3000:]
    assert "2 bridge(s) stopped" in out and "ucxapp> bridge: off\nucxapp> closed" in out, out[-3000:]


def test_dev_use_switches_between_two_modules_and_falls_back(app_exe, tmp_path):
    """dev.use names the module already active, keeps the old one when the new port does not answer, and switches
    to a second module with its summary; dev.connect on a connected app says so."""
    from harness.vucx import Vucx

    first, second = Vucx("nora-w36.yaml"), Vucx("nora-b26.yaml")
    try:
        a, b = first.start(), second.start()
        out = subprocess.run([str(app_exe), a, "--shell"], input="\n".join([
            f"dev.connect {a}", f"dev.use {a}", "dev.use tcp:127.0.0.1:1", f"dev.use {b}", "dev.use"]) + "\n",
            capture_output=True, text=True, timeout=60, errors="replace", cwd=tmp_path).stdout
    finally:
        first.stop()
        second.stop()
    assert "already connected" in out, out[-3000:]
    assert f"{a} is already the active module" in out, out[-3000:]
    assert f"still using {a}" in out, out[-3000:]
    assert f"active module: {b}" in out and "NORA-B26" in out.split(f"active module: {b}", 1)[1], out[-3000:]
    assert "usage: dev.use <port>" in out, out[-3000:]


@pytest.mark.parametrize("answer, error", [
    (b"HTTP/1.1 401 Unauthorized\r\n\r\n", "refused /MP: HTTP/1.1 401 Unauthorized (wrong user name or password)"),
    (b"SOURCETABLE 200 OK\r\nSTR;OTHER\r\n", "refused /MP: SOURCETABLE 200 OK (unknown mountpoint)"),
    (b"x" * 300, "NTRIP caster sent no valid response"),
], ids=["401", "sourcetable", "garbage"])
def test_ntrip_bridge_reports_why_the_caster_refused(app_exe, answer, error):
    """A caster that refuses the login or the mountpoint, or answers with no status line, is named once and the
    bridge does not dial it again."""
    from harness.vucx import Feeder, Vucx, load

    profile = load("nora-w36.yaml")
    profile["sockets"]["servers"][2101] = answer
    module = Vucx(profile)
    module.start()
    gnss = Feeder(NMEA, 0.2)
    try:
        out = _shell(app_exe, module.port, [f"gnss.open {gnss.start()} 9600", "gnss.bridge ntrip caster.local 2101 MP",
                                            "gnss.watch 2", "gnss.bridge status", "gnss.bridge off"], log=module.log)
    finally:
        gnss.stop()
        module.stop()
    text = out.stdout
    assert f"ERROR: NTRIP caster {error}" in text or f"ERROR: {error}" in text, text[-3000:]
    assert text.count("ERROR: NTRIP caster") == 1, text[-3000:]
    assert "streaming corrections" not in text, text[-3000:]
    assert sum(1 for c in module.log if c.startswith("AT+USOC=")) == 1, module.log[-20:]


def test_ntrip_bridge_takes_an_http_caster_and_refuses_a_second_one(app_exe):
    """An NTRIP v2 caster answers HTTP/1.1 200 with headers; corrections start after the blank line. One NTRIP
    bridge per receiver, and over-long caster settings are refused before anything is dialled."""
    from harness import corrections
    from harness.vucx import Feeder, Vucx, load

    profile = load("nora-w36.yaml")
    profile["sockets"]["servers"][2101] = (b"HTTP/1.1 200 OK\r\nNtrip-Version: Ntrip/2.0\r\n\r\n"
                                           + corrections.rtcm(bytes.fromhex("3ED00003") + bytes(15)))
    module = Vucx(profile)
    module.start()
    gnss = Feeder(NMEA, 0.2)
    try:
        out = _shell(app_exe, module.port, [
            f"gnss.open {gnss.start()} 9600", "gnss.bridge ntrip " + "h" * 200 + " 2101 MP",
            "gnss.bridge ntrip caster.local 2101 MP", "gnss.watch 2", "gnss.bridge ntrip caster.local 2101 MP",
            "gnss.bridge status", "gnss.bridge off"], log=module.log)
    finally:
        gnss.stop()
        module.stop()
    text = out.stdout
    assert "ERROR: host, mountpoint or credentials too long" in text, text[-3000:]
    assert "NTRIP: streaming corrections from /MP" in text, text[-3000:]
    assert "ERROR: an NTRIP bridge is already running on the gnss (bridge 1; gnss.bridge off 1 first)" in text, \
        text[-3000:]
    assert re.search(r"RTCM 1\b", text), text[-3000:]

def test_gnss_bridges_name_what_the_module_refused(app_exe):
    """A module without sockets, DNS or SPS: each bridge says what failed, leaves nothing running, and a second
    BLE user next to the Nordic UART bridge is refused."""
    from harness.vucx import Feeder, Vucx, load

    profile = load("nora-w36.yaml")
    profile["sockets"] = None
    profile["commands"].update({"AT+USOCR=*": ["ERROR"], "AT+USOH=*": ["ERROR"], "AT+USPS=*": ["ERROR"]})
    module = Vucx(profile)
    module.start()
    gnss = Feeder(NMEA, 0.2)
    try:
        out = _shell(app_exe, module.port, [
            f"gnss.open {gnss.start()} 9600", "gnss.bridge udpc nohost.invalid 10110",
            "gnss.bridge udpc 192.168.1.10 10110", "gnss.bridge tcpc 192.168.1.10 2947", "gnss.bridge tcps 2947",
            "gnss.bridge ble sps", "gnss.bridge ble nus", "gnss.bridge ntrip caster.local 2101 MP ble",
            "gnss.bridge status", "gnss.bridge off"], log=module.log)
    finally:
        gnss.stop()
        module.stop()
    text = out.stdout
    for error in ("cannot resolve nohost.invalid", "cannot create UDP socket (is Wi-Fi connected?)",
                  "cannot connect to 192.168.1.10:2947 (is Wi-Fi connected?)",
                  "cannot listen on port 2947 (is Wi-Fi connected?)", "cannot enable the SPS service",
                  "a BLE bridge is already running on the gnss (gnss.bridge status, then gnss.bridge off <n>)"):
        assert f"ERROR: {error}" in text, (error, text[-3000:])
    assert "bridge 1: BLE Nordic UART" in text and "bridge 2:" not in text, text[-3000:]

def _bt_refusing(reads):
    """A NORA-W36 whose Bluetooth setters (and, with reads, getters) all answer ERROR."""
    from harness.vucx import Vucx, load

    profile = load("nora-w36.yaml")
    pattern = re.compile(r"AT\+UBT.*" + ("" if reads else "="))
    profile["commands"] = {k: v for k, v in profile["commands"].items() if not pattern.match(k)}
    profile["commands"]["AT+UBT*=*"] = ["ERROR"]
    if reads:
        profile["commands"]["AT+UBT*?"] = ["ERROR"]
    module = Vucx(profile)
    module.start()
    return module


def _bt_shell(app_exe, tmp_path, reads, commands):
    module = _bt_refusing(reads)
    try:
        return subprocess.run([str(app_exe), module.port, "--shell"], input="\n".join(commands) + "\n",
                              capture_output=True, text=True, timeout=60, errors="replace", cwd=tmp_path).stdout
    finally:
        module.stop()


def test_bt_commands_report_what_the_module_refused(app_exe, tmp_path):
    """Every Bluetooth setting the module refuses is named with its error, and bad arguments print the usage."""
    out = _bt_shell(app_exe, tmp_path, False, [
        "bt.pairing on", "bt.iocap display", "bt.security sc", "bt.defaults secure", "bt.name nora", "bt.phy 0 2m",
        "bt.adv interval 100 200", "bt.adv 020106", "bt.cs.rate 20", "bt.cs.phase ref 500", "bt.pairing maybe",
        "bt.iocap x", "bt.security x", "bt.defaults x", "bt.adv 01", "bt.adv 020106 sideways", "bt.adv interval x",
        "bt.phy 0 4m", "bt.unbond", "bt.confirm maybe", "bt.passkey"])
    failed = "failed (-1: U_ERROR_COMMON_BSD_ERROR)"
    for error in ("set pairing mode", "set I/O capabilities", "set security mode", "set the Bluetooth name",
                  "PHY update on connection 0", "setting the interval", "setting the advertising data",
                  "Channel Sounding rate", "PCT reference"):
        assert f"ERROR: {error} {failed}" in out, (error, out)
    assert "ERROR: could not apply the secure profile: I/O capabilities (-1: U_ERROR_COMMON_BSD_ERROR)" in out, out
    assert "connectable advertising takes 28 bytes (the module adds the flags), others 31" in out, out
    for usage in ("bt.pairing <on|off>", "bt.iocap", "bt.security", "bt.defaults [secure]", "bt.phy",
                  "bt.unbond <addr|all>", "bt.confirm <yes|no>", "bt.passkey <digits|deny>"):
        assert f"usage: {usage}" in out, (usage, out)
    assert out.count("usage: bt.adv") == 3, out


def test_bt_reads_report_what_the_module_refused(app_exe, tmp_path):
    """Reading Bluetooth settings the module refuses names what could not be read."""
    out = _bt_shell(app_exe, tmp_path, True, ["bt.name", "bt.phy", "bt.phy 0", "bt.adv", "bt.filter", "bt.cs.filter"])
    failed = "failed (-1: U_ERROR_COMMON_BSD_ERROR)"
    for error in ("read the Bluetooth name", "read the preferred PHY", "read the PHY of connection 0",
                  "reading the advertising state", "read the data filters", "Kalman filter"):
        assert f"ERROR: {error} {failed}" in out, (error, out)
    assert "Open:" not in out, out   # the BLE link count is read with AT+UBT* too

def test_bt_profiles_are_added_removed_and_picked_by_signal(app_exe, nora, tmp_path):
    """bt.profile.auto connects the strongest known device and says so when none is known or none is in range."""
    out = subprocess.run([str(app_exe), nora.port, "--shell"], input="\n".join([
        "bt.profile.auto", "bt.profile.add ghost 11:22:33:44:55:66", "bt.profile.auto",
        "bt.profile.add vucx C0:FF:EE:00:11:22", "bt.profile.auto", "bt.disconnect 0", "bt.profile.connect nobody",
        "bt.profile.remove nobody", "bt.profile.remove ghost", "bt.profile.remove", "bt.profile.list",
        "bt.profile.remove vucx", "bt.profile.list"]) + "\n", capture_output=True, text=True, timeout=60,
        errors="replace", cwd=tmp_path).stdout
    assert "ERROR: no profiles (see bt.profile.add)" in out, out
    assert "Scanning for known devices...\nERROR: no known device found" in out, out
    assert "Strongest known device: 'vucx' (-50 dBm)" in out and "connection 0 (profile 'vucx')" in out, out
    assert "ERROR: no profile 'nobody' (see bt.profile.list)" in out and "ERROR: no profile 'nobody'\n" in out, out
    assert "profile 'ghost' removed" in out and "usage: bt.profile.remove <name>" in out, out
    assert "vucx: C0:FF:EE:00:11:22\n1 profile(s)" in out and out.rstrip().endswith("0 profile(s)\nucxapp>"), out

def test_bt_pairing_requests_and_failed_bonds_are_explained(app_exe):
    """The module asks to confirm a code, shows a passkey and asks for one; bonds that fail say why and what to do."""
    peer = "C0FFEE001122p"
    module = _nora_with(urcs={"AT+UBTB=*": [[f"+UEBTUC:{peer},654321", f"+UEBTUPD:{peer},111222",
                                             f"+UEBTUPE:{peer}", f"+UEBTB:{peer},2"],
                                            [f"+UEBTB:{peer},4", f"+UEBTB:{peer},4", f"+UEBTB:{peer},4"],
                                            [f"+UEBTB:{peer},3"]]})
    try:
        out = _shell(app_exe, module.port, ["bt.autoconfirm off", "bt.bond 0 2", "bt.confirm yes", "bt.passkey deny",
                                            "bt.bond 0 2", "bt.bond 0 2"], log=module.log)
    finally:
        module.stop()
    text = out.stdout
    assert out.returncode == 1, text   # the last bond failed
    for line in ("[BT] pairing request from C0:FF:EE:00:11:22, code 654321\n[BT] answer with bt.confirm yes|no",
                 "[BT] enter passkey 111222 on the remote device C0:FF:EE:00:11:22",
                 "[BT] bonding FAILED: C0:FF:EE:00:11:22 (status 2)\n[BT] the peer rejected pairing",
                 "(status 4)\n[BT] stale bond: one side still has keys the other forgot",
                 "(status 3)\n[BT] MITM protection not possible with these I/O capabilities: try bt.iocap keydisplay"):
        assert line in text, (line, text)
    assert text.count("[BT] stale bond") == 1, text   # a peer retrying the same failed bond is told once
    assert any(c.startswith("AT+UBTUC=C0FFEE001122p,1") for c in module.log), module.log[-20:]
    assert any(c.startswith("AT+UBTUPE=C0FFEE001122p,0") for c in module.log), module.log[-20:]


def test_gnss_sps_bridge_sends_the_receiver_data_to_a_ble_client_and_back(app_exe):
    """A BLE client connects after the SPS service is on: the bridge opens SPS on its link, writes NMEA to it and
    reads what the client sends back (vucx echoes every SPS write)."""
    pytest.importorskip("yaml")
    nora = _nora_with(urcs={"AT+USPSRM=*": {"after": 0.5, "times": 1, "lines": ["+UEBTC:0,C0FFEE001122p"]}})
    try:
        out = _shell(app_exe, nora.port, ["gnss.virtual malmo", "gnss.bridge ble sps", "gnss.watch 3",
                                          "gnss.bridge status", "gnss.bridge off", "gnss.close"], log=nora.log)
    finally:
        nora.stop()
    text = out.stdout
    assert "gnss bridge: connect a BLE client to the u-blox Serial Port Service" in text, text[-3000:]
    assert "AT+USPS=1" in nora.log and "AT+USPSC=0" in nora.log, nora.log[-30:]
    writes = [c for c in nora.log if c.startswith("AT+USPSWB=0")]
    reads = [c for c in nora.log if c.startswith("AT+USPSRB=0,")]
    assert len(writes) >= 2 and reads, nora.log[-30:]
    m = re.search(r"bridge 1: BLE SPS, client connected, (\d+) bytes out, (\d+) in, 0 dropped", text)
    assert m and int(m[1]) > 0 and int(m[2]) > 0, text[-3000:]
    assert "bridge stopped" in text, text[-3000:]


@pytest.mark.parametrize("failing, says", [
    (("ATE0", "AT+USYEE=1"), "ERROR: module on {port} does not answer AT commands (power-cycle it)"),
    (("AT+USYEE=1",), "warning: could not enable extended error codes"),
    (("ATE0",), "warning: could not disable echo"),
])
def test_a_module_that_refuses_the_setup_commands_is_named(app_exe, failing, says):
    """A module that refuses ATE0 and AT+USYEE is dropped at once with a hint (no DTR on this port to recover it)
    and the app goes on without a device; one that refuses only one of them gets a warning and stays connected."""
    pytest.importorskip("yaml")
    from harness.vucx import Vucx, load

    profile = load("nora-w36.yaml")
    profile["commands"].update({cmd: ["ERROR"] for cmd in failing})
    module = Vucx(profile)
    try:
        port = module.start()
        out = subprocess.run([str(app_exe), port, "--exec", "app.wait 1"], capture_output=True, text=True,
                             errors="replace", timeout=60, cwd=_CWD)
    finally:
        module.stop()
    assert says.format(port=port) in out.stdout and out.returncode == 0, out.stdout
    assert ("continuing without a device" in out.stdout) == (len(failing) == 2), out.stdout
    assert ("module stuck: DTR low" in out.stdout) == ("ATE0" in failing), out.stdout


def test_a_full_scan_list_keeps_the_strongest_devices(app_exe, tmp_path):
    """bt.scan keeps 32 devices: a repeated address is listed once and, with the list full, a stronger device
    takes the weakest one's place while a weaker one is left out; numbers and names then resolve from that list."""
    pytest.importorskip("yaml")
    from harness.vucx import Vucx, load

    profile = load("nora-w36.yaml")
    lines = ['+UBTD:C0FFEE0011%02Xp,%d,"tag%02d",0,020106' % (i, -40 - i, i) for i in range(34)]
    lines.insert(5, lines[3])
    lines += ['+UBTD:C0FFEE001199p,-90,"twin",0,020106', '+UBTD:C0FFEE001198p,-30,"twin",0,020106',
              '+UBTD:C0FFEE001197p,-31,"twin",0,020106', "OK"]
    profile["commands"]["AT+UBTD*"] = lines
    module = Vucx(profile)
    try:
        port = module.start()
        before = _run(app_exe, port, "bt.connect 1", cwd=tmp_path)
        out = _run(app_exe, port, "bt.scan", "bt.connect 33", cwd=tmp_path)
        twin = _run(app_exe, port, "bt.scan", "bt.connect twin", "bt.connect tag", cwd=tmp_path)
    finally:
        module.stop()
    assert "ERROR: no scan results yet (run bt.scan first)" in before.stdout, before.stdout
    listed = re.findall(r"^\s*\d+\s+(C0:FF:EE:00:11:[0-9A-F]{2})\s+(-\d+) dBm", out.stdout, re.M)
    assert len(listed) == 32 and len(set(listed)) == 32, out.stdout
    addrs = {a for a, _ in listed}
    assert {"C0:FF:EE:00:11:98", "C0:FF:EE:00:11:97", "C0:FF:EE:00:11:1D"} <= addrs, out.stdout
    assert not addrs & {"C0:FF:EE:00:11:99", "C0:FF:EE:00:11:1E", "C0:FF:EE:00:11:21"}, out.stdout
    assert "32 device(s)" in out.stdout and "ERROR: no device 33 in the last scan (1-32)" in out.stdout, out.stdout
    # a whole name picks the first (strongest) device with it, the start of a name must be unique
    assert "connecting to twin (C0:FF:EE:00:11:98)" in twin.stdout, twin.stdout
    assert "ERROR: 'tag' matches 30 scanned devices; use the number from bt.scan" in twin.stdout, twin.stdout


def test_a_passive_scan_list_prints_one_device_a_line(app_exe, tmp_path):
    """bt.scan passive <ms> list asks the module for a passive discovery of that length and prints each device as
    12 hex digits, public or random, its RSSI and its name (empty when it has none), with no other line but the
    count: easy for a program to read."""
    pytest.importorskip("yaml")
    from harness.vucx import Vucx, load

    profile = load("nora-w36.yaml")
    profile["commands"]["AT+UBTD*"] = ['+UBTD:C0FFEE0011AAp,-40,"tag",0,020106',
                                       '+UBTD:C0FFEE0012BBr,-60,"",0,020106', "OK"]
    module = Vucx(profile)
    try:
        port = module.start()
        out = _run(app_exe, port, "bt.scan passive 500 list", cwd=tmp_path)
    finally:
        module.stop()
    devices = re.findall(r"^([0-9A-F]{12}) (public|random) (-\d+) ?(.*)$", out.stdout, re.M)
    assert devices == [("C0FFEE0011AA", "public", "-40", "tag"), ("C0FFEE0012BB", "random", "-60", "")], out.stdout
    assert "scanning" not in out.stdout and "2 device(s)" in out.stdout, out.stdout
