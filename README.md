# Thiết kế PCB Thu Tín Hiệu sEMG với Raspberry Pi và Phân Tích Trên Giao Diện Web

Đồ án môn học **Điện tử Y sinh (Biomedical Electronics)** — Khoa Điện tử - Viễn thông (`FETEL`), Trường Đại học Khoa học Tự nhiên, ĐHQG-HCM (`HCMUS`), Lớp `23DTV_CLC3`.

Dự án xây dựng một nguyên mẫu (prototype) **thu nhận tín hiệu điện cơ bề mặt (sEMG) 1 kênh** hoàn chỉnh từ phần cứng đến phần mềm: mạch khuếch đại vi sai & lọc analog tích hợp mạch phản hồi giảm nhiễu đồng pha (DRL), số hóa bằng ADC `ADS1015` qua tầng cách ly I²C `ISO1540`, thu thập và lưu trữ trên **Raspberry Pi**, truyền dữ liệu qua SSH/TCP về máy tính để xử lý tín hiệu số (DSP) và hiển thị, phân tích trực quan trên **ứng dụng web cục bộ**.

## Thành viên nhóm

| STT | MSSV | Họ và tên |
|---:|---|---|
| 1 | `23207010` | Nguyễn Hồng Minh |
| 2 | `23207006` | Nguyễn Hoàng Khang |
| 3 | `23207016` | Nguyễn Minh Quân |
| 4 | `23207042` | Huỳnh Tấn Đạt |

---

## Kiến trúc hệ thống

Hệ thống gồm hai phần chính kết nối nối tiếp: **khối điều hòa tín hiệu analog** và **khối số hóa, truyền dữ liệu & phân tích phần mềm**.

![Chuỗi thu nhận và xử lý tín hiệu sEMG](docs/images/system-architecture.png)

*Hình 1. Kiến trúc tổng thể chuỗi thu nhận và xử lý tín hiệu sEMG.*

1. **Điện cực bề mặt (`RA`, `LA`, `LL`) → J4:** Thu tín hiệu điện cơ vi sai dọc theo sợi cơ và kết nối chân phản hồi DRL.
2. **Khuếch đại vi sai (`AD623ANZ`, U1) & DRL (`MCP6004`, U3A/U3D):** Khuếch đại tín hiệu mức µV–mV và giảm nhiễu đồng pha từ lưới điện.
3. **Lọc băng thông analog (`MCP6004`, U2):**
   - Bộ lọc thông thấp MFB bậc 4 (`U2B`, `U2C`): tần số cắt lý thuyết `f_c ≈ 448.3 Hz`.
   - Bộ lọc thông cao MFB bậc 2 (`U2D`): tần số cắt lý thuyết `f_c ≈ 20.18 Hz`, loại bỏ thành phần DC và trôi đường nền.
   - Tầng khuếch đại đảo ngõ ra (`U2A`): độ lợi `−5 V/V`, dịch mức xoay quanh điện áp chuẩn `V_ref = 2.5 V` (`AD8031ARZ`, U4A).
4. **Số hóa & Cách ly I²C (`ADS1015` + `ISO1540DR`, U5):** Số hóa 12-bit qua header `J1` và cách ly hai miền nguồn giữa phía analog (`+5 V / GND`) với phía Raspberry Pi (`VCC2 / GND2`) tại `J3`.
5. **Raspberry Pi → Laptop → Web cục bộ:** Raspberry Pi gắn nhãn thời gian (`CLOCK_MONOTONIC`), lưu đệm vào SQLite WAL và truyền khung dữ liệu có kiểm tra `CRC-32` về laptop để lọc số, trích xuất đường bao RMS và hiển thị trên web.

---

## Thiết kế phần cứng & PCB

### Sơ đồ mạch khối khuếch đại và lọc sau hiệu chỉnh độ lợi

Trong lần đo ban đầu với `R9 = R11 = 240 Ω` (`R_G = 480 Ω`, độ lợi danh định tổng `≈ 1,046.67 V/V`), tín hiệu bị xén đỉnh khi gồng mạnh. Sau khi thay `R9 = R11 = 510 Ω` (`R_G = 1,020 Ω`), độ lợi tầng `AD623` giảm xuống `≈ 99.04 V/V` và độ lợi danh định toàn chuỗi còn `≈ 495.20 V/V`, tạo đủ biên độ dự phòng cho dải ngõ vào 0–5 V của ADC.

![Sơ đồ mạch thu sEMG sau hiệu chỉnh độ lợi](docs/images/analog-schematic.png)

*Hình 2. Sơ đồ nguyên lý nhánh xử lý tín hiệu analog sau khi điều chỉnh R9 = R11 = 510 Ω.*

