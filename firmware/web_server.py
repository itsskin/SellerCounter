# Веб-интерфейс настройки, поднятый прямо на ESP32 (и в режиме точки
# доступа при первой настройке, и потом в обычном Wi-Fi режиме).
# Использует microdot (лёгкий async HTTP-фреймворк для MicroPython),
# вендоренный в firmware/lib/ — см. lib/VENDORED.md.

import os

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

import machine

import breadcrumb
import config as config_module
import ota
import time
import wifi_manager
from display import layout as layout_module
from display import layout_common
from display.framebuf_sim import to_bmp_bytes
from marketplaces.registry import available_marketplaces, get_client_class
from microdot import Microdot, Request, Response

app = Microdot()

# Дефолт microdot — 16КБ на тело запроса, маловато для картинки фона (наши
# тестовые PNG были 2-6КБ, но с запасом на более сложные макеты). 200КБ
# (было раньше) тоже не хватило: PNG из фотошопа с прозрачностью легко
# переваливает за него, а dispatch_request при content_length >
# max_content_length отдаёт 413 НЕ вычитывая тело — сервер обрывает
# соединение посреди загрузки и браузер показывает «Failed to fetch» вместо
# внятной ошибки. 1МБ — с запасом на любой реалистичный 400x300/200x200 PNG
# (у платы PSRAM); потолок всё равно проверяется и на клиенте, и в эндпоинте.
Request.max_content_length = 1024 * 1024
Request.max_body_length = 1024 * 1024

NOTIFICATIONS_DIR = "/notifications"
PLAYABLE_EXTENSIONS = (".mid", ".midi", ".wav")
ASSETS_DIR = "/display/assets"
BACKGROUND_UPLOAD_NAME = "web_upload.png"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Состояние, общее для всех обработчиков — заполняется в run_server().
# Модуль импортируется один раз за сессию прошивки, так что module-level
# словарь тут безопасен (не нужен класс ради одного инстанса).
_state = {
    "cfg": None,
    "mode": "provisioning",
    "engine": None,
    "display": None,
    "buzzer": None,
}


def _mask(value):
    if not value:
        return ""
    if len(value) <= 4:
        return "*" * len(value)
    return "*" * (len(value) - 4) + value[-4:]


def _public_marketplace(entry):
    cls = get_client_class(entry.get("id"))
    out = {
        "id": entry.get("id"),
        "key": entry.get("key"),
        "configured": cls.is_configured(entry) if cls else False,
    }
    for field in ("client_id", "campaign_id"):
        if field in entry:
            out[field] = _mask(entry.get(field, ""))
    out["api_key_set"] = bool(entry.get("api_key"))
    return out


@app.route("/")
async def index(request):
    """Основной интерфейс — упрощённый (www/main.html). С включённой
    галочкой «Всегда показывать Advanced» (web.always_advanced, на
    /advanced) корень редиректит на /advanced. Редирект относительный —
    IP платы динамический, браузер сам подставит текущий адрес."""
    cfg = _state["cfg"]
    if (cfg.get("web") or {}).get("always_advanced"):
        return Response.redirect("/advanced")
    return Response.send_file("/www/main.html", content_type="text/html")


@app.route("/advanced")
async def advanced(request):
    """Полные настройки (www/index.html): всё, что есть в основном, плюс
    "Фон экрана", "Настройки" (экран/раскладка/интервал опроса), тестовые
    поля маркетплейсов и установка обновления из файла."""
    return Response.send_file("/www/index.html", content_type="text/html")


@app.route("/style.css")
async def style(request):
    return Response.send_file("/www/style.css", content_type="text/css")


@app.route("/app.js")
async def app_js(request):
    return Response.send_file("/www/app.js", content_type="application/javascript")


@app.route("/main.js")
async def main_js(request):
    return Response.send_file("/www/main.js", content_type="application/javascript")


@app.route("/logo.png")
async def logo_png(request):
    return Response.send_file("/www/logo.png", content_type="image/png")


