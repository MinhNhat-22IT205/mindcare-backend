# Hướng dẫn phát triển

## Yêu cầu

- Python 3.12 trở lên
- `venv` (được tích hợp sẵn trong Python)

## Tạo môi trường và cài dependencies

Tại thư mục gốc của repository, tạo virtual environment:

```bash
python3 -m venv .venv
```

Kích hoạt môi trường:

- Linux/macOS:
  ```bash
  source .venv/bin/activate
  ```
- Windows PowerShell:
  ```powershell
  .venv\Scripts\Activate.ps1
  ```

Cài dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## Chạy ứng dụng

Chạy database migrations:

```bash
python manage.py migrate
```

Khởi động Django development server:

```bash
python manage.py runserver
```

Mở http://127.0.0.1:8000 trong trình duyệt. Dừng server bằng `Ctrl+C` và thoát virtual environment bằng `deactivate`.

## Biến môi trường tùy chọn

- `DJANGO_SECRET_KEY`: secret key cho Django. Khi không đặt, ứng dụng dùng giá trị mặc định dành cho phát triển.
- `DJANGO_ALLOWED_HOSTS`: danh sách hostname phân tách bằng dấu phẩy; mặc định là `localhost,127.0.0.1`.

## Kết nối Neon PostgreSQL

Tạo file `.env` ở thư mục gốc dự án (file này đã được Git bỏ qua) và đặt connection string lấy từ Neon:

```env
DATABASE_URL="postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require"
```

Thay các giá trị mẫu bằng connection string của Neon. Nếu mật khẩu có ký tự đặc biệt, dùng URL-encoded connection string do Neon cung cấp. Cài lại dependencies nếu chưa cài `psycopg` và `python-dotenv`:

```bash
pip install -r requirements.txt
```

Sau đó chạy migration như bình thường:

```bash
python manage.py migrate
```

Khi chưa đặt `DATABASE_URL`, ứng dụng tiếp tục dùng SQLite cục bộ.

## Cấu hình service phân tích

Policy Light/Deep có thể điều chỉnh bằng biến môi trường:

- `MINDCARE_LIGHT_WINDOW_DAYS`, `MINDCARE_COMPARISON_WINDOW_DAYS`
- `MINDCARE_CHANGE_THRESHOLD`, `MINDCARE_CHANGE_METRICS`
- `MINDCARE_LIGHT_MINIMUM_CHECKINS`, `MINDCARE_DEEP_MINIMUM_CHECKINS`
- `MINDCARE_CHAT_BATCH_SIZE`, `MINDCARE_CHAT_BATCH_WINDOW_HOURS`
- `MINDCARE_DEEP_WINDOW_DAYS`, `MINDCARE_WEEKLY_BUCKET_LIMIT`

Các giá trị mặc định nằm trong `config/settings.py`; có thể ghi đè theo môi trường mà không sửa service. `MINDCARE_CHANGE_METRICS` nhận tên các trường của `CheckIn`, phân tách bằng dấu phẩy.

Deep Analysis cần adapter LLM được cấu hình qua `MINDCARE_DEEP_ANALYZER` theo dotted path Python, ví dụ `myapp.analysis.deep_analyzer`. Adapter nhận context dạng dictionary và trả về tối thiểu:

```python
{
    "emotion_summary": {},
    "concern_level": "...",
    "summary": "...",
    "recommendations": [],
    "contributing_factors": [],  # tùy chọn
    "dangerous_signals": [],    # tùy chọn
}
```

### Báo cáo AI trong Thống kê — model miễn phí qua OpenRouter

Backend mặc định dùng `mindcare.integrations.openrouter_reports.analyze` và hàng đợi
bền vững trong bảng `analysis_runs`. Không cần cài thêm SDK, Redis hoặc Celery.

Thêm vào `.env` của **backend** (tham khảo `.env.example`):

```dotenv
OPENROUTER_API_KEY=YOUR_OPENROUTER_KEY
OPENROUTER_REPORT_MODEL=
OPENROUTER_REPORT_TIMEOUT_SECONDS=90
OPENROUTER_REPORT_MAX_TOKENS=2400
```