### Thông số phần cứng chính

| Hạng mục | Thành phần / Thông số |
|---|---|
| Khuếch đại vi sai (INA) | `AD623ANZ` (nguồn đôi `±5 V`), `R9 = R11 = 510 Ω`, `G_INA ≈ 99.04 V/V` |
| Op-amp lọc, khuếch đại & DRL | `MCP6004-I/SL` × 2 (nguồn đơn `+5 V / GND`) |
| Băng thông lọc analog | Thông cao bậc 2 `f_c ≈ 20.18 Hz` — Thông thấp bậc 4 `f_c ≈ 448.3 Hz` |
| Độ lợi tổng danh định | `≈ 495.20 V/V` (sau hiệu chỉnh), xoay quanh `V_ref = 2.5 V` |
| Nguồn & điện áp chuẩn | `LM7805CT` (`+5 V`), `LT1054` + `LM7905CT` (`−5 V`), `AD8031ARZ` (`2.5 V`) |
| ADC & Cách ly giao tiếp | Module `ADS1015` (12-bit, I²C) + `ISO1540DR` cách ly SDA/SCL |

### Bố trí mạch in (PCB 2 lớp) và mô hình 3D

Toàn bộ file thiết kế Altium Designer (`Sheet1–3.SchDoc`, `PCB1.PcbDoc`), Gerber, DRC và BOM được lưu trong thư mục [`hardware/`](hardware/).

| Lớp đồng Top & Bottom trong Altium | Mô hình 3D hai mặt PCB |
|---|---|
| ![PCB Top và Bottom Layer](docs/images/pcb-layout.png) | ![Mô hình 3D hai mặt PCB](docs/images/pcb-3d.png) |

---

## Phần mềm thu thập, xử lý tín hiệu và giao diện Web

Mã nguồn phần mềm nằm trong [`EMG_Team5/emg_pi_laptop/`](EMG_Team5/emg_pi_laptop/), chia thành 3 tầng chính:

- **Tầng thu thập trên Raspberry Pi** (`emgpi/ads1x15.py`, `emgnet/pi.py`, `emgnet/archive.py`): đọc `ADS1015/ADS1115` qua I²C, gán nhãn thời gian độ phân giải micro giây, lưu trữ an toàn vào SQLite ở chế độ `WAL` và truyền gói nhị phân kiểm tra `CRC-32` qua hầm `SSH/TCP` (hỗ trợ bù dữ liệu `committed-v1` khi mất mạng tạm thời).
- **Tầng xử lý tín hiệu số trên laptop** (`emgpi/dsp.py`, `emgpi/pipeline.py`, `emgpi/activity.py`): ước lượng tần số lấy mẫu thực, lọc chống răng cưa elliptic trước khi nội suy về lưới thời gian đều (250 mẫu/giây trong cấu hình I²C 4 dây), trừ `V_ref = 2.5 V`, lọc thông dải Butterworth bậc 4, lọc chắn dải nhiễu lưới `50/60 Hz` (`Q = 30`), tính đường bao RMS trượt `100 ms`, trích xuất đặc trưng miền thời gian (`RMS`, `MAV`, `WL`, `ZC`, `SSC`) và phân đoạn nghỉ/gồng thích nghi dựa trên `MAD` + trễ (hysteresis).
- **Ứng dụng web cục bộ** (`emgweb/server.py`, `emgweb/capture.py`, `emgweb/local_engine.py`): chạy trên `aiohttp` (`127.0.0.1`), hiển thị 4 đồ thị đồng bộ kèm con trỏ A/B, tổng hợp kết quả phiên đo theo tập luật, đối chiếu với bộ dữ liệu tham chiếu công khai (`BMFD`, `GRABMyo`, `SWIFTIES`, `NHANES`) và phiên đo gốc cùng điều kiện.

### Hướng dẫn chạy nhanh

1. **Trên Raspberry Pi:**
   ```bash
   cd EMG_Team5/emg_pi_laptop
   bash install_pi.sh
   bash run_pi.sh --source demo
   ```
   *(Thay `--source demo` bằng nguồn phần cứng `ADS1015`/`ADS1115` khi kết nối mạch thật.)*

2. **Trên máy tính Windows (Giao diện Web cục bộ):**
   ```bat
   cd EMG_Team5\emg_pi_laptop
   run_web_windows.bat
   ```
   Hoặc chạy giao diện Qt desktop: chạy `install_laptop_windows.bat` một lần, sau đó mở `run_laptop_windows.bat`.

---

## Kết quả đo kiểm và đánh giá

