/*
 * can_task.c
 *      Author: Egenie
 *
 *  Обновлено: поддержка ДВУХ независимых физических CAN-каналов
 *  (FDCAN1/FDCAN2). Вместо единственного набора глобальных переменных
 *  -- массив контекстов g_channels[NUM_CHANNELS], по одному на канал.
 *  Задача CanTask() теперь параметризована channel_id (передаётся как
 *  аргумент потока) -- на каждый канал запускается своя копия задачи,
 *  каждая блокируется на СВОЕЙ паре очередей (core_to_can_queues[N]/
 *  can_to_core_queues[N]).
 *
 *  HAL_FDCAN_RxFifo0Callback() остаётся ОДНОЙ функцией на оба канала --
 *  HAL сам передаёт нужный хендл (&hfdcan1 или &hfdcan2), по нему
 *  определяем channel_id и кладём кадр в очередь нужного канала.
 *
 *  ===== АРХИТЕКТУРНОЕ РЕШЕНИЕ: CAN -- МАСТЕР, КРЕДИТ -- ОТ CanTask =====
 *
 *  Кредит (ClientHandler_AddRecvCredit) начисляется ТОЛЬКО после
 *  успешной постановки кадра в TX FIFO CAN (HAL_FDCAN_AddMessageToTxFifoQ
 *  вернул HAL_OK). Пока CAN не "проплюётся", кредит НЕ начисляется,
 *  TCP-окно закрыто, ПК ждёт.
 *
 *  Ключевое: CanTask НЕ забирает кадр из core_to_can_queue, пока TX FIFO
 *  полон. Это заставляет очередь заполняться, CoreTask видит
 *  CORE_CMD_RETRY, eth_to_core_queue заполняется, ClientHandler не может
 *  положить, кредит не начисляется, окно закрыто, ПК ждёт. Так затор
 *  доходит до TCP-окна и тормозит ПК естественным образом.
 *
 *  Таймаут ожидания FIFO -- 100 мс -- защита от вечного зависания при
 *  bus-off. При нормальной работе CAN FIFO освобождается за ~200 мкс
 *  (1 кадр при 1 Мбит/с), так что 100 мс -- это уже авария.
 */

#include "can_task.h"
#include "cmsis_os.h"
#include "app_queues.h"
#include "debug_uart.h"
#include "event_log.h"
#include "can_types.h"
#include "main.h"
#include "client_handler.h"   /* ClientHandler_AddRecvCredit -- кредит от CanTask */
#include "raw_tcp_server.h"   /* RawTcpServer_NotifyChannelDrained() */

#include <stdio.h>
#include <string.h>
#include <stdint.h>

extern FDCAN_HandleTypeDef hfdcan1;
extern FDCAN_HandleTypeDef hfdcan2;

typedef struct
{
    uint32_t prescaler;
    uint32_t sjw;
    uint32_t tseg1;
    uint32_t tseg2;
} can_bittiming_t;

typedef struct
{
    FDCAN_HandleTypeDef *hfdcan;
    osThreadId_t          task_handle;
    uint8_t               started;

    volatile uint32_t rx_irq_count;
    volatile uint32_t rx_ok_count;
    volatile uint32_t rx_queue_drop_count;

    volatile uint32_t tx_fifo_full_count;
    volatile uint32_t tx_fifo_stuck_drop_count;
    volatile uint32_t add_message_fail_count;

    /* Счётчик начисленного кредита (для диагностики). */
    volatile uint32_t tx_credit_granted_bytes;
    volatile uint32_t tx_credit_granted_frames;

    /* ---- Аппаратная диагностика FDCAN (добавлено для теста нагрузки) ----
     * rx_fifo_residual_count: сколько раз после ОДНОГО чтения в ISR в RX FIFO0
     *   ещё остались кадры (признак того, что ISR не успевает вычитывать).
     * rx_fifo_fill_max: максимальное заполнение RX FIFO0 (из 8), по опросу.
     * rx_fifo_lost_samples: сколько опросов видели флаг "RX FIFO0 message lost"
     *   (аппаратная потеря кадра: FIFO был полон, кадр не записан).
     * hw_samples: сколько опросов сделано (1 опрос = HWSTAT_SAMPLE_PERIOD_MS).
     * rec_max / tec_max: максимум счётчиков ошибок приёма/передачи (ECR).
     * bus_off_samples / err_warn_samples / err_passive_samples: сколько опросов
     *   видели состояние шины (PSR). Это ЧИСЛО ОПРОСОВ, не число событий.
     * last_lec: последний код ошибки протокола (PSR.LEC). */
    volatile uint32_t rx_fifo_residual_count;
    volatile uint32_t rx_fifo_fill_max;
    volatile uint32_t rx_fifo_lost_samples;
    volatile uint32_t hw_samples;
    volatile uint32_t rec_max;
    volatile uint32_t tec_max;
    volatile uint32_t bus_off_samples;
    volatile uint32_t err_warn_samples;
    volatile uint32_t err_passive_samples;
    volatile uint32_t last_lec;

    /* Периодический отчёт (раз в CAN_REPORT_PERIOD_MS, пока канал открыт). */
    uint32_t report_start_ms;
    uint32_t report_last_ms;
    uint32_t rep_irq;
    uint32_t rep_ok;
    uint32_t rep_drop;

    /* ---- Счётчики ОШИБОК CAN (добавлено) ----
     * err_frames: все ошибочные кадры, которые узел обнаружил на шине
     *   (аппаратный счётчик CEL в ECR, суммируется в быстром цикле).
     *   Включает ошибки CRC, битов, стаффинга, формы и ACK.
     * rec_now / tec_now: текущие счётчики ошибок приёма и передачи.
     * bus_off_ev / warn_ev / passive_ev: сколько раз пришло прерывание
     *   "bus-off" / "предупреждение" / "пассивный режим" (это СОБЫТИЯ, не опросы).
     * pea_ev / ped_ev: ошибки протокола в арбитраже / в поле данных.
     * fifo_lost_ev: сколько раз RX FIFO0 переполнялся и кадр был потерян
     *   (прерывание RF0L). Это точнее, чем опрос fifo_lost_samples.
     * state_cached: состояние узла по последнему опросу PSR
     *   (0 ACTIVE, 1 WARNING, 2 PASSIVE, 3 BUS_OFF). */
    volatile uint32_t err_frames;
    volatile uint32_t rec_now;
    volatile uint32_t tec_now;
    volatile uint32_t bus_off_ev;
    volatile uint32_t warn_ev;
    volatile uint32_t passive_ev;
    volatile uint32_t pea_ev;
    volatile uint32_t ped_ev;
    volatile uint32_t fifo_lost_ev;
    volatile uint32_t state_cached;
} can_channel_ctx_t;

