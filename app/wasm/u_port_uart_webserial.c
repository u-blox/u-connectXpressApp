/* UART ports for the browser build: the page owns the Web Serial ports (ucxapp-wasm.js), feeds received bytes in
 * with ucxapp_webserial_rx() and sends what is written. "webserial" is the module's port, which the page opens
 * itself at 115200; "serial1" to "serial3" are ports the user picked on the page (a GNSS receiver, an IMU, a
 * modem), which the page opens at the baud rate asked for when the app opens them. */

#include <emscripten/emscripten.h>
#include <emscripten/threading.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "u_port_uart.h"

#define RX_SIZE   65536
#define PORTS     4       /* 0 the module's, 1 to 3 the picked ones */
#define OPEN_MS   5000    /* the page opens a picked port within this, or the open fails */

typedef struct {
    uint8_t rx[RX_SIZE];
    size_t head, count;
    int ready;      /* the page has the port open: 1; it could not open it: -1; else 0 */
    bool open;
    bool wake;
} port_t;

static pthread_mutex_t gMutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t gCond = PTHREAD_COND_INITIALIZER;
static port_t gPort[PORTS];

static port_t *portOf(uPortUartHandle_t handle)
{
    port_t *p = (port_t *)handle;

    return p >= &gPort[0] && p <= &gPort[PORTS - 1] ? p : NULL;
}

/* Open and the page still has its port. A lost port (unplugged, closed by the page) fails every read at once, so
 * a command in flight ends with an I/O error instead of waiting out its timeout. Called with gMutex held. */
static bool alive(const port_t *p)
{
    return p->open && p->ready == 1;
}

/* Called by the page (main thread) for every chunk a serial port delivers; bytes beyond the ring are lost. */
EMSCRIPTEN_KEEPALIVE void ucxapp_webserial_port_rx(int port, const uint8_t *data, int len)
{
    if (port < 0 || port >= PORTS) {
        return;
    }
    pthread_mutex_lock(&gMutex);
    for (int i = 0; i < len && gPort[port].open && gPort[port].count < RX_SIZE; i++) {
        gPort[port].rx[(gPort[port].head + gPort[port].count++) % RX_SIZE] = data[i];
    }
    pthread_cond_broadcast(&gCond);
    pthread_mutex_unlock(&gMutex);
}

/* The page opened (1), lost (0) or could not open (-1) a serial port. */
EMSCRIPTEN_KEEPALIVE void ucxapp_webserial_port_ready(int port, int ready)
{
    if (port < 0 || port >= PORTS) {
        return;
    }
    pthread_mutex_lock(&gMutex);
    gPort[port].ready = ready;
    pthread_cond_broadcast(&gCond);
    pthread_mutex_unlock(&gMutex);
}

/* the module's port, as the page has always called it */
EMSCRIPTEN_KEEPALIVE void ucxapp_webserial_rx(const uint8_t *data, int len)
{
    ucxapp_webserial_port_rx(0, data, len);
}

EMSCRIPTEN_KEEPALIVE void ucxapp_webserial_ready(int ready)
{
    ucxapp_webserial_port_ready(0, ready != 0 ? 1 : 0);
}

static void deadline(struct timespec *until, int32_t timeoutMs)
{
    clock_gettime(CLOCK_REALTIME, until);
    until->tv_sec += timeoutMs / 1000;
    until->tv_nsec += (long)(timeoutMs % 1000) * 1000000L;
    if (until->tv_nsec >= 1000000000L) {
        until->tv_nsec -= 1000000000L;
        until->tv_sec++;
    }
}

/* Waits until data, a wake or the timeout (-1 = forever); called with gMutex held. */
static void waitData(const port_t *p, int32_t timeoutMs)
{
    struct timespec until;

    if (timeoutMs < 0) {
        while (p->count == 0 && !p->wake && alive(p)) {
            pthread_cond_wait(&gCond, &gMutex);
        }
        return;
    }
    deadline(&until, timeoutMs);
    while (p->count == 0 && !p->wake && alive(p)) {
        if (pthread_cond_timedwait(&gCond, &gMutex, &until) != 0) {
            break;
        }
    }
}