@app.route("/api/state")
async def api_state(request):
    cfg = _state["cfg"]
    engine = _state["engine"]
    data = {
        "mode": _state["mode"],
        "ip": wifi_manager.get_ip(),
        "ap_ip": wifi_manager.AP_IP,
        "wifi_ssid": cfg["wifi"]["ssid"],
        "wifi_connected": wifi_manager.is_sta_connected(),
        "poll_interval_sec": cfg["poll_interval_sec"],
        "timezone_offset_hours": cfg["timezone_offset_hours"],
        "debug_day_offset": cfg.get("debug_day_offset", 0),
        "display": cfg["display"],
        "buzzer": cfg["buzzer"],
        "marketplaces_available": available_marketplaces(),
        "marketplaces": [_public_marketplace(e) for e in cfg["marketplaces"]],
        "ota_version": ota.current_version(),
        "ota_sources": ota.last_sources["sources"],
        "ota_sources_age_sec": (
            None if ota.last_sources["at"] is None else int(time.time() - ota.last_sources["at"])
        ),
        "auto_update": cfg.get("auto_update", {"enabled": True, "hour": 4}),
        "web": cfg.get("web", {"always_advanced": False}),
    }
    if engine is not None:
        data["stats"] = engine.latest
        data["errors"] = engine.last_errors
        data["per_marketplace"] = engine.per_marketplace
        data["next_poll_in_sec"] = engine.next_poll_in_sec()
    display = _state["display"]
    if display is not None:
        data["display_show"] = {
            "ms": getattr(display, "last_show_ms", None),
            "kind": getattr(display, "last_show_kind", None),
        }
        # Реальное разрешение подключённого экрана (не cfg["display"]["screen"]
        # — то поле только для driver="sim", для настоящего железа не значит
        # ничего) — веб-интерфейсу нужно знать его для формы загрузки фона
        # (см. www/app.js, подсказка про нужный размер PNG).
        data["display_width"] = display.width
        data["display_height"] = display.height
    return data


@app.route("/api/debug/ozon-balance")
async def api_debug_ozon_balance(request):
    """Диагностика баланса Ozon: сырой `total` (opening/closing_balance и все
    поля) из /v1/finance/balance за последние N дней (сегодня, вчера, ...).
    Позволяет сравнить соседние дни и разобрать, почему баланс "уезжает" на
    границе суток. days=N в query — сколько дней (по умолчанию 4, максимум
    10). Ключи Ozon при этом некуда не утекают: запрос уходит с платы, в
    ответе только суммы."""
    import marketplaces.ozon as ozon_mod
    from utils.time_sync import today_local_bounds

    cfg = _state["cfg"]
    shop = None
    for entry in cfg["marketplaces"]:
        if entry.get("id") == "ozon" and entry.get("api_key"):
            shop = entry
            break
    if shop is None:
        return {"ok": False, "error": "Ozon не настроен"}, 400

    tz = cfg.get("timezone_offset_hours", 3)
    try:
        days = int(request.args.get("days", "4"))
    except (TypeError, ValueError):
        days = 4
    days = max(1, min(days, 10))

    out = []
    for offset in range(days):
        _, _, date_str = today_local_bounds(tz, -offset)
        try:
            total = ozon_mod.debug_balance_total(shop["client_id"], shop["api_key"], date_str)
            out.append({"date": date_str, "total": total})
        except Exception as exc:
            out.append({"date": date_str, "error": str(exc)[:150]})
        # Пауза между запросами к одной площадке (не словить 429) и заодно
        # отдать управление event loop, чтобы кормить watchdog.
        await asyncio.sleep_ms(300)
    return {"ok": True, "days": out}


@app.route("/api/wifi", methods=["POST"])
async def api_wifi(request):
    body = request.json or {}
    cfg = _state["cfg"]
    cfg["wifi"]["ssid"] = body.get("ssid", "")
    cfg["wifi"]["password"] = body.get("password", "")
    config_module.save(cfg)
    asyncio.create_task(_reset_soon())
    return {"ok": True, "message": "saved, rebooting"}