### 1. Kiểm tra tín hiệu ngõ ra PCB trên máy hiện sóng

![Dạng sóng sEMG khi nghỉ và gồng cơ trên máy hiện sóng](docs/images/oscilloscope-rest-contraction.png)

*Hình 3. Dạng sóng ngõ ra PCB trên máy hiện sóng khi xen kẽ giữa trạng thái nghỉ và hai nhịp gồng cơ.*

### 2. Thu tín hiệu sEMG cơ nhị đầu trái qua Raspberry Pi và giao diện Web

Phiên đo kiểm chứng thực hiện trên **cơ nhị đầu trái** ở tư thế ngồi với **3 lượt gồng giữ tĩnh** xen kẽ nghỉ, sử dụng cấu hình mạch đã chỉnh độ lợi (`R9 = R11 = 510 Ω`) và `ADS1015`.

![Hiển thị 4 dạng sóng sEMG trên giao diện web](docs/images/web-waveforms.png)

*Hình 4. Giao diện web hiển thị điện áp trước lọc, sEMG sau lọc số, tín hiệu chỉnh lưu toàn sóng và đường bao RMS 100 ms qua 3 lượt gồng giữ tĩnh.*

| Chỉ số phiên đo | Giá trị ghi nhận |
|---|---|
| Tốc độ thu thập hiển thị | `1,590.86 mẫu/s` (nội suy DSP đều ở `250 mẫu/s`, thông dải `20–100 Hz`, notch `50 Hz`) |
| Dải điện áp tại ngõ vào ADC | `1.00 V – 4.24 V` (không quan sát thấy xén đỉnh) |
| RMS nền khi nghỉ | `52.10 mV` |
| RMS trung bình khi gồng | `164.87 mV` (**gấp `3.16 lần`** mức nghỉ) |
| Ngưỡng kích hoạt (từ nền nghỉ) | `101.04 mV` — cả **`3/3` lượt** đều duy trì vượt ngưỡng |
| RMS đỉnh / thời lượng duy trì (Lượt 1 / 2 / 3) | `311.41 mV` (`14.07 s`) / `349.47 mV` (`13.78 s`) / `485.75 mV` (`14.57 s`) |
| Biến thiên tần số trung vị (30–90 Hz) | `−0.79%` (nằm trong khoảng tứ phân vị giữa `−2.5%` đến `+0.4%` của nhóm tham chiếu BMFD) |

![Kết quả tổng hợp phiên đo cơ nhị đầu trái trên web](docs/images/web-results.png)

*Hình 5. Bảng tổng hợp kết luận phiên đo và thông số từng lượt gồng trên giao diện web.*

![So sánh với nhóm tham chiếu BMFD và phiên đo đầu tiên](docs/images/web-comparison.png)

*Hình 6. Đối chiếu chỉ số phiên đo với tập tham chiếu BMFD và phiên đo đầu tiên cùng điều kiện.*

> **Lưu ý an toàn & phạm vi sử dụng:** Đây là nguyên mẫu phục vụ học tập và nghiên cứu, chưa trải qua kiểm định an toàn thiết bị điện y tế theo chuẩn `IEC 60601-1`. Các chỉ số sEMG chỉ hỗ trợ quan sát hoạt hóa cơ và không dùng để chẩn đoán lâm sàng độc lập.

---

## Cấu trúc thư mục

```text
sEMG/
├── hardware/                 # Sơ đồ nguyên lý Altium, PCB 2 lớp, Gerber, DRC, BOM, PDF
├── EMG_Team5/
│   └── emg_pi_laptop/        # Phần mềm Raspberry Pi, DSP, giao diện Qt & Web cục bộ, datasets
├── docs/
│   └── images/               # Hình ảnh kiến trúc, schematic, PCB và kết quả đo
├── Document                  # Liên kết tài liệu học tập bổ sung
└── README.md
```

---

## Tài liệu tham khảo

