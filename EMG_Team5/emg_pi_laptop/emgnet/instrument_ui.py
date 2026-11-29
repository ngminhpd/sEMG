"""Compact native instrument layout. Acquisition and analysis live in Worker."""
from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

from .scope import ScopePlot, TRACE_INFO, TIME_WINDOWS


STYLE = '''
QMainWindow,QWidget#main{background:#252c34;color:#d0d7df}
QLabel{color:#c8d2dc} QFrame#toolbar{background:#303943;border:1px solid #46515e}
QFrame#readouts{background:#1b232c;border:1px solid #46515e}
QFrame#trace{background:#111820;border:1px solid #3e4c5d}
QPushButton,QToolButton{background:#36414d;color:#dce3ea;border:1px solid #566372;border-radius:2px;padding:5px 9px;min-height:17px}
QPushButton:hover,QToolButton:hover{background:#465466}
QPushButton[primary="true"]{background:#2f626e;border-color:#6ca3ae;color:#fff}
QPushButton:checked{background:#435568;border:1px solid #90aec9}
QPushButton:disabled{color:#74818d;background:#2a333d;border-color:#3b4652}
QComboBox,QLineEdit,QSpinBox,QDoubleSpinBox{background:#1c2530;color:#e0e7ee;border:1px solid #526172;border-radius:1px;padding:4px;min-height:17px}
QComboBox QAbstractItemView,QMenu{background:#26323f;color:#e0e7ee;selection-background-color:#44617b}
QMenu::item{padding:6px 18px}QMenu::item:selected{background:#44617b}
QGroupBox{color:#cdd8e2;border:1px solid #465362;margin-top:12px;padding:8px}
QGroupBox::title{subcontrol-origin:margin;left:8px;padding:0 4px}
QCheckBox{color:#ced7df}
QTabWidget::pane{border:1px solid #465362;background:#29333e}
QTabBar::tab{background:#303b48;color:#adbcc9;padding:7px 12px;border:1px solid #465362}
QTabBar::tab:selected{background:#435367;color:white;border-bottom-color:#83a5c4}
QPlainTextEdit{background:#1d2732;color:#d5dfe8;border:1px solid #455365;padding:5px}
QScrollArea{border:0;background:transparent}QScrollArea>QWidget>QWidget{background:#29333e}
QProgressBar{border:1px solid #465362;background:#1c2530;text-align:center;color:#cdd9e5;max-height:18px}
QProgressBar::chunk{background:#487d88}
QSplitter::handle{background:#303d4c;height:5px}
'''