/* Период опроса аппаратных регистров FDCAN, мс. */
#define HWSTAT_SAMPLE_PERIOD_MS   100U
/* Период отчёта в UART: сколько кадров пришло с шины за последние 10 с. */
#define CAN_REPORT_PERIOD_MS      10000U

static can_channel_ctx_t g_channels[NUM_CHANNELS] =
{
    { NULL, NULL, 0, 0, 0, 0, 0, 0, 0, 0, 0 },
    { NULL, NULL, 0, 0, 0, 0, 0, 0, 0, 0, 0 },
};

static int CanTask_BuildTxHeader(const can_frame_t *frame, FDCAN_TxHeaderTypeDef *hdr);
static int CanTask_GetBitTiming(uint32_t bitrate_bps, can_bittiming_t *bt);
static int CanTask_FdcanRxToCanFrame(const FDCAN_RxHeaderTypeDef *rx_hdr,
                                     const uint8_t *rx_data,
                                     can_frame_t *out_frame);
static void CanTask(void *argument);

static FDCAN_HandleTypeDef *ChannelHandle(uint8_t channel_id)
{
    if (channel_id >= NUM_CHANNELS) { return NULL; }
    return g_channels[channel_id].hfdcan;
}

static int8_t ChannelIdFromHandle(const FDCAN_HandleTypeDef *hfdcan)
{
    for (uint8_t i = 0; i < NUM_CHANNELS; i++)
    {
        if (g_channels[i].hfdcan == hfdcan) { return (int8_t)i; }
    }
    return -1;
}

static int CanTask_BuildTxHeader(const can_frame_t *frame, FDCAN_TxHeaderTypeDef *hdr)
{
    if ((frame == NULL) || (hdr == NULL)) { return -1; }
    if (frame->Size > 8U) { return -1; }

    memset(hdr, 0, sizeof(*hdr));
    hdr->Identifier = frame->Id;

    if ((frame->Flags & CAN_FLAG_EXTENDED) != 0U)
    {
        hdr->IdType = FDCAN_EXTENDED_ID;
    }
    else
    {
        if (frame->Id > 0x7FFU) { return -1; }
        hdr->IdType = FDCAN_STANDARD_ID;
    }

    hdr->TxFrameType = FDCAN_DATA_FRAME;

    switch (frame->Size)
    {
        case 0: hdr->DataLength = FDCAN_DLC_BYTES_0; break;
        case 1: hdr->DataLength = FDCAN_DLC_BYTES_1; break;
        case 2: hdr->DataLength = FDCAN_DLC_BYTES_2; break;
        case 3: hdr->DataLength = FDCAN_DLC_BYTES_3; break;
        case 4: hdr->DataLength = FDCAN_DLC_BYTES_4; break;
        case 5: hdr->DataLength = FDCAN_DLC_BYTES_5; break;
        case 6: hdr->DataLength = FDCAN_DLC_BYTES_6; break;
        case 7: hdr->DataLength = FDCAN_DLC_BYTES_7; break;
        case 8: hdr->DataLength = FDCAN_DLC_BYTES_8; break;
        default: return -1;
    }

    hdr->ErrorStateIndicator = FDCAN_ESI_PASSIVE;
    hdr->BitRateSwitch = FDCAN_BRS_OFF;
    hdr->FDFormat = FDCAN_CLASSIC_CAN;
    hdr->TxEventFifoControl = FDCAN_STORE_TX_EVENTS;
    hdr->MessageMarker = 0xDD;

    return 0;
}

static int CanTask_GetBitTiming(uint32_t bitrate_bps, can_bittiming_t *bt)
{
    if (bt == NULL) { return -1; }
    memset(bt, 0, sizeof(*bt));

    switch (bitrate_bps)
    {
        /* Медленные скорости (SLCAN S0..S3). Общий тайминг: TQ=100 (1+86+13),
         * точка выборки 87 %, делитель = 50 МГц / (100 * скорость).
         * Все делители целые, скорость точная (погрешность 0 %). */
        case 10000U:
            bt->prescaler = 50; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 20000U:
            bt->prescaler = 25; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 50000U:
            bt->prescaler = 10; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 100000U:
            bt->prescaler = 5; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 125000U:
            bt->prescaler = 4; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 250000U:
            bt->prescaler = 2; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 500000U:
            bt->prescaler = 1; bt->sjw = 13; bt->tseg1 = 86; bt->tseg2 = 13;
            return 0;
        case 800000U:
            /* НЕ ТОЧНО: при 50 МГц точное 800 кбит/с недостижимо (нужно 62.5 кванта).
             * Берём 63 кванта: 50000000 / 63 = 793650 бит/с (-0.79 % от номинала),
             * точка выборки 87.3 %. В пределах допуска CAN, но скорость не точная. */
            bt->prescaler = 1; bt->sjw = 8; bt->tseg1 = 54; bt->tseg2 = 8;
            return 0;
        case 1000000U:
            bt->prescaler = 1; bt->sjw = 1; bt->tseg1 = 48; bt->tseg2 = 1;
            return 0;
        default:
            return -1;
    }
}

