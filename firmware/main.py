try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

import machine
import time

import breadcrumb
import config as config_module
import ota
import wifi_manager
from buzzer import Buzzer
from display import layout
from utils.time_sync import sync_ntp
from web_server import run_server

# Печатаем СРАЗУ при импорте, до всего остального — если прошлая загрузка
# закончилась зависанием + сбросом по watchdog (см. WDT ниже), это первое,
# что должно попасть в лог, до того как что-либо новое допишет своих
# отметок в last_activity.txt (см. breadcrumb.py — история, не одна
# строка, поэтому дописывание новых меток её не портит, но лучше всё равно
# смотреть именно тут, в самом первом выводе после загрузки). Пустой
# список — самая первая загрузка вообще (файла ещё нет) или чистое штатное
# выключение/сброс не через зависание.
_history_before_boot = breadcrumb.read_history()
if _history_before_boot:
    print("main: активность до этой загрузки (от старой к новой):")
    for _line in _history_before_boot:
        print("  " + _line)

# Отдельный постоянный счётчик именно watchdog-сбросов (см. breadcrumb.py —
# read_history() хранит только ~15 минут вглубь, этого счётчика хватает на
# сколь угодно долгий промежуток без подключения к компьютеру, например
# тест на отдельном источнике питания).
if machine.reset_cause() == machine.WDT_RESET:
    _wdt_count = breadcrumb.mark_wdt_reset()
    print("main: это перезагрузка по watchdog, счётчик сбросов = %d" % _wdt_count)


def _get_display(cfg):
    driver_name = cfg["display"].get("driver", "sim")
    if driver_name == "epd4in2":
        from display.epd4in2 import Epd4in2Display
        display = Epd4in2Display()
    elif driver_name == "epd1in54":
        from display.epd1in54 import Epd1in54Display
        display = Epd1in54Display()
    else:
        # "sim" — превью в браузере без физического экрана; какой размер
        # симулировать, берём из cfg["display"]["screen"] (независимо от
        # driver, чтобы можно было проверить оба макета без железа).
        from display.framebuf_sim import SimDisplay
        screen = cfg["display"].get("screen", "400x300")
        if screen == "200x200":
            display = SimDisplay(width=200, height=200)
        else:
            display = SimDisplay(width=400, height=300)
    # full_refresh_every не существует у SimDisplay (нет реального
    # температурного трюка, которым нужно управлять) — устанавливаем
    # безусловно всё равно, простой лишний атрибут ей не мешает, а
    # реальным epd4in2/epd1in54 это подхватывает cfg сразу при старте, а не
    # только дефолт класса (см. config.py, web_server.py /api/settings —
    # там же живое обновление без перезагрузки платы).
    display.full_refresh_every = cfg["display"].get("full_refresh_every", 50)
    display.set_partial(
        cfg["display"].get("partial_update", True) and not cfg["display"].get("visual_alert", False)
    )
    display.full_refresh_hour = cfg["display"].get("full_refresh_hour", 4)
    display.tz_offset_hours = cfg.get("timezone_offset_hours", 3)
    return display


# 3 минуты — компромисс между двумя разными сценариями:
# 1) Заливка кода по USB (tools/mpy-raw-serial) — raw-REPL сессии полностью
#    останавливают event loop (а значит и кормёжку) на всё время, пока плата
#    в raw REPL. После урезания набора шрифтов (~600КБ вместо ~2.3МБ, см.
#    generate_verdana_font.py/generate_orbitron_font.py) заливка одного
#    файла укладывается в секунды — тут хватило бы и 1 минуты.
# 2) Обычный опрос маркетплейсов (stats_engine.poll_once) — HW-подтверждено:
#    на 1-минутном таймауте плата реально роняла себя по watchdog ПРИ ЭТОМ,
#    без всякой заливки по USB — каждый HTTP-запрос синхронный с таймаутом
#    до 15с (utils/http.py), а за один цикл их несколько (Ozon FBS+FBO, WB,
#    Yandex, у каждой площадки может быть больше одного магазина) — если
#    несколько подряд подвисают близко к таймауту (например когда сам
#    маркетплейс отвечает медленно/деградировал), суммарное время
#    блокировки event loop реально может приблизиться к 60с почти без
#    запаса. 3 минуты дают комфортный запас на этот случай, оставаясь
#    заметно короче прежних 10 минут.
WDT_TIMEOUT_MS = 3 * 60_000
WDT_FEED_INTERVAL_MS = 5_000
# Как часто писать отдельную (более частую, чем обычные breadcrumb) метку
# именно кормёжки watchdog — см. комментарий в _feed_watchdog ниже.
WDT_MARK_INTERVAL_MS = 30_000


