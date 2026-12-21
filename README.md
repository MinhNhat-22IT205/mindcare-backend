# mindcare-backend

See [DEVELOP_GUIDE.md](DEVELOP_GUIDE.md) for local development setup and run instructions.

For Docker deployment on EC2 with Coolify, see [deploy/coolify.md](deploy/coolify.md).

AI reports in Statistics use free text models via OpenRouter. Set backend
`OPENROUTER_API_KEY` (see `.env.example`) and run `python manage.py process_analysis_jobs`
alongside the web server. An empty `OPENROUTER_REPORT_MODEL` selects an available
zero-priced text `:free` model. A pinned model is used exactly as configured,
including NVIDIA, Qwen or other providers. If unavailable, report generation returns a clear
unavailable error. Setup and API behavior are documented in `DEVELOP_GUIDE.md`.

AI chat uses the authenticated Modal endpoint configured by `AI_MODEL_URL`,
`MODAL_PROXY_KEY` and `MODAL_PROXY_SECRET` (backend only). The default responder is
`mindcare.integrations.modal_esconv.respond`. Restart Django after updating the
backend environment, then run `python manage.py check_esconv` for one synthetic
live request. See the Modal section in `DEVELOP_GUIDE.md` for cold-start timeouts.