int CanTask_Open(uint8_t channel_id, core_can_mode_t mode, uint32_t bitrate_bps)
{
    FDCAN_FilterTypeDef sFilterConfig;
    can_bittiming_t bt;
    FDCAN_HandleTypeDef *hfdcan = ChannelHandle(channel_id);

    if (hfdcan == NULL)
    {
        LOG_ERR("[CAN] id=%u ERROR: invalid channel_id\r\n", (unsigned)channel_id);
        return -1;
    }

    if (g_channels[channel_id].started)
    {
        if (HAL_FDCAN_Stop(hfdcan) != HAL_OK)
        {
            LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Stop failed before reopen\r\n",
                            (unsigned)channel_id);
            return -1;
        }
        g_channels[channel_id].started = 0;
        LOG_INFO("[CAN] ch%u controller stopped before reopen\r\n", (unsigned)channel_id);
    }

    if (CanTask_GetBitTiming(bitrate_bps, &bt) != 0)
    {
        LOG_ERR("[CAN] ch%u ERROR: unsupported bitrate %lu bit/s\r\n",
                        (unsigned)channel_id, (unsigned long)bitrate_bps);
        return -1;
    }

    hfdcan->Init.NominalPrescaler     = bt.prescaler;
    hfdcan->Init.NominalSyncJumpWidth = bt.sjw;
    hfdcan->Init.NominalTimeSeg1      = bt.tseg1;
    hfdcan->Init.NominalTimeSeg2      = bt.tseg2;

    if (bitrate_bps == 500000U)
    {
        hfdcan->Init.DataPrescaler = 25;
        hfdcan->Init.DataSyncJumpWidth = 1;
        hfdcan->Init.DataTimeSeg1 = 2;
        hfdcan->Init.DataTimeSeg2 = 1;
    }
    else
    {
        hfdcan->Init.DataPrescaler = 13;
        hfdcan->Init.DataSyncJumpWidth = 1;
        hfdcan->Init.DataTimeSeg1 = 2;
        hfdcan->Init.DataTimeSeg2 = 1;
    }

    switch (mode)
    {
        case CORE_CAN_MODE_NORMAL:         hfdcan->Init.Mode = FDCAN_MODE_NORMAL; break;
        case CORE_CAN_MODE_LISTEN_ONLY:     hfdcan->Init.Mode = FDCAN_MODE_BUS_MONITORING; break;
        case CORE_CAN_MODE_SELF_RECEPTION:  hfdcan->Init.Mode = FDCAN_MODE_EXTERNAL_LOOPBACK; break;

        default:
            LOG_ERR("[CAN] ch%u ERROR: invalid mode in CanTask_Open\r\n", (unsigned)channel_id);
            return -1;
    }

    if (HAL_FDCAN_Init(hfdcan) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Init failed\r\n", (unsigned)channel_id);
        return -1;
    }

    LOG_INFO("[CAN] ch%u NBTP=0x%08lX (prescaler=%lu sjw=%lu tseg1=%lu tseg2=%lu)\r\n",
                    (unsigned)channel_id,
                    (unsigned long)hfdcan->Instance->NBTP,
                    (unsigned long)bt.prescaler,
                    (unsigned long)bt.sjw,
                    (unsigned long)bt.tseg1,
                    (unsigned long)bt.tseg2);

    memset(&sFilterConfig, 0, sizeof(sFilterConfig));
    sFilterConfig.IdType = FDCAN_STANDARD_ID;
    sFilterConfig.FilterIndex = 0;
    sFilterConfig.FilterType = FDCAN_FILTER_MASK;
    sFilterConfig.FilterConfig = FDCAN_FILTER_TO_RXFIFO0;
    sFilterConfig.FilterID1 = 0x000;
    sFilterConfig.FilterID2 = 0x000;
    if (HAL_FDCAN_ConfigFilter(hfdcan, &sFilterConfig) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigFilter (std) failed\r\n", (unsigned)channel_id);
        return -1;
    }

    sFilterConfig.IdType = FDCAN_EXTENDED_ID;
    sFilterConfig.FilterID1 = 0x00000000;
    sFilterConfig.FilterID2 = 0x00000000;
    if (HAL_FDCAN_ConfigFilter(hfdcan, &sFilterConfig) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigFilter (ext) failed\r\n", (unsigned)channel_id);
        return -1;
    }

    if (HAL_FDCAN_ConfigGlobalFilter(hfdcan,
                                     FDCAN_ACCEPT_IN_RX_FIFO0,
                                     FDCAN_ACCEPT_IN_RX_FIFO0,
                                     FDCAN_REJECT_REMOTE,
                                     FDCAN_REJECT_REMOTE) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigGlobalFilter failed\r\n", (unsigned)channel_id);
        return -1;
    }

    if (HAL_FDCAN_ConfigInterruptLines(hfdcan,
                                       FDCAN_IT_RX_FIFO0_NEW_MESSAGE,
                                       FDCAN_INTERRUPT_LINE0) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ConfigInterruptLines failed\r\n", (unsigned)channel_id);
        return -1;
    }

    if (HAL_FDCAN_ActivateNotification(hfdcan, FDCAN_IT_RX_FIFO0_NEW_MESSAGE, 0) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: ActivateNotification failed\r\n", (unsigned)channel_id);
        return -1;
    }

    if (HAL_FDCAN_Start(hfdcan) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Start failed\r\n", (unsigned)channel_id);
        return -1;
    }

    g_channels[channel_id].started = 1;
    g_channels[channel_id].rx_irq_count = 0;
    g_channels[channel_id].rx_ok_count = 0;
    g_channels[channel_id].rx_queue_drop_count = 0;
    g_channels[channel_id].tx_fifo_full_count = 0;
    g_channels[channel_id].tx_fifo_stuck_drop_count = 0;
    g_channels[channel_id].add_message_fail_count = 0;
    g_channels[channel_id].tx_credit_granted_bytes = 0;
    g_channels[channel_id].tx_credit_granted_frames = 0;

    g_channels[channel_id].rx_fifo_residual_count = 0;
    g_channels[channel_id].rx_fifo_fill_max = 0;
    g_channels[channel_id].rx_fifo_lost_samples = 0;
    g_channels[channel_id].hw_samples = 0;
    g_channels[channel_id].rec_max = 0;
    g_channels[channel_id].tec_max = 0;
    g_channels[channel_id].bus_off_samples = 0;
    g_channels[channel_id].err_warn_samples = 0;
    g_channels[channel_id].err_passive_samples = 0;
    g_channels[channel_id].last_lec = 0;

    g_channels[channel_id].err_frames = 0;
    g_channels[channel_id].rec_now = 0;
    g_channels[channel_id].tec_now = 0;
    g_channels[channel_id].bus_off_ev = 0;
    g_channels[channel_id].warn_ev = 0;
    g_channels[channel_id].passive_ev = 0;
    g_channels[channel_id].pea_ev = 0;
    g_channels[channel_id].ped_ev = 0;
    g_channels[channel_id].fifo_lost_ev = 0;
    g_channels[channel_id].state_cached = 0;

    g_channels[channel_id].report_start_ms = osKernelGetTickCount();
    g_channels[channel_id].report_last_ms = g_channels[channel_id].report_start_ms;
    g_channels[channel_id].rep_irq = 0;
    g_channels[channel_id].rep_ok = 0;
    g_channels[channel_id].rep_drop = 0;

    /* Прерывания об ошибках шины (счётчики событий). Не влияют на приём. */
    {
        const uint32_t err_its = FDCAN_IT_BUS_OFF |
                                 FDCAN_IT_ERROR_WARNING |
                                 FDCAN_IT_ERROR_PASSIVE |
                                 FDCAN_IT_ARB_PROTOCOL_ERROR |
                                 FDCAN_IT_DATA_PROTOCOL_ERROR |
                                 FDCAN_IT_RX_FIFO0_MESSAGE_LOST;
        if (HAL_FDCAN_ConfigInterruptLines(hfdcan, err_its, FDCAN_INTERRUPT_LINE0) != HAL_OK)
        {
            LOG_ERR("[CAN] ch%u WARNING: ConfigInterruptLines (errors) failed\r\n", (unsigned)channel_id);
        }
        if (HAL_FDCAN_ActivateNotification(hfdcan, err_its, 0) != HAL_OK)
        {
            LOG_ERR("[CAN] ch%u WARNING: ActivateNotification (errors) failed\r\n", (unsigned)channel_id);
        }
    }

    LOG_INFO("[CAN] ch%u RX notification active\r\n", (unsigned)channel_id);
    LOG_INFO("[CAN] ch%u channel opened, mode=%lu bitrate=%lu bit/s\r\n",
                    (unsigned)channel_id,
                    (unsigned long)hfdcan->Init.Mode,
                    (unsigned long)bitrate_bps);

    return 0;
}

