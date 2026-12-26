# APRS RX debug log — tests tried and current state

Date: 2026-12-25
Radio: UV-K5, firmware F4HWN v4.3 APRS build, 144.800 MHz.
Callsign/config: `5B4ANU-5`, APRS ON, interval OFF, coordinates 35.16175 N / 33.38880 E,
comment `UV-K5 APRS test`.
Local RF traffic used for RX testing: `5B4AKV-11` (Nicosia digi/I-gate),
`5B4AKV-11>APDW18,qAR,5B4CY-1:!3509.42NS03321.49E#PHG4170Nicosia Digi and I-Gate`.
Expected AX.25 header bytes: `82a088ae6270606a84688296ac7703f0`.

## 1. Root-cause bug found and fixed

An independent audit note (`APRS_RX_BUG_NOTE.md`) identified the bug:
`APRS_EnsureRx()` in `APRS_Task()` re-armed the FSK receiver when squelch close
caused `RADIO_SetupRegisters()` -> `BK4819_SetupSquelch()` to write `REG_70 = 0`.
That re-arm cleared the RX FIFO (`REG_59 = 0x4000`) and reset `gRxCount` /
`gRxCapturing`, discarding every capture before the 1.5 s stall fallback could
decode it.

Fix applied to `app/aprs.c`:

- Removed `APRS_EnsureRx()`.
- Restored the TA1JS-style task logic: if not armed, arm; else if capturing and
  the stall counter expires (`> 2` 500 ms ticks), drain the tail, decode, re-arm.
- Added `APRS_DecodeCapture()` to the stall path before re-arming.

Regression test added in `emulator/aprs_test.py` (`2b`):

- Injects a capture **without** the final `RX_FINISHED` interrupt.
- Simulates the squelch-close `REG_70 = 0` clobber.
- Waits through the stall fallback (`>= 3` APRS task ticks).
- Asserts the packet still decodes.

Result:

- New test fails on the old firmware and passes on the fixed build.
- `emulator/.venv/bin/python emulator/aprs_test.py`: all tests pass.
- `emulator/.venv/bin/python emulator/smoke_test.py`: all tests pass.
- Clean fixed build: `f4hwn.bin`, 60,556 bytes, `F4HWN v4.3`.

Hardware confirmation with the diagnostic fixed build (`f4hwn_diag_fix.bin`,
60,684 B, markers `SYNC`/`FIN`/`STK`/`CAP` + raw capture dump):

- 12:50:36 and 12:53:37: `SYNC` matched the real `5B4AKV-11` qAR packets and
  `STK` decoded the capture. The captures were short (40 B) and noisy
  (header edit distance 37/39), so FCS failed, but the stall path is working.
- 12:59:39 / 13:01:10 (narrow channel test): captures 144 B / 128 B, edit
  distance 24 / 31, still no FCS pass.

## 2. SDR verification

- RTL2838/R820T SDR works with `rtl_fm` / `rtl_sdr` (73 ppm correction).
- It decoded the UV-K5's own Bell 202 beacon perfectly:
  `APRS: 5B4ANU-5>APZUVK,WIDE1-1,WIDE2-1:!3509.70N/03323.32E>UV-K5 APRS test`.
  Therefore the UV-K5 TX tone switching is clean.
- The SDR could not hear `5B4AKV-11` with its own antenna:
  tested gains 40.2 dB and 49.6 dB, 256 kS/s and 1.024 MS/s IQ, 120–180 s
  captures; no signal bursts at qAR times; `multimon-ng` decoded nothing.
  (This does not prove the digi is weak at the UV-K5 yagi, only that the SDR's
  antenna/feed is insufficient.)

## 3. RSSI observations

Using `REG_67` polling (`poll_rssi.py`):

- Baseline noise floor: raw ~161 (-79.5 dBm), occasionally 154–158 earlier.
- Peaks coincident with `5B4AKV-11` qAR packets: raw 165–171
  (-77.5 to -74.5 dBm), i.e. only ~4.5–5 dB above the baseline.
- Peaks were consistently at the APRS-IS qAR timestamps, so the UV-K5 is
  definitely receiving the digi's RF packet.

Note: the RSSI reading is a BK4819 register value and may be relative or
miscalibrated in this radio; however, the demodulated captures also show a high
bit error rate (edit distances 10–39 on the 128-bit header), so the FSK engine
is not producing a clean bitstream.

## 4. Configurations and experiments tried

All diagnostic configs were selected via EEPROM byte `0x0F2F` in the temporary
`f4hwn_rxcfg2.bin` config-selector build (before the fix was built in). Base
config = TA1JS recipe: `REG_70=0x80E0`, `REG_71=22714` (2200 Hz),
`REG_72=12389` (1200 Hz), `REG_58=0x3FC3` (FFSK 1200/1800 RX, gain 3, BW 1),
`REG_5A=0xFEFE`, `REG_5C=0xAA30`, `REG_5D=0xEF00` (240 B), `REG_5E=0x0204`,
`REG_59=0x4000` then `0x1000`.

Tested:

- RX mode 7 (`0x3FC3`, FFSK 1200/1800), mode 4 (`0x33C3` / `0x33C9`,
  FFSK 1200/2400), mode 0 (`0x23C1` / `0x23C9`).
- RX bandwidth variants: mode 7 BW 0/1/4 (`0x3FC1`/`0x3FC3`/`0x3FC9`),
  mode 4 BW 1/4 (`0x33C3`/`0x33C9`), mode 0 BW 0/4.
- RX gain 0/1/2/3 (`0x3CC3`/`0x3DC3`/`0x3EC3`/`0x3FC3` and mode-4 variants).
- Tone-enable variants `REG_70=0x8060` and `0x00E0`; also the skip-write
  config 18 (leaves REG_70/71 untouched).
- 2-byte sync (`REG_59` bit 3 = 0) and 4-byte sync (`REG_59=0x1008`,
  `REG_5B=0xFEFE`); 4-byte sync eliminated false noise syncs but also produced
  0 captures in a 4-minute window (real packet was not detected then).
- Capture lengths 64 B (`REG_5D=0x3F00`), 128 B, 240 B, 256 B.
- RF filter / AF variants: `REG_43=0x362C` (wide weak-no-different + 6 dB
  post-FM), `REG_43=0x3428` (wide, same as default with AM_FIX handling),
  `REG_47=0x6140` (AF normal path), de-emphasis/LPF3K disabled variants.
- AGC fix mode `REG_7E=0xB02E` (max gain fixed).
- Channel bandwidth via EEPROM channel 18 byte 4: wide (0x00) and narrow
  (0x02); narrow tested after the antenna change and still gave edit 24–31.
- Antenna change (old antenna -> new antenna) at ~11:53: improved some captures
  from noise-only (edit ~28–30) to real preamble/header (edit ~20–21), but the
  BER remained far above what FCS requires.
- Time/station captures: most real `5B4AKV-11` packets near 11:08–12:20 gave
  edit ~20–21; the best single capture was 09:49:36 (mode 4, 2-byte sync,
  64-byte capture) with edit 10/128 on the header. FCS never passed.

Other checks:

