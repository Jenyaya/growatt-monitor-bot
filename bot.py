import os
import json
import time
import random
from datetime import datetime, timezone, timedelta
import requests

try:
    from quotes import QUOTES_BY_THEME
except ImportError:
    QUOTES_BY_THEME = {}

API_TOKEN = os.environ["GROWATT_TOKEN"]
DEVICE_SN = os.environ["GROWATT_SN"]
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_IDS = [cid.strip() for cid in os.environ["TG_CHAT_ID"].split(",") if cid.strip()]
STATE_FILE = "state.txt"
HISTORY_FILE = "history.json"

BATTERY_STATUSES = {2}
GRID_STATUSES = {1, 5, 6, 8, 9, 10, 11}
HIGH_LOAD_THRESHOLD_W = 2500
HIGH_LOAD_RESET_W = 1700

# Налаштування цитат/анекдотів із файлу quotes.py: "light", "psalms", "animals", або None
QUOTES_THEME = "psycho_animals_xmas"

KYIV_TZ = timezone(timedelta(hours=2))  # EET (взимку UTC+2, влітку UTC+3)


def format_duration(seconds):
    """Форматує секунди у читабельний вигляд: '3 год 15 хв' або '45 хв'."""
    seconds = max(0, int(seconds))
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60

    parts = []
    if days > 0:
        parts.append(f"{days} дн")
    if hours > 0:
        parts.append(f"{hours} год")
    if minutes > 0 or not parts:
        parts.append(f"{minutes} хв")
    return " ".join(parts)


def load_history():
    """Завантажує історію інтервалів роботи (grid/battery) за останні 35 днів."""
    if not os.path.exists(HISTORY_FILE):
        return {"current_mode": None, "current_start": None, "intervals": [], "last_weekly_report": ""}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                return {"current_mode": None, "current_start": None, "intervals": [], "last_weekly_report": ""}
            data.setdefault("intervals", [])
            data.setdefault("last_weekly_report", "")
            return data
    except Exception as e:
        print(f"Помилка читання {HISTORY_FILE}: {e}")
        return {"current_mode": None, "current_start": None, "intervals": [], "last_weekly_report": ""}


def save_history(history, now_ts):
    """Зберігає історію та очищає записи старіші за 35 днів."""
    cutoff = now_ts - 35 * 86400
    history["intervals"] = [
        iv for iv in history.get("intervals", []) if iv.get("end", 0) > cutoff
    ]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def calc_period_stats(history, now_ts, days):
    """Рахує час зі світлом, час без світла, відсотки та кількість відключень за N днів."""
    window_start = now_ts - days * 86400
    all_intervals = list(history.get("intervals", []))

    cur_mode = history.get("current_mode")
    cur_start = history.get("current_start")
    if cur_mode in ("grid", "battery") and cur_start:
        all_intervals.append({"mode": cur_mode, "start": cur_start, "end": now_ts})

    grid_sec = 0
    battery_sec = 0
    outages_count = 0

    for iv in all_intervals:
        m = iv.get("mode")
        s = max(iv.get("start", 0), window_start)
        e = min(iv.get("end", 0), now_ts)
        if e > s:
            dur = e - s
            if m == "grid":
                grid_sec += dur
            elif m == "battery":
                battery_sec += dur
                if iv.get("start", 0) >= window_start:
                    outages_count += 1

    total_sec = grid_sec + battery_sec
    if total_sec == 0:
        return None

    grid_pct = round((grid_sec / total_sec) * 100, 1)
    bat_pct = round(100.0 - grid_pct, 1)
    return {
        "grid_sec": grid_sec,
        "battery_sec": battery_sec,
        "grid_pct": grid_pct,
        "bat_pct": bat_pct,
        "outages": outages_count,
    }


def build_stats_message(history, now_ts, title="📈 *Статистика електропостачання*"):
    w_stats = calc_period_stats(history, now_ts, 7)
    m_stats = calc_period_stats(history, now_ts, 30)

    if not w_stats and not m_stats:
        return f"{title}\n\nПоки що недостатньо накопичених даних. Статистика почне формуватися автоматично."

    lines = [title]
    if w_stats:
        lines.extend([
            "",
            "📅 *За останні 7 днів:*",
            f"⚡ Світло було: *{format_duration(w_stats['grid_sec'])}* ({w_stats['grid_pct']}%)",
            f"🔋 Без світла: *{format_duration(w_stats['battery_sec'])}* ({w_stats['bat_pct']}%)",
            f"🔌 Відключень: *{w_stats['outages']}*",
        ])
    if m_stats:
        lines.extend([
            "",
            "🗓 *За останні 30 днів:*",
            f"⚡ Світло було: *{format_duration(m_stats['grid_sec'])}* ({m_stats['grid_pct']}%)",
            f"🔋 Без світла: *{format_duration(m_stats['battery_sec'])}* ({m_stats['bat_pct']}%)",
            f"🔌 Відключень: *{m_stats['outages']}*",
        ])

    return "\n".join(lines)


