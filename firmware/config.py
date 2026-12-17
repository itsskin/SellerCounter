import ujson as json

CONFIG_PATH = "/config.json"

DEFAULT_CONFIG = {
    # Пусто — плата уходит в AP-провижининг при первом включении, пока
    # пользователь не введёт свою сеть через веб-форму. НЕ вписывать сюда
    # реальные SSID/пароль даже временно — этот файл теперь публичный
    # (см. репозиторий на GitHub, OTA), любой дефолт здесь уедет в интернет.
    "wifi": {"ssid": "", "password": ""},
    # Пароль точки доступа единый для всех устройств: он же зашит в QR на заставке
    # (display/start_screen_400x300.bin). Менять только вместе с заставкой.
    "ap": {"ssid": "UBIX monik setup", "password": "ubix102938"},
    # 300 (5 минут), не 60 — на площадке теперь может быть НЕСКОЛЬКО
    # магазинов (см. "marketplaces" ниже), а значит несколько запросов за
    # один цикл опроса; более редкий цикл снижает риск словить rate limit
    # с одного IP (см. также SHOP_REQUEST_GAP_MS в stats_engine.py — пауза
    # МЕЖДУ магазинами одной площадки внутри одного цикла).
    "poll_interval_sec": 300,
    "timezone_offset_hours": 3,
    # Автообновление прошивки (OTA): раз в сутки в окне [hour, hour+1) по
    # местному времени плата сама проверяет и применяет новую версию.
    "auto_update": {"enabled": True, "hour": 4},
    # Веб-интерфейс. always_advanced — галочка «Всегда показывать Advanced»
    # на странице /advanced: при включении корень платы (http://<IP>/)
    # редиректит сразу на /advanced (полные настройки) вместо упрощённого
    # main.html. Редирект относительный (/advanced), поэтому работает при
    # любом (динамическом) IP платы.
    "web": {"always_advanced": False},
    # Временная отладочная настройка: сдвиг "текущего дня" в сутках, на
    # который смотрит вся статистика (0 = сегодня, -1 = вчера). Нужна,
    # когда за сегодня ещё нет продаж и хочется проверить экран/цифры на
    # вчерашних данных. В обычной работе держать 0.
    "debug_day_offset": 0,
    # Отдельного флага "enabled" нет — магазин опрашивается, как только
    # заполнены его обязательные поля (см. marketplaces/registry.py).
    #
    # На одной площадке (id) может быть НЕСКОЛЬКО записей — несколько
    # магазинов/кабинетов под разными API-ключами (см. "+"/"-" в
    # веб-интерфейсе, config.add_marketplace_shop/remove_marketplace_shop).
    # Их заказы и выручка суммируются в одну строку "по площадке" —
    # отдельной разбивки по магазинам в интерфейсе нет (так и задумано).
    # "key" — стабильный уникальный идентификатор ИМЕННО ЭТОЙ записи
    # (не площадки — id у нескольких записей может повторяться), не
    # показывается пользователю, нужен только чтобы веб мог адресовать
    # конкретный магазин (сохранить/удалить именно его) и чтобы
    # stats_engine мог держать "последнее успешное значение" отдельно на
    # каждый магазин, а не только на площадку целиком.
    "marketplaces": [
        {"id": "ozon", "key": "ozon-1", "client_id": "", "api_key": ""},
        {"id": "wb", "key": "wb-1", "api_key": ""},
        {"id": "yandex", "key": "yandex-1", "campaign_id": "", "api_key": ""},
    ],
    # driver: "epd1in54" (1.54" 200x200, SSD1681 — то, что сейчас физически
    # подключено), "epd4in2" (4.2" 400x300, WeAct), или "sim"
    # (без экрана вообще, только превью в браузере). screen — какой размер
    # симулировать, когда driver="sim" ("200x200" или "400x300"), на сам
    # выбор реального железа не влияет.
    # show_fbs_reminder — включает напоминание "Собрать FBS" на экране (см.
    # fbs_label.* в assets/layout*.txt) — рисуется САМО, когда за сегодня
    # реально есть хотя бы один FBS-заказ (см. StatsEngine.latest["fbs_orders"]),
    # и исчезает, когда их нет. Этот чекбокс только включает/выключает саму
    # функцию, не форсирует надпись — см. галочку в веб-интерфейсе, раздел
    # "Маркетплейсы".
    "display": {
        # По умолчанию экран 4.2" (400x300). Для 200x200 драйвер выставляется
        # при прошивке (профиль устройства), а не здесь.
        "driver": "epd4in2",
        "screen": "400x300",
        "rotation": 0,
        # Раз в сколько обновлений экрана делать ЧЕСТНЫЙ full refresh
        # (без температурного трюка на "быстрый" — см. display/epd4in2.py
        # и display/epd1in54.py, show()) — чистит лёгкие призраки
        # предыдущих кадров, которые "быстрый" вариант со временем
        # оставляет, несмотря на формально полное перещёлкивание пикселей.
        # Первое обновление после включения платы — всегда честное,
        # независимо от этого числа (см. self._update_count в драйвере).
        # Применяется сразу, без перезагрузки платы (см. web_server.py
        # /api/settings — живой объект display уже создан при старте).
        "full_refresh_every": 50,
        "partial_update": True,
        # час (местное время), в который при частичном обновлении делается
        # честный полный refresh; null — не делать
        "full_refresh_hour": 4,
        "beep_on_sale": True,
        # Визуальное оповещение: при включении каждое обновление экрана —
        # полное (с миганием, привлекает внимание), частичное отключается;
        # при выключении — частичное (если включено partial_update)
        "visual_alert": False,
        "show_fbs_reminder": False,
        # Галочка «Отображать текущий баланс Ozon» в /advanced: строка с
        # балансом счёта (метод /v1/finance/balance, раздел «Финансы →
        # Баланс» кабинета) под числом заказов на экране «Итоги» (см.
        # balance.* в layout.txt и stats_engine._redraw). По умолчанию
        # выключена — строка появляется только по явному включению.
        "show_ozon_balance": False,
        # Галочка «Flash FBS уведомление» в /advanced: когда есть несобранные
        # FBS-заказы, надпись "FBS" мигает в правом нижнем углу «Итогов»
        # (текст/шрифт/координаты/период — fbs_flash.* в layout.txt, тик —
        # stats_engine.tick_flash). По умолчанию выключена.
        "flash_fbs_label": False,
        # Пусто — макет выбирается автоматически по РЕАЛЬНОМУ разрешению
        # подключённого физического экрана (см. display/layout.py
        # get_layout). "200x200" или "400x300" — принудительно рисовать
        # именно этот макет поверх любого физически подключённого экрана
        # (см. layout_override в display/layout.py) — для разработки/
        # проверки вёрстки макета без физического переключения панелей:
        # например можно держать подключённым большой 400x300 экран и
        # смотреть, как будет выглядеть макет 200x200 (он просто займёт
        # верхний левый угол буфера физического экрана, остальное
        # останется пустым). Сам физический драйвер (display.driver выше)
        # не трогает — SPI/буфер экрана работают со своим настоящим
        # разрешением как обычно, меняется только то, какой код рисования
        # вызывается.
        "layout_override": "",
        # Экран "детализация по маркетплейсам" — только для 400x300 (см.
        # display/layout_400x300.py), вместо одной общей суммы показывает
        # каждый подключённый маркетплейс отдельным столбиком (короткая
        # подпись "Oz"/"Wb"/"Ya" — см. MarketplaceClient.short_label — плюс
        # его выручка и заказы). Столбики — только по маркетплейсам, которые
        # реально опрашиваются (заполнены ключи).
        "show_marketplace_breakdown": False,
        # {marketplace_id: bool} — какие из них показывать на этом экране,
        # НЕЗАВИСИМО от show_marketplace_breakdown выше (например можно
        # держать включённым сам режим, но скрыть маркетплейс с маленькими
        # продажами и следить только за одним-двумя важными). Отсутствие
        # ключа = показывать (дефолт "все включены", не нужно вручную
        # включать каждый при первой настройке).
        "marketplace_breakdown_visible": {},
        # {ключ магазина: bool} — учитывать ли конкретный магазин на экране
        # «Маркеты» (нет записи = учитывается). Экран Итоги не затрагивает.
        "marketplace_shop_visible": {},
        # Тестовые значения по маркетплейсам {id: {revenue, orders, fbs_orders}} —
        # применяются всегда, пока заполнены, и переживают перезагрузку.
        "mp_test_override": {},
        # [marketplace_id, ...] — порядок столбиков слева направо (веб-
        # интерфейс, раздел "Маркетплейсы", стрелки вверх/вниз у каждого).
        # Пусто — порядок как в cfg["marketplaces"] (по умолчанию Ozon/WB/
        # Yandex). Id, которых нет в списке (например добавили новый
        # маркетплейс уже после того, как порядок настроили руками), просто
        # дорисовываются в конце в естественном порядке — не ломает экран.
        "marketplace_breakdown_order": [],
    },
    # volume: 0-500%. 100 — как есть (для тонов это уже физический потолок
    # громкости на 3.3В, см. buzzer.py). Для .wav можно поднимать выше 100,
    # чтобы цифрово усилить тихую запись (с искажениями на больших значениях,
    # чем выше — тем сильнее).
    # night_mode: окно времени (локальное, timezone_offset_hours), когда
    # уведомления о продажах молчат (см. StatsEngine._in_night_mode) — сам
    # опрос маркетплейсов и экран это не трогает, только звук. start/end —
    # "HH:MM". start > end означает окно через полночь (например
    # "22:00"-"08:00"). start == end — ночной режим фактически выключен,
    # даже если enabled=True (пустой диапазон).
    "buzzer": {
        "pin": 13,
        "enabled": True,
        # 25 — тихо и при этом слышно на зумере MH-FMD (ниже ~20% сигнал почти пропадает).
        "volume": 25,
        # True — модуль с обратной логикой (звучит на НИЗКОМ уровне, «low level trigger», так ведёт себя
        # MH-FMD из наших партий): в покое пин на высоком уровне и модуль молчит. По умолчанию True для НОВЫХ
        # плат (без config.json). Платы с уже сохранённым конфигом без этого ключа остаются на False (см. load()):
        # у них модуль с прямой логикой, и инверсия дала бы постоянный гул.
        "invert": True,
        # True — «legacy sound»: звуки как раньше, без обработки (без плавного нарастания/затухания нот
        # и без автоподбора октавы, при включении прежний сигнал из трёх тонов). По умолчанию мягкий звук.
        # Переключается галочкой на странице /advanced.
        "legacy_sound": False,
        "night_mode": {"enabled": False, "start": "22:00", "end": "08:00"},
        # Отдельный переключатель конкретно для сигнала при ФИЗИЧЕСКОМ
        # включении платы (main.py: beep() + startup_chime(), только на
        # machine.reset_cause() == PWRON_RESET) — независим от "enabled"
        # выше (тот глушит вообще всё; этот — только звук включения,
        # продажи/тест по-прежнему звучат). На обычные перезагрузки
        # (сохранение настроек, OTA и т.п.) не влияет — там теперь тихо
        # всегда, ни этот флаг, ни watchdog_sound ниже. Проверяется ОДИН
        # раз, в main.py при старте — в отличие от enabled/volume, тут нет
        # живого объекта Buzzer, который можно поменять на лету, только со
        # следующего включения.
        "boot_sound": True,
        # Отдельный сигнал именно для перезагрузки по watchdog (см.
        # main.py: reset_cause() == WDT_RESET) — изначально был нужен, чтобы
        # на слух сразу отличать самостоятельный сбой от обычной
        # ручной/деплойной перезагрузки, не заглядывая в лог через serial.
        # По просьбе пользователя выключен по умолчанию: root-cause того,
        # из-за чего плата вообще зависала (raw-REPL сессия обрывала
        # main.py без restart), давно найден и устранён, watchdog-сбросы
        # больше не случаются в обычной работе. Та же логика проверки один
        # раз при старте, что и у boot_sound.
        "watchdog_sound": False,
    },
    # Имя файла в /notifications/, который играется при новой продаже и по
    # кнопке "Тест" в веб-интерфейсе (см. web_server.py: /api/notifications*)
    # — дефолт/фолбэк для маркетплейсов без своей мелодии в
    # notification_sounds ниже.
    "notification_sound": "ozon.mid",
    # Мелодия конкретного маркетплейса (id -> имя файла в /notifications/),
    # переопределяет notification_sound выше только для этого маркетплейса.
    # Нет записи для id — играется общий notification_sound. См.
    # StatsEngine._sound_for_marketplace.
    # Звуки по умолчанию: Ozon играет общий (выше), у Wildberries и Яндекс Маркета свои.
    "notification_sounds": {"wb": "wb.mid", "yandex": "yandex.mid"},
}


