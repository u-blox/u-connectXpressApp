#include "ucxapp_cmd.h"
#include "ucxapp_hash.h"
#include "ucxapp_platform.h"
#include "ucxapp_store.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _MSC_VER
#pragma warning(push)
#pragma warning(disable: 4200 4201)
#endif
#include "u_cx_general.h"
#include "u_cx_system.h"
#include "u_cx_xmodem.h"
#include "u_port.h"
#ifdef _MSC_VER
#pragma warning(pop)
#endif

#define FW_DEFAULT_BAUD   921600
#define AT_BAUD           115200
#define FW_SWITCH_MS      2000      /* time for the module to enter XMODEM mode */
#define FW_STARTUP_WAIT_S 10

typedef struct {
    const uint8_t *data;
    size_t len;
} image_t;

static int32_t readImage(uint8_t *buf, size_t offset, size_t maxLen, void *user)
{
    const image_t *img = (const image_t *)user;
    if (offset >= img->len) {
        return 0;
    }
    size_t n = img->len - offset;
    if (n > maxLen) {
        n = maxLen;
    }
    memcpy(buf, img->data + offset, n);
    return (int32_t)n;
}

static void showProgress(size_t total, size_t done, void *user)
{
    static int last = -1;
    (void)user;
    int percent = total > 0 ? (int)((done * 100) / total) : 0;
    if (percent != last) {
        last = percent;
        ucxapp_print("\rtransferred %3d%% (%u/%u bytes)%s", percent, (unsigned)done, (unsigned)total,
                     percent >= 100 ? "\n" : "");
    }
}

static bool endsWithNoCase(const char *s, const char *suffix)
{
    size_t n = strlen(s);
    size_t m = strlen(suffix);
    if (n < m) {
        return false;
    }
    for (size_t i = 0; i < m; i++) {
        char a = s[n - m + i];
        char b = suffix[i];
        if (a >= 'A' && a <= 'Z') a = (char)(a + 32);
        if (b >= 'A' && b <= 'Z') b = (char)(b + 32);
        if (a != b) {
            return false;
        }
    }
    return true;
}

/* A zip is only extracted; flashing anything but a .bin hangs the module until a HW reset. */
static bool resolveImage(const char *arg, char *binPath, size_t binSize)
{
    if (endsWithNoCase(arg, ".zip")) {
        char dir[512];
        snprintf(dir, sizeof(dir), "%.*s_extracted", (int)(strlen(arg) - 4), arg);
        ucxapp_print("extracting %s\n", arg);
        if (!ucxapp_unzip(arg, dir)) {
            ucxapp_print("ERROR: cannot extract %s\n", arg);
            return false;
        }
        if (!ucxapp_platform_find_file(dir, ".bin", binPath, binSize)) {
            ucxapp_print("ERROR: no .bin file found in %s\n", dir);
            return false;
        }
        ucxapp_print("firmware image: %s\n", binPath);
    } else {
        snprintf(binPath, binSize, "%s", arg);
    }
    if (!endsWithNoCase(binPath, ".bin")) {
        ucxapp_print("ERROR: refusing to flash %s: not a .bin file\n", binPath);
        return false;
    }
    return true;
}

static void showVersion(ucxapp_t *app)
{
    const char *text = NULL;
    if (uCxGeneralGetSoftwareVersionBegin(app->ucx, &text) && text != NULL) {
        ucxapp_print("firmware version: %s\n", text);
    }
    uCxEnd(app->ucx);
}