int CanTask_Close(uint8_t channel_id)
{
    FDCAN_HandleTypeDef *hfdcan = ChannelHandle(channel_id);

    if (hfdcan == NULL) { return -1; }

    if (!g_channels[channel_id].started)
    {
        LOG_INFO("[CAN] ch%u close requested, already stopped\r\n", (unsigned)channel_id);
        return 0;
    }

    if (HAL_FDCAN_Stop(hfdcan) != HAL_OK)
    {
        LOG_ERR("[CAN] ch%u ERROR: HAL_FDCAN_Stop failed on close\r\n", (unsigned)channel_id);
        return -1;
    }

    g_channels[channel_id].started = 0;
    LOG_INFO("[CAN] ch%u channel stopped\r\n", (unsigned)channel_id);

    LOG_INFO("[CAN] ch%u RX stats: irq=%lu ok=%lu queue_drop=%lu\r\n",
                    (unsigned)channel_id,
                    (unsigned long)g_channels[channel_id].rx_irq_count,
                    (unsigned long)g_channels[channel_id].rx_ok_count,
                    (unsigned long)g_channels[channel_id].rx_queue_drop_count);

    LOG_INFO("[CAN] ch%u TX stats: fifo_full_waits=%lu stuck_drop=%lu add_message_fail=%lu "
                    "credit_bytes=%lu credit_frames=%lu\r\n",
                    (unsigned)channel_id,
                    (unsigned long)g_channels[channel_id].tx_fifo_full_count,
                    (unsigned long)g_channels[channel_id].tx_fifo_stuck_drop_count,
                    (unsigned long)g_channels[channel_id].add_message_fail_count,
                    (unsigned long)g_channels[channel_id].tx_credit_granted_bytes,
                    (unsigned long)g_channels[channel_id].tx_credit_granted_frames);

    LOG_INFO("[CAN] ch%u HW stats: samples=%lu (1 sample=%u ms) fifo_fill_max=%lu/8 "
                    "fifo_residual=%lu fifo_lost_samples=%lu rec_max=%lu tec_max=%lu "
                    "bus_off_samples=%lu err_warn_samples=%lu err_passive_samples=%lu "
                    "last_lec=%lu\r\n",
                    (unsigned)channel_id,
                    (unsigned long)g_channels[channel_id].hw_samples,
                    (unsigned)HWSTAT_SAMPLE_PERIOD_MS,
                    (unsigned long)g_channels[channel_id].rx_fifo_fill_max,
                    (unsigned long)g_channels[channel_id].rx_fifo_residual_count,
                    (unsigned long)g_channels[channel_id].rx_fifo_lost_samples,
                    (unsigned long)g_channels[channel_id].rec_max,
                    (unsigned long)g_channels[channel_id].tec_max,
                    (unsigned long)g_channels[channel_id].bus_off_samples,
                    (unsigned long)g_channels[channel_id].err_warn_samples,
                    (unsigned long)g_channels[channel_id].err_passive_samples,
                    (unsigned long)g_channels[channel_id].last_lec);

    return 0;
}