def _deep_merge(defaults, overrides):
    result = dict(defaults)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _shop_key(marketplace_id, existing_keys):
    n = 1
    while "%s-%d" % (marketplace_id, n) in existing_keys:
        n += 1
    return "%s-%d" % (marketplace_id, n)


def _ensure_marketplace_keys(cfg):
    """Миграция: config.json, сохранённый ДО поддержки нескольких магазинов
    на одной площадке, не имеет "key" у записей marketplaces — присваиваем
    один раз при загрузке, стабильно (id + первый свободный номер), не
    трогая записи, у которых key уже есть."""
    existing_keys = set(e["key"] for e in cfg["marketplaces"] if e.get("key"))
    for entry in cfg["marketplaces"]:
        if entry.get("key"):
            continue
        entry["key"] = _shop_key(entry["id"], existing_keys)
        existing_keys.add(entry["key"])
    return cfg


def load():
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    else:
        cfg = _deep_merge(DEFAULT_CONFIG, data)
        # Конфиг уже был сохранён до появления флага buzzer.invert — значит, плата работает с прежним
        # (прямым) зумером: не включаем инверсию задним числом.
        if "invert" not in (data.get("buzzer") or {}):
            cfg["buzzer"]["invert"] = False
    # Миграция: прежнее имя точки доступа по умолчанию -> новое. Имя, которое
    # пользователь задал сам, не трогаем.
    if cfg["ap"].get("ssid") in ("SellerCounter-Setup", "UBIX Setup"):
        cfg["ap"]["ssid"] = DEFAULT_CONFIG["ap"]["ssid"]
    # Миграция звуков: файлы мелодий могли сменить (остался только набор start/ozon/wb/yandex) —
    # если выбранного файла больше нет, берём звук по умолчанию вместо тишины.
    try:
        import os

        names = os.listdir("/notifications")
    except OSError:
        names = None
    if names is not None:
        if cfg.get("notification_sound") not in names:
            cfg["notification_sound"] = DEFAULT_CONFIG["notification_sound"]
        sounds = cfg.get("notification_sounds", {})
        for key in [k for k, v in sounds.items() if v not in names]:
            if DEFAULT_CONFIG["notification_sounds"].get(key) in names:
                sounds[key] = DEFAULT_CONFIG["notification_sounds"][key]
            else:
                del sounds[key]
    return _ensure_marketplace_keys(cfg)


