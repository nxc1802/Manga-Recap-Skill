---
name: manga-recap
version: "7.1.0"
description: Tạo kịch bản recap truyện tranh tiếng Việt, lồng tiếng VieNeu-TTS, thumbnail 16:9 và video hoàn chỉnh từ link truyện online hoặc thư mục ảnh local.
---

# Manga Recap (V7.2 Tinh Gọn)

**Coding Agent đảm nhận:** Đọc hiểu hình ảnh (`contact_sheets/` và `panels/`), phân loại `active` / `skip` + cắt mép/box thoại (crop 4 cạnh), OCR đa ngôn ngữ, theo dõi nhân vật (`characters.json`, `story_summary.md`), viết kịch bản `script.json` 1:1 cho từng panel `active`, chọn góc máy, và tạo thumbnail 16:9.  
**Python CLI đảm nhận:** Crawl ảnh, cắt khung VCS + tạo Contact Sheet dọc (`400×640`), VieNeu-TTS v3 Turbo, render FFmpeg 16:9 `landscape_fit` (kèm logo watermark & phụ đề), điều phối 3 Cloud GPU backend ngang hàng (**Marimo**, **Kaggle Dual-T4**, **Google Colab**), lưu trữ Hugging Face và upload/xác minh YouTube. Toàn bộ dữ liệu series nằm trong `data/projects/<slug>/`.

## Nguyên Tắc Cốt Lõi
- **Không dùng:** LLM/VLM đám mây sáng tạo nội dung, API giọng nói đám mây, mock TTS trong production, luồng compute Local (chỉ chạy TTS/Render trên Cloud: Marimo / Kaggle / Colab), fallback CPU/single-GPU trên Kaggle, hoặc database ngoài.
- **Luôn gọi** `manga-recap ... --json` để nhận trạng thái, `next_action` và lỗi có cấu trúc.

---

## Stage 1 · Thiết Lập Series (6 Nhóm Câu Hỏi — Bắt Buộc Dùng `ask_question`)

**BẮT BUỘC:** Phải gọi tool `ask_question` (KHÔNG hỏi bằng văn bản thuần) để lấy xác nhận của người dùng (`answer_source: "user"`), chỉ bỏ qua mục nào người dùng đã ghi rõ trong prompt. Mọi câu hỏi đều phải đặt lựa chọn `(Recommended)` ở **vị trí đầu tiên**:
1. **Nguồn truyện & Dải chương (`Q01`):** Link truyện hoặc thư mục ảnh + dải chương (vd: `1-10`).
2. **Giọng đọc & Tốc độ (`Q03`, `Q04`):** `options`: `["(Recommended) Ngọc Huyền (1.0x)", "Ngọc Huyền (1.1x)", "Giọng khác trong catalog"]`.
3. **Phụ đề & Nhạc nền (`Q05`, `Q10`):** `options`: `["(Recommended) Có phụ đề + Không BGM", "Có phụ đề + Có BGM", "Không phụ đề + Không BGM"]`.
4. **Chất lượng & Compute (`Q09`, `Q02`):** `options`: `["(Recommended) 1080p Final + Marimo GPU", "1080p Final + Kaggle Dual-T4", "1080p Final + Google Colab T4", "720p Preview + Marimo / Kaggle / Colab"]`.
5. **Xuất bản & Logo (`Q08`):** `options`: `["(Recommended) Không upload + Gắn logo mặc định", "Upload YouTube (chọn kênh + chế độ)", "Không upload + Không logo"]`.
6. **Lưu trữ & Trung chuyển (`Q11`):** `options`: `["(Recommended) Hugging Face Archive", "Local (tải trực tiếp)", "Google Drive (sắp hỗ trợ)"]`.
   - Khi chọn **Hugging Face Archive** (mặc định), `HF_TOKEN` từ local (`.env`/env) được tự động đẩy lên Marimo để Marimo upload `results.tar` lên HF và local kéo về qua HF download (`kernel->hf`).

- **Nếu `Q02` chọn `marimo`:** Ngay sau đợt câu hỏi đầu tiên, **luôn hỏi tiếp** người dùng để yêu cầu **Marimo URL + Auth Token mới** (chỉ bỏ qua nếu người dùng đã dán trực tiếp URL + Token trong chính cuộc hội thoại hiện tại; **tuyệt đối không tự dùng lại `data/.marimo_config.json` cũ**). Sau khi nhận, lưu bằng `MarimoCloudService.save_config(url, token)` và gọi `MarimoCloudService().probe()` xác nhận kết nối sống rồi mới sang Stage 2.

Lưu cấu hình (`setup record` + `voice_selection.json`), chỉ kiểm tra tồn tại file logo (`data/watermarks/<alias>.*`) và file BGM (nếu có).

---

## Stage 2 · Chuẩn Bị Chương 1 (`prepare` — Thuần Python)

```bash
manga-recap prepare --project <slug> --chapter 1 --json
```
Chạy thuần Python: `crawl` ảnh gốc → `segment` theo trục dọc VCS → tạo lưới ảnh dọc `contact_sheets/` (`400×640`, 12 ô/sheet). Không tốn token AI ở bước này.

---

## Stage 3 · Viết Kịch Bản Chương 1 (`script.json` — Đọc 1 Lần Duy Nhất)

