"""Live admission configuration shared by the panel and managed engines."""
import threading
import time

import wb_http_access
import wb_settings


_lock = threading.RLock()


def _ready(app):
    pool = getattr(app, "TEXTS", None)
    return pool.count_ready(refresh=False) if pool else 0


def _set(app, cfg):
    mode = cfg["mode"]
    automatic = mode == "auto" or (mode == "inherit" and app.CHAT_SLOTS_AUTO)
    limit = app.CHAT_ENV_LIMIT if mode == "inherit" else cfg["limit"]
    wait = app.CHAT_ENV_WAIT if mode == "inherit" else cfg["wait_seconds"]
    if automatic:
        limit = max(app.CHAT_SLOTS_FLOOR, _ready(app))
    wb_http_access.apply_chat_slots(limit, wait)
    app._chat_mode = mode
    app._chat_auto_next = time.monotonic() + 1 if automatic else None


def initialize(app):
    saved = wb_settings.load(app.ACCOUNTS_DIR).get("chat_concurrency", {})
    if not isinstance(saved, dict):
        raise ValueError("invalid chat_concurrency")
    cfg = wb_settings.validate_chat_concurrency(saved or {"mode": "inherit"})
    with _lock:
        _set(app, cfg)


def update_auto(app):
    # Avoid scanning the account pool per request. Deep Go also calls this
    # from the policy publisher, even when there is no panel traffic.
    due = getattr(app, "_chat_auto_next", None)
    if due is not None and time.monotonic() >= due:
        with _lock:
            if app._chat_auto_next == due:
                limit = max(app.CHAT_SLOTS_FLOOR, _ready(app))
                if limit != app.MAX_CONCURRENT_CHAT:
                    wb_http_access.apply_chat_slots(limit, app.CHAT_SLOT_WAIT_SECONDS)
                app._chat_auto_next = time.monotonic() + 1


def options(app):
    update_auto(app)
    with _lock:
        return dict(mode=getattr(app, "_chat_mode", "inherit"),
                    limit=app.MAX_CONCURRENT_CHAT, wait_seconds=app.CHAT_SLOT_WAIT_SECONDS,
                    account_limit=wb_settings.account_max_concurrent(app.ACCOUNTS_DIR))


def save(app, handler, payload):
    if len(payload) != 1:
        return handler._error(400, "save chat_concurrency separately", "invalid_request_error")
    try:
        with _lock:
            cfg = wb_settings.set_chat_concurrency(app.ACCOUNTS_DIR, payload["chat_concurrency"])
            _set(app, cfg)
            result = options(app)
    except ValueError as exc:
        return handler._error(400, str(exc), "invalid_request_error")
    except OSError:
        return handler._error(500, "cannot write scheduling settings", "settings_io")

    # Serialize with the periodic policy publisher without holding a settings
    # or semaphore lock during IPC. It will retry on its normal one-second tick.
    ctl = getattr(app, "_HYBRID_CONTROL", None)
    publisher = getattr(ctl, "publisher", None)
    pending = False
    if getattr(ctl, "managed_panel", False) is True:
        pending = not ctl.reload_settings()
    elif publisher:
        try:
            publisher.publish()
        except Exception:
            pending = True
            app.log("Go concurrency policy update pending", level="WARN")
    return handler._json(200, dict(ok=True, chat_concurrency=result,
                                   account_max_concurrent=result["account_limit"],
                                   policy_pending=pending))


def live(app, runtime=None):
    update_auto(app)
    info = app._live_usage.snapshot()
    active, queued = wb_http_access.chat_slot_counts()
    with app._key_concurrency_lock:
        queued += app._key_queue_count
    ctl = getattr(app, "_HYBRID_CONTROL", None)
    if ctl and ctl.independent:
        if runtime is None:
            runtime = ctl.status()
        active = runtime.get("deep_chat_active", runtime.get("deep_active"))
        queued = runtime.get("deep_queued")
        if runtime.get("deep_chat_limit"):
            info["chat_limit"] = runtime["deep_chat_limit"]
    ready = _ready(app)
    cap = wb_settings.account_max_concurrent(app.ACCOUNTS_DIR)
    import wb_workers
    info["python_pool"] = wb_workers.snapshot(active)
    info.update(active_chats=active, queued_chats=queued, ready_accounts=ready,
                account_capacity=ready * cap if cap else None)
    return info
