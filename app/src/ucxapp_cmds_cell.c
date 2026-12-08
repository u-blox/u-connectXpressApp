/* cell.*: basic cellular module access over a PC serial port using the generic 3GPP AT commands (TS 27.007).
 * Works the same on most modules (Quectel, SIMCom, u-blox, Telit, Sierra, Nordic nRF91, ...). Only ping is
 * vendor specific. Host only; not verified against hardware yet. */

#include "ucxapp_cmd.h"

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "u_port.h"
#include "u_port_uart.h"
#include "ucxapp_platform.h"
#include "ucxapp_store.h"
#include "ucxapp_stream.h"
#include "ucxapp_vport.h"

#ifdef _WIN32
#define strcasecmp _stricmp
#define strncasecmp _strnicmp
#else
#include <strings.h>
#endif

#define RESP_SIZE 1024

static const int32_t kBauds[] = { 115200, 9600, 921600, 460800 };

static uPortUartHandle_t gUart;
static bool gOpen;
static char gPort[32];
static int32_t gBaud;
static char gMaker[64];   /* first line of ATI, used to pick the vendor ping command */
static bool gMqtt;        /* logged in to a broker by the modem's own MQTT client (cell.mqtt.connect) */

/* What the live card shows: read in command mode, kept while the port is a data link or bridged (no AT then). */
static struct {
    bool valid;
    bool answered;
    int reg;
    int act;
    int rssi;   /* dBm, 0: unknown */
    int rsrp;   /* dBm, 0: unknown */
    char maker[64];
    char oper[40];
    char ip[48];
    uint32_t atMs;
} gCard;
static uint32_t gLinkSinceMs;

enum { AT_OK = 0, AT_ERROR = 1, AT_TIMEOUT = -1 };

/* Drops what a port has waiting: until it is quiet for quietMs, and at most 300 ms, so that a port that never stops
 * talking (a log channel picked by mistake) does not hold the command forever. */
static void drain(uPortUartHandle_t h, int32_t quietMs)
{
    uint8_t scratch[64];
    uint32_t start = ucxapp_platform_tick_ms();

    while (ucxapp_platform_tick_ms() - start < 300u && ucxapp_uart_read(h, scratch, sizeof(scratch), quietMs) > 0) {
    }
}

/* Sends one command and collects the reply until OK/ERROR; keeps reading extraMs after OK for URC lines, or until
 * "until" has been seen untilCount times. A NULL cmd sends nothing: the reply to what was sent before. */
static int atCmdUntil(const char *cmd, char *resp, size_t size, int32_t timeoutMs, int32_t extraMs, const char *until,
                      int untilCount)
{
    uint8_t scratch[64];
    size_t n = 0;
    int result = AT_TIMEOUT;
    uint32_t start;

    resp[0] = '\0';
    if (cmd != NULL) {
        drain(gUart, 10);
        char line[320];
        int len = snprintf(line, sizeof(line), "%s\r", cmd);
        if (len <= 0 || (size_t)len >= sizeof(line) || ucxapp_uart_write(gUart, (const uint8_t *)line, (size_t)len) < 0) {
            return AT_TIMEOUT;
        }
    }
    start = ucxapp_platform_tick_ms();
    uint32_t doneMs = 0;
    while (ucxapp_platform_tick_ms() - start < (uint32_t)timeoutMs) {
        int32_t got = ucxapp_uart_read(gUart, scratch, sizeof(scratch), 50);
        for (int32_t i = 0; i < got && n < size - 1; i++) {
            resp[n++] = (char)scratch[i];
        }
        resp[n] = '\0';
        if (result == AT_TIMEOUT) {
            const char *connect = strstr(resp, "CONNECT");
            if (strstr(resp, "\r\nOK\r\n") != NULL || (n >= 4 && strncmp(resp, "OK\r\n", 4) == 0)) {
                result = AT_OK;
            } else if (strstr(resp, "ERROR") != NULL) {
                result = AT_ERROR;
            } else if (connect != NULL && strstr(connect, "\r\n") != NULL) {
                result = AT_OK;   /* the modem is in data mode now: no OK follows */
            }
            if (result != AT_TIMEOUT) {
                if (extraMs <= 0) {
                    break;
                }
                doneMs = ucxapp_platform_tick_ms();
            }
        } else if (ucxapp_platform_tick_ms() - doneMs >= (uint32_t)extraMs) {
            break;
        } else if (until != NULL) {
            int seen = 0;
            const char *last = NULL;
            char error[32];
            snprintf(error, sizeof(error), "%sER:", until);
            for (const char *p = strstr(resp, until); p != NULL; p = strstr(p + 1, until)) {
                seen++;
                last = p;
            }
            if ((seen >= untilCount || strstr(resp, error) != NULL) && strstr(last, "\r\n") != NULL) {
                break;   /* all replies, or the error URC (+UUPINGER:), and the last line is complete */
            }
        }
    }
    return result;
}

static int atCmd(const char *cmd, char *resp, size_t size, int32_t timeoutMs, int32_t extraMs)
{
    return atCmdUntil(cmd, resp, size, timeoutMs, extraMs, NULL, 0);
}

/* A command that takes data after the modem's ">" prompt (u-blox AT+USECMNG=0, AT+UMQTTC=9): the command, the
 * prompt (5 s), the data as it is, then the reply as atCmdUntil reads it. */
static int atPrompt(const char *cmd, const uint8_t *data, size_t len, char *resp, size_t size, int32_t timeoutMs,
                    int32_t extraMs, const char *until, int untilCount)
{
    uint8_t scratch[64];
    char line[320];
    bool prompt = false;
    int n = snprintf(line, sizeof(line), "%s\r", cmd);

    drain(gUart, 10);
    if (n <= 0 || (size_t)n >= sizeof(line) || ucxapp_uart_write(gUart, (const uint8_t *)line, (size_t)n) < 0) {
        return AT_TIMEOUT;
    }
    char seen[128];
    size_t had = 0;
    for (uint32_t start = ucxapp_platform_tick_ms(); !prompt && ucxapp_platform_tick_ms() - start < 5000u;) {
        int32_t got = ucxapp_uart_read(gUart, scratch, sizeof(scratch), 50);
        for (int32_t k = 0; k < got && !prompt; k++) {
            prompt = scratch[k] == '>';
            if (had + 1 < sizeof(seen)) {
                seen[had++] = (char)scratch[k];
                seen[had] = '\0';
            }
        }
        if (!prompt && had > 0 && strstr(seen, "ERROR") != NULL) {
            return AT_ERROR;   /* ERROR in place of the prompt */
        }
    }
    if (!prompt) {
        return AT_TIMEOUT;
    }
    for (size_t at = 0; at < len;) {
        size_t chunk = len - at < 256u ? len - at : 256u;
        if (ucxapp_uart_write(gUart, data + at, chunk) < 0) {
            return AT_TIMEOUT;
        }
        at += chunk;
    }
    return atCmdUntil(NULL, resp, size, timeoutMs, extraMs, until, untilCount);
}

/* Copies the text after "prefix" on the first line that starts with it. */
static bool field(const char *resp, const char *prefix, char *out, size_t size)
{
    size_t plen = strlen(prefix);
    const char *p = resp;

    while (*p != '\0') {
        while (*p == '\r' || *p == '\n') {
            p++;
        }
        if (strncmp(p, prefix, plen) == 0) {
            p += plen;
            while (*p == ' ') {
                p++;
            }
            size_t i = 0;
            while (*p != '\0' && *p != '\r' && *p != '\n' && i < size - 1) {
                out[i++] = *p++;
            }
            out[i] = '\0';
            return true;
        }
        while (*p != '\0' && *p != '\r' && *p != '\n') {
            p++;
        }
    }
    return false;
}

/* Prints every reply line except the echoed command and the final OK. */
static void printLines(const char *resp, const char *cmd)
{
    const char *p = resp;
    char line[200];

    while (*p != '\0') {
        while (*p == '\r' || *p == '\n') {
            p++;
        }
        size_t i = 0;
        while (*p != '\0' && *p != '\r' && *p != '\n') {
            if (i < sizeof(line) - 1) {
                line[i++] = *p;
            }
            p++;
        }
        line[i] = '\0';
        if (i > 0 && strcmp(line, "OK") != 0 && strcmp(line, cmd) != 0) {
            ucxapp_print("%s\n", line);
        }
    }
}

static bool needOpen(void)
{
    if (!gOpen) {
        ucxapp_print("ERROR: no cellular module open (use cell.open)\n");
        return false;
    }
    return true;
}

static void learnMaker(void)
{
    char resp[RESP_SIZE];

    gMaker[0] = '\0';
    if (atCmd("ATI", resp, sizeof(resp), 1000, 0) == AT_OK) {
        const char *p = resp;
        while (*p == '\r' || *p == '\n') {
            p++;
        }
        if (strncmp(p, "ATI", 3) == 0) {   /* echo */
            while (*p != '\0' && *p != '\n') {
                p++;
            }
            while (*p == '\r' || *p == '\n') {
                p++;
            }
        }
        size_t i = 0;
        while (*p != '\0' && *p != '\r' && *p != '\n' && i < sizeof(gMaker) - 1) {
            gMaker[i++] = *p++;
        }
        gMaker[i] = '\0';
    }
    /* a SARA-R5 says only "SARA-R510S-01B-00" to ATI: put the manufacturer in front for the vendor checks */
    if (atCmd("AT+CGMI", resp, sizeof(resp), 1000, 0) == AT_OK) {
        const char *p = resp;
        for (;;) {
            p += strspn(p, "\r\n");
            size_t len = strcspn(p, "\r\n");
            if (len == 0 || (len >= 2 && strncmp(p, "OK", 2) == 0)) {
                break;
            }
            if (strncmp(p, "AT", 2) != 0) {   /* skip the echo */
                char maker[32];
                snprintf(maker, sizeof(maker), "%.*s", (int)len, p);
                if (strstr(gMaker, maker) == NULL) {
                    char both[sizeof(maker) + sizeof(gMaker) + 1];
                    int n = snprintf(both, sizeof(both), "%s%s%s", maker, gMaker[0] ? " " : "", gMaker);
                    size_t keep = n < 0 ? 0 : (size_t)n < sizeof(gMaker) ? (size_t)n : sizeof(gMaker) - 1;
                    memcpy(gMaker, both, keep);
                    gMaker[keep] = '\0';
                }
                break;
            }
            p += len;
        }
    }
}

static bool openPort(const char *port, int32_t baud)
{
    char resp[RESP_SIZE];

    gUart = ucxapp_uart_open(port, baud);
    if (gUart == NULL) {
        return false;
    }
    gOpen = true;
    if (atCmd("AT", resp, sizeof(resp), 600, 0) != AT_OK) {
        ucxapp_uart_close(gUart);
        gUart = NULL;
        gOpen = false;
        return false;
    }
    (void)atCmd("ATE0", resp, sizeof(resp), 500, 0);
    if (strcmp(gPort, port) != 0) {
        memset(&gCard, 0, sizeof(gCard));   /* another modem: forget what the card showed */
    }
    snprintf(gPort, sizeof(gPort), "%s", port);
    gBaud = baud;
    learnMaker();
    return true;
}

static void closePort(void)
{
    if (gOpen) {
        ucxapp_uart_close(gUart);
    }
    gUart = NULL;
    gOpen = false;
    gMqtt = false;
    gMaker[0] = '\0';
}

/* While bridged the serial port belongs to a stream; the remote side gets the modem's AT console, or with gRelay the
 * payload of the cell.connect data link (a Wi-Fi client of the NORA module talks to the remote host over cellular). */
static ucxapp_stream_t *gStream;
static bool gRelay;

/* Transparent data mode: the modem's UART carries the TCP/UDP payload, so any stream can bridge to that port. */
static bool gDataMode;
static char gLinkPort[32];
static int32_t gLinkBaud;
enum { VENDOR_UBLOX, VENDOR_QUECTEL, VENDOR_SIMCOM, VENDOR_TELIT, VENDOR_NORDIC };
static int gVendor;
static int gSock;
static char gLinkHost[104];   /* what cell.connect opened, so a dropped link can be opened again */
static int32_t gLinkRemote;
static bool gLinkUdp;
static volatile bool gRelinking;

