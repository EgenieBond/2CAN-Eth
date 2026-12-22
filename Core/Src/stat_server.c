/*
 * stat_server.c
 *      Author: Egenie
 *
 * Второй TCP-сервер для диагностики CAN (порт STAT_PORT), бинарный формат.
 *
 * Буфер на канал статический и пишется напрямую (CanTask_PackStats), без
 * промежуточной строки. Всё выполняется в tcpip-потоке.
 */

#include "stat_server.h"
#include "can_task.h"   /* STAT_BIN_SIZE, CanTask_PackStats */
#include "app_queues.h"
#include "debug_uart.h"

#include "lwip/tcp.h"
#include "lwip/tcpip.h"
#include "lwip/pbuf.h"

#include <stdint.h>
#include <stddef.h>
#include <string.h>

/* Порт второго сервера. Не должен совпадать с 2001/2002 (каналы). */
#define STAT_PORT          2003U
#define STAT_BACKLOG       2U

/* Определены в can_task.c. */
void CanTask_PackStats(uint8_t channel_id, uint8_t *buf);

static struct tcp_pcb *g_stat_listen = NULL;

/* Буферы ответа по каналам. Используются только в tcpip-потоке. */
static uint8_t g_stat_buf[NUM_CHANNELS][STAT_BIN_SIZE] __attribute__((aligned(4)));

/* Отправляет клиенту блоки всех каналов. Только tcpip-поток. */
static void stat_send_all(struct tcp_pcb *pcb)
{
    uint8_t ch;

    /* Ответ целиком или ничего: проверяем место в буфере отправки заранее,
     * чтобы клиент не получил обрезанный ответ (он ждёт ровно NUM_CHANNELS блоков). */
    if (tcp_sndbuf(pcb) < (u16_t)(NUM_CHANNELS * STAT_BIN_SIZE))
    {
        LOG_DBG("[STAT] буфер отправки полон, ответ пропущен\r\n");
        return;
    }

    for (ch = 0; ch < NUM_CHANNELS; ch++)
    {
        CanTask_PackStats(ch, g_stat_buf[ch]);

        if (tcp_write(pcb, g_stat_buf[ch], (u16_t)STAT_BIN_SIZE, TCP_WRITE_FLAG_COPY) != ERR_OK)
        {
            LOG_DBG("[STAT] ch%u: tcp_write не прошёл (ERR_MEM?)\r\n", (unsigned)ch);
            return;
        }
    }

    (void)tcp_output(pcb);
}

/* Приём данных от клиента. Считает символы '?' и на каждый отвечает. */
static err_t stat_recv(void *arg, struct tcp_pcb *pcb, struct pbuf *p, err_t err)
{
    struct pbuf *q;
    uint16_t queries = 0U;
    uint16_t k;

    (void)arg;
    (void)err;

    if (p == NULL)
    {
        /* Клиент закрыл соединение: отключаем callback и закрываем pcb. */
        tcp_recv(pcb, NULL);
        tcp_close(pcb);
        return ERR_OK;
    }

    for (q = p; q != NULL; q = q->next)
    {
        const uint8_t *d = (const uint8_t *)q->payload;
        uint16_t i;
        for (i = 0U; i < q->len; i++)
        {
            if (d[i] == (uint8_t)'?')
            {
                queries++;
            }
        }
    }

    tcp_recved(pcb, p->tot_len);
    pbuf_free(p);

    for (k = 0U; k < queries; k++)
    {
        stat_send_all(pcb);
    }
    return ERR_OK;
}

/* Новое подключение клиента. */
static err_t stat_accept(void *arg, struct tcp_pcb *newpcb, err_t err)
{
    (void)arg;

    if ((err != ERR_OK) || (newpcb == NULL))
    {
        return ERR_VAL;
    }

    /* Ответы короткие, не ждём накопления: отключаем алгоритм Нейгла. */
    tcp_nagle_disable(newpcb);
    tcp_recv(newpcb, stat_recv);

    LOG_INFO("[STAT] client connected (port %u)\r\n", (unsigned)STAT_PORT);
    return ERR_OK;
}

/* Создание слушающего сокета. Выполняется в tcpip-потоке. */
static void stat_server_start_cb(void *ctx)
{
    struct tcp_pcb *pcb;
    err_t err;
    err_t err2 = ERR_OK;

    (void)ctx;

    if (g_stat_listen != NULL)
    {
        LOG_INFO("[STAT] already listening\r\n");
        return;
    }

    pcb = tcp_new_ip_type(IPADDR_TYPE_V4);
    if (pcb == NULL)
    {
        LOG_ERR("[STAT] tcp_new_ip_type failed\r\n");
        return;
    }

    err = tcp_bind(pcb, IP_ANY_TYPE, STAT_PORT);
    if (err != ERR_OK)
    {
        LOG_ERR("[STAT] tcp_bind(%u) failed err=%d (порт занят?)\r\n",
                (unsigned)STAT_PORT, (int)err);
        tcp_close(pcb);
        return;
    }

    pcb = tcp_listen_with_backlog_and_err(pcb, STAT_BACKLOG, &err2);
    if (pcb == NULL)
    {
        LOG_ERR("[STAT] tcp_listen failed err=%d\r\n", (int)err2);
        return;
    }

    g_stat_listen = pcb;
    tcp_accept(pcb, stat_accept);

    LOG_INFO("[STAT] listening on port %u\r\n", (unsigned)STAT_PORT);
}

void RawStatServer_Init(void)
{
    err_t err = tcpip_callback(stat_server_start_cb, NULL);
    if (err != ERR_OK)
    {
        LOG_ERR("[STAT] tcpip_callback failed err=%d (tcpip-поток не запущен?)\r\n", (int)err);
    }
}