- Channel 18 EEPROM: `80f2dc00 00000000 00081000 08000100` -> 144.800 MHz,
  bandwidth wide (byte 4 = 0), no reverse, low power.
- Active screen channel 0 = 18; RX VFO tuned to 144.800 MHz.
- `ENABLE_AM_FIX=1` in the build, so `BK4819_SetFilterBandwidth(WIDE, true)`
  is used -> `REG_43=0x3628` (wide 3.0 kHz weak/strong filter), not the
  weak-signal 2.5 kHz reduction.
- VOX off (`EEPROM 0x0E70` byte 5 = 0); squelch 1; dual-watch guards present.
- Emulator loopback / RX injection tests all pass.

## 5. Current firmware/radio state

- Radio currently has the **diagnostic fixed firmware** flashed:
  `/tmp/opencode/f4hwn_diag_fix.bin` (60,684 B) with `SYNC`/`FIN`/`STK`/`CAP`
  markers and the `APRS_EnsureRx` fix, but no config selector and no
  `ENABLE_UART_RW_BK_REGS`.
- Channel 18 is restored to **wide**; APRS ON; interval OFF; APRS settings
  untouched (`5B4ANU-5`).
- Clean fixed firmware is ready at
  `/home/whitefalcon/gitstuff/uv-k5-firmware-custom/f4hwn.bin` (60,556 B) for
  flashing once RX is confirmed.
- Backups: `/tmp/opencode/aprs_clean_fixed.c` (clean source after fix),
  `/tmp/opencode/f4hwn_diag_fix.bin`.
- Helper scripts in `/tmp/opencode`: `k5flash.py`, `k5uart.py`,
  `set_rxcfg.py`, `monitor_base.py`, `monitor_rssi.py`, `monitor_aprs.py`,
  `poll_rssi.py`, `rx_override.py`, `sdr_iq_capture.py`,
  `sdr_aprs_capture.py`.

## 6. Open questions / next things to check

The user reports using a **2 m yagi**, so the ~4.5 dB RSSI peak above the
baseline is suspicious. The weak-signal explanation alone may be wrong.

1. **RF connector/adapter**: UV-K5 uses an SMA connector. An RP-SMA adapter
   (socket instead of pin) or a damaged/loose center pin would leave the yagi
   effectively disconnected, giving exactly this "only 4–5 dB above noise"
   behaviour. Compare RSSI/S-meter with the stock antenna vs the yagi; check
   the adapter polarity and continuity.
2. **Yagi polarization/aim**: APRS is vertically polarized; a horizontally
   mounted yagi gives ~20 dB cross-polarization loss. Point it at the digi
   coordinates (~35.1570 N, 33.3582 E) and confirm vertical polarization.
3. **Feedline/adapters**: check for loss/short/loose connectors between yagi
   and radio.
4. **Desense/local noise**: the baseline RSSI is high (-79.5 dBm). Check with
   the radio in a different location / with stock antenna / dummy load.
5. **BK4819 FSK demod mismatch**: the BK4819 has FFSK 1200/1800 (mode 7) and
   1200/2400 (mode 4), not Bell 202 1200/2200. `REG_71=2200 Hz` may or may not
   tune the RX tone filters; mode 4 (`0x33C3`) captured a real header with
   edit 10 once at 09:49:36, so it is worth a controlled comparison with the
   fixed firmware and a verified strong signal.
6. **Second radio/test transmitter**: a strong local Bell 202 transmitter would
   separate "RF path/signal" from "FSK demod/firmware" definitively.

## 7. Muse session 2026-12-25 (capture forensics + demod research)

Two parallel agent investigations ran on the saved captures
(`/tmp/opencode/myagent_caps/`) and the BK4819 docs/clones.

Capture forensics (Smith-Waterman alignment of all 110 captures against the
verified 5B4AKV-11 frame; only 16 contain a recognisable copy — the rest are
between-beacon noise dumps):

- Aligned decoded BER 14.3%, level BER 29%, errors *clustered* (P(err|prev err)
  = 30% vs 11%): the stream has polarity-flip segments (missed/hallucinated
  tone switches, mean ~3.6 bits, up to 38) plus ±1 bit slips accumulating
  within the first ~128 bits. Preamble in-capture is uniformly bad
  (30-63/128 flag-template errors at all distances), not clean-then-drifting.
- Minor twist/asymmetry only (mark misread 1.23x space; short tone runs and
  first-bit-after-switch worst, ~1.25-1.5x). No transform (invert/shift/
  bit-reverse/decimate) rescues anything; byte/bit order is correct.
- Pattern is inconsistent with thermal noise at "+5 dB C/N" (ideal FSK BER
  ~1e-8; even 6 dB implementation loss gives ~1%) — systematic demodulator
  mismatch on a signal stronger than the decoded quality suggests. Mode 4 vs
  mode 7 vs AGC-fix captures could not be separated statistically (timing
  confounded, ~1 detection each, all from the pre-fix era).

Demod research:

