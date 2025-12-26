import base64
import json
import os
import re
import time
import uuid
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _cors_headers() -> Dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Admin-Token",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    }


def _ydb_params(ydb_mod: Any, mapping: Dict[str, Tuple[str, Any]]) -> Any:
    """
    Совместимая сборка параметров для разных версий ydb SDK.

    mapping: {"$name": ("utf8" | "int64", value), ...}
    Возвращает объект параметров, который можно передать вторым аргументом в session.transaction(...).execute(...)
    """
    # Новые версии
    if hasattr(ydb_mod, "ParamsBuilder"):
        b = ydb_mod.ParamsBuilder()
        for k, (t, v) in mapping.items():
            b = b.add_param(k)
            if t == "utf8":
                b = b.utf8(str(v))
            elif t == "int64":
                b = b.int64(int(v))
            else:
                raise RuntimeError(f"Unsupported ydb param type: {t}")
        return b.build()

    # Старые версии: TypedValue + PrimitiveType
    if hasattr(ydb_mod, "TypedValue") and hasattr(ydb_mod, "PrimitiveType"):
        params: Dict[str, Any] = {}
        for k, (t, v) in mapping.items():
            # В разных версиях SDK ключи параметров могут ожидаться как с '$', так и без него.
            # Поэтому кладём параметр в оба варианта ключа.
            key_with = k
            key_without = k[1:] if isinstance(k, str) and k.startswith("$") else k
            if t == "utf8":
                tv = ydb_mod.TypedValue(str(v), ydb_mod.PrimitiveType.Utf8)
            elif t == "int64":
                tv = ydb_mod.TypedValue(int(v), ydb_mod.PrimitiveType.Int64)
            else:
                raise RuntimeError(f"Unsupported ydb param type: {t}")
            params[key_with] = tv
            params[key_without] = tv
        return params

    raise RuntimeError("Unsupported ydb SDK: cannot build query parameters")


def _yql_quote_utf8(s: Any) -> str:
    """
    Безопасная подстановка строк в YQL для учебной работы.
    Экранируем одинарные кавычки.
    """
    v = "" if s is None else str(s)
    v = v.replace("'", "''")
    return f"'{v}'"


def _json_response(status_code: int, payload: Any) -> Dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {**_cors_headers(), "Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _text_response(status_code: int, text: str) -> Dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {**_cors_headers(), "Content-Type": "text/plain; charset=utf-8"},
        "body": text,
    }


def _now_ts() -> int:
    return int(time.time())


def _parse_body(event: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    body = event.get("body")
    if body is None:
        return {}, None
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body).decode("utf-8")
        except Exception:
            return None, "Body isBase64Encoded, but cannot decode base64"

    if not isinstance(body, str):
        return None, "Body must be a string"

    body = body.strip()
    if body == "":
        return {}, None

    try:
        return json.loads(body), None
    except Exception:
        return None, "Invalid JSON in request body"


_driver: Optional[Any] = None
_pool: Optional[Any] = None


def _get_ydb_pool() -> Any:
    global _driver, _pool

    if _pool is not None:
        return _pool

    try:
        import ydb  # type: ignore
    except Exception as e:
        raise RuntimeError(
            "Python package 'ydb' is not available in the function runtime. "
            "Ensure requirements.txt is uploaded and a new version is published."
        ) from e

    endpoint = os.environ.get("YDB_ENDPOINT")
    database = os.environ.get("YDB_DATABASE")
    if not endpoint or not database:
        raise RuntimeError("YDB_ENDPOINT/YDB_DATABASE are required")

    iam_token = os.environ.get("IAM_TOKEN")
    if iam_token:
        creds = ydb.AccessTokenCredentials(iam_token)
    else:
        # В Cloud Functions проще всего работать от сервисного аккаунта функции.
        # В этом случае получаем IAM-токен через metadata service.
        try:
            from ydb.iam import MetadataUrlCredentials  # type: ignore

            creds = MetadataUrlCredentials()
        except Exception as e:
            raise RuntimeError(
                "Cannot initialize YDB credentials. "
                "Either set IAM_TOKEN env var, or ensure this function has a service account attached."
            ) from e

    _driver = ydb.Driver(endpoint=endpoint, database=database, credentials=creds)
    _driver.wait(fail_fast=True, timeout=5)
    _pool = ydb.SessionPool(_driver, size=10)
    return _pool


def _admin_ok(headers: Dict[str, Any]) -> bool:
    admin_token = os.environ.get("ADMIN_TOKEN", "")
    if not admin_token:
        return False
    got = ""
    for k, v in (headers or {}).items():
        if str(k).lower() == "x-admin-token":
            got = str(v)
            break
    return got == admin_token