/* Опрос аппаратных регистров FDCAN раз в HWSTAT_SAMPLE_PERIOD_MS.
 * Только читаем регистры (и сбрасываем флаг потери кадра). Поведение
 * приёма и передачи не меняет. */
static void CanTask_SampleHw(uint8_t channel_id, FDCAN_HandleTypeDef *hfdcan)
{
    static uint32_t last_sample_ms[NUM_CHANNELS];
    can_channel_ctx_t *ctx = &g_channels[channel_id];
    uint32_t now = osKernelGetTickCount();
    uint32_t psr;
    uint32_t rxf0s;
    uint32_t fill;
    uint32_t state;

    if ((now - last_sample_ms[channel_id]) < HWSTAT_SAMPLE_PERIOD_MS) { return; }
    last_sample_ms[channel_id] = now;

    /* ВНИМАНИЕ: ECR здесь НЕ читаем -- чтение ECR обнуляет счётчик CEL,
     * его читает CanTask_SampleErrCounter() в быстром цикле. */
    psr = hfdcan->Instance->PSR;
    rxf0s = hfdcan->Instance->RXF0S;

    ctx->hw_samples++;

    /* RXF0S: F0FL (бит 6..0) -- сколько кадров сейчас лежит в RX FIFO0. */
    fill = rxf0s & 0x7FU;
    if (fill > ctx->rx_fifo_fill_max) { ctx->rx_fifo_fill_max = fill; }

    /* RXF0S бит 25 = RF0L: кадр потерян, FIFO был полон. Сбрасывается
     * записью 1 в IR бит 3 (RF0L). */
    if ((rxf0s & (1UL << 25)) != 0U)
    {
        ctx->rx_fifo_lost_samples++;
        hfdcan->Instance->IR = (1UL << 3);
    }

    /* PSR: BO (бит 7) bus-off, EW (бит 6) error warning, EP (бит 5)
     * error passive, LEC (бит 2..0) last error code. */
    if ((psr & (1UL << 7)) != 0U) { ctx->bus_off_samples++; }
    if ((psr & (1UL << 6)) != 0U) { ctx->err_warn_samples++; }
    if ((psr & (1UL << 5)) != 0U) { ctx->err_passive_samples++; }
    ctx->last_lec = psr & 0x7U;

    if ((psr & (1UL << 7)) != 0U)      { state = 3U; }
    else if ((psr & (1UL << 5)) != 0U) { state = 2U; }
    else if ((psr & (1UL << 6)) != 0U) { state = 1U; }
    else                               { state = 0U; }
    ctx->state_cached = state;
}

/* Быстрый опрос ошибок CAN: вызывается на КАЖДОЙ итерации CanTask.
 * CEL (ECR, биты 15..8) считает ошибочные кадры и СБРАСЫВАЕТСЯ при чтении ECR.
 * Читаем часто, чтобы счётчик (8 бит) не переполнился между опросами. */
static void CanTask_SampleErrCounter(uint8_t channel_id, FDCAN_HandleTypeDef *hfdcan)
{
    can_channel_ctx_t *ctx = &g_channels[channel_id];
    uint32_t ecr = hfdcan->Instance->ECR;
    uint32_t cel = (ecr >> 8) & 0xFFU;
    uint32_t rec = ecr & 0x7FU;
    uint32_t tec = (ecr >> 16) & 0xFFU;

    ctx->err_frames += cel;
    ctx->rec_now = rec;
    ctx->tec_now = tec;
    if (rec > ctx->rec_max) { ctx->rec_max = rec; }
    if (tec > ctx->tec_max) { ctx->tec_max = tec; }
}

/* Отчёт в UART раз в CAN_REPORT_PERIOD_MS: сколько кадров пришло с шины
 * (irq = прерывание от FIFO0 = кадр записан аппаратурой), сколько ISR
 * вычитала и положила в очередь, сколько потеряно в очереди. Печатаются
 * ПРИРОСТ за последние 10 с и итог с момента открытия канала. */