def format_quote(category):
    if not QUOTES_THEME or QUOTES_THEME not in QUOTES_BY_THEME:
        return ""
    theme_dict = QUOTES_BY_THEME[QUOTES_THEME]
    pool = theme_dict.get(category) or theme_dict.get("status") or []
    if not pool:
        return ""
    return f"\n\n_{random.choice(pool)}_"


def send_telegram(text, target_chat_id=None, quote_category=None):
    if quote_category:
        text = text + format_quote(quote_category)

    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    recipients = [target_chat_id] if target_chat_id else TG_CHAT_IDS
    for chat_id in recipients:
        try:
            res = requests.post(
                url,
                json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
                timeout=15,
            ).json()
            if not res.get("ok"):
                print(f"Помилка Markdown для {chat_id}: {res}. Відправляю без розмітки...")
                clean_text = text.replace("*", "").replace("`", "").replace("_", "")
                res2 = requests.post(
                    url,
                    json={"chat_id": chat_id, "text": clean_text},
                    timeout=15,
                ).json()
                if not res2.get("ok"):
                    print(f"Помилка Telegram API для чату {chat_id}: {res2}")
        except Exception as e:
            print(f"Помилка відправки в чат {chat_id}: {e}")


def check_telegram_commands(last_update_id):
    """Перевіряє команди /status ('статус') та /stats ('статистика')."""
    url = f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"
    try:
        res = requests.get(url, params={"offset": last_update_id + 1, "timeout": 5}, timeout=15).json()
    except Exception as e:
        print(f"Помилка читання getUpdates: {e}")
        return last_update_id, None, None

    if not res.get("ok"):
        return last_update_id, None, None

    new_update_id = last_update_id
    status_chat_id = None
    stats_chat_id = None

    for item in res.get("result", []):
        upd_id = item.get("update_id", 0)
        if upd_id > new_update_id:
            new_update_id = upd_id

        msg = item.get("message") or item.get("channel_post") or {}
        text = (msg.get("text") or "").strip().lower()
        chat_id = str(msg.get("chat", {}).get("id", ""))

        if not TG_CHAT_IDS or chat_id in TG_CHAT_IDS:
            if text.startswith("/status") or text == "статус":
                status_chat_id = chat_id
            elif text.startswith("/stats") or text in ("статистика", "стата"):
                stats_chat_id = chat_id

    return new_update_id, status_chat_id, stats_chat_id


def get_inverter_status():
    url = "https://openapi.growatt.com/v1/device/storage/storage_last_data"
    headers = {"token": API_TOKEN}
    res = requests.post(url, headers=headers, data={"storage_sn": DEVICE_SN}, timeout=15).json()

    if res.get("error_code") != 0:
        raise RuntimeError(f"Помилка Growatt API: {res.get('error_msg')} (код {res.get('error_code')})")

    data = res.get("data", {})
    status = int(data.get("status", -1))
    status_text = data.get("SPF5000StatusText") or data.get("statusText", "")

    vac = 0.0
    for key in ("vGrid", "vacr", "vac", "vAcInput", "gridVolt"):
        val = data.get(key)
        if val is not None and float(val) > 0:
            vac = round(float(val), 1)
            break

    pac_in = int(float(data.get("pAcInPut", 0)))
    charge_w = int(float(data.get("pAcCharge", 0)))
    soc = int(float(data.get("capacity", 0)))
    vbat = round(float(data.get("vBat", 0)), 2)
    load_w = int(float(data.get("outPutPower", 0)))

    inv_err_code = int(data.get("errorCode", 0))
    inv_err_text = data.get("errorText", "")
    bms_err = int(data.get("bmsError", 0))

    if inv_err_code != 0 or bms_err != 0:
        err_key = f"{inv_err_code}_{bms_err}"
        err_desc = f"Інвертор: {inv_err_code} ({inv_err_text}), BMS: {bms_err}"
    else:
        err_key = "0"
        err_desc = ""

    status_lower = status_text.lower()
    if (
        status in BATTERY_STATUSES
        or "discharge" in status_lower
        or "battery" in status_lower
        or (vac == 0 and pac_in == 0)
        or (pac_in == 0 and status not in GRID_STATUSES)
    ):
        mode = "battery"
    elif status in GRID_STATUSES or (vac > 170 and pac_in > 0):
        mode = "grid"
    else:
        mode = f"other_{status}"

    display_vac = 0.0 if mode == "battery" and pac_in == 0 else vac
    display_grid_w = 0 if mode == "battery" else pac_in
    is_charging = mode == "grid" and (charge_w > 50 or "charging" in status_lower)

    lines = [
        f"🔋 Заряд АКБ: *{soc}%* ({vbat} V)",
    ]
    if charge_w > 0:
        lines.append(f"🔌 Заряджання АКБ: *+{charge_w} W*")
    lines.append(f"🌐 Вхідна мережа: *{display_vac} V*")
    if display_grid_w > 0:
        lines.append(f"🏙 Споживання з міста: *{display_grid_w} W*")
    lines.append(f"⚡ Навантаження будинку: *{load_w} W*")
    lines.append(f"📊 Статус: {status} ({status_text})")

    details_block = "\n".join(lines)

    return mode, soc, load_w, is_charging, details_block, err_key, err_desc