/* The modem is busy as a data link or with its own bridge: say so instead of probing its port. */
static bool cellBusy(void)
{
    if (gDataMode) {
        ucxapp_print("  %s: data link to %s:%d now%s (cell.disconnect or cell.open for AT commands)\n",
                     gLinkPort, gLinkHost, (int)gLinkRemote, gRelay ? ", relayed by cell.bridge" : "");
        return true;
    }
    if (gStream != NULL) {
        ucxapp_print("  %s: bridged now (cell.bridge off or cell.open for AT commands)\n", ucxapp_stream_port(gStream));
        return true;
    }
    return false;
}

static int cmdDisconnect(ucxapp_t *app, int argc, char *argv[]);

/* XPLR-IOT-1: an FT4232 gives the NORA-B106 (Zephyr shell, interface A) and the SARA-R510S (interface B). The
 * NORA-B106 drives the SARA power pin, so the SARA port stays silent until "modules SARAR5 power_on" is sent. */
#define XPLR_SARA_BOOT_MS 15000
#define XPLR_SARA_OFF_MS 5000   /* time for "modules SARAR5 power_off" to switch the SARA-R5 off */

static bool isFt4232(const ucxapp_serial_port_t *sp)
{
    return sp->vid == 0x0403 && sp->pid == 0x6011;
}

enum { XPLR_ON, XPLR_OFF, XPLR_CYCLE };

/* Switches the SARA-R5 on, off or off and on (for one that is on but no longer answers) when an XPLR-IOT-1 shell
 * answers on one of the FT4232 ports; returns that shell port. With "want", only when that port is an FT4232 port
 * too (a SARA-R5 can be behind it). */
static const char *xplrPowerOn(const ucxapp_serial_port_t *ports, int count, const char *want, int mode)
{
    const char *dev = ucxapp_device_port();
    bool candidate = want == NULL;

    for (int i = 0; i < count && !candidate; i++) {
        candidate = strcasecmp(ports[i].name, want) == 0 && isFt4232(&ports[i]);
    }
    for (int i = 0; i < count && candidate; i++) {
        const ucxapp_serial_port_t *sp = &ports[i];
        if (!isFt4232(sp) || !sp->available || (dev != NULL && strcasecmp(dev, sp->name) == 0)) {
            continue;
        }
        uPortUartHandle_t h = ucxapp_uart_open(sp->name, 115200);
        if (h == NULL) {
            continue;
        }
        char resp[256] = "";
        size_t n = 0;
        uint8_t scratch[64];
        uint32_t start = ucxapp_platform_tick_ms();

        (void)ucxapp_uart_write(h, (const uint8_t *)"\r", 1);
        while (ucxapp_platform_tick_ms() - start < 400 && strstr(resp, "uart:~$") == NULL) {
            int32_t got = ucxapp_uart_read(h, scratch, sizeof(scratch), 50);
            for (int32_t k = 0; k < got; k++) {
                if (n < sizeof(resp) - 1) {
                    resp[n++] = (char)scratch[k];
                } else {   /* keep the tail, where the prompt is */
                    memmove(resp, resp + 1, n - 1);
                    resp[n - 1] = (char)scratch[k];
                }
            }
            resp[n] = '\0';
        }
        bool shell = strstr(resp, "uart:~$") != NULL;
        if (shell) {
            static const char kOff[] = "modules SARAR5 power_off\r";
            static const char kCmd[] = "modules SARAR5 power_on\r";
            if (mode != XPLR_ON) {
                ucxapp_print(mode == XPLR_OFF ? "  %s: XPLR-IOT-1 shell, powering the SARA-R5 off\n"
                                              : "  %s: XPLR-IOT-1 shell, power cycling the SARA-R5\n", sp->name);
                (void)ucxapp_uart_write(h, (const uint8_t *)kOff, sizeof(kOff) - 1);
                ucxapp_platform_sleep_ms(XPLR_SARA_OFF_MS);
                drain(h, 300);   /* let the shell finish its reply */
            } else {
                ucxapp_print("  %s: XPLR-IOT-1 shell, powering the SARA-R5 on\n", sp->name);
            }
            if (mode != XPLR_OFF) {
                (void)ucxapp_uart_write(h, (const uint8_t *)kCmd, sizeof(kCmd) - 1);
                drain(h, 300);   /* let the shell finish its reply */
            }
        }
        ucxapp_uart_close(h);
        if (shell) {
            return sp->name;
        }
    }
    return NULL;
}

/* After xplrPowerOn: waits for one of the silent FT4232 ports (or only "want") to answer AT and leaves it open. */
static bool xplrOpenSara(const ucxapp_serial_port_t *ports, int count, const char *shell, const char *want)
{
    uint32_t start = ucxapp_platform_tick_ms();

    while (ucxapp_platform_tick_ms() - start < XPLR_SARA_BOOT_MS) {
        for (int i = 0; i < count; i++) {
            const ucxapp_serial_port_t *sp = &ports[i];
            if (want != NULL ? strcasecmp(sp->name, want) != 0
                             : !isFt4232(sp) || !sp->available || strcasecmp(sp->name, shell) == 0) {
                continue;
            }
            if (openPort(sp->name, 115200)) {
                char resp[RESP_SIZE];
                /* a NORA-W36 EVK is an FT4232 too and answers AT+CGMI: only a 3GPP modem has AT+CFUN */
                if (atCmd("AT+CFUN?", resp, sizeof(resp), 1000, 0) == AT_OK) {
                    return true;
                }
                closePort();
            }
        }
        ucxapp_platform_sleep_ms(500);
    }
    return false;
}

/* XPLR-IOT-1: power the SARA-R5 on and open it; a SARA-R5 that stays silent (hung) is power cycled once. */
static bool xplrBringUp(const ucxapp_serial_port_t *ports, int count, const char *want)
{
    const char *shell = xplrPowerOn(ports, count, want, XPLR_ON);

    if (shell == NULL) {
        return false;
    }
    if (xplrOpenSara(ports, count, shell, want)) {
        return true;
    }
    ucxapp_print("  the SARA-R5 does not answer\n");
    shell = xplrPowerOn(ports, count, want, XPLR_CYCLE);
    return shell != NULL && xplrOpenSara(ports, count, shell, want);
}

/* cell.power: the XPLR-IOT-1 SARA-R5 power, e.g. on for EasyFlash on its port and a cycle after an update. */
static int cmdPower(ucxapp_t *app, int argc, char *argv[])
{
    static ucxapp_serial_port_t ports[32];
    static const char *const kModes[] = { "on", "off", "cycle" };
    int mode = -1;
    char port[32] = "";

    (void)app;
    for (int i = 0; argc == 2 && i < 3; i++) {
        mode = strcasecmp(argv[1], kModes[i]) == 0 ? i : mode;
    }
    if (mode < 0) {
        return UCXAPP_ERR_USAGE;
    }
    if (gDataMode || gStream != NULL) {
        ucxapp_print("ERROR: the cellular module is in use:\n");
        (void)cellBusy();
        return UCXAPP_ERR_FAILED;
    }
    if (gOpen) {
        snprintf(port, sizeof(port), "%s", gPort);
        closePort();
    }
    int count = ucxapp_platform_list_serial_ports(ports, 32);
    const char *shell = xplrPowerOn(ports, count, NULL, mode);
    if (shell == NULL) {
        ucxapp_print("ERROR: no XPLR-IOT-1 shell (uart:~$) on an FT4232 port; cell.power is for its SARA-R5\n");
        return UCXAPP_ERR_FAILED;
    }
    if (mode == XPLR_OFF) {
        ucxapp_print("SARA-R5 off%s%s%s\n", port[0] ? " (" : "", port, port[0] ? " closed)" : "");
        return UCXAPP_OK;
    }
    if (!xplrOpenSara(ports, count, shell, port[0] ? port : NULL)) {
        ucxapp_print("ERROR: the SARA-R5 does not answer after power %s (try cell.power cycle)\n", kModes[mode]);
        return UCXAPP_ERR_FAILED;
    }
    snprintf(port, sizeof(port), "%s", gPort);
    closePort();
    ucxapp_print("SARA-R5 on, answering on %s (free for EasyFlash; cell.open %s for AT commands)\n", port, port);
    return UCXAPP_OK;
}

/* ---- commands ---- */

static int cmdDetect(ucxapp_t *app, int argc, char *argv[])
{
    static ucxapp_serial_port_t ports[32];
    bool onlyVirt = argc == 2 && ucxapp_vport_is(argv[1]);
    int count = onlyVirt ? 0 : ucxapp_platform_list_serial_ports(ports, 32);
    int found = 0;
    bool cellFound = false;

    if (argc > 2) {
        return UCXAPP_ERR_USAGE;
    }
    if (gOpen) {   /* the scan shares the open modem's UART: list that one only */
        ucxapp_print("  %s: AT module at %d baud, open now: %s\n1 AT port(s) found\n", gPort, (int)gBaud, gMaker);
        return UCXAPP_OK;
    }
    if ((argc == 1 || strcasecmp(argv[1], gDataMode ? gLinkPort : gStream != NULL ? ucxapp_stream_port(gStream) : "") == 0) &&
        cellBusy()) {
        ucxapp_print("1 AT port(s) found\n");
        return UCXAPP_OK;
    }
    for (int i = 0; i < count; i++) {
        const ucxapp_serial_port_t *sp = &ports[i];
        if (argc == 2 ? strcasecmp(sp->name, argv[1]) != 0 : ucxapp_port_skip(sp)) {
            continue;
        }
        for (size_t b = 0; b < sizeof(kBauds) / sizeof(kBauds[0]); b++) {
            if (openPort(sp->name, kBauds[b])) {
                char resp[RESP_SIZE];
                ucxapp_print("  %s%s%s%s: ", sp->name, sp->desc[0] ? " (" : "", sp->desc, sp->desc[0] ? ")" : "");
                ucxapp_print("AT module at %d baud: %s\n", (int)kBauds[b], gMaker);
                cellFound = cellFound || atCmd("AT+CGMI", resp, sizeof(resp), 1000, 0) == AT_OK;
                closePort();
                found++;
                break;
            }
        }
    }
    if (!cellFound && !onlyVirt) {
        if (xplrBringUp(ports, count, argc == 2 ? argv[1] : NULL)) {
            ucxapp_print("  %s: AT module at 115200 baud: %s\n", gPort, gMaker);
            closePort();
            found++;
        }
    }
    /* a virtual module gets the simulated SARA-R5 (virt:cell) */
    if ((onlyVirt || (argc == 1 && ucxapp_module_is_virtual(app))) && openPort(UCXAPP_VPORT_CELL, 115200)) {
        ucxapp_print("  %s (%s): AT module at 115200 baud: %s\n", UCXAPP_VPORT_CELL,
                     ucxapp_vport_desc(UCXAPP_VPORT_CELL), gMaker);
        closePort();
        found++;
    }
    ucxapp_print("%d AT port(s) found\n", found);
    return found > 0 ? UCXAPP_OK : UCXAPP_ERR_FAILED;
}

static bool escapeDataMode(const char *port, int32_t baud);

/* A modem still in transparent mode after an app ended without cell.disconnect: escape and close its socket. */
static bool openLeftLink(const char *port, int32_t baud)
{
    char resp[RESP_SIZE];

    if (ucxapp_vport_is(port) || !escapeDataMode(port, baud) || !openPort(port, baud)) {
        return false;
    }
    if (strstr(gMaker, "u-blox") != NULL) {
        for (int sock = 0; sock < 7; sock++) {
            char cmd[24];
            snprintf(cmd, sizeof(cmd), "AT+USOCL=%d", sock);
            (void)atCmd(cmd, resp, sizeof(resp), 3000, 0);
        }
    } else if (strstr(gMaker, "Quectel") != NULL) {
        (void)atCmd("AT+QICLOSE=0", resp, sizeof(resp), 10000, 0);
    }
    ucxapp_print("note: %s was still a data link (an app ended without cell.disconnect); closed it\n", port);
    return true;
}

