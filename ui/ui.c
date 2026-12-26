/* Copyright 2023 Dual Tachyon
 * https://github.com/DualTachyon
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 *     Unless required by applicable law or agreed to in writing, software
 *     distributed under the License is distributed on an "AS IS" BASIS,
 *     WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *     See the License for the specific language governing permissions and
 *     limitations under the License.
 */

#include <assert.h>
#include <string.h>

#include "app/chFrScanner.h"
#include "app/dtmf.h"
#ifdef ENABLE_APRS
    #include "app/aprs.h"
#endif
#ifdef ENABLE_FMRADIO
    #include "app/fm.h"
#endif
#include "driver/keyboard.h"
#include "driver/st7565.h"
#include "misc.h"
#include "ui/helper.h"
#ifdef ENABLE_AIRCOPY
    #include "ui/aircopy.h"
#endif
#ifdef ENABLE_FMRADIO
    #include "ui/fmradio.h"
#endif
#ifdef ENABLE_REGA
    #include "app/rega.h"
#endif
#include "ui/inputbox.h"
#include "ui/main.h"
#include "ui/menu.h"
#include "ui/scanner.h"
#include "ui/ui.h"
#include "../misc.h"

GUI_DisplayType_t gScreenToDisplay;
GUI_DisplayType_t gRequestDisplayScreen = DISPLAY_INVALID;

uint8_t           gAskForConfirmation;
bool              gAskToSave;
bool              gAskToDelete;


#ifdef ENABLE_APRS
static void UI_DisplayAPRSRx(void);
#endif

void (*UI_DisplayFunctions[])(void) = {
    [DISPLAY_MAIN] = &UI_DisplayMain,
    [DISPLAY_MENU] = &UI_DisplayMenu,
    [DISPLAY_SCANNER] = &UI_DisplayScanner,

#ifdef ENABLE_FMRADIO
    [DISPLAY_FM] = &UI_DisplayFM,
#endif

#ifdef ENABLE_AIRCOPY
    [DISPLAY_AIRCOPY] = &UI_DisplayAircopy,
#endif

#ifdef ENABLE_REGA
    [DISPLAY_REGA] = &UI_DisplayREGA,
#endif

#ifdef ENABLE_APRS
    [DISPLAY_APRS_RX] = &UI_DisplayAPRSRx,
#endif
};

static_assert(ARRAY_SIZE(UI_DisplayFunctions) == DISPLAY_N_ELEM);

#ifdef ENABLE_APRS
// APRS map outline: polygon scaled to 120x32 px, map-relative
// (x: 0..119, y: 0..31 from top). Bounds define the lon/lat window the
// marker math maps into the same box. Regenerate with
// tools/make_aprs_map.py (see APRS_MAP.md) — do not hand-edit the array.
#define APRS_MAP_LON_MIN_UDEG 32257000
#define APRS_MAP_LON_SPAN_UDEG 2333000
#define APRS_MAP_LAT_MAX_UDEG 35690000
#define APRS_MAP_LAT_SPAN_UDEG 1135000
static const uint8_t APRS_MAP_POINTS[] = {
    1,17, 3,19, 3,22, 7,23, 7,26, 12,27, 23,29, 29,27, 33,28, 37,28,
    35,28, 36,29, 44,27, 54,27, 66,24, 69,24, 71,20, 74,19, 72,18,
    74,17, 74,18, 77,18, 81,17, 83,15, 85,17, 79,18, 82,19, 80,19,
    90,19, 93,20, 84,14, 84,12, 87,10, 92,10, 96,7, 104,5, 111,2,
    118,1, 119,0, 107,2, 104,3, 98,3, 95,5, 88,7, 77,8, 71,9, 56,10,
    41,9, 34,8, 35,11, 32,14, 29,15, 19,14, 15,14, 9,18, 5,18, 2,16
};

