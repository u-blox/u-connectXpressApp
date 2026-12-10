/* Bare-metal entry for the STM32 build: command shell on the ST-Link console (USART3),
 * u-connectXpress module on the UART named by U_EXAMPLE_UART (USART1 on NUCLEO-H753ZI). */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "FreeRTOS.h"
#include "task.h"

#include "ucxapp_cmd.h"
#include "ucxapp_flashfs.h"
#include "ucxapp_sdcard.h"
#ifdef UCXAPP_SECURE
#include "ucxapp_secure.h"
#endif
#include "ucxapp_store.h"
#include "u_cx_system.h"
#include "u_port.h"

#ifndef U_EXAMPLE_UART
#define U_EXAMPLE_UART "USART1"
#endif
#ifndef UCXAPP_MODULE_BAUD
#define UCXAPP_MODULE_BAUD 115200
#endif
#ifndef UCXAPP_STACK_WORDS
#define UCXAPP_STACK_WORDS 6144
#endif
/* UCXAPP_LITE (NUCLEO-F103RB, 20 KB RAM): no net, MQTT or cert packs and small AT buffers. */
#ifndef UCXAPP_RX_BUFFER_SIZE
#define UCXAPP_RX_BUFFER_SIZE 8192
#endif
#ifndef UCXAPP_URC_BUFFER_SIZE
#define UCXAPP_URC_BUFFER_SIZE 4096
#endif

/* Provided by main_stm32.c (ST-Link VCP, interrupt-fed RX ring). */
extern int32_t exampleConsoleUartRead(uint8_t *pByte, int32_t timeoutMs);
extern int32_t exampleConsoleUartWrite(const void *pData, size_t length);
extern int app_main(int argc, char *argv[]);

/* ---- console I/O ---------------------------------------------------------- */

static void consoleWrite(const char *text, size_t len)
{
    size_t start = 0;

    for (size_t i = 0; i < len; i++) {
        if (text[i] == '\n') {
            exampleConsoleUartWrite(text + start, i - start);
            exampleConsoleUartWrite("\r\n", 2);
            start = i + 1;
        }
    }
    if (start < len) {
        exampleConsoleUartWrite(text + start, len - start);
    }
}

/* Poll every 1 ms while someone types or pastes, every 10 ms once the console has been quiet for a
 * while; the interrupt-fed ring holds 2 KB, so nothing is lost in between. */
#define CONSOLE_FAST_POLL_MS  1
#define CONSOLE_SLOW_POLL_MS  10
#define CONSOLE_QUIET_MS      200

static int consoleReadline(char *buf, size_t size)
{
    size_t len = 0;
    uint8_t c;
    static bool lastWasCr;   /* the \n of a \r\n comes in the next call */
    TickType_t lastByte = xTaskGetTickCount();

    for (;;) {
        if (exampleConsoleUartRead(&c, 0) == 0) {
            bool quiet = (xTaskGetTickCount() - lastByte) * portTICK_PERIOD_MS >= CONSOLE_QUIET_MS;
            vTaskDelay(pdMS_TO_TICKS(quiet ? CONSOLE_SLOW_POLL_MS : CONSOLE_FAST_POLL_MS));
            continue;
        }
        lastByte = xTaskGetTickCount();
        if (c == '\n' && lastWasCr) {
            lastWasCr = false;
            continue;
        }
        lastWasCr = (c == '\r');
        if (c == '\r' || c == '\n') {
            exampleConsoleUartWrite("\r\n", 2);
            buf[len] = '\0';
            return (int)len;
        }
        if ((c == 0x08 || c == 0x7f) && len > 0) {
            len--;
            exampleConsoleUartWrite("\b \b", 3);
        } else if (c >= 0x20 && c < 0x7f && len + 1 < size) {
            buf[len++] = (char)c;
            exampleConsoleUartWrite(&c, 1);
        }
    }
}

static int consoleGetByte(int timeoutMs)
{
    uint8_t c;
    TickType_t start = xTaskGetTickCount();

    for (;;) {
        if (exampleConsoleUartRead(&c, 0) == 1) {
            return c;
        }
        if ((int)((xTaskGetTickCount() - start) * portTICK_PERIOD_MS) >= timeoutMs) {
            return -1;
        }
        vTaskDelay(pdMS_TO_TICKS(1));
    }
}