async def _feed_watchdog(wdt):
    """Аппаратный watchdog (machine.WDT) — если событийный цикл когда-либо
    намертво зависнет (по ЛЮБОЙ причине — необработанное исключение,
    зависший сокет без таймаута, баг в новом коде и т.п.), эта корутина
    просто перестанет получать своё время в cooperative-шедулере вместе со
    всеми остальными задачами, кормёжка прекратится, и через WDT_TIMEOUT_MS
    плата перезагрузится сама — без необходимости физически переткнуть
    кабель (см. запрос пользователя "почему надо постоянно передёргивать").
    watchdog не отключаем даже если что-то из остального не запустилось —
    так безопаснее, чем тихо повиснуть навсегда.

    Отдельно пишем метку именно кормёжки (не обычные breadcrumb.mark() у
    опроса/экрана — те редкие и ничего не говорят о том, продолжался ли
    именно ЭТОТ цикл кормёжки вплоть до сброса). Раз в WDT_MARK_INTERVAL_MS
    (30с — компромисс между точностью и износом флеша), а не на каждое
    кормление (5с) — этого достаточно, чтобы после сброса увидеть, за
    сколько секунд ДО него реально прекратилось кормление: если вплотную к
    моменту сброса — значит завис именно наш событийный цикл; если разрыв
    заметно больше WDT_MARK_INTERVAL_MS — значит наш цикл кормил исправно,
    а сбросило что-то ДРУГОЕ (например собственный Task Watchdog ESP-IDF
    из-за зависания системной задачи вроде драйвера Wi-Fi — у него тот же
    reset_cause(), что и у machine.WDT, различить иначе нельзя)."""
    last_mark = time.ticks_ms()
    while True:
        wdt.feed()
        now = time.ticks_ms()
        if time.ticks_diff(now, last_mark) >= WDT_MARK_INTERVAL_MS:
            breadcrumb.mark("wdt fed")
            last_mark = now
        await asyncio.sleep_ms(WDT_FEED_INTERVAL_MS)


AUTO_UPDATE_POLL_SEC = 60


def _auto_update_cycle_key(cfg):
    """(год, месяц, день) текущего дня по местному времени, если время уже
    синхронизировано по NTP, и час; иначе None."""
    shifted = time.time() + int(cfg.get("timezone_offset_hours", 3) * 3600)
    t = time.gmtime(shifted)
    if t[0] < 2024:
        return None
    return (t[0], t[1], t[2]), t[3]


SOURCES_MONITOR_FIRST_SEC = 90
SOURCES_MONITOR_INTERVAL_SEC = 30 * 60


async def _sources_monitor():
    """Фоновая проверка доступности источников обновлений (GitHub, jsDelivr,
    резервные серверы) — первый раз через 90 с после старта, дальше раз в
    30 минут. Результат лежит в ota.last_sources и показывается в веб-
    интерфейсе (/api/state) без ожидания запроса. Каждая проверка блокирует
    цикл не дольше STATUS_TIMEOUT_SEC на источник (см. ota.check_sources)."""
    await asyncio.sleep(SOURCES_MONITOR_FIRST_SEC)
    while True:
        try:
            await ota.refresh_sources()
        except Exception as exc:
            print("sources monitor:", exc)
        await asyncio.sleep(SOURCES_MONITOR_INTERVAL_SEC)