static int cmdOpen(ucxapp_t *app, int argc, char *argv[])
{
    int32_t baud = 115200;

    if (argc > 3 || (argc == 3 && (!ucxapp_parse_int(argv[2], &baud) || baud <= 0))) {
        return UCXAPP_ERR_USAGE;
    }
    if (gOpen) {
        if (argc == 1 || strcasecmp(argv[1], gPort) == 0) {
            ucxapp_print("cellular module already open on %s: %s\n", gPort, gMaker);
            return UCXAPP_OK;
        }
        ucxapp_print("ERROR: already open on %s (cell.close first)\n", gPort);
        return UCXAPP_ERR_FAILED;
    }
    if (gDataMode || gStream != NULL) {
        const char *busy = gDataMode ? gLinkPort : ucxapp_stream_port(gStream);
        if (argc == 2 && strcasecmp(argv[1], busy) != 0) {
            ucxapp_print("ERROR: the cellular module is in use:\n");
            (void)cellBusy();
            return UCXAPP_ERR_FAILED;
        }
        /* cell.open is for AT commands: end the data link or the bridge that holds the port */
        if (gDataMode) {
            ucxapp_print("ending the data link to %s:%d\n", gLinkHost, (int)gLinkRemote);
            int r = cmdDisconnect(app, 1, argv);
            if (r != UCXAPP_OK) {
                return r;
            }
        } else {
            char port[32];
            int32_t sbaud = ucxapp_stream_baud(gStream);
            snprintf(port, sizeof(port), "%s", busy);
            ucxapp_print("stopping the cell bridge on %s\n", port);
            ucxapp_stream_close(gStream);
            gStream = NULL;
            if (!openPort(port, sbaud)) {
                ucxapp_print("ERROR: no AT response on %s after the bridge\n", port);
                return UCXAPP_ERR_FAILED;
            }
        }
        ucxapp_print("cellular module open on %s at %d baud: %s\n", gPort, (int)gBaud, gMaker);
        return UCXAPP_OK;
    }
    if (argc == 1) {
        static ucxapp_serial_port_t ports[32];
        int count = ucxapp_platform_list_serial_ports(ports, 32);
        char resp[RESP_SIZE];

        /* A virtual module gets the simulated SARA-R5 first: the demo attaches and connects on whatever it opens,
         * which must never be a real modem that happens to be plugged in (cell.open <port> still reaches it). */
        if (ucxapp_module_is_virtual(app)) {
            (void)openPort(UCXAPP_VPORT_CELL, baud);
        }
        for (int i = 0; i < count && !gOpen; i++) {
            const char *dev = ucxapp_device_port();

            if (ucxapp_port_skip(&ports[i]) || (dev != NULL && strcasecmp(dev, ports[i].name) == 0)) {
                continue;
            }
            for (size_t b = 0; b < sizeof(kBauds) / sizeof(kBauds[0]) && !openPort(ports[i].name, kBauds[b]); b++) {
            }
            /* a NORA module answers AT too, but has no 3GPP identification */
            if (gOpen && atCmd("AT+CGMI", resp, sizeof(resp), 1000, 0) != AT_OK) {
                closePort();
            }
        }
        if (!gOpen) {
            (void)xplrBringUp(ports, count, NULL);
        }
        if (!gOpen) {
            ucxapp_print("ERROR: no cellular module found (cell.open <port>)\n");
            return UCXAPP_ERR_FAILED;
        }
    } else if (!openPort(argv[1], baud) && !openLeftLink(argv[1], baud)) {
        static ucxapp_serial_port_t ports[32];
        int count = ucxapp_vport_is(argv[1]) ? 0 : ucxapp_platform_list_serial_ports(ports, 32);

        if (!xplrBringUp(ports, count, argv[1])) {
            ucxapp_print("ERROR: no AT response on %s at %d baud\n", argv[1], (int)baud);
            return UCXAPP_ERR_FAILED;
        }
    }
    ucxapp_print("cellular module open on %s at %d baud: %s\n", gPort, (int)gBaud, gMaker);
    return UCXAPP_OK;
}

static int cmdClose(ucxapp_t *app, int argc, char *argv[])
{
    (void)app;
    (void)argc;
    (void)argv;
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    closePort();
    ucxapp_print("closed\n");
    return UCXAPP_OK;
}

static const char *regText(int stat)
{
    switch (stat) {
    case 0: return "not registered";
    case 1: return "registered (home)";
    case 2: return "searching";
    case 3: return "denied";
    case 5: return "registered (roaming)";
    default: return "unknown";
    }
}

/* Registration state from +CEREG (LTE), or +CREG when LTE is not registered; -1 when the modem does not say. */
static int regState(void)
{
    static const char *const kCmd[] = { "AT+CEREG?", "AT+CREG?" };
    static const char *const kTag[] = { "+CEREG:", "+CREG:" };
    char resp[RESP_SIZE];
    char v[160];
    int state = -1;

    for (int i = 0; i < 2 && state != 1 && state != 5; i++) {
        if (atCmd(kCmd[i], resp, sizeof(resp), 2000, 0) == AT_OK && field(resp, kTag[i], v, sizeof(v))) {
            const char *comma = strchr(v, ',');
            int stat = comma ? atoi(comma + 1) : atoi(v);
            state = state < 0 || stat == 1 || stat == 5 || stat == 3 ? stat : state;
        }
    }
    return state;
}

/* Network name from +COPS: <mode>[,<format>,"<oper>"[,<act>]]; false when not on a network. */
static bool operatorName(const char *cops, char *out, size_t size)
{
    const char *q = strchr(cops, '"');
    const char *e = q != NULL ? strchr(q + 1, '"') : NULL;

    if (e == NULL || e == q + 1) {
        return false;
    }
    snprintf(out, size, "%.*s", (int)(e - q - 1), q + 1);
    return true;
}

/* First non-zero address of context 1: +CGPADDR: 1,"10.0.0.5" or 1,"0.0.0.0 <IPv6>" as a SARA-R5 gives it. */
static bool pdpAddress(char *out, size_t size)
{
    char resp[RESP_SIZE];
    char v[160];

    out[0] = '\0';
    if (atCmd("AT+CGPADDR=1", resp, sizeof(resp), 3000, 0) != AT_OK || !field(resp, "+CGPADDR:", v, sizeof(v))) {
        return false;
    }
    for (const char *p = strchr(v, ','); p != NULL && *p != '\0';) {
        p += strspn(p, ", \"");
        size_t len = strcspn(p, ", \"");
        if (len == 0) {
            break;
        }
        if (strspn(p, "0.:") < len) {   /* 0.0.0.0 and :: are no address */
            snprintf(out, size, "%.*s", (int)len, p);
            return true;
        }
        p += len;
    }
    return false;
}

/* Why the network refused: +CEER: "EMM cause",15,"No suitable cells in tracking area" without the quotes. */
static void printRejectCause(void)
{
    char resp[RESP_SIZE];
    char v[160];

    if (atCmd("AT+CEER", resp, sizeof(resp), 2000, 0) == AT_OK && field(resp, "+CEER:", v, sizeof(v))) {
        char clean[160];
        size_t n = 0;
        for (const char *p = v; *p != '\0' && n < sizeof(clean) - 1; p++) {
            if (*p == ',') {
                clean[n++] = ' ';
            } else if (*p != '"') {
                clean[n++] = *p;
            }
        }
        clean[n] = '\0';
        ucxapp_print("Reason:    %s\n", clean);
    }
}