static void CanTask_ReportPeriodic(uint8_t channel_id)
{
    can_channel_ctx_t *ctx = &g_channels[channel_id];
    uint32_t now;
    uint32_t irq;
    uint32_t ok;
    uint32_t drop;

    if (!ctx->started) { return; }

    now = osKernelGetTickCount();
    if ((now - ctx->report_last_ms) < CAN_REPORT_PERIOD_MS) { return; }
    ctx->report_last_ms += CAN_REPORT_PERIOD_MS;

    irq  = ctx->rx_irq_count;
    ok   = ctx->rx_ok_count;
    drop = ctx->rx_queue_drop_count;

    LOG_INFO("[CAN] ch%u 10s report t=%lu s: from_bus(irq) +%lu total=%lu | "
                    "isr_ok +%lu total=%lu | queue_drop +%lu total=%lu | fifo_fill_max=%lu/8\r\n",
                    (unsigned)channel_id,
                    (unsigned long)((now - ctx->report_start_ms) / 1000U),
                    (unsigned long)(irq - ctx->rep_irq), (unsigned long)irq,
                    (unsigned long)(ok - ctx->rep_ok), (unsigned long)ok,
                    (unsigned long)(drop - ctx->rep_drop), (unsigned long)drop,
                    (unsigned long)ctx->rx_fifo_fill_max);

    ctx->rep_irq = irq;
    ctx->rep_ok = ok;
    ctx->rep_drop = drop;
}

static void CanTask(void *argument)
{
    uint8_t channel_id = (uint8_t)(uintptr_t)argument;
    FDCAN_HandleTypeDef *hfdcan = ChannelHandle(channel_id);
    can_msg_t can_msg;
    FDCAN_TxHeaderTypeDef tx_hdr;
    uint8_t tx_data[8];

    uint32_t last_rx_queue_drop_count = 0;

    LOG_INFO("[CAN] ch%u CanTask started\r\n", (unsigned)channel_id);
    LOG_INFO("[CAN] ch%u core_to_can_queue=%p can_to_core_queue=%p\r\n",
                    (unsigned)channel_id,
                    (void*)core_to_can_queues[channel_id],
                    (void*)can_to_core_queues[channel_id]);

    for (;;)
    {
        /* 0. Опрос аппаратных счётчиков: быстрый (ошибки, каждую итерацию)
         *    и медленный (FIFO, состояние шины, раз в 100 мс). Только чтение. */
        CanTask_SampleErrCounter(channel_id, hfdcan);
        CanTask_SampleHw(channel_id, hfdcan);
        CanTask_ReportPeriodic(channel_id);

        /* 1. ПЕРВЫМ ДЕЛОМ проверяем, есть ли место в TX FIFO.
         *    Если нет -- НЕ забираем кадр из core_to_can_queue, спим 1 мс,
         *    повторяем. Это и есть back-pressure: core_to_can_queue
         *    заполняется, CoreTask видит CORE_CMD_RETRY, eth_to_core_queue
         *    заполняется, ClientHandler не может положить, кредит не
         *    начисляется, TCP-окно закрыто, ПК ждёт. */
        if (HAL_FDCAN_GetTxFifoFreeLevel(hfdcan) == 0U)
        {
            g_channels[channel_id].tx_fifo_full_count++;

            /* Проверка на bus-off / аварию: если FIFO полон слишком долго
             * (например, > 500 мс), шина скорее всего в bus-off или
             * физически нет партнёра. Сообщаем, но НЕ отбрасываем кадр --
             * пусть CoreTask держит pending_cmd, а верхний уровень
             * (idle timeout / пользователь) решит, что делать. */
            {
                static uint32_t fifo_full_since = 0;
                uint32_t now = osKernelGetTickCount();

                if ((fifo_full_since == 0U) ||
                    ((now - fifo_full_since) > 500U))
                {
                    if ((g_channels[channel_id].tx_fifo_full_count % 2000U) == 0U)
                    {
                        LOG_DBG("[CAN] ch%u WARNING: TX FIFO full for >500ms "
                                        "(count=%lu) TXFQS=0x%08lX PSR=0x%08lX\r\n",
                                        (unsigned)channel_id,
                                        (unsigned long)g_channels[channel_id].tx_fifo_full_count,
                                        (unsigned long)hfdcan->Instance->TXFQS,
                                        (unsigned long)hfdcan->Instance->PSR);
                    }
                    fifo_full_since = now;
                }
            }

            osDelay(1);
            continue;
        }

        /* 2. Место в FIFO есть. Забираем кадр из core_to_can_queue
         *    (не блокируясь: если пуста -- спим 1 мс). */
        if (osMessageQueueGet(core_to_can_queues[channel_id], &can_msg, NULL, 0) != osOK)
        {
            osDelay(1);
            continue;
        }

        /* 3. Строим заголовок. */
        memset(&tx_hdr, 0, sizeof(tx_hdr));
        memset(tx_data, 0, sizeof(tx_data));

        if (CanTask_BuildTxHeader(&can_msg.frame, &tx_hdr) != 0)
        {
            LOG_DBG("[CAN] ch%u ERROR: failed to build TX header\r\n", (unsigned)channel_id);
            /* Кадр потерян (некорректный). Кредит НЕ начисляем -- это
             * ошибка протокола, не back-pressure. Логируем. */
            EventLog_Add(EVLOG_CAN_TX_DROP, EVLOG_SRC_CHANNEL(channel_id), 1U);
            continue;
        }

        memcpy(tx_data, can_msg.frame.Data, can_msg.frame.Size);

        /* 4. Отправляем. HAL_FDCAN_AddMessageToTxFifoQ НЕ блокируется --
         *    возвращает HAL_OK или HAL_ERROR сразу. */
        if (HAL_FDCAN_AddMessageToTxFifoQ(hfdcan, &tx_hdr, tx_data) != HAL_OK)
        {
            g_channels[channel_id].add_message_fail_count++;
            EventLog_Add(EVLOG_CAN_TX_DROP, EVLOG_SRC_CHANNEL(channel_id), 1U);

            if ((g_channels[channel_id].add_message_fail_count == 1U) ||
                ((g_channels[channel_id].add_message_fail_count % 200U) == 0U))
            {
                uint32_t err = HAL_FDCAN_GetError(hfdcan);
                LOG_DBG("[CAN] ch%u ERROR: AddMessageToTxFifoQ failed (count=%lu) "
                                "err=0x%08lX TXFQS=0x%08lX PSR=0x%08lX\r\n",
                                (unsigned)channel_id,
                                (unsigned long)g_channels[channel_id].add_message_fail_count,
                                (unsigned long)err,
                                (unsigned long)hfdcan->Instance->TXFQS,
                                (unsigned long)hfdcan->Instance->PSR);
            }

            /* Кадр не ушёл. Кредит НЕ начисляем -- но и не блокируемся:
             * пробуем на следующей итерации (FIFO может освободиться
             * к тому времени). Но кадр УЖЕ вынут из очереди -- он потерян.
             * В норме сюда не попадаем (проверили FreeLevel). */
            continue;
        }

        /* 5. Кадр принят в TX FIFO. Начисляем кредит клиенту.
         *    Это и есть "CAN -- мастер": пока кадр не в FIFO, кредит
         *    не начислен, окно закрыто. */
        if (can_msg.slcan_cmd_len != 0U)
        {
            ClientHandler_AddRecvCredit(can_msg.client_id, (uint32_t)can_msg.slcan_cmd_len);
            g_channels[channel_id].tx_credit_granted_bytes += can_msg.slcan_cmd_len;
            g_channels[channel_id].tx_credit_granted_frames++;
        }
        else
        {
            /* slcan_cmd_len == 0 -- команда пришла не от клиента (например,
             * синтетическая). Кредит не нужен. */
        }

        /* 6. Проверка молчаливых потерь RX. */
        if (g_channels[channel_id].rx_queue_drop_count != last_rx_queue_drop_count)
        {
            last_rx_queue_drop_count = g_channels[channel_id].rx_queue_drop_count;
            LOG_DBG("[CAN] ch%u ERROR: can_to_core_queue FULL -- RX frame(s) silently "
                            "dropped in ISR, total=%lu\r\n",
                            (unsigned)channel_id,
                            (unsigned long)last_rx_queue_drop_count);
        }
    }
}