async def _auto_update(cfg):
    """Раз в сутки САМА проверяет и, если есть новая версия, применяет
    OTA-обновление — без участия человека (ручные кнопки в веб-интерфейсе,
    см. web_server.py /api/ota/check и /apply, остаются как есть). Окно —
    [hour, hour+1) по местному времени (cfg["auto_update"], по умолчанию 4
    утра, настраивается и выключается из веба без перезагрузки: cfg — тот же
    объект, что у веб-сервера). Раз в минуту смотрим на часы; внутри окна
    проверка выполняется один раз за день (после перезагрузки от самого
    обновления — ещё один, дешёвый, «обновлений нет»). Если плата включена
    вне окна, проверка не запускается до следующего окна. Сбой проверки или
    применения (нет сети, источники недоступны) не фатален — ждём
    следующего окна."""
    done_day = None
    while True:
        await asyncio.sleep(AUTO_UPDATE_POLL_SEC)
        conf = cfg.get("auto_update") or {}
        if not conf.get("enabled", True):
            continue
        now = _auto_update_cycle_key(cfg)
        if now is None:
            continue
        day, hour = now
        if hour != int(conf.get("hour", 4)) or day == done_day:
            continue
        done_day = day
        try:
            breadcrumb.mark("auto-update: checking")
            result = await ota.check()
        except ota.OtaError as exc:
            breadcrumb.mark("auto-update: check failed - %s" % exc)
            continue
        if not result["update_available"]:
            breadcrumb.mark("auto-update: up to date (v%d)" % result["current_version"])
            continue
        breadcrumb.mark("auto-update: applying v%d" % result["available_version"])
        try:
            await ota.apply(result["manifest"], result["source"])
        except Exception as exc:
            breadcrumb.mark("auto-update: apply failed - %s" % exc)
            continue
        breadcrumb.mark("auto-update: applied v%d, rebooting" % result["available_version"])
        machine.reset()


async def _safe_render(display, data):
    """Рендерит и показывает экран, но не роняет всю плату, если с
    экраном что-то не так (HW busy timeout и т.п.) — WiFi/веб-сервер/опрос
    маркетплейсов должны работать независимо от того, жив ли экран."""
    try:
        layout.get_layout(display.width, display.height).render(display.fb, data)
        await display.show()
    except Exception as exc:
        print("main: display error (продолжаем без экрана):", exc)


async def _run_provisioning_async(cfg, display, buzzer, wdt):
    # gather, а не последовательно — render (у e-paper ~20с) не должен
    # блокировать доступность страницы провижининга, см. пояснение в
    # display/epd1in54.py._wait_busy и main()._run_normal ниже.
    await asyncio.gather(
        _safe_render(display, {"orders": 0, "revenue": 0, "ip": wifi_manager.AP_IP, "show_start_screen": True}),
        run_server(cfg, mode="provisioning", display=display, buzzer=buzzer),
        _feed_watchdog(wdt),
    )


def _run_provisioning(cfg, display, buzzer, wdt):
    """Ждём пока пользователь введёт домашний Wi-Fi через веб-форму. Точка
    доступа к этому моменту уже поднята в main(). Обработчик /api/wifi
    сохраняет конфиг и перезагружает плату — оттуда управление уже пойдёт
    в обычный (STA) режим."""
    asyncio.run(_run_provisioning_async(cfg, display, buzzer, wdt))


async def _run_normal(cfg, engine, display, buzzer, wdt):
    # Диагностика (см. историю проекта): временно выключали веб-сервер из
    # этого gather(), чтобы проверить, зависает ли основной цикл (опрос+
    # экран+watchdog) сам по себе, без веба. Пассивное наблюдение поймало
    # watchdog-сброс ДАЖЕ с выключенным веб-сервером — последняя метка
    # breadcrumb перед крахом была "idle (after redraw)" (полный простой,
    # ни сети, ни экрана) — то есть веб-сервер тут ни при чём, дело в чём-то
    # более базовом (планировщик asyncio / Wi-Fi-радио в простое / что-то
    # на уровне ESP-IDF). Веб возвращён обратно.
    await asyncio.gather(
        run_server(cfg, mode="normal", engine=engine, display=display, buzzer=buzzer),
        engine.run(),
        _feed_watchdog(wdt),
        _auto_update(cfg),
        _sources_monitor(),
    )