Đọc `characters.json`, `story_summary.md`, `manifest.json` và xem `contact_sheets/`:
- Tài liệu hướng dẫn: [Thị giác & Thumbnail](references/vision.md) · [Kịch bản tiếng Việt](references/narration.md) · [Nhân vật & Mạch truyện](references/characters.md) · [Mẫu script.json](templates/script.json.template)
- **Đọc 1 lần duy nhất:** Xem `contact_sheets/` theo từng cụm **2–3 sheet (`24–36` panels, gối đầu 1 panel)** để vừa phân loại `active`/`skip`, vừa chọn crop (`crop_edges_pct` cắt bỏ triệt để box chat, bóng thoại, hộp dẫn chuyện và khoảng trắng thừa kéo dài panel, chỉ giữ artwork nhân vật/hành động chính), vừa viết thẳng `script.json`.
- **Chuẩn 1:1 từng panel `active`:** Mỗi panel `active` có 1 phân đoạn riêng gồm **Mô tả bối cảnh/biểu cảm/hành động + Lồng thoại trực tiếp của nhân vật** (không gom/tóm tắt sơ lược nhiều panel).
- Chỉ dùng `voice_strategy: "single_narrator"` và `camera_motion` thuộc `static`, `slow_pan_down`, `static_focus`.
- Lưu `chapters/1/panel_plan.json` (gồm phân loại `active`/`skip` và `crop_edges_pct`), chạy `manga-recap repack --project <slug> --chapter 1 --json`.
- **Điểm chặn Tall Panel (`H/W >= 3.0`):** Sau `repack`, bắt buộc kiểm tra `aspect_review.needs_review == false`. Mọi panel trong `review_tall_panels` phải được xử lý bằng `op: "split_at"` hoặc `tall_resolution: "single_focus_clamp"` (kèm `focus_regions` / `crop_edges_pct`) rồi chạy lại `repack`; nếu còn panel chưa xử lý, `validate`, `preview`, `approve` và `produce` đều sẽ chặn.
- Lưu `chapters/1/script.json`, cập nhật `characters.json` & `story_summary.md`, rồi kiểm tra:
  ```bash
  manga-recap validate --project <slug> --chapter 1 --json
  ```

---

## Stage 4 · Preview Chương 1 (`preview`)

```bash
manga-recap preview --project <slug> --chapter 1 --json
```
Render `chapters/1/video/preview.mp4` (đã gắn Logo Watermark + Phụ đề + BGM nếu bật). Nếu `Q08` có upload YouTube, Agent tạo `chapters/1/thumbnail.jpg` (16:9, đính kèm ảnh panel gốc trong `panels/` làm reference).

---

## Stage 5 · Cổng Duyệt Chương 1 (`review-pack` + `approve`)

Chạy `manga-recap review-pack --project <slug> --chapter 1 --json`, kiểm tra `review_pack.md` đảm bảo `unresolved_tall_panels_count == 0`, rồi dừng lại và gửi trực tiếp `chapters/1/video/preview.mp4` + `review_pack.md` (và `chapters/1/thumbnail.jpg` nếu có) cho người dùng duyệt. Sau khi người dùng đồng ý, chạy `approve` để chốt Chương 1.

---

## Stage 6 · Chuẩn Bị & Viết Các Chương Còn Lại (Batch 5 Chương + Pipelining)

Với dải `> 5` chương, chia thành từng **batch 5 chương/subagent** chạy nối tiếp:
- Mỗi subagent chỉ đọc `characters.json` và `story_summary.md` từ batch trước (không đọc lại `script.json` cũ) → chạy `prepare` → đọc `contact_sheets/` 1 lần → lập `panel_plan.json` + `repack` → **kiểm tra `aspect_review.needs_review == false`** (xử lý toàn bộ `review_tall_panels` bằng `split_at` hoặc `single_focus_clamp`) → viết `script.json` 1:1 → `validate` → `review-pack` (báo cáo nếu còn panel cần chú ý) → cập nhật `characters.json` & `story_summary.md` rồi kết thúc.
- Ngay khi Batch `k` validate xong (không còn tall panel chưa xử lý), đẩy ngay lên Cloud GPU backend đã chọn (`marimo`, `kaggle`, hoặc `colab`) trong lúc subagent tiếp theo viết Batch `k+1`.

---

## Stage 7 · Render Toàn Bộ & Ghép Video (`produce --compile`)

```bash
manga-recap produce --project <slug> --chapters <range> --compile --json
```
- Chương 1 promote thẳng `preview.mp4` thành `final.mp4`.
- Các chương `2..N` chạy qua Cloud GPU backend đã chọn ở `Q02` (`marimo`, `kaggle` với `queue_timeout = 900s` + `cloud resume`, hoặc `colab`), tự tải `final.mp4` và ghép thành `output/<slug>/<slug>_full_recap.mp4`.

---

## Stage 8 · Xuất Bản & Lưu Trữ (`publish` + Hỏi Duyệt Archive/Clean)

1. **YouTube:** Tạo SEO metadata (`manga-recap publish -p <slug> -c <N-or-feature> --action metadata --json`), upload và xác minh (`--action verify`).
2. **Archive & Clean (Hỏi User Approve):** Sau khi xong Stage 7/8, **chủ động gọi `ask_question`** để hỏi người dùng (`options`: `["(Recommended) Archive lên Hugging Face & xóa raw", "Chỉ Archive lên Hugging Face", "Không làm gì cả"]`):
   ```bash
   manga-recap archive push --project <slug> --json
   manga-recap archive verify --project <slug> --json
   manga-recap clean --project <slug> --no-dry-run --confirm-project <slug> --purge-raw --json
   ```
