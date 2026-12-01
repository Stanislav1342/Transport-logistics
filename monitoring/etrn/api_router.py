"""
api_router.py — FastAPI Router для интеграции отчетов ЭТРН в веб-сервер «ПУЛЬС — Транспортная логистика».

Предоставляет API:
1. POST /api/etrn/process-files — Сборка из 3 загруженных файлов (Drag-and-Drop в браузере).
2. POST /api/etrn/generate-task — Фоновый запуск автовыгрузки из 1С по датам.
3. GET  /api/etrn/task-status/{task_id} — Опрос прогресса формирования (0-100%).
4. GET  /api/etrn/download/{task_id} — Скачивание сформированного Excel-отчета.
5. POST /api/etrn/prepare-email — Подготовка письма с отчетом для локального Outlook сотрудника.
6. POST /api/etrn/send-email — Отправка письма с отчетом через сервер (fallback).
"""

from __future__ import annotations

import asyncio
import base64
import os
import threading
import urllib.parse
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

try:
    from .etrn_service import EtrnService
except ImportError:
    from etrn_service import EtrnService

router = APIRouter(prefix="/api/etrn", tags=["ЭТРН"])
service = EtrnService()

# Потокобезопасное хранилище задач и блокировка монопольной 1С
_TASKS_LOCK = threading.Lock()
_TASKS_STORE: Dict[str, Dict[str, Any]] = {}
_ETRN_1C_LOCK = threading.Lock()

def _is_etrn_1c_enabled() -> bool:
    try:
        from core import server_config
        return server_config.is_etrn_1c_enabled()
    except ImportError:
        raw = (os.environ.get("ETRN_1C_AUTOMATION_ENABLED") or "").strip().lower()
        if raw:
            return raw in ("1", "true", "yes", "on")
        return (os.environ.get("SERVER_MODE") or "").strip().lower() not in ("1", "true", "yes", "on")


def _cleanup_old_etrn_exports(root_dir: str) -> None:
    try:
        ttl_days = int((os.environ.get("ETRN_EXPORT_TTL_DAYS") or "7").strip())
    except ValueError:
        ttl_days = 7
    if ttl_days <= 0 or not os.path.isdir(root_dir):
        return
    cutoff = datetime.now().timestamp() - (ttl_days * 86400)
    try:
        import shutil
        for entry in os.scandir(root_dir):
            if entry.is_dir():
                try:
                    if entry.stat().st_mtime < cutoff:
                        shutil.rmtree(entry.path, ignore_errors=True)
                except Exception:
                    pass
    except Exception:
        pass


def get_etrn_email_to() -> str:
    try:
        from core import portal_db
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        db_to, _ = portal_db.get_recipients_to_cc(base_dir, "etrn")
        if db_to:
            return db_to
    except Exception:
        pass
    return os.environ.get("ETRN_EMAIL_TO", "").strip()


def get_etrn_email_cc() -> str:
    try:
        from core import portal_db
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        _, db_cc = portal_db.get_recipients_to_cc(base_dir, "etrn")
        if db_cc:
            return db_cc
    except Exception:
        pass
    return os.environ.get("ETRN_EMAIL_CC", "").strip()


def _is_same_host_client(request: Request) -> bool:
    """Проверяет, открыт ли браузер непосредственно на том же ПК, где запущен сервер."""
    if not request.client:
        return False
    if request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip"):
        return False
    client_ip = (request.client.host or "").strip()
    return client_ip in ("127.0.0.1", "::1", "localhost")


class GenerateReportRequest(BaseModel):
    """Тело запроса на фоновое формирование отчета."""
    date_from: str = Field(..., description="Дата начала (ДД.ММ.ГГГГ)", example="03.11.2026")
    date_to: Optional[str] = Field(None, description="Дата окончания (ДД.ММ.ГГГГ)", example="05.11.2026")


class EtrnEmailRequest(BaseModel):
    task_id: str
    mode: str = "draft"  # "draft" или "send"