def _play_start_sound(cfg, buzzer):
    """Звук при запуске. Играется и в режиме настройки Wi-Fi (свежая плата без Wi-Fi), и в обычном режиме.
    Раньше жил только в обычном пути, после подключения к Wi-Fi, и на только что прошитой плате молчал."""
    cause = machine.reset_cause()
    # Первый запуск (config.json ещё не создан — плата только что прошита): мелодия при ЛЮБОМ сбросе, кроме
    # watchdog. После прошивки по USB причина сброса зависит от разъёма (UART или native USB) и не всегда
    # PWRON_RESET, а первое включение должно быть слышно. Дальше — как раньше: мелодия при включении питания
    # (и при аппаратном сбросе), тишина при программных перезагрузках (сохранение настроек, OTA).
    try:
        import os

        os.stat(config_module.CONFIG_PATH)
        first_run = False
    except OSError:
        first_run = True
    power_on = (machine.PWRON_RESET, getattr(machine, "HARD_RESET", machine.PWRON_RESET))
    if cause == machine.WDT_RESET:
        if cfg["buzzer"].get("watchdog_sound", True):
            buzzer.beep(440, 3000)
    elif cause in power_on or first_run:
        if cfg["buzzer"].get("boot_sound", True):
            buzzer.play_boot_sound()