def build_ui(w, fps):
    w.setStyleSheet(STYLE)
    root = QtWidgets.QWidget(); root.setObjectName('main'); w.setCentralWidget(root)
    layout = QtWidgets.QVBoxLayout(root); layout.setContentsMargins(8, 7, 8, 6); layout.setSpacing(5)
    head = QtWidgets.QFrame(); head.setObjectName('toolbar')
    row = QtWidgets.QHBoxLayout(head); row.setContentsMargins(9, 5, 9, 5)
    row.addWidget(w.label('EMG  /  ACQUISITION', 11, True)); row.addStretch()
    w.mode = QtWidgets.QComboBox(); w.mode.addItems(w.MODES); w.mode.setMinimumWidth(205)
    w.mode.currentIndexChanged.connect(w.mode_changed); row.addWidget(w.mode)
    w.host = QtWidgets.QLineEdit('127.0.0.1'); w.host.setMaximumWidth(120); row.addWidget(w.host)
    w.port = QtWidgets.QSpinBox(); w.port.setRange(1, 65535); w.port.setValue(8766); w.port.setMaximumWidth(82); row.addWidget(w.port)
    w.file_realtime = QtWidgets.QCheckBox('Phát file 1×'); w.file_realtime.setChecked(True); row.addWidget(w.file_realtime)
    w.start_btn = w.button('KẾT NỐI / GHI', w.start_stop, True); row.addWidget(w.start_btn)
    layout.addWidget(head)

    toolbar = QtWidgets.QHBoxLayout(); toolbar.setSpacing(6)
    w.live_btn = w.button('LIVE', w.live_view); w.live_btn.setCheckable(True); w.live_btn.setChecked(True); toolbar.addWidget(w.live_btn)
    w.hold_btn = w.button('HOLD', w.hold_view); w.hold_btn.setCheckable(True); toolbar.addWidget(w.hold_btn)
    toolbar.addWidget(w.label('Cửa sổ', 9))
    w.time_combo = QtWidgets.QComboBox()
    for seconds in TIME_WINDOWS: w.time_combo.addItem(f'{seconds:g} s', seconds)
    w.time_combo.setCurrentIndex(4); w.time_combo.currentIndexChanged.connect(w.time_changed); toolbar.addWidget(w.time_combo)
    for text, action in [('＋', lambda: w.zoom(.5)), ('−', lambda: w.zoom(2)), ('Toàn khung', w.reset_view)]:
        toolbar.addWidget(w.button(text, action))
    toolbar.addWidget(w.button('AUTO Y', w.auto_fit_all))
    w.channel_btn = QtWidgets.QToolButton(); w.channel_btn.setText('Tín hiệu (3) ▾')
    w.channel_btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
    menu = QtWidgets.QMenu(w.channel_btn); w.channel_actions = {}
    for key, (title, unit, color) in TRACE_INFO.items():
        action = menu.addAction(f'{title}  [{unit}]'); action.setCheckable(True); action.setChecked(key in ('raw', 'emg', 'rms'))
        action.setToolTip('Giá trị đầu ADC trước lọc số.' if key=='raw' else 'Mã ADC có dấu: ADS1015 12 bit, ADS1115 16 bit; không tạo mã giả cho dữ liệu công khai.' if key=='adc' else 'Trừ mức bias tham chiếu; vẫn là tín hiệu trước lọc số.' if key=='ac' else 'Điện áp sau lọc số, quy chiếu đầu ADC.' if key=='emg' else 'RMS trượt cửa sổ 100 ms.')
        action.toggled.connect(lambda checked, k=key: w.toggle_channel(k, checked)); w.channel_actions[key] = action
    w.channel_btn.setMenu(menu); toolbar.addWidget(w.channel_btn)
    toolbar.addStretch()
    w.view_label = w.label('LIVE · 1 s/div', 9, True); toolbar.addWidget(w.view_label)
    toolbar.addWidget(w.label('FPS', 9)); w.fps_combo = QtWidgets.QComboBox(); w.fps_combo.addItems(['40', '50']); w.fps_combo.setCurrentText(str(fps))
    w.fps_combo.currentTextChanged.connect(lambda value: w.timer.setInterval(round(1000 / int(value)))); toolbar.addWidget(w.fps_combo)
    layout.addLayout(toolbar)

    main = QtWidgets.QHBoxLayout(); main.setSpacing(7); layout.addLayout(main, 1)
    wave = QtWidgets.QVBoxLayout(); wave.setSpacing(4); main.addLayout(wave, 1)
    w.splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical); wave.addWidget(w.splitter, 1)
    for key, (title, units, color) in TRACE_INFO.items():
        panel = QtWidgets.QFrame(); panel.setObjectName('trace'); pv = QtWidgets.QVBoxLayout(panel); pv.setContentsMargins(4, 2, 4, 2); pv.setSpacing(0)
        strip = QtWidgets.QHBoxLayout(); strip.setContentsMargins(6, 0, 6, 0)
        name = w.label(title.upper(), 9, True); name.setStyleSheet(f'color:{color}'); strip.addWidget(name)
        scale = w.label('— /div', 9); strip.addStretch(); strip.addWidget(scale)
        w.trace_names[key] = name; w.trace_scales[key] = scale; pv.addLayout(strip)
        plot = ScopePlot(); plot.setMinimumHeight(85); panel.setMinimumHeight(105)
        plot.setLabel('left', units); plot.setLabel('bottom', 'Thời gian mẫu', units='s')
        plot.showAxis('bottom',key=='rms')
        w.plots[key] = plot
        w.curves[key] = plot.plot([], [], pen=pg.mkPen(color, width=1), connect='finite', autoDownsample=True, downsampleMethod='peak')
        pv.addWidget(plot, 1); w.trace_panels[key] = panel; w.splitter.addWidget(panel)
        plot.getViewBox().sigRangeChangedManually.connect(lambda mask, k=key: w.manual_range(mask, k))
        w.lines[key] = {}
        for name, line_color in [('A', '#81b9ee'), ('B', '#e3b55c')]:
            line = pg.InfiniteLine(pos=0, angle=90, movable=True, pen=pg.mkPen(line_color, width=1), label=name,
                                   labelOpts={'position': .95, 'color': line_color})
            line.cursor_name = name; line.plot_key = key
            line.sigPositionChangeFinished.connect(w.cursor_finished); plot.addItem(line); w.lines[key][name] = line
        plot.scene().sigMouseClicked.connect(lambda event, k=key: w.plot_clicked(event, k))
        plot.setXRange(-10, 0, padding=0)
        plot.setYRange(*( (0, 20) if key == 'rms' else (2.3, 2.7) if key == 'raw' else (12500, 14500) if key == 'adc' else (-40, 40)), padding=0)
        panel.setVisible(key in ('raw', 'emg', 'rms'))

    readouts = QtWidgets.QFrame(); readouts.setObjectName('readouts'); rr = QtWidgets.QHBoxLayout(readouts); rr.setContentsMargins(9, 5, 9, 5)
    for key, title, unit in [('vin', 'ADC', 'V'), ('rms', 'RMS live', 'mV'), ('ratio', 'Tham chiếu', '%'), ('hold', 'Duy trì', 's')]:
        w.metric_titles[key] = w.label(title, 9); rr.addWidget(w.metric_titles[key])
        w.metrics[key] = w.label('—', 13, True); w.metrics[key].setStyleSheet('font-family:Consolas,monospace;color:#e4edf5'); rr.addWidget(w.metrics[key])
        w.metric_units[key] = w.label(unit, 9); rr.addWidget(w.metric_units[key]); rr.addSpacing(13)
    rr.addStretch(); wave.addWidget(readouts)
    activity_box=QtWidgets.QFrame();activity_box.setObjectName('readouts');activity_layout=QtWidgets.QVBoxLayout(activity_box);activity_layout.setContentsMargins(9,5,9,5);activity_layout.setSpacing(2)
    w.activity_label=w.label('CHƯA CÓ DỮ LIỆU LIVE',11,True);activity_layout.addWidget(w.activity_label)
    w.activity_detail=w.label('Lấy mức nghỉ để đặt ngưỡng hoạt động; đây là chỉ báo nghiên cứu, không phân loại động tác.',9);w.activity_detail.setWordWrap(True);activity_layout.addWidget(w.activity_detail);wave.addWidget(activity_box)
    w.cursor_line = w.label('A: —    B: —    Δt: —    Δy: —', 10); w.cursor_line.setStyleSheet('font-family:Consolas,monospace;padding:4px;color:#d5e1ed')
    w.cursor_line.setWordWrap(True); wave.addWidget(w.cursor_line)

    w.tabs = QtWidgets.QTabWidget(); w.tabs.setMinimumWidth(300); w.tabs.setMaximumWidth(330); main.addWidget(w.tabs)
    def page(title):
        scroll = QtWidgets.QScrollArea(); scroll.setWidgetResizable(True)
        widget = QtWidgets.QWidget(); box = QtWidgets.QVBoxLayout(widget); box.setContentsMargins(9, 7, 9, 7); box.setSpacing(7)
        scroll.setWidget(widget); w.tabs.addTab(scroll, title); return box
    form_page = page('Phép đo')
    form_group = QtWidgets.QGroupBox('Thiết lập nhiệm vụ'); form = QtWidgets.QFormLayout(form_group)
    form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    for key, title, default in [('task', 'Nhiệm vụ', 'Nhiệm vụ demo'), ('muscle', 'Cơ / bên', 'Kênh mô phỏng'), ('posture', 'Tư thế', 'Điều kiện mẫu')]:
        edit = QtWidgets.QLineEdit(default); w.context_fields[key] = edit; form.addRow(title, edit)
    w.seconds = QtWidgets.QDoubleSpinBox(); w.seconds.setRange(3, 120); w.seconds.setValue(5); w.seconds.setDecimals(1); form.addRow('Thời lượng (s)', w.seconds)
    w.notch = QtWidgets.QComboBox(); w.notch.addItems(['Không notch', 'Notch 50 Hz', 'Notch 60 Hz']); form.addRow('Lọc điện lưới', w.notch)
    form_page.addWidget(form_group)
    context = QtWidgets.QGroupBox('Đau / góc · nhập thủ công'); cg = QtWidgets.QGridLayout(context)
    for i, (key, title, hint) in enumerate([('pain_before', 'Đau trước /10', '0–10'), ('pain_after', 'Đau sau /10', '0–10'), ('rom_deg', 'Góc đo °', '0–180'), ('target_deg', 'Góc KTV đặt °', '0–180')]):
        cg.addWidget(w.label(title, 9), 2 * (i // 2), i % 2); edit = QtWidgets.QLineEdit(); edit.setPlaceholderText(hint); w.context_fields[key] = edit; cg.addWidget(edit, 2 * (i // 2) + 1, i % 2)
    form_page.addWidget(context)
    w.phase_buttons = []
    for kind, title in [('rest', '1  Lấy mức nghỉ'), ('reference', '2  Lấy tham chiếu'), ('measure', '3  Đo nhiệm vụ')]:
        button = w.button(title, lambda checked=False, k=kind: w.begin(k), kind == 'measure'); w.phase_buttons.append(button); form_page.addWidget(button)
    actions = QtWidgets.QHBoxLayout(); w.pause_btn = w.button('Tạm dừng đo', lambda: w.cmd('pause')); w.stop_btn = w.button('Dừng đo', lambda: w.cmd('stop_measure')); actions.addWidget(w.pause_btn); actions.addWidget(w.stop_btn); form_page.addLayout(actions)
    w.progress = QtWidgets.QProgressBar(); w.progress.setRange(0, 1000); w.progress.setValue(0); form_page.addWidget(w.progress)
    w.phase_label = w.label('Chưa bắt đầu phép đo', 9); w.phase_label.setWordWrap(True); form_page.addWidget(w.phase_label)
    w.update_btn = w.button('Cập nhật đau / góc', lambda: w.cmd('context', context=w.context())); form_page.addWidget(w.update_btn)
    w.save_btn = w.button('Lưu kết quả', lambda: w.cmd('save')); form_page.addWidget(w.save_btn)
    w.auto_hold=QtWidgets.QCheckBox('Giữ hình khi đo nhiệm vụ xong');w.auto_hold.setChecked(False);form_page.addWidget(w.auto_hold)
    form_page.addStretch()

    analysis = page('Phân tích')
    analysis.addWidget(w.label('GIỮ HÌNH / ĐỌC MẪU', 10, True))
    note = w.label('HOLD giữ khung để đọc; thu và lưu vẫn tiếp tục. Cuộn: zoom X. Shift+cuộn: zoom Y. Kéo: dịch khung.', 9); note.setWordWrap(True); analysis.addWidget(note)
    w.field = QtWidgets.QComboBox()
    for key in ('emg', 'raw', 'rms', 'adc', 'ac'): w.field.addItem(TRACE_INFO[key][0], key)
    w.field.currentIndexChanged.connect(w.field_changed); analysis.addWidget(w.field)
    ar = QtWidgets.QHBoxLayout()
    ar.addWidget(w.button('Đặt A', lambda: w.choose_cursor('A'))); ar.addWidget(w.button('Đặt B', lambda: w.choose_cursor('B'))); ar.addWidget(w.button('Zoom A–B', w.zoom_cursors)); analysis.addLayout(ar)
    w.cursor_text = w.label('A: —\nB: —\nΔt: — | Δy: —', 10); w.cursor_text.setWordWrap(True); w.cursor_text.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse); analysis.addWidget(w.cursor_text)
    scale_group = QtWidgets.QGroupBox('Thang biên độ · 8 ô dọc'); sg = QtWidgets.QFormLayout(scale_group)
    w.scale_trace = QtWidgets.QComboBox()
    for key, (title, _, _) in TRACE_INFO.items(): w.scale_trace.addItem(title, key)
    w.scale_trace.setCurrentIndex(w.scale_trace.findData('emg'))
    w.scale_trace.currentIndexChanged.connect(w.scale_target_changed); sg.addRow('Tín hiệu', w.scale_trace)
    w.ydiv = QtWidgets.QLineEdit('10'); w.ydiv.setValidator(QtGui.QDoubleValidator(1e-9, 1e9, 9, w.ydiv)); sg.addRow('Đơn vị / ô', w.ydiv)
    w.ydiv.returnPressed.connect(w.apply_scale)
    w.scale_unit=w.label('mV/div',9);sg.addRow('Đơn vị',w.scale_unit)
    sg.addRow(w.button('Áp dụng thang Y', w.apply_scale)); sg.addRow(w.button('AUTO · căn thang một lần', w.auto_fit))
    w.auto_y = QtWidgets.QCheckBox('Tự co Y liên tục'); w.auto_y.setChecked(False); sg.addRow(w.auto_y)
    w.grid_check = QtWidgets.QCheckBox('Lưới 10 × 8 ô'); w.grid_check.setChecked(True); w.grid_check.toggled.connect(w.toggle_grid); sg.addRow(w.grid_check); analysis.addWidget(scale_group)
    w.pin_btn = w.button('Đối chiếu mẫu A với Pi', w.pin_a); analysis.addWidget(w.pin_btn)
    w.pin_text = w.label('Pi tra bản ghi riêng theo seq; laptop đối chiếu mã ADC, thời gian và điện áp.', 9); w.pin_text.setWordWrap(True); w.pin_text.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse); analysis.addWidget(w.pin_text)
    analysis.addWidget(w.button('Xuất PNG tín hiệu đang chọn', w.export_png)); analysis.addStretch()

    result = page('Kết quả')
    w.result_box = QtWidgets.QPlainTextEdit(); w.result_box.setReadOnly(True); w.result_box.setMinimumHeight(350); result.addWidget(w.result_box, 1)
    w.compare_btn = w.button('Mở kết quả cũ để đối chiếu', w.open_result); result.addWidget(w.compare_btn)
    w.file_btn = w.button('Chọn CSV / GRABMyo', w.choose_file); result.addWidget(w.file_btn)
    w.folder_btn = w.button('Mở thư mục dữ liệu', w.open_folder); result.addWidget(w.folder_btn)
    w.banner = w.label(w._message, 9); w.banner.setWordWrap(True); w.banner.setFixedHeight(48); layout.addWidget(w.banner)
    w.footer = w.label('Nguyên mẫu nghiên cứu · không kết luận liền xương hoặc % hồi phục.', 8); w.footer.setFixedHeight(17); layout.addWidget(w.footer)
    w.mode_changed(); w.update_controls({}); w.scale_target_changed()
