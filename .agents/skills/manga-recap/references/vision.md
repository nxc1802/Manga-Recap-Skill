# Hướng Dẫn Thị Giác, Contact Sheet, OCR & Thumbnail (V7.2)

## 1. Quy Tắc Đọc Ảnh & Phân Loại Một Lần
- **Đọc 1 lần duy nhất:** Xem `contact_sheets/` (`400×640` dọc, 12 ô/sheet) theo cụm **2–3 sheet (`24–36` panels, gối đầu 1 panel)** để vừa phân loại `active` / `skip`, vừa xác định vùng crop, vừa viết `script.json` 1:1.
- Mở ảnh gốc trong `panels/panel_*.jpg` khi chữ thoại quá nhỏ hoặc bị mờ.
- **Crop 4 cạnh:** Loại bỏ viền trắng, khung viền, watermark và box chat/thoại ở mép ảnh để tập trung sát vào gương mặt, biểu cảm và hành động nhân vật. Vì box thoại đã bị cắt khỏi khung hình render, lời bình tiếng Việt **bắt buộc** phải đọc và lồng đầy đủ thoại nhân vật.

## 2. OCR Đa Ngôn Ngữ & Chống Bịa Đặt
- Đọc chính xác lời thoại từ bóng thoại và hộp dẫn chuyện; đối chiếu đuôi bóng thoại để xác định đúng người nói.
- Không tự bịa chi tiết hoặc tên chiêu thức không có trong tranh. Nếu thoại bị cắt hoặc mơ hồ, gắn `"status": "needs_review"` và tiền tố `[CAN_XAC_MINH: <lý_do>]`.

## 3. Chuyển Động Camera & Khung Hình 16:9 `landscape_fit`
- Chỉ dùng `static`, `slow_pan_down`, `static_focus`.
- Panel cao vượt ngưỡng `1.8×` chiều rộng tự động tách thành các khung ngắn; quãng đường scroll bị giới hạn tối đa `40%` chiều cao panel (`MAX_SCROLL_TRAVEL_FRAC = 0.40`) để tránh kéo dài gây chóng mặt.

## 4. Quy Chuẩn Tạo AI Thumbnail (16:9)
Khi tạo `chapters/1/thumbnail.jpg` hoặc `output/<slug>/feature_thumbnail.jpg`:
- **Ảnh tham chiếu (Bắt buộc):** Luôn đính kèm ảnh panel gốc từ `panels/` để giữ đúng ngoại hình, trang phục, màu tóc và thần thái nhân vật.
- **Tỷ lệ & Bố cục:** Chuẩn `16:9`; đặt nhân vật chính nổi bật một bên/giữa với ánh sáng kịch tính, chừa khoảng trống sạch cho chữ.
- **Caption tiếng Việt:** Rõ nét, tương phản cao, **tuyệt đối không che mặt hoặc mắt nhân vật**.