static void MapPlot(int16_t x, int16_t y)
{
    if (x < 0 || x > 119 || y < 0 || y > 31)
        return;
    const uint16_t sy = (uint16_t)(8 + y);  // map occupies LCD pages 1..4
    gFrameBuffer[sy >> 3][4 + x] |= (uint8_t)(1u << (sy & 7u));
}

static void MapLine(uint8_t x0, uint8_t y0, uint8_t x1, uint8_t y1)
{
    int16_t dx = (x1 > x0) ? (int16_t)(x1 - x0) : (int16_t)(x0 - x1);
    int16_t dy = (y1 > y0) ? (int16_t)(y0 - y1) : (int16_t)(y1 - y0);
    const int8_t sx = (x0 < x1) ? 1 : -1;
    const int8_t sy = (y0 < y1) ? 1 : -1;
    int16_t err = dx + dy;
    for (;;) {
        MapPlot(x0, y0);
        if (x0 == x1 && y0 == y1)
            break;
        const int16_t e2 = (int16_t)(err << 1);
        if (e2 >= dy) { err += dy; x0 = (uint8_t)(x0 + sx); }
        if (e2 <= dx) { err += dx; y0 = (uint8_t)(y0 + sy); }
    }
}

static void UI_DisplayAPRSRx(void)
{
    // Stored-packet mailbox viewer: newest packet at index 0, UP/DN pages.
    // Position packets render a Cyprus schematic map (pages 1..4) with a
    // marker at the packet location; text-only packets use the plain layout.
    for (unsigned int r = 1; r < 8; r++)
        memset(gFrameBuffer[r], 0, LCD_WIDTH);

    const uint8_t count = APRS_RxStoredCount();
    const uint8_t idx   = APRS_RxViewIndex();

    char header[12];
    memcpy(header, "APRS RX ", 8);
    header[8]  = (char)('0' + (idx + 1) % 10);
    header[9]  = '/';
    header[10] = (char)('0' + count % 10);
    header[11] = 0;

    const char *text = APRS_RxStoredText(idx);
    int32_t lat, lon;
    if (text != NULL && APRS_RxStoredPos(idx, &lat, &lon)) {
        const uint8_t npts = sizeof(APRS_MAP_POINTS) / 2;
        for (uint8_t i = 0; i < npts; i++) {
            const uint8_t j = (uint8_t)((i + 1) % npts);
            MapLine(APRS_MAP_POINTS[i * 2], APRS_MAP_POINTS[i * 2 + 1],
                    APRS_MAP_POINTS[j * 2], APRS_MAP_POINTS[j * 2 + 1]);
        }
        if (lon < APRS_MAP_LON_MIN_UDEG) lon = APRS_MAP_LON_MIN_UDEG;
        if (lon > APRS_MAP_LON_MIN_UDEG + APRS_MAP_LON_SPAN_UDEG)
            lon = APRS_MAP_LON_MIN_UDEG + APRS_MAP_LON_SPAN_UDEG;
        if (lat < APRS_MAP_LAT_MAX_UDEG - APRS_MAP_LAT_SPAN_UDEG)
            lat = APRS_MAP_LAT_MAX_UDEG - APRS_MAP_LAT_SPAN_UDEG;
        if (lat > APRS_MAP_LAT_MAX_UDEG) lat = APRS_MAP_LAT_MAX_UDEG;
        int16_t mx = (int16_t)((lon - APRS_MAP_LON_MIN_UDEG) * 119 / APRS_MAP_LON_SPAN_UDEG);
        int16_t my = (int16_t)((APRS_MAP_LAT_MAX_UDEG - lat) * 31 / APRS_MAP_LAT_SPAN_UDEG);
        if (mx < 1) mx = 1;
        if (mx > 118) mx = 118;
        if (my < 1) my = 1;
        if (my > 30) my = 30;
        for (int8_t dy = -1; dy <= 1; dy++)
            for (int8_t dx = -1; dx <= 1; dx++)
                MapPlot(mx + dx, my + dy);

        UI_PrintStringSmallNormal(header, 4, 0, 1);

        const unsigned int len = strlen(text);
        char line[17];
        unsigned int n = (len > 16) ? 16 : len;
        memcpy(line, text, n);
        line[n] = 0;
        UI_PrintStringSmallNormal(line, 4, 0, 5);
        if (len > 16) {
            n = len - 16;
            if (n > 16) n = 16;
            memcpy(line, text + 16, n);
            line[n] = 0;
            UI_PrintStringSmallNormal(line, 4, 0, 6);
        }
    } else if (text != NULL) {
        UI_PrintStringSmallNormal(header, 8, 0, 1);
        const unsigned int len = strlen(text);
        unsigned int nlines = (len + 15) / 16;
        if (nlines < 1) nlines = 1;
        if (nlines > 3) nlines = 3;
        char line[17];
        for (unsigned int r = 0; r < nlines; r++) {
            unsigned int n = len - r * 16;
            if (n > 16)
                n = 16;
            memcpy(line, &text[r * 16], n);
            line[n] = 0;
            UI_PrintStringSmallNormal(line, 8, 0, 3 + r);
        }
    } else {
        UI_PrintStringSmallNormal(header, 8, 0, 1);
        UI_PrintStringSmallNormal("NO PACKETS", 8, 0, 3);
    }

    UI_PrintStringSmallNormal("UP/DN PAGE EXIT", 8, 0, 7);

    ST7565_BlitFullScreen();
}

