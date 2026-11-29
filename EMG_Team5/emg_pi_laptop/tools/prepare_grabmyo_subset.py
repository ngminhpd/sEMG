"""Reproduce the GRABMyo F1 subset from the included original WFDB files.

No network or extra WFDB package: checks this source's format-16 headers and
checksums, then converts the F1 channel to physical volts. Not a general WFDB reader.
"""
from pathlib import Path
import csv,hashlib,json,re
import numpy as np
from scipy.signal import resample_poly


def read_f1(header):
    lines=Path(header).read_text().splitlines()
    record,nsig,fs,n=lines[0].split()[:4]
    nsig,n,fs=int(nsig),int(n),float(fs)
    signal_lines=lines[1:nsig+1]
    assert len(signal_lines)==nsig and fs==2048
    raw=np.fromfile(Path(header).with_suffix('.dat'),dtype='<i2')
    assert raw.size==nsig*n
    raw=raw.reshape(n,nsig)
    for col,line in enumerate(signal_lines):
        fields=line.split()
        assert fields[1]=='16'
        assert int(raw[0,col])==int(fields[5])
        assert int(np.sum(raw[:,col],dtype=np.int64))%65536==int(fields[6])%65536
    fields=signal_lines[0].split()
    match=re.fullmatch(r'([^()]+)\(([^()]+)\)/(.*)',fields[2])
    assert match and match.group(3)=='mV' and fields[-1]=='F1'
    gain,baseline=float(match.group(1)),float(match.group(2))
    values_v=(raw[:,0].astype(float)-baseline)/gain/1000
    return values_v,dict(record=record,channel='F1',channel_index_zero_based=0,
                         fs_hz=fs,original_samples=n,adc_gain_counts_per_mV=gain,
                         baseline_counts=baseline,physical_original_unit='mV')


def prepare(root=None):
    root=Path(root) if root else Path(__file__).resolve().parents[1]
    directory=root/'datasets';original=directory/'grabmyo_original'
    csv_path=directory/'grabmyo_hand_demo.csv'
    recipe=[(17,1,'rest'),(16,1,'hand_close'),(17,2,'rest'),(16,2,'hand_close')]
    source_base='https://physionet.org/files/grabmyo/1.1.0/Session1/session1_participant1/'
    segments=[];rows=[]
    for index,(gesture,trial,label) in enumerate(recipe):
        name=f'session1_participant1_gesture{gesture}_trial{trial}'
        values,info=read_f1(original/(name+'.hea'))
        resampled=resample_poly(values,325,2048,window=('kaiser',5.0),padtype='constant')
        assert len(resampled)==1625 and np.all(np.isfinite(resampled))
        start=index*6.0
        for i,value in enumerate(resampled):rows.append((f'{start+i/325:.12f}',f'{value:.17g}',label))
        info.update(reference_label=label,gesture_id=gesture,trial=trial,
                    timeline_start_s=start,timeline_end_exclusive_s=start+5,
                    original_url=source_base+name+'.dat',
                    original_dat_sha256=hashlib.sha256((original/(name+'.dat')).read_bytes()).hexdigest(),
                    original_hea_sha256=hashlib.sha256((original/(name+'.hea')).read_bytes()).hexdigest())
        segments.append(info)
    with csv_path.open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(['time_s','signal_v','reference_label']);w.writerows(rows)
    meta=dict(schema=1,kind='public_emg_replay',dataset='GRABMyo',dataset_version='1.1.0',
              dataset_url='https://physionet.org/content/grabmyo/1.1.0/',doi='10.13026/89dm-f662',
              paper_doi='10.1038/s41597-022-01836-y',license='CC BY 4.0',
              subject='participant1',session=1,channel='F1',original_fs_hz=2048,replay_fs_hz=325,
              signal_unit='V',resampling=dict(method='scipy.signal.resample_poly',up=325,down=2048,
              window=['kaiser',5.0],padtype='constant',offline=True),gain_applied=1,
              normalization='none',synthetic_added_noise=False,splice_gap_s=1.0,segments=segments,
              samples=len(rows),csv_sha256=hashlib.sha256(csv_path.read_bytes()).hexdigest(),
              description='Four real five-second F1 clips assembled as rest/hand_close/rest/hand_close. One-second artificial splice gaps force DSP resets. Software validation, not PCB/ADC or live latency measurement.')
    csv_path.with_suffix('.json').write_text(json.dumps(meta,indent=2)+'\n')
    print(json.dumps({'csv':str(csv_path),'samples':len(rows),'source_fs':2048,'replay_fs':325,'sha256':meta['csv_sha256']},indent=2))
    return meta


if __name__=='__main__':prepare()