def _iso_to_epoch_seconds(value: str) -> Optional[int]:
    value = (value or "").strip()
    if not value:
        return None
    # Поддержим:
    # - "2025-12-24T18:30"
    # - "2025-12-24T18:30:00"
    # - "2025-12-24T18:30:00Z"
    try:
        if value.endswith("Z"):
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def _monitoring_write_dispatch_count(count: int) -> None:
    if count <= 0:
        return
    folder_id = os.environ.get("FOLDER_ID")
    iam_token = os.environ.get("IAM_TOKEN")
    if not folder_id or not iam_token:
        return

    try:
        import requests  # type: ignore
    except Exception:
        return

    url = "https://monitoring.api.cloud.yandex.net/monitoring/v2/data/write"
    headers = {"Authorization": f"Bearer {iam_token}", "Content-Type": "application/json"}
    payload = {
        "folderId": folder_id,
        "service": "custom",
        "metrics": [
            {
                "name": "dispatch_count",
                "labels": {"app": "events-newsletter"},
                "value": float(count),
            }
        ],
    }

    try:
        requests.post(url, headers=headers, json=payload, timeout=3)
    except Exception:
        # Метрика опциональна — ошибки метрик не ломают основной сценарий.
        pass


def _handle_subscribe(body: Dict[str, Any]) -> Dict[str, Any]:
    import ydb  # type: ignore

    name = str(body.get("name", "")).strip()[:100]
    email = str(body.get("email", "")).strip().lower()[:200]
    if not EMAIL_RE.match(email):
        return _json_response(400, {"ok": False, "error": "Некорректный email"})

    created_at = _now_ts()
    pool = _get_ydb_pool()

    # В YDB Python SDK удобнее использовать execute_data_query с транзакцией.
    def _op2(session: Any) -> Any:
        # В некоторых окружениях параметры YDB SDK работают нестабильно.
        # Для учебной работы используем литералы с экранированием строк.
        query = f"""
        UPSERT INTO subscribers (email, name, created_at)
        VALUES ({_yql_quote_utf8(email)}, {_yql_quote_utf8(name)}, {int(created_at)});
        """
        tx = ydb.SerializableReadWrite()
        return session.transaction(tx).execute(query, {}, commit_tx=True)

    pool.retry_operation_sync(_op2)
    return _json_response(200, {"ok": True})


def _handle_add_event(body: Dict[str, Any], headers: Dict[str, Any]) -> Dict[str, Any]:
    import ydb  # type: ignore

    if not _admin_ok(headers):
        return _json_response(401, {"ok": False, "error": "Unauthorized (admin token required)"})

    title = str(body.get("title", "")).strip()[:200]
    location = str(body.get("location", "")).strip()[:200]
    description = str(body.get("description", "")).strip()[:2000]
    event_ts = body.get("event_ts")
    if event_ts is None:
        event_ts = _iso_to_epoch_seconds(str(body.get("event_time", "")))
    try:
        event_ts = int(event_ts)
    except Exception:
        event_ts = None

    if not title or event_ts is None:
        return _json_response(400, {"ok": False, "error": "title и event_time (или event_ts) обязательны"})

    event_id = str(uuid.uuid4())
    created_at = _now_ts()
    pool = _get_ydb_pool()

    def _op(session: Any) -> Any:
        query = f"""
        UPSERT INTO events (event_id, title, event_ts, location, description, created_at)
        VALUES (
          {_yql_quote_utf8(event_id)},
          {_yql_quote_utf8(title)},
          {int(event_ts)},
          {_yql_quote_utf8(location)},
          {_yql_quote_utf8(description)},
          {int(created_at)}
        );
        """
        tx = ydb.SerializableReadWrite()
        return session.transaction(tx).execute(query, {}, commit_tx=True)

    pool.retry_operation_sync(_op)
    return _json_response(200, {"ok": True, "event_id": event_id})


def _handle_list_events(query: Dict[str, Any]) -> Dict[str, Any]:
    import ydb  # type: ignore

    now = _now_ts()
    days = 30
    try:
        if "days" in query:
            days = max(1, min(365, int(query.get("days"))))
    except Exception:
        days = 30
    until = now + days * 86400

    pool = _get_ydb_pool()

    def _op(session: Any) -> Any:
        sql = f"""
        SELECT event_id, title, event_ts, location, description
        FROM events
        WHERE event_ts >= {int(now)} AND event_ts <= {int(until)}
        ORDER BY event_ts ASC;
        """
        tx = ydb.SerializableReadWrite()
        res = session.transaction(tx).execute(sql, {}, commit_tx=True)
        return res

    res = pool.retry_operation_sync(_op)
    rows = []
    if res and len(res) > 0:
        result_set = res[0]
        for row in result_set.rows:
            rows.append(
                {
                    "event_id": row.event_id,
                    "title": row.title,
                    "event_ts": int(row.event_ts),
                    "location": row.location,
                    "description": row.description,
                }
            )
    return _json_response(200, {"ok": True, "events": rows})