static void UI_DrawAPRSMessageBox(void)
{
    // Overlay box across the bottom half of the screen (frame rows 3..6).
    for (unsigned int r = 3; r <= 6; r++) {
        memset(gFrameBuffer[r], 0, LCD_WIDTH);
        gFrameBuffer[r][2]   = 0xFF;
        gFrameBuffer[r][3]   = 0xFF;
        gFrameBuffer[r][124] = 0xFF;
        gFrameBuffer[r][125] = 0xFF;
    }
    for (unsigned int x = 2; x < 126; x++) {
        gFrameBuffer[3][x] |= 0x01;  // top edge
        gFrameBuffer[6][x] |= 0x80;  // bottom edge
    }

    const unsigned int len = strlen(gAPRS_RxDisplay);
    unsigned int nlines = (len + 15) / 16;
    if (nlines < 1) nlines = 1;
    if (nlines > 3) nlines = 3;
    const unsigned int start = 4 + (3 - nlines) / 2;

    char line[17];
    for (unsigned int r = 0; r < nlines; r++) {
        unsigned int n = len - r * 16;
        if (n > 16)
            n = 16;
        memcpy(line, &gAPRS_RxDisplay[r * 16], n);
        line[n] = 0;
        UI_PrintStringSmallNormal(line, 8, 0, start + r);
    }
}
#endif

void GUI_DisplayScreen(void)
{
    if (gScreenToDisplay != DISPLAY_INVALID) {
        UI_DisplayFunctions[gScreenToDisplay]();
    }

#ifdef ENABLE_APRS
    if (gAPRS_RxDisplay[0] && gScreenToDisplay == DISPLAY_MAIN) {
        UI_DrawAPRSMessageBox();
        ST7565_BlitFullScreen();
    }
#endif
}

void GUI_SelectNextDisplay(GUI_DisplayType_t Display)
{
    if (Display == DISPLAY_INVALID)
        return;

    if (gScreenToDisplay != Display)
    {
        DTMF_clear_input_box();

        gInputBoxIndex       = 0;
        gIsInSubMenu         = false;
        gCssBackgroundScan   = false;
        gScanStateDir        = SCAN_OFF;
        #ifdef ENABLE_FMRADIO
            gFM_ScanState    = FM_SCAN_OFF;
        #endif
        gAskForConfirmation  = 0;
        gAskToSave           = false;
        gAskToDelete         = false;
        gWasFKeyPressed      = false;

        gUpdateStatus        = true;
    }

    gScreenToDisplay = Display;
    gUpdateDisplay   = true;
}