@app.route("/api/wifi/scan")
async def api_wifi_scan(request):
    """Список Wi-Fi сетей вокруг — страница настройки подставляет выбранное
    название в поле SSID, чтобы не вводить его руками."""
    try:
        return {"ok": True, "networks": wifi_manager.scan_networks()}
    except OSError as exc:
        # Радио занято (например, плата прямо сейчас подключается к сети).
        return {"ok": False, "error": str(exc)}, 503


async def _reset_soon():
    await asyncio.sleep(1)
    machine.reset()


@app.route("/api/reboot", methods=["POST"])
async def api_reboot(request):
    """Перезагрузка по явному запросу — нужна там, где настройка (сейчас
    только display.driver) применяется один раз при старте main.py и не
    может быть переключена на живом объекте без пересоздания SPI/пинов."""
    asyncio.create_task(_reset_soon())
    return {"ok": True, "message": "rebooting"}


@app.route("/api/ota/check", methods=["POST"])
async def api_ota_check(request):
    try:
        result = await ota.check()
    except ota.OtaError as exc:
        return {"ok": False, "error": str(exc)}, 502
    return {
        "ok": True,
        "current_version": result["current_version"],
        "available_version": result["available_version"],
        "update_available": result["update_available"],
        "source": ota.source_name(result["source"]),
    }


@app.route("/api/ota/sources", methods=["POST"])
async def api_ota_sources(request):
    """Какие источники обновлений сейчас доступны (GitHub, jsDelivr,
    резервные серверы) — для списка статусов в разделе «Обновление прошивки»."""
    return {"ok": True, "sources": await ota.refresh_sources()}


@app.route("/api/ota/apply", methods=["POST"])
async def api_ota_apply(request):
    """Проверяет ещё раз (на случай если с последней проверки в вебе
    прошло время и версия успела поменяться) и, если обновление реально
    доступно, качает+проверяет все файлы и перезагружает плату — см.
    ota.apply() про то, почему это безопасно на середине сорвавшейся сети."""
    try:
        result = await ota.check()
    except ota.OtaError as exc:
        return {"ok": False, "error": str(exc)}, 502
    if not result["update_available"]:
        return {"ok": False, "error": "обновлений нет"}, 400

    breadcrumb.mark("applying OTA update to version %d" % result["available_version"])
    try:
        await ota.apply(result["manifest"], result["source"])
    except Exception as exc:
        breadcrumb.mark("OTA update failed: %s" % exc)
        return {"ok": False, "error": str(exc)}, 500

    breadcrumb.mark("OTA update applied — rebooting")
    asyncio.create_task(_reset_soon())
    return {"ok": True, "new_version": result["available_version"]}


@app.route("/api/ota/upload/begin", methods=["POST"])
async def api_ota_upload_begin(request):
    """Установка обновления из файла (когда GitHub недоступен): браузер
    разбирает файл и шлёт его содержимое по одному файлу — begin, stage × N,
    commit. Подробности — в конце ota.py."""
    ota.begin_staging()
    return {"ok": True}


@app.route("/api/ota/upload/stage", methods=["POST"])
async def api_ota_upload_stage(request):
    rel_path = request.args.get("path", "")
    expected = request.args.get("sha256", "")
    if not request.body or len(expected) != 64:
        return {"ok": False, "error": "пустое тело или нет sha256"}, 400
    try:
        written = ota.stage_file(rel_path, request.body, expected)
    except ota.OtaError as exc:
        ota.abort_staging()
        return {"ok": False, "error": str(exc)}, 400
    except OSError as exc:
        ota.abort_staging()
        return {"ok": False, "error": "не смог записать %s: %s" % (rel_path, exc)}, 500
    return {"ok": True, "written": written}


