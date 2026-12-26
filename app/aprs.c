/* Copyright 2024 UV-K5 Firmware Custom
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "ARMCM0.h"
#include "app/aprs.h"
#include "app/app.h"
#include "audio.h"
#include "functions.h"
#include "misc.h"
#include "radio.h"
#include "settings.h"
#include "bsp/dp32g030/syscon.h"
#include "driver/bk4819.h"
#include "driver/system.h"
#include "ui/ui.h"
#ifdef ENABLE_UART
    #include "driver/uart.h"
#endif

// Bell 202 AFSK TX timing/register sequence follows the approach used by the
// open-source UV-K5 APRS projects (nsnw/uv-k5-aprs, gvJaime/uv-k5-firmware-aprs,
// bcanata/uv-k5-firmware-ta1js, armel/uv-k5-firmware-custom).  RX FSK register
// setup and position parsers follow bcanata/uv-k5-firmware-ta1js (Apache-2.0)
// and APRS 1.01.

// AX.25 destination ("to-call") identifying this firmware as an experimental
// APRS station.  Path: WIDE1-1,WIDE2-1 (one fill-in + one wide digipeater).
#define APRS_TOCALL "APZUVK"

// ---------------------------------------------------------------------------
// CRC-16/X.25 (reflected polynomial 0x8408, init 0xFFFF, final XOR 0xFFFF)
// ---------------------------------------------------------------------------

static uint16_t APRS_CRC16(const uint8_t *data, uint16_t length)
{
    uint16_t crc = 0xFFFF;
    for (uint16_t i = 0; i < length; i++) {
        crc ^= data[i];
        for (uint8_t j = 0; j < 8; j++) {
            if (crc & 1)
                crc = (crc >> 1) ^ 0x8408;
            else
                crc >>= 1;
        }
    }
    return crc;
}

static uint16_t AX25_FCS(const uint8_t *data, uint16_t length)
{
    return (uint16_t)(~APRS_CRC16(data, length));
}

static void AX25_EncodeAddress(const char *callsign, uint8_t ssid, bool last, uint8_t out7[7])
{
    for (uint8_t i = 0; i < 6; i++) {
        char c = (callsign[i] != 0) ? callsign[i] : ' ';
        out7[i] = (uint8_t)((uint8_t)c << 1);
    }
    out7[6] = (uint8_t)(0x60u | ((ssid & 0x0Fu) << 1) | (last ? 0x01u : 0x00u));
}

// ---------------------------------------------------------------------------
// 1200 baud HDLC (bit stuffing + NRZI) and standard Bell 202 AFSK transmit
//
// The BK4819 tone-1 generator is switched between 1200 Hz (mark) and 2200 Hz
// (space) every bit, timed from SysTick->VAL at 48 MHz / 1200 = 40000 ticks per
// bit (corrected for the RCHF factory trim).  The whole on-air bitstream
// (flags, stuffed frame, NRZI line levels) is prepared in gHdlcBuf first.
// ---------------------------------------------------------------------------

#define HDLC_BUF_SIZE   240u
#define HDLC_LEAD_FLAGS 32u
#define HDLC_TAIL_FLAGS 3u

#define APRS_FREQ_MARK_WORD  12389u   // 1200 Hz mark
#define APRS_FREQ_SPACE_WORD 22714u   // 2200 Hz space
#define APRS_TONE_GAIN       66u      // REG_70 tone-1 tuning gain (deviation)
#define APRS_BAUD            1200u

typedef struct {
    uint16_t bits;
    uint8_t  ones;
    uint8_t  level;
} hdlc_writer_t;

static uint8_t gHdlcBuf[HDLC_BUF_SIZE];

static void HDLC_PutBit(hdlc_writer_t *w, bool bit)
{
    if (w->bits >= HDLC_BUF_SIZE * 8u)
        return;
    if (!bit)
        w->level ^= 1;      // NRZI: 0 = transition, 1 = no change
    if (w->level)
        gHdlcBuf[w->bits >> 3] |= (uint8_t)(0x80u >> (w->bits & 7u));
    w->bits++;
}

static void HDLC_PutByte(hdlc_writer_t *w, uint8_t b, bool stuff)
{
    for (uint8_t i = 0; i < 8; i++) {
        const bool bit = (b >> i) & 1u;  // AX.25 sends LSB first
        HDLC_PutBit(w, bit);
        if (stuff && bit) {
            if (++w->ones == 5) {
                HDLC_PutBit(w, false);   // stuffed 0 after five 1s
                w->ones = 0;
            }
        } else {
            w->ones = 0;
        }
    }
}

static uint32_t gAprsTxPrevVal;
static uint32_t gAprsTxElapsed;

static uint32_t APRS_CoreClockHz(void)
{
    const uint32_t delta = SYSCON_RC_FREQ_DELTA;
    const uint32_t positive = (delta & SYSCON_RC_FREQ_DELTA_RCHF_SIG_MASK) >> SYSCON_RC_FREQ_DELTA_RCHF_SIG_SHIFT;
    const uint32_t offset   = (delta & SYSCON_RC_FREQ_DELTA_RCHF_DELTA_MASK) >> SYSCON_RC_FREQ_DELTA_RCHF_DELTA_SHIFT;
    return positive ? (48000000u + offset) : (48000000u - offset);
}

static void APRS_WaitUntil(uint32_t target)
{
    const uint32_t reload = SysTick->LOAD + 1u;
    while (gAprsTxElapsed < target) {
        const uint32_t v = SysTick->VAL;
        gAprsTxElapsed += (v <= gAprsTxPrevVal)
                        ? (gAprsTxPrevVal - v)
                        : (gAprsTxPrevVal + reload - v);
        gAprsTxPrevVal = v;
    }
}

static bool APRS_TransmitBell202(const uint8_t *frame, uint16_t frame_len)
{
    memset(gHdlcBuf, 0, sizeof(gHdlcBuf));
    hdlc_writer_t w = { 0, 0, 1 };

    for (uint16_t i = 0; i < HDLC_LEAD_FLAGS; i++)
        HDLC_PutByte(&w, 0x7E, false);
    for (uint16_t i = 0; i < frame_len; i++)
        HDLC_PutByte(&w, frame[i], true);
    for (uint16_t i = 0; i < HDLC_TAIL_FLAGS; i++)
        HDLC_PutByte(&w, 0x7E, false);

    if (w.bits == 0 || (w.bits + 7u) / 8u > HDLC_BUF_SIZE)
        return false;

    RADIO_PrepareTX();
    if (gCurrentFunction != FUNCTION_TRANSMIT)
        return false;

    BK4819_SetCompander(0);

    // Key tone-1 as the AFSK source: no CTCSS/DCS under it, mic muted, 50 ms
    // carrier/tone settle (same as BK4819_TransmitTone / armel aprstx).
    const uint16_t saved_css = BK4819_ReadRegister(BK4819_REG_51);
    BK4819_EnterTxMute();
    BK4819_WriteRegister(BK4819_REG_51, 0);
    BK4819_WriteRegister(BK4819_REG_70,
        (uint16_t)(BK4819_REG_70_ENABLE_TONE1 |
                   ((APRS_TONE_GAIN & 0x7Fu) << BK4819_REG_70_SHIFT_TONE1_TUNING_GAIN)));
    BK4819_WriteRegister(BK4819_REG_71, APRS_FREQ_MARK_WORD);
    BK4819_SetAF(BK4819_AF_MUTE);
    BK4819_EnableTXLink();
    SYSTEM_DelayMs(50);
    BK4819_ExitTxMute();

    const uint32_t ticks_per_bit = APRS_CoreClockHz() / APRS_BAUD;
    const uint32_t total_bits    = w.bits;
    gAprsTxPrevVal = SysTick->VAL;
    gAprsTxElapsed = 0;

    for (uint32_t bit = 0; bit < total_bits; bit++) {
        APRS_WaitUntil(bit * ticks_per_bit);
        const uint8_t level = (uint8_t)((gHdlcBuf[bit >> 3] >> (7u - (bit & 7u))) & 1u);
        BK4819_WriteRegister(BK4819_REG_71,
            level ? APRS_FREQ_MARK_WORD : APRS_FREQ_SPACE_WORD);
    }
    APRS_WaitUntil(total_bits * ticks_per_bit);  // let the last bit play out

    BK4819_EnterTxMute();
    BK4819_WriteRegister(BK4819_REG_70, 0x0000);
    BK4819_WriteRegister(BK4819_REG_51, saved_css);  // restore CTCSS/DCS config

    // End the transmission cleanly without voice roger beep / CTCSS tail tone
    // riding underneath the APRS packet.
    const uint8_t saved_roger = gEeprom.ROGER;
    const bool    saved_tail  = gEeprom.TAIL_TONE_ELIMINATION;
    gEeprom.ROGER = ROGER_MODE_OFF;
    gEeprom.TAIL_TONE_ELIMINATION = false;
    APP_EndTransmission();
    gEeprom.ROGER = saved_roger;
    gEeprom.TAIL_TONE_ELIMINATION = saved_tail;

    FUNCTION_Select(FUNCTION_FOREGROUND);
    gUpdateStatus = true;
    gUpdateDisplay = true;
    return true;
}

// ---------------------------------------------------------------------------
// AX.25 UI frame / APRS position encoder
// ---------------------------------------------------------------------------

static uint16_t APRS_BuildHeader(uint8_t *frame)
{
    const char *src = gEeprom.APRS_CALLSIGN;
    if (src[0] <= ' ')
        src = "N0CALL";

    uint16_t idx = 0;
    AX25_EncodeAddress(APRS_TOCALL, 0, false, &frame[idx]); idx += 7;
    AX25_EncodeAddress(src, gEeprom.APRS_SSID & 0x0F, false, &frame[idx]); idx += 7;
    AX25_EncodeAddress("WIDE1", 1, false, &frame[idx]); idx += 7;
    AX25_EncodeAddress("WIDE2", 1, true,  &frame[idx]); idx += 7;
    frame[idx++] = 0x03;  // Control: UI frame
    frame[idx++] = 0xF0;  // PID: no layer 3
    return idx;
}

static bool APRS_TxFrame(uint8_t *frame, uint16_t idx)
{
    const uint16_t fcs = AX25_FCS(frame, idx);
    frame[idx++] = (uint8_t)(fcs & 0xFF);
    frame[idx++] = (uint8_t)((fcs >> 8) & 0xFF);
    return APRS_TransmitBell202(frame, idx);
}

static uint16_t APRS_PosDigits(char *out, uint32_t v, bool deg3)
{
    // micro-degrees -> "DDMM.mm" or "DDDMM.mm"
    const uint32_t deg    = v / 1000000u;
    const uint32_t min100 = ((v % 1000000u) * 6u) / 1000u;
    uint16_t n = 0;
    if (deg3)
        out[n++] = (char)('0' + (deg / 100u) % 10u);
    out[n++] = (char)('0' + (deg / 10u) % 10u);
    out[n++] = (char)('0' + deg % 10u);
    out[n++] = (char)('0' + (min100 / 1000u) % 10u);
    out[n++] = (char)('0' + (min100 / 100u) % 10u);
    out[n++] = '.';
    out[n++] = (char)('0' + (min100 / 10u) % 10u);
    out[n++] = (char)('0' + min100 % 10u);
    return n;
}

static bool APRS_TransmitBeaconCoords(int32_t lat_udeg, int32_t lon_udeg)
{
    // "!DDMM.mmN/DDDMM.mmE>comment"
    uint8_t frame[7 * 4 + 2 + 1 + 8 + 1 + 9 + 1 + APRS_COMMENT_MAX_LEN + 2];
    uint16_t idx = APRS_BuildHeader(frame);

    frame[idx++] = '!';
    int32_t v = lat_udeg;
    char hemi = 'N';
    if (v < 0) { v = -v; hemi = 'S'; }
    idx += APRS_PosDigits((char *)&frame[idx], (uint32_t)v, false);
    frame[idx++] = (uint8_t)hemi;
    frame[idx++] = '/';  // primary symbol table
    v = lon_udeg;
    hemi = 'E';
    if (v < 0) { v = -v; hemi = 'W'; }
    idx += APRS_PosDigits((char *)&frame[idx], (uint32_t)v, true);
    frame[idx++] = (uint8_t)hemi;
    frame[idx++] = '>';  // car symbol (also a conventional APRS station icon)

    for (uint8_t i = 0; i < APRS_COMMENT_MAX_LEN && gEeprom.APRS_COMMENT[i] != 0; i++) {
        char c = gEeprom.APRS_COMMENT[i];
        if ((uint8_t)c < 32 || (uint8_t)c > 126)
            c = ' ';
        frame[idx++] = (uint8_t)c;
    }

    return APRS_TxFrame(frame, idx);
}

// ---------------------------------------------------------------------------
// Transmit state / auto beacon / TX cooldown
// ---------------------------------------------------------------------------

typedef enum {
    APRS_STATE_IDLE = 0,
    APRS_STATE_TRANSMITTING,
    APRS_STATE_WAITING
} aprs_state_t;

static aprs_state_t gAPRSState = APRS_STATE_IDLE;
static uint16_t gBeaconCountdown_500ms;
static uint8_t  gTxCooldownCalls;

bool APRS_Configured(void)
{
    const char *c = gEeprom.APRS_CALLSIGN;
    uint8_t len = 0;
    while (len < APRS_CALLSIGN_MAX_LEN && c[len] != 0 && c[len] != ' ') {
        const char ch = c[len];
        if (!((ch >= '0' && ch <= '9') || (ch >= 'A' && ch <= 'Z')))
            return false;
        len++;
    }
    if (len == 0)
        return false;
    if (len == 6 && memcmp(c, "N0CALL", 6) == 0)
        return false;
    return true;
}

void APRS_ResetBeaconTimer(void)
{
    gBeaconCountdown_500ms = (gEeprom.APRS_INTERVAL > 0) ? 30u : 0u;
}

void APRS_Init(void)
{
    gAPRSState = APRS_STATE_IDLE;
    gTxCooldownCalls = 0;
    gAPRS_RxDisplay[0] = 0;
    gAPRS_RxDisplayTimer = 0;
    APRS_ResetBeaconTimer();
}

void APRS_TransmitNow(void)
{
    if (gAPRSState == APRS_STATE_TRANSMITTING || !APRS_Configured())
        return;
    if (gCurrentFunction == FUNCTION_TRANSMIT)
        return;

    gAPRSState = APRS_STATE_TRANSMITTING;
    APRS_StopListening();

    if (APRS_TransmitBeaconCoords(gEeprom.APRS_LATITUDE, gEeprom.APRS_LONGITUDE)) {
        gAPRSState = APRS_STATE_WAITING;
        gTxCooldownCalls = 0;
    } else {
        gAPRSState = APRS_STATE_IDLE;
    }
}

// ---------------------------------------------------------------------------
// APRS RX (BK4819 FSK engine, standard Bell 202 traffic)
// ---------------------------------------------------------------------------

#define APRS_RX_CAPTURE_BYTES 240u
#define APRS_RX_FRAME_MAX     150u

char    gAPRS_RxDisplay[APRS_RX_DISPLAY_LEN];
uint8_t gAPRS_RxDisplayTimer;

// Mailbox: last decoded packets for later viewing (newest at index 0)
#define APRS_RX_STORE_N 8
static char    gRxStore[APRS_RX_STORE_N][APRS_RX_DISPLAY_LEN];
static int32_t gRxStoreLat[APRS_RX_STORE_N];
static int32_t gRxStoreLon[APRS_RX_STORE_N];
static uint8_t gRxStorePosMask;  // bit i set = slot i has a position fix
static uint8_t gRxStoreCount;
static uint8_t gRxStoreUnread;
static uint8_t gRxViewIdx;

static bool     gRxArmed;
static bool     gRxCapturing;
static uint8_t  gRxStuckTicks;
static uint16_t gRxCount;
static uint8_t  gRxFrame[APRS_RX_FRAME_MAX];

#define APRS_RX_IRQ_MASK (BK4819_REG_02_FSK_RX_FINISHED | \
                          BK4819_REG_02_FSK_FIFO_ALMOST_FULL | \
                          BK4819_REG_02_FSK_RX_SYNC)

static void APRS_RxArm(void)
{
    BK4819_WriteRegister(BK4819_REG_70, (1u << 15) | (1u << 7) | (96u << 0));
    BK4819_WriteRegister(BK4819_REG_71, 22714);   // 2200 Hz
    BK4819_WriteRegister(BK4819_REG_72, 12389);   // 1200 Hz bit clock

    BK4819_WriteRegister(BK4819_REG_58,
        (1u << 13) |   // TX mode (unused while receiving)
        (7u << 10) |   // FSK RX mode: FFSK 1200/1800. Mode 4 (1200/2400) was
                       // tested on-air (HackRF controlled source) and produced
                       // no recognisable frames; mode 7 remains best known.
        (3u <<  8) |   // FSK RX gain
        (3u <<  6) |   // FSK enable
        (1u <<  1) |   // FSK RX bandwidth: as tested in nsnw's mode-4 RX
        (1u <<  0));

    BK4819_WriteRegister(BK4819_REG_5A, 0xFEFE);  // NRZI'd 0x7E flag-run pattern
    BK4819_WriteRegister(BK4819_REG_5C, 0xAA30);  // engine CRC off
    BK4819_WriteRegister(BK4819_REG_5D, (uint16_t)((APRS_RX_CAPTURE_BYTES - 1u) << 8));
    BK4819_WriteRegister(BK4819_REG_5E, (64u << 3) | (4u << 0));

    const uint16_t mask = BK4819_ReadRegister(BK4819_REG_3F);
    BK4819_WriteRegister(BK4819_REG_3F, (uint16_t)(mask | APRS_RX_IRQ_MASK));

    BK4819_WriteRegister(BK4819_REG_59, 0x4000);  // clear RX FIFO, 2-byte sync
    BK4819_WriteRegister(BK4819_REG_59, 0x1000);  // FSK RX enable

    gRxCount      = 0;
    gRxCapturing  = false;
    gRxStuckTicks = 0;
    gRxArmed      = true;
}

static void APRS_RxDrainFifo(uint8_t words)
{
    while (words-- > 0) {
        const uint16_t w = BK4819_ReadRegister(BK4819_REG_5F);
        if (gRxCount < HDLC_BUF_SIZE)
            gHdlcBuf[gRxCount++] = (uint8_t)w;
        if (gRxCount < HDLC_BUF_SIZE)
            gHdlcBuf[gRxCount++] = (uint8_t)(w >> 8);
    }
}

void APRS_StopListening(void)
{
    if (!gRxArmed)
        return;
    BK4819_WriteRegister(BK4819_REG_59, 0x0000);
    BK4819_WriteRegister(BK4819_REG_58, 0x0000);
    BK4819_WriteRegister(BK4819_REG_70, 0x0000);
    const uint16_t mask = BK4819_ReadRegister(BK4819_REG_3F);
    BK4819_WriteRegister(BK4819_REG_3F, (uint16_t)(mask & ~APRS_RX_IRQ_MASK));
    gRxArmed     = false;
    gRxCapturing = false;
}

// ---------------------------------------------------------------------------
// APRS position parsers (uncompressed / Mic-E / base-91 compressed)
// Coordinates are stored as micro-degrees.
// ---------------------------------------------------------------------------

static uint8_t APRS_Min100ToMicro(uint32_t deg, uint32_t min100, int32_t *out)
{
    if (deg > 180u || min100 >= 6000u)
        return 0;
    *out = (int32_t)(deg * 1000000u + (min100 * 500u) / 3u);
    return 1;
}

static uint8_t APRS_ParseUncompressed(const uint8_t *p, uint16_t len,
                                      int32_t *lat, int32_t *lon)
{
    // "ddmm.hhN/dddmm.hhE"
    if (len < 19)
        return 0;
    const uint8_t *q = p;
    #define DIGIT(c) (((c) == ' ') ? 0u : (uint32_t)((c) - '0'))
    #define ISDIG(c) (((c) >= '0' && (c) <= '9') || (c) == ' ')
    if (!ISDIG(q[0]) || !ISDIG(q[1]) || !ISDIG(q[2]) || !ISDIG(q[3]) ||
        q[4] != '.' || !ISDIG(q[5]) || !ISDIG(q[6]))
        return 0;
    uint32_t latd = DIGIT(q[0]) * 10u + DIGIT(q[1]);
    uint32_t latm = DIGIT(q[2]) * 1000u + DIGIT(q[3]) * 100u + DIGIT(q[5]) * 10u + DIGIT(q[6]);
    if (!APRS_Min100ToMicro(latd, latm, lat))
        return 0;
    if (q[7] == 'S')
        *lat = -*lat;
    else if (q[7] != 'N')
        return 0;

    q += 9;  // skip hemisphere + symbol table char
    if (!ISDIG(q[0]) || !ISDIG(q[1]) || !ISDIG(q[2]) || !ISDIG(q[3]) ||
        !ISDIG(q[4]) || q[5] != '.' || !ISDIG(q[6]) || !ISDIG(q[7]))
        return 0;
    uint32_t lond = DIGIT(q[0]) * 100u + DIGIT(q[1]) * 10u + DIGIT(q[2]);
    uint32_t lonm = DIGIT(q[3]) * 1000u + DIGIT(q[4]) * 100u + DIGIT(q[6]) * 10u + DIGIT(q[7]);
    if (!APRS_Min100ToMicro(lond, lonm, lon))
        return 0;
    if (q[8] == 'W')
        *lon = -*lon;
    else if (q[8] != 'E')
        return 0;
    #undef DIGIT
    #undef ISDIG
    return 1;
}

static uint8_t APRS_ParseMicE(const uint8_t *frame, const uint8_t *info,
                              uint16_t ilen, int32_t *lat, int32_t *lon)
{
    const uint8_t t = info[0];
    if (t != 0x60 && t != 0x27 && t != 0x1C && t != 0x1D)
        return 0;
    if (ilen < 9)
        return 0;

    uint8_t dig[6], bit[6];
    for (uint8_t i = 0; i < 6; i++) {
        const char c = (char)(frame[i] >> 1);
        if (c >= '0' && c <= '9')      { dig[i] = (uint8_t)(c - '0'); bit[i] = 0; }
        else if (c >= 'A' && c <= 'J') { dig[i] = (uint8_t)(c - 'A'); bit[i] = 1; }
        else if (c >= 'P' && c <= 'Y') { dig[i] = (uint8_t)(c - 'P'); bit[i] = 1; }
        else if (c == 'L')             { dig[i] = 0; bit[i] = 0; }
        else if (c == 'K' || c == 'Z') { dig[i] = 0; bit[i] = 1; }
        else return 0;
    }
    const uint32_t latd = (uint32_t)dig[0] * 10u + dig[1];
    const uint32_t latm = (uint32_t)dig[2] * 1000u + (uint32_t)dig[3] * 100u
                        + (uint32_t)dig[4] * 10u + dig[5];
    if (latd > 90u || !APRS_Min100ToMicro(latd, latm, lat))
        return 0;
    if (!bit[3])
        *lat = -*lat;

    int32_t d = (int32_t)info[1] - 28;
    int32_t m = (int32_t)info[2] - 28;
    int32_t h = (int32_t)info[3] - 28;
    if (d < 0 || m < 0 || h < 0 || h > 99)
        return 0;
    if (bit[4])
        d += 100;
    if (d >= 180 && d <= 189) d -= 80;
    else if (d >= 190 && d <= 199) d -= 190;
    if (m >= 60)
        m -= 60;
    if (d > 179 || m > 59)
        return 0;
    if (!APRS_Min100ToMicro((uint32_t)d, (uint32_t)(m * 100 + h), lon))
        return 0;
    if (bit[5])
        *lon = -*lon;
    return 1;
}

static uint8_t APRS_ParseCompressed(const uint8_t *p, uint16_t len,
                                    int32_t *lat, int32_t *lon)
{
    // symbol-table char + 4 base-91 lat chars + 4 base-91 lon chars
    if (len < 10)
        return 0;
    for (uint8_t i = 1; i <= 8; i++)
        if (p[i] < '!' || p[i] > '{')
            return 0;
    uint32_t y = 0, x = 0;
    for (uint8_t i = 1; i <= 4; i++)
        y = y * 91u + (uint32_t)(p[i] - 33);
    for (uint8_t i = 5; i <= 8; i++)
        x = x * 91u + (uint32_t)(p[i] - 33);

    {
        const uint32_t dd = y / 380926u, rr = y % 380926u;
        if (dd > 180u)
            return 0;
        *lat = 90000000 - (int32_t)(dd * 1000000u + (rr * 21u) / 8u);
    }
    {
        const uint32_t dd = x / 190463u, rr = x % 190463u;
        if (dd > 360u)
            return 0;
        *lon = -180000000 + (int32_t)(dd * 1000000u + (rr * 21u) / 4u);
    }
    return 1;
}

static char *APRS_FmtCoord(char *p, int32_t micro, char pos, char neg)
{
    char hemi = pos;
    uint32_t v = (uint32_t)micro;
    if (micro < 0) {
        v = (uint32_t)(-micro);
        hemi = neg;
    }
    const uint32_t deg  = v / 1000000u;
    const uint32_t frac = (v % 1000000u) / 10000u;
    if (deg >= 100u)
        *p++ = (char)('0' + (deg / 100u) % 10u);
    *p++ = (char)('0' + (deg / 10u) % 10u);
    *p++ = (char)('0' + deg % 10u);
    *p++ = '.';
    *p++ = (char)('0' + (frac / 10u) % 10u);
    *p++ = (char)('0' + frac % 10u);
    *p++ = hemi;
    return p;
}

// Copy coordinates as "40.71N -74.00W" (or "40.71N 74.00W" depending on sign)
static void APRS_FormatCoords(char *out, int32_t lat, int32_t lon)
{
    char *p = APRS_FmtCoord(out, lat, 'N', 'S');
    *p++ = ' ';
    p = APRS_FmtCoord(p, lon, 'E', 'W');
    *p = 0;
}

void APRS_FormatLatLon(char *out)
{
    char *p = APRS_FmtCoord(out, gEeprom.APRS_LATITUDE, 'N', 'S');
    *p++ = '\n';
    p = APRS_FmtCoord(p, gEeprom.APRS_LONGITUDE, 'E', 'W');
    *p = 0;
}

static void APRS_EmitMonitor(void)
{
#ifdef ENABLE_UART
    UART_Send("APRS:", 5);
    UART_Send(gAPRS_RxDisplay, (uint32_t)strlen(gAPRS_RxDisplay));
    UART_Send("\r\n", 2);
#endif
}

static void APRS_ShowFrame(const uint8_t *frame, uint16_t len)
{
    // Find the last address field (bit0 of the SSID byte set)
    uint16_t a = 6;
    while (a + 7u < len && (frame[a] & 1u) == 0)
        a += 7u;
    const uint16_t info = (uint16_t)(a + 3u);  // last SSID + control + PID
    if (a < 13u || info >= len - 2u)
        return;

    const uint8_t *ip   = &frame[info];
    const uint16_t ilen = (uint16_t)(len - 2u - info);

    // Extract source callsign + SSID
    char src[10];
    uint8_t o = 0;
    for (uint8_t i = 7; i < 13; i++) {
        const char c = (char)(frame[i] >> 1);
        if (c > ' ' && c <= 'Z')
            src[o++] = c;
    }
    const uint8_t ssid = (frame[13] >> 1) & 0x0Fu;
    if (ssid > 0) {
        src[o++] = '-';
        if (ssid >= 10)
            src[o++] = '1';
        src[o++] = (char)('0' + (ssid % 10));
    }
    src[o] = 0;

    int32_t lat = 0, lon = 0;
    uint8_t have = 0;

    if (ilen >= 2) {
        const uint8_t t = ip[0];
        if (t == '!' || t == '=' || t == '@' || t == '/') {
            const uint8_t *p2 = ip + 1;
            uint16_t l2 = (uint16_t)(ilen - 1u);
            if ((t == '@' || t == '/') && l2 > 7) {
                p2 += 7;  // skip timestamp
                l2 -= 7;
            }
            if (l2 >= 1 && ((p2[0] >= '0' && p2[0] <= '9') || p2[0] == ' '))
                have = APRS_ParseUncompressed(p2, l2, &lat, &lon);
            else
                have = APRS_ParseCompressed(p2, l2, &lat, &lon);
        } else {
            have = APRS_ParseMicE(frame, ip, ilen, &lat, &lon);
        }
    }

    if (have) {
        char coords[24];
        APRS_FormatCoords(coords, lat, lon);
        // "SRC-SSID 40.71N 74.00W"
        uint8_t n = 0;
        for (uint8_t i = 0; src[i] != 0 && n < APRS_RX_DISPLAY_LEN - 1; i++)
            gAPRS_RxDisplay[n++] = src[i];
        if (n < APRS_RX_DISPLAY_LEN - 1)
            gAPRS_RxDisplay[n++] = ' ';
        for (uint8_t i = 0; coords[i] != 0 && n < APRS_RX_DISPLAY_LEN - 1; i++)
            gAPRS_RxDisplay[n++] = coords[i];
        gAPRS_RxDisplay[n] = 0;
    } else {
        uint8_t n = 0;
        for (uint8_t i = 0; src[i] != 0 && n < APRS_RX_DISPLAY_LEN - 1; i++)
            gAPRS_RxDisplay[n++] = src[i];
        if (n < APRS_RX_DISPLAY_LEN - 1)
            gAPRS_RxDisplay[n++] = ':';
        for (uint16_t i = info; i < len - 2u && n < APRS_RX_DISPLAY_LEN - 1; i++) {
            const char c = (char)frame[i];
            gAPRS_RxDisplay[n++] = (c >= 32 && c < 127) ? c : '.';
        }
        gAPRS_RxDisplay[n] = 0;
    }

    // Store into mailbox ring (newest at index 0) and flag unread mail
    for (uint8_t i = APRS_RX_STORE_N - 1; i > 0; i--) {
        memcpy(gRxStore[i], gRxStore[i - 1], APRS_RX_DISPLAY_LEN);
        gRxStoreLat[i] = gRxStoreLat[i - 1];
        gRxStoreLon[i] = gRxStoreLon[i - 1];
    }
    memcpy(gRxStore[0], gAPRS_RxDisplay, APRS_RX_DISPLAY_LEN);
    gRxStoreLat[0] = lat;
    gRxStoreLon[0] = lon;
    gRxStorePosMask = (uint8_t)((gRxStorePosMask << 1) | (have ? 1u : 0u));
    if (gRxStoreCount < APRS_RX_STORE_N)
        gRxStoreCount++;
    if (gRxStoreUnread < APRS_RX_STORE_N)
        gRxStoreUnread++;
    gUpdateStatus = true;

    gAPRS_RxDisplayTimer = 60;  // 30 seconds in 500 ms slices
    gUpdateDisplay = true;
    APRS_EmitMonitor();
    AUDIO_PlayBeep(BEEP_1KHZ_60MS_OPTIONAL);
}

static bool APRS_DecodeCapture(void)
{
    uint8_t  prev = 0, ones = 0;
    uint16_t nbits = 0xFFFF;  // not synced until the first flag

    memset(gRxFrame, 0, sizeof(gRxFrame));

    for (uint32_t i = 0; i < (uint32_t)gRxCount * 8u; i++) {
        const uint8_t level = (uint8_t)((gHdlcBuf[i >> 3] >> (7u - (i & 7u))) & 1u);
        const uint8_t bit   = (level == prev) ? 1u : 0u;  // NRZI: no change = 1
        prev = level;

        if (bit) {
            if (ones < 7)
                ones++;
            if (ones >= 7) {
                nbits = 0xFFFF;
                continue;
            }
            if (nbits != 0xFFFF) {
                if (nbits < sizeof(gRxFrame) * 8u)
                    gRxFrame[nbits >> 3] |= (uint8_t)(1u << (nbits & 7u));
                nbits++;
            }
            continue;
        }

        if (ones == 5) {  // stuffed zero
            ones = 0;
            continue;
        }
        if (ones == 6) {  // closing flag 01111110 completed
            if (nbits != 0xFFFF && nbits >= 7u) {
                const uint16_t fb = (uint16_t)(nbits - 7u);
                if ((fb & 7u) == 0 && fb >= 18u * 8u && (fb >> 3) <= sizeof(gRxFrame)) {
                    const uint16_t len = fb >> 3;
                    const uint16_t fcs = AX25_FCS(gRxFrame, (uint16_t)(len - 2u));
                    if (fcs == (uint16_t)(gRxFrame[len - 2] | ((uint16_t)gRxFrame[len - 1] << 8))) {
                        APRS_ShowFrame(gRxFrame, len);
                        return true;
                    }
                }
            }
            memset(gRxFrame, 0, sizeof(gRxFrame));
            nbits = 0;
            ones  = 0;
            continue;
        }
        if (nbits != 0xFFFF) {
            if (nbits < sizeof(gRxFrame) * 8u)
                nbits++;
            else
                nbits = 0xFFFF;
        }
        ones = 0;
    }
    return false;
}

void APRS_HandleRxInterrupts(uint16_t interrupt_bits)
{
    if (!gRxArmed)
        return;

    if (interrupt_bits & BK4819_REG_02_FSK_RX_SYNC) {
        gRxCapturing  = true;
        gRxStuckTicks = 0;
        gRxCount      = 0;
    }

    if (interrupt_bits & BK4819_REG_02_FSK_FIFO_ALMOST_FULL) {
        gRxStuckTicks = 0;
        APRS_RxDrainFifo(4);
    }

    if (interrupt_bits & BK4819_REG_02_FSK_RX_FINISHED) {
        APRS_RxDrainFifo(8);
        APRS_DecodeCapture();
        APRS_RxArm();
    }
}

// ---------------------------------------------------------------------------
// Periodic task (called from the 500 ms scheduler slice)
// ---------------------------------------------------------------------------

static void APRS_ExpireDisplay(void)
{
    if (gAPRS_RxDisplayTimer > 0 && --gAPRS_RxDisplayTimer == 0) {
        gAPRS_RxDisplay[0] = 0;
        gUpdateDisplay = true;
    }
}

void APRS_TxCooldown(void)
{
    APRS_ExpireDisplay();
    if (gAPRSState == APRS_STATE_WAITING) {
        if (++gTxCooldownCalls >= 2u) {  // 2 x 500 ms = 1 second
            gAPRSState = APRS_STATE_IDLE;
            gTxCooldownCalls = 0;
        }
    }
}

void APRS_Task(void)
{
    if (gAPRSState == APRS_STATE_IDLE && gCurrentFunction != FUNCTION_TRANSMIT) {
        if (gBeaconCountdown_500ms > 0 && --gBeaconCountdown_500ms == 0) {
            gBeaconCountdown_500ms = (uint16_t)gEeprom.APRS_INTERVAL * 120u;
            APRS_TransmitNow();
            return;
        }
        // Keep the receiver armed while idle. The engine's byte counter stalls
        // when the carrier drops (bit clock lock is lost), so RX_FINISHED often
        // never fires for real packets: once a capture has been idle for ~1.5 s,
        // decode whatever was collected and re-arm. Do not re-arm on a register
        // readback here: squelch close calls RADIO_SetupRegisters(), which
        // zeroes REG_70, and re-arming would clear the FIFO and discard the
        // capture before this fallback can decode it.
        if (!gRxArmed) {
            APRS_RxArm();
        } else if (!gRxCapturing &&
                   BK4819_ReadRegister(BK4819_REG_70) != (uint16_t)((1u << 15) | (1u << 7) | (96u << 0))) {
            // Idle re-assert of the FSK tone references, without clearing the
            // FIFO: beeps / RADIO_SetupRegisters (BK4819_SetupSquelch) zero
            // REG_70 while idle, which would otherwise degrade the next
            // packet's preamble from its very first bits. Never do this
            // mid-capture - re-arming there discards the packet (see above).
            BK4819_WriteRegister(BK4819_REG_70, (1u << 15) | (1u << 7) | (96u << 0));
            BK4819_WriteRegister(BK4819_REG_71, 22714);   // 2200 Hz
            BK4819_WriteRegister(BK4819_REG_72, 12389);   // 1200 Hz bit clock
        } else if (gRxCapturing && ++gRxStuckTicks > 2) {
            APRS_RxDrainFifo(8);  // pull the frame tail out of the FIFO
            APRS_DecodeCapture();
            APRS_RxArm();
        }
    }

    if (gRxArmed) {
        const uint16_t mask = BK4819_ReadRegister(BK4819_REG_3F);
        if ((mask & APRS_RX_IRQ_MASK) != APRS_RX_IRQ_MASK)
            BK4819_WriteRegister(BK4819_REG_3F, (uint16_t)(mask | APRS_RX_IRQ_MASK));
    }

    APRS_TxCooldown();
}

// ---------------------------------------------------------------------------
// RX packet mailbox viewer
// ---------------------------------------------------------------------------

uint8_t APRS_RxStoredCount(void)
{
    return gRxStoreCount;
}

uint8_t APRS_RxUnreadCount(void)
{
    return gRxStoreUnread;
}

const char *APRS_RxStoredText(uint8_t idx)
{
    return (idx < gRxStoreCount) ? gRxStore[idx] : NULL;
}

bool APRS_RxStoredPos(uint8_t idx, int32_t *lat, int32_t *lon)
{
    if (idx >= gRxStoreCount || (gRxStorePosMask & (1u << idx)) == 0)
        return false;
    *lat = gRxStoreLat[idx];
    *lon = gRxStoreLon[idx];
    return true;
}

uint8_t APRS_RxViewIndex(void)
{
    return gRxViewIdx;
}

void APRS_RxViewMove(int8_t dir)
{
    if (gRxStoreCount == 0)
        return;
    if (dir > 0 && gRxViewIdx + 1 < gRxStoreCount)
        gRxViewIdx++;
    else if (dir < 0 && gRxViewIdx > 0)
        gRxViewIdx--;
}

void APRS_OpenRxViewer(void)
{
    gRxViewIdx      = 0;
    gRxStoreUnread  = 0;  // opening the mailbox marks packets read (mail icon clears)
    gRequestDisplayScreen = DISPLAY_APRS_RX;
    gUpdateStatus   = true;
    gUpdateDisplay  = true;
}