static int cmdStatus(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char v[160];
    char name[64];
    (void)app;
    (void)argc;
    (void)argv;

    if (!gOpen && (gDataMode || gStream != NULL)) {
        ucxapp_print("cellular module busy, no AT commands:\n");
        (void)cellBusy();
        return UCXAPP_OK;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("Port:      %s at %d baud\n", gPort, (int)gBaud);
    ucxapp_print("Module:    %s\n", gMaker[0] ? gMaker : "?");
    if (atCmd("AT+CPIN?", resp, sizeof(resp), 3000, 0) == AT_OK && field(resp, "+CPIN:", v, sizeof(v))) {
        ucxapp_print("SIM:       %s\n", v);
    } else {
        ucxapp_print("SIM:       not ready or missing\n");
    }
    if (atCmd("AT+CCID", resp, sizeof(resp), 2000, 0) == AT_OK &&
        (field(resp, "+CCID:", v, sizeof(v)) || field(resp, "+ICCID:", v, sizeof(v)))) {
        ucxapp_print("ICCID:     %s\n", v);
    }
    if (atCmd("AT+CSQ", resp, sizeof(resp), 2000, 0) == AT_OK && field(resp, "+CSQ:", v, sizeof(v))) {
        int rssi = atoi(v);
        if (rssi >= 0 && rssi < 99) {
            ucxapp_print("Signal:    %d dBm (CSQ %d)\n", -113 + 2 * rssi, rssi);
        } else {
            ucxapp_print("Signal:    unknown\n");
        }
    }
    int stat = regState();
    if (stat >= 0) {
        ucxapp_print("Network:   %s\n", regText(stat));
        if (stat == 3) {
            printRejectCause();
        }
    }
    if (atCmd("AT+COPS?", resp, sizeof(resp), 3000, 0) == AT_OK && field(resp, "+COPS:", v, sizeof(v))) {
        ucxapp_print("Operator:  %s\n", operatorName(v, name, sizeof(name)) ? name : "none");
    }
    ucxapp_print("IP:        %s\n", pdpAddress(v, sizeof(v)) ? v : "none");
    return UCXAPP_OK;
}

/* cell.at <command...>: send a raw AT command and print the reply. */
static int cmdAt(ucxapp_t *app, int argc, char *argv[])
{
    char cmd[256];
    char resp[RESP_SIZE];
    size_t pos = 0;
    (void)app;

    if (argc < 2) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    for (int i = 1; i < argc && pos < sizeof(cmd) - 1; i++) {
        pos += (size_t)snprintf(cmd + pos, sizeof(cmd) - pos, "%s%s", i > 1 ? " " : "", argv[i]);
    }
    /* network selection, scan and attach may take up to 3 minutes (TS 27.007) */
    bool slow = strncasecmp(cmd, "AT+COPS=", 8) == 0 || strncasecmp(cmd, "AT+CGATT=", 9) == 0 ||
                strncasecmp(cmd, "AT+CGACT=", 9) == 0;
    int r = atCmd(cmd, resp, sizeof(resp), slow ? 180000 : 10000, 0);
    printLines(resp, cmd);
    if (r == AT_TIMEOUT) {
        ucxapp_print("(no final response)\n");
    }
    return r == AT_OK ? UCXAPP_OK : UCXAPP_ERR_FAILED;
}

/* cell.apn [apn [ip|ipv6|ipv4v6]]: show or set the default PDP context (cid 1). */
static int cmdApn(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char cmd[160];
    (void)app;

    if (argc > 3) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (argc == 1) {
        int r = atCmd("AT+CGDCONT?", resp, sizeof(resp), 3000, 0);
        printLines(resp, "AT+CGDCONT?");
        return r == AT_OK ? UCXAPP_OK : UCXAPP_ERR_FAILED;
    }
    const char *type = "IP";
    if (argc == 3) {
        if (strcasecmp(argv[2], "ipv6") == 0) {
            type = "IPV6";
        } else if (strcasecmp(argv[2], "ipv4v6") == 0) {
            type = "IPV4V6";
        } else if (strcasecmp(argv[2], "ip") != 0) {
            return UCXAPP_ERR_USAGE;
        }
    }
    snprintf(cmd, sizeof(cmd), "AT+CGDCONT=1,\"%s\",\"%s\"", type, argv[1]);
    if (atCmd(cmd, resp, sizeof(resp), 3000, 0) != AT_OK) {
        ucxapp_print("ERROR: APN not accepted\n");
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("APN set to %s (%s)\n", argv[1], type);
    return UCXAPP_OK;
}

/* cell.attach [on|off]: full functionality, packet attach and PDP context 1. Without argument shows the state. */
static int cmdAttach(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char v[160];
    (void)app;

    if (argc > 2 || (argc == 2 && strcmp(argv[1], "on") != 0 && strcmp(argv[1], "off") != 0)) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (argc == 1) {
        if (atCmd("AT+CGATT?", resp, sizeof(resp), 3000, 0) == AT_OK && field(resp, "+CGATT:", v, sizeof(v))) {
            ucxapp_print("packet service: %s\n", atoi(v) == 1 ? "attached" : "detached");
            return UCXAPP_OK;
        }
        return UCXAPP_ERR_FAILED;
    }
    if (strcmp(argv[1], "off") == 0) {
        if (strstr(gMaker, "u-blox") != NULL) {
            (void)atCmd("AT+UPSDA=0,4", resp, sizeof(resp), 30000, 0);
        }
        (void)atCmd("AT+CGACT=0,1", resp, sizeof(resp), 10000, 0);
        int r = atCmd("AT+CGATT=0", resp, sizeof(resp), 30000, 0);
        ucxapp_print(r == AT_OK ? "detached\n" : "ERROR: detach failed\n");
        return r == AT_OK ? UCXAPP_OK : UCXAPP_ERR_FAILED;
    }
    (void)atCmd("AT+CFUN=1", resp, sizeof(resp), 15000, 0);
    ucxapp_print("attaching (can take a few minutes)...\n");
    if (atCmd("AT+CGATT=1", resp, sizeof(resp), 180000, 0) != AT_OK) {
        ucxapp_print("ERROR: attach failed (check SIM, APN and signal with cell.status)\n");
        return UCXAPP_ERR_FAILED;
    }
    /* many modems (SARA-R5 among them) say OK at once and attach in the background */
    uint32_t start = ucxapp_platform_tick_ms();
    uint32_t shown = start;
    int stat = -1;
    bool attached = false;
    while (!attached && ucxapp_platform_tick_ms() - start < 180000) {
        attached = atCmd("AT+CGATT?", resp, sizeof(resp), 3000, 0) == AT_OK && field(resp, "+CGATT:", v, sizeof(v)) &&
                   atoi(v) == 1;
        if (!attached) {
            stat = regState();
            if (stat == 3) {
                break;
            }
            if (ucxapp_platform_tick_ms() - shown >= 10000) {
                shown = ucxapp_platform_tick_ms();
                ucxapp_print("  %s (%u s)\n", regText(stat), (unsigned)((shown - start) / 1000));
            }
            ucxapp_platform_sleep_ms(1000);
        }
    }
    if (!attached) {
        ucxapp_print("ERROR: not attached: %s\n", regText(stat));
        printRejectCause();
        return UCXAPP_ERR_FAILED;
    }
    (void)atCmd("AT+CGACT=1,1", resp, sizeof(resp), 180000, 0);   /* already active on modems that do it at attach */
    if (!pdpAddress(v, sizeof(v))) {
        ucxapp_print("ERROR: attached, but context 1 has no IP address (check the APN with cell.apn)\n");
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("attached, IP %s\n", v);
    /* u-blox: ping and sockets use the internal IP stack, which runs on PSD profile 0 mapped to context 1 */
    if (strstr(gMaker, "u-blox") != NULL &&
        !(atCmd("AT+UPSND=0,8", resp, sizeof(resp), 3000, 0) == AT_OK && strstr(resp, "+UPSND: 0,8,1") != NULL)) {
        char type[160] = "";
        if (atCmd("AT+CGDCONT?", resp, sizeof(resp), 3000, 0) == AT_OK && field(resp, "+CGDCONT: 1,", type, sizeof(type))) {
            (void)atCmd(strstr(type, "IPV4V6") != NULL ? "AT+UPSD=0,0,2" : strstr(type, "IPV6") != NULL ? "AT+UPSD=0,0,1"
                                                                                                   : "AT+UPSD=0,0,0",
                        resp, sizeof(resp), 3000, 0);
        }
        (void)atCmd("AT+UPSD=0,100,1", resp, sizeof(resp), 3000, 0);
        if (atCmd("AT+UPSDA=0,3", resp, sizeof(resp), 180000, 0) != AT_OK) {
            ucxapp_print("ERROR: the internal IP stack did not start (AT+UPSDA=0,3); ping and sockets will fail\n");
            return UCXAPP_ERR_FAILED;
        }
    }
    return UCXAPP_OK;
}

/* ---- everyday setup without AT commands ---- */

static bool isUblox(void)
{
    if (strstr(gMaker, "u-blox") == NULL) {
        ucxapp_print("ERROR: only for u-blox modules (this is '%s'); use cell.at\n", gMaker);
        return false;
    }
    return true;
}

/* The reply line of a query, without the echo and without a "+XXX: " prefix. */
static bool answer(const char *cmd, char *out, size_t size, int32_t timeoutMs)
{
    char resp[RESP_SIZE];

    out[0] = '\0';
    if (atCmd(cmd, resp, sizeof(resp), timeoutMs, 0) != AT_OK) {
        return false;
    }
    for (const char *p = resp; *p != '\0';) {
        p += strspn(p, "\r\n");
        size_t len = strcspn(p, "\r\n");
        if (len == 0) {
            break;
        }
        if (strncmp(p, "OK", 2) != 0 && strncmp(p, "AT", 2) != 0) {
            const char *colon = p[0] == '+' ? memchr(p, ':', len) : NULL;
            if (colon != NULL) {
                len -= (size_t)(colon + 1 - p);
                p = colon + 1;
                while (len > 0 && *p == ' ') {
                    p++;
                    len--;
                }
            }
            snprintf(out, size, "%.*s", (int)len, p);
            return true;
        }
        p += len;
    }
    return false;
}

/* After a modem reboot: waits until it answers AT again and turns the echo off. */
static bool waitAt(uint32_t ms)
{
    char resp[RESP_SIZE];
    uint32_t start = ucxapp_platform_tick_ms();

    ucxapp_platform_sleep_ms(1000);
    while (ucxapp_platform_tick_ms() - start < ms) {
        if (atCmd("AT", resp, sizeof(resp), 500, 0) == AT_OK) {
            (void)atCmd("ATE0", resp, sizeof(resp), 500, 0);
            return true;
        }
        ucxapp_platform_sleep_ms(500);
    }
    ucxapp_print("ERROR: no answer from the modem %u s after the reboot\n", (unsigned)(ms / 1000));
    return false;
}

/* u-blox: RAT and MNO profile changes need the modem off the network (AT+CFUN=0) */
static bool radioOff(void)
{
    char resp[RESP_SIZE];

    if (atCmd("AT+CFUN=0", resp, sizeof(resp), 30000, 0) != AT_OK) {
        ucxapp_print("ERROR: the modem did not leave the network (AT+CFUN=0)\n");
        return false;
    }
    return true;
}

static bool rebootModem(void)
{
    char resp[RESP_SIZE];

    ucxapp_print("rebooting the modem...\n");
    if (atCmd(strstr(gMaker, "u-blox") != NULL ? "AT+CFUN=16" : "AT+CFUN=1,1", resp, sizeof(resp), 15000, 0) != AT_OK) {
        ucxapp_print("ERROR: reboot not accepted\n");
        return false;
    }
    return waitAt(30000);
}

/* cell.info: who the modem and the SIM are. */
static int cmdInfo(ucxapp_t *app, int argc, char *argv[])
{
    static const struct {
        const char *label;
        const char *cmd;
    } kRows[] = {
        { "Maker:     ", "AT+CGMI" }, { "Model:     ", "AT+CGMM" }, { "Firmware:  ", "AT+CGMR" },
        { "IMEI:      ", "AT+CGSN" }, { "IMSI:      ", "AT+CIMI" }, { "ICCID:     ", "AT+CCID" },
    };
    char v[160];
    (void)app;
    (void)argv;

    if (argc != 1) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    for (size_t i = 0; i < sizeof(kRows) / sizeof(kRows[0]); i++) {
        ucxapp_print("%s%s\n", kRows[i].label, answer(kRows[i].cmd, v, sizeof(v), 2000) ? v : "-");
    }
    return UCXAPP_OK;
}

/* cell.signal: RSSI from +CSQ, RSRP and RSRQ from +CESQ (TS 27.007). */
static int cmdSignal(ucxapp_t *app, int argc, char *argv[])
{
    char v[160];
    bool any = false;
    (void)app;
    (void)argv;

    if (argc != 1) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (answer("AT+CSQ", v, sizeof(v), 2000)) {
        int rssi = atoi(v);
        if (rssi >= 0 && rssi < 99) {
            ucxapp_print("RSSI:      %d dBm (CSQ %d)\n", -113 + 2 * rssi, rssi);
            any = true;
        }
    }
    if (answer("AT+CESQ", v, sizeof(v), 2000)) {
        int f[6] = { 99, 99, 255, 255, 255, 255 };
        const char *p = v;
        for (int i = 0; i < 6 && p != NULL; i++) {
            f[i] = atoi(p);
            p = strchr(p, ',');
            p = p != NULL ? p + 1 : NULL;
        }
        if (f[5] != 255) {
            int rsrp = -141 + f[5];   /* 0: below -140 dBm, 97: -44 dBm and above */
            ucxapp_print("RSRP:      %d dBm (%s)\n", rsrp,
                         rsrp >= -90 ? "excellent" : rsrp >= -105 ? "good" : rsrp >= -115 ? "fair" : "poor");
            any = true;
        }
        if (f[4] != 255) {
            ucxapp_print("RSRQ:      %.1f dB\n", -20.0 + 0.5 * f[4]);   /* 0: below -19.5 dB, 34: -3 dB and above */
        }
    }
    if (!any) {
        ucxapp_print("no signal (not on a network yet; see cell.status)\n");
    }
    return UCXAPP_OK;
}

static const char *actText(int act)
{
    switch (act) {
    case 0: return "GSM";
    case 2: return "UMTS";
    case 3: return "EDGE";
    case 7: return "LTE/LTE-M";
    case 8: return "EC-GSM";
    case 9: return "NB-IoT";
    default: return "?";
    }
}

/* cell.operator [scan|auto|<mccmnc>]: show, list or choose the network. */
static int cmdOperator(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char v[160];
    char name[64];
    (void)app;

    if (argc > 2) {
        return UCXAPP_ERR_USAGE;
    }
    if (argc == 2 && strcasecmp(argv[1], "scan") != 0 && strcasecmp(argv[1], "auto") != 0 &&
        (strlen(argv[1]) < 5 || strlen(argv[1]) > 6 || strspn(argv[1], "0123456789") != strlen(argv[1]))) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (argc == 1) {
        if (!answer("AT+COPS?", v, sizeof(v), 3000)) {
            ucxapp_print("ERROR: no operator information\n");
            return UCXAPP_ERR_FAILED;
        }
        int mode = atoi(v);
        const char *last = strrchr(v, ',');
        bool named = operatorName(v, name, sizeof(name));
        ucxapp_print("Operator:  %s\n", named ? name : "none");
        if (named && last != NULL && strchr(last, '"') == NULL) {
            ucxapp_print("Access:    %s\n", actText(atoi(last + 1)));
        }
        ucxapp_print("Selection: %s\n", mode == 0 ? "automatic" : mode == 1 ? "manual" : mode == 2 ? "off the network" : "?");
        return UCXAPP_OK;
    }
    if (strcasecmp(argv[1], "scan") == 0) {
        ucxapp_print("scanning (up to 3 minutes)...\n");
        if (atCmd("AT+COPS=?", resp, sizeof(resp), 180000, 0) != AT_OK || !field(resp, "+COPS:", v, sizeof(v))) {
            ucxapp_print("ERROR: scan failed (the modem may be busy registering; try cell.operator auto or later)\n");
            return UCXAPP_ERR_FAILED;
        }
        /* (<stat>,"<long>","<short>","<numeric>"[,<act>]),... then the supported modes and formats */
        static const char *const kStat[] = { "unknown", "available", "current", "forbidden" };
        int count = 0;
        for (const char *p = strchr(v, '('); p != NULL; p = strchr(p + 1, '(')) {
            const char *end = strchr(p, ')');
            char longName[40];
            char numeric[12];
            if (end == NULL || strchr(p, '"') == NULL || strchr(p, '"') > end) {
                continue;
            }
            int stat = atoi(p + 1);
            if (!operatorName(p, longName, sizeof(longName))) {
                continue;
            }
            const char *q = p;
            for (int i = 0; i < 5 && q != NULL && q < end; i++) {   /* the 3rd quoted string is the MCC/MNC */
                q = strchr(q + 1, '"');
            }
            const char *qe = q != NULL ? strchr(q + 1, '"') : NULL;
            snprintf(numeric, sizeof(numeric), "%.*s", q != NULL && qe != NULL && qe < end ? (int)(qe - q - 1) : 0,
                     q != NULL ? q + 1 : "");
            const char *act = memchr(qe != NULL ? qe : p, ',', (size_t)(end - (qe != NULL ? qe : p)));
            ucxapp_print("  %-7s %-20s %-10s %s\n", numeric, longName, act != NULL ? actText(atoi(act + 1)) : "",
                         stat >= 0 && stat <= 3 ? kStat[stat] : "?");
            count++;
            p = end;
        }
        ucxapp_print("%d network(s) found\n", count);
        return UCXAPP_OK;
    }
    char cmd[40];
    if (strcasecmp(argv[1], "auto") == 0) {
        snprintf(cmd, sizeof(cmd), "AT+COPS=0");
    } else {
        snprintf(cmd, sizeof(cmd), "AT+COPS=1,2,\"%s\"", argv[1]);
    }
    ucxapp_print("registering (up to 3 minutes)...\n");
    if (atCmd(cmd, resp, sizeof(resp), 180000, 0) != AT_OK) {
        ucxapp_print("ERROR: the network did not accept the modem\n");
        printRejectCause();
        return UCXAPP_ERR_FAILED;
    }
    if (answer("AT+COPS?", v, sizeof(v), 3000) && operatorName(v, name, sizeof(name))) {
        ucxapp_print("on %s\n", name);
    } else {
        ucxapp_print("selection set; registration continues in the background (cell.status)\n");
    }
    return UCXAPP_OK;
}

/* cell.radio [on|off|reboot]: full function, airplane mode (+CFUN=4) or a modem restart. */
static int cmdRadio(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char v[160];
    (void)app;

    if (argc > 2 || (argc == 2 && strcmp(argv[1], "on") != 0 && strcmp(argv[1], "off") != 0 &&
                     strcmp(argv[1], "reboot") != 0)) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (argc == 1) {
        if (!answer("AT+CFUN?", v, sizeof(v), 3000)) {
            return UCXAPP_ERR_FAILED;
        }
        int fun = atoi(v);
        ucxapp_print("radio: %s\n", fun == 1 ? "on" : fun == 4 ? "off (airplane mode)" : fun == 0 ? "off (minimum)" : v);
        return UCXAPP_OK;
    }
    if (strcmp(argv[1], "reboot") == 0) {
        if (!rebootModem()) {
            return UCXAPP_ERR_FAILED;
        }
        ucxapp_print("modem restarted\n");
        return UCXAPP_OK;
    }
    bool on = strcmp(argv[1], "on") == 0;
    if (atCmd(on ? "AT+CFUN=1" : "AT+CFUN=4", resp, sizeof(resp), 30000, 0) != AT_OK) {
        ucxapp_print("ERROR: the modem refused\n");
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print(on ? "radio on\n" : "radio off (airplane mode)\n");
    return UCXAPP_OK;
}

/* cell.rat [ltem] [nbiot] [2g]: u-blox radio access technology, in order of preference (+URAT). */
static int cmdRat(ucxapp_t *app, int argc, char *argv[])
{
    static const struct {
        const char *name;
        int urat;
    } kRat[] = { { "2g", 9 }, { "ltem", 7 }, { "nbiot", 8 } };
    char resp[RESP_SIZE];
    char v[160];
    char cmd[40] = "AT+URAT=";
    (void)app;

    if (argc > 4) {
        return UCXAPP_ERR_USAGE;
    }
    for (int i = 1; i < argc; i++) {
        size_t k = 0;
        while (k < sizeof(kRat) / sizeof(kRat[0]) && strcasecmp(argv[i], kRat[k].name) != 0) {
            k++;
        }
        if (k == sizeof(kRat) / sizeof(kRat[0])) {
            return UCXAPP_ERR_USAGE;
        }
        size_t n = strlen(cmd);
        snprintf(cmd + n, sizeof(cmd) - n, "%s%d", i > 1 ? "," : "", kRat[k].urat);
    }
    if (!needOpen() || !isUblox()) {
        return UCXAPP_ERR_FAILED;
    }
    if (argc > 1) {
        if (!radioOff()) {
            return UCXAPP_ERR_FAILED;
        }
        bool ok = atCmd(cmd, resp, sizeof(resp), 5000, 0) == AT_OK;
        (void)atCmd("AT+CFUN=1", resp, sizeof(resp), 30000, 0);
        if (!ok) {
            ucxapp_print("ERROR: the modem does not support that combination\n");
            return UCXAPP_ERR_FAILED;
        }
    }
    if (!answer("AT+URAT?", v, sizeof(v), 3000)) {
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("RAT:      ");
    for (const char *p = v; p != NULL; p = strchr(p, ',')) {
        p += *p == ',' ? 1 : 0;
        int urat = atoi(p);
        const char *name = NULL;
        for (size_t k = 0; k < sizeof(kRat) / sizeof(kRat[0]); k++) {
            name = kRat[k].urat == urat ? kRat[k].name : name;
        }
        if (name != NULL) {
            ucxapp_print(" %s", name);
        } else {
            ucxapp_print(" %d", urat);
        }
    }
    ucxapp_print("%s\n", argc > 1 ? " (set; registering again)" : "");
    return UCXAPP_OK;
}

/* cell.profile [global|europe|sim|<n>]: u-blox MNO profile (+UMNOPROF); a change reboots the modem. */
static int cmdProfile(ucxapp_t *app, int argc, char *argv[])
{
    static const struct {
        const char *name;
        int id;
    } kProf[] = { { "sim", 1 }, { "at&t", 2 }, { "verizon", 3 }, { "telstra", 4 }, { "t-mobile", 5 },
                  { "vodafone", 19 }, { "dt", 31 }, { "global", 90 }, { "europe", 100 } };
    char resp[RESP_SIZE];
    char v[160];
    int id = -1;
    (void)app;

    if (argc > 2) {
        return UCXAPP_ERR_USAGE;
    }
    if (argc == 2) {
        for (size_t k = 0; k < sizeof(kProf) / sizeof(kProf[0]); k++) {
            id = strcasecmp(argv[1], kProf[k].name) == 0 ? kProf[k].id : id;
        }
        int32_t n;
        if (id < 0 && ucxapp_parse_int(argv[1], &n) && n >= 0 && n <= 255) {
            id = (int)n;
        }
        if (id < 0) {
            return UCXAPP_ERR_USAGE;
        }
    }
    if (!needOpen() || !isUblox()) {
        return UCXAPP_ERR_FAILED;
    }
    if (id >= 0) {
        char cmd[32];
        snprintf(cmd, sizeof(cmd), "AT+UMNOPROF=%d", id);
        if (!radioOff()) {
            return UCXAPP_ERR_FAILED;
        }
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) != AT_OK) {
            (void)atCmd("AT+CFUN=1", resp, sizeof(resp), 30000, 0);
            ucxapp_print("ERROR: profile %d not accepted by this modem\n", id);
            return UCXAPP_ERR_FAILED;
        }
        if (!rebootModem()) {
            return UCXAPP_ERR_FAILED;
        }
    }
    if (!answer("AT+UMNOPROF?", v, sizeof(v), 3000)) {
        return UCXAPP_ERR_FAILED;
    }
    int cur = atoi(v);
    const char *name = "";
    for (size_t k = 0; k < sizeof(kProf) / sizeof(kProf[0]); k++) {
        name = kProf[k].id == cur ? kProf[k].name : name;
    }
    ucxapp_print("MNO profile: %d%s%s%s\n", cur, name[0] ? " (" : "", name, name[0] ? ")" : "");
    return UCXAPP_OK;
}

/* cell.pin <pin>: unlock the SIM. */
static int cmdPin(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char cmd[32];
    char v[160];
    (void)app;

    if (argc != 2 || strlen(argv[1]) < 4 || strlen(argv[1]) > 8 || strspn(argv[1], "0123456789") != strlen(argv[1])) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (answer("AT+CPIN?", v, sizeof(v), 3000) && strcmp(v, "READY") == 0) {
        ucxapp_print("SIM already unlocked\n");
        return UCXAPP_OK;
    }
    snprintf(cmd, sizeof(cmd), "AT+CPIN=\"%s\"", argv[1]);
    if (atCmd(cmd, resp, sizeof(resp), 10000, 0) != AT_OK) {
        ucxapp_print("ERROR: PIN not accepted (wrong PIN uses up one of the SIM's tries)\n");
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("SIM unlocked\n");
    return UCXAPP_OK;
}

/* cell.ping <host>: the only vendor specific command; needs an active data context (cell.attach on). */
static int cmdPing(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char cmd[200];
    (void)app;

    if (argc != 2 || strlen(argv[1]) > 100) {
        return UCXAPP_ERR_USAGE;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (strstr(gMaker, "Quectel") != NULL) {
        snprintf(cmd, sizeof(cmd), "AT+QPING=1,\"%s\",4,4", argv[1]);
    } else if (strstr(gMaker, "u-blox") != NULL) {
        snprintf(cmd, sizeof(cmd), "AT+UPING=\"%s\"", argv[1]);
    } else {
        ucxapp_print("ERROR: ping is not mapped for '%s'; use cell.at with the module's ping command\n", gMaker);
        return UCXAPP_ERR_FAILED;
    }
    /* 4 replies (u-blox), or 4 replies and the summary (Quectel) */
    bool quectel = strstr(gMaker, "Quectel") != NULL;
    int r = atCmdUntil(cmd, resp, sizeof(resp), 40000, 35000, quectel ? "+QPING:" : "+UUPING", quectel ? 5 : 4);
    printLines(resp, cmd);
    if (r != AT_OK) {
        ucxapp_print("ERROR: %s\n", r == AT_TIMEOUT ? "no answer from the modem" : "ping refused (cell.attach on first)");
        return UCXAPP_ERR_FAILED;
    }
    if (quectel) {
        return strstr(resp, "+QPING: 0,") != NULL ? UCXAPP_OK : UCXAPP_ERR_FAILED;
    }
    /* +UUPING: <n>,<size>,"<name>","<ip>",<ttl>,<rtt ms or -1> ; +UUPINGER: <error> */
    int sent = 0;
    int got = 0;
    int32_t total = 0;
    for (const char *p = strstr(resp, "+UUPING:"); p != NULL; p = strstr(p + 1, "+UUPING:")) {
        const char *last = p;
        const char *eol = p + strcspn(p, "\r\n");
        for (const char *c = strchr(p, ','); c != NULL && c < eol; c = strchr(c + 1, ',')) {
            last = c;
        }
        int rtt = atoi(last + 1);
        sent++;
        if (rtt >= 0) {
            got++;
            total += rtt;
        }
    }
    const char *err = strstr(resp, "+UUPINGER:");
    if (err != NULL) {
        ucxapp_print("ERROR: ping failed, +UUPINGER %d%s\n", atoi(err + 10),
                     atoi(err + 10) == 17 ? " (no data context: cell.attach on)" : "");
        return UCXAPP_ERR_FAILED;
    }
    if (got == 0) {
        ucxapp_print("ERROR: no reply from %s (%d sent; the host may not answer ping)\n", argv[1], sent);
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("%d sent, %d received, average %d ms\n", sent, got, (int)(total / got));
    return UCXAPP_OK;
}

/* ---- MQTT by the modem's own client (u-blox SARA-R5, LARA-R6, LENA-R8: AT+UMQTT, AT+UMQTTC) ---- */

static bool cellCmdMode(void);

/* One MQTT operation: OK, then the result as "+UUMQTTC: <op>,<1 success|0 fail>" (up to waitMs). */
static bool mqttOp(const char *cmd, int op, int32_t waitMs)
{
    char resp[RESP_SIZE];
    char until[24];

    snprintf(until, sizeof(until), "+UUMQTTC: %d,", op);
    if (atCmdUntil(cmd, resp, sizeof(resp), 10000, waitMs, until, 1) != AT_OK) {
        return false;
    }
    const char *r = strstr(resp, until);
    return r != NULL && r[strlen(until)] == '1';
}

static void mqttWhy(void)
{
    char err[64];

    if (answer("AT+UMQTTER", err, sizeof(err), 5000)) {
        ucxapp_print("(+UMQTTER: %s)\n", err);
    }
}

static bool mqttReady(void)
{
    if (!needOpen() || !isUblox()) {
        return false;
    }
    if (!cellCmdMode()) {
        ucxapp_print("ERROR: the modem's port carries a data link (cell.disconnect first)\n");
        return false;
    }
    return true;
}

/* MQTT text needs no escaping: letters, digits and these, and no '"' */
static bool mqttName(const char *s, size_t max)
{
    size_t n = strlen(s);

    if (n == 0 || n > max) {
        return false;
    }
    for (; *s != '\0'; s++) {
        if (*s == '"' || (unsigned char)*s < 0x20 || (unsigned char)*s > 0x7E) {
            return false;
        }
    }
    return true;
}

/* A PEM file into the modem's store (AT+USECMNG=0,<0 CA|1 client cert|2 key>,"name",len and the data after ">").
 * The data is never printed. */
static bool mqttImport(int type, const char *name, const char *file)
{
    size_t len = 0;
    char cmd[96];
    char resp[RESP_SIZE];
    uint8_t *data = ucxapp_store_load(file, &len);

    if (data == NULL || len == 0 || len > 8192u) {
        free(data);
        ucxapp_print("ERROR: cannot read %s (a PEM file of up to 8192 bytes)\n", file);
        return false;
    }
    snprintf(cmd, sizeof(cmd), "AT+USECMNG=0,%d,\"%s\",%u", type, name, (unsigned)len);
    bool ok = atPrompt(cmd, data, len, resp, sizeof(resp), 10000, 0, NULL, 0) == AT_OK;
    free(data);
    if (!ok) {
        ucxapp_print("ERROR: the modem did not take %s\n", file);
    }
    return ok;
}

/* TLS by security profile 0: the server checked against ca= (else not checked), cert= and key= for the client's
 * side, the host as SNI. */
static bool mqttTls(bool tls, const char *host, const char *ca, const char *cert, const char *key)
{
    static const char *const kName[3] = { "ucxapp-mqtt-ca", "ucxapp-mqtt-cert", "ucxapp-mqtt-key" };
    const char *file[3] = { ca, cert, key };
    char cmd[160];
    char resp[RESP_SIZE];
    bool ok = true;

    if (!tls) {
        return atCmd("AT+UMQTT=11,0", resp, sizeof(resp), 5000, 0) == AT_OK;
    }
    for (int t = 0; t < 3 && ok; t++) {
        ok = file[t] == NULL || mqttImport(t, kName[t], file[t]);
    }
    ok = ok && atCmd("AT+USECPRF=0", resp, sizeof(resp), 5000, 0) == AT_OK;
    snprintf(cmd, sizeof(cmd), "AT+USECPRF=0,0,%d", ca != NULL ? 1 : 0);
    ok = ok && atCmd(cmd, resp, sizeof(resp), 5000, 0) == AT_OK;
    for (int t = 0; t < 3 && ok; t++) {
        if (file[t] != NULL) {
            snprintf(cmd, sizeof(cmd), "AT+USECPRF=0,%d,\"%s\"", t == 0 ? 3 : t == 1 ? 5 : 6, kName[t]);
            ok = atCmd(cmd, resp, sizeof(resp), 5000, 0) == AT_OK;
        }
    }
    snprintf(cmd, sizeof(cmd), "AT+USECPRF=0,10,\"%s\"", host);
    ok = ok && atCmd(cmd, resp, sizeof(resp), 5000, 0) == AT_OK;
    return ok && atCmd("AT+UMQTT=11,1,0", resp, sizeof(resp), 5000, 0) == AT_OK;
}

static int cmdMqttConnect(ucxapp_t *app, int argc, char *argv[])
{
    const char *host = "broker.emqx.io";
    const char *id = NULL;
    const char *ca = NULL;
    const char *cert = NULL;
    const char *key = NULL;
    bool tls = false;
    long port = 0;
    char cmd[160];
    char made[32];
    int pos = 0;
    (void)app;

    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "id=", 3) == 0) {
            id = argv[i] + 3;
        } else if (strcmp(argv[i], "tls") == 0) {
            tls = true;
        } else if (strncmp(argv[i], "ca=", 3) == 0 && argv[i][3] != '\0') {
            ca = argv[i] + 3;
        } else if (strncmp(argv[i], "cert=", 5) == 0 && argv[i][5] != '\0') {
            cert = argv[i] + 5;
        } else if (strncmp(argv[i], "key=", 4) == 0 && argv[i][4] != '\0') {
            key = argv[i] + 4;
        } else if (pos == 0) {
            host = argv[i];
            pos++;
        } else if (pos == 1) {
            char *end = NULL;
            port = strtol(argv[i], &end, 10);
            if (end == argv[i] || *end != '\0' || port < 1 || port > 65535) {
                return UCXAPP_ERR_USAGE;
            }
            pos++;
        } else {
            return UCXAPP_ERR_USAGE;
        }
    }
    tls = tls || ca != NULL || cert != NULL || key != NULL;
    if ((cert == NULL) != (key == NULL)) {
        ucxapp_print("ERROR: cert= and key= go together\n");
        return UCXAPP_ERR_USAGE;
    }
    if (port == 0) {
        port = tls ? 8883 : 1883;
    }
    if (id == NULL) {
        snprintf(made, sizeof(made), "ucxapp-%08lx", (unsigned long)ucxapp_platform_tick_ms());
        id = made;
    }
    if (!mqttName(host, 100) || !mqttName(id, 23)) {
        return UCXAPP_ERR_USAGE;   /* MQTT 3.1.1: a client ID of up to 23 characters is always taken */
    }
    if (!mqttReady()) {
        return UCXAPP_ERR_FAILED;
    }
    /* always out first: a session left by an app that ended (a reload) makes the modem refuse new settings */
    (void)mqttOp("AT+UMQTTC=0", 0, gMqtt ? 5000 : 1500);
    gMqtt = false;
    char resp[RESP_SIZE];
    snprintf(cmd, sizeof(cmd), "AT+UMQTT=0,\"%s\"", id);
    bool ok = atCmd(cmd, resp, sizeof(resp), 5000, 0) == AT_OK;
    snprintf(cmd, sizeof(cmd), "AT+UMQTT=2,\"%s\",%ld", host, port);
    ok = ok && atCmd(cmd, resp, sizeof(resp), 5000, 0) == AT_OK;
    if (!ok || !mqttTls(tls, host, ca, cert, key)) {
        ucxapp_print("ERROR: the modem refused the broker's settings\n");
        return UCXAPP_ERR_FAILED;
    }
    if (!mqttOp("AT+UMQTTC=1", 1, 60000)) {
        ucxapp_print("ERROR: no login to %s:%ld (cell.attach on first)\n", host, port);
        mqttWhy();
        return UCXAPP_ERR_FAILED;
    }
    gMqtt = true;
    ucxapp_print("Connected to %s:%ld as %s over cellular%s\n", host, port, id, tls ? " (TLS)" : "");
    return UCXAPP_OK;
}

static int cmdMqttDisconnect(ucxapp_t *app, int argc, char *argv[])
{
    (void)app;
    (void)argv;
    if (argc != 1) {
        return UCXAPP_ERR_USAGE;
    }
    if (!mqttReady()) {
        return UCXAPP_ERR_FAILED;
    }
    bool ok = mqttOp("AT+UMQTTC=0", 0, 10000);
    gMqtt = false;
    ucxapp_print(ok ? "Disconnected\n" : "Disconnected (the modem had no session)\n");
    return UCXAPP_OK;
}

/* The text goes as binary after the ">" prompt (AT+UMQTTC=9): any byte, nothing to escape, up to the modem's
 * 1024. */
static int cmdMqttPublish(ucxapp_t *app, int argc, char *argv[])
{
    int qos = 0;
    int retain = 0;
    int i = 2;
    static char text[1025];
    size_t n = 0;
    (void)app;

    if (argc < 3 || !mqttName(argv[1], 80) || strpbrk(argv[1], "#+") != NULL) {
        return UCXAPP_ERR_USAGE;
    }
    for (; i < argc - 1; i++) {
        if (strncmp(argv[i], "qos=", 4) == 0 && argv[i][4] >= '0' && argv[i][4] <= '2' && argv[i][5] == '\0') {
            qos = argv[i][4] - '0';
        } else if (strcmp(argv[i], "retain") == 0) {
            retain = 1;
        } else {
            break;
        }
    }
    for (; i < argc; i++) {
        size_t len = strlen(argv[i]);
        if (n + (n > 0 ? 1u : 0u) + len >= sizeof(text)) {
            ucxapp_print("ERROR: at most %u bytes of text\n", (unsigned)(sizeof(text) - 1));
            return UCXAPP_ERR_USAGE;
        }
        n += (size_t)snprintf(text + n, sizeof(text) - n, "%s%s", n > 0 ? " " : "", argv[i]);
    }
    if (!mqttReady()) {
        return UCXAPP_ERR_FAILED;
    }
    if (!gMqtt) {
        ucxapp_print("ERROR: not connected (cell.mqtt.connect first)\n");
        return UCXAPP_ERR_FAILED;
    }
    char cmd[160];
    char resp[RESP_SIZE];
    snprintf(cmd, sizeof(cmd), "AT+UMQTTC=9,%d,%d,\"%s\",%u", qos, retain, argv[1], (unsigned)n);
    const char *until = "+UUMQTTC: 9,";
    bool ok = atPrompt(cmd, (const uint8_t *)text, n, resp, sizeof(resp), 10000, 30000, until, 1) == AT_OK;
    const char *r = ok ? strstr(resp, until) : NULL;
    if (r == NULL || r[strlen(until)] != '1') {
        ucxapp_print("ERROR: not published\n");
        mqttWhy();
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("Published %u bytes on %s\n", (unsigned)n, argv[1]);
    return UCXAPP_OK;
}

bool ucxapp_cell_relayed(void)
{
    return gRelay;
}

bool ucxapp_cell_data_link(char *port, size_t size, int32_t *baud)
{
    if (!gDataMode) {
        return false;
    }
    if (gRelay) {
        return false;   /* cell.bridge holds the link port */
    }
    snprintf(port, size, "%s", gLinkPort);
    *baud = gLinkBaud;
    return true;
}

static bool cellCmdMode(void)
{
    return gOpen && !gDataMode && gStream == NULL && !gRelinking;
}

/* Reads registration, operator, signal and address when the modem is in command mode and the values are older than
 * maxAgeMs. Runs on the worker (commands, dash cache) only. */
static void cardRefresh(uint32_t maxAgeMs)
{
    char v[160];
    uint32_t now = ucxapp_platform_tick_ms();

    if (!cellCmdMode() || (gCard.valid && now - gCard.atMs < maxAgeMs)) {
        return;
    }
    gCard.valid = true;
    gCard.atMs = now;
    gCard.answered = atCmd("AT", v, sizeof(v), 1000, 0) == AT_OK;
    snprintf(gCard.maker, sizeof(gCard.maker), "%s", gMaker);
    if (!gCard.answered) {
        return;
    }
    gCard.reg = regState();
    gCard.act = -1;
    gCard.oper[0] = '\0';
    if (answer("AT+COPS?", v, sizeof(v), 3000) && operatorName(v, gCard.oper, sizeof(gCard.oper))) {
        const char *q = strrchr(v, '"');
        if (q != NULL && q[1] == ',') {
            gCard.act = atoi(q + 2);
        }
    }
    gCard.rssi = 0;
    if (answer("AT+CSQ", v, sizeof(v), 2000) && atoi(v) >= 0 && atoi(v) < 99) {
        gCard.rssi = -113 + 2 * atoi(v);
    }
    gCard.rsrp = 0;
    if (answer("AT+CESQ", v, sizeof(v), 2000)) {
        const char *p = v;
        for (int i = 0; i < 5 && p != NULL; i++) {
            p = strchr(p, ',');
            p = p != NULL ? p + 1 : NULL;
        }
        if (p != NULL && atoi(p) != 255) {
            gCard.rsrp = -141 + atoi(p);
        }
    }
    if (!pdpAddress(gCard.ip, sizeof(gCard.ip))) {
        gCard.ip[0] = '\0';
    }
}

static const char *rsrpText(int rsrp)
{
    return rsrp >= -90 ? "excellent" : rsrp >= -105 ? "good" : rsrp >= -115 ? "fair" : "poor";
}

static bool cellPresent(void)
{
    return gOpen || gDataMode || gStream != NULL;
}

static const char *cellPort(void)
{
    return gDataMode ? gLinkPort : gStream != NULL ? ucxapp_stream_port(gStream) : gPort;
}

const char *ucxapp_cell_port(void)
{
    return cellPresent() ? cellPort() : NULL;
}

bool ucxapp_cell_dash(char *out, size_t size)
{
    out[0] = '\0';
    cardRefresh(10000);
    if (!cellPresent()) {
        return false;
    }
    if (gDataMode) {
        snprintf(out, size, "data link %s %s:%d%s", gLinkUdp ? "udp" : "tcp", gLinkHost, (int)gLinkRemote,
                 gRelay ? " relayed" : "");
    } else if (gStream != NULL) {
        snprintf(out, size, "AT bridge on %s", cellPort());
    } else if (!gCard.answered) {
        snprintf(out, size, "no answer on %s", gPort);
    } else {
        int n = snprintf(out, size, "%s", regText(gCard.reg));
        if (n > 0 && (size_t)n < size && gCard.oper[0] != '\0') {
            n += snprintf(out + n, size - (size_t)n, "  %s", gCard.oper);
        }
        if (n > 0 && (size_t)n < size && gCard.rssi != 0) {
            (void)snprintf(out + n, size - (size_t)n, "  %d dBm", gCard.rssi);
        }
    }
    return true;
}

size_t ucxapp_cell_summary(char *out, size_t size)
{
    int n;

    if (size == 0) {
        return 0;
    }
    out[0] = '\0';
    if (!cellPresent()) {
        return 0;
    }
    if (gDataMode) {
        n = snprintf(out, size, "Cell link%s", gRelay ? " relayed" : "");
    } else if (gStream != NULL) {
        n = snprintf(out, size, "Cell AT bridge");
    } else if (!gCard.valid || !gCard.answered) {
        n = snprintf(out, size, "Cell unknown");
    } else if (gCard.reg == 1 || gCard.reg == 5) {
        const char *rat = gCard.act == 9 ? "NB-IoT" : gCard.act == 7 ? "LTE" : gCard.act >= 0 ? actText(gCard.act) : "up";
        n = snprintf(out, size, "Cell %s%s", rat, gCard.reg == 5 ? " roaming" : "");
        if (n > 0 && (size_t)n < size && gCard.rssi != 0) {
            n += snprintf(out + n, size - (size_t)n, " %ddBm", gCard.rssi);
        }
    } else {
        n = snprintf(out, size, "Cell %s", gCard.reg == 2 ? "searching" : gCard.reg == 3 ? "denied" : "down");
    }
    return n < 0 ? 0 : (size_t)n < size ? (size_t)n : size - 1;
}

/* Appends one formatted line; keeps out terminated when it runs out of room. */
static size_t cardLine(char *out, size_t size, size_t n, const char *fmt, ...)
{
    va_list ap;
    int w;

    if (n + 1 >= size) {
        return n;
    }
    va_start(ap, fmt);
    w = vsnprintf(out + n, size - n, fmt, ap);
    va_end(ap);
    if (w < 0) {
        out[n] = '\0';
        return n;
    }
    return (size_t)w < size - n ? n + (size_t)w : size - 1;
}

bool ucxapp_cell_card(char *out, size_t size)
{
    uint32_t now = ucxapp_platform_tick_ms();
    size_t n = 0;

    if (size == 0) {
        return false;
    }
    out[0] = '\0';
    cardRefresh(10000);
    if (!cellPresent()) {
        return false;
    }
    n = cardLine(out, size, n, "MODEM %s on %s%s\n", gCard.maker[0] ? gCard.maker : gMaker[0] ? gMaker : "cellular modem",
                 cellPort(), gDataMode ? ", data link" : gStream != NULL ? ", bridged" : "");
    if (gCard.valid && gCard.answered) {
        n = cardLine(out, size, n, "NET   %s%s%s%s%s\n", regText(gCard.reg), gCard.oper[0] ? "  " : "", gCard.oper,
                     gCard.act >= 0 ? "  " : "", gCard.act >= 0 ? actText(gCard.act) : "");
        if (gCard.rssi != 0 || gCard.rsrp != 0) {
            char rssi[24] = "";
            char rsrp[40] = "";
            if (gCard.rssi != 0) {
                snprintf(rssi, sizeof(rssi), "RSSI %d dBm", gCard.rssi);
            }
            if (gCard.rsrp != 0) {
                snprintf(rsrp, sizeof(rsrp), "%sRSRP %d dBm (%s)", rssi[0] ? ", " : "", gCard.rsrp, rsrpText(gCard.rsrp));
            }
            n = cardLine(out, size, n, "SIG   %s%s\n", rssi, rsrp);
        } else {
            n = cardLine(out, size, n, "SIG   none\n");
        }
        n = cardLine(out, size, n, "IP    %s\n", gCard.ip[0] ? gCard.ip : "none");
    } else if (cellCmdMode()) {
        n = cardLine(out, size, n, "NET   no answer (cell.power on, cell.detect)\n");
    }
    if (gDataMode) {
        n = cardLine(out, size, n, "LINK  %s %s:%d, up %u min%s\n", gLinkUdp ? "udp" : "tcp", gLinkHost, (int)gLinkRemote,
                     (unsigned)((now - gLinkSinceMs) / 60000u), gRelay ? ", relayed by cell.bridge" : "");
    } else if (gStream != NULL) {
        n = cardLine(out, size, n, "LINK  none, the AT console is bridged (cell.bridge off)\n");
    }
    n += ucxapp_stream_cell_users(out + n, size - n);
    if (gDataMode && !gRelay && strstr(out, "USER") == NULL) {
        n = cardLine(out, size, n, "USER  none yet, e.g. gnss.bridge cell or imu.bridge cell\n");
    }
    if (gCard.valid && !cellCmdMode()) {
        n = cardLine(out, size, n, "      (network values from %u s ago, no AT commands while the port carries data)\n",
                     (unsigned)((now - gCard.atMs) / 1000u));
    }
    while (n > 0 && out[n - 1] == '\n') {
        out[--n] = '\0';
    }
    return true;
}

/* cell.watch [seconds]: the live card once a second; any key stops it. */
static int cmdWatch(ucxapp_t *app, int argc, char *argv[])
{
    int32_t seconds = 10;
    char card[1024];
    (void)app;

    if (argc > 2 || (argc == 2 && (!ucxapp_parse_int(argv[1], &seconds) || seconds < 1 || seconds > 3600))) {
        return UCXAPP_ERR_USAGE;
    }
    if (!cellPresent() && !needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    for (int32_t s = 0; s < seconds; s++) {
        cardRefresh(5000);
        (void)ucxapp_cell_card(card, sizeof(card));
        ucxapp_print("%s\n\n", card);
        if (s + 1 == seconds) {
            break;
        }
        for (int t = 0; t < 20; t++) {
            if (ucxapp_platform_key_pressed()) {
                (void)ucxapp_platform_get_key();
                return UCXAPP_OK;
            }
            ucxapp_platform_sleep_ms(50);
        }
    }
    return UCXAPP_OK;
}

/* cell.connect <host> <port> [tcp|udp]: Quectel transparent socket (AT+QIOPEN, access mode 2). */
static int cmdConnect(ucxapp_t *app, int argc, char *argv[])
{
    char resp[RESP_SIZE];
    char cmd[200];
    int32_t port;
    const char *proto = "TCP";
    (void)app;

    if (argc < 3 || argc > 4 || strlen(argv[1]) > 100 || !ucxapp_parse_int(argv[2], &port) || port < 1 || port > 65535) {
        return UCXAPP_ERR_USAGE;
    }
    if (argc == 4) {
        if (strcasecmp(argv[3], "udp") == 0) {
            proto = "UDP";
        } else if (strcasecmp(argv[3], "tcp") != 0) {
            return UCXAPP_ERR_USAGE;
        }
    }
    if (gDataMode) {
        ucxapp_print(gRelay ? "ERROR: the cellular data link is relayed by cell.bridge (cell.bridge off first)\n"
                            : "ERROR: already connected (cell.disconnect first)\n");
        return UCXAPP_ERR_FAILED;
    }
    if (!needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (!gRelinking) {
        cardRefresh(0);   /* the live card keeps showing these while the port carries data */
    }
    if (strstr(gMaker, "Quectel") != NULL) {
        gVendor = VENDOR_QUECTEL;
        (void)atCmd("AT+QIACT=1", resp, sizeof(resp), 30000, 0);
        snprintf(cmd, sizeof(cmd), "AT+QIOPEN=1,0,\"%s\",\"%s\",%d,0,2", proto, argv[1], (int)port);
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) == AT_ERROR) {
            ucxapp_print("ERROR: modem refused the socket (attach first with cell.attach on)\n");
            return UCXAPP_ERR_FAILED;
        }
    } else if (strstr(gMaker, "u-blox") != NULL) {
        /* SARA/LARA: socket, connect, then direct link (AT+USODL) */
        int sock = -1;
        gVendor = VENDOR_UBLOX;
        snprintf(cmd, sizeof(cmd), "AT+USOCR=%d", strcmp(proto, "UDP") == 0 ? 17 : 6);
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) == AT_ERROR ||
            sscanf(strstr(resp, "+USOCR:") != NULL ? strstr(resp, "+USOCR:") : "", "+USOCR: %d", &sock) != 1) {
            ucxapp_print("ERROR: modem refused the socket (attach first with cell.attach on)\n");
            return UCXAPP_ERR_FAILED;
        }
        snprintf(cmd, sizeof(cmd), "AT+USOCO=%d,\"%s\",%d", sock, argv[1], (int)port);
        if (atCmd(cmd, resp, sizeof(resp), 130000, 0) != AT_OK) {
            snprintf(cmd, sizeof(cmd), "AT+USOCL=%d", sock);
            (void)atCmd(cmd, resp, sizeof(resp), 10000, 0);
            ucxapp_print("ERROR: the connection was not established\n");
            return UCXAPP_ERR_FAILED;
        }
        gSock = sock;
        snprintf(cmd, sizeof(cmd), "AT+USODL=%d", sock);
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) == AT_ERROR) {
            ucxapp_print("ERROR: modem refused direct link mode\n");
            return UCXAPP_ERR_FAILED;
        }
    } else if (strstr(gMaker, "SIM") != NULL) {
        /* SIMCom: transparent mode via AT+CIPMODE=1 */
        gVendor = VENDOR_SIMCOM;
        (void)atCmd("AT+CIPMODE=1", resp, sizeof(resp), 5000, 0);
        (void)atCmd("AT+NETOPEN", resp, sizeof(resp), 30000, 0);
        snprintf(cmd, sizeof(cmd), "AT+CIPOPEN=0,\"%s\",\"%s\",%d", proto, argv[1], (int)port);
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) == AT_ERROR) {
            ucxapp_print("ERROR: modem refused the socket (attach first with cell.attach on)\n");
            return UCXAPP_ERR_FAILED;
        }
    } else if (strstr(gMaker, "Telit") != NULL) {
        /* Telit: #SD online mode, context 1 */
        gVendor = VENDOR_TELIT;
        (void)atCmd("AT#SGACT=1,1", resp, sizeof(resp), 30000, 0);
        snprintf(cmd, sizeof(cmd), "AT#SD=1,%d,%d,\"%s\",0,0,1", strcmp(proto, "UDP") == 0 ? 1 : 0, (int)port, argv[1]);
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) == AT_ERROR) {
            ucxapp_print("ERROR: modem refused the socket (attach first with cell.attach on)\n");
            return UCXAPP_ERR_FAILED;
        }
    } else if (strstr(gMaker, "Nordic") != NULL) {
        /* nRF91 Serial LTE Modem: #XSOCKET, #XCONNECT, #XSEND enters data mode (no CONNECT is printed) */
        gVendor = VENDOR_NORDIC;
        snprintf(cmd, sizeof(cmd), "AT#XSOCKET=1,%d,0", strcmp(proto, "UDP") == 0 ? 2 : 1);
        if (atCmd(cmd, resp, sizeof(resp), 10000, 0) == AT_ERROR) {
            ucxapp_print("ERROR: modem refused the socket (attach first with cell.attach on)\n");
            return UCXAPP_ERR_FAILED;
        }
        snprintf(cmd, sizeof(cmd), "AT#XCONNECT=\"%s\",%d", argv[1], (int)port);
        if (atCmd(cmd, resp, sizeof(resp), 60000, 0) != AT_OK ||
            atCmd("AT#XSEND", resp, sizeof(resp), 5000, 0) != AT_OK) {
            (void)atCmd("AT#XSOCKET=0", resp, sizeof(resp), 10000, 0);
            ucxapp_print("ERROR: the connection was not established\n");
            return UCXAPP_ERR_FAILED;
        }
        snprintf(resp, sizeof(resp), "CONNECT");
    } else {
        ucxapp_print("ERROR: cell.connect is not mapped for '%s'; use cell.at\n", gMaker);
        return UCXAPP_ERR_FAILED;
    }
    {
        uint8_t buf[64];
        size_t n = strlen(resp);
        uint32_t start = ucxapp_platform_tick_ms();

        while (strstr(resp, "CONNECT") == NULL && strstr(resp, "+QIOPEN:") == NULL &&
               ucxapp_platform_tick_ms() - start < 150000u) {
            int32_t got = ucxapp_uart_read(gUart, buf, sizeof(buf), 100);
            for (int32_t i = 0; i < got && n < sizeof(resp) - 1; i++) {
                resp[n++] = (char)buf[i];
            }
            resp[n] = '\0';
        }
    }
    if (strstr(resp, "CONNECT") == NULL) {
        ucxapp_print("ERROR: the connection was not established\n");
        return UCXAPP_ERR_FAILED;
    }
    snprintf(gLinkPort, sizeof(gLinkPort), "%s", gPort);
    gLinkBaud = gBaud;
    snprintf(gLinkHost, sizeof(gLinkHost), "%s", argv[1]);
    gLinkRemote = port;
    gLinkUdp = strcmp(proto, "UDP") == 0;
    closePort();
    gDataMode = true;
    if (!gRelinking) {
        gLinkSinceMs = ucxapp_platform_tick_ms();
        ucxapp_print("connected to %s:%d; %s is now a data link, e.g. gnss.bridge cell\n", argv[1], (int)port, gLinkPort);
    }
    return UCXAPP_OK;
}