# =============================================================================
# 1. Сборка отчета из файлов (Multipart Upload)
# =============================================================================
@router.post(
    "/process-files",
    summary="Собрать отчет из 3 файлов Excel",
    description="Принимает файлы «ЭТРН», «Модель расчетов» и «Процент» и формирует готовый сводный файл XLSX.",
)
async def process_files(
    request: Request,
    etrn_file: UploadFile = File(..., description="Файл «ЭТРН 1с.xlsx»"),
    model_file: UploadFile = File(..., description="Файл «Модель расчетов.xlsx»"),
    percent_file: UploadFile = File(..., description="Файл «Процент.xlsx»"),
    date_from: Optional[str] = Form(None, description="Дата начала периода (ДД.ММ.ГГГГ)"),
    date_to: Optional[str] = Form(None, description="Дата окончания периода (ДД.ММ.ГГГГ)"),
    date_label: Optional[str] = Form(None, description="Метка даты для имени файла (напр. '04.11.2026')"),
    as_json: Optional[bool] = Form(False, description="Вернуть JSON с task_id вместо бинарного потока"),
    async_mode: Optional[bool] = Form(False, description="Запустить сборку в фоне и отслеживать реальный прогресс через /task-status/{task_id}"),
):
    try:
        for upload_f in (etrn_file, model_file, percent_file):
            fname = (upload_f.filename or "").strip().lower()
            if not (fname.endswith(".xlsx") or fname.endswith(".xls")):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Неподдерживаемый формат файла «{upload_f.filename}». Ожидается .xlsx или .xls.",
                )

        etrn_bytes = await etrn_file.read()
        model_bytes = await model_file.read()
        percent_bytes = await percent_file.read()
        if not etrn_bytes or not model_bytes or not percent_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Один или несколько загруженных файлов Excel пустые.",
            )

        # Определение меток дат и имени файла
        s_from = (date_from or "").strip()
        s_to = (date_to or "").strip()

        if not s_from and not s_to:
            raw_label = (date_label or "").strip()
            if " - " in raw_label:
                parts = raw_label.split(" - ")
                s_from, s_to = parts[0].strip(), parts[1].strip()
            elif "_" in raw_label:
                parts = raw_label.split("_")
                s_from, s_to = parts[0].strip(), parts[1].strip()
            else:
                s_from = raw_label
                s_to = raw_label

        if not s_from:
            s_from = datetime.now().strftime("%d.%m.%Y")
        if not s_to:
            s_to = s_from

        if s_from == s_to:
            label = s_from
            out_filename = f"ЭТРН_{s_from}.xlsx"
        else:
            label = f"{s_from} - {s_to}"
            out_filename = f"ЭТРН_{s_from}_{s_to}.xlsx"

        task_id = str(uuid.uuid4())
        out_root = service.cfg.output_dir
        _cleanup_old_etrn_exports(out_root)
        out_dir = os.path.join(out_root, task_id)
        os.makedirs(out_dir, exist_ok=True)
        out_filepath = os.path.join(out_dir, out_filename)

        if async_mode:
            with _TASKS_LOCK:
                _TASKS_STORE[task_id] = {
                    "task_id": task_id,
                    "status": "running",
                    "progress": 5,
                    "message": "Файлы получены, запуск обработки...",
                    "filename": out_filename,
                    "date_label": label,
                    "date_from": s_from,
                    "date_to": s_to,
                    "created_at": datetime.now().isoformat(),
                }

            def _worker() -> None:
                def _on_prog(pct: int, msg: str) -> None:
                    with _TASKS_LOCK:
                        st = _TASKS_STORE.get(task_id)
                        if st and st.get("status") == "running":
                            st["progress"] = max(int(st.get("progress") or 0), min(98, int(pct)))
                            st["message"] = msg

                try:
                    res_bytes = service.build_report_from_sources(
                        etrn_source=etrn_bytes,
                        model_source=model_bytes,
                        percent_source=percent_bytes,
                        progress_cb=_on_prog,
                    )
                    tmp_fp = os.path.join(out_dir, f".{out_filename}.{task_id[:8]}.tmp")
                    try:
                        with open(tmp_fp, "wb") as f:
                            f.write(res_bytes)
                        os.replace(tmp_fp, out_filepath)
                    finally:
                        if os.path.exists(tmp_fp):
                            try:
                                os.remove(tmp_fp)
                            except Exception:
                                pass
                    with _TASKS_LOCK:
                        st = _TASKS_STORE.get(task_id)
                        if st is not None:
                            st["status"] = "completed"
                            st["progress"] = 100
                            st["message"] = "Отчёт ЭТРН успешно сформирован"
                            st["file_path"] = out_filepath
                            st["completed_at"] = datetime.now().isoformat()
                except Exception as exc:
                    with _TASKS_LOCK:
                        st = _TASKS_STORE.get(task_id)
                        if st is not None:
                            st["status"] = "error"
                            st["error"] = str(exc)
                            st["message"] = f"Ошибка обработки: {exc}"

            threading.Thread(target=_worker, name=f"etrn-{task_id[:8]}", daemon=True).start()
            return {
                "status": "running",
                "task_id": task_id,
                "filename": out_filename,
                "date_label": label,
                "download_url": f"/api/etrn/download/{task_id}",
            }

        # Синхронный режим (обратная совместимость)
        report_bytes = await asyncio.to_thread(
            service.build_report_from_sources,
            etrn_source=etrn_bytes,
            model_source=model_bytes,
            percent_source=percent_bytes,
        )

        tmp_filepath = os.path.join(out_dir, f".{out_filename}.{task_id[:8]}.tmp")
        try:
            with open(tmp_filepath, "wb") as f:
                f.write(report_bytes)
            os.replace(tmp_filepath, out_filepath)
        finally:
            if os.path.exists(tmp_filepath):
                try:
                    os.remove(tmp_filepath)
                except Exception:
                    pass

        with _TASKS_LOCK:
            _TASKS_STORE[task_id] = {
                "task_id": task_id,
                "status": "completed",
                "progress": 100,
                "message": "Отчет успешно сформирован!",
                "filename": out_filename,
                "file_path": out_filepath,
                "date_label": label,
                "date_from": s_from,
                "date_to": s_to,
                "completed_at": datetime.now().isoformat(),
            }

        # Если клиент запросил JSON (для отображения кнопки отправки в Outlook)
        accept_header = request.headers.get("accept", "")
        if as_json or "application/json" in accept_header:
            return {
                "status": "success",
                "task_id": task_id,
                "filename": out_filename,
                "date_label": label,
                "download_url": f"/api/etrn/download/{task_id}",
            }

        encoded_filename = urllib.parse.quote(out_filename)
        return Response(
            content=report_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Ошибка при обработке файлов: {str(e)}",
        )