void CanTask_Start(uint8_t channel_id)
{
    if (channel_id >= NUM_CHANNELS)
    {
        LOG_ERR("[CAN] ERROR: CanTask_Start invalid channel_id=%u\r\n", (unsigned)channel_id);
        return;
    }

    g_channels[channel_id].hfdcan = (channel_id == 0U) ? &hfdcan1 : &hfdcan2;

    char name[16];
    snprintf(name, sizeof(name), "CanTask%u", (unsigned)channel_id);

    const osThreadAttr_t attr = {
        .name = name,
        .stack_size = 4096,
        .priority = (osPriority_t)osPriorityAboveNormal
    };

    g_channels[channel_id].task_handle =
        osThreadNew(CanTask, (void*)(uintptr_t)channel_id, &attr);

    if (!g_channels[channel_id].task_handle)
    {
        LOG_ERR("[CAN] ch%u ERROR: task create failed\r\n", (unsigned)channel_id);
    }
    else
    {
        LOG_INFO("[CAN] ch%u task created\r\n", (unsigned)channel_id);
    }
}

static int CanTask_FdcanRxToCanFrame(const FDCAN_RxHeaderTypeDef *rx_hdr,
                                     const uint8_t *rx_data,
                                     can_frame_t *out_frame)
{
    if ((rx_hdr == NULL) || (out_frame == NULL)) { return -1; }

    memset(out_frame, 0, sizeof(*out_frame));
    out_frame->Id = rx_hdr->Identifier;
    out_frame->Timestamp = 0U;

    if (rx_hdr->IdType == FDCAN_EXTENDED_ID) { out_frame->Flags |= CAN_FLAG_EXTENDED; }
    if (rx_hdr->RxFrameType == FDCAN_REMOTE_FRAME) { out_frame->Flags |= CAN_FLAG_RTR; }

    switch (rx_hdr->DataLength)
    {
        case FDCAN_DLC_BYTES_0: out_frame->Size = 0; break;
        case FDCAN_DLC_BYTES_1: out_frame->Size = 1; break;
        case FDCAN_DLC_BYTES_2: out_frame->Size = 2; break;
        case FDCAN_DLC_BYTES_3: out_frame->Size = 3; break;
        case FDCAN_DLC_BYTES_4: out_frame->Size = 4; break;
        case FDCAN_DLC_BYTES_5: out_frame->Size = 5; break;
        case FDCAN_DLC_BYTES_6: out_frame->Size = 6; break;
        case FDCAN_DLC_BYTES_7: out_frame->Size = 7; break;
        case FDCAN_DLC_BYTES_8: out_frame->Size = 8; break;
        default: return -1;
    }

    if (((out_frame->Flags & CAN_FLAG_RTR) == 0U) && (rx_data != NULL))
    {
        memcpy(out_frame->Data, rx_data, out_frame->Size);
    }

    return 0;
}