static int cmdFwFlash(ucxapp_t *app, int argc, char *argv[])
{
    int32_t baud = FW_DEFAULT_BAUD;
    char binPath[512];
    size_t len = 0;

    if (argc < 2 || argc > 3 || (argc == 3 && (!ucxapp_parse_int(argv[2], &baud) || baud <= 0))) {
        return UCXAPP_ERR_USAGE;
    }
    if (!resolveImage(argv[1], binPath, sizeof(binPath))) {
        return UCXAPP_ERR_FAILED;
    }
    uint8_t *data = ucxapp_store_load(binPath, &len);
    if (data == NULL || len == 0) {
        ucxapp_print("ERROR: cannot read %s\n", binPath);
        free(data);
        return UCXAPP_ERR_FAILED;
    }

    uCxAtClient_t *client = app->ucx->pAtClient;
    const char *portName = client->pConfig->pUartDevName;
    int rc = UCXAPP_ERR_FAILED;

    ucxapp_print("flashing %u bytes via %s at %d baud; the module reboots when done\n",
                 (unsigned)len, portName, (int)baud);
    ucxapp_events_clear(URC_FLAG_STARTUP);

    /* The module switches to XMODEM without a normal AT response, so the result is ignored. */
    (void)uCxSystemStartSerialFirmwareUpdate2(app->ucx, baud, 0);
    uCxAtClientClose(client);
    U_CX_PORT_SLEEP_MS(FW_SWITCH_MS);

    uCxXmodemConfig_t xm;
    uCxXmodemInit(portName, &xm);
    xm.use1K = true;
    int32_t err = uCxXmodemOpen(&xm, baud, false);
    if (err != 0) {
        ucxapp_print("ERROR: cannot open %s for XMODEM (%d)\n", portName, (int)err);
    } else {
        image_t img = { data, len };
        err = uCxXmodemSend(&xm, len, readImage, showProgress, &img);
        uCxXmodemClose(&xm);
        if (err != 0) {
            ucxapp_print("\nERROR: transfer failed (%d)\n", (int)err);
        } else {
            ucxapp_print("transfer complete\n");
            rc = UCXAPP_OK;
        }
    }
    free(data);

    err = uCxAtClientOpen(client, AT_BAUD, false);
    if (err != 0) {
        ucxapp_print("ERROR: cannot reopen %s (%d); reconnect manually\n", portName, (int)err);
        app->ucx = NULL;
        return UCXAPP_ERR_FAILED;
    }
    if (rc == UCXAPP_OK && !ucxapp_events_wait(URC_FLAG_STARTUP, FW_STARTUP_WAIT_S)) {
        ucxapp_print("warning: no +STARTUP received, continuing\n");
    }
    (void)ucxapp_session_restore(app);
    showVersion(app);
    return rc;
}