# =============================================================================
# 2. Фоновая автовыгрузка из 1С и сборка отчета
# =============================================================================
def _run_background_etrn_task(task_id: str, d_from: datetime, d_to: datetime, date_label: str) -> None:
    """Воркер фонового потока для выгрузки из 1С (монопольная блокировка _ETRN_1C_LOCK)."""
    def progress_callback(pct: int, msg: str) -> None:
        with _TASKS_LOCK:
            if task_id in _TASKS_STORE:
                _TASKS_STORE[task_id]["progress"] = pct
                _TASKS_STORE[task_id]["message"] = msg

    lock_acquired = _ETRN_1C_LOCK.acquire(blocking=False)
    try:
        if not lock_acquired:
            with _TASKS_LOCK:
                if task_id in _TASKS_STORE:
                    _TASKS_STORE[task_id]["message"] = (
                        "Ожидание освобождения 1С (выполняется другой отчёт)..."
                    )
            _ETRN_1C_LOCK.acquire()
            lock_acquired = True

        result = service.generate_full_report(
            date_from=d_from,
            date_to=d_to,
            progress_cb=progress_callback,
        )
        with _TASKS_LOCK:
            _TASKS_STORE[task_id].update({
                "status": "completed",
                "progress": 100,
                "message": "Отчет успешно сформирован!",
                "filename": result["filename"],
                "file_path": result["output_filepath"],
                "date_label": date_label,
                "completed_at": datetime.now().isoformat(),
            })
    except Exception as e:
        with _TASKS_LOCK:
            _TASKS_STORE[task_id].update({
                "status": "failed",
                "progress": 100,
                "error": str(e),
                "message": f"Ошибка формирования: {str(e)}",
                "failed_at": datetime.now().isoformat(),
            })
    finally:
        if lock_acquired:
            _ETRN_1C_LOCK.release()


