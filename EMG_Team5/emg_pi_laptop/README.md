# EMG Pi + Laptop 2.2.0

- **Pi 3B+:** `bash install_pi.sh`, then `bash run_pi.sh --source demo`.
- **Windows laptop:** Python 3.10–3.14 x64, run `install_laptop_windows.bat` once,
  then `run_laptop_windows.bat`. Start with **Demo tại laptop**.
- **Network:** SSH local forwarding from laptop port8766 to Pi localhost8766.
- **Actual ADC:** select ADS1015 or ADS1115 explicitly.
- **3300 SPS:** ADS1015 continuous + isolated ALERT/RDY, fast-enough I2C and measured timing; no physical throughput guarantee.
- **Live activity:** calibrated RMS thresholds, hysteresis, debounce, signal-quality gates; not gesture recognition.

Native Qt GUI targets40/50FPS, with X/Y zoom, pan, hold, two cursors, CSV replay,
rest/reference/task measurement, independent raw journals and pinned Pi comparison.
No browser or VNC is required to render the GUI. Pi never loads Qt/NumPy.

This is a research prototype. Relative EMG activity is not recovery percentage,
force, bone healing, or an autonomous treatment recommendation. The public
GRABMyo subset is forearm data for software validation; attribution, source files
and dataset license are in `datasets/`.

New instrument view: 10-second default time window, fixed Y scales, lightweight
10×8 grid, multi-select signal list (pre-DSP voltage, ADC codes, bias-removed,
filtered EMG, RMS), LIVE/HOLD and optional auto-hold at task completion (off by default).
Pi default stdout is a scrolling table with every committed sample, printed
in batches outside the ADC reader. Use `--display status` for compact status.
