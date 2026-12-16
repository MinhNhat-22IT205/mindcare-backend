# Tích hợp Twilio SMS cho MindCare

## Kiến trúc và thay đổi

Trước khi tích hợp, Django đã tạo `RiskEvent`, `RiskCase` và `AlertOutbox` từ cùng giao dịch. Hai loại mục hàng đợi gửi tới người liên hệ và điều phối viên có worker xử lý độc lập. Adapter Twilio cũ gọi HTTP trực tiếp. Webhook HMAC nội bộ chỉ nhận biên nhận theo định dạng MindCare, nên Twilio chưa có điểm nhận callback tương thích.

| Phần | Mã nguồn |
| --- | --- |
| SDK, chính sách theo mode, mẫu thử và chuẩn E.164 | `mindcare/notifications/twilio_provider.py`, `sms_providers.py`, `requirements.txt` |
| Cấu hình, webhook và xác minh liên hệ | `config/settings.py`, `.env.example`, `config/urls.py`, `mindcare/api/twilio_webhook.py`, `risk_safety.py` |
| Chính sách SMS, worker và trạng thái | `mindcare/safety_engine/decision_engine.py`, `templates.py`, `mindcare/notifications/outbox_service.py` |
| Lưu metadata và trả trạng thái lên dashboard | `mindcare/models.py`, `mindcare/migrations/0008_sms_delivery_tracking.py`, `mindcare/services/risk_management.py` |
| Lệnh kiểm thử và tra cứu | `mindcare/management/commands/test_sms.py`, `query_twilio_sms.py`, worker `process_alert_outbox` hiện có |
| React | `src/components/RiskManagementDashboard.tsx`, `TrustedContactsScreen.tsx`, `src/services/apiClient.ts` trong repo frontend |
| Kiểm thử | `mindcare/tests/test_twilio_sms.py`, `mindcare/tests/test_risk_v1.py` |

Chat và nhật ký trả hướng dẫn an toàn ngay sau khi xử lý lượt. Worker gửi các mục đủ điều kiện mà không cần điều phối viên xác nhận trước. `NORMAL`, `SUPPORT` và câu hỏi làm rõ không gửi cảnh báo. Hồ sơ cần duyệt đi theo chính sách thông báo nội bộ. SMS cần sự kiện `URGENT` đã qua quyết định Python và bằng chứng hợp lệ về nguy hiểm tức thời đối với chính người dùng. Trước khi gửi `LIVE`, worker kiểm tra lại sự kiện, trạng thái hồ sơ, xác minh người nhận và quyền cảnh báo còn hiệu lực. Mỗi liên hệ có tối đa một mục SMS cho cùng hồ sơ và chế độ, với khoảng nghỉ áp dụng giữa các hồ sơ. Một loại rủi ro khẩn cấp mới có thể tạo thêm thông báo điều phối viên. SDK chỉ nhận số đích và nội dung từ mẫu đã duyệt `vi-v1`.

## Chế độ và cấu hình

| Chế độ | Cấu hình | Luồng gửi được phép |
| --- | --- | --- |
| `SANDBOX` | `SMS_PROVIDER=SANDBOX`, `LIVE_SMS_ENABLED=false` | Mô phỏng với số `+12025550100` đến `+12025550199`. Lệnh kiểm thử hỗ trợ `--scenario failure`, `retry` và `timeout`. |
| `TWILIO_TRIAL` | `SMS_PROVIDER=TWILIO`, `LIVE_SMS_ENABLED=false` | Lệnh `test_sms` với số đã xác minh trong Console và có trong `TWILIO_TEST_PHONE_ALLOWLIST`. Thân tin là mã mẫu Twilio đã cấu hình. Chat và nhật ký vẫn tạo hồ sơ và thông báo điều phối viên theo chính sách. |
| `LIVE` | `SMS_PROVIDER=TWILIO`, `LIVE_SMS_ENABLED=true` sau khi được phê duyệt | OTP xác minh và SMS cảnh báo đã qua kiểm tra quyền. Chọn Messaging Service, Sender ID chữ-số đã đăng ký hoặc số gửi được phê duyệt. |