def main():
    cfg = config_module.load()

    # Точка доступа остаётся включённой всегда, даже после успешного
    # подключения к домашнему Wi-Fi (ESP32 поддерживает AP+STA одновременно).
    # Это позволяет в любой момент подключиться к UBIX monik setup и
    # зайти на http://192.168.4.1/, чтобы посмотреть, какой IP плата
    # получила от роутера, без доступа к самому роутеру.
    wifi_manager.start_ap(cfg["ap"]["ssid"], cfg["ap"]["password"])
    print(
        "AP always-on: connect to '%s', open http://%s/"
        % (cfg["ap"]["ssid"], wifi_manager.AP_IP)
    )

    display = _get_display(cfg)

    # Если в display/assets/ на плате появился новый .png — конвертируем
    # его в фон экрана и удаляем (см. check_new_background() у обоих
    # макетов, layout_200x200.py и layout_400x300.py) — getattr на случай,
    # если когда-нибудь появится макет вообще без фона-картинки.
    layout_mod = layout.get_layout(display.width, display.height, cfg["display"].get("layout_override"))
    check_bg = getattr(layout_mod, "check_new_background", None)
    if check_bg is not None:
        try:
            check_bg()
        except Exception as exc:
            print("main: не смог обработать новый фон (продолжаем со старым):", exc)

    # Зуммер создаём сразу (даже до Wi-Fi) — так кнопка "Тест" в
    # веб-интерфейсе работает и во время провижининга через точку доступа.
    buzzer = Buzzer(
        cfg["buzzer"]["pin"],
        cfg["buzzer"].get("enabled", True),
        cfg["buzzer"].get("volume", 100),
        cfg["buzzer"].get("invert", False),
        cfg["buzzer"].get("legacy_sound", False),
    )

    # Аппаратный watchdog — см. _feed_watchdog() выше про то, зачем он
    # вообще нужен. Создаём один раз здесь (общий и для провижининга, и для
    # обычного режима) — после создания WDT выключить нельзя (так и
    # задумано у ESP32/MicroPython), это осознанный выбор "лучше лишний
    # автоматический ребут, чем зависшая насмерть плата".
    wdt = machine.WDT(timeout=WDT_TIMEOUT_MS)

    if not config_module.has_wifi_credentials(cfg):
        _play_start_sound(cfg, buzzer)
        _run_provisioning(cfg, display, buzzer, wdt)
        return

    breadcrumb.mark("connecting wifi (boot)")
    sta = wifi_manager.connect_sta(cfg["wifi"]["ssid"], cfg["wifi"]["password"])
    if sta is None:
        # Сеть недоступна (роутер выключен, другой диапазон и т.п.) —
        # продолжаем в обычном режиме: экран, тестовые значения и веб-
        # интерфейс через точку доступа работают, опрос API просто даёт
        # ошибки. Раньше тут был режим "только AP", без движка и экрана.
        print("Could not connect to saved Wi-Fi, running offline (AP always-on)")
    else:
        print("Wi-Fi connected: IP from router =", wifi_manager.get_sta_ip())
        breadcrumb.mark("syncing ntp (boot)")
        sync_ntp()

    # Три разных случая, по причине сброса (machine.reset_cause()), и для
    # каждого — свой отдельный переключатель в настройках (независимо от
    # общего "выключить звук" — тот глушит вообще всё, эти только звук
    # загрузки):
    #  - PWRON_RESET (физическое включение/подключение питания) — обычная
    #    мелодия "всё готово" (buzzer.boot_sound), как и раньше.
    #  - WDT_RESET (самостоятельный сброс по watchdog, см. _feed_watchdog
    #    ниже) — ДРУГОЙ, специально узнаваемый на слух сигнал (чистый тон
    #    440Гц/3с, "нота Ля") вместо обычной мелодии (buzzer.watchdog_sound).
    #    По просьбе пользователя — чтобы на слух сразу отличать
    #    самостоятельный watchdog-краш от обычной перезагрузки, не
    #    заглядывая каждый раз в лог через serial.
    #  - Всё остальное (обычный machine.reset() — сохранение настроек, OTA,
    #    заливка кода и т.п.) — молчим. Раньше играла та же мелодия, что и
    #    на PWRON, но таких перезагрузок в обычной жизни платы (настройки,
    #    OTA) достаточно много, чтобы звук на каждую из них был просто
    #    шумом, а не полезным сигналом.
    _play_start_sound(cfg, buzzer)

    from stats_engine import StatsEngine

    engine = StatsEngine(cfg, display, buzzer, wifi_manager.get_ip)

    # Отдельного "первого опроса перед стартом сервера" тут больше нет.
    # engine.run() (см. ниже, внутри _run_normal) сам опрашивает
    # маркетплейсы на первой же итерации без всякого force=True — это
    # обычный poll_once(), но т.к. self._last_poll_ticks ещё None, троттлинг
    # ("не чаще раза в poll_interval_sec") на самый первый вызов не
    # действует, он всё равно происходит сразу.
    #
    # Раньше эта строка запускалась в ОТДЕЛЬНОМ asyncio.run() ДО старта
    # веб-сервера — специально, чтобы не было двух подряд полных обновлений
    # экрана ("0", а через секунды поверх него реальные цифры). Это по
    # прежнему так (веб-сервер видит уже настоящие данные с самого начала).
    # Но раз e-paper показывает данные только когда они реально изменились
    # (self._displayed), и раз это единственное полное обновление всё равно
    # происходит ДО того, как что-либо ещё запущено — веб-сервер был
    # недоступен все ~20-30с, пока шло это самое первое обновление экрана
    # (HW-подтверждено: "маректы опрошены, а web не отвечает"). Раз
    # display.show() теперь async и отдаёт управление event loop во время
    # busy-wait (см. epd1in54.py), достаточно, чтобы первый опрос+рендер
    # шёл в ТОМ ЖЕ event loop, что и веб-сервер (через gather в
    # _run_normal), а не в отдельном asyncio.run() до него — тогда сервер
    # отвечает параллельно, а не после.
    breadcrumb.mark("starting main loop (web+poll+watchdog)")
    asyncio.run(_run_normal(cfg, engine, display, buzzer, wdt))


try:
    main()
except OSError as exc:
    if exc.args and exc.args[0] == 112:  # EADDRINUSE
        print(
            "\n[main] Порт 80 уже занят предыдущим запуском (характерно для "
            "повторного 'import main' в той же сессии Thonny без полного "
            "сброса — soft reset не всегда освобождает сокет). Сделай "
            "настоящий сброс: физически отключи-подключи USB или выполни "
            "machine.reset(), затем запусти import main заново.\n"
        )
    else:
        raise
