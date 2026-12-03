# Light kiểm tra input

POST/PATCH check-in và nhật ký chạy `LightAnalysisService.analyze_input` ngay trong transaction lưu và trả `light_analysis`. Không cần worker/OpenRouter, không tự kích hoạt Deep. Dữ liệu gốc vẫn được lưu khi thiếu bối cảnh hoặc có tín hiệu an toàn.

Quy tắc sản phẩm `input-rules-v1`, thang điểm 0–10, xét theo thứ tự:

| Điều kiện | Kết quả |
| --- | --- |
| Nội dung/tiêu đề/câu trả lời có tín hiệu tự hại rõ theo bộ lọc cục bộ | `SAFETY`, alert pending_review, mở kế hoạch an toàn |
| Stress >=8 và lời viết tích cực thuộc tập mẫu đơn giản | `ASK_FOLLOWUP`, different_signals |
| Check-in mood <=2 và ngủ <6 giờ | `ASK_FOLLOWUP`, low_mood_sleep |
| Stress >=8 chưa có bối cảnh | `ASK_FOLLOWUP`, high_stress |
| Check-in thiếu mood/stress | `ASK_FOLLOWUP`, missing_scores |
| Nhật ký ít hơn 3 từ hoặc ít hơn 10 chữ cái | `ASK_FOLLOWUP`, limited_journal |
| Còn lại | `CONTINUE` |

Chỉ hỏi một câu mỗi lượt. Ngưỡng này để gợi ý hỏi thêm, không phải ngưỡng chẩn đoán. Không xác minh đúng/sai, không kết luận người dùng nói dối và không bảo đảm phát hiện mọi nguy hiểm. `truth_verified` luôn false; stress cao đơn lẻ không tạo alert. `sufficient_for_record` chỉ nói về kiểm tra một bản ghi, không nói về độ phủ báo cáo/xu hướng nhiều ngày.

Kiểm tra input vừa gửi chạy cục bộ kể cả khi tắt AI. So sánh với nguồn đã lưu yêu cầu scope AI và cờ bản ghi của cả hai nguồn còn hiệu lực. Dùng check-in và nhật ký gần nhất cùng ngày theo timezone tài khoản. Không đọc/OCR ảnh.

`light_analysis` gồm run_id, source_type/source_id/source_date, decision, question_code/question, response_status, sufficiency_status, missing_fields, safety_alert_id, severity, rules_version và truth_verified.

- `GET /me/input-reviews`: `{items: [...]}`, tối đa 30 câu hỏi mới nhất còn pending, chưa thay đổi nguồn. Khôi phục sau tải lại trang.
- `POST /me/analysis-runs/{run_id}/clarification`: `{action: "answer", answer: "..."}` (không rỗng, tối đa 2.000 ký tự) hoặc `{action: "skip"}`. Trả review mới và kiểm tra an toàn câu trả lời ngay.
- Retry cùng action/nội dung trả kết quả cũ. Gửi khác cho câu hỏi đã đóng trả 409 INPUT_REVIEW_CLOSED; nguồn đã sửa trả 409 INPUT_REVIEW_OUTDATED; khác chủ/không phải review Light trả 404. PATCH nội dung không đổi giữ review cũ, không hỏi lại sau bỏ qua.

Lưu trong AnalysisRun(type=light), AnalysisSource và phiên bản updated_at nguồn. Câu trả lời mã hóa Fernet tại data_quality.input_review.answer_encrypted, không ghi đè điểm số/nhật ký. Bỏ qua vẫn giữ needs_context. Deep chỉ đọc câu trả lời hiện hành của nguồn có quyền và kiểm tra lại phiên bản khi ghi báo cáo. Trả lời/bỏ qua đánh dấu báo cáo Deep phụ thuộc là outdated. Xóa nhật ký xóa review/câu trả lời của bài; export chính chủ giải mã câu trả lời khi include_reports=true. SafetyAlert chỉ chờ xem xét, không tự gửi liên hệ.

Không cần migration mới. Restart web và worker báo cáo để nạp code mới. Worker chỉ cần cho báo cáo Deep; Light input chạy trong request web.

Kiểm thử: `DATABASE_URL='' DJANGO_DEBUG=true python manage.py test mindcare.tests.test_input_analysis`.