@app.route("/api/ota/upload/commit", methods=["POST"])
async def api_ota_upload_commit(request):
    try:
        version = int(request.args.get("version", ""))
    except ValueError:
        ota.abort_staging()
        return {"ok": False, "error": "нет версии"}, 400
    breadcrumb.mark("applying OTA bundle from file, version %d" % version)
    try:
        count = ota.commit_staging(version)
    except OSError as exc:
        return {"ok": False, "error": "не смог применить: %s" % exc}, 500
    breadcrumb.mark("OTA bundle applied — rebooting")
    asyncio.create_task(_reset_soon())
    return {"ok": True, "new_version": version, "files_changed": count}


@app.route("/api/ota/upload/abort", methods=["POST"])
async def api_ota_upload_abort(request):
    ota.abort_staging()
    return {"ok": True}


@app.route("/api/marketplaces/<marketplace_id>/add", methods=["POST"])
async def api_marketplace_add(request, marketplace_id):
    """Добавляет ещё один (пустой, ещё не настроенный) магазин на площадку
    marketplace_id — кнопка "+" в веб-интерфейсе. Реальные API-ключи
    сохраняются отдельным запросом на /api/shops/<key>, этот только
    заводит запись и возвращает её key, чтобы веб знал, куда сохранять."""
    if get_client_class(marketplace_id) is None:
        return {"ok": False, "error": "unknown marketplace"}, 404
    cfg = _state["cfg"]
    key = config_module.add_marketplace_shop(cfg, marketplace_id)
    config_module.save(cfg)
    return {"ok": True, "key": key}


@app.route("/api/shops/<key>", methods=["POST"])
async def api_shop_save(request, key):
    """Сохраняет API-ключи конкретного магазина (адресуется по key, не по
    id площадки — на площадке их может быть несколько, см. config.py)."""
    cfg = _state["cfg"]
    entry = config_module.get_shop(cfg, key)
    if entry is None:
        return {"ok": False, "error": "unknown shop"}, 404
    body = request.json or {}
    updates = {}
    for field in ("client_id", "campaign_id", "api_key"):
        # пустое значение с формы = "оставить как было", не затираем секрет
        if body.get(field):
            updates[field] = body[field]
    config_module.set_shop_settings(cfg, key, updates)
    config_module.save(cfg)
    return {"ok": True}


@app.route("/api/shops/<key>/remove", methods=["POST"])
async def api_shop_remove(request, key):
    """Кнопка "-" — удаляет конкретный магазин целиком (можно удалить и
    последний магазин площадки, она просто перестанет опрашиваться)."""
    cfg = _state["cfg"]
    if not config_module.remove_marketplace_shop(cfg, key):
        return {"ok": False, "error": "unknown shop"}, 404
    config_module.save(cfg)
    return {"ok": True}