void HAL_FDCAN_RxFifo0Callback(FDCAN_HandleTypeDef *hfdcan, uint32_t RxFifo0ITs)
{
    FDCAN_RxHeaderTypeDef rx_hdr;
    uint8_t rx_data[8];
    can_msg_t can_msg;
    int8_t channel_id;

    if (hfdcan == NULL) { return; }
    if ((RxFifo0ITs & FDCAN_IT_RX_FIFO0_NEW_MESSAGE) == 0U) { return; }

    channel_id = ChannelIdFromHandle(hfdcan);
    if (channel_id < 0) { return; }

    g_channels[channel_id].rx_irq_count++;

    memset(&rx_hdr, 0, sizeof(rx_hdr));
    memset(rx_data, 0, sizeof(rx_data));
    memset(&can_msg, 0, sizeof(can_msg));

    if (HAL_FDCAN_GetRxMessage(hfdcan, FDCAN_RX_FIFO0, &rx_hdr, rx_data) != HAL_OK) { return; }

    /* Диагностика: сколько кадров ещё осталось в RX FIFO0 после нашего одного
     * чтения. Если > 0, ISR не успевает вычитывать (в очереди на вычитку
     * остаются кадры, а прерывание пришло один раз). */
    if ((hfdcan->Instance->RXF0S & 0x7FU) != 0U)
    {
        g_channels[channel_id].rx_fifo_residual_count++;
    }

    if (CanTask_FdcanRxToCanFrame(&rx_hdr, rx_data, &can_msg.frame) != 0) { return; }
    if (can_to_core_queues[channel_id] == NULL) { return; }

    g_channels[channel_id].rx_ok_count++;

    /* RX-кадры не нуждаются в client_id/slcan_cmd_len -- оставляем 0. */
    can_msg.client_id = 0;
    can_msg.slcan_cmd_len = 0;

    if (osMessageQueuePut(can_to_core_queues[channel_id], &can_msg, 0, 0) != osOK)
    {
        g_channels[channel_id].rx_queue_drop_count++;
        EventLog_Add(EVLOG_CAN_RX_DROP, EVLOG_SRC_CHANNEL(channel_id), 1U);
    }
}

/* Прерывания об ошибках шины и переполнении FIFO. Вызываются HAL из
 * HAL_FDCAN_IRQHandler. Только считаем события, ничего не меняем. */
void HAL_FDCAN_ErrorStatusCallback(FDCAN_HandleTypeDef *hfdcan, uint32_t ErrorStatusITs)
{
    int8_t channel_id;

    if (hfdcan == NULL) { return; }
    channel_id = ChannelIdFromHandle(hfdcan);
    if (channel_id < 0) { return; }

    can_channel_ctx_t *ctx = &g_channels[channel_id];

    if ((ErrorStatusITs & FDCAN_IT_BUS_OFF) != 0U)                    { ctx->bus_off_ev++; }
    if ((ErrorStatusITs & FDCAN_IT_ERROR_WARNING) != 0U)              { ctx->warn_ev++; }
    if ((ErrorStatusITs & FDCAN_IT_ERROR_PASSIVE) != 0U)              { ctx->passive_ev++; }
    if ((ErrorStatusITs & FDCAN_IT_ARB_PROTOCOL_ERROR) != 0U)         { ctx->pea_ev++; }
    if ((ErrorStatusITs & FDCAN_IT_DATA_PROTOCOL_ERROR) != 0U)        { ctx->ped_ev++; }
    if ((ErrorStatusITs & FDCAN_IT_RX_FIFO0_MESSAGE_LOST) != 0U)      { ctx->fifo_lost_ev++; }
}

/* Формирует строку со всеми счётчиками канала для сетевого ответа на "?".
 * Строка заканчивается на "\r\n". Возвращает число записанных байт
 * (0 при ошибке или если буфер мал). Вызывается из tcpip-потока: читает
 * volatile-счётчики, которые пишут ISR и CanTask. */
int CanTask_FormatStats(uint8_t channel_id, char *buf, size_t size)
{
    static const char *const state_name[4] = { "ACTIVE", "WARNING", "PASSIVE", "BUS_OFF" };
    can_channel_ctx_t *ctx;
    int n;

    if ((buf == NULL) || (size == 0U) || (channel_id >= NUM_CHANNELS)) { return 0; }
    ctx = &g_channels[channel_id];

    n = snprintf(buf, size,
                 "CH%u running=%u rx_irq=%lu rx_ok=%lu rx_queue_drop=%lu "
                 "fifo_lost_ev=%lu fifo_lost_samples=%lu fifo_residual=%lu fifo_fill_max=%lu "
                 "err_frames=%lu rec_now=%lu tec_now=%lu rec_max=%lu tec_max=%lu "
                 "state=%s bus_off_ev=%lu warn_ev=%lu passive_ev=%lu pea_ev=%lu ped_ev=%lu "
                 "last_lec=%lu tx_fifo_full=%lu add_fail=%lu\r\n",
                 (unsigned)channel_id,
                 (unsigned)ctx->started,
                 (unsigned long)ctx->rx_irq_count,
                 (unsigned long)ctx->rx_ok_count,
                 (unsigned long)ctx->rx_queue_drop_count,
                 (unsigned long)ctx->fifo_lost_ev,
                 (unsigned long)ctx->rx_fifo_lost_samples,
                 (unsigned long)ctx->rx_fifo_residual_count,
                 (unsigned long)ctx->rx_fifo_fill_max,
                 (unsigned long)ctx->err_frames,
                 (unsigned long)ctx->rec_now,
                 (unsigned long)ctx->tec_now,
                 (unsigned long)ctx->rec_max,
                 (unsigned long)ctx->tec_max,
                 state_name[ctx->state_cached & 0x3U],
                 (unsigned long)ctx->bus_off_ev,
                 (unsigned long)ctx->warn_ev,
                 (unsigned long)ctx->passive_ev,
                 (unsigned long)ctx->pea_ev,
                 (unsigned long)ctx->ped_ev,
                 (unsigned long)ctx->last_lec,
                 (unsigned long)ctx->tx_fifo_full_count,
                 (unsigned long)ctx->add_message_fail_count);

    if ((n < 0) || ((size_t)n >= size)) { return 0; }
    return n;
}