def main():
    now_ts = int(time.time())
    try:
        current_mode, soc, load_w, is_charging, details_block, err_key, err_desc = get_inverter_status()
    except Exception as e:
        send_telegram(f"🛠 *Збій моніторингу Growatt:*\n`{e}`")
        raise

    last_mode = None
    last_alert = 100
    last_err = "0"
    last_update_id = 0
    last_load_state = "normal"
    last_charge_state = "unknown"

    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            parts = f.read().strip().split(":")
            if len(parts) >= 1 and parts[0]:
                last_mode = parts[0]
            if len(parts) >= 2 and parts[1].isdigit():
                last_alert = int(parts[1])
            if len(parts) >= 3:
                last_err = parts[2]
            if len(parts) >= 4 and parts[3].isdigit():
                last_update_id = int(parts[3])
            if len(parts) >= 5 and parts[4]:
                last_load_state = parts[4]
            if len(parts) >= 6 and parts[5]:
                last_charge_state = parts[5]

    history = load_history()

    # Ініціалізація історії при першому запуску після оновлення
    if not history.get("current_mode") or not history.get("current_start"):
        history["current_mode"] = current_mode
        history["current_start"] = now_ts

    new_update_id, status_chat_id, stats_chat_id = check_telegram_commands(last_update_id)

    # 1. Сповіщення про критичні помилки інвертора / BMS
    if err_key != "0" and err_key != last_err:
        send_telegram(
            f"🔥 *АВАРІЯ / ПОМИЛКА ІНВЕРТОРА!*\n{err_desc}\n\n{details_block}",
            quote_category="warning",
        )
    elif err_key == "0" and last_err != "0":
        send_telegram(
            f"✅ *Помилку інвертора усунуто!* Робота в нормі.\n\n{details_block}",
            quote_category="grid",
        )

    # 2. Сповіщення при зміні режиму з підрахунком тривалості попереднього стану
    mode_changed = False
    if last_mode and current_mode != last_mode:
        mode_changed = True
        prev_start = history.get("current_start") or now_ts
        prev_duration = now_ts - prev_start
        duration_str = format_duration(prev_duration)

        if history.get("current_mode") in ("grid", "battery") and prev_duration > 0:
            history["intervals"].append({
                "mode": history["current_mode"],
                "start": prev_start,
                "end": now_ts,
            })

        history["current_mode"] = current_mode
        history["current_start"] = now_ts

        if current_mode == "battery":
            dur_line = f"\n⏱ Світло було: *{duration_str}*" if last_mode == "grid" else ""
            send_telegram(
                f"🚨 *Зникла мережа! Інвертор перейшов на батарею.*{dur_line}\n\n{details_block}",
                quote_category="battery",
            )
            last_alert = 100
            last_charge_state = "idle"
        elif current_mode == "grid":
            dur_line = f"\n⏱ Світла не було: *{duration_str}*" if last_mode == "battery" else ""
            send_telegram(
                f"✅ *Мережа з'явилася! Інвертор працює від мережі.*{dur_line}\n\n{details_block}",
                quote_category="grid",
            )
            last_alert = 100
            last_charge_state = "charging" if is_charging else "idle"
        else:
            send_telegram(
                f"ℹ️ *Зміна режиму інвертора*\n\n{details_block}",
                quote_category="status",
            )
    elif not last_mode:
        mode_changed = True
        state_ua = "від батареї 🔋" if current_mode == "battery" else "від мережі ⚡"
        send_telegram(
            f"✅ *Моніторинг запущено.* Зараз інвертор працює {state_ua}.\n\n{details_block}",
            quote_category="status",
        )

    # Відповідь на команду 'статус' / '/status' із часом поточного сеансу
    if status_chat_id and not mode_changed:
        state_ua = "від батареї 🔋" if current_mode == "battery" else "від мережі ⚡"
        cur_dur = format_duration(now_ts - (history.get("current_start") or now_ts))
        session_label = "Без світла вже" if current_mode == "battery" else "Зі світлом вже"
        send_telegram(
            f"📊 *Поточний стан:* інвертор працює {state_ua}.\n"
            f"⏱ {session_label}: *{cur_dur}*\n\n{details_block}",
            target_chat_id=status_chat_id,
            quote_category="status",
        )

    # Відповідь на команду 'статистика' / '/stats'
    if stats_chat_id:
        stats_msg = build_stats_message(history, now_ts)
        send_telegram(stats_msg, target_chat_id=stats_chat_id, quote_category="status")

    # Автоматичний щотижневий звіт щонеділі о 20:00 за Києвом
    kyiv_now = datetime.now(KYIV_TZ)
    week_key = kyiv_now.strftime("%Y-W%W")
    if kyiv_now.weekday() == 6 and kyiv_now.hour >= 20 and history.get("last_weekly_report") != week_key:
        weekly_msg = build_stats_message(history, now_ts, title="📊 *Щотижневий підсумок світла*")
        send_telegram(weekly_msg, quote_category="status")
        history["last_weekly_report"] = week_key

    # 3. Контроль заряджання АКБ від мережі (досягнення 90% та завершення зарядки)
    current_charge_state = last_charge_state
    if current_mode == "grid":
        if is_charging:
            if soc >= 90 and last_charge_state not in ("90_notified", "done"):
                send_telegram(
                    f"🔋 *Заряд АКБ досяг {soc}%!*\n\n{details_block}",
                    quote_category="charge",
                )
                current_charge_state = "90_notified"
            elif soc < 88:
                current_charge_state = "charging"
        else:
            if last_charge_state in ("charging", "90_notified") and soc >= 90:
                send_telegram(
                    f"✅ *Заряджання АКБ завершено ({soc}%)!* Інвертор зупинив зарядку.\n\n{details_block}",
                    quote_category="charge",
                )
                current_charge_state = "done"
            elif soc < 88:
                current_charge_state = "idle"
    else:
        current_charge_state = "idle"

    # 4. Контроль високого навантаження будинку (> HIGH_LOAD_THRESHOLD_W)
    threshold_kw = f"{HIGH_LOAD_THRESHOLD_W / 1000:g}"
    current_load_state = last_load_state
    if load_w > HIGH_LOAD_THRESHOLD_W:
        if current_mode == "battery" and last_load_state != "battery_high":
            send_telegram(
                f"🚨🆘 *КРИТИЧНЕ ПЕРЕВАНТАЖЕННЯ ВІД БАТАРЕЇ: {load_w} W!*\n"
                f"Навантаження перевищило {threshold_kw} кВт під час роботи від АКБ — терміново вимкніть потужні прилади!\n\n{details_block}",
                quote_category="warning",
            )
            current_load_state = "battery_high"
        elif current_mode != "battery" and last_load_state == "normal":
            send_telegram(
                f"⚠️⚡ *Високе навантаження будинку: {load_w} W* (понад {threshold_kw} кВт від мережі).\n\n{details_block}",
                quote_category="warning",
            )
            current_load_state = "grid_high"
    elif load_w <= HIGH_LOAD_RESET_W:
        current_load_state = "normal"

    # 5. Попередження при падінні заряду АКБ нижче 50% та 30%
    current_alert = last_alert
    if current_mode == "battery":
        if soc < 30 and last_alert > 30:
            send_telegram(
                f"🆘 *Критично низький заряд АКБ (менше 30%): {soc}%!*\n\n{details_block}",
                quote_category="warning",
            )
            current_alert = 30
        elif soc < 50 and last_alert > 50:
            send_telegram(
                f"⚠️ *Заряд АКБ впав нижче 50%: {soc}%*\n\n{details_block}",
                quote_category="warning",
            )
            current_alert = 50
    elif soc >= 55:
        current_alert = 100

    save_history(history, now_ts)
    with open(STATE_FILE, "w") as f:
        f.write(
            f"{current_mode}:{current_alert}:{err_key}:{new_update_id}:{current_load_state}:{current_charge_state}"
        )


if __name__ == "__main__":
    main()