@app.route("/api/settings", methods=["POST"])
async def api_settings(request):
    body = request.json or {}
    cfg = _state["cfg"]
    if "poll_interval_sec" in body:
        cfg["poll_interval_sec"] = int(body["poll_interval_sec"])
    if "timezone_offset_hours" in body:
        cfg["timezone_offset_hours"] = float(body["timezone_offset_hours"])
    if "debug_day_offset" in body:
        cfg["debug_day_offset"] = int(body["debug_day_offset"])
    if "display" in body:
        display_updates = dict(body["display"])
        # Видимость маркетплейсов — словарь {id: bool}: сливаем, а не
        # заменяем целиком, иначе устаревшая копия из открытой страницы
        # затирает галочки, снятые до неё.
        for dict_key in ("marketplace_breakdown_visible", "marketplace_shop_visible"):
            if isinstance(display_updates.get(dict_key), dict):
                merged = dict(cfg["display"].get(dict_key) or {})
                merged.update(display_updates[dict_key])
                display_updates[dict_key] = merged
        cfg["display"].update(display_updates)
        display = _state["display"]
        if display is not None and "full_refresh_every" in body["display"]:
            # Живой объект уже создан при старте (см. main.py _get_display)
            # — применяем сразу, без перезагрузки платы (в отличие от
            # driver/screen выше, которые меняют физическую SPI/пин-
            # конфигурацию и требуют настоящего рестарта).
            display.full_refresh_every = cfg["display"].get("full_refresh_every", 50)
        if display is not None and ("partial_update" in body["display"] or "visual_alert" in body["display"]):
            # Визуальное оповещение — полное обновление экрана на каждое
            # изменение, поэтому частичное при нём выключено
            display.set_partial(
                cfg["display"].get("partial_update", True) and not cfg["display"].get("visual_alert", False)
            )
    if "auto_update" in body:
        incoming = body["auto_update"] or {}
        current = dict(cfg.get("auto_update") or {"enabled": True, "hour": 4})
        if "enabled" in incoming:
            current["enabled"] = bool(incoming["enabled"])
        if "hour" in incoming:
            current["hour"] = max(0, min(23, int(incoming["hour"])))
        cfg["auto_update"] = current
    if "web" in body:
        incoming = body["web"] or {}
        current = dict(cfg.get("web") or {"always_advanced": False})
        if "always_advanced" in incoming:
            current["always_advanced"] = bool(incoming["always_advanced"])
        cfg["web"] = current
    if "buzzer" in body:
        cfg["buzzer"].update(body["buzzer"])
        buzzer = _state["buzzer"]
        if buzzer is not None:
            # Живой объект Buzzer уже создан с этими значениями при старте —
            # применяем изменения сразу, без перезагрузки платы.
            buzzer.volume = cfg["buzzer"].get("volume", buzzer.volume)
            buzzer.enabled = cfg["buzzer"].get("enabled", buzzer.enabled)
            buzzer.legacy = bool(cfg["buzzer"].get("legacy_sound", buzzer.legacy))
    config_module.save(cfg)
    engine = _state["engine"]
    # Смена режима, МЕНЯЮЩАГО СОДЕРЖИМОЕ ЭКРАНА (галочки «Маркеты»,
    # «Собрать FBS», баланс Ozon, визуальное оповещение) — сразу перерисовка:
    # иначе галочка сработала бы только на следующем изменении цифр от опроса,
    # и пользователь минуту видел бы старую раскладку. set_partial() выше уже
    # сбросил счётчик для visual_alert, так что первый show() будет честным полным.
    if engine is not None and (
        "show_marketplace_breakdown" in (body.get("display") or {})
        or "visual_alert" in (body.get("display") or {})
        or "show_ozon_balance" in (body.get("display") or {})
        or "show_fbs_reminder" in (body.get("display") or {})
        or "flash_fbs_label" in (body.get("display") or {})
    ):
        try:
            await engine.redraw()
        except Exception as exc:
            print("web_server: не смог перерисовать экран после смены режима:", exc)
    return {"ok": True}


@app.route("/api/refresh", methods=["POST"])
async def api_refresh(request):
    engine = _state["engine"]
    if engine is None:
        return {"ok": False, "error": "not running (provisioning mode)"}, 400
    polled = await engine.poll_once(force=True)
    return {
        "ok": True,
        "polled": polled,
        "stats": engine.latest,
        "errors": engine.last_errors,
        "per_marketplace": engine.per_marketplace,
    }


@app.route("/api/display/preview.bmp")
async def api_preview(request):
    display = _state["display"]
    if display is None:
        return Response(body=b"", status_code=404)
    bmp = to_bmp_bytes(display.buffer, display.width, display.height)
    return Response(body=bmp, headers={"Content-Type": "image/bmp"})