`OPENROUTER_REPORT_MODEL` để trống sẽ chọn một model văn bản `:free` từ danh sách
OpenRouter hiện tại, ưu tiên hỗ trợ JSON và context lớn. Có thể điền ID cụ thể để
ghim model, ví dụ `nvidia/nemotron-3-ultra-550b-a55b:free`. Adapter hỗ trợ nhiều hãng,
kiểm tra input/output dạng text, hậu tố `:free`, giá input/output bằng 0 và gửi giới hạn
`provider.max_price` bằng 0. Nếu model đã ghim không khả dụng, job thất bại với
`REPORT_MODEL_UNAVAILABLE`; không chuyển model tính phí hoặc đổi model đã ghim.
Danh sách free thay đổi theo OpenRouter; API key không bảo đảm có model khả dụng.

Model hỗ trợ `response_format` sẽ nhận yêu cầu JSON; các model còn lại nhận prompt
yêu cầu JSON và đều phải qua cùng bước kiểm tra cấu trúc trước khi lưu. Với model
hỗ trợ điều khiển reasoning, adapter tắt reasoning để dành token cho báo cáo.

Trang [NVIDIA Nemotron 3 Ultra Free](https://openrouter.ai/nvidia/nemotron-3-ultra-550b-a55b:free)
yêu cầu không gửi thông tin bí mật/dữ liệu cá nhân và thông báo có ghi log sử dụng.
Dùng dữ liệu giả khi kiểm thử; cần xét chính sách endpoint trước khi dùng dữ liệu
nhật ký/chat thật. Quyền AI trong ứng dụng không thay thế chính sách của provider.

Khởi động lại web server, rồi chạy **terminal/process riêng**, dùng cùng môi trường
và database với Django:

```bash
python manage.py process_analysis_jobs
```

Worker không tự reload khi sửa `.env` hoặc mã Python. Sau khi đổi model hay adapter,
dừng worker cũ bằng `Ctrl+C` rồi chạy lại lệnh trên; khởi động lại web server riêng
không cập nhật worker. Dòng `AI report worker ready` in PID và model mà tiến trình
thực sự đã nạp, không in API key. Log job lỗi có `code`, `model`, `error_type` để
phân biệt cấu hình cũ với lỗi từ OpenRouter.

Chạy một lần để xử lý hết các job đang chờ, phù hợp smoke test hoặc scheduler:

```bash
python manage.py process_analysis_jobs --once
```

Khi deploy, chạy lệnh worker dưới process supervisor cùng web server. Job `queued`
vẫn nằm trong database nếu worker chưa chạy hoặc restart. Worker nhận từng job
bằng conditional UPDATE để tránh suy luận lặp khi có nhiều worker. Job `running`
bị bỏ dở quá 10 phút được chuyển sang `failed`; người dùng có thể tạo lại.
Không tự retry các lỗi upstream để tránh dùng hết hạn mức miễn phí.

Trong ứng dụng, bật các quyền AI cần dùng tại Cài đặt và cờ cho phép trên check-in/
nhật ký, rồi mở **Thống kê → chọn 7/30 ngày → Tạo báo cáo**. Không tự cấp consent.
Client gửi `POST /api/v1/me/analysis-runs` với `{"analysis_type":"deep","window_days":7}`.
Backend tính khoảng theo múi giờ tài khoản; check-in lấy theo `checkin_date`, nhật ký
theo `experienced_at`, chat theo `created_at`. Báo cáo ghi rõ khoảng thời gian thực tế.
Tối đa một deep job đang chờ/chạy cho mỗi người dùng; client khôi phục trạng thái
khi quay lại màn hình và lấy báo cáo sau khi hoàn tất.

Chỉ dữ liệu có quyền mới rời backend. Adapter giới hạn số bản ghi/độ dài văn bản và
ghi rõ việc rút gọn; không gửi ảnh nhật ký, email, tên hoặc ID bản ghi cho model.
Backend tự tính trend, lưu phiên bản model và nguồn đã dùng. Thay đổi/xóa nguồn
hoặc thu hồi quyền trong lúc inference sẽ loại bỏ kết quả cũ. Network IO chạy ngoài
transaction, transaction ngắn dùng để kiểm tra lại nguồn và lưu báo cáo.

Các lỗi hiển thị qua `failure_code` của job: `REPORT_RATE_LIMITED`,
`REPORT_MODEL_UNAVAILABLE`, `REPORT_TIMEOUT`, `REPORT_PROVIDER_UNAVAILABLE`,
`REPORT_INVALID_OUTPUT`, `REPORT_NO_DATA`, `REPORT_CONTEXT_TOO_LONG`,
`REPORT_DATA_CHANGED`, `CONSENT_REQUIRED`. Thiếu key trả `503 REPORT_NOT_CONFIGURED`
trước khi tạo job. Không lưu/log prompt, response lỗi thô hoặc API key.

Kiểm thử không gọi OpenRouter, dùng database SQLite tạm:

```bash
DATABASE_URL='' python manage.py test mindcare.tests.test_ai_reports --noinput
```

Hợp đồng tích hợp: [Chat Completions](https://openrouter.ai/docs/api/reference/overview),
[Provider routing](https://openrouter.ai/docs/guides/routing/provider-selection),
[Danh sách model hiện tại](https://openrouter.ai/api/v1/models).

Safety screening mặc định dùng `mindcare.services.chat_safety.detect_safety`, là policy chạy cục bộ trên từng tin nhắn. Output guard mặc định cũng chạy cục bộ. Các quy tắc nhận diện tín hiệu rõ ràng, không đưa ra đánh giá an toàn lâm sàng khi không có match. Có thể thay bằng policy nội bộ qua dotted path; detector/guard cho luồng ESConv phải chạy cục bộ, không gọi thêm LLM. Thiếu policy hoặc policy lỗi thì API trả `503 SAFETY_DETECTOR_UNAVAILABLE` và không lưu lượt chat dở dang.

## AI Chat ESConv — một model, một lượt suy luận

Chat gọi **meta-llama/Llama-3.1-8B-Instruct + adapter navidmadani/esconv_sra_llama3_8b** tại deployment Modal `mindcare-esconv/MindCare.generate`. Model tự chọn stage, chọn strategy rồi sinh phản hồi trong cùng một lần `generate`. Backend xử lý safety/context/output validation bằng code, không gọi thêm model để phân loại, tóm tắt history, sửa JSON hoặc sinh lại. Adapter `mindcare.integrations.modal_esconv.respond` POST JSON trực tiếp bằng thư viện chuẩn Python, không cần SDK Modal trong backend. Adapter Gradio cũ được giữ để tương thích, chỉ sử dụng khi cấu hình tường minh.

### Tham khảo triển khai Gradio Space cũ

Nếu Space vẫn dùng API POC `/generate(message, strategy)`, endpoint đó chưa nhận history và chưa trả stage/strategy. Repository có mã Space tại `deploy/huggingface_space/`; chuẩn bị thư mục phát hành bằng:

```bash
python manage.py prepare_esconv_space --output /tmp/mindcare-esconv-space
```

Lệnh tạo 4 file (`app.py`, `chat_contract.py`, `requirements.txt`, `README.md`) trong thư mục trống; không upload, không thay Space đang chạy và không sao chép secrets. Sau khi kiểm tra, đưa 4 file này lên Space `VietCristal/mindcare-esconv` để triển khai endpoint `/generate_chat`. Giữ `HF_TOKEN` trong Space Secrets và quyền truy cập Llama hiện có. Space dùng một base model với adapter ESConv đã có, không huấn luyện thêm.

Space mặc định dùng `MAX_INPUT_TOKENS=8192`, `MAX_NEW_TOKENS=512`. Backend dùng giới hạn input tương ứng, ước lượng bảo thủ bằng số byte UTF-8 và phần dự phòng cho chat template; Space kiểm tra lại số token thực tế trước inference. Cách này có thể loại bớt history sớm hơn tokenizer thực tế nhưng không tự cắt tin nhắn hiện tại. System prompt + message vượt ngân sách → `422 CONTEXT_TOO_LONG`.

Space ràng buộc JSON ngay khi model chọn token bằng `lm-format-enforcer`; stage/strategy vẫn do model chọn trong cùng lần `generate`. Mặc định `MAX_RESPONSE_CHARS=600` trên Space để dành token cho các field JSON và phần kết thúc; API vẫn chấp nhận text tối đa 4000 ký tự. Sau khi cập nhật bản vá, upload đủ cả 4 file, gồm `requirements.txt` và `chat_contract.py`, để dependency/schema đồng bộ.

Model được đặt trên CUDA và bộ chỉ mục tokenizer cho JSON được nạp trong process chính, trước khi mở Gradio queue. Không nạp chúng bên trong `@spaces.GPU`: ZeroGPU có thể tạo worker mới cho mỗi lượt, khiến cache Python trong worker không tránh được việc nạp checkpoint lại. Cách chuẩn bị lúc khởi động tuân theo [hướng dẫn ZeroGPU](https://huggingface.co/docs/hub/en/spaces-zerogpu#model-loading). Space mất thời gian nạp lúc khởi động; chờ log `esconv_ready` trước khi thử API.

Khi nạp adapter PEFT ở startup, phải truyền `torch_device="cpu"` để đọc file trọng số qua CPU rồi chép vào các layer của base model. ZeroGPU báo CUDA khả dụng trong chế độ mô phỏng; nếu bỏ tham số này, PEFT/safetensors có thể gọi CUDA thật trước khi được cấp GPU và dừng sau khi tải `adapter_model.safetensors` ([PEFT #3793](https://github.com/huggingface/peft/issues/3793)). Model vẫn suy luận trên GPU; không đưa việc nạp lại vào mỗi request để tránh lỗi này.

### Cấu hình backend với Modal (02/12/2026)

Trong `.env` (đã được Git bỏ qua), hoặc biến môi trường của dịch vụ backend:

```env
MINDCARE_CHAT_RESPONDER=mindcare.integrations.modal_esconv.respond
AI_MODEL_URL=https://nhatminhledao2004--mindcare-esconv-mindcare-generate.us-east.modal.run
MODAL_PROXY_KEY=<workspace proxy key>
MODAL_PROXY_SECRET=<workspace proxy secret>
MINDCARE_ESCONV_MODEL_REF=modal:mindcare-esconv/MindCare.generate
MINDCARE_ESCONV_TIMEOUT_SECONDS=300
MINDCARE_CHAT_MAX_INPUT_TOKENS=8192
MINDCARE_CHAT_MAX_OUTPUT_CHARS=4000
MINDCARE_SAFETY_DETECTOR=mindcare.services.chat_safety.detect_safety
MINDCARE_CHAT_OUTPUT_GUARD=mindcare.services.chat_safety.guard_output
```

Giữ nguyên `MINDCARE_DATA_ENCRYPTION_KEY` hiện có. Proxy Tokens dùng header `Modal-Key` và `Modal-Secret`, khác token deploy Modal; xem [tài liệu xác thực Modal](https://modal.com/docs/guide/webhook-proxy-auth). Credentials chỉ ở BE, không đặt trong `VITE_*`. Biến môi trường đã export được ưu tiên hơn `.env`; cập nhật cả cấu hình hosting nếu đang override responder cũ.

BE gửi đúng `{messages, prompt_version}`; Modal trả object `{stage, strategy, response}`. Không thêm wrapper `data`, không thêm `/gradio_api/call/...`. Chỉ POST một lần, không retry inference. Modal có thể trả HTTP 303 sau 150 giây: BE chỉ GET URL kết quả cùng host/path, có query, trong thời hạn ban đầu; không gửi lại POST hoặc chuyển credentials sang host khác ([Modal request timeouts](https://modal.com/docs/guide/webhook-timeouts)). Hậu kiểm safety/consent và fallback giữ nguyên. Lỗi HTTP chỉ lưu mã đã cho phép, không chuyển raw error hoặc secret sang FE.

Deployment dùng `min_containers=0`, nên lượt đầu có thể phải đợi nạp model. Timeout BE là 300 giây; phục hồi lượt bị bỏ dở chỉ sau max(180, 300 + 30) = 330 giây. FE có thể chuyển sang đối soát trước khi model trả về, không gửi thêm lượt inference. Khi chạy bằng worker/proxy, cấu hình thời hạn worker ít nhất 330 giây để không bị dừng ở mức mặc định ngắn hơn.

Engine Modal đã được tối ưu BF16 + gộp LoRA + SDPA trên cùng L4. Sáu lượt thử liên tiếp sau khi đã nạp model mất 3,427–6,369 giây (trung vị 5,139 giây), đo BE → provider, không bao gồm DB/browser. Đây là số đo khi GPU còn chạy, không đại diện cho lượt đầu sau khi GPU đã tắt.

Sau phản ánh chờ 50 giây, deployment được bổ sung GPU memory snapshot: nạp model/gộp LoRA/khởi tạo decoder và chạy warmup bằng câu giả trước khi chụp, rồi khôi phục trạng thái đó khi container mới khởi động. Giữ `min_containers=0`, `scaledown_window=30`, cùng L4 và giới hạn một container theo lựa chọn tiết kiệm. Không đổi URL hoặc cấu hình BE/FE.

Đo thật ngày 02/12/2026, xác nhận số container/running input/backlog đều bằng 0 trước khi gọi: hai lượt BE → provider mất 34,018 và 19,703 giây; lượt tiếp theo khi GPU còn chạy mất 3,648–3,892 giây. Kiểm tra qua Django chat API với SQLite tạm và Modal thật: cold 18,569 giây, tin tiếp theo 3,755 giây, đều HTTP 201/status `ok`, lưu đủ 2 rồi 4 tin nhắn. Số đo API gồm xử lý/lưu DB thử nghiệm, chưa gồm mạng browser → BE hoặc DB production.

Lượt tạo snapshot đầu tiên mất 72,410 giây; redeploy/loại worker mới có thể cần tạo lại. Snapshot GPU đang ở alpha, không bảo đảm dưới 10 giây hoặc loại bỏ hàng chờ cấp GPU ([Modal memory snapshots](https://modal.com/docs/guide/memory-snapshots)). Số đo và script tái hiện nằm ở `../mindcare-ai/benchmarks/{cold-start,api-cold-start,snapshot-bootstrap}.json`; cách rollback nằm ở `../mindcare-ai/README.md`.

Khởi động lại backend sau khi đổi cấu hình. Kiểm tra một lần bằng câu tổng hợp, không ghi DB:

```bash
python manage.py check_esconv
```

Đã kiểm tra endpoint thật ngày 02/12/2026 bằng câu tổng hợp: trả JSON hợp lệ (`stage=exploration`, `strategy=reflection_of_feelings`, 62 ký tự). Kiểm thử tự động chat/API/transport: 94 tests đạt; kết quả này không phải đánh giá chất lượng tư vấn.

Thành công in `ESConv OK` cùng nhãn stage/strategy và số ký tự; không in credentials hoặc nội dung hội thoại. Đây là kiểm tra kết nối/hợp đồng; kiểm tra API bên dưới vẫn cần để xác nhận safety guard và lưu lịch sử. Không tự chuyển sang Gradio/Groq khi Modal lỗi. Muốn dùng lại Gradio, đặt `MINDCARE_CHAT_RESPONDER=mindcare.integrations.esconv.respond` cùng `MINDCARE_ESCONV_SPACE_URL`, `MINDCARE_ESCONV_API_NAME`, token nếu cần và model ref tương ứng.

### Thử API

Tại Swagger `http://127.0.0.1:8000/api/v1/docs/`:

1. Đăng nhập và gắn JWT Bearer.
2. Tạo session bằng `POST /api/v1/me/chat/sessions` với `{"title":"Thử ESConv"}`.
3. Gửi `POST /api/v1/me/chat/sessions/{session_id}/messages` với `{"message":"Hôm nay mình thấy áp lực vì đồ án.","client_message_id":"demo-001","allow_followup_question":true}`.
4. Response `201` có `assistant_message.content` và metadata `stage`, `strategy`, `status`. `ok` là output hợp lệ; `degraded` là template fallback; `safety_override` là nhánh safety không gọi model. Hai trạng thái fallback có stage/strategy=null. Model/prompt/source/error chi tiết được giữ nội bộ.
5. Gửi tin tiếp theo với ID mới để kiểm tra history; gửi lại cùng ID và payload để nhận đúng kết quả cũ mà không inference lại. Cùng ID nhưng payload khác → `409 DUPLICATE_MESSAGE_CONFLICT`; lượt đang xử lý → `409 MESSAGE_IN_PROGRESS`.
6. Tắt `followup_enabled` của session hoặc gửi `allow_followup_question=false` để ngăn câu hỏi bổ sung. Output vi phạm tùy chọn bị thay bằng fallback, không sinh lại.

History luôn lấy các cặp user/assistant hoàn tất của **chính session**, kể cả khi không có `chat_context`. Bổ sung journal/check-in/report cần `chat_context` và consent tương ứng. Report outdated, nguồn đã sửa/xóa/thu hồi consent bị loại; quyền và version nguồn được kiểm tra lại trước và sau inference. Thiếu dữ liệu không chặn hỗ trợ cảm xúc. Chat ESConv không cần RAG index.

#### Phản hồi lặp sau lời xác nhận

Prompt `esconv-system-v2` bổ sung hướng dẫn tiếp nối khi toàn bộ tin nhắn là một lời xác nhận ngắn như “đúng”, “đúng rồi”, “vâng”, “yes”. Chỉ thêm hướng dẫn nếu có history; các câu như “không đúng” hoặc “đúng nhưng ...” vẫn được xử lý theo toàn bộ nội dung. Khi tắt câu hỏi tiếp nối, hướng dẫn không yêu cầu model hỏi thêm. Wire format giữ nguyên; Modal chấp nhận v1 và v2 để triển khai lần lượt.

Lỗi được đối chiếu với dữ liệu của ảnh báo lỗi: hai assistant message khác ID, trả lời hai user message khác nhau, đều `status=ok`, cùng strategy `restatement_or_paraphrasing`, nội dung giống nhau. Tham chiếu nguồn của lượt trước vẫn hợp lệ. BE trước đây chỉ kiểm tra schema/safety/consent mà không chặn việc model lặp lại lời diễn đạt sau xác nhận.

BE nay so sánh phản hồi với câu assistant gần nhất trong payload khi người dùng xác nhận ngắn. Bỏ qua khác biệt hoa/thường, khoảng trắng, dấu câu nhưng giữ dấu tiếng Việt. Nếu trùng, dùng lời ghi nhận dự phòng, lưu `status=degraded`, nhãn stage/strategy=null và mã nội bộ `REPEATED_MODEL_OUTPUT`; không gọi model lần hai. Đây là kiểm tra lặp nguyên nội dung, chưa phải bộ phát hiện lặp ý bằng cách diễn đạt khác. Idempotency/recovery vẫn trả cùng kết quả đã lưu.

Chạy hồi quy trên dữ liệu giả và SQLite tạm: từ `mindcare-ai`, dùng `../venv/bin/python benchmarks/check_continuity_api.py`. Script gọi Modal thật, thử bật/tắt câu hỏi với history đã bị lặp, kiểm tra lưu đủ cặp tin nhắn và gửi lại cùng ID không phát sinh inference. `check_continuity.py` là kiểm tra output thô của model; model vẫn có thể lặp nên kết quả thô không thay thế kiểm tra lớp bảo vệ BE.

Sau cập nhật, restart worker BE nếu không dùng auto-reload để nạp prompt v2 và lớp kiểm tra mới. Không cần tạo lại session hoặc xóa lịch sử; các tin đã lưu trước bản sửa không bị thay đổi.

Khi gặp `degraded`, xem dòng `esconv_failed code=... phase=... error_type=...` trong Space Logs và `ESConv fallback reason=...` ở terminal backend. `MODEL_LOAD_FAILED` là lỗi nạp model/adapter; `DECODER_SETUP_FAILED` là lỗi chuẩn bị ràng buộc JSON; `GPU_MEMORY_EXHAUSTED` là thiếu bộ nhớ GPU; `MODEL_GENERATION_FAILED` là lỗi generate; `INVALID_MODEL_OUTPUT` là output sai schema; `MODEL_OUTPUT_TRUNCATED` là output chưa hợp lệ khi đã chạm giới hạn token. Log chỉ ghi mã lỗi và số lượng token/ký tự, không ghi nội dung hội thoại. Bản Space cũ chỉ báo “ESConv inference unavailable or output invalid”, nên không đủ bằng chứng phân biệt nguyên nhân từ dòng đó.

Nếu Space dừng trước `esconv_ready`, xem phase cuối trong `esconv_load` (`tokenizer`, `base_model`, `adapter`, `model_eval`) và dòng `esconv_startup_failed`. Field `location` chứa tối đa 8 vị trí mã nguồn (tên file, số dòng, tên hàm), không chứa raw exception, dòng source hay biến cục bộ. Cảnh báo pip chạy bằng root và `torch_dtype` deprecated không tự chứng minh nguyên nhân của `MODEL_LOAD_FAILED`.

Nếu mỗi lượt mất 36–46 giây, thử 3 lượt ngắn bằng dữ liệu giả sau `esconv_ready`. Log `esconv_inference` có `input_tokens`, `output_tokens`, `prepare_seconds`, `generate_seconds`, `total_seconds`; không chứa nội dung. Đây là thời gian bên trong GPU callback, chưa gồm Gradio queue, cấp GPU và mạng. Nếu UI/API chậm hơn nhiều so với `total_seconds`, kiểm tra thời gian chờ bên ngoài callback. Nếu `generate_seconds` chiếm phần lớn, so sánh số token input/output trước khi đổi giới hạn. Checkpoint chỉ được nạp lúc khởi động, không nạp lại giữa các lượt. Bản sửa loại bỏ việc khởi tạo lặp lại, không bảo đảm một độ trễ cố định trên ZeroGPU; giảm mạnh `MAX_NEW_TOKENS` có thể làm JSON bị cắt.

Sau khi sửa lỗi, thử với session mới hoặc `client_message_id` mới. Gửi lại ID của một lượt đã lưu fallback sẽ nhận lại đúng fallback cũ theo cơ chế idempotency.

Backend commit user message trước inference, khóa session khi nhận lượt và ghi kết quả. Hai request không được inference đồng thời cho cùng session. Với PostgreSQL, cơ chế dùng row lock; SQLite xử lý xung đột ghi bằng `MESSAGE_IN_PROGRESS`. Nếu process dừng sau khi lưu user message, FE đối soát bằng `GET /api/v1/me/chat/sessions/{session_id}/requests/{client_message_id}`. Trạng thái gồm `not_found`, `pending`, `stale`, `completed`; GET không ghi dữ liệu. Khi `stale`, FE gọi POST cùng URL để đóng lượt bằng phản hồi gián đoạn đã lưu, không gọi lại model. Ngưỡng hết hạn là max(`MINDCARE_CHAT_RECOVERY_SECONDS`, timeout provider + 30 giây), mặc định cấu hình 180 giây. Kết quả inference đến muộn không ghi đè phản hồi đã phục hồi. FE giữ ID khi gửi lại và khôi phục lượt chờ sau reload. Khi triển khai nhiều process, cấu hình cache dùng chung cho rate limit.

### Light Analysis sau chat

`MINDCARE_CHAT_ANALYSIS_ENQUEUE(message_id)` là adapter enqueue riêng, chỉ được gọi **sau commit** khi `ai_chat` còn hiệu lực. Worker gọi `mindcare.services.chat.process_chat_light_analysis(message_id)`, kiểm tra lại consent rồi chạy Light Analysis có sẵn. Callback trả `False` hoặc ném exception khi không enqueue được. Chưa cấu hình callback → `analysis_queued=false`; không tạo job giả hoặc chặn câu trả lời chat. Light/Deep Analysis là nghiệp vụ riêng, không tăng số lượt suy luận của pipeline chat.

## API `/api/v1`

Swagger UI có tại http://127.0.0.1:8000/api/v1/docs/ và OpenAPI JSON có tại
http://127.0.0.1:8000/api/v1/openapi.json. Swagger tự mở chế độ Try it out và
điền sẵn body/query/path parameter. Bấm **Tạo/đăng nhập tài khoản test** để tạo
tài khoản thử nghiệm, đăng nhập và tự gắn Bearer token cho các API cần xác thực.
Các ID trả về khi tạo check-in, journal, chat session, analysis run, contact hoặc
alert cũng được Swagger ghi nhớ để thay cho ID mẫu ở các request tiếp theo.

Các route trong `API_Doc.md` đã được nối vào Django. Dữ liệu journal, chat, contact, safety plan và lý do yêu cầu hỗ trợ dùng Fernet; trước khi ghi/đọc các dữ liệu đó, đặt `MINDCARE_DATA_ENCRYPTION_KEY` thành một khóa Fernet riêng, lưu ngoài database. Có thể tạo khóa bằng:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Giữ khóa để giải mã dữ liệu cũ; không thay khóa trực tiếp khi đã có dữ liệu. Nếu database đang chứa plaintext từ POC, chạy lệnh `python manage.py encrypt_legacy_data` sau khi đã cấu hình khóa và sao lưu dữ liệu.

Các tích hợp chưa có sẵn trong repository cần cấu hình adapter theo dotted path:

- `MINDCARE_ANALYSIS_ENQUEUE(run_id)`: đưa run đã lưu vào worker; worker gọi `DeepAnalysisService.run_for_queued(run_id)`. Chưa cấu hình thì POST analysis trả 503 và không tạo job treo.
- `MINDCARE_SAFETY_DETECTOR(text)`: policy cục bộ trả `None` hoặc `{severity, reason}` với severity `urgent|needs_review`. Thiếu detector thì gửi chat trả 503.
- `MINDCARE_CHAT_RESPONDER(payload)`: nhận `{messages, prompt_version}`, trả `{stage, strategy, response}` đúng schema trong `mindcare/chat_contract.py`. `MINDCARE_CHAT_OUTPUT_GUARD(text)` chạy cục bộ và phải trả `True`; lỗi dùng template `status=degraded` với nhãn null, không inference lại. Proposal check-in chỉ trích bằng quy tắc từ dữ kiện định lượng rõ ràng, không thêm model call.
- `MINDCARE_ALERT_DELIVERY_ENQUEUE(alert_id)`: đưa delivery vào worker. Worker gọi `deliver_queued_alert(alert_id)` với `MINDCARE_ALERT_SENDER(channel=..., recipient=..., message=...)` đã cấu hình. Worker kiểm tra lại consent và trạng thái contact ngay trước lúc gửi.
- `MINDCARE_PASSWORD_RESET_URL` và `MINDCARE_CONTACT_INVITATION_URL`: URL frontend dùng trong email token; cấu hình SMTP Django và `DEFAULT_FROM_EMAIL` cho luồng email.
- `MINDCARE_RAG_MANIFEST`: đường dẫn manifest JSON đã duyệt cho endpoint trạng thái index; có thể đặt `MINDCARE_RAG_EMBEDDING_MODEL` để từ chối manifest không tương thích.

Rate limit mặc định dùng Django cache. Khi chạy nhiều worker, cấu hình cache dùng chung như Redis và đặt `DJANGO_SECRET_KEY` riêng, không dùng khóa mặc định dành cho môi trường phát triển.
`client_message_id` được chống trùng trong phạm vi một session bằng transaction và khóa session; để bảo đảm exactly-once trên nhiều worker cần thêm ràng buộc/lưu idempotency bền vững. Các adapter và provider nêu trên là điều kiện để chạy đầy đủ luồng AI/RAG/email/delivery; khi chưa cấu hình, endpoint trả trạng thái lỗi hoặc fallback như mô tả, không tạo kết quả AI giả.


Chi tiết kiểm tra input Light mới (API-087/088), ngưỡng, consent và lưu câu trả lời: [LIGHT_ANALYSIS.md](LIGHT_ANALYSIS.md).