def _handle_dispatch(body: Dict[str, Any], headers: Dict[str, Any]) -> Dict[str, Any]:
    import ydb  # type: ignore

    if not _admin_ok(headers):
        return _json_response(401, {"ok": False, "error": "Unauthorized (admin token required)"})

    now = _now_ts()
    days_ahead = 7
    try:
        if "days_ahead" in body:
            days_ahead = max(1, min(60, int(body.get("days_ahead"))))
    except Exception:
        days_ahead = 7
    until = now + days_ahead * 86400

    pool = _get_ydb_pool()

    def _get_data(session: Any) -> Any:
        tx = ydb.SerializableReadWrite()

        q_subs = "SELECT email, name FROM subscribers;"
        q_events = f"""
        SELECT event_id, title, event_ts, location
        FROM events
        WHERE event_ts >= {int(now)} AND event_ts <= {int(until)}
        ORDER BY event_ts ASC;
        """

        subs_res = session.transaction(tx).execute(q_subs, {}, commit_tx=True)
        events_res = session.transaction(tx).execute(q_events, {}, commit_tx=True)
        return subs_res, events_res

    subs_res, events_res = pool.retry_operation_sync(_get_data)

    subs = []
    if subs_res and len(subs_res) > 0:
        for row in subs_res[0].rows:
            subs.append({"email": row.email, "name": row.name})

    events = []
    if events_res and len(events_res) > 0:
        for row in events_res[0].rows:
            events.append(
                {
                    "event_id": row.event_id,
                    "title": row.title,
                    "event_ts": int(row.event_ts),
                    "location": row.location,
                }
            )

    sent = 0
    if subs and events:
        sent_at = _now_ts()
        logs = []
        for s in subs:
            for e in events:
                sent += 1
                logs.append((str(uuid.uuid4()), s["email"], e["event_id"], sent_at))
                # Демонстрационная “рассылка” — пишем в stdout (видно в Cloud Logging)
                print(
                    f"DISPATCH to={s['email']} event={e['event_id']} title={e['title']} ts={e['event_ts']} location={e['location']}"
                )

        def _write_log(session: Any) -> Any:
            tx = ydb.SerializableReadWrite()
            # Для учебной работы объём небольшой — пишем по одной записи.
            for (idv, emailv, eventidv, sentatv) in logs:
                q = f"""
                UPSERT INTO dispatch_log (id, email, event_id, sent_at)
                VALUES (
                  {_yql_quote_utf8(idv)},
                  {_yql_quote_utf8(emailv)},
                  {_yql_quote_utf8(eventidv)},
                  {int(sentatv)}
                );
                """
                session.transaction(tx).execute(q, {}, commit_tx=True)
            return True

        pool.retry_operation_sync(_write_log)

    _monitoring_write_dispatch_count(sent)
    return _json_response(200, {"ok": True, "sent": sent, "days_ahead": days_ahead})


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    # Чтобы вместо "глухого" 502 от API Gateway видеть причину,
    # заворачиваем всю обработку в try/except и возвращаем 500 с текстом ошибки.
    try:
        method = str(event.get("httpMethod", "GET")).upper()
        headers = event.get("headers") or {}

        if method == "OPTIONS":
            return {"statusCode": 204, "headers": _cors_headers(), "body": ""}

        path = str(event.get("path", "/"))
        # API Gateway будет вызывать нас по /api/...
        if path.startswith("/api"):
            route = path[len("/api") :] or "/"
        else:
            route = path

        query = event.get("queryStringParameters") or {}

        if route in ("/health", "/"):
            return _json_response(200, {"ok": True, "service": "events-newsletter-api"})

        if method == "GET" and route == "/events":
            return _handle_list_events(query)

        body, err = _parse_body(event)
        if err:
            return _json_response(400, {"ok": False, "error": err})
        assert body is not None

        if method == "POST" and route == "/subscribe":
            return _handle_subscribe(body)

        if method == "POST" and route == "/events":
            return _handle_add_event(body, headers)

        if method == "POST" and route == "/dispatch":
            return _handle_dispatch(body, headers)

        return _text_response(404, "Not found")
    except Exception as e:
        print("UNHANDLED ERROR:", repr(e))
        print(traceback.format_exc())
        return _json_response(
            500,
            {
                "ok": False,
                "error": str(e),
                "hint": "Check Cloud Function logs. Often it's YDB_ENDPOINT/YDB_DATABASE, IAM roles, or missing YDB tables.",
            },
        )