@app.route("/api/display/test", methods=["POST"])
async def api_display_test(request):
    """Рисует экран с подставленными вручную заказами/выручкой — чтобы
    посмотреть, как это будет выглядеть, не дожидаясь реальных данных с
    такими значениями. 0 или отсутствие поля = показать реальные текущие
    (см. StatsEngine.redraw). Реальные данные (self.latest) при этом не
    трогаются — следующий обычный опрос всё равно перерисует настоящими
    цифрами, если они успели измениться."""
    engine = _state["engine"]
    if engine is None:
        return {"ok": False, "error": "not running (provisioning mode)"}, 400

    body = request.json or {}
    try:
        orders = int(body.get("orders") or 0)
        revenue = float(body.get("revenue") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "error": "orders/revenue должны быть числами"}, 400

    # {marketplace_id: {"revenue": .., "orders": ..}} — тест экрана
    # "детализация по маркетплейсам" (см. web_server.py's marketplaces-list
    # в www/, поля "Тест: выручка"/"Тест: заказы" у каждого маркетплейса).
    # "is not None", НЕ просто truthy — {} тоже валидный явный вызов (все
    # тестовые поля очищены в вебе), должен снять сохранённый ранее
    # "липкий" оверрайд (см. StatsEngine._redraw), а не быть неотличимым
    # от "параметр вообще не передавали".
    per_marketplace_override = None
    raw_override = body.get("per_marketplace")
    if raw_override is not None:
        per_marketplace_override = {}
        try:
            for mp_id, values in raw_override.items():
                entry = {}
                if values.get("revenue") is not None:
                    entry["revenue"] = float(values["revenue"])
                if values.get("orders") is not None:
                    entry["orders"] = int(values["orders"])
                if values.get("fbs_orders") is not None:
                    entry["fbs_orders"] = int(values["fbs_orders"])
                if entry:
                    per_marketplace_override[mp_id] = entry
        except (TypeError, ValueError):
            return {"ok": False, "error": "per_marketplace: revenue/orders должны быть числами"}, 400

    try:
        await engine.redraw(orders=orders, revenue=revenue, per_marketplace_override=per_marketplace_override)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}, 500

    if per_marketplace_override is not None:
        cfg = _state["cfg"]
        if cfg["display"].get("mp_test_override") != per_marketplace_override:
            cfg["display"]["mp_test_override"] = per_marketplace_override
            config_module.save(cfg)

    return {"ok": True}


@app.route("/api/layout/text")
async def api_layout_text_get(request):
    """Отдаёт содержимое ОБЩЕГО layout.txt (координаты/шрифты для ОБОИХ
    экранов сразу — 200x200 и 400x300, см. display/layout_common.LAYOUT) —
    для редактирования прямо в браузере, без Thonny/физического доступа к
    плате."""
    return {"ok": True, "path": layout_common.LAYOUT.path, "text": layout_common.LAYOUT.read_text()}


@app.route("/api/layout/fonts")
async def api_layout_fonts(request):
    """Список имён шрифтов, РЕАЛЬНО доступных на этой плате сейчас (сканирует
    display/fonts/*.py) — то, что можно подставлять в поля *.font.* в
    layout.txt. Не статический список из репозитория — плата могла ещё не
    получить свежий OTA с новыми шрифтами, так что это честная проверка "по
    факту"."""
    try:
        names = sorted(
            n[:-3] for n in os.listdir("/display/fonts") if n.endswith(".py")
        )
    except OSError as exc:
        return {"ok": False, "error": str(exc)}, 500
    return {"ok": True, "fonts": names}


@app.route("/api/layout/text", methods=["POST"])
async def api_layout_text_post(request):
    """Сохраняет отредактированный layout.txt и сразу перерисовывает экран
    текущими данными (без нового опроса маркетплейсов) — правка видна на
    экране (или в /api/display/preview.bmp) сразу после нажатия "Применить"."""
    display = _state["display"]
    engine = _state["engine"]
    if display is None or engine is None:
        return {"ok": False, "error": "not running (provisioning mode)"}, 400

    body = request.json or {}
    text = body.get("text")
    if text is None:
        return {"ok": False, "error": "text обязателен"}, 400

    layout_common.LAYOUT.write_text(text)

    try:
        await engine.redraw()
    except Exception as exc:
        return {"ok": True, "saved": True, "redraw_error": str(exc)}
    return {"ok": True, "saved": True}


