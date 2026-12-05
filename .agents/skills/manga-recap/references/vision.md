# Hướng Dẫn Thị Giác, Contact Sheet, OCR & Thumbnail (V7.2)

## 1. Quy Tắc Đọc Ảnh & Phân Loại Một Lần
- **Đọc 1 lần duy nhất:** Xem `contact_sheets/` (`400×640` dọc, 12 ô/sheet) theo cụm **2–3 sheet (`24–36` panels, gối đầu 1 panel)** để vừa phân loại `active` / `skip`, vừa xác định vùng crop, vừa viết `script.json` 1:1.
- Mở ảnh gốc trong `panels/panel_*.jpg` khi chữ thoại quá nhỏ hoặc bị mờ.
- **Crop 4 cạnh (`crop_edges_pct` / `display_crop` — Bắt buộc cắt gọn artwork):**
  1. Đọc hết OCR từ bóng thoại (speech bubbles), box chat, hộp dẫn chuyện để đưa vào `script.json` **trước**.
  2. Sau đó **cắt bỏ triệt để** phần không cần thiết ở đầu/đuôi/mép panel gồm: bóng thoại, box chat, hộp dẫn chuyện, viền trắng/đen chuyển cảnh, và watermark — những phần này thường kéo dài panel một cách thừa thãi. Chỉ giữ lại vùng artwork nhân vật, biểu cảm và hành động chính (mỗi cạnh cắt tối đa `40%`, tổng hai cạnh đối diện tối đa `60%`).
  3. Vì thoại đã bị cắt khỏi khung hình render, lời bình tiếng Việt **bắt buộc** phải lồng đầy đủ nội dung thoại nhân vật.

## 2. OCR Đa Ngôn Ngữ & Chống Bịa Đặt
- Đọc chính xác lời thoại từ bóng thoại và hộp dẫn chuyện; đối chiếu đuôi bóng thoại để xác định đúng người nói.
- Không tự bịa chi tiết hoặc tên chiêu thức không có trong tranh. Nếu thoại bị cắt hoặc mơ hồ, gắn `"status": "needs_review"` và tiền tố `[CAN_XAC_MINH: <lý_do>]`.

## 3. Chuyển Động Camera & Khung Hình 16:9 `landscape_fit`
- Chỉ dùng `static`, `slow_pan_down`, `static_focus`.
- Phân tầng tỉ lệ `H/W` sau khi crop: `< 0.5` → gợi ý `context_only`; `0.5–1.3` → Focus micro-motion; `1.3–3.0` → `slow_pan_down` (tối đa `40%` chiều cao panel); `>= 3.0` → **Hard Gate** (`validate`/`preview`/`approve`/`produce` sẽ chặn nếu chưa xử lý): dùng `op: "split_at"` cho panel nhiều nhịp hoặc `H/W >= 4.0`, và `tall_resolution: "single_focus_clamp"` (kèm `focus_regions`) cho panel 1 chủ thể kịch tính.

## 4. Quy Chuẩn Tạo AI Thumbnail (16:9)
Khi tạo `chapters/1/thumbnail.jpg` hoặc `output/<slug>/feature_thumbnail.jpg`:
- **Ảnh tham chiếu (Bắt buộc):** Luôn đính kèm ảnh panel gốc từ `panels/` để giữ đúng ngoại hình, trang phục, màu tóc và thần thái nhân vật.
- **Tỷ lệ & Bố cục:** Chuẩn `16:9`; đặt nhân vật chính nổi bật một bên/giữa với ánh sáng kịch tính, chừa khoảng trống sạch cho chữ.
- **Caption tiếng Việt:** Rõ nét, tương phản cao, **tuyệt đối không che mặt hoặc mắt nhân vật**.
