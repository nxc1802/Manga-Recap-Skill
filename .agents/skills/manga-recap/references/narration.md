# Hướng Dẫn Viết Kịch Bản Recap Tiếng Việt (V7.2)

## 1. Phong Cách Kể Chuyện & Lồng Thoại Trực Tiếp
- Kể chuyện mạch lạc, giàu cảm xúc, **lồng thoại trực tiếp** của nhân vật vào lời bình thay vì tóm tắt gián tiếp khô khan.
- Mở đầu Chương 1 (`seq_id: "001"`) vào thẳng xung đột hoặc cao trào, không chào hỏi kiểu *"Chào mừng các bạn..."*.

## 2. Chiến Lược Một Giọng Đọc (`single_narrator`)
- Dùng duy nhất 1 giọng VieNeu-TTS v3 Turbo đã chốt ở Stage 1 (vd: `Ngọc Huyền`) cho cả dẫn chuyện và lời thoại nhân vật.
- Hỗ trợ tag cảm xúc: `[cười]`, `[thở dài]`, `[hắng giọng]`, dấu `...` (ngắt ~0.5s), và `—` (nhấn nhịp).

## 3. Quy Tắc 1:1 Cho Từng Panel `active`
- **1:1 (Bắt buộc):** Mỗi panel `active` có 1 phân đoạn riêng gồm **Mô tả bối cảnh/biểu cảm/hành động + Lồng thoại trực tiếp**.
- **Không** gom `>= 3` panel `active` thành 1 câu tóm tắt sơ lược; không lặp lại nguyên văn câu thoại giữa các phân đoạn.
- Chạy `manga-recap validate --project <slug> --chapter <N> --json` để kiểm tra schema, panel hợp lệ và cảnh báo lặp/gom panel.