@app.route("/api/background", methods=["POST"])
async def api_background(request):
    """Заливает новый PNG-фон прямо через веб — без Thonny/mpremote.
    Тело запроса — сырые байты PNG (не multipart/form-data, проще на
    стороне браузера: fetch(..., {body: file})). Конвертация — та же
    check_new_background(), что и для файлов, закинутых вручную в
    display/assets/ (см. display/layout_200x200.py), так что оба пути
    (веб и ручная заливка файла) ведут себя одинаково."""
    display = _state["display"]
    if display is None:
        return {"ok": False, "error": "экран не инициализирован"}, 400

    body = request.body
    if not body:
        # Тело не прочитано — файл больше Request.max_content_length (см.
        # комментарий у поднятого лимита выше). Возвращаем внятную ошибку
        # вместо «это не PNG»: клиент теперь проверяет размер и до отправки.
        try:
            cl = int(request.headers.get("Content-Length") or 0)
        except ValueError:
            cl = 0
        if cl:
            return {"ok": False, "error": "файл больше 1 МБ — уменьши картинку"}, 400
        return {"ok": False, "error": "пустой запрос"}, 400
    if body[:8] != PNG_SIGNATURE:
        return {"ok": False, "error": "это не PNG (нет сигнатуры файла)"}, 400

    cfg = _state["cfg"]
    layout_mod = layout_module.get_layout(display.width, display.height, cfg["display"].get("layout_override"))
    check_bg = getattr(layout_mod, "check_new_background", None)
    if check_bg is None:
        return {"ok": False, "error": "у этого макета экрана нет смены фона картинкой"}, 400

    upload_name = BACKGROUND_UPLOAD_NAME
    if request.args.get("target") == "breakdown":
        if display.width != 400 or not hasattr(layout_mod, "BG_BREAKDOWN_PATH"):
            return {"ok": False, "error": "отдельный фон детализации есть только у макета 400x300"}, 400
        upload_name = "web_upload_breakdown.png"

    path = ASSETS_DIR + "/" + upload_name
    try:
        with open(path, "wb") as f:
            f.write(body)
    except OSError as exc:
        return {"ok": False, "error": "не смог сохранить файл: %s" % exc}, 500

    breadcrumb.mark("converting uploaded background png")
    try:
        applied = check_bg()
    except Exception as exc:
        return {"ok": False, "error": "не смог обработать картинку: %s" % exc}, 500
    breadcrumb.mark("idle (after background upload)")

    if not applied:
        return {
            "ok": False,
            "error": "картинка не подошла (неверный размер или формат — подробности в логе платы)",
        }, 400

    engine = _state["engine"]
    if engine is not None:
        try:
            await engine.redraw()
        except Exception as exc:
            print("web_server: не смог перерисовать экран после смены фона:", exc)

    return {"ok": True}


@app.route("/api/background/bin", methods=["POST"])
async def api_background_bin(request):
    """Готовый 1bpp-кадр из браузера (www/app.js, pngTo1bppFrame): браузер
    сам декодирует PNG через canvas и кладёт яркостный порог — тот же формат,
    что выдаёт display/png_to_bin.py (MSB-first, бит 1 = тёмный пиксель).
    Плата лишь проверяет размер кадра, пишет его в целевой bin и перерисовывает
    экран. Смысл: чистый Python-декод реального PNG на плате идёт ~1.5-2 мин и
    всё это время замораживает веб (HW-подтверждено 2026-12-13), а здесь на
    плату приходит уже готовый кадр за миллисекунды.
    """
    display = _state["display"]
    if display is None:
        return {"ok": False, "error": "экран не инициализирован"}, 400
    body = request.body
    expected = display.width * display.height // 8
    if len(body) != expected:
        return {
            "ok": False,
            "error": "кадр %d байт, а нужно %d (%dx%d)" % (len(body), expected, display.width, display.height),
        }, 400
    cfg = _state["cfg"]
    layout_mod = layout_module.get_layout(
        display.width, display.height, cfg["display"].get("layout_override")
    )
    breakdown = request.args.get("target") == "breakdown"
    if breakdown and not hasattr(layout_mod, "BG_BREAKDOWN_PATH"):
        return {"ok": False, "error": "отдельный фон детализации есть только у макета 400x300"}, 400
    path = layout_mod.BG_BREAKDOWN_PATH if breakdown else layout_mod.BG_PATH
    try:
        with open(path, "wb") as f:
            f.write(body)
    except OSError as exc:
        return {"ok": False, "error": "не смог сохранить кадр: %s" % exc}, 500
    breadcrumb.mark("background bin applied (%s)" % path)
    engine = _state["engine"]
    if engine is not None:
        try:
            await engine.redraw()
        except Exception as exc:
            print("web_server: не смог перерисовать экран после смены фона bin:", exc)
    return {"ok": True}


