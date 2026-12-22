# Deploy backend lên EC2 bằng Coolify

## Cấu hình ứng dụng

- Repository: `MinhNhat-22IT205/mindcare-backend`, branch `feature/aws-deploy`.
- Build Pack: **Dockerfile**, Base Directory: `/`, Dockerfile Location: `/Dockerfile`.
- Ports Exposes: `8000`. Domain HTTPS trỏ tới cổng này qua proxy Coolify.
- Bật redirect HTTP sang HTTPS tại proxy. Cấu hình HSTS tại proxy khi domain và
  chứng chỉ HTTPS đã hoạt động ổn định.
- Giữ Build Command và Start Command mặc định của Dockerfile.
- Không publish trực tiếp cổng 8000 ra Internet; chỉ proxy Coolify nhận traffic công khai.
- Health check HTTP GET: `/api/v1/openapi.json`, expected status `200`.
  Dùng domain backend làm Host header và thời gian khởi động tối thiểu 30 giây.
- Cấu hình timeout proxy tối thiểu 360 giây nếu sử dụng các API AI chạy lâu.

Image dùng Python 3.12, Gunicorn và user không có quyền root. Static files của
Django admin được collect khi build và phục vụ bằng WhiteNoise. Secrets và dữ liệu
local không được gửi vào Docker build context.

## Biến môi trường runtime trong Coolify

Không import nguyên `.env.example` của local vào production. Nhập các giá trị sau
ở phần Environment Variables, chỉ bật runtime cho secrets:

```dotenv
DJANGO_DEBUG=false
DJANGO_SECRET_KEY=<secret-ngau-nhien-rieng-cho-production>
DJANGO_ALLOWED_HOSTS=api.example.com,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://api.example.com,https://app.example.com
DJANGO_BEHIND_PROXY=true
DATABASE_URL=postgresql://user:password@postgres-host:5432/mindcare
MINDCARE_DATA_ENCRYPTION_KEY=<khoa-ma-hoa-du-lieu-cua-moi-truong>
MINDCARE_AI_MODEL_TARGET=llama
PORT=8000
WEB_CONCURRENCY=2
GUNICORN_THREADS=4
GUNICORN_TIMEOUT=360
GUNICORN_GRACEFUL_TIMEOUT=360
```

Thay domain và thông tin PostgreSQL bằng giá trị thật. PostgreSQL phải truy cập
được từ container, dùng hostname nội bộ của database Coolify hoặc endpoint RDS/Neon;
`localhost` trong container không phải EC2 host. Với database yêu cầu TLS, thêm
`?sslmode=require` vào URL. Không dùng SQLite trong container production vì filesystem
container bị thay thế khi redeploy. PostgreSQL cần persistent volume và backup riêng.

Giữ nguyên `MINDCARE_DATA_ENCRYPTION_KEY` nếu chuyển database hiện có. Secrets AI,
SMTP, Twilio, LiveKit và các feature flag được cấu hình thêm theo `.env.example`.
Đặt `MINDCARE_CONTACT_INVITATION_URL` và `MINDCARE_PASSWORD_RESET_URL` theo URL FE thực tế.
Dockerfile không chứa API key và không cần truyền secret vào bước build.

## Migration và tiến trình nền

Migration chạy một lần cho mỗi release, trước khi mở traffic. Với lần deploy đầu,
khởi tạo container trong lúc domain chưa public, mở Terminal của app trong Coolify:

```sh
python manage.py migrate --noinput
python manage.py check --deploy
```

`check --deploy` vẫn báo W004/W008 nếu HTTPS redirect và HSTS được quản lý tại
proxy thay vì Django; kiểm tra hai thiết lập này trên proxy trước khi mở domain.

Với những lần sau, chạy migration bằng image release mới trong quy trình rollout;
backup database trước khi áp dụng migration. Không override Start Command bằng
`runserver` và không chạy migration từ từng Gunicorn worker.

Các tác vụ nền cần container/service riêng từ cùng image và cùng runtime environment.
Tham khảo `python manage.py <command> --help` để đặt chu kỳ phù hợp:

```sh
python manage.py process_analysis_jobs
python manage.py process_alert_outbox
python manage.py process_consultation_rooms
```

Ba command trên mặc định chạy liên tục. Nếu dùng scheduled task thay service lâu
dài, thêm `--once` để xử lý đợt hiện tại rồi thoát. Tắt HTTP health check cho các
worker vì chúng không mở cổng web. Chỉ bật chức năng tương ứng sau khi đã cấu hình
các tiến trình này.