@router.post(
    "/generate-task",
    summary="Автовыгрузка отчета по ЭТРН из 1С (отключена)",
)
async def generate_task(req: GenerateReportRequest):
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=(
            "Автовыгрузка из 1С отключена. "
            "Загрузите 3 файла Excel (ЭТРН 1с, Модель расчетов, Процент) для сборки отчета."
        ),
    )
    try:
        d_from = service.parse_date(req.date_from)
        d_to = service.parse_date(req.date_to) if req.date_to else d_from
        if d_from > d_to:
            d_from, d_to = d_to, d_from
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Ошибка в формате дат: {e}")

    task_id = str(uuid.uuid4())
    s_from = d_from.strftime("%d.%m.%Y")
    s_to = d_to.strftime("%d.%m.%Y")
    date_label = s_from if s_from == s_to else f"{s_from} - {s_to}"

    task_info = {
        "task_id": task_id,
        "status": "running",
        "progress": 0,
        "message": "Инициализация задачи...",
        "date_from": s_from,
        "date_to": s_to,
        "date_label": date_label,
        "created_at": datetime.now().isoformat(),
    }

    with _TASKS_LOCK:
        _TASKS_STORE[task_id] = task_info

    th = threading.Thread(
        target=_run_background_etrn_task,
        args=(task_id, d_from, d_to, date_label),
        daemon=True,
    )
    th.start()

    return {"status": "accepted", "task_id": task_id, "message": "Задача успешно запущена"}


@router.get(
    "/task-status/{task_id}",
    summary="Получить статус фоновой задачи",
)
async def get_task_status(task_id: str):
    with _TASKS_LOCK:
        task = _TASKS_STORE.get(task_id)

    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")

    return task


@router.get(
    "/download/{task_id}",
    summary="Скачать сформированный Excel-отчет",
)
async def download_task_result(task_id: str):
    with _TASKS_LOCK:
        task = _TASKS_STORE.get(task_id)

    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")

    if task.get("status") != "completed":
        raise HTTPException(status_code=400, detail="Задача еще не завершена или завершилась с ошибкой")

    file_path = task.get("file_path")
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Файл отчета не найден на диске")

    filename = task.get("filename", os.path.basename(file_path))

    import io
    import urllib.parse
    import zipfile
    from fastapi.responses import Response

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(file_path, arcname=os.path.basename(filename))
    zip_stem = os.path.splitext(os.path.basename(filename))[0]
    zip_name = f"{zip_stem}.zip"
    quoted = urllib.parse.quote(zip_name)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=\"etrn_report.zip\"; filename*=UTF-8''{quoted}",
            "Cache-Control": "no-store",
        },
    )


# =============================================================================
# 3. Отправка отчета через Outlook
# =============================================================================
@router.post(
    "/prepare-email",
    summary="Подготовить пакет письма с отчетом ЭТРН для Outlook",
)
async def prepare_etrn_email(req: EtrnEmailRequest):
    with _TASKS_LOCK:
        task = _TASKS_STORE.get(req.task_id)

    if not task or task.get("status") != "completed":
        raise HTTPException(status_code=400, detail="Отчет еще не сформирован")

    file_path = task.get("file_path")
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Файл отчета не найден на диске")

    date_label = task.get("date_label") or task.get("date_from") or datetime.now().strftime("%d.%m.%Y")
    subject = f"ЭТРН отчет ({date_label})"
    html_body = "<p>Добрый день</p><p>Во вложении список с нарушениями</p>"

    filename = task.get("filename", os.path.basename(file_path))
    with open(file_path, "rb") as f:
        content_b64 = base64.b64encode(f.read()).decode("ascii")

    etrn_to = get_etrn_email_to()
    if not etrn_to:
        raise HTTPException(
            status_code=400,
            detail="Адреса получателей ЭТРН не настроены. Задайте ETRN_EMAIL_TO в .env",
        )

    email_item = {
        "to": etrn_to,
        "cc": get_etrn_email_cc(),
        "subject": subject,
        "html_body": html_body,
        "attachments": [
            {
                "filename": filename,
                "network_path": os.path.abspath(file_path),
                "content_b64": content_b64,
            }
        ],
    }

    return {
        "status": "success",
        "mode": req.mode,
        "emails": [email_item],
    }


@router.post(
    "/send-email",
    summary="Отправить отчет через корпоративный SMTP (при включении)",
)
async def send_etrn_email(req: EtrnEmailRequest, request: Request):
    from core import mailer

    if not mailer.is_mail_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=mailer.MAIL_DISABLED_MESSAGE,
        )
    prep = await prepare_etrn_email(req)
    if prep.get("status") != "success":
        return prep
    res = mailer.send_emails_via_smtp(prep.get("emails", []))
    return {"status": "success", "message": f"Отправлено писем: {res['sent']}", **res}
