"""Instrument plotting primitives; grid painted directly, without AxisItem pictures."""
import math

import numpy as np
from PySide6 import QtCore, QtGui
import pyqtgraph as pg

TRACE_INFO = {
    'raw': ('Trước lọc · điện áp đầu ADC', 'V', '#91baff'),
    'adc': ('Mã ADC gốc', 'counts', '#b0ce9a'),
    'ac': ('Trước lọc · trừ bias', 'mV', '#acb9ed'),
    'emg': ('EMG sau lọc', 'mV', '#58c6d6'),
    'rms': ('RMS · 100 ms', 'mV', '#e3b55c'),
}
TIME_WINDOWS = (.1, .5, 1., 5., 10., 20.)


def display_peaks(x,y,budget):
    """Display-only min/max selection at real timestamps; preserve finite gaps.

    Raw/DSP archives and cursor lookups retain all samples. This function never
    interpolates points or bridges an invalid/missing interval.
    """
    if len(x)<=budget:return x,y
    valid=np.isfinite(x)&np.isfinite(y)
    changes=np.flatnonzero(np.diff(np.r_[False,valid,False]))
    factor=max(2,int(math.ceil(2*len(x)/budget)))
    xs=[];ys=[]
    for start,end in zip(changes[::2],changes[1::2]):
        n=(end-start)//factor
        if n:
            blocks=y[start:start+n*factor].reshape(n,factor)
            base=start+np.arange(n)*factor
            indices=np.sort(np.c_[base+blocks.argmin(axis=1),base+blocks.argmax(axis=1)],axis=1).ravel()
            indices=np.unique(np.r_[start,indices,np.arange(start+n*factor,end),end-1])
        else:indices=np.arange(start,end)
        if xs:xs.append(np.array([np.nan]));ys.append(np.array([np.nan]))
        xs.append(x[indices]);ys.append(y[indices])
    return (np.concatenate(xs),np.concatenate(ys)) if xs else (np.array([]),np.array([]))


def nice_up(value):
    """Round a positive scale to the next 1/2/5 engineering step."""
    if not math.isfinite(value) or value <= 0:
        return 1.
    decade = 10 ** math.floor(math.log10(value))
    for factor in (1, 2, 5, 10):
        if factor * decade >= value * (1 - 1e-12):
            return factor * decade


def series(rows, raw, key, meta, gap_limit=.02):
    """Display independent ADC samples, or actual DSP rows; preserve all gaps."""
    if key in ('emg', 'rms'):
        if not len(rows):
            return np.empty(0), np.empty(0)
        x = rows[:, 0].copy()
        y = rows[:, 3 if key == 'emg' else 4].copy() * 1000
        y[rows[:, 5] == 0] = np.nan
        cuts = np.flatnonzero(np.diff(rows[:, 1]) != 0) + 1
    else:
        if not len(raw):
            return np.empty(0), np.empty(0)
        x = raw[:, 1].copy() / 1e6
        if key == 'adc':
            y = raw[:, 2].copy()  # NaN for public data without physical ADC codes.
        elif key == 'ac' or meta.get('physical_signal'):
            y = (raw[:, 3] - meta.get('bias_v', 2.5)) * 1000
        else:
            y = raw[:, 3].copy()
        cuts = np.flatnonzero((np.diff(raw[:, 0]) != 1) |
                             (np.diff(raw[:, 1]) / 1e6 > gap_limit)) + 1
    if len(cuts):
        x = np.insert(x, cuts, np.nan)
        y = np.insert(y, cuts, np.nan)
    return x, y


def trace_unit(key, meta):
    return 'mV' if key == 'raw' and meta.get('physical_signal') else TRACE_INFO[key][1]


def fit_y(key, y, meta):
    finite = y[np.isfinite(y)]
    if not len(finite):
        return None
    if key in ('emg', 'ac') or (key == 'raw' and meta.get('physical_signal')):
        division = nice_up(max(float(np.max(np.abs(finite))) * 1.12 / 4, .001))
        return -4 * division, 4 * division
    if key == 'rms':
        return 0., 8 * nice_up(max(float(np.max(finite)) * 1.12 / 8, .001))
    minimum = 1. if key == 'adc' else 1e-5
    division = nice_up(max(float(np.ptp(finite)) * 1.12 / 8, minimum))
    center = float((np.max(finite) + np.min(finite)) / 2)
    return center - 4 * division, center + 4 * division


class ScopeView(pg.ViewBox):
    def wheelEvent(self, event, axis=None):
        factor = math.exp(max(-1, min(1, -event.delta() * .0015)))
        shift = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
        center = self.mapSceneToView(event.scenePos())
        self.scaleBy(y=factor, center=center) if shift else self.scaleBy(x=factor, center=center)
        self.sigRangeChangedManually.emit([not shift, shift])
        event.accept()


class ScopePlot(pg.PlotWidget):
    """10 horizontal divisions and 8 vertical divisions, independent of zoom."""
    def __init__(self):
        super().__init__(viewBox=ScopeView(), background='#111820')
        self.grid_enabled = True
        self.setMenuEnabled(False)
        self.setClipToView(True)
        self.showGrid(x=False, y=False)
        self.getViewBox().disableAutoRange()
        self.setMouseEnabled(x=True, y=True)
        for name in ('left', 'bottom'):
            axis = self.getAxis(name)
            if name=='left':axis.enableAutoSIPrefix(False)
            axis.setPen(pg.mkPen('#526173'))
            axis.setTextPen(pg.mkPen('#aab6c3'))
            axis.setStyle(autoExpandTextSpace=False)
        self.getAxis('left').setWidth(76)
        self.getPlotItem().layout.setContentsMargins(0,8,0,8)

    def drawBackground(self, painter, rect):
        super().drawBackground(painter, rect)
        if not self.grid_enabled:
            return
        bounds = self.getViewBox().sceneBoundingRect()
        painter.save()
        painter.setClipRect(bounds, QtCore.Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, False)
        pen = QtGui.QPen(QtGui.QColor('#283441'))
        pen.setCosmetic(True)
        painter.setPen(pen)
        lines = [QtCore.QLineF(bounds.left() + i * bounds.width() / 10, bounds.top(),
                              bounds.left() + i * bounds.width() / 10, bounds.bottom())
                 for i in range(1, 10)]
        lines += [QtCore.QLineF(bounds.left(), bounds.top() + i * bounds.height() / 8,
                               bounds.right(), bounds.top() + i * bounds.height() / 8)
                  for i in range(1, 8)]
        painter.drawLines(lines)
        painter.restore()