/* A module in bootloader mode has no AT interface: wait for its '>' prompt, send 'x', then XMODEM. */
static int cmdFwBootloader(ucxapp_t *app, int argc, char *argv[])
{
    int32_t baud = AT_BAUD;
    char binPath[512];
    size_t len = 0;
    uint8_t rx[128];
    bool prompt = false;
    uCxXmodemConfig_t xm;

    if (argc < 3 || argc > 4 || (argc == 4 && (!ucxapp_parse_int(argv[3], &baud) || baud <= 0))) {
        return UCXAPP_ERR_USAGE;
    }
    if (app->ucx != NULL) {
        ucxapp_print("ERROR: disconnect first (dev.disconnect); the port is in use\n");
        return UCXAPP_ERR_FAILED;
    }
    if (!resolveImage(argv[2], binPath, sizeof(binPath))) {
        return UCXAPP_ERR_FAILED;
    }
    uint8_t *data = ucxapp_store_load(binPath, &len);
    if (data == NULL || len == 0) {
        ucxapp_print("ERROR: cannot read %s\n", binPath);
        free(data);
        return UCXAPP_ERR_FAILED;
    }
    uCxXmodemInit(argv[1], &xm);
    xm.use1K = true;
    int32_t err = uCxXmodemOpen(&xm, baud, false);
    if (err != 0) {
        ucxapp_print("ERROR: cannot open %s (%d)\n", argv[1], (int)err);
        free(data);
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("waiting up to 30 s for the bootloader prompt '>' on %s at %d baud (put the module in bootloader mode)\n",
                 argv[1], (int)baud);
    uPortUartWrite(xm.uartHandle, "\r", 1);
    for (int32_t start = U_CX_PORT_GET_TIME_MS(); !prompt && U_CX_PORT_GET_TIME_MS() - start < 30000;) {
        int32_t n = uPortUartRead(xm.uartHandle, rx, sizeof(rx), 500);

        for (int32_t i = 0; i < n; i++) {
            prompt = prompt || rx[i] == '>';
        }
    }
    int rc = UCXAPP_ERR_FAILED;

    if (!prompt) {
        ucxapp_print("ERROR: no bootloader prompt\n");
    } else {
        image_t img = { data, len };

        uPortUartWrite(xm.uartHandle, "x\r\n", 3);
        U_CX_PORT_SLEEP_MS(500);
        err = uCxXmodemSend(&xm, len, readImage, showProgress, &img);
        if (err != 0) {
            ucxapp_print("\nERROR: transfer failed (%d)\n", (int)err);
        } else {
            ucxapp_print("transfer complete; the module reboots with the new firmware\n");
            rc = UCXAPP_OK;
        }
    }
    uCxXmodemClose(&xm);
    free(data);
    return rc;
}

#define FW_GITHUB_HOST    "github.com"
#define FW_API_HOST       "api.github.com"
#define FW_RELEASES_PATH  "/repos/u-blox/u-connectXpress/releases?per_page=100"
#define FW_URL_KEY        "\"browser_download_url\""
#define FW_URL_PREFIX     "https://github.com"
#define FW_EVAL_TAG       "-EVAL."

/* Next firmware zip "<family>-x.y.z[-build].zip" at or after p (the API lists newest first). Evaluation
   builds are skipped unless allowEval. Returns the position after the match, or NULL when there is none. */
static const char *nextFirmwareAsset(const char *p, const char *family, bool allowEval, char *path, size_t pathSize,
                                     char *name, size_t nameSize)
{
    size_t famLen = strlen(family);
    size_t prefixLen = strlen(FW_URL_PREFIX);

    while ((p = strstr(p, FW_URL_KEY)) != NULL) {
        p += strlen(FW_URL_KEY);
        /* GitHub pretty-prints with a space (and sometimes a newline) around the colon. */
        while (*p == ' ' || *p == ':' || *p == '\n' || *p == '\r' || *p == '\t') {
            p++;
        }
        if (*p != '"') {
            continue;
        }
        const char *value = ++p;
        const char *end = strchr(value, '"');
        if (end == NULL) {
            return NULL;
        }
        p = end + 1;

        const char *base = value;
        for (const char *c = value; c < end; c++) {
            if (*c == '/') {
                base = c + 1;
            }
        }
        size_t baseLen = (size_t)(end - base);
        size_t valueLen = (size_t)(end - value);
        if (valueLen <= prefixLen || strncmp(value, FW_URL_PREFIX, prefixLen) != 0 ||
            baseLen <= famLen + 1 || baseLen >= nameSize || strncmp(base, family, famLen) != 0 ||
            base[famLen] != '-' || base[famLen + 1] < '0' || base[famLen + 1] > '9') {
            continue;
        }
        memcpy(name, base, baseLen);
        name[baseLen] = '\0';
        if (!endsWithNoCase(name, ".zip") || (!allowEval && strstr(name, FW_EVAL_TAG) != NULL)) {
            continue;
        }
        if (valueLen - prefixLen >= pathSize) {
            continue;
        }
        memcpy(path, value + prefixLen, valueLen - prefixLen);
        path[valueLen - prefixLen] = '\0';
        return p;
    }
    return NULL;
}

/* Module family ("NORA-W36") of the connected module. */
static bool connectedFamily(ucxapp_t *app, char *family, size_t size)
{
    char model[64] = "";
    const char *text = NULL;

    if (app->ucx == NULL) {
        ucxapp_print("ERROR: not connected; give the family, e.g. fw.github.list NORA-W36\n");
        return false;
    }
    if (uCxGeneralGetDeviceModelIdentificationBegin(app->ucx, &text) && text != NULL) {
        snprintf(model, sizeof(model), "%s", text);
    }
    uCxEnd(app->ucx);
    if (strncmp(model, "NORA-", 5) != 0 || strlen(model) < 8) {
        ucxapp_print("ERROR: unknown module model '%s'\n", model);
        return false;
    }
    snprintf(family, size, "%.8s", model);
    return true;
}

typedef void (*assetFn_t)(const char *path, const char *name, void *ctx);

/* The releases JSON is large, so it is scanned as it streams in from the module: a window keeps enough of the
   previous chunk that an asset URL split across two chunks is still found once, whole. */
#define SCAN_KEEP 768   /* longer than "browser_download_url": "<url>" for any URL we accept */
typedef struct {
    char window[SCAN_KEEP + 2048 + 1];
    size_t len;
    const char *family;
    bool allowEval;
    assetFn_t fn;
    void *ctx;
} releaseScan_t;

static bool scanSink(const uint8_t *data, size_t n, void *ctx)
{
    releaseScan_t *s = ctx;

    while (n > 0) {
        size_t take = sizeof(s->window) - 1 - s->len;
        take = take < n ? take : n;
        memcpy(s->window + s->len, data, take);
        s->len += take;
        s->window[s->len] = '\0';
        data += take;
        n -= take;

        char path[512];
        char name[128];
        const char *p = s->window;
        const char *consumed = s->window;
        while ((p = nextFirmwareAsset(p, s->family, s->allowEval, path, sizeof(path), name, sizeof(name))) != NULL) {
            s->fn(path, name, s->ctx);
            consumed = p;
        }
        size_t keepFrom = s->len > SCAN_KEEP ? s->len - SCAN_KEEP : 0;
        if ((size_t)(consumed - s->window) > keepFrom) {
            keepFrom = (size_t)(consumed - s->window);
        }
        memmove(s->window, s->window + keepFrom, s->len - keepFrom);
        s->len -= keepFrom;
        s->window[s->len] = '\0';
    }
    return true;
}

/* Asks GitHub for the releases over the module's HTTP client (never the host network) and calls fn per asset. */
static bool scanReleases(ucxapp_t *app, const char *family, bool allowEval, assetFn_t fn, void *ctx)
{
    static releaseScan_t scan;

    if (app->ucx == NULL) {
        ucxapp_print("ERROR: not connected; GitHub is reached through the module's Wi-Fi\n");
        return false;
    }
    memset(&scan, 0, sizeof(scan));
    scan.family = family;
    scan.allowEval = allowEval;
    scan.fn = fn;
    scan.ctx = ctx;
    if (ucxapp_http_fetch(app, "https://" FW_API_HOST FW_RELEASES_PATH, scanSink, &scan, false, true) != UCXAPP_OK) {
        ucxapp_print("ERROR: cannot query GitHub through the module (is it on Wi-Fi with internet? wifi.status)\n");
        return false;
    }
    return true;
}

/* "3.5.0-156" or "NORA-W36-3.6.0-019-EVAL.zip" -> major, minor, patch, build (0 if none); false if no x.y.z. */
static bool parseVersion(const char *s, int v[4])
{
    for (; *s != '\0'; s++) {
        if (*s >= '0' && *s <= '9') {
            v[3] = 0;
            if (sscanf(s, "%d.%d.%d-%d", &v[0], &v[1], &v[2], &v[3]) >= 3) {
                return true;
            }
        }
    }
    return false;
}

/* Negative, zero or positive when a is older, equal or newer than b. */
static int compareVersion(const int a[4], const int b[4])
{
    for (int i = 0; i < 4; i++) {
        if (a[i] != b[i]) {
            return a[i] < b[i] ? -1 : 1;
        }
    }
    return 0;
}

/* Finds the newest GitHub firmware zip for the connected module family (evaluation builds only if allowEval).
   The API lists by release date, which is not version order (3.5.1 was published after the 3.6.0 evaluation
   builds), so every match is compared and the highest version wins. */
typedef struct {
    const char *family;
    char *path;
    size_t pathSize;
    char *name;
    size_t nameSize;
    int best[4];
    bool found;
} latestScan_t;

static void keepNewest(const char *path, const char *name, void *ctx)
{
    latestScan_t *l = ctx;
    int v[4] = { 0 };

    if (parseVersion(name + strlen(l->family) + 1, v) && (!l->found || compareVersion(v, l->best) > 0)) {
        l->found = true;
        memcpy(l->best, v, sizeof(l->best));
        snprintf(l->path, l->pathSize, "%s", path);
        snprintf(l->name, l->nameSize, "%s", name);
    }
}

static bool fwLookupLatest(ucxapp_t *app, bool allowEval, char *path, size_t pathSize, char *name, size_t nameSize)
{
    char family[16];

    if (!connectedFamily(app, family, sizeof(family))) {
        return false;
    }
    ucxapp_print("looking for the latest %s firmware on GitHub%s\n", family,
                 allowEval ? " (evaluation builds included)" : "");
    latestScan_t l = { family, path, pathSize, name, nameSize, { 0 }, false };
    if (!scanReleases(app, family, allowEval, keepNewest, &l)) {
        return false;
    }
    if (!l.found) {
        ucxapp_print("ERROR: no release found for %s\n", family);
    } else {
        (void)ucxapp_store_save(UCXAPP_FW_LATEST_FILE, name, strlen(name));
    }
    return l.found;
}

static bool storeSink(const uint8_t *data, size_t len, void *ctx)
{
    return ucxapp_store_append((ucxapp_store_writer_t *)ctx, data, len);
}

/* Downloads a release asset over the module's HTTP client into the store. */
static bool fwFetch(ucxapp_t *app, const char *path, const char *name, const char *file)
{
    char url[600];
    size_t size = 0;
    char hex[UCXAPP_SHA256_HEX_LEN];

    ucxapp_print("downloading %s through the module\n", name);
    snprintf(url, sizeof(url), "https://%s%s", FW_GITHUB_HOST, path);
    ucxapp_store_writer_t *w = ucxapp_store_begin(file);
    if (w == NULL) {
        ucxapp_print("ERROR: cannot create %s\n", file);
        return false;
    }
    int rc = ucxapp_http_fetch(app, url, storeSink, w, true, true);
    if (!ucxapp_store_end(w, rc == UCXAPP_OK) || rc != UCXAPP_OK) {
        ucxapp_print("ERROR: download of %s failed\n"
                     "download it on a computer from %s and put it in the app store as %s: fw.update and "
                     "fw.flash take it from there\n", name, url, name);
        return false;
    }
    uint8_t *data = ucxapp_store_load(file, &size);
    if (data == NULL) {
        ucxapp_print("ERROR: cannot read back %s\n", file);
        return false;
    }
    ucxapp_sha256_hex(data, size, hex);
    free(data);
    ucxapp_print("saved %s (%u bytes)\nsha256: %s\n", file, (unsigned)size, hex);
    return true;
}

/* Downloads the newest firmware for the connected module family from the u-connectXpress GitHub releases. */
static int fwDownloadLatest(ucxapp_t *app, int argc, char *argv[], bool allowEval)
{
    char path[512];
    char name[128];

    if (!fwLookupLatest(app, allowEval, path, sizeof(path), name, sizeof(name))) {
        return UCXAPP_ERR_FAILED;
    }
    const char *file = argc == 3 ? argv[2] : name;
    if (!fwFetch(app, path, name, file)) {
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("flash it with: fw.flash %s\n", file);
    return UCXAPP_OK;
}

static void currentVersion(ucxapp_t *app, char *out, size_t size)
{
    const char *text = NULL;

    out[0] = '\0';
    if (uCxGeneralGetSoftwareVersionBegin(app->ucx, &text) && text != NULL) {
        snprintf(out, size, "%s", text);
    }
    uCxEnd(app->ucx);
}

/* Current vs newest GitHub release; downloads (unless already in the store), flashes and verifies. */
static int cmdFwUpdate(ucxapp_t *app, int argc, char *argv[])
{
    char path[512];
    char name[128];
    char current[64];
    int cur[4];
    int latest[4];
    bool force = false;
    bool allowEval = false;
    char *flashArgv[3];
    int flashArgc = 2;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "force") == 0) {
            force = true;
        } else if (strcmp(argv[i], "eval") == 0) {
            allowEval = true;
        } else if (flashArgc == 2) {
            flashArgv[2] = argv[i];
            flashArgc = 3;
        } else {
            return UCXAPP_ERR_USAGE;
        }
    }
    currentVersion(app, current, sizeof(current));
    ucxapp_print("current firmware: %s\n", current[0] != '\0' ? current : "unknown");
    if (!fwLookupLatest(app, allowEval, path, sizeof(path), name, sizeof(name))) {
        return UCXAPP_ERR_FAILED;
    }
    if (!parseVersion(name, latest)) {
        ucxapp_print("ERROR: cannot read the version of %s\n", name);
        return UCXAPP_ERR_FAILED;
    }
    if (latest[3] != 0) {
        ucxapp_print("latest firmware:  %d.%d.%d-%03d (%s)\n", latest[0], latest[1], latest[2], latest[3], name);
    } else {
        ucxapp_print("latest firmware:  %d.%d.%d (%s)\n", latest[0], latest[1], latest[2], name);
    }
    if (!force && parseVersion(current, cur) && compareVersion(cur, latest) >= 0) {
        ucxapp_print("already up to date; use 'fw.update force' to flash anyway\n");
        return UCXAPP_OK;
    }

    size_t len = 0;
    uint8_t *existing = ucxapp_store_load(name, &len);
    bool have = existing != NULL && len > 0;
    free(existing);
    if (have) {
        ucxapp_print("using %s already in the store\n", name);
    } else if (!fwFetch(app, path, name, name)) {
        return UCXAPP_ERR_FAILED;
    }

    flashArgv[0] = "fw.flash";
    flashArgv[1] = name;
    int rc = cmdFwFlash(app, flashArgc, flashArgv);
    if (rc != UCXAPP_OK || app->ucx == NULL) {
        return rc != UCXAPP_OK ? rc : UCXAPP_ERR_FAILED;
    }
    currentVersion(app, current, sizeof(current));
    if (!parseVersion(current, cur) || cur[0] != latest[0] || cur[1] != latest[1] || cur[2] != latest[2] ||
        (latest[3] != 0 && cur[3] != latest[3])) {
        ucxapp_print("ERROR: module reports %s, expected %d.%d.%d-%d\n", current, latest[0], latest[1], latest[2],
                     latest[3]);
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("updated to %s\n", current);
    return UCXAPP_OK;
}

