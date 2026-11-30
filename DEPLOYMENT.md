# DEPLOYMENT.md — Развёртывание портала «ПУЛЬС — Транспортная логистика» (k8s / Docker)

## 1. Архитектура платформы

```text
Браузер сотрудника (HTTPS)
   │
   ▼
k8s Ingress ──▶ Pod 1: Портал (Transport-logistics, порт 8000, PVC /data)
                   │  - FastAPI + RBAC + SQLite (portal.db, auth_sessions)
                   │  - ОПТ (Графики РК, Заявки .docx)
                   │  - Мониторинг: Advantum (Chromium headless), ЭТРН (3 Excel)
                   │  - АПТ: прокси /api/ml/*
                   │
                   ▼ (HTTP + X-ML-Token, ML_REMOTE_MODE=1)
                Pod 2: ML CPU-сервис (ML / review_service v1.5.0, порт 8765, PVC /data)
                   │
                   ▼ (HTTP JSON + base64, Authorization: Bearer)
                LiteLLM Gateway ──▶ GPU-сервис (inference_server.py на LitServe)
```

---

## 2. Переменные окружения портала

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `SERVER_MODE` | `1` (в Docker) | Включает серверный режим (без локальных дисков/1С/Outlook) |
| `PORTAL_DATA_DIR` | `/data` | Корень постоянного тома PVC (`portal.db`, `web_exports/`, `schedules/`, `orders/`, `etrn_exports/`) |
| `ML_REMOTE_MODE` | `1` (в Docker) | Отключает локальный автозапуск `review_service.py`, ходит в k8s-сервис |
| `ML_SERVICE_URL` | `http://waybills-cpu:8765` | URL CPU-сервиса маршрутных листов |
| `ML_ALLOWED_HOSTS` | `127.0.0.1,localhost` | Белый список хостов для `ML_SERVICE_URL` |
| `ML_API_TOKEN` | — | Секрет для заголовка `X-ML-Token` к `review_service.py` |
| `ML_BEARER_TOKEN` | — | Опциональный `Authorization: Bearer` для `ML_SERVICE_URL` |
| `CORS_ALLOWED_ORIGINS` | — | Список разрешённых HTTPS-доменов через запятую |
| `TRUST_PROXY_HEADERS` | `1` | Учитывать `X-Forwarded-For` за Ingress |
| `SESSION_TTL_SECONDS` | `43200` (12 ч) | Время жизни сессии в `portal.db` (`auth_sessions`) |
| `BROWSER_PATH` | `/usr/bin/chromium` | Путь к Chromium для выгрузки Advantum |
| `ADVANTUM_LOGIN` / `ADVANTUM_PASSWORD` | — | Учётные данные Advantum (секреты k8s) |
| `MAIL_SENDING_ENABLED` | `0` | Почта отключена до выдачи корпоративного SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS`) |

---

## 3. Kubernetes: пробы, PVC и ресурсы

- **Liveness / Readiness:** `GET /api/health` (проверяет SQLite, возвращает `200 OK` и `{"status": "ok", ...}`).
- **PVC:** смонтировать в `/data` (`ReadWriteOnce`, достаточно 10–20 ГБ; временные выгрузки чистятся по TTL).
- **Ресурсы пода портала:**
  - `requests`: `cpu: 500m`, `memory: 512Mi`
  - `limits`: `cpu: 2000m`, `memory: 2Gi` (с запасом под Chromium при выгрузке Advantum).
- При сборке без Advantum/Chromium можно передать `--build-arg INSTALL_CHROMIUM=0`.

---

## 4. Как подключать новые разделы к платформе

1. Вынести логику раздела в отдельный модуль/роутер (`APIRouter`, по образцу `apt/ml_waybills_router.py` или `monitoring/etrn/api_router.py`).
2. Добавить идентификатор раздела в `ALL_SECTIONS` в `server.py` для управления доступом через RBAC.
3. Подключить роутер в `server.py` через `app.include_router(...)`.
4. Внешние микросервисы подключать по HTTP через env-конфигурацию (`*_URL`, `*_TOKEN`), без локальных путей и системных зависимостей.
