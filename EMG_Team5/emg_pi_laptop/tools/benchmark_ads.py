"""ADC-only rate check: no networking, DSP, per-sample terminal or disk writes.

Run from project root: /usr/bin/python3 tools/benchmark_ads.py --model ads1015
Results are a benchmark of this path only; benchmark the full sender separately.
"""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from emgpi.ads1x15 import ACQUISITION_MODES, PACED_MODES
from emgpi.native_ads1015 import RateWindows, open_adc


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--model',choices=['ads1015','ads1115'],default='ads1015')
    p.add_argument('--rate',type=int)
    p.add_argument('--mode',choices=ACQUISITION_MODES,default='single')
    p.add_argument('--ready-line',type=int);p.add_argument('--gpiochip',default='/dev/gpiochip0')
    p.add_argument('--bus',type=int,default=1);p.add_argument('--address',type=lambda x:int(x,0),default=0x48)
    p.add_argument('--channel',type=int,default=0);p.add_argument('--full-scale',type=float,default=6.144)
    p.add_argument('--seconds',type=float,default=10);p.add_argument('--output',default='adc_benchmarks')
    a=p.parse_args()
    if not 1<=a.seconds<=60:p.error('--seconds must be 1..60')
    if a.mode in ('continuous', 'native-rdy') and a.ready_line is None:
        p.error('RDY modes require --ready-line and isolated ALERT/RDY')
    if a.mode in PACED_MODES and a.ready_line is not None:
        p.error('Paced modes use only I2C, without --ready-line')
    adc=None
    try:
        adc=open_adc(a.model,a.bus,a.address,a.channel,a.rate,a.full_scale,a.mode,a.ready_line,a.gpiochip)
        rows=[];started=time.monotonic()
        while time.monotonic()-started<a.seconds:
            s=adc.read();rows.append((s.seq,s.estimated_s,s.raw,s.volts))
        wall=time.monotonic()-started
        delta=[b[1]-x[1] for x,b in zip(rows,rows[1:])]
        stats = adc.stats()
        result=dict(model_selected=a.model,adc_bits=adc.bits,rate_setting=adc.rate,mode=a.mode,
                    i2c_configured_hz=adc.configured_i2c_hz,
                    samples=len(rows),elapsed_s=wall,wall_samples_per_s=len(rows)/wall,
                    sample_time_rate_hz=(len(rows)-1)/(rows[-1][1]-rows[0][1]) if len(rows)>1 else None,
                    median_interval_ms=1000*statistics.median(delta) if delta else None,
                    maximum_interval_ms=1000*max(delta) if delta else None,
                    adc_stats=stats,
                    note='ADC-only benchmark; not proof of full-system throughput, unique IC identity, electrical safety or clinical validation')
        if a.mode == 'native-rdy':
            windows = RateWindows()
            for row in rows:
                windows.observe(round(row[1]*1e6))
            result.update(windows.summary(stats))
        folder=Path(a.output)/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ');folder.mkdir(parents=True)
        (folder/'summary.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        with (folder/'raw.csv').open('w',newline='',encoding='utf-8') as f:
            w=csv.writer(f);w.writerow(['seq','t_s','raw_adc','input_v']);w.writerows(rows)
        print(json.dumps(result,indent=2));print('SAVED',folder)
        return 0
    except Exception as exc:
        print(type(exc).__name__+': '+str(exc),file=sys.stderr);return 2
    finally:
        if adc is not None:adc.close()


if __name__=='__main__':raise SystemExit(main())