static void consolePutRaw(const uint8_t *data, size_t len)
{
    exampleConsoleUartWrite(data, len);
}

static const ucxapp_io_t gConsoleIo = { consoleWrite, consoleReadline, consoleGetByte, consolePutRaw };

/* ---- module connection ---------------------------------------------------- */

static uCxAtClient_t gAtClient;
static uCxAtClientConfig_t gAtConfig;
static uCxHandle_t gUcxHandle;
static char gRxBuffer[UCXAPP_RX_BUFFER_SIZE];
static char gUrcBuffer[UCXAPP_URC_BUFFER_SIZE];
static bool gConnected;
static int32_t gModuleBaud = UCXAPP_MODULE_BAUD;

static bool connectModule(const char *port)
{
    uPortInit();
    memset(&gAtConfig, 0, sizeof(gAtConfig));
    gAtConfig.pRxBuffer = gRxBuffer;
    gAtConfig.rxBufferLen = sizeof(gRxBuffer);
    gAtConfig.pUrcBuffer = gUrcBuffer;
    gAtConfig.urcBufferLen = sizeof(gUrcBuffer);
    gAtConfig.pUartDevName = port;

    uCxAtClientInit(&gAtConfig, &gAtClient);
    int32_t result = uCxAtClientOpen(&gAtClient, gModuleBaud, false);
    if (result != 0) {
        ucxapp_print("ERROR: cannot open %s (%d)\n", port, (int)result);
        uCxAtClientDeinit(&gAtClient);
        uPortDeinit();
        return false;
    }
    uCxInit(&gAtClient, &gUcxHandle);
    ucxapp_events_init();
    ucxapp_urc_register(&gUcxHandle);
    if (uCxSystemSetEchoOff(&gUcxHandle) != 0) {
        ucxapp_print("warning: could not disable echo (is the module on %s at %d baud?)\n", port,
                     (int)gModuleBaud);
    }
    if (uCxSystemSetExtendedError(&gUcxHandle, U_SYS_EXTENDED_ERRORS_ON) != 0) {
        ucxapp_print("warning: could not enable extended error codes\n");
    }
    ucxapp_adopt_connections(&gUcxHandle);
    ucxapp_udp_reset_limit();
    gConnected = true;
    return true;
}

static void disconnectModule(void)
{
    if (!gConnected) {
        return;
    }
#ifdef UCXAPP_TRIGGER
    ucxapp_trigger_quiesce();
#endif
    ucxapp_events_deinit();
    uCxAtClientClose(&gAtClient);
    uCxAtClientDeinit(&gAtClient);
    uPortDeinit();
    gConnected = false;
}

static int cmdDeviceConnect(ucxapp_t *app, int argc, char *argv[])
{
    if (argc > 3) {
        return UCXAPP_ERR_USAGE;
    }
    if (argc == 3) {
        gModuleBaud = atoi(argv[2]);
    }
    if (gConnected) {
        ucxapp_print("already connected\n");
        return UCXAPP_OK;
    }
    if (!connectModule(argc == 2 ? argv[1] : U_EXAMPLE_UART)) {
        return UCXAPP_ERR_FAILED;
    }
    app->ucx = &gUcxHandle;
    ucxapp_print("connected to %s\n", argc == 2 ? argv[1] : U_EXAMPLE_UART);
    return UCXAPP_OK;
}

static int cmdDeviceDisconnect(ucxapp_t *app, int argc, char *argv[])
{
    (void)argc;
    (void)argv;
    app->ucx = NULL;
    disconnectModule();
    return UCXAPP_OK;
}

#define BRIDGE_EXIT_KEY  0x1D   /* Ctrl-] */
#define BRIDGE_GUARD_MS  1000

