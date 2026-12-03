# Activity diagram Chat AI — 30/11/2026

[Tải PDF 5 trang, A3 ngang](MindCare-Chat-AI-Activity-Diagram.pdf). PDF dùng vector và font nhúng, có thể phóng to hoặc đưa vào báo cáo. `activity-01.svg` đến `activity-05.svg` là bản từng trang; `report.html` là bản xem trên trình duyệt.

## Phạm vi đã hoàn thiện

- [x] FE đối soát request khi timeout/mất mạng; gửi lại dùng cùng ID sau khi kiểm tra trạng thái.
- [x] BE đóng lượt quá hạn bằng phản hồi gián đoạn; không gọi lại model, không ghi đè khi kết quả cũ đến muộn.
- [x] Tạo, chọn, đổi tên, xóa phiên; khôi phục lịch sử và lượt đang chờ sau reload.
- [x] Lưu và áp dụng tùy chọn câu hỏi tiếp nối.
- [x] Lưu feedback hữu ích và trạng thái gợi ý; khôi phục qua lịch sử.
- [x] Trả proposal check-in qua API gửi tin, lịch sử và đối soát.
- [x] Sửa, xác nhận hoặc từ chối proposal; chặn ghi đè số liệu check-in xung đột.

Đây là phạm vi các ô đỏ đã thống nhất. Streaming, RAG, insight card, hệ thống L0–L4/PHQ/GAD và SOS/vị trí không thuộc đợt này. Không cần migration mới cho các thay đổi chat.

## Các trang

1. Gửi tin: xác thực → lưu user → safety/context → một lần suy luận ESConv → hậu kiểm/fallback → lưu assistant.
2. Mất kết nối/reload: đối soát → chờ, gửi lại hoặc phục hồi lượt quá hạn.
3. Quản lý phiên và tùy chọn hỏi tiếp.
4. Đề xuất check-in → chỉnh sửa → xác nhận/từ chối → kiểm tra xung đột → lưu.
5. Feedback → validate → lưu → khôi phục khi mở lại phiên.

Các lane phân trách nhiệm FE/BE/model hoặc người dùng/FE/BE. Hộp bo góc là hoạt động, hình thoi là điều kiện/hợp nhất, nhãn trong ngoặc vuông là điều kiện nhánh. Các sơ đồ mô tả luồng đã triển khai, không gắn màu đỏ cho nhóm mở rộng ngoài phạm vi.

## Tạo lại PDF

Từ thư mục backend, dùng Python 3.12+, Node 22+ và Chrome:

```bash
python3 docs/chat-activity/generate.py
google-chrome --headless --remote-debugging-address=127.0.0.1 --remote-debugging-port=9267 --user-data-dir=/tmp/mindcare-chat-pdf about:blank
```

Giữ Chrome chạy, rồi ở terminal khác:

```bash
node docs/chat-activity/print.mjs
```

Script chờ font, co chữ vừa hộp, lưu SVG đã căn chữ và in PDF A3 ngang. Có thể mở `report.html` rồi in thủ công với nền màu, không bật header/footer của trình duyệt.

## Kiểm thử

Backend: toàn bộ 153 tests đã qua; kiểm tra lại nhóm chat/API 79 tests sau cập nhật hợp đồng Swagger. Frontend: 33 tests adapter, TypeScript và build production đã qua.

E2E Chrome dùng `mindcare.tests.chat_e2e_settings`, SQLite riêng trong `/tmp`, responder giả lập. Đã kiểm tra phiên, followup, sửa/xác nhận check-in, feedback, mất response sau commit, retry không trùng, reload phục hồi, xung đột tab khác giữ bản nháp và bố cục 1440/390/320px.

Chạy lại E2E (mỗi server ở terminal riêng):

```bash
# Từ backend
DATABASE_URL='' ../venv/bin/python manage.py migrate --settings=mindcare.tests.chat_e2e_settings
DATABASE_URL='' ../venv/bin/python manage.py runserver 127.0.0.1:8137 --settings=mindcare.tests.chat_e2e_settings --noreload
# Từ frontend, Node 22+
BACKEND_PROXY_TARGET=http://127.0.0.1:8137 node node_modules/vite/bin/vite.js --port 3037 --host 127.0.0.1
# Chrome debug 9267 như trên; từ frontend:
node tests/chat.e2e.mjs
```

Các kiểm thử này không xác nhận dịch vụ model thật đang hoạt động và chưa kiểm tra đồng thời trên PostgreSQL production. Thiết lập kiểm thử chỉ dùng cục bộ, không dùng để triển khai. Build còn cảnh báo kích thước bundle hiện có.
