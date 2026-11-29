"""Summarize Biceps Muscular Failure sEMG v1 (CC BY 4.0) in fixed hold windows."""
import argparse
from collections import defaultdict
from pathlib import Path
import io
import json
import sys
from zipfile import ZipFile

import numpy as np
from scipy.signal import resample_poly

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from emgpi.dsp import CausalFilter
from emgweb.signal_report import (BMFD, PACED_REFERENCE_DSP, PACED_SPECTRUM_BAND,
                                  REFERENCE_NOTCHES, spectrum_change)
from emgweb.capture import sha256

SOURCE_SHA256 = 'a6d5ad93a75edffa353426cd514b84db36f6523e84428bcdecc53d05f6cefe4d'
SOURCE_URL = 'https://doi.org/10.17632/5mhj643jtf.1'
SOURCE_RATE = 2000


def split_by_side():
    return {'left': defaultdict(list), 'right': defaultdict(list)}


def summarize(groups):
    result = {}
    for side, participants in groups.items():
        q1, mid, q3 = np.percentile([np.median(trials) for trials in participants.values()], (25, 50, 75))
        result[side] = dict(participants=len(participants), trials=sum(map(len, participants.values())),
                            q1_pct=round(float(q1), 3), median_pct=round(float(mid), 3), q3_pct=round(float(q3), 3))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path, help='Original BMFD_data.zip from ' + SOURCE_URL)
    args = parser.parse_args()
    if sha256(args.archive) != SOURCE_SHA256:
        parser.error('ZIP checksum differs from the published BMFD v1 archive.')
    groups = split_by_side()
    paced = {notch: split_by_side() for notch in REFERENCE_NOTCHES}
    fs = int(PACED_REFERENCE_DSP['fs_hz'])
    with ZipFile(args.archive) as archive:
        for entry in archive.namelist():
            if not entry.endswith('.csv'):
                continue
            person, side, _ = entry.split('/')
            side = side.lower()
            with archive.open(entry) as raw:
                values = np.loadtxt(io.TextIOWrapper(raw), delimiter=',', skiprows=1, max_rows=10*SOURCE_RATE)
            time = values[:, 0] - values[0, 0]
            findings = spectrum_change(time, values[:, 1], SOURCE_RATE)
            if findings:
                groups[side][person].append(findings['percent'])
            if not np.allclose(time, np.arange(len(time))/SOURCE_RATE, atol=1e-5, rtol=0):
                continue
            narrow = resample_poly(values[:, 1], fs, SOURCE_RATE)
            grid = np.arange(len(narrow))/fs
            for notch, reference in paced.items():
                filt = CausalFilter(dict(PACED_REFERENCE_DSP, bias_v=0., notch_hz=notch))
                findings = spectrum_change(grid, filt.process(narrow), fs, PACED_SPECTRUM_BAND)
                if findings:
                    reference[side][person].append(findings['percent'])
    info = dict(title='Biceps Muscular Failure sEMG Dataset v1', doi_url=SOURCE_URL,
                authors='L. Garofalo, S. Defauw, G. Calcagno, G. Fiorilli, A. Di Cagno',
                license='CC BY 4.0', archive_sha256=SOURCE_SHA256, original_rate_hz=2000,
                cohort='12 male adults with resistance training experience',
                protocol='Isometric elbow hold at 90 degrees and 50% MVIC',
                statistic=('Welch median frequency 30–180 Hz excluding ±2 Hz around 50/60 Hz. '
                           'Percentage change from 1–3 s to 7–9 s. Median per participant and side, then quartiles across participants.'),
                sides=summarize(groups),
                paced_reference=dict(
                    dsp=PACED_REFERENCE_DSP, spectral_band_hz=PACED_SPECTRUM_BAND,
                    preprocessing='Polyphase anti-alias resampling, then the app bandpass and selected notch.',
                    notch={str(notch) if notch else 'off': summarize(reference)
                           for notch, reference in paced.items()}))
    BMFD.parent.mkdir(parents=True, exist_ok=True)
    BMFD.write_text(json.dumps(info, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(info['paced_reference']))


if __name__ == '__main__':
    main()