int ucxapp_cell_connect(ucxapp_t *app, const char *host, int32_t port)
{
    char name[] = "cell.connect";
    char h[104];
    char p[8];
    char *argv[] = { name, h, p };

    snprintf(h, sizeof(h), "%s", host);
    snprintf(p, sizeof(p), "%d", (int)port);
    return cmdConnect(app, 3, argv);
}

/* Closes the transparent socket on the modem (command mode on gUart). */
static void closeLinkSocket(void)
{
    char resp[RESP_SIZE];

    if (gVendor == VENDOR_UBLOX) {
        char cmd[40];
        snprintf(cmd, sizeof(cmd), "AT+USOCL=%d", gSock);
        (void)atCmd(cmd, resp, sizeof(resp), 10000, 0);
    } else if (gVendor == VENDOR_SIMCOM) {
        (void)atCmd("AT+CIPCLOSE=0", resp, sizeof(resp), 10000, 0);
        (void)atCmd("AT+NETCLOSE", resp, sizeof(resp), 10000, 0);
    } else if (gVendor == VENDOR_TELIT) {
        (void)atCmd("AT#SH=1", resp, sizeof(resp), 10000, 0);
    } else if (gVendor == VENDOR_NORDIC) {
        (void)atCmd("AT#XSOCKET=0", resp, sizeof(resp), 10000, 0);
    } else {
        (void)atCmd("AT+QICLOSE=0", resp, sizeof(resp), 10000, 0);
    }
}

