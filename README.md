# PCB Design for sEMG Acquisition with Raspberry Pi and Web-Based Analysis

Course Project — **Biomedical Electronics**  
Faculty of Electronics and Telecommunications (`FETEL`), University of Science, Vietnam National University HCMC (`HCMUS`) — Class `23DTV_CLC3`.

This project develops an end-to-end **single-channel surface electromyography (sEMG) acquisition prototype**, spanning custom analog PCB design, isolated digitization, embedded data logging, workstation DSP, and local web-based visualization. The analog front end combines an `AD623ANZ` instrumentation amplifier with a Driven Right Leg (DRL) feedback branch, active bandpass filtering, and an `ADS1015` 12-bit ADC connected to a **Raspberry Pi** through an `ISO1540DR` I²C isolator. Samples are streamed over SSH/TCP to a laptop for digital filtering, RMS envelope extraction, activation segmentation, and interactive review in a **local web interface**.

## Team Members

| # | Student ID | Full Name |
|---:|---|---|
| 1 | `23207010` | Nguyễn Hồng Minh |
| 2 | `23207006` | Nguyễn Hoàng Khang |
| 3 | `23207016` | Nguyễn Minh Quân |
| 4 | `23207042` | Huỳnh Tấn Đạt |

---

## System Architecture

The system is organized into two cascaded stages: **analog signal conditioning** and **digitization, transport, and software analysis**.

![sEMG acquisition and processing chain](docs/images/system-architecture.png)

*Figure 1. End-to-end sEMG acquisition and processing architecture.*

1. **Surface Electrodes (`RA`, `LA`, `LL`) → J4:** Capture the differential sEMG signal along the muscle fibers and connect the DRL feedback electrode.
2. **Differential Amplifier (`AD623ANZ`, U1) & DRL (`MCP6004`, U3A/U3D):** Amplify µV–mV muscle potentials while actively opposing common-mode interference.
3. **Analog Band-Pass Filtering (`MCP6004`, U2):**
   - Fourth-order MFB low-pass filter (`U2B`, `U2C`): nominal cutoff `f_c ≈ 448.3 Hz`.
   - Second-order MFB high-pass filter (`U2D`): nominal cutoff `f_c ≈ 20.18 Hz`, removing DC offset and baseline wander.
   - Output inverting amplifier (`U2A`): gain `−5 V/V`, swinging around `V_ref = 2.5 V` (`AD8031ARZ`, U4A).
4. **Digitization & I²C Isolation (`ADS1015` + `ISO1540DR`, U5):** 12-bit ADC connected via header `J1`, with galvanic isolation between the analog domain (`+5 V / GND`) and the Raspberry Pi domain (`VCC2 / GND2`) at `J3`.
5. **Raspberry Pi → Laptop → Local Web App:** The Raspberry Pi timestamps each sample (`CLOCK_MONOTONIC`), logs raw records to SQLite WAL, and streams `CRC-32`-verified frames over SSH/TCP to the workstation for DSP and browser visualization.

---

## Hardware & PCB Design

### Analog Signal Conditioning Schematic (After Gain Adjustment)

During initial oscilloscope tests with `R9 = R11 = 240 Ω` (`R_G = 480 Ω`, overall nominal gain `≈ 1,046.67 V/V`), strong muscle contractions clipped near the 0 V and 5 V rails. Replacing `R9` and `R11` with `510 Ω` (`R_G = 1,020 Ω`) reduced the `AD623` gain to `≈ 99.04 V/V` and the nominal overall passband gain to `≈ 495.20 V/V`, providing sufficient headroom for the ADC input range.

![sEMG acquisition circuit after gain adjustment](docs/images/analog-schematic.png)

*Figure 2. Analog conditioning schematic after adjusting R9 = R11 = 510 Ω.*

### Key Hardware Specifications

| Subsystem | Components / Specifications |
|---|---|
| Instrumentation Amplifier (INA) | `AD623ANZ` (`±5 V` supply), `R9 = R11 = 510 Ω`, `G_INA ≈ 99.04 V/V` |
| Filtering, Output Amp & DRL | `MCP6004-I/SL` × 2 (single `+5 V / GND` supply) |
| Analog Filter Bandwidth | 2nd-order HPF `f_c ≈ 20.18 Hz` — 4th-order LPF `f_c ≈ 448.3 Hz` |
| Overall Nominal Passband Gain | `≈ 495.20 V/V` (adjusted), biased around `V_ref = 2.5 V` |
| Power Supply & Reference | `LM7805CT` (`+5 V`), `LT1054` + `LM7905CT` (`−5 V`), `AD8031ARZ` (`2.5 V`) |
| ADC & Digital Isolation | `ADS1015` module (12-bit, I²C) + `ISO1540DR` SDA/SCL isolator |

### Two-Layer PCB Layout and 3D Assembly Model

All Altium Designer source files (`Sheet1–3.SchDoc`, `PCB1.PcbDoc`), Gerber files, DRC reports, and BOM files are available in [`hardware/`](hardware/).