static int cmdFwDownload(ucxapp_t *app, int argc, char *argv[])
{
    static char line[2300];

    bool allowEval = argc >= 2 && strcmp(argv[1], "eval") == 0;
    if (argc == 1 || (argc >= 2 && argc <= 3 && (strcmp(argv[1], "latest") == 0 || allowEval))) {
        return fwDownloadLatest(app, argc, argv, allowEval);
    }
    if (argc < 3 || argc > 4 || strchr(argv[1], '"') != NULL || strchr(argv[2], '"') != NULL ||
        strlen(argv[1]) > 2048) {
        return UCXAPP_ERR_USAGE;
    }
    snprintf(line, sizeof(line), "http.download \"%s\" \"%s\"", argv[1], argv[2]);
    int rc = ucxapp_cmd_exec(app, line);
    if (rc != UCXAPP_OK) {
        return rc;
    }

    size_t len = 0;
    uint8_t *data = ucxapp_store_load(argv[2], &len);
    if (data == NULL) {
        ucxapp_print("ERROR: cannot read back %s\n", argv[2]);
        return UCXAPP_ERR_FAILED;
    }
    char hex[UCXAPP_SHA256_HEX_LEN];
    ucxapp_sha256_hex(data, len, hex);
    free(data);
    ucxapp_print("sha256: %s\n", hex);
    if (argc == 4 && !ucxapp_hex_equal(hex, argv[3])) {
        ucxapp_print("ERROR: sha256 mismatch (expected %s); file removed\n", argv[3]);
        ucxapp_store_remove(argv[2]);
        return UCXAPP_ERR_FAILED;
    }
    return UCXAPP_OK;
}