def _is_safe_filename(name):
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".")


def _list_notifications():
    try:
        names = os.listdir(NOTIFICATIONS_DIR)
    except OSError:
        names = []
    files = []
    for name in sorted(names):
        lower = name.lower()
        ext = lower[lower.rfind("."):] if "." in lower else ""
        try:
            size = os.stat(NOTIFICATIONS_DIR + "/" + name)[6]
        except OSError:
            size = 0
        files.append(
            {"filename": name, "ext": ext, "playable": ext in PLAYABLE_EXTENSIONS, "size": size}
        )
    return files


@app.route("/api/notifications")
async def api_notifications_list(request):
    cfg = _state["cfg"]
    return {
        "files": _list_notifications(),
        "selected": cfg.get("notification_sound", ""),
        # {marketplace_id: filename} — только те маркетплейсы, у которых
        # явно выбрана СВОЯ мелодия (переопределяет "selected" выше). Нет
        # записи для id — играется общий "selected" (см.
        # StatsEngine._sound_for_marketplace).
        "selected_by_marketplace": cfg.get("notification_sounds", {}),
    }


@app.route("/api/notifications/select", methods=["POST"])
async def api_notifications_select(request):
    """marketplace_id в теле — необязательный: без него меняется общий
    (дефолтный) звук, с ним — звук конкретно этого маркетплейса
    (notification_sounds[marketplace_id]), остальные не трогаются."""
    body = request.json or {}
    filename = body.get("filename", "")
    marketplace_id = body.get("marketplace_id")
    cfg = _state["cfg"]

    if marketplace_id and not filename:
        # пустое значение при заданном marketplace_id = убрать override,
        # снова играть общий (дефолтный) звук для этого маркетплейса.
        if get_client_class(marketplace_id) is None:
            return {"ok": False, "error": "unknown marketplace"}, 404
        cfg["notification_sounds"].pop(marketplace_id, None)
        config_module.save(cfg)
        return {"ok": True}

    if not _is_safe_filename(filename):
        return {"ok": False, "error": "bad filename"}, 400
    try:
        os.stat(NOTIFICATIONS_DIR + "/" + filename)
    except OSError:
        return {"ok": False, "error": "file not found"}, 404

    if marketplace_id:
        if get_client_class(marketplace_id) is None:
            return {"ok": False, "error": "unknown marketplace"}, 404
        cfg["notification_sounds"][marketplace_id] = filename
    else:
        cfg["notification_sound"] = filename
    config_module.save(cfg)
    return {"ok": True}


@app.route("/api/notifications/test", methods=["POST"])
async def api_notifications_test(request):
    buzzer = _state["buzzer"]
    if buzzer is None:
        return {"ok": False, "error": "buzzer not ready"}, 400

    body = request.json or {}
    filename = body.get("filename") or _state["cfg"].get("notification_sound", "")
    if not _is_safe_filename(filename):
        return {"ok": False, "error": "bad filename"}, 400

    breadcrumb.mark("playing test notification %s" % filename)
    await buzzer.play_notification(NOTIFICATIONS_DIR + "/" + filename)
    breadcrumb.mark("idle (after test notification)")
    return {"ok": True}


async def run_server(cfg, mode, engine=None, display=None, buzzer=None):
    _state["cfg"] = cfg
    _state["mode"] = mode
    _state["engine"] = engine
    _state["display"] = display
    _state["buzzer"] = buzzer
    await app.start_server(port=80, debug=False)
