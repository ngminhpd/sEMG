"""Native laptop UI: PySide6/PyQtGraph, 40/50 FPS target, independent receiver/DSP."""
import argparse
from collections import deque
import json
import math
from pathlib import Path
import sys
import time

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg
import pyqtgraph.exporters

from .worker import Worker
from . import __version__
from .scope import ScopeView, TRACE_INFO, series, trace_unit, fit_y, display_peaks
from .instrument_ui import build_ui

pg.setConfigOptions(antialias=False,useOpenGL=False,background='#111820',foreground='#b9c6d3')


class Window(QtWidgets.QMainWindow):
    MODES={'Demo tại laptop':'demo','Demo qua Pi':'pi_demo','Đo thật · ADS1015 qua Pi':'ads1015','Đo thật · ADS1115 qua Pi':'ads1115','Phát CSV / GRABMyo':'file'}
    def __init__(self,output='laptop_data',fps=50):
        super().__init__();self.setWindowTitle('EMG · Pi + Laptop | '+__version__)
        self.resize(1440,900);self.setMinimumSize(1100,700)
        self.output=output;self.worker=None;self.last_worker=None;self.file_path=None;self.state={};self._session_id=None
        self.follow=True;self.auto_cursors=True;self.cursor_t={'A':0.,'B':0.};self.active_cursor='A'
        self.closing=False;self.paint_times=deque(maxlen=120);self.last_numbers=0;self.last_inspect=0
        self.display_anchor=None;self.arrival_anchor=None;self.display_end=None;self.cursor_field='emg'
        self._curve_key=None;self._first_plot=True;self.frozen_cache=None;self.last_plot_rows=None;self._message='Chọn Demo tại laptop để thử trước, chưa cần ADC.'
        self.context_fields={};self.metrics={};self.metric_titles={};self.metric_units={};self.lines={};self.curves={};self.plots={}
        self.trace_panels={};self.trace_names={};self.trace_scales={};self.window_seconds=10.;self.y_initialized=set();self.last_result_id=None
        self.trace_units={k:v[1] for k,v in TRACE_INFO.items()};self.trace_clipped={k:False for k in TRACE_INFO}
        self._build(fps)
        self.timer=QtCore.QTimer(self);self.timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.tick);self.timer.start(round(1000/fps))
    def label(self,text='',size=10,bold=False):
        label=QtWidgets.QLabel(text);font=label.font();font.setPointSize(size);font.setBold(bold);label.setFont(font);return label
    def button(self,text,callback,primary=False):
        b=QtWidgets.QPushButton(text);b.clicked.connect(callback)
        if primary:b.setProperty('primary',True)
        return b
    def _build(self,fps):
        build_ui(self,fps)
        self.show_view_state()
    def context(self):return {k:e.text() for k,e in self.context_fields.items()}
    def message(self,text):self._message=str(text);self.banner.setText(self._message)
    def cmd(self,kind,**args):
        try:
            if not self.worker:raise ValueError('Bắt đầu nguồn trước')
            self.worker.command(kind,**args)
        except Exception as exc:self.message(str(exc))
    def mode_changed(self):
        mode=self.MODES[self.mode.currentText()];remote=mode in ('ads1015','ads1115','pi_demo')
        self.host.setEnabled(remote);self.port.setEnabled(remote);self.host.setVisible(remote);self.port.setVisible(remote);self.file_realtime.setVisible(mode=='file');self.file_btn.setEnabled(mode=='file')
        if mode in ('ads1015','ads1115'):
            for key in ('task','muscle','posture'):self.context_fields[key].clear()
            self.message('Đo thật: khởi động sender '+mode.upper()+' đúng loại IC trên Pi và SSH tunnel. Lấy mức nghỉ trước khi nhận biết hoạt động.')
        elif mode=='pi_demo':self.message('Demo qua Pi: sender phải chạy --source demo; có thể đối chiếu raw giữa hai máy.')
        elif mode=='file':self.message('Chọn raw.csv kèm metadata.json hoặc dữ liệu GRABMyo kèm sidecar JSON.')
        else:
            for key,value in [('task','Nhiệm vụ demo'),('muscle','Kênh mô phỏng'),('posture','Điều kiện mẫu')]:self.context_fields[key].setText(value)
            self.message('Demo tại laptop: không mở ADC, không có bản ghi Pi để đối chiếu.')
    def choose_file(self):
        p,_=QtWidgets.QFileDialog.getOpenFileName(self,'Chọn raw.csv hoặc GRABMyo',str(Path(__file__).resolve().parents[1]/'datasets'),'CSV (*.csv)')
        if p:self.file_path=p;self.message('Đã chọn '+p)
    def start_stop(self):
        if self.worker and not self.worker.recording_done.is_set():
            self.worker.request_stop();self.message('Đang dừng phiên laptop và xuất dữ liệu. Pi vẫn ghi độc lập nếu đang chạy sender.');return
        if self.worker:self.worker.terminate();self.last_worker=self.worker
        mode=self.MODES[self.mode.currentText()]
        if mode=='file' and not self.file_path:self.choose_file()
        if mode=='file' and not self.file_path:return
        for curve in self.curves.values():curve.setData([],[])
        for value in self.metrics.values():value.setText('—')
        self.cursor_text.setText('A: —\nB: —\nΔt: — | Δy: —');self.pin_text.setText('Chưa có đối chiếu trong phiên mới')
        self.last_plot_rows=None
        self.worker=Worker(mode,self.output,self.host.text().strip(),self.port.value(),self.file_path,file_realtime=self.file_realtime.isChecked(),notch=[None,50,60][self.notch.currentIndex()])
        self.state={};self._curve_key=None;self._first_plot=True;self.frozen_cache=None;self.follow=True;self.auto_cursors=True;self.display_anchor=None;self.display_end=None;self.y_initialized.clear();self.last_result_id=None
        self.show_view_state()
        self.worker.start();self.message('Đang mở nguồn; chờ đo tốc độ lấy mẫu và khởi động DSP…')
    def begin(self,phase):
        self.live_view();self.cmd('begin',phase=phase,seconds=self.seconds.value(),context=self.context())
    def toggle_raw(self,on):
        self.channel_actions['raw'].setChecked(on)
    def toggle_channel(self,key,on):
        if not on and not any(action.isChecked() for action in self.channel_actions.values()):
            action=self.channel_actions[key];action.blockSignals(True);action.setChecked(True);action.blockSignals(False)
            self.message('Giữ ít nhất một tín hiệu trong danh sách.');return
        self.trace_panels[key].setVisible(on);self._curve_key=None
        enabled=[name for name,action in self.channel_actions.items() if action.isChecked()]
        height=max(1,self.splitter.height()//len(enabled))
        self.splitter.setSizes([height if name in enabled else 0 for name in TRACE_INFO])
        for name,plot in self.plots.items():plot.showAxis('bottom',name==enabled[-1])
        self.channel_btn.setText(f'Tín hiệu ({sum(a.isChecked() for a in self.channel_actions.values())}) ▾')
    def toggle_grid(self,on):
        for plot in self.plots.values():plot.grid_enabled=on;plot.viewport().update()
    def hold_view(self):
        if self.follow:
            lo,hi=self.plots['emg'].viewRange()[0]
            rows=self.last_plot_rows
            if rows is not None and len(rows):
                valid=rows[rows[:,5]>0]
                if len(valid):lo=max(lo,float(valid[0,0]));hi=min(hi,float(valid[-1,0]))
            if hi>lo:
                self._set_cursor('A',lo+(hi-lo)*.3);self._set_cursor('B',lo+(hi-lo)*.7)
        self.follow=False;self.auto_cursors=False;self.show_view_state()
        self.inspect()
    def live_view(self):
        self.follow=True;self.auto_cursors=True;self.frozen_cache=None;self.show_view_state()
        self.cursor_line.setText('LIVE · Nhấn HOLD để giữ hình, zoom và đọc con trỏ A/B.');self.cursor_text.setText('Nhấn HOLD để đọc mẫu trên khung đang xem.')
    def show_view_state(self):
        self.live_btn.setChecked(self.follow);self.hold_btn.setChecked(not self.follow)
        span=self.plots['emg'].viewRange()[0];width=max(.001,span[1]-span[0])
        match=next((i for i in range(self.time_combo.count()) if math.isclose(float(self.time_combo.itemData(i)),width,rel_tol=1e-7,abs_tol=1e-8)),-1)
        self.time_combo.blockSignals(True);self.time_combo.setPlaceholderText(f'{width:.3g} s');self.time_combo.setCurrentIndex(match);self.time_combo.blockSignals(False)
        division=f'{width*100:.4g} ms/div' if width<10 else f'{width/10:.4g} s/div'
        can_capture=bool(self.worker and not self.worker.recording_done.is_set() and not self.worker.stop.is_set() and not self.worker.ended and not self.state.get('error'))
        recording=can_capture and bool(self.state.get('connected'))
        mode=('LIVE' if recording else 'CHỜ NGUỒN') if self.follow else 'HOLD · vẫn thu/ghi' if recording else 'HOLD · chờ kết nối' if can_capture else 'HOLD · phiên đã dừng'
        self.view_label.setText(f'{mode}  |  {division}')
        self.view_label.setStyleSheet('color:'+('#ee9b8c' if self.state.get('error') else '#a6d7c4' if self.follow else '#edc16d'))
        for lines in self.lines.values():
            for line in lines.values():line.setVisible(not self.follow)
    def set_x_range(self,lo,hi):
        for key,plot in self.plots.items():
            if key!='emg' and not self.channel_actions[key].isChecked():continue
            current=plot.viewRange()[0]
            if abs(current[0]-lo)>1e-8 or abs(current[1]-hi)>1e-8:plot.setXRange(lo,hi,padding=0)
    def time_changed(self,index):
        if index<0:return
        self.window_seconds=float(self.time_combo.itemData(index))
        old=self.plots['emg'].viewRange()[0]
        latest=self.display_end if self.display_end is not None else old[1]
        center=latest-self.window_seconds/2 if self.follow else self.zoom_center()
        self.set_x_range(center-self.window_seconds/2,center+self.window_seconds/2)
        self._curve_key=None;self.show_view_state()
    def manual_range(self,mask,key='emg'):
        if len(mask)>1 and mask[1]:
            self.auto_y.setChecked(False);self.y_initialized.add(key)
            self.scale_trace.setCurrentIndex(self.scale_trace.findData(key));self.scale_target_changed()
        self.hold_view();lo,hi=self.plots[key].viewRange()[0];self.set_x_range(lo,hi);self._curve_key=None
    def zoom(self,factor):
        self.hold_view();lo,hi=self.plots['emg'].viewRange()[0]
        center=self.zoom_center();span=max(.005,min(120,(hi-lo)*factor))
        self.set_x_range(center-span/2,center+span/2);self._curve_key=None;self.show_view_state()
    def zoom_center(self):
        lo,hi=self.plots['emg'].viewRange()[0];center=(lo+hi)/2
        rows=self.last_plot_rows
        if rows is not None and len(rows) and not rows[0,0]<=center<=rows[-1,0]:center=(rows[0,0]+rows[-1,0])/2
        return float(center)
    def zoom_cursors(self):
        a,b=sorted(self.cursor_t.values())
        if b-a<.005:self.message('Đặt hai con trỏ cách nhau ít nhất 5 ms');return
        self.hold_view();pad=(b-a)*.08;self.set_x_range(a-pad,b+pad);self._curve_key=None;self.show_view_state()
    def reset_view(self):
        self.time_combo.setCurrentIndex(4);self.window_seconds=10.;self.live_view()
        latest=self.display_end if self.display_end is not None else 0
        self.set_x_range(latest-10,latest);self._curve_key=None
    def scale_target_changed(self,*args):
        key=self.scale_trace.currentData();lo,hi=self.plots[key].viewRange()[1]
        self.ydiv.setText(f'{(hi-lo)/8:.9g}')
        self.scale_unit.setText(trace_unit(key,self.state.get('meta') or {})+'/div')
    def apply_scale(self):
        try:
            division=float(self.ydiv.text().replace(',','.'))
            if not math.isfinite(division) or division<=0:raise ValueError()
        except ValueError:self.message('Thang Y phải là một số dương.');return
        key=self.scale_trace.currentData();lo,hi=self.plots[key].viewRange()[1];center=(lo+hi)/2
        if key in ('emg','ac'):center=0
        elif key=='rms':center=4*division
        self.auto_y.setChecked(False);self.y_initialized.add(key)
        self.plots[key].setYRange(center-4*division,center+4*division,padding=0);self._curve_key=None
    def auto_fit(self,checked=False):
        key=self.scale_trace.currentData();x,y=self.curves[key].getData()
        bounds=fit_y(key,y if y is not None else np.empty(0),self.state.get('meta') or {})
        if bounds:
            self.plots[key].setYRange(*bounds,padding=0);self.y_initialized.add(key);self.scale_target_changed();self._curve_key=None
        else:self.message('Chưa có mẫu hợp lệ để căn thang.');return
    def auto_fit_all(self,checked=False):
        for key,action in self.channel_actions.items():
            if not action.isChecked():continue
            x,y=self.curves[key].getData()
            bounds=fit_y(key,y if y is not None else np.empty(0),self.state.get('meta') or {})
            if bounds:self.plots[key].setYRange(*bounds,padding=0);self.y_initialized.add(key)
        self.scale_target_changed();self._curve_key=None
    def choose_cursor(self,name):self.active_cursor=name;self.hold_view();self.message('Click trên đồ thị để đặt con trỏ '+name)
    def field_changed(self,index):
        self.cursor_field=self.field.itemData(index)
        self.channel_actions[self.cursor_field].setChecked(True)
        self.cursor_text.setText('Đang đọc mẫu '+self.field.currentText()+'…');self.cursor_line.setText('Đang đọc mẫu…')
        self.inspect()
    def _set_cursor(self,name,t):
        self.cursor_t[name]=float(t)
        for lines in self.lines.values():
            line=lines[name];line.blockSignals(True);line.setValue(t);line.blockSignals(False)
    def cursor_finished(self,line):
        self.hold_view();self.field.setCurrentIndex(self.field.findData(line.plot_key));self._set_cursor(line.cursor_name,line.value());self.inspect()
    def plot_clicked(self,event,key):
        if event.button()!=QtCore.Qt.MouseButton.LeftButton or event.isAccepted():return
        if not self.plots[key].sceneBoundingRect().contains(event.scenePos()):return
        t=self.plots[key].getViewBox().mapSceneToView(event.scenePos()).x()
        self.hold_view();self.field.setCurrentIndex(self.field.findData(key));self._set_cursor(self.active_cursor,t);self.inspect()
    def inspect(self):
        if self.worker and self.state.get('settings'):
            displayed=[]
            for t in (self.cursor_t['A'],self.cursor_t['B']):
                rows=self.last_plot_rows
                displayed.append(rows[np.argmin(abs(rows[:,0]-t))].tolist() if rows is not None and len(rows) else None)
            self.cmd('inspect',a=self.cursor_t['A'],b=self.cursor_t['B'],field=self.cursor_field,displayed=displayed)
    def pin_a(self):
        ins=self.state.get('inspection')
        raw=ins.get('a',{}).get('raw') if ins else None
        if raw:self.cmd('pin',seq=int(raw[0]))
        else:self.message('Đặt A lên vùng có mẫu rồi thử lại')
    def open_result(self):
        p,_=QtWidgets.QFileDialog.getOpenFileName(self,'Mở ket_qua.json để đối chiếu',str(Path(self.output)/'results'),'JSON (*.json)')
        if p:self.cmd('compare',path=p)
    def open_folder(self):
        directory=self.state.get('directory')
        if directory:QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(directory))
    def export_png(self):
        p,_=QtWidgets.QFileDialog.getSaveFileName(self,'Lưu đồ thị đang chọn','song_emg.png','PNG (*.png)')
        if not p:return
        try:
            exporter=pg.exporters.ImageExporter(self.plots[self.cursor_field].plotItem);exporter.parameters()['width']=1600;exporter.export(p)
            self.message('Đã lưu ảnh '+p)
        except Exception as exc:self.message(str(exc))
    def tick(self):
        now=time.monotonic();self.paint_times.append(now)
        if self.worker:
            state=self.worker.state()
            if state:self.state=state
        session=(self.state.get('meta') or {}).get('session')
        if session and session!=self._session_id:
            self._session_id=session;self._curve_key=None;self._first_plot=True;self.frozen_cache=None;self.display_anchor=None;self.display_end=None;self.last_plot_rows=None;self.y_initialized.clear()
            for curve in self.curves.values():curve.setData([],[])
            self.cursor_text.setText('A: —\nB: —\nΔt: — | Δy: —');self.pin_text.setText('Chưa có đối chiếu trong phiên mới')
        s=self.state;meta=s.get('meta') or {}
        latest=self.worker.last_t if self.worker else None
        if latest is None and self.worker and self.worker.latest_raw:latest=self.worker.latest_raw[1]/1e6
        if latest is not None and self.worker:
            fresh=s.get('last_live_at') is not None and now-s['last_live_at']<2 and not s.get('ended') and not self.worker.recording_done.is_set()
            if latest!=self.display_anchor:self.display_anchor=latest;self.arrival_anchor=now
            target=min(latest,latest+max(0,now-self.arrival_anchor)-.08) if fresh else latest
            self.display_end=target if self.display_end is None else max(self.display_end,target)
            if self.follow:
                lo,hi=self.plots['emg'].viewRange()[0];span=hi-lo
                if self._first_plot:span=self.window_seconds;self._first_plot=False
                span=max(.005,min(120,span));self.set_x_range(self.display_end-span,self.display_end)
            lo,hi=self.plots['emg'].viewRange()[0];self.set_x_range(lo,hi)
            range_key=(round(lo,6),round(hi,6));cache=self.frozen_cache
            if not self.follow and cache and cache['range'][0]<=range_key[0] and cache['range'][1]>=range_key[1]:
                rows=cache['rows'];raw_view=cache['raw']
            else:
                rows=self.worker.dsp.query(lo,hi);raw_view=self.worker.raw.query(lo,hi)
                self.frozen_cache=None if self.follow else dict(range=range_key,rows=rows,raw=raw_view)
            self.last_plot_rows=rows
            data_key=(self.worker.dsp.revision,self.worker.raw.revision) if self.follow else (len(rows),len(raw_view),float(rows[-1,0]) if len(rows) else -1)
            key=(data_key,round(lo,6),round(hi,6))
            if key!=self._curve_key:
                for name in TRACE_INFO:
                    if not self.channel_actions[name].isChecked():continue
                    x,y=series(rows,raw_view,name,meta,(s.get('settings') or {}).get('gap_limit_s',.02))
                    drawn_x,drawn_y=display_peaks(x,y,max(512,2*self.plots[name].viewport().width()))
                    self.curves[name].setData(drawn_x,drawn_y,symbol='o' if len(x)<100 else None,symbolSize=3,symbolBrush=TRACE_INFO[name][2],symbolPen=None)
                    finite=y[np.isfinite(y)]
                    enough_for_initial_fit=(not self.follow or (len(x)>1 and np.ptp(x[np.isfinite(x)])>=.5))
                    if len(finite) and ((name not in self.y_initialized and enough_for_initial_fit) or self.auto_y.isChecked()):
                        bounds=fit_y(name,y,meta)
                        self.plots[name].setYRange(*bounds,padding=0);self.y_initialized.add(name)
                    ylo,yhi=self.plots[name].viewRange()[1];unit=trace_unit(name,meta)
                    if self.trace_units[name]!=unit:
                        self.plots[name].setLabel('left',unit);self.trace_units[name]=unit
                    clipped=bool(len(finite) and (finite.min()<ylo or finite.max()>yhi))
                    scale=f'{(yhi-ylo)/8:.5g} {unit}/div'
                    if name=='adc' and meta.get('physical_signal'):scale='Không có mã ADC trong file nguồn'
                    elif clipped:scale+='  ·  HẾT THANG HIỂN THỊ'
                    self.trace_scales[name].setText(scale)
                    if self.trace_clipped[name]!=clipped:
                        self.trace_scales[name].setStyleSheet('color:'+('#edc16d' if clipped else '#9baaba'));self.trace_clipped[name]=clipped
                    if name=='raw' and meta.get('physical_signal'):self.trace_names[name].setText('TRƯỚC LỌC · EMG NGUỒN')
                    else:self.trace_names[name].setText(TRACE_INFO[name][0].upper())
                self._curve_key=key
            if not self.follow and now-self.last_inspect>.25:self.inspect();self.last_inspect=now
        self.handle_result()
        if now-self.last_numbers>.2:self.update_numbers();self.last_numbers=now
        if self.closing and (not self.worker or not self.worker.thread.is_alive()):self.close()
    def handle_result(self):
        result=self.state.get('result')
        if not result or result.get('id')==self.last_result_id:return
        self.last_result_id=result['id']
        if result.get('kind')=='measure' and self.auto_hold.isChecked():
            end=result.get('end_t_s')
            if end is not None:
                lo,hi=self.plots['emg'].viewRange()[0];self.set_x_range(end-(hi-lo),end);self._curve_key=None
            self.hold_view();self.tabs.setCurrentIndex(2)
    def update_numbers(self):
        s=self.state;settings=s.get('settings') or {};meta=s.get('meta') or {};result=s.get('result') or {};progress=s.get('progress')
        if self.worker and not self.closing and self.worker.recording_done.is_set() and self.follow:self.hold_view()
        last=s.get('latest_raw');latest=s.get('last_t')
        valid_source=bool(s.get('last_live_at') and time.monotonic()-s['last_live_at']<2 and s.get('connected') and not s.get('error') and not s.get('ended') and self.worker and not self.worker.recording_done.is_set())
        vin=last[3] if last and valid_source else None
        physical=bool(meta.get('physical_signal'))
        if vin is not None and physical:vin=(vin-meta['bias_v'])*1000
        self.metric_titles['vin'].setText('Nguồn EMG' if physical else 'ADC mới nhất');self.metric_units['vin'].setText('mV' if physical else 'V')
        raw_title='Trước lọc · EMG nguồn [mV]' if physical else 'Trước lọc · điện áp ADC [V]'
        if self.field.itemText(1)!=raw_title:self.field.setItemText(1,raw_title)
        self.channel_actions['raw'].setText(raw_title)
        self.scale_unit.setText(trace_unit(self.scale_trace.currentData(),meta)+'/div')
        rows=self.worker.dsp.query(latest-.02,latest) if self.worker and latest is not None else np.empty((0,6))
        rms=float(rows[-1,4]) if len(rows) and rows[-1,5] and valid_source else None
        ref=s.get('reference');ratio=100*rms/ref['rms_mean_v'] if rms is not None and ref else None
        hold=progress['longest_active'] if progress else result.get('longest_active_s')
        for k,value,digits in [('vin',vin,5),('rms',rms*1000 if rms is not None else None,3),('ratio',ratio,1),('hold',hold,2)]:self.metrics[k].setText(f'{value:.{digits}f}' if value is not None else '—')
        activity=s.get('activity') or {}
        if not valid_source:
            label='NGUỒN ĐÃ DỪNG' if s.get('ended') or (self.worker and self.worker.recording_done.is_set()) else 'CHƯA CÓ DỮ LIỆU LIVE'
            detail='Kết nối nguồn và xác nhận thời gian mẫu đang tăng';color='#d7a860'
        else:
            label=activity.get('label','ĐANG KHỞI ĐỘNG NHẬN BIẾT');detail=activity.get('reason','Chờ bộ lọc ổn định');color='#6fc59a' if activity.get('code')=='active' else '#d7a860' if activity.get('code')=='invalid' else '#adbdcf'
            if activity.get('on_v') is not None:detail+=f' | Bật ≥ {activity["on_v"]*1000:.3f} mV · Tắt < {activity["off_v"]*1000:.3f} mV · {activity.get("bouts",0)} đợt'
        self.activity_label.setText(label);self.activity_label.setStyleSheet('font-weight:bold;color:'+color)
        self.activity_detail.setText(detail)
        fps=(len(self.paint_times)-1)/max(.001,self.paint_times[-1]-self.paint_times[0]) if len(self.paint_times)>1 else 0
        source={'simulated':'DEMO','ads1115':'ADS1115 · 16 bit','ads1015':'ADS1015 · 12 bit','replay':'PHÁT FILE'}.get(meta.get('source'),'CHƯA CÓ NGUỒN')
        if meta.get('synthetic_fixture'):source+=' · MÔ PHỎNG KIỂM THỬ'
        if meta.get('origin')=='pi':source+=' QUA PI'
        status=s.get('status','')
        status={'running':'Đang thu và lọc tín hiệu','warming':'Đang đo tốc độ nguồn và khởi động bộ lọc','ended':'Nguồn đã kết thúc','stopped':'Đã dừng phiên','starting':'Đang mở nguồn','failed':'Phiên gặp lỗi','stalled':'Không có mẫu ADC mới'}.get(status,status)
        if s.get('error'):status='LỖI: '+s['error']
        age=time.monotonic()-s['last_live_at'] if s.get('last_live_at') else None
        stat=f'{source} | thu ~{s.get("raw_rate",0):.1f}/s | DSP {settings.get("fs_hz",0):.0f} Hz · {settings.get("lowcut_hz",0):.0f}–{settings.get("highcut_hz",0):.0f} Hz | vẽ {fps:.1f} FPS | queue DSP {s.get("queue_ms",0):.1f} ms | thiếu live {s.get("live_missing",0)}'
        if s.get('raw_wall_rate'):stat+=f' | wall {s["raw_wall_rate"]:.1f}/s'
        if s.get('history_remaining',0):stat+=f' | bù raw còn {s["history_remaining"]} mẫu'
        stat+=f' | ghi raw: {s.get("raw_write_queue",0)} gói chờ'
        adc=s.get('adc_stats') or {}
        if adc:stat+=f' | ADC bỏ lỡ ước tính {adc.get("missed_conversions_estimate",0)} · đọc trễ loại {adc.get("late_read_discards",0)}'
        if adc.get('i2c_read_errors'):stat+=f' | lỗi I²C {adc["i2c_read_errors"]}'
        if s.get('link_interruptions'):stat+=f' | rớt kết nối {s["link_interruptions"]} lần'
        if age and age>2:stat+=' | CHƯA CÓ MẪU MỚI'
        detail=status or self._message
        self.banner.setToolTip(detail+'\n'+stat)
        if s.get('error'):
            detail=self.banner.fontMetrics().elidedText(detail,QtCore.Qt.TextElideMode.ElideRight,max(100,self.banner.width()))
            self.banner.setText(detail+'\n'+stat)
        else:self.banner.setText(stat+'\n'+detail)
        self.show_view_state()
        self.footer.setText(f'RAW laptop {s.get("archive_count",0)} mẫu · liên tục đến seq {s.get("archive_contiguous",-1)} · Pi seq {s.get("pi_latest",-1)} | Nguyên mẫu nghiên cứu · không kết luận liền xương / % hồi phục')
        if progress:
            self.progress.setValue(round(1000*progress['elapsed']/progress['target']))
            self.phase_label.setText(('Chờ Pi xác nhận' if s.get('phase_pending') else 'Tạm dừng' if progress['paused'] else progress['kind'])+f' · {progress["elapsed"]:.1f}/{progress["target"]:.1f} s')
        else:self.progress.setValue(0);self.phase_label.setText('Mức nghỉ: '+('có' if s.get('has_rest') else 'chưa')+' | Tham chiếu: '+('có' if s.get('has_reference') else 'chưa'))
        a=s.get('assessment') or {};text=a.get('title','Chưa có phép đo')+'\n\nTÌNH TRẠNG HIỆN TẠI\n'+a.get('recovery','Chưa có phép đo nhiệm vụ.')+'\n\nGỢI Ý\n'+'\n'.join(a.get('advice',[]))+'\n\nQUAN SÁT\n'+'\n'.join(a.get('observations',[]))
        if s.get('comparison'):text+='\n\nĐỐI CHIẾU FILE\n'+'\n'.join(s['comparison'])
        if s.get('report'):text+='\n\nBÁO CÁO\n'+s['report']
        if self.result_box.toPlainText()!=text:self.result_box.setPlainText(text)
        ins=s.get('inspection')
        if ins and not self.follow and ins['field']==self.cursor_field:
            lines=[]
            for key in ('a','b'):
                v=ins[key];y='—' if v['y'] is None else f'{v["y"]:.5g} {ins["unit"]}'
                lines.append(f'{key.upper()}: t={v["t"]:.6f} s | y={y}')
                if v.get('raw'):lines.append(f'  raw seq={v["raw"][0]} ADC={v["raw"][2] if v["raw"][2] is not None else "—"}')
            dy='—' if ins['dy'] is None else f'{ins["dy"]:+.5g} {ins["unit"]}'
            lines.append(f'Δt={ins["dt_ms"]:+.3f} ms | Δy={dy}')
            self.cursor_text.setText('\n'.join(lines))
            va,vb=ins['a'],ins['b'];ya='—' if va['y'] is None else f"{va['y']:.5g}";yb='—' if vb['y'] is None else f"{vb['y']:.5g}"
            self.cursor_line.setText(f"{self.field.currentText()}  |  A {va['t']:.6f}s / {ya} {ins['unit']}   B {vb['t']:.6f}s / {yb} {ins['unit']}   Δt {ins['dt_ms']:.3f}ms   Δy {dy}")
        pin=s.get('pin')
        if pin:
            local=pin.get('local');remote=pin.get('remote');status=pin['status']
            text={'match':'KHỚP raw / thời gian','mismatch':'KHÔNG KHỚP — kiểm tra bản ghi','missing':'Pi chưa có mẫu này','waiting':'Đang hỏi bản ghi trên Pi…','local_only':'Nguồn tại laptop/file: không có Pi để đối chiếu'}[status]
            if local:text+=f'\nLaptop: seq={local[0]} t_us={local[1]} ADC={local[2]} V={local[3]:.6f}'
            if remote:text+=f'\nPi: seq={remote[0]} t_us={remote[1]} ADC={remote[2]} V={pin.get("remote_v",0):.6f}'
            self.pin_text.setText(text)
        self.update_controls(s)
    def update_controls(self,s):
        active=bool(self.worker and not self.worker.recording_done.is_set());current=bool(s.get('progress'))
        self.mode.setEnabled(not active);self.start_btn.setText('DỪNG GHI LAPTOP' if active else 'KẾT NỐI / GHI')
        latest=s.get('last_live_at');fresh=bool(latest and time.monotonic()-latest<2)
        ready=bool(active and s.get('connected') and not s.get('error') and not s.get('ended') and fresh and s.get('settings') and s.get('queue_ms',0)<=200 and not current)
        for i,b in enumerate(self.phase_buttons):b.setEnabled(ready and (i==0 or s.get('has_rest',False)))
        self.pause_btn.setEnabled(current and not s.get('phase_pending'));self.pause_btn.setText('Tiếp tục đo' if current and s['progress']['paused'] else 'Tạm dừng đo')
        self.stop_btn.setEnabled(current);self.save_btn.setEnabled(bool(s.get('result')) and not current)
        self.update_btn.setEnabled(bool(s.get('result')) and not current);self.compare_btn.setEnabled(bool(self.worker) and not current)
        self.pin_btn.setEnabled(not self.follow and bool(s.get('connected')) and self.MODES[self.mode.currentText()] in ('pi_demo','ads1115','ads1015'))
        for field in self.context_fields.values():field.setEnabled(not current)
        self.seconds.setEnabled(not current)
        self.notch.setEnabled(not active)
        self.file_btn.setEnabled(not active and self.MODES[self.mode.currentText()]=='file')
    def closeEvent(self,event):
        if self.worker and self.worker.thread.is_alive():
            self.closing=True;self.worker.terminate();self.message('Đang chốt dữ liệu và đóng…');event.ignore();return
        self.timer.stop();event.accept()


def main(argv=None):
    p=argparse.ArgumentParser(description='Laptop EMG GUI: local Qt graphs, cursor A/B, Pi raw receiver')
    p.add_argument('--output',default='laptop_data');p.add_argument('--fps',type=int,choices=[40,50],default=50)
    args=p.parse_args(argv)
    app=QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    app.setStyle('Fusion');window=Window(args.output,args.fps);window.show()
    return app.exec()

if __name__=='__main__':raise SystemExit(main())