bool ucxapp_cell_relink(void)
{
    char name[] = "cell.connect";
    char host[sizeof(gLinkHost)];
    char p[8];
    char proto[] = "udp";
    char *argv[] = { name, host, p, proto };
    int r;

    if (!gDataMode) {
        return false;
    }
    gRelinking = true;   /* keeps the card refresh on the worker off the port meanwhile */
    if (!openPort(gLinkPort, gLinkBaud)) {
        gRelinking = false;
        return false;   /* still in data mode, or the modem is gone: try again later */
    }
    gDataMode = false;
    closeLinkSocket();
    snprintf(host, sizeof(host), "%s", gLinkHost);
    snprintf(p, sizeof(p), "%d", (int)gLinkRemote);
    r = cmdConnect(NULL, gLinkUdp ? 4 : 3, argv);
    if (r != UCXAPP_OK) {
        closePort();
        gDataMode = true;   /* keep the link settings so the next try connects the same way */
        gRelinking = false;
        return false;
    }
    gRelinking = false;
    return true;
}

/* Guard time, +++, guard time: takes a modem out of transparent mode (the socket stays open). */
static bool escapeDataMode(const char *port, int32_t baud)
{
    gUart = ucxapp_uart_open(port, baud);
    if (gUart == NULL) {
        return false;
    }
    U_CX_PORT_SLEEP_MS(1200);
    (void)ucxapp_uart_write(gUart, (const uint8_t *)"+++", 3);
    U_CX_PORT_SLEEP_MS(1200);
    drain(gUart, 50);   /* drop the OK */
    ucxapp_uart_close(gUart);
    gUart = NULL;
    return true;
}