def save(cfg):
    tmp_path = CONFIG_PATH + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(cfg, f)
    try:
        import os
        os.remove(CONFIG_PATH)
    except OSError:
        pass
    import os
    os.rename(tmp_path, CONFIG_PATH)


def has_wifi_credentials(cfg):
    return bool(cfg["wifi"]["ssid"])


def get_shop(cfg, key):
    """Находит запись конкретного магазина по её "key" (не по id площадки —
    их на одной площадке может быть несколько, см. DEFAULT_CONFIG выше)."""
    for entry in cfg["marketplaces"]:
        if entry.get("key") == key:
            return entry
    return None


def set_shop_settings(cfg, key, updates):
    """True, если магазин с таким key нашёлся и обновился; False — если
    такого key нет (например уже удалили с другой вкладки)."""
    entry = get_shop(cfg, key)
    if entry is None:
        return False
    entry.update(updates)
    return True


def add_marketplace_shop(cfg, marketplace_id):
    """Добавляет пустой (ещё не настроенный) магазин на площадку
    marketplace_id — веб-форма "+" рядом с площадкой. Возвращает key новой
    записи, чтобы веб сразу мог адресовать её (сохранить введённые поля)."""
    existing_keys = set(e["key"] for e in cfg["marketplaces"] if e.get("key"))
    key = _shop_key(marketplace_id, existing_keys)
    cfg["marketplaces"].append({"id": marketplace_id, "key": key})
    return key


def remove_marketplace_shop(cfg, key):
    """True, если магазин с таким key нашёлся и удалился. Можно удалить
    вообще все магазины площадки, включая последний — площадка просто
    перестанет опрашиваться, как и раньше при пустых полях."""
    for i, entry in enumerate(cfg["marketplaces"]):
        if entry.get("key") == key:
            del cfg["marketplaces"][i]
            return True
    return False