/* Ctrl-] exits only when surrounded by BRIDGE_GUARD_MS of console silence, so binary transfers pass through. */
static int cmdBridge(ucxapp_t *app, int argc, char *argv[])
{
    int32_t baud = gModuleBaud;
    uint8_t b;
    uint32_t lastConsoleMs;
    uint32_t exitKeyMs = 0;
    bool exitPending = false;

    if (argc > 2) {
        return UCXAPP_ERR_USAGE;
    }
    if (argc == 2) {
        baud = atoi(argv[1]);
    }
    app->ucx = NULL;
    disconnectModule();
    uPortInit();
    uPortUartHandle_t uart = uPortUartOpen(U_EXAMPLE_UART, baud, false);
    if (uart == NULL) {
        uPortDeinit();
        ucxapp_print("ERROR: cannot open %s\n", U_EXAMPLE_UART);
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("bridge: console <-> module (%s, %d baud). Ctrl-] with 1 s silence around it exits.\n",
                 U_EXAMPLE_UART, (int)baud);
    lastConsoleMs = (uint32_t)(xTaskGetTickCount() * portTICK_PERIOD_MS);
    for (;;) {
        uint32_t now = (uint32_t)(xTaskGetTickCount() * portTICK_PERIOD_MS);

        if (uPortUartRead(uart, &b, 1, 0) == 1) {
            exampleConsoleUartWrite(&b, 1);
        }
        if (exitPending && now - exitKeyMs >= BRIDGE_GUARD_MS) {
            break;
        }
        if (exampleConsoleUartRead(&b, 0) == 1) {
            if (exitPending) {
                uint8_t key = BRIDGE_EXIT_KEY;
                exitPending = false;
                uPortUartWrite(uart, &key, 1);
            }
            if (b == BRIDGE_EXIT_KEY && now - lastConsoleMs >= BRIDGE_GUARD_MS) {
                exitPending = true;
                exitKeyMs = now;
            } else {
                uPortUartWrite(uart, &b, 1);
            }
            lastConsoleMs = now;
        } else if (!exitPending) {
            taskYIELD();
        }
    }
    uPortUartClose(uart);
    uPortDeinit();
    ucxapp_print("\nbridge closed\n");
    if (connectModule(U_EXAMPLE_UART)) {
        app->ucx = &gUcxHandle;
    }
    return UCXAPP_OK;
}

typedef enum { STORE_RAM, STORE_FLASH, STORE_SD } storeKind_t;

static storeKind_t gStoreKind = STORE_RAM;

/* SD card first, then the flash area, then RAM. */
static void mountStore(void)
{
    const ucxapp_store_ops_t *ops;
    uint32_t size = 0;

    if ((ops = ucxapp_sdcard_mount(&size)) != NULL) {
        gStoreKind = STORE_SD;
        ucxapp_print("files: SD card, %u MB\n", (unsigned)size);
    } else if ((ops = ucxapp_flashfs_mount(&size)) != NULL) {
        gStoreKind = STORE_FLASH;
        ucxapp_print("files: %u KB in flash\n", (unsigned)size);
    } else {
        ops = &ucxapp_store_ram;
        gStoreKind = STORE_RAM;
        ucxapp_print("files: RAM only (lost at reset)\n");
    }
    ucxapp_store_set_backend(ops);
#ifdef UCXAPP_SECURE
    /* the install key stays in internal flash, so a pulled SD card holds only sealed keys */
    ucxapp_secure_set_key_store(ucxapp_flashfs_mount(NULL), "internal flash");
    ucxapp_secure_init();
#endif
}

static int cmdFileMount(ucxapp_t *app, int argc, char *argv[])
{
    (void)app;
    (void)argc;
    (void)argv;
    mountStore();
    return UCXAPP_OK;
}

static int cmdFileFormat(ucxapp_t *app, int argc, char *argv[])
{
    bool ok;

    (void)app;
    if (argc != 2 || (strcmp(argv[1], "yes") != 0 && strcmp(argv[1], "sd") != 0)) {
        return UCXAPP_ERR_USAGE;
    }
    if (strcmp(argv[1], "sd") == 0 || gStoreKind == STORE_SD) {
        ok = ucxapp_sdcard_format();
        if (ok) {
            mountStore();
        }
    } else {
        ok = ucxapp_flashfs_format();
    }
    if (!ok) {
        ucxapp_print("format failed (no SD card or flash file area)\n");
        return UCXAPP_ERR_FAILED;
    }
    ucxapp_print("all files erased\n");
    return UCXAPP_OK;
}

static const ucxapp_cmd_t gConnectCmds[] = {
    { "bridge",            "[baud]", "Transparent console<->module bridge, Ctrl-] exits", 0, cmdBridge },
    { "dev.connect",       "[uart] [baud]", "Connect to the module (default " U_EXAMPLE_UART ")", 0, cmdDeviceConnect },
    { "dev.disconnect",    "",       "Disconnect from the module",                         0, cmdDeviceDisconnect },
    { "file.format",       "yes|sd", "Erase all files (sd: create a FAT volume on the card)", 0, cmdFileFormat },
    { "file.mount",        "",       "Use the SD card if inserted, else flash or RAM",     0, cmdFileMount },
};

static void appTask(void *arg)
{
    ucxapp_t app = { NULL };
    char line[] = "dev.connect";

    (void)arg;
    ucxapp_io_set(&gConsoleIo);
    ucxapp_print("\nu-connectXpressApp (STM32), module on %s at %d baud\n", U_EXAMPLE_UART, (int)UCXAPP_MODULE_BAUD);
    mountStore();

    /* Menu order (ucxapp_ui.c), as in ucxapp_main.c; the examples pack must come last. */
    ucxapp_cmd_register(gConnectCmds, sizeof(gConnectCmds) / sizeof(gConnectCmds[0]));
    ucxapp_register_device_cmds();
#ifndef UCXAPP_LITE
    ucxapp_register_cfg_cmds();
#endif
    ucxapp_register_sys_cmds();
    ucxapp_register_bt_cmds();
    ucxapp_register_gatt_cmds();
    ucxapp_register_wifi_cmds();
#ifndef UCXAPP_LITE
    ucxapp_register_wifiloc_cmds();
    ucxapp_register_thread_cmds();
    ucxapp_register_net_cmds();
#endif
    ucxapp_register_sock_cmds();
#ifndef UCXAPP_LITE
    ucxapp_register_mdns_cmds();
    ucxapp_register_mqtt_cmds();
    ucxapp_register_cert_cmds();
    ucxapp_register_perf_cmds();
#endif
    ucxapp_register_app_cmds();
#ifndef UCXAPP_LITE
    ucxapp_register_time_cmds();
    ucxapp_register_usecase_cmds();
    ucxapp_register_ymodem_cmds();
#endif
#ifdef UCXAPP_CAN_HW
    ucxapp_register_can_cmds();
#endif
#ifdef UCXAPP_HW_BOARD
    ucxapp_register_hw_cmds();
#endif
#ifdef UCXAPP_TRIGGER
    ucxapp_register_trigger_cmds();
#endif
#ifdef UCXAPP_WEB
    ucxapp_register_web_cmds();
    ucxapp_register_manual_cmds();
    ucxapp_register_conn_cmds();
#endif
#ifdef UCXAPP_SECURE
    ucxapp_register_secure_cmds();
#endif
#ifndef UCXAPP_LITE
    ucxapp_register_examples_cmds();
#endif

    if (ucxapp_cmd_exec(&app, line) != UCXAPP_OK) {
        ucxapp_print("continuing without a device\n");
    }
    for (;;) {
        ucxapp_shell_run(&app);   /* 'exit' only re-prompts; there is nowhere to return to */
    }
}

/* configUSE_IDLE_HOOK is 0 in the shared FreeRTOSConfig.h, so the idle task would spin at full
 * power. This task shares the idle priority (the idle task yields to it) and stops the core until
 * the next interrupt; any interrupt that readies a task preempts it at once, so latency is unchanged. */
static void sleepTask(void *arg)
{
    (void)arg;
    for (;;) {
        __asm volatile ("dsb\n\twfi\n\tisb" ::: "memory");
    }
}

int app_main(int argc, char *argv[])
{
    (void)argc;
    (void)argv;
    /* The caller's task stack is too small for the command layer. */
    if (xTaskCreate(appTask, "ucxapp", UCXAPP_STACK_WORDS, NULL, 4, NULL) != pdPASS) {
        printf("ERROR: cannot create the application task\r\n");
    }
    if (xTaskCreate(sleepTask, "sleep", configMINIMAL_STACK_SIZE, NULL, tskIDLE_PRIORITY, NULL) != pdPASS) {
        printf("warning: no sleep task, the CPU stays awake when idle\r\n");
    }
    vTaskDelete(NULL);
    return 0;
}