| Top & Bottom Copper Layers (Altium) | 3D Models of Both PCB Sides |
|---|---|
| ![Top and bottom PCB copper layers](docs/images/pcb-layout.png) | ![3D models of both PCB sides](docs/images/pcb-3d.png) |

---

## Acquisition, DSP, and Local Web Software

The software stack resides in [`EMG_Team5/emg_pi_laptop/`](EMG_Team5/emg_pi_laptop/) and is split into three layers:

- **Raspberry Pi Acquisition & Storage** (`emgpi/ads1x15.py`, `emgnet/pi.py`, `emgnet/archive.py`): communicates with the `ADS1015`/`ADS1115` over I²C, applies microsecond monotonic timestamps, persists raw samples to SQLite in `WAL` mode, and streams `CRC-32`-checked binary frames over an `SSH/TCP` tunnel with `committed-v1` historical backfill after disconnects.
- **Workstation DSP Pipeline** (`emgpi/dsp.py`, `emgpi/pipeline.py`, `emgpi/activity.py`): estimates the effective sampling rate, applies causal elliptic source anti-aliasing before gap-aware uniform-grid resampling (250 samples/s in the four-wire ADS1015 session), subtracts the `2.5 V` bias, runs a 4th-order Butterworth band-pass filter and optional `50/60 Hz` IIR notch filter (`Q = 30`), computes a `100 ms` sliding RMS envelope and time-domain features (`RMS`, `MAV`, `WL`, `ZC`, `SSC`), and performs adaptive `MAD` + hysteresis rest/contraction segmentation.
- **Local Web Application** (`emgweb/server.py`, `emgweb/capture.py`, `emgweb/local_engine.py`): asynchronous `aiohttp` server bound to `127.0.0.1` featuring synchronized waveform plots with A/B cursors, rule-based session assessment, public reference dataset comparisons (`BMFD`, `GRABMyo`, `SWIFTIES`, `NHANES`), baseline session tracking, and optional grammar-constrained local Qwen3-1.7B (`llama.cpp`) presentation support.

### Quick Start

1. **On Raspberry Pi:**
   ```bash
   cd EMG_Team5/emg_pi_laptop
   bash install_pi.sh
   bash run_pi.sh --source demo
   ```
   *(Replace `--source demo` with the `ADS1015`/`ADS1115` hardware source when connected to the PCB.)*

2. **On Windows Laptop (Local Web Interface):**
   ```bat
   cd EMG_Team5\emg_pi_laptop
   run_web_windows.bat
   ```
   For the native Qt desktop GUI, run `install_laptop_windows.bat` once and then launch `run_laptop_windows.bat`.

---

## Testing & Validation Results

### 1. Oscilloscope Verification at the PCB Output

![Oscilloscope signal during rest and contraction](docs/images/oscilloscope-rest-contraction.png)

*Figure 3. PCB analog output on the oscilloscope showing two contraction bursts separated by resting baseline.*

### 2. Left Biceps Acquisition via Raspberry Pi and Local Web Interface

Validation was conducted on the **left biceps** (seated static elbow hold, **three sustained contractions** separated by rest) using the gain-adjusted PCB (`R9 = R11 = 510 Ω`) and `ADS1015`.

![Web display of sEMG during three sustained contractions and rest periods](docs/images/web-waveforms.png)

*Figure 4. Local web interface displaying pre-filter ADC voltage, filtered sEMG, full-wave rectified signal, and 100 ms RMS envelope across three sustained contractions.*

| Session Metric | Measured Result |
|---|---|
| Displayed acquisition rate | `1,590.86 samples/s` (resampled uniformly at `250 samples/s`, `20–100 Hz` band-pass, `50 Hz` notch) |
| ADC input voltage range | `1.00 V – 4.24 V` (no clipping observed) |
| Resting RMS baseline | `52.10 mV` |
| Mean contraction RMS | `164.87 mV` (**`3.16×`** resting level) |
| Activation threshold | `101.04 mV` — **`3/3` holds** sustained above threshold |
| Peak RMS / hold duration (Hold 1 / 2 / 3) | `311.41 mV` (`14.07 s`) / `349.47 mV` (`13.78 s`) / `485.75 mV` (`14.57 s`) |
| Median frequency shift (30–90 Hz) | `−0.79%` (within the BMFD same-side IQR of `−2.5%` to `+0.4%`, median `−0.9%`) |

![Left biceps measurement results on the web interface](docs/images/web-results.png)

*Figure 5. Session summary and per-hold activation metrics on the local web interface.*

![Web comparison with BMFD reference group and initial session](docs/images/web-comparison.png)

*Figure 6. Comparison against the BMFD reference group and the initial baseline session under identical test conditions.*

> **Safety & Clinical Scope Notice:** This hardware/software prototype is intended strictly for educational and research purposes. It has not undergone `IEC 60601-1` medical electrical safety certification. Relative sEMG metrics support muscle activation monitoring and cannot be used for independent clinical diagnosis, absolute force estimation without MVC normalization, or assessment of bone healing.

---

## Repository Structure