| Nhóm | Tài liệu | Năm | Nội dung và ứng dụng |
|---|---|---|---|
| **1. Kiến thức nền EMG** | [Analysis and Biophysics of Surface EMG for Physiotherapists and Kinesiologists](https://www.frontiersin.org/journals/neurology/articles/10.3389/fneur.2020.576729/full) | 2020 | Nguồn gốc sEMG, thu nhận, biên độ, phổ và các yếu tố ảnh hưởng. Dùng làm cơ sở lý thuyết. |
| **1. Kiến thức nền EMG** | [CEDE — Amplitude normalization matrix](https://pubmed.ncbi.nlm.nih.gov/32569878/) | 2020 | Chuẩn hóa biên độ EMG để so sánh giữa các lần đo, tư thế và buổi đo. |
| **2. Phần cứng và PCB** | [A new design of an electromyography sensor for movement detection in human-machine interaction systems](https://journals.sagepub.com/doi/full/10.1177/16878132251338446) | 2025 | Thiết kế mạch thu EMG bốn kênh, khuếch đại, lọc analog, DRL và PCB hai lớp. Tham khảo schematic và phương pháp kiểm chứng phần cứng. |
| **3. Xử lý tín hiệu** | [Filtering the surface EMG signal: Movement artifact and baseline noise contamination — PDF](https://www.bu.edu/nmrc/files/2010/06/103.pdf) | 2010 | Phân tích nhiễu chuyển động, nhiễu nền và ảnh hưởng của bộ lọc lên tín hiệu EMG. |
| **3. Xử lý tín hiệu** | [Continuous wavelet transform-based analysis of shoulder muscle fatigue during dynamic abduction: a surface electromyography study](https://www.frontiersin.org/journals/bioengineering-and-biotechnology/articles/10.3389/fbioe.2026.1855236/full) | 2026 | Tiền xử lý, chia cửa sổ, CWT, median frequency và so sánh FFT. Tham khảo phân tích biến đổi phổ liên quan mỏi cơ khi cử động vai. |
| **4. Đo tĩnh và khi cử động** | [A Real-Time Algorithm to Estimate Shoulder Muscle Fatigue Based on Surface EMG Signal For Static and Dynamic Upper Limb Tasks](https://pubmed.ncbi.nlm.nih.gov/34891249/) | 2021 | Ước lượng mỏi cơ vai trong nhiệm vụ tĩnh và động. Tham khảo thiết kế hai chế độ đo. |
| **4. Đo tĩnh và khi cử động** | [EMG-based evaluation of relationship between muscle activity, joint kinematics, and joint torque in an upper limb exoskeleton supporting range of motion exercises](https://link.springer.com/article/10.1007/s44430-026-00045-1) | 2026 | Quan hệ giữa hoạt động cơ, góc khớp và tải. Tham khảo cách kiểm soát điều kiện khi so sánh EMG trong vận động. |
| **5. AI và đánh giá vận động** | [A Biosignal-Driven Wearable System Integrating Surface Electromyography and Kinematics for Interpretable Upper-Limb Assessment](https://www.mdpi.com/2079-6374/16/10/590) | 2026 | Kết hợp đường bao EMG, IMU và cảm biến lực; dùng CNN nhận dạng động tác và DTW xác định đoạn khác mẫu tham chiếu. |
| **5. AI và đánh giá vận động** | [Machine learning-based prediction of individualized musculoskeletal responses during shoulder exercises using surface electromyography](https://link.springer.com/article/10.1186/s12891-026-10200-9) | 2026 | Dự đoán đáp ứng cơ sinh học với bài tập vai bằng học máy. Tham khảo cách xác định đầu ra AI và phép đo tham chiếu. |
| **6. Dataset** | [A dataset for fatigue estimation during shoulder internal and external rotation movements using wearables](https://www.nature.com/articles/s41597-024-03254-8) | 2024 | Dữ liệu sEMG và cảm biến đeo khi xoay vai. Dùng phát triển xử lý tín hiệu và thử thuật toán trước khi PCB hoàn thành. |

> **Chú thích**
>
> - **sEMG:** điện cơ bề mặt; **IMU:** cảm biến quán tính; **DRL:** mạch phản hồi giảm nhiễu đồng pha.
> - **CWT:** biến đổi wavelet liên tục; **FFT:** biến đổi Fourier nhanh; **DTW:** phương pháp căn chỉnh và so sánh chuỗi tín hiệu theo thời gian.
> - **Đo tĩnh:** cần phân biệt nghỉ hoàn toàn với co cơ giữ tư thế (*isometric*). **Đo động:** thu EMG trong khi thực hiện chuyển động.
> - Bài PCB sử dụng **AD620 + TL074** và nguồn khác dự án. Khi dùng **AD623 + MCP6004**, phải tính lại gain, bộ lọc và dải điện áp hoạt động.
> - Dữ liệu **100 Hz** trong bài Biosensors 2026 là dữ liệu đường bao EMG; không dùng mức này làm tần số lấy mẫu EMG thô để phân tích phổ.
> - Các nghiên cứu trên người khỏe và chỉ số mỏi cơ chưa đủ để kết luận mức phục hồi sau mổ hoặc tình trạng liền xương.
> - Dataset công khai hỗ trợ phát triển thuật toán; cần dữ liệu tự thu để kiểm chứng PCB và toàn bộ hệ thống.