/* 0 for "webserial", 1 to 3 for "serial1" to "serial3", -1 for any other name */
static int portNamed(const char *name)
{
    if (name == NULL) {
        return -1;
    }
    if (strcmp(name, "webserial") == 0) {
        return 0;
    }
    return strncmp(name, "serial", 6) == 0 && name[6] >= '1' && name[6] < '0' + PORTS && name[7] == '\0'
           ? name[6] - '0' : -1;
}

uPortUartHandle_t uPortUartOpen(const char *pDevName, int32_t baudRate, bool useFlowControl)
{
    int n = portNamed(pDevName);
    port_t *p = n >= 0 ? &gPort[n] : NULL;
    uPortUartHandle_t handle = NULL;

    (void)useFlowControl;
    if (p == NULL) {
        return NULL;
    }
    pthread_mutex_lock(&gMutex);
    if (!p->open && n > 0) {
        struct timespec until;

        /* a picked port: the page opens it now, at this baud rate */
        p->ready = 0;
        MAIN_THREAD_ASYNC_EM_ASM({ Module.ucxSerialOpen($0, $1); }, n, baudRate > 0 ? baudRate : 115200);
        deadline(&until, OPEN_MS);
        while (p->ready == 0 && pthread_cond_timedwait(&gCond, &gMutex, &until) == 0) {
        }
        if (p->ready != 1) {
            p->ready = 0;
            MAIN_THREAD_ASYNC_EM_ASM({ Module.ucxSerialClose($0); }, n);    /* too late, or never: not left open */
        }
    }
    if (p->ready == 1 && !p->open) {
        p->open = true;
        p->wake = false;
        p->head = p->count = 0;
        handle = p;
    }
    pthread_mutex_unlock(&gMutex);
    return handle;
}

void uPortUartClose(uPortUartHandle_t handle)
{
    port_t *p = portOf(handle);

    if (p == NULL) {
        return;
    }
    pthread_mutex_lock(&gMutex);
    p->open = false;
    if (p != &gPort[0]) {
        p->ready = 0;
        MAIN_THREAD_ASYNC_EM_ASM({ Module.ucxSerialClose($0); }, (int)(p - gPort));
    }
    pthread_cond_broadcast(&gCond);
    pthread_mutex_unlock(&gMutex);
}

int32_t uPortUartWrite(uPortUartHandle_t handle, const void *pData, size_t length)
{
    port_t *p = portOf(handle);

    if (p == NULL || pData == NULL || length == 0 || p->ready != 1) {
        return -1;
    }
    uint8_t *copy = (uint8_t *)malloc(length);
    if (copy == NULL) {
        return -1;
    }
    memcpy(copy, pData, length);
    /* The page writes it and frees the copy. */
    MAIN_THREAD_ASYNC_EM_ASM({ Module.ucxSerialWrite($0, $1, $2); }, copy, (int)length, (int)(p - gPort));
    return (int32_t)length;
}

int32_t uPortUartRead(uPortUartHandle_t handle, void *pData, size_t length, int32_t timeoutMs)
{
    port_t *p = portOf(handle);
    size_t n = 0;

    if (p == NULL || length == 0) {
        return -1;
    }
    if (pData == NULL) {
        return 0;
    }
    pthread_mutex_lock(&gMutex);
    waitData(p, timeoutMs);
    while (n < length && p->count > 0) {
        ((uint8_t *)pData)[n++] = p->rx[p->head];
        p->head = (p->head + 1) % RX_SIZE;
        p->count--;
    }
    p->wake = false;
    bool ok = alive(p);
    pthread_mutex_unlock(&gMutex);
    return ok ? (int32_t)n : -1;
}

int32_t uPortUartWaitForData(uPortUartHandle_t handle, int32_t timeoutMs)
{
    port_t *p = portOf(handle);
    int32_t result;

    if (p == NULL) {
        return -1;
    }
    pthread_mutex_lock(&gMutex);
    waitData(p, timeoutMs);
    result = !alive(p) ? -1 : p->count > 0 ? 1 : 0;
    p->wake = false;
    pthread_mutex_unlock(&gMutex);
    return result;
}

void uPortUartWake(uPortUartHandle_t handle)
{
    port_t *p = portOf(handle);

    if (p == NULL) {
        return;
    }
    pthread_mutex_lock(&gMutex);
    p->wake = true;
    pthread_cond_broadcast(&gCond);
    pthread_mutex_unlock(&gMutex);
}

void uPortUartRxSignalFromIsr(void)
{
}