Đặt bí mật trong môi trường triển khai hoặc `.env` local. Điền `TWILIO_ACCOUNT_SID` và cặp `TWILIO_API_KEY_SID`/`TWILIO_API_KEY_SECRET` khi dùng API key. Ưu tiên key giới hạn quyền tạo tin và đọc trạng thái nếu tài khoản hỗ trợ. Khi dùng Account SID để xác thực REST, điền `TWILIO_AUTH_TOKEN`. Webhook dùng Auth Token của cùng tài khoản ngay cả khi SDK xác thực REST bằng API key. [Twilio API keys](https://www.twilio.com/docs/iam/api-keys) · [Xác thực webhook](https://www.twilio.com/docs/usage/security)

Trong `LIVE`, `TWILIO_MESSAGING_SERVICE_SID` được ưu tiên khi có giá trị. Nếu dùng sender trực tiếp, đặt `TWILIO_ALPHANUMERIC_SENDER_ID` theo đúng tên đã đăng ký hoặc `TWILIO_FROM_NUMBER` khi dùng số gửi. Với đích Việt Nam, duyệt Sender ID và cả mẫu OTP lẫn mẫu cảnh báo với Twilio trước khi bật. SMS MindCare dùng để nhờ người liên hệ hỏi thăm. Việc vận hành dịch vụ cấp cứu thuộc phạm vi sử dụng bị Twilio hạn chế. [Quy định SMS cho Việt Nam](https://www.twilio.com/en-us/guidelines/vn/sms) · [Các loại SMS bị hạn chế](https://help.twilio.com/articles/223181808-Restricted-SMS-message-types-using-Twilio)

`SMS_MAX_RETRIES=3` cho tối đa bốn lần thử tính cả lần đầu. `SMS_COOLDOWN_SECONDS=3600` đặt khoảng nghỉ giữa các hồ sơ. HTTP `429` và hết thời gian kết nối trước khi gửi có thể được thử lại với khoảng chờ tăng dần. Nếu kết quả không rõ sau khi gửi yêu cầu, worker đặt `DELIVERY_UNKNOWN` để tránh trùng tin. [Twilio HTTP 429](https://www.twilio.com/docs/api/errors/20429)

## Kiểm thử bằng Console

1. Trong Twilio Console, mở **Communications → Send an SMS**. Xác minh số thử nghiệm của bạn và xem request mẫu do Console hiển thị. Tài liệu Trial SMS hiện hành giới hạn người nhận ở số Mỹ đã xác minh. Số +84 trong ví dụ lệnh của đặc tả chỉ minh họa định dạng. [Twilio Trial SMS](https://www.twilio.com/docs/usage/trials/try-out-sms)
2. Chọn mẫu được phép, mặc định `sms_internal_alerts`. Cấu hình đúng tên mẫu mà Console tạo trong `TWILIO_TRIAL_TEMPLATE`. Adapter dùng sender do Trial cấp. Điền số E.164 đã xác minh vào `TWILIO_TEST_PHONE_ALLOWLIST`, phân tách bằng dấu phẩy nếu có nhiều số.
3. Chạy từ repo backend bằng môi trường đã cấu hình `TWILIO_TRIAL`. Đối chiếu SID do lệnh in với Console và thiết bị nhận của bạn. Lệnh Trial gửi dữ liệu giả lập và không tạo hồ sơ rủi ro. Có thể dùng lệnh tra cứu để đối chiếu trạng thái ngay cả khi chưa mở webhook công khai.

```powershell
python manage.py test_sms --provider sandbox
python manage.py test_sms --provider twilio --to <SO_E164_DA_XAC_MINH>
python manage.py query_twilio_sms --sid <MESSAGE_SID>
```

## Webhook và hiển thị

`POST /api/webhooks/twilio/sms/status/` nhận form `application/x-www-form-urlencoded` với `MessageSid`, `MessageStatus`, `ErrorCode` nếu có và các tham số Twilio gửi kèm. Đặt `TWILIO_STATUS_CALLBACK_URL` thành URL HTTPS công khai chính xác, gồm dấu `/` cuối và query nếu dùng. Khi thử tunnel, khai báo hostname được phép trong Django/proxy và chuyển tiếp đường dẫn này đến backend. `RequestValidator` nhận URL đã cấu hình và toàn bộ form. Chữ ký sai trả `403`, dữ liệu nhận diện không hợp lệ trả `422`, thiếu cấu hình trả `503`. Callback hợp lệ trả `204`, kể cả khi SID thuộc lệnh Trial hoặc chưa có hàng đợi để đối chiếu. Webhook HMAC nội bộ cũ tiếp tục phục vụ các provider khác. [Chữ ký webhook Twilio](https://www.twilio.com/docs/usage/security) · [Message resource và callback](https://www.twilio.com/docs/messaging/api/message-resource)

Dashboard hiển thị provider, chế độ, số đã che, Message SID, trạng thái gốc, số lần và thời điểm thử, thời điểm chuyển tới, mã lỗi và tình trạng thông báo điều phối viên. `PROVIDER_ACCEPTED`, `SENT` và `DELIVERED` là ba mốc riêng. `DELIVERED` thể hiện biên nhận chuyển tới của Twilio. Callback trùng hoặc đến khác thứ tự không được làm lùi trạng thái. Nếu callback tới trước khi worker lưu SID, chạy `query_twilio_sms` với SID đã lưu để lấy trạng thái cuối từ Twilio. Nếu worker mất phản hồi trước khi có SID, đối chiếu trực tiếp trong Console và tránh tự động gửi lại.

## Triển khai và quay lui

1. Cài dependency từ `requirements.txt`, áp dụng migration `0008_sms_delivery_tracking` bằng `python manage.py migrate`, rồi triển khai backend và frontend với `SANDBOX`. Chạy `python manage.py check` và kiểm thử một mục đến hạn bằng `python manage.py process_alert_outbox --once` trên môi trường cô lập.
2. Trong staging, chạy `python manage.py process_alert_outbox` dưới trình quản lý tiến trình. Dùng lệnh `test_sms` ở `TWILIO_TRIAL` để xác nhận tài khoản, sender, mẫu và số thử nghiệm. Nếu đội vận hành phê duyệt `LIVE`, rà soát điều kiện gửi tới đích thực tế và xác minh lại số người nhận trong LIVE. `LIVE` cần được bật tường minh trên backend và worker. [Twilio Messaging Quickstart](https://www.twilio.com/docs/messaging/quickstart)
3. Khi quay lui, dừng worker đang dùng `LIVE` trước. Đổi cấu hình backend và worker sang `SANDBOX` với `LIVE_SMS_ENABLED=false`, sau đó khởi động lại. SMS còn trong hàng đợi từ chế độ cũ được chặn do lệch mode. Thông báo điều phối viên tiếp tục xử lý. Giữ migration và lịch sử gửi để đối chiếu SID của tin đã tới Twilio. Giữ cấu hình callback của tài khoản cũ trong lúc đối chiếu hoặc xem Messaging Logs trong Console.

## Phạm vi đã kiểm chứng

Kiểm thử Django dùng SQLite và SDK giả lập cho mọi request Twilio. Các ca bao gồm chữ ký callback thật của SDK với token giả lập, thông báo độc lập ở hai chiều lỗi, opt-out, sự kiện chat và nhật ký, retry, trạng thái mơ hồ, lease hết hạn và trùng hồ sơ. Lệnh Sandbox đã chạy thành công. Lượt gửi Trial thật, callback qua HTTPS công khai, sender cho đích production và hành vi trên PostgreSQL staging cần được xác nhận bằng cấu hình riêng của môi trường đó. Độ chính xác phát hiện khẩn cấp vẫn là tiêu chí phê duyệt độc lập với tích hợp SMS. [Benchmark Risk Management V1](../../mindcare-ai/benchmarks/vietnamese/README.md#kiểm-thử-risk-management-v1)
