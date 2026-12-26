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

#ifndef APP_APRS_H
#define APP_APRS_H

#include <stdbool.h>
#include <stdint.h>

// Native APRS (AX.25 UI / 1200 baud packet) support.
//
// TX uses standard Bell 202 AFSK: the BK4819 tone-1 generator is switched
// between 1200 Hz mark and 2200 Hz space at 1200 baud, timed from SysTick.
// RX decodes standard Bell 202 APRS traffic via the BK4819 FSK receiver.

#define APRS_RX_DISPLAY_LEN 44
#define APRS_CALLSIGN_MAX_LEN 6
#define APRS_COMMENT_MAX_LEN 21

void APRS_Init(void);
void APRS_TransmitNow(void);
void APRS_ResetBeaconTimer(void);
void APRS_Task(void);
void APRS_TxCooldown(void);
bool APRS_Configured(void);
void APRS_HandleRxInterrupts(uint16_t interrupt_bits);
void APRS_StopListening(void);

// Stored decoded RX packets (mailbox): ring of the last 8, newest at idx 0
uint8_t APRS_RxStoredCount(void);
uint8_t APRS_RxUnreadCount(void);
const char *APRS_RxStoredText(uint8_t idx);
bool APRS_RxStoredPos(uint8_t idx, int32_t *lat, int32_t *lon);
uint8_t APRS_RxViewIndex(void);
void APRS_RxViewMove(int8_t dir);
void APRS_OpenRxViewer(void);

// "40.71N\n-74.00E" style two-line display for the Loc menu item
void APRS_FormatLatLon(char *out);

// Last decoded packet shown in the overlay box
extern char    gAPRS_RxDisplay[APRS_RX_DISPLAY_LEN];
extern uint8_t gAPRS_RxDisplayTimer;  // 500 ms ticks

#endif  // APP_APRS_H