/* cell.disconnect: guard time, +++, then close the socket. Stop any bridge using the link first. */
static int cmdDisconnect(ucxapp_t *app, int argc, char *argv[])
{
    (void)app;
    (void)argv;

    if (argc != 1) {
        return UCXAPP_ERR_USAGE;
    }
    if (!gDataMode) {
        ucxapp_print("ERROR: no cellular data link\n");
        return UCXAPP_ERR_FAILED;
    }
    if (gRelay) {
        ucxapp_stream_close(gStream);
        gStream = NULL;
        gRelay = false;
    }
    (void)ucxapp_stream_bridge_stop_port(gLinkPort);
    if (!escapeDataMode(gLinkPort, gLinkBaud)) {
        ucxapp_print("ERROR: cannot open %s\n", gLinkPort);
        return UCXAPP_ERR_FAILED;
    }
    gDataMode = false;
    if (!openPort(gLinkPort, gLinkBaud)) {
        ucxapp_print("ERROR: no AT response on %s after +++, use cell.open\n", gLinkPort);
        return UCXAPP_ERR_FAILED;
    }
    closeLinkSocket();
    ucxapp_print("disconnected, command mode on %s\n", gPort);
    return UCXAPP_OK;
}

static int cmdBridge(ucxapp_t *app, int argc, char *argv[])
{
    if (argc < 2 || argc > 6) {
        return UCXAPP_ERR_USAGE;
    }
    if (gStream == NULL && !gDataMode && !needOpen()) {
        return UCXAPP_ERR_FAILED;
    }
    if (gStream != NULL) {
        int r = ucxapp_stream_bridge_cmd(gStream, app, argc, argv, 2323);
        if (!ucxapp_stream_bridge_active(gStream)) {   /* last bridge gone: back to command mode, or the bare link */
            char port[32];
            int32_t baud = ucxapp_stream_baud(gStream);
            snprintf(port, sizeof(port), "%s", ucxapp_stream_port(gStream));
            ucxapp_stream_close(gStream);
            gStream = NULL;
            if (gRelay) {
                gRelay = false;
                ucxapp_print("the data link to %s:%d stays up (cell.disconnect ends it)\n", gLinkHost, (int)gLinkRemote);
                return r;
            }
            if (!openPort(port, baud)) {
                ucxapp_print("ERROR: no AT response on %s after the bridge, use cell.open\n", port);
                return UCXAPP_ERR_FAILED;
            }
        }
        return r;
    }
    if (strcasecmp(argv[1], "off") == 0 || strcasecmp(argv[1], "status") == 0) {
        ucxapp_print("bridge: off\n");
        return UCXAPP_OK;
    }
    char port[32];
    int32_t baud = gDataMode ? gLinkBaud : gBaud;
    ucxapp_stream_cfg_t cfg = { "cell", NULL, NULL, 0, NULL, NULL };
    if (gDataMode) {
        /* relay: the far end of the bridge talks to the cell.connect host; the modem stays in data mode */
        snprintf(port, sizeof(port), "%s", gLinkPort);
        gStream = ucxapp_stream_open(port, baud, &cfg);
        if (gStream == NULL) {
            ucxapp_print("ERROR: cannot open %s (in use by another bridge, e.g. gnss.bridge cell?)\n", port);
            return UCXAPP_ERR_FAILED;
        }
        int r = ucxapp_stream_bridge_cmd(gStream, app, argc, argv, 2323);
        if (r != UCXAPP_OK || !ucxapp_stream_bridge_active(gStream)) {
            ucxapp_stream_close(gStream);
            gStream = NULL;
        } else {
            gRelay = true;   /* only now: the bridge asks ucxapp_cell_data_link while it starts */
            ucxapp_print("relaying the data link to %s:%d\n", gLinkHost, (int)gLinkRemote);
        }
        return r;
    }
    snprintf(port, sizeof(port), "%s", gPort);
    closePort();
    gStream = ucxapp_stream_open(port, baud, &cfg);
    if (gStream == NULL) {
        (void)openPort(port, baud);
        ucxapp_print("ERROR: cannot reopen %s for bridging\n", port);
        return UCXAPP_ERR_FAILED;
    }
    int r = ucxapp_stream_bridge_cmd(gStream, app, argc, argv, 2323);
    if (r != UCXAPP_OK || !ucxapp_stream_bridge_active(gStream)) {
        ucxapp_stream_close(gStream);
        gStream = NULL;
        (void)openPort(port, baud);
    }
    return r;
}