### Tạo worker trên Coolify bằng Docker build target

Dockerfile cung cấp các target sau. Nếu để trống target, image mặc định vẫn chạy web.

| Tên resource gợi ý | Docker build target | Tiến trình |
| --- | --- | --- |
| `mindcare-analysis-worker` | `analysis-worker` | `python manage.py process_analysis_jobs` |
| `mindcare-alert-worker` | `alert-worker` | `python manage.py process_alert_outbox` |
| `mindcare-consultation-worker` | `consultation-worker` | `python manage.py process_consultation_rooms` |
| `mindcare-backend` | `web` hoặc để trống | Gunicorn web API |

Với mỗi worker cần sử dụng:

1. Trong cùng project/environment của backend, tạo Git application mới, chọn
   repository `MinhNhat-22IT205/mindcare-backend`, branch `feature/aws-deploy`.
2. Chọn Build Pack `Dockerfile`, Base Directory `/`, Dockerfile Location `/Dockerfile`.
3. Vào General, đặt **Docker build target stage** đúng tên target ở bảng trên.
   Giữ các command override trống vì CMD đã được định nghĩa trong từng target.
4. Xóa domain tự sinh trong Domains. Không cấu hình public port mapping. Nếu form
   bắt buộc Ports Exposes thì có thể giữ `8000`; worker không mở listener HTTP và
   không cần mở port mới trong EC2 Security Group.
5. Tắt HTTP Healthcheck; bỏ các deployment command migration nếu duplicate resource web.
6. Copy runtime environment từ backend hoặc dùng shared variables. Giữ giống hệt
   `DATABASE_URL`, `DJANGO_SECRET_KEY`, `MINDCARE_DATA_ENCRYPTION_KEY`, feature flags
   và provider config; secret chỉ cần runtime. Worker phải kết nối được cùng PostgreSQL
   và dùng schema đã migrate bởi backend. Không tạo database riêng cho worker.
7. Để một replica ban đầu, đặt restart policy `unless-stopped` nếu có tùy chọn này,
   Save rồi Deploy. Kiểm tra Runtime Logs trước khi bật thêm worker.

Worker báo cáo cần `OPENROUTER_API_KEY` hợp lệ khi dùng analyzer mặc định;
`OPENROUTER_REPORT_MODEL` giữ giống backend. Log khởi động thành công có
`AI report worker ready`. Tạo một báo cáo từ FE rồi kiểm tra trạng thái hoàn tất.

Worker outbox cần cùng cấu hình SMTP/Twilio và `ALERT_DELIVERY_MODE` với backend.
Giữ `MINDCARE_OUTBOX_ASYNC_THREAD=false` khi dùng worker riêng. Log khởi động có
`AlertOutbox worker ready`. Worker này thực sự xử lý thông báo đang chờ, vì vậy
giữ nguyên mode hiện tại thay vì tự đổi sang LIVE trong lúc thiết lập worker.

Chỉ deploy worker consultation khi đã bật tư vấn và cấu hình đủ LiveKit tương ứng;
nếu thiếu cấu hình, command sẽ thoát với `Consultation LiveKit is not configured.`.

Không chạy các worker lâu dài bằng Terminal của container web. Terminal chỉ dùng
cho thao tác một lần; worker cần resource riêng để Coolify quản lý vòng đời.
Redeploy các resource worker cùng phiên bản code với backend khi phát hành.

Kiểm tra target trên máy có Docker:

```sh
docker build --target analysis-worker -t mindcare-analysis-worker .
docker run --rm mindcare-analysis-worker python manage.py process_analysis_jobs --help
docker run --rm --env-file .env.coolify mindcare-analysis-worker
```

## Kiểm tra image trước khi deploy

```sh
docker build -t mindcare-backend:aws-deploy .
# File này chứa runtime environment thật, không commit vào Git.
docker run --rm --env-file .env.coolify mindcare-backend:aws-deploy python manage.py check
docker run --rm --env-file .env.coolify mindcare-backend:aws-deploy python manage.py migrate --noinput
docker run --rm --env-file .env.coolify -p 127.0.0.1:8000:8000 mindcare-backend:aws-deploy
```

Kiểm tra `/api/v1/openapi.json`, `/admin/login/` và static CSS của admin. Để smoke test
HTTP local, đặt `DJANGO_BEHIND_PROXY=false`, thêm `localhost,127.0.0.1` vào allowed hosts;
đăng nhập production cần HTTPS do cookie bảo mật.