```text
sEMG/
├── hardware/                 # Altium schematics, 2-layer PCB, Gerber, DRC, BOM, PDF
├── EMG_Team5/
│   └── emg_pi_laptop/        # Raspberry Pi daemon, DSP pipeline, Qt & Web UI, reference datasets
├── docs/
│   └── images/               # Architecture diagram, schematic, PCB 2D/3D, oscilloscope & web captures
├── Document                  # Additional study links
└── README.md
```

---

## References

| Category | Reference | Year | Content and Application |
|---|---|---|---|
| **1. EMG Fundamentals** | [Analysis and Biophysics of Surface EMG for Physiotherapists and Kinesiologists](https://www.frontiersin.org/journals/neurology/articles/10.3389/fneur.2020.576729/full) | 2020 | Origin of sEMG, acquisition, amplitude, spectrum, and influencing factors. Used as theoretical background. |
| **1. EMG Fundamentals** | [CEDE — Amplitude normalization matrix](https://pubmed.ncbi.nlm.nih.gov/32569878/) | 2020 | EMG amplitude normalization methods for comparing across trials, postures, and sessions. |
| **2. Hardware & PCB** | [A new design of an electromyography sensor for movement detection in human-machine interaction systems](https://journals.sagepub.com/doi/full/10.1177/16878132251338446) | 2025 | Four-channel EMG sensor design covering amplification, analog filtering, DRL, and two-layer PCB layout. Referenced for schematic design and hardware verification. |
| **3. Signal Processing** | [Filtering the surface EMG signal: Movement artifact and baseline noise contamination — PDF](https://www.bu.edu/nmrc/files/2010/06/103.pdf) | 2010 | Analysis of motion artifact, baseline noise, and filter effects on sEMG signals. |
| **3. Signal Processing** | [Continuous wavelet transform-based analysis of shoulder muscle fatigue during dynamic abduction: a surface electromyography study](https://www.frontiersin.org/journals/bioengineering-and-biotechnology/articles/10.3389/fbioe.2026.1855236/full) | 2026 | Preprocessing, windowing, CWT, median frequency, and FFT comparisons for fatigue-related spectral shifts during shoulder abduction. |
| **4. Static & Dynamic Tasks** | [A Real-Time Algorithm to Estimate Shoulder Muscle Fatigue Based on Surface EMG Signal For Static and Dynamic Upper Limb Tasks](https://pubmed.ncbi.nlm.nih.gov/34891249/) | 2021 | Real-time shoulder muscle fatigue estimation in static and dynamic upper-limb tasks. Referenced for dual-mode measurement design. |
| **4. Static & Dynamic Tasks** | [EMG-based evaluation of relationship between muscle activity, joint kinematics, and joint torque in an upper limb exoskeleton supporting range of motion exercises](https://link.springer.com/article/10.1007/s44430-026-00045-1) | 2026 | Relationship between muscle activity, joint angle, and load. Referenced for controlling test conditions during movement EMG comparisons. |
| **5. AI & Movement Assessment** | [A Biosignal-Driven Wearable System Integrating Surface Electromyography and Kinematics for Interpretable Upper-Limb Assessment](https://www.mdpi.com/2079-6374/16/10/590) | 2026 | Combines EMG envelope, IMU, and force sensing; uses CNN gesture recognition and DTW to identify deviations from reference trajectories. |
| **5. AI & Movement Assessment** | [Machine learning-based prediction of individualized musculoskeletal responses during shoulder exercises using surface electromyography](https://link.springer.com/article/10.1186/s12891-026-10200-9) | 2026 | Machine-learning prediction of biomechanical responses during shoulder exercises from sEMG. Referenced for defining AI outputs and reference measurements. |
| **6. Public Datasets** | [A dataset for fatigue estimation during shoulder internal and external rotation movements using wearables](https://www.nature.com/articles/s41597-024-03254-8) | 2024 | Wearable sEMG dataset for shoulder internal/external rotation fatigue. Used for DSP prototyping and algorithm testing prior to PCB completion. |

> **Notes**
>
> - **sEMG:** surface electromyography; **IMU:** inertial measurement unit; **DRL:** driven right leg common-mode feedback circuit.
> - **CWT:** continuous wavelet transform; **FFT:** fast Fourier transform; **DTW:** dynamic time warping for aligning and comparing time-series signals.
> - **Static vs. Dynamic:** Static recordings must distinguish full relaxation from sustained isometric contraction; dynamic recordings capture EMG during active motion.
> - The referenced PCB paper uses **AD620 + TL074** with a different power architecture; when implementing with **AD623 + MCP6004**, gain, filter cutoffs, and operating voltage rails must be recalculated accordingly.
> - The **100 Hz** data in the 2026 *Biosensors* paper represents EMG envelope data and should not be used as a raw sEMG sampling rate for spectral analysis.
> - Studies on healthy subjects and fatigue metrics alone are insufficient to determine post-surgical recovery or bone healing status.
> - Public datasets aid software development and validation, while self-acquired data is required to validate the physical PCB and complete system.