static const ucxapp_cmd_t kCmds[] = {
    { "cell.detect", "[port]", "Find a cellular modem answering AT on the PC serial ports (powers on the SARA-R5 of an XPLR-IOT-1 through its NORA-B106 shell; a virtual module also offers virt:cell, a simulated SARA-R5)", 0, cmdDetect },
    { "cell.open", "[port] [baud=115200]", "Open a cellular modem on a PC serial port (finds it when omitted; virt:cell is the simulated one); ends a data link or cell bridge on it", 0, cmdOpen },
    { "cell.close", "", "Close the cellular modem", 0, cmdClose },
    { "cell.status", "", "SIM, signal, registration, operator and IP", 0, cmdStatus },
    { "cell.info", "", "Maker, model, firmware, IMEI, IMSI and ICCID", 0, cmdInfo },
    { "cell.signal", "", "RSSI, RSRP and RSRQ with a quality rating", 0, cmdSignal },
    { "cell.watch", "[seconds=10]", "Live card once a second: network, signal, IP, the data link and the bridges using it (any key stops)", 0, cmdWatch },
    { "cell.operator", "[scan|auto|<mccmnc>]", "Show the network, scan the networks in range, or choose one (auto, or MCC+MNC like 24007)", 0, cmdOperator },
    { "cell.radio", "[on|off|reboot]", "Show or switch the radio (off is airplane mode) or restart the modem", 0, cmdRadio },
    { "cell.rat", "[ltem] [nbiot] [2g]", "u-blox: show or set the radio access technologies, in order of preference", 0, cmdRat },
    { "cell.profile", "[<name>|<n>]", "u-blox: show or set the MNO profile: global, europe, sim (from the SIM), vodafone, dt, at&t, verizon, telstra, t-mobile or a number (the modem reboots)", 0, cmdProfile },
    { "cell.pin", "<sim_pin>", "Unlock the SIM with its PIN", 0, cmdPin },
    { "cell.power", "on|off|cycle", "XPLR-IOT-1: switch the SARA-R5 on, off or off and on through the NORA-B106 shell (on leaves its port free, e.g. for EasyFlash; cycle after a firmware update or when it hangs)", 0, cmdPower },
    { "cell.at", "<command>", "Send a raw AT command to the cellular modem", 0, cmdAt },
    { "cell.apn", "[<apn> [ip|ipv6|ipv4v6]]", "Show or set the default APN (context 1)", 0, cmdApn },
    { "cell.attach", "[on|off]", "Attach and activate data (on), detach (off) or show the state", 0, cmdAttach },
    { "cell.ping", "<host>", "Ping through the cellular link (Quectel and u-blox only)", 0, cmdPing },
    { "cell.connect", "<host> <port> [tcp|udp]", "Transparent TCP/UDP socket through the modem (u-blox, Quectel, SIMCom, Telit, Nordic nRF91) for gnss.bridge cell, imu.bridge cell, can.bridge cell", 0, cmdConnect },
    { "cell.disconnect", "", "Leave transparent mode and close the socket (stops the bridges that use the link)", 0, cmdDisconnect },
    { "cell.mqtt.connect", "[host] [port] [id=<client>] [tls] [ca=<pem>] [cert=<pem> key=<pem>]", "Log in to an MQTT broker by the modem's own client (u-blox; default broker.emqx.io, 1883 or 8883 with TLS); needs cell.attach on", 0, cmdMqttConnect },
    { "cell.mqtt.publish", "<topic> [qos=0] [retain] <text...>", "Publish up to 1024 bytes of text by the modem's MQTT client", 0, cmdMqttPublish },
    { "cell.mqtt.disconnect", "", "Log out of the broker", 0, cmdMqttDisconnect },
    { "cell.bridge", "tcps [port] | tls [port] [cert] [clientauth] | tcpc <host> <port> | udpc <host> <port> [local] | udps <port> | ble [nus|sps|custom <uuid> [rx tx]] | uart <port> [baud] | off [n] | status", "Bridge the modem's AT console to TCP, UDP, BLE or another PC UART; up to 4 at once. After cell.connect it relays the data link instead: a Wi-Fi client of the NORA module (e.g. on its soft AP) talks to the cell.connect host; off leaves the link up", 0, cmdBridge },
};

void ucxapp_register_cell_cmds(void)
{
    (void)ucxapp_cmd_register(kCmds, sizeof(kCmds) / sizeof(kCmds[0]));
}