static void listLocal(const char *name, uint64_t size, void *ctx)
{
    int *count = ctx;
    if (endsWithNoCase(name, ".zip") || endsWithNoCase(name, ".bin")) {
        ucxapp_print("%-40s %10llu bytes\n", name, (unsigned long long)size);
        (*count)++;
    }
}

/* Firmware zips and bins in the app store, the files fw.update and fw.flash use. */
static int cmdFwList(ucxapp_t *app, int argc, char *argv[])
{
    int count = 0;

    (void)app;
    (void)argv;
    if (argc != 1) {
        return UCXAPP_ERR_USAGE;
    }
    if (ucxapp_store_list(listLocal, &count) < 0) {
        ucxapp_print("ERROR: cannot list the store\n");
        return UCXAPP_ERR_FAILED;
    }
    if (count == 0) {
        ucxapp_print("no firmware downloaded; use fw.download or fw.update\n");
    }
    return UCXAPP_OK;
}

static void printAsset(const char *path, const char *name, void *ctx)
{
    (void)path;
    ucxapp_print("%s%s\n", name, strstr(name, FW_EVAL_TAG) != NULL ? "  (evaluation)" : "");
    (*(int *)ctx)++;
}

/* Every firmware release on GitHub for the connected module (or the family given), newest first. */
static int cmdFwGithubList(ucxapp_t *app, int argc, char *argv[])
{
    char family[16];
    int count = 0;

    if (argc > 2 || (argc == 2 && (strncmp(argv[1], "NORA-", 5) != 0 || strlen(argv[1]) < 8 ||
                                   strlen(argv[1]) >= sizeof(family)))) {
        return UCXAPP_ERR_USAGE;
    }
    if (argc == 2) {
        snprintf(family, sizeof(family), "%s", argv[1]);
    } else if (!connectedFamily(app, family, sizeof(family))) {
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("%s firmware releases on GitHub, newest first:\n", family);
    if (!scanReleases(app, family, true, printAsset, &count)) {
        return UCXAPP_ERR_FAILED;
    }
    if (count == 0) {
        ucxapp_print("no firmware releases for %s\n", family);
    }
    return UCXAPP_OK;
}

static const ucxapp_cmd_t gFwCmds[] = {
    { "fw.download", "[latest|eval [file]] | <url> <file> [sha256]", "Download the newest GitHub firmware for this module (default; 'eval' includes evaluation builds), or a URL; always through the module with a SHA-256 check", UCXAPP_CMD_NEEDS_DEVICE, cmdFwDownload },
    { "fw.bootloader", "<port> <file.bin|file.zip> [baud=921600]", "Flash a module stuck in bootloader mode (no AT interface); disconnect first", UCXAPP_CMD_DANGER, cmdFwBootloader },
    { "fw.flash",    "<file.bin|file.zip> [baud=921600]", "Update the module firmware over XMODEM", UCXAPP_CMD_NEEDS_DEVICE | UCXAPP_CMD_DANGER, cmdFwFlash },
    { "fw.update",   "[force] [eval] [baud=921600]", "If GitHub has newer firmware: download it to the store, flash and verify the version (through the module's Wi-Fi; 'eval' includes evaluation builds)", UCXAPP_CMD_NEEDS_DEVICE | UCXAPP_CMD_DANGER, cmdFwUpdate },
    { "fw.list",     "", "List the firmware zips and bins downloaded to the app store", 0, cmdFwList },
    { "fw.github.list", "[NORA-W36]", "List all firmware releases on GitHub for the connected module (or the family given), newest first; evaluation builds are marked (through the module's Wi-Fi)", 0, cmdFwGithubList },
};

void ucxapp_register_fw_cmds(void)
{
    ucxapp_cmd_register(gFwCmds, sizeof(gFwCmds) / sizeof(gFwCmds[0]));
}