- REG_71 (2200 Hz word) is inert on RX (absent from Beken FSK sections;
  TA1JS measured it inert on TX). REG_72 = 1200 baud clock. Mode 7's detector
  is centred on 1200/**1800** — a 2200 Hz space tone sits ~400 Hz off-centre
  and is attenuated; flags (mostly mark runs) still sync, data does not.
  TA1JS's verified traffic includes TA1JS<->TA1JS (1800 Hz space), which
  mode 7 trivially decodes.
- nsnw (the only clone targeting true Bell 202 RX) uses **mode 4
  (1200/2400), REG_58=0x33C3**, BW bits 001, 4-byte sync. Threshold ~1800 Hz
  puts both 1200 mark and 2200 space comfortably inside the detector.
- Fork audit: radio.c identical to TA1JS; nothing else missing. REG_70
  zeroed while idle (beeps / SetupSquelch) is a remaining suspect: tone2
  gain may be the RX clock drive, degrading the *next* packet from its first
  bit (matches uniformly-bad preamble). nsnw counter-evidence exists but is
  mode-4-only.

Changes applied to `app/aprs.c` (build `f4hwn.bin`, text 60592, also copied to
`/tmp/opencode/f4hwn_mode4.bin`; emulator aprs_test + smoke_test all pass,
including the 2b stall-decode regression):

1. RX mode 7 -> **mode 4**: REG_58 = 0x33C3 (nsnw verbatim).
2. **Idle-only tone re-assert** in `APRS_Task()`: when armed and not
   capturing, if REG_70 was clobbered (beep/SetupRegisters), rewrite
   REG_70/71/72 *without* clearing the FIFO. Mid-capture behaviour
   unchanged (stuck-decode first, as fixed in §1).

Status: **awaiting on-air verification** (user to flash + monitor for beacons
~15-25 min cadence). If BER persists, next cells in order:
(a) REG_58 BW=100 variant 0x33C9; (b) force wide IF (REG_43=0x3628) inside
`APRS_RxArm`; (c) de-emphasis bypass REG_2B bits 8/9/10 + compander off
(tells us if FSK tap is post-AF); (d) strong-signal test (second radio or
known-good local TX) to separate RF path from demod; (e) antenna checks from
§6 items 1-2 (RP-SMA adapter / yagi polarization) — RSSI only +5 dB above
floor with a yagi is still unexplained and may be a co-factor.

## 8. On-air A/B results 2026-12-25 evening (user changed antenna, no 2nd radio)

Method: diagnostic builds with SYNC register dump + raw capture (CAP) dumps
on UART, correlated with APRS-IS qAR timestamps. Offline HAM128 = sliding
Hamming of first 128 expected EA bits (random ≈ 43-47; real frame at 14% BER
≈ 18; FCS needs ≲0.1%). Scripts: `/tmp/opencode/{rawlog,aprsis,analyze_raw3}.py`.

- **Mode 4 clean build** (REG_58=0x33C3, idle re-assert): 12 syncs in 9 min,
  zero decodes. Captures (full 240 B recovered): all null, HAM128 40-50.
- **Mode 4 diag correlated run**: 0/12 captures contain any frame fragment.
  Mode 4 (BW001) is a dead end on this radio — worse than mode 7 baseline.
- **Mode 7 diag correlated run**: chip ID `r00=4819` (genuine BK4819, not
  FD6818B). Syncs track RF timestamps to ~1 s. Several captures contain the
  frame: best HAM128 = 15 (11.7% header BER, cap_144B), also 17, 24, 32.
  Still no FCS pass. r70=80E0 intact at every sync (idle clobber theory dead;
  re-assert also present). Mode 7 stock filters remain best known config.
- **Diag8** (mode 7 + REG_43=0x7E28 9kHz IF + REG_2B bits10/9/8 bypass +
  compander off): all 12 captures null (HAM 36-47), syncs still tracked RF.
  Bundle made it worse; prime suspect REG_2B<10> HPF300-off letting
  discriminator DC wander. Do not ship diag8 config.
- **Diag9** (built, awaiting flash): diag7 + REG_2B<8> de-emphasis-off only
  (HPF300/LPF3K intact). Single-change test of the twist hypothesis.

If diag9 also fails: (a) SDR on the yagi feedline to measure the digi's
actual deviation/twist/SNR (definitive TX characterization, no flashing);
(b) REG_43-wide alone (unbundled from diag8); (c) accept that at ~3 km with
this SNR the BK4819 slicer may be marginal and optimise for strong signals.

## 9. Diag9 result + controlled-source test discussion

- **Diag9** (mode 7 + de-emphasis off only): best HAM128 = 26 (20% BER,
  cap14), several at null; syncs still tracked RF timestamps. No improvement
  over diag7 (best 15). De-emphasis twist is not the dominant factor (or the
  FSK tap is pre-AF). Diag7 config remains best known.
- User proposed modulating a packet and sending it to the radio as a
  controlled strong-signal test. Not possible with the UV-K5 alone: it is
  half-duplex (cannot RX its own TX; the n=48 capture at its own beacon time
  was a false/coincident sync). No TX-capable SDR is attached: `lsusb` shows
  only RTL2838 (RX-only); HackRF tools installed (`hackrf_info` →
  "No HackRF boards found"). No second radio available (user confirmed).
- Remaining decisive tests: (1) HackRF if user can plug one in — generate
  Bell 202 FM IQ in software, transmit low-power at the radio, measure BER;
  (2) RTL-SDR on the yagi feedline — capture digi IQ, measure deviation
  (is it ±5 kHz?), twist and SNR, decode offline with multimon-ng;
  (3) carry the radio a few hundred metres from the digi for a strong-signal
  A/B with the real transmitter. Firmware cells not yet cleanly tested:
  REG_43 max-wide alone (diag8 bundled it with the poison REG_2B change).

## 10. HackRF controlled-source tests 2026-12-25 evening

HackRF One was attached (tools already installed). Generated Bell 202 FM IQ
in software (`/tmp/opencode/gen_tx.py`: own callsign 5B4ANU-5, "CONTROLLED
TEST", ±3 kHz deviation, 32 lead flags, 2 MS/s; verified by demodulating the
IQ file back to the exact frame). Radio was on diag9 (mode 7, de-emph off).

- TX -x 12, 8 s: syncs + 136 B captures containing frame fragments at
  HAM128 35-37 (27-29% BER) — signal arrived but weaker than the digi.
- TX -x 47 -a 1, 10 s: best HAM128 28 (22% BER). +35 dB conducted power for
  ~5 points of BER — not behaving like an SNR-limited link; coupling is via
  stray radiation (antenna attachment unknown) and is uncontrolled.
- Carrier sweep -2k/-1k/0/+1k/+2k Hz at max gain: all null (HAM 42-56),
  including 0 Hz which previously gave 28 — run-to-run coupling variance
  dominates; frequency-offset conclusion not possible from this data.

Next: user to attach HackRF antenna and place it directly against/in front
of the UV-K5 antenna, then one max-gain nominal-frequency TX. BER at that
point is decisive: clean => digi/path problem; still ~20% => radio demod
chain problem with a strong clean source.

## 11. HackRF attribution correction + touching-distance ladder

Re-analysis of all HackRF-window captures against BOTH frames
(`analyze_both.py`) showed the test/digi headers share the first 11 bytes
(dest APDW18 + "5B4A.."), so HAM attribution was ambiguous: the -x47 desk
"fragment" (HAM TEST=28) actually matched DIGI better (25) and was ~50 s
after TX ended — almost certainly a digi packet. The -x12 fragments
(HAM 35/37) match both frames equally poorly. Touching-distance gain ladder
(0/8/16/24/32, amp on): all null for both frames — consistent with front-end
overload at cm distance and/or detuning of the yagi by the nearby HackRF
enclosure, and/or whip antenna still not attached (stray radiation only).
Conclusion: HackRF tests so far are inconclusive on coupling, not on demod.

New test packet generated with a fully distinct header (TEST-7 >TEST,
verified by IQ demod) for unambiguous attribution (`test_tx2.iq`).
Next attempt requires controlled geometry: HackRF whip attached, 3-5 m
line-of-sight from the radio (strong but overload-free), gain ladder there.
Gold standard if available: conducted test — HackRF SMA -> 30 dB attenuator
-> UV-K5 antenna port (yagi disconnected).

## 12. Simultaneous TX/RX verification attempt (inconclusive coupling)

Both SDRs attached (RTL had been unplugged when HackRF was connected).
Simultaneous run: HackRF -R looped test_tx2.iq at -x 32 -a 1 for 10 s;
RTL-SDR recorded 144.800 (75 s, -g 42); UV-K5 diag9 rawlog.

- UV-K5: 2 syncs during TX window, captures HAM(TTEST)=40/45 — null/marginal.
- RTL-SDR: loudest window barely above median envelope; inst-freq wild
  (-50..+88 kHz percentiles) = noise-dominated, no evident HackRF burst,
  decode FAIL. HackRF signal at the RTL antenna is below its noise floor,
  consistent with whip not attached / stray radiation only over metres.
- Re-scored earlier desk-test captures vs the new TEST frame confirm those
  fragments were digi packets (DIGI HAM 36/38 < TEST 42/47), i.e. no HackRF
  packet has yet been recognisably received by anything.

Blind radiated retries are unproductive without controlled geometry.
Decisive path: conducted test (HackRF -> 30 dB attenuator -> UV-K5 port)
or whip-on-whip at fixed 2-3 m with RTL verification in the same window.
Awaiting user on: whip attachment, coax/attenuator availability, RTL
antenna situation.

## 13. Close-proximity minimum-gain test (still null)

User placed all devices next to each other. Simultaneous run: HackRF
-x 0, amp OFF, -R looped 8 s; RTL-SDR -g 8 recording; UV-K5 diag9 rawlog.

- RTL: env ≈ 1.5 LSB everywhere (quantisation floor), no burst evident,
  decode FAIL. Previous -g 42 run had env ≈ 52 median with wild inst-freq
  (local noise/overload at high gain close-up).
- UV-K5: 3 syncs in window, captures HAM(TEST)=42-45 null.

Radiated coupling between desk devices at these settings is below reliable
measurement for both receivers (whip attachment still unconfirmed). No
further blind radiated tests. Required: conducted path (SMA jumper +
attenuator) or confirmed whip-on-whip geometry. Questions put to user:
(1) HackRF whip screwed on? (2) SMA coax jumper / 30 dB attenuator
available? (3) UV-K5 antenna currently yagi or stock whip?

## 14. Whip-attached close-range tests: overload vs too-weak oscillation

User confirmed whip antennas screwed in on all devices, all next to each
other. Results oscillate: amp-on ladder (touching) all null; amp-off -x0
close: RTL env ~1.5 LSB (nothing), UV-K5 null; amp-off ladder 20/32/47
close (+ simultaneous RTL): RTL envelope scales with gain (13.8 / 28.2 /
128 clipped) proving HackRF radiation at close range, but UV-K5 captures
null except one marginal TEST=39 at -x32. Freq sweep ±4 kHz at -x28
amp-off close: 0-3 syncs per 30 s window, no offset stands out — at cm
spacing the strong near field likely rails the UV-K5 discriminator (no
transitions = no sync), while minimum gain into short whips doesn't reach
it. Radiated coupling at cm scale is uncontrollable for this test.

Required next geometry (one coordinated run): HackRF whip 2-3 m from
UV-K5 whip, line of sight, both vertical; UV-K5 whip (not yagi rear null)
facing it; RTL recording simultaneously to verify burst + measure HackRF
carrier offset/deviation at working level. Or conducted: HackRF -> SMA
jumper (+30 dB attenuator if available) -> UV-K5 port.

## 15. Loud-but-random: interactive TX + freq sweep + gain ladder

User confirmed by ear: with cable removed (to hear speaker) the looped
HackRF packet at -x47 amp-on was LOUD with squelch bursts — coupling at
that geometry is strong. (My "radio not listening" inference from the
silent UART was wrong: the cable had been removed, so UART was blind.)

- Reproduction with cable back in, same geometry, -x47 amp-on: sync during
  TX, capture HAM(TEST)=43 null. Level-stream forensics on that capture:
  ones 51%, transition rate 0.54/bit, run lengths geometric, flag count =
  chance — statistically random bits, not a clean packet and not a railed
  constant level.
- Amp-on gain ladder 36/24/16/8/0 at same geometry: all null (HAM41-47).
- Freq sweep ±6 kHz at -x24 amp-on: all null, syncs at every offset.
- RTL-SDR simultaneously at -x24 amp-on: burst envelope only ~+3 dB over
  its noise (its whip/coupling is poor; it is not a reliable witness here).

Interpretation: at proven-loud level the FSK engine still slices random
bits, while the digi at 3 km gives recognisable bits (12% BER). Remaining
discriminators: (a) front-end overload at close range (gain ladder should
have found a window but coupling changes with every repositioning);
(b) HackRF waveform differences vs a real TX (no pre-emphasis/twist,
rectangular transitions, IQ image/leakage); (c) deviation magnitude.
Radiated tests keep confounding these. Conducted test (coax + attenuator
into UV-K5 port) still the cleanest separator; awaiting user on cable/
attenuator availability and current UV-K5 antenna type (yagi rear-null
risk). Fallback: measured-distance ladder 1/3/6 m at -x47 amp-on.

## 16. Short-window analysis + 2 m/5 m tests (HackRF waveform suspect)

User: all rubber-duck antennas, no jumper cables. Re-scored captures with
32/64-bit sliding HAM (`analyze_short.py`):

- Digi (diag7): frame start matches almost cleanly (cap4: DIGI64 = 5 errors
  @236, HAM128 = 15) — errors/slips accumulate mid-frame.
- HackRF tests (all geometries/gains/freqs/twist): TEST32 minima 5-7 and
  TEST64 minima 14-19 = random-null at every window. No clean frame start
  even transiently. 2 m flat+twisted: syncs in both TX windows, bits random.
  5 m: single sync, bits random.
- Level forensics on a loud-test capture: ones 51%, transitions 0.54/bit,
  geometric run lengths, flag count = chance. Not railed, not packet-like.

Conclusion so far: the HackRF emission as received by the UV-K5 is not
clean Bell 202 (deviation/image/leakage/baud defect suspected), OR the
UV-K5 FSK path interacts with something specific to it. Next: measure the
HackRF emission spectrum on the RTL-SDR (whip tips touching): carrier
offset, tone deviation, IQ image level, LO leakage. Script ready:
`/tmp/opencode/rx_spec.py`. Digi mid-frame slips remain a separate,
second issue to attack once a clean controlled source exists.

## 17. Status consolidation 2026-12-25 late

- **HackRF emission verified clean** on RTL-SDR spectrum (t3_32 capture):
  tone peaks at apparent -13.6/-7.6 kHz in RTL baseband = centre -10.6 kHz
  (RTL's own 73 ppm LO error, matching DeepSeek's earlier figure) with
  6.0 kHz spacing = ±3.0 kHz deviation. HackRF carrier error ≲ ±300 Hz.
  Waveform/twist/freq-offset hypotheses for the null UV-K5 captures are
  therefore exhausted at every tested geometry; overload at close range
  remains possible for the loudest cases but 5 m captures were also null.
- **UV-K5 LO error measurement still pending**: two RTL recordings during
  expected beacon windows contained no burst (beacon not triggered in
  window; no UART TX-trigger exists in this fork — menu only). This remains
  the prime unmeasured suspect for digi mid-frame slips (mark-tone error
  bias 1.23x in forensics is consistent with a centre offset).
- **Clean tree source reverted to mode 7** (REG_58=0x3FC3) + idle tone
  re-assert kept; rebuilt `f4hwn.bin` (text 60592, copy
  `/tmp/opencode/f4hwn_clean_mode7.bin`), emulator tests pass. This is the
  best-known config: stall-decode fix + mode 7 stock filters.
- Radio currently still runs diag9 (mode7 + de-emph off + CAP dumps).
  Recommended: flash clean mode7 build; then one coordinated beacon-on-RTL
  measurement (Intv=1, RTL whip vertical near radio) to get LO error;
  if ≳1.5 kHz, add a firmware freq-trim correction and retest digi BER.

## 18. UV-K5 LO error measured: -1.18 kHz (relative to HackRF)

RTL-SDR recorded two auto-beacons (Intv=1, t=61 s and 121.75 s, env 47 vs
median 2.8). FM spectrum sideband pairs are symmetric about apparent
-11.82 kHz (RTL frame); HackRF burst centre was -10.64 kHz in the same
frame/setup, so UV-K5 carrier = HackRF carrier - 1.18 kHz. If the HackRF
is exact (its TCXO unknown ±, assume ≲±300 Hz), UV-K5 LO error ≈ -1.18 kHz
(-8 ppm), and UV-K5 TX deviation ≈ ±2.2 kHz (sideband spacing 4.45 kHz).

A -1.2 kHz LO error shifts both RX tones toward the slicer threshold on
one side, matching the mark-biased error asymmetry in forensics. Test:
diag10 = diag7 config + RX frequency correction +1200 Hz applied in
`APRS_RxArm()` via `BK4819_SetFrequency(gRxVfo->pRX->Frequency + 120)`.
Compare digi HAM128 vs diag7 baseline (best 15). If no improvement, try
-1200 Hz (sign) once, then abandon LO-offset theory. Note: clean mode7
build was flashed to the radio before this measurement (user "fire away");
radio then auto-beaconed with Intv=1 as set for the measurement —
remember to set Intv back to 0 afterwards.

## 19. Diag10 (+1200 Hz) worse; diag11 (-1200 Hz) ready

Diag10 correlated run (15 caps, syncs tracking RF to ~1 s): ALL null
(HAM128 42-49), vs diag7 baseline detections (HAM 15/17/24). The +1200 Hz
correction moved the wrong way — implying the UV-K5 absolute LO error is
positive (~+1.2 kHz) once the HackRF's own TCXO error (unknown, up to
±2.9 kHz) is accounted for; only the UV-K5-vs-HackRF relative offset
(-1.18 kHz) is firmly measured.

Diag11 built: same instrumentation, correction -1200 Hz applied in both
`APRS_RxArm()` and the idle-reassert path (squelch-close SetupRegisters
resets frequency to nominal and previously could silently undo the
correction between re-arms). Three-point response (nominal / +1200 /
-1200) will bracket the optimum; fine-tune by HAM if -1200 wins.

## 20. Diag11 (-1200 Hz) also worse: LO-offset theory dead

Diag11 correlated run (Dec 26 00:02, 14 caps, syncs tracking RF): ALL null
(HAM128 40-46), same as diag10. Three-point bracket complete:

- nominal (diag7): best HAM128 = 15, several recognisable captures
- +1200 Hz (diag10): all null (42-49)
- -1200 Hz (diag11): all null (40-46)

Conclusion: nominal tuning is already near-optimal; ±1.2 kHz shifts both
degrade. The measured -1.18 kHz UV-K5-vs-HackRF relative offset does not
translate into a useful absolute correction (HackRF TCXO uncertainty
swamps it, and/or optimum is within ±600 Hz of nominal where the effect
cannot explain 12% BER). LO-offset theory abandoned at this scale.

Radio left on diag11 = detuned -1.2 kHz: flash clean mode7 build back
(clean source in tree, `/tmp/opencode/f4hwn_clean_mode7.bin`).

Remaining digi issue = mid-frame slips/polarity segments at ~12% BER
best-case (diag7). Untested firmware cells, in rough priority:
(a) suppress display redraw while capturing (GUI blits may starve FIFO
    drain; Mini project does this explicitly);
(b) AGC fixed during capture (REG_7E fix) — pumps mid-preamble;
(c) REG_5E threshold/drain pairing (careful: drain count must match
    available words or bogus zeros enter the capture);
(d) 4-byte sync + preamble 6 (nsnw REG_59=0x1068) for bit-clock training.

## 21. Diag12 (cell 1): display suppression while capturing

Built `f4hwn_diag12.bin`: diag7 instrumentation + `APRS_IsCapturing()`
guard in `APP_Update` deferring `GUI_DisplayScreen()`/`UI_DisplayStatus()`
while `gRxCapturing` (flags re-set so redraw resumes after capture).
Hypothesis: LCD blits (~10-20 ms each, triggered by squelch/status
updates right at packet start) starve FSK FIFO draining (16-byte FIFO =
107 ms of data) causing mid-frame slips. Clean sources restored after
build (md5 verified). Awaiting flash + correlated digi capture; compare
HAM128 distribution vs diag7 baseline (best 15, 6/17 caps < 40).

## 22. Diag12 result: null, but confounded by antenna/time changes

Diag12 correlated run (00:38-00:47, 9 caps): ALL null (HAM128 40-46).
Display suppression shows no improvement. However every run after ~23:00
(diag10, diag11, diag12) has been all-null regardless of configuration,
while diag7 (20:51) and diag9 (21:12, best HAM 26) had recognisable
captures. Confounds: time-of-night propagation/path changes over 3 km,
and the UV-K5 rubber duck was repeatedly repositioned during HackRF
geometry experiments (orientation unknown since). Cell 1 verdict is
therefore inconclusive rather than negative.

Next step before cells 2-3: restore duck vertical in its diag7-era
position/orientation and re-run a diag12 capture (no flash needed) to
check whether detections return. If yes, baseline is restored and
cell comparisons become meaningful again. Radio currently on diag12;
clean mode7 build is in tree ready to flash back anytime.

## 23. External antenna restores AKV baseline; diag13 (AGC fix) ready

User reconnected the external antenna and re-ran AKV reference capture
on diag12 (Dec 26 08:45, 20 caps): baseline restored — best HAM128 = 15
(cap15, 136 B), plus recognisable caps at 25/26/28; syncs track qAR
timestamps to the second. Display suppression (cell 1) shows no
improvement over diag7 baseline under restored conditions (same best
HAM 15). The late-night all-null runs were antenna/geometry confounded,
not firmware.

Diag13 built: diag7 config + AGC fixed at max-gain index while armed
(REG_7E<15>=1, <14:12>=011, restored on StopListening) + SYNC dumps now
include r7e. Clean sources restored (md5 dc62f049...). NOTE: /tmp/opencode
was wiped again — helper scripts recreated (cap540.py combined
capture+APRS-IS, analyze_raw3.py, k5flash.py); diag13 bin also copied to
repo root as f4hwn_diag13.bin. Do not move the external antenna between
baseline and cell-2 captures.

## 24. Diag13 (AGC fix) result: no improvement; diag14 (sync training) ready

Diag13 correlated run (Dec 26 08:56, 19 caps, r7e=B5EE/B5AE at syncs so
AGC fix was active): best HAM128 = 25 (cap4), plus 26/27 — no capture
below 25, vs diag12 baseline best 15. Cell 2 (fixed max-gain AGC) shows
no improvement under restored conditions; likely neutral-to-slightly-
negative within run variance.

Diag14 built: diag7 config + nsnw-style sync training — REG_59 preamble
length 6 (7 bytes) + 4-byte sync (bit3), REG_5B=0xFEFE, arm writes
0x4068/0x1068. Hypothesis: longer flag-run training locks the engine
bit clock before frame start, reducing mid-frame slips. Clean sources
restored (md5 dc62f049...); diag14 bin in /tmp/opencode and repo root.

## 25. Diag14 (4-byte sync) result: cleaner syncs, worse bits

Diag14 correlated run (Dec 26 09:09, 4 caps): syncs fired ONLY on real
AKV packets (09:09:18/09:12:20/09:13:50 vs qAR ±1 s) — 4-byte sync +
preamble-6 eliminates noise false-syncs. But captured bits are worse:
best HAM128 = 35, no recognisable frame. The engine's preamble training
expectation (alternating 0xAA/0x55) mismatches AX.25 flag preambles and
hurts bit-clock lock despite cleaner sync specificity. Cell 3 negative.

All three ranked cells exhausted with no improvement over diag7/clean
mode7 baseline (best HAM 15, first-64-bits clean, mid-frame slips):
(1) display suppression — neutral; (2) AGC fix — neutral/slightly worse;
(3) 4-byte sync training — worse bits. Radio left on diag14 (worse):
flash clean mode7 back.

Highest-information remaining test: flash TA1JS's own firmware on this
radio/path — if it also cannot decode AKV, the limiter is path/hardware/
signal, not our firmware delta (RX code is near-identical). Other
untested cells: REG_58 gain 0/1/2, REG_72 baud ±1%, REG_43 max-wide
alone (diag8 bundle was poisoned by REG_2B changes).

## 26. TA1JS cross-check: also zero decodes (limiter identified)

Flashed stock TA1JS firmware (built from github bcanata/uv-k5-firmware-ta1js,
text 60788, ENABLE_APRS=1, AM_FIX=1) onto this radio with the external
antenna undisturbed; user enabled APRS ON in TA1JS menu; monitored UART
540 s (Dec 26 09:18): 3 AKV qAR packets on air, ZERO `APRS:`/`APRSRAW:`
lines (raw UART log empty). TA1JS RX register recipe is near-identical to
ours, so failure is not our firmware delta: the limiter is the BK4819 FSK
engine facing this digi signal at this path/SNR/deviation (best-case
~12% BER on our captures), despite TA1JS's verified results elsewhere.

Caveat: TA1JS EEPROM APRS layout (A=0x0E30/B=0x0F20, 32 B logical)
overlaps ours (A=0x0E28/B=0x0F20, 40 B with 0xA5 magic). Its SaveAPRS on
menu-accept overwrote our State[8..39] region bytes; our LoadAPRS magic
at 0x0E28 survives but callsign validation will likely fail -> defaults
(N0CALL, TX blocked safely) on next boot of our firmware. User must
re-enter Call/Loc/Cmnt after flashing clean back.

Next steps (user's choice): (a) flash clean mode7 back + re-enter
settings; (b) path improvement: aim external antenna at digi bearing
~259 deg (WSW, ~2.9 km), heights/LOS; (c) strong-signal test by carrying
radio near digi; (d) remaining firmware cells (REG_58 gain, REG_72 baud
±1%, REG_43-wide alone) — expected marginal given TA1JS parity.

## 27. OpenGD77 evidence: antenna/path exonerated; diag15 (mode4 BW100) ready

User points out a GD-77 running OpenGD77 (native FM APRS engine: software
Bell 202 demod from 8 kHz I2S RX audio, AT1846S/FTM1) decoded AKV with the
SAME external antenna (see /home/whitefalcon/gitstuff/OpenGD77,
emulator/README.md APRS sections). That proves antenna, path and AKV
signal are adequate for a proper 1200/2200 demodulator. The limiter is
the BK4819 hardware FFSK engine (no true 2200 Hz mode: 1200/1800 or
1200/2400 detectors only). Earlier "path/hardware" framing corrected:
path is fine; BK4819 FFSK slicing is the weak link (~12% BER best case).

Diag15 built: REG_58 mode 4 (1200/2400) with RX BW=100 (0x33C9, docs-
prescribed for 1200/2400; mode4 BW001 was null in controlled tests and
DeepSeek-era tests). Clean mode7 build flashed back first (radio was on
diag14). Awaiting flash + AKV capture at restored baseline; compare vs
mode7 baseline best HAM 15 / mode4-BW001 null. NOTE: after TA1JS flash,
our APRS EEPROM settings were clobbered (see §26 caveat) — user must
re-enter Call/Loc/Cmnt when on clean/diag builds (TX blocked as N0CALL
until then; RX listen unaffected).

## 28. Diag15 (mode4 BW100) result: zero syncs

Diag15 correlated run (Dec 26 09:31, external antenna): ZERO syncs and
ZERO captures in 540 s despite 5 AKV qAR packets. Mode 4 + BW100 does
not detect Bell 202 flags at all. Mode 4 fully dead in both bandwidths;
mode 7 remains best. Clean mode7 build flashed back afterwards.

## 29. BREAKTHROUGH: first UV-K5 decode + mailbox UI feature

With a proper FM-modulated Bell 202 HackRF beacon (own callsign/location,
verified by multimon-ng) looped every 15 s at gain 47 amp-off from close
range, the UV-K5 clean build decoded 4 of 5 beacons:
`APRS:5B4ANU-5 35.16N 33.38E` (UART, Dec 26 10:07:53-10:08:53). The
BK4819 engine CAN decode Bell 202 when the signal is strong and clean;
the digi at ~3 km through this path sits below its slicing threshold
(~12% BER). Earlier HackRF attempts failed on coupling/geometry and on
raw frequency-shift IQ (not true FM AFSK); the FM-subcarrier waveform
(`/tmp/opencode/gen_afsk.py`, repo `hackrf_aprs_beacon.py`) is the fix
for controlled tests. User can hear beacons but no decode in earlier
amp-on runs — amp-off gain-47 at close range was the successful recipe.

Mailbox UI implemented on clean tree (inspired by ApeX/OpenGD77-style
message UX; ApeX itself has no APRS/mail UI to copy):
- Ring storage of last 8 decoded packets in aprs.c (SRAM, newest first),
  unread counter incremented per decode.
- Status-bar mail envelope icon (BITMAP_Mail, priority below
  keylock/F/mute/light/USB) shown while unread > 0.
- New menu item RxMsg (after BEACON) showing unread/total; MENU opens
  DISPLAY_APRS_RX viewer screen (header n/total, packet wrapped 3 lines,
  UP/DN paging, EXIT back); opening viewer marks all read (icon clears).
- Build: text fits flash (bin 61176 < 61440 limit, 264 B spare);
  emulator aprs_test + smoke_test pass. Awaiting hardware flash test
  with HackRF beacon loop (icon + viewer verification by eye).

## 30. Mailbox build hardware-verified: 5 decodes, storage populated

Flashed mailbox build (bin 61176) and looped HackRF beacon
(--amp 0 --gain 47, 15 s period, 120 s): UART logged 5 decodes
`APRS:5B4ANU-5 35.16N 33.38E` at 10:18:58, 10:19:12, 10:19:27, 10:19:42,
10:19:57 (first beacon after boot missed while RX armed). Radio mailbox
therefore holds 5 unread packets; mail icon + RxMsg viewer to be
confirmed by eye (status-bar envelope, MENU -> RxMsg -> UP/DN paging).

## 36. Repeater tone check: REG_51 restore fix + 1750 assignment gap

User reports repeaters won't open. Code audit: voice TX rewrites CTCSS
every transmission (RADIO_SetTxParameters -> BK4819_SetCTCSSFrequency
writes REG_51 enable/gain per channel), and 1750 burst
(BK4819_TransmitTone) sets REG_70/71 fresh each call — both intact.
Two real issues found:
1. APRS TX zeroed REG_51 (CxCSS off) and never restored it (TA1JS saves/
   restores). Harmless for next voice TX (rewritten there) but RX CTCSS
   detection stayed off until next SetupRegisters. Fixed: save/restore
   saved_css around APRS transmit in APRS_TransmitBell202. Rebuilt
   (bin 61164, 276 B spare), emulator tests pass.
2. 1750Hz function is NOT default-bound to any side key (defaults:
   KEY_1 short=MONITOR, KEY_2 short=SCAN, longs=NONE). Users must assign
   it via F1/F2 short/long-press-action menus, or use PTT+SIDE2 during TX
   (app.c:2083, TransmitTone 1750). Likely reason 1750 repeaters don't open.
Also note: interval left at 1 min after TX verification — auto-beacon
every 60 s currently; set Intv back to 10 (or 0 while testing repeaters).

## 32. Viewer paging bug: missing LCD blit, fixed + emulator-verified

Hardware test of mailbox build: icon works, RxMsg opens (unread clears)
but UP/DN "didn't scroll". Emulator reproduction (test_viewer2.py with
screenshots) showed the LCD still displaying the MENU screen: the viewer
draw function wrote gFrameBuffer but never called ST7565_BlitFullScreen(),
so the panel never updated (paging logic itself worked invisibly).
Fix: blit at end of UI_DisplayAPRSRx. Emulator re-test with screenshots:
open shows `APRS RX 1/2` + newest packet, UP -> `2/2` + older packet,
DOWN back, EXIT -> main. Full emulator suite passes; bin 61148
(292 B spare). Awaiting hardware reflash verification.

## 33. Fixed build hardware test: 7 decodes, viewer check pending

Flashed blit-fixed mailbox build and looped HackRF beacon (amp-off,
gain 47, 120 s): UART logged 7 decodes `APRS:5B4ANU-5 35.16N 33.38E`
at 10:29:42-10:31:12 (every beacon from the second onward). Mailbox
holds 7 unread. User to confirm by eye: status-bar mail icon lit,
MENU -> RxMsg viewer stays open at `APRS RX 1/7`, UP/DN changes the
index (packet texts identical — same beacon repeated), EXIT to main.

## 34. Final state: mailbox UI verified on hardware

User confirms: mail icon appears, RxMsg viewer stays open, UP/DN paging
works. Current radio = mailbox build (clean mode7 + stall-decode fix +
idle tone re-assert + packet ring storage + status-bar mail icon +
RxMsg viewer screen). HackRF controlled-source decodes repeat reliably
(amp-off gain 47, close range); AKV digi at ~3 km remains ~12% BER best
case with no FCS pass — BK4819 FFSK engine limit (TA1JS parity, GD-77
software demod success on same antenna). UV-K5 TX beacon proven clean.
Repo additions: hackrf_aprs_beacon.py (user-runnable beacon sender),
this log, mailbox feature in tree sources. Remaining optional cells
(REG_58 gain, REG_72 baud ±1%, REG_43-wide alone) not pursued.

## 35. Radio TX verified on air + ARP settings restored via UART

TA1JS had clobbered our APRS EEPROM block (callsign read back as "5",
lat/lon zeroed). Restored remotely via runtime UART EEPROM protocol
(CMD_051B/051D after 0514 session init): wrote correct 40-byte block
(magic, ON=1, interval=1 for test, SSID=5, callsign 5B4ANU,
lat/lon 35.16175/33.38880, comment) with read-back verification.
User power-cycled; radio auto-beaconed at ~51 s and ~112 s into a
130 s RTL-SDR recording. FM demod (centre-corrected) + multimon-ng
decoded: `fm 5B4ANU-5 to APZUVK-0 via WIDE1-1,WIDE2-1` — radio TX
proven on air with final mailbox build. Spectrum centre ≈ -10.55 kHz
apparent (RTL frame), within ~0.1 kHz of the HackRF carrier: earlier
-1.18 kHz LO-error estimate was a spectrum peak-picking alias; UV-K5
frequency accuracy is fine, consistent with diag10/11 bracket results.

Radio left with: interval=1 (test), settings correct. User to set
Intv back to 10 in menu for normal service.

## 31. Viewer instant-close bug found and fixed

User hardware test: mail icon appeared, but clicking RxMsg "just cleared
the messages" — viewer never usable. Cause: MENU key *release* event
after opening the viewer routes via ProcessKeysFunctions[DISPLAY_APRS_RX]
(= MAIN_ProcessKeys) into MAIN_Key_MENU's release branch, which requests
DISPLAY_MENU and instantly replaces the viewer (unread already cleared
by APRS_OpenRxViewer). Fix: MAIN_Key_MENU returns immediately while
gScreenToDisplay == DISPLAY_APRS_RX (press/hold/release all ignored;
EXIT leaves). Rebuilt (bin 61144, 296 B spare), emulator tests pass.
Awaiting reflash + beacon-loop verification (icon -> viewer stays ->
UP/DN paging -> EXIT).

## 28. Diag15 (mode4 BW100) result: zero syncs — mode 4 fully dead

Diag15 correlated run (Dec 26 09:31, external antenna undisturbed):
ZERO syncs and ZERO captures in 540 s despite 5 AKV qAR packets on air.
Mode 4 with BW=100 does not detect Bell 202 flags at all on this radio
(mode 4 BW001 synced but bits were null). Mode 4 in both bandwidths is
dead; mode 7 (1200/1800) remains the only BK4819 RX mode that produces
recognisable bits (best HAM128 15, ~12% BER, mid-frame slips).

Exhausted cells (all no improvement over diag7/clean mode7 baseline):
mode4 BW001, mode4 BW100, display suppression, AGC fix, 4-byte sync
training, REG_43-wide+REG_2B bundle, de-emphasis off, ±1200 Hz LO
corrections (both signs). TA1JS firmware parity (§26) and OpenGD77/GD-77
success on same antenna (§27) point to the BK4819 hardware FFSK detector
(centred 1200/1800, no true 2200 Hz mode) as the limiter for this digi
signal, not firmware register choices within the tested space.

Radio left on diag15 (no syncs): flash clean mode7 back. Remaining
untested minor cells: REG_58 gain 0/1/2, REG_72 baud ±1%, REG_43-wide
alone — low prior. Practical recommendation: UV-K5 clean build for TX
beacon (proven clean on SDR), GD-77/OpenGD77 for RX decode (proven).

## 37. Spectrum integration cost measured: 6924 B, overflow remains

Enabling fagci spectrum (ENABLE_SPECTRUM=1, clean build): FLASH
overflowed by 6648 B (engine cost ~6924 B vs 276 B spare).
Trade package 1 (SMALL_BOLD=0, BIG_FREQ=0, AUDIO_BAR=0, RSSI_BAR=0;
ui/main.c att-scope guard fix included): overflow 4892 B (freed 1756 B).
Package 2 (+ VOX=0, RX_TX_TIMER=0, SLEEP=0, RESUME_STATE=0): overflow
3168 B (freed further 1724 B). Remaining known cuts (TA1JS flash-budget
magnitudes): AM_FIX ~616, SCAN_RANGES ~384, NARROWER ~192, FLASHLIGHT
~68, WIDE_RX ~64 ≈ 1.3 KB — still ~1.9 KB short of fitting spectrum.
ApeX waterfall (266-line module on their 2813-line spectrum.c) would
need even more room; ApeX themselves disabled waterfall for flash.
Options presented to user: (1) full trade + lean spectrum UI trim
(~2 KB) = spectrum in exchange for fonts/bars/VOX/timers/sleep/resume/
AM-fix/scan-ranges/narrower/flashlight/wide-RX; (2) moderate trade +
leaner spectrum trim ~3.2 KB; (3) skip spectrum (keep current build).
Makefile defaults and f4hwn.bin restored to working mailbox build
(61164 B) pending user decision. TX1750/CTCSS/APRS unaffected by all.

## 38. Cyprus map viewer + bars-to-numbers (flash-funded by SMALL_BOLD off)

Implemented per user request (map of Cyprus with packet location):
- Per-slot lat/lon + has-position mask stored alongside mailbox text.
- Viewer: position packets render simplified Cyprus outline (17-point
  polygon from Natural Earth via johan/world.geo.json, Karpas points
  added manually, scaled 120x32 px, lon 32.257-34.590E / lat
  34.555-35.690N) with 3x3 marker clamped to bounds; header overlays
  top-left sea area, packet text on pages 5-6. Non-position packets
  keep previous text layout.
- Bars-to-numbers (user idea): DisplayRSSIBar bar graph removed (numeric
  dBm/S text already printed there), UI_DisplayAudioBar prints mic level
  number instead of DrawLevelBar; DrawLevelBar marked unused (GC'd).
  Measured bars-off saving 936 B; numeric replacements claw back ~200 B.
- SMALL_BOLD disabled by default (Makefile) to fund the map: glyph data
  ~564 B freed. Map+numeric build initially overflowed by 464 B; with
  SMALL_BOLD off: bin 61296 B (144 B spare). ui/main.c att-scope guard
  fix from §37 combo work retained (BIG_FREQ still ON in this build).
- Emulator verified: aprs_test + smoke pass; viewer screenshots show
  text layout for status packet and Cyprus map+marker for position
  packet (test coords outside Cyprus clamp to edge). Awaiting flash +
  HackRF beacon hardware check (marker expected ~centre, near Nicosia).

## 38. No-loss trim hunt: no ≥1 KB dead weight found

nm --size-sort on current binary: largest text symbols are functional
(Main 8592 B, UI_DisplayMain 3136 B, UI_DisplayMenu 3084 B,
MENU_AcceptSetting 2108 B, APRS_DecodeCapture 1824 B, sprintf_ 1072 B).
No .ARM.exidx/unwind section present; no float/softfp symbols (printf
float already excluded). Fonts total ~2.9 KB (gFontBig 1316 B,
gFontSmallBold/gFontSmall 564 B each, gFont3x5 288 B, BigDigits 220 B)
— subsetting/RLE would risk glyphs for ~1 KB at best. Conclusion:
there is no ≥1 KB of functionality-free fat to reclaim; spectrum still
requires feature trades and/or a lean spectrum UI trim (~2-3 KB from
spectrum.c settings/state extras) as in §37 options (1)/(2).

## 39. Cyprus outline replaced with detailed OSM polygon (57 pts)

User: original 17-point map "looks horrible" (flattened south coast,
missing bays). Replaced with 57-point outline from geoBoundaries CYP ADM0
(OSM-derived, 19397-pt ring, Douglas-Peucker eps=0.02 deg, scaled to
120x32 with same bounds constants as marker math). Karpas peninsula,
Akamas hook, Morphou/Famagusta bays and Akrotiri bump now read
correctly in emulator screenshot. Bin 61384 B (56 B spare — flash now
essentially full; any further features need trades). Awaiting flash +
HackRF beacon hardware check (marker near Nicosia for home coords).

## 40. TX power was LOW2 everywhere: enum mismatch patched via UART

User reported very low TX power. UART EEPROM scan (214 valid records):
129 channels read OUTPUT_POWER=2. In this firmware's enum (settings.h:
USER=0, LOW1..LOW5=1..5, MID=6, HIGH=7) that is LOW2 (~21% cal scaling),
but in the stock enum CHIRP writes (LOW=0/MID=1/HIGH=2) the same byte
2 meant HIGH — channels programmed as HIGH read as LOW2 here. Global
SetPwr (0x1FF0 Data[7] hi-nibble) intact at 6 (max user). Patched every
valid record with power bits == 2 to HIGH(7) via UART EEPROM writes
(preserve BW/other bits), read-back verified per record; rescan shows
206x HIGH, remaining 0/1/3/5 untouched (USER/LOW1/LOW3/LOW5 as
programmed). Requires power-cycle to apply (channel load recomputes
TXP_CalculatedSetting at boot). Note: any channel genuinely programmed
LOW2 via the F4HWN CHIRP driver is now HIGH — re-upload via CHIRP
(F4HWN driver) if that was intended for specific channels.

## 40. Cleanup + callsign version rebrand (5B4ANU v1)

HackRF beacon loop stopped (pkill verified). Repo cleaned: removed
f4hwn_diag13/14/15.bin, ta1js.bin, APRS_RX_BUG_NOTE.md, monitor_live.log,
__pycache__. Kept: hackrf_aprs_beacon.py (user tool), this log,
emulator/ (DeepSeek's), all feature source changes.
Version rebrand per user request: AUTHOR_STRING_2=F4HWN->5B4ANU,
VERSION_STRING_2=v4.3->v1 in Makefile. Resulting strings verified in
binary: boot/packed version "5B4ANU v1", UART banner
"UV-K5 Firmware, EGZUMER+5B4ANU v1". Bin 61384 B (56 B spare),
emulator aprs_test + smoke_test pass. Awaiting flash to radio.

## 41. Screenshots + custom-map tool (user request)

- Refactored map constants in ui/ui.c into named APRS_MAP_*_UDEG defines
  and renamed CYPRUS_MAP -> APRS_MAP_POINTS so an external tool can patch
  array+bounds surgically. Rebuilt (61380 B, 60 B spare), tests pass.
- tools/make_aprs_map.py: GeoJSON (largest exterior ring) or CSV lon,lat
  -> Douglas-Peucker simplify to --max-points (default 57), scale to
  120x32, emit C snippet or --patch ui/ui.c (regex replaces array +
  4 defines). Verified in print/patch-on-copy/CSV modes against
  geoBoundaries Cyprus (56 pts, bounds from data extent).
- emulator/aprs_screenshots.py captures screenshots/ PNGs: decode
  overlay on main screen (mail icon visible in status bar), text viewer,
  and map viewer (home-coord packet: outline + marker near Nicosia).
  All verified visually.
- Docs: APRS_MAP.md (feature + tool usage + flash-budget warning +
  ODbL attribution for shipped outline); README APRS RX bullet updated
  to mention mailbox/map + link. Radio not reflashed for the refactor
  (functionally identical build); flash on request.
