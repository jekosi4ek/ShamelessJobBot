import requests
import json
import os
import time
import schedule
import asyncio
from datetime import datetime
import sqlalchemy
from sqlalchemy import create_engine, Column, Integer, String, Date, DateTime
from sqlalchemy.orm import declarative_base, sessionmaker
from playwright.async_api import async_playwright
import pytz
import math
import traceback

# --- Конфіг ---
LOGIN_URL = "https://shameless.sinch.cz/"
API_URL = "https://shameless.sinch.cz/api"
EMAIL = os.getenv("EMAIL")
PASSWORD = os.getenv("PASSWORD")
DATABASE_URL = os.getenv("DATABASE_URL")
COOKIES_FILE = "cookies.json"
PAGE = 1
LIMIT = 200
HTTP_TIMEOUT = 60

# --- PostgreSQL setup ---
conn_str = DATABASE_URL  # формат: postgresql://user:pass@host:port/dbname
if not conn_str:
    raise RuntimeError("❌ DATABASE_URL is not set. Please configure environment variable.")

engine = sqlalchemy.create_engine(conn_str)
Base = declarative_base()
SessionLocal = sessionmaker(bind=engine)


class Position(Base):
    __tablename__ = "positions_v4"
    id = Column(Integer, primary_key=True, autoincrement=True)
    date = Column(Date)
    position_id = Column(Integer, unique=True, nullable=False)
    name = Column(String(255))
    company = Column(String(255))
    company_id = Column(Integer)
    working_hours = Column(String(100))
    location = Column(String(255))
    role_id = Column(Integer)
    profession = Column(String(255))
    free_capacity = Column(Integer)
    total_capacity = Column(Integer)
    wage_hour = Column(Integer)
    wage_fix = Column(Integer)
    scrapped_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(engine)

# --- Особисті підписки (окремий модуль; якщо він не завантажиться, скрейпер працює як раніше) ---
try:
    import subscribers
except Exception as e:
    subscribers = None
    print(f"⚠️ subscribers module not loaded: {e}")

# --- Telegram ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID") #public channel, my bot: CHATBOT_ID in railway
CHAT_ID_PARTY = os.getenv("CHAT_ID_PARTY")


TG_TIMEOUT = (5, 15)  # (з'єднання, читання), щоб зависла відправка не тримала скрап 60 с
TG_ATTEMPTS = 3


def send_to_telegram(message: str, chat_id: str) -> bool:
    """Надсилає повідомлення з повторами.

    True: Telegram прийняв повідомлення або остаточно відхилив його (помилка 4xx,
    повтор нічого не змінить). False: тимчасовий збій (мережа, 5xx, 429 після всіх
    спроб); тоді позицію не записують у БД, і наступний скрап надішле її знову.
    """
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": message, "parse_mode": "HTML"}
    for attempt in range(1, TG_ATTEMPTS + 1):
        try:
            r = requests.post(url, data=payload, timeout=TG_TIMEOUT)
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            # лише тип помилки: текст requests містить URL разом із токеном бота
            print(f"Telegram send failed: {type(e).__name__} (attempt {attempt}/{TG_ATTEMPTS})")
            if attempt < TG_ATTEMPTS:
                time.sleep(2 ** (attempt - 1))
            continue

        if data.get("ok"):
            print("Telegram response:", r.text)
            return True

        code = data.get("error_code")
        print(f"Telegram send failed: {code} {data.get('description')} (attempt {attempt}/{TG_ATTEMPTS})")
        if code == 429:
            if attempt < TG_ATTEMPTS:
                time.sleep(int((data.get("parameters") or {}).get("retry_after", 5)) + 1)
            continue
        if code is not None and 400 <= code < 500:
            return True  # остаточна відмова (напр. невалідний HTML): не повторювати безкінечно
        if attempt < TG_ATTEMPTS:
            time.sleep(2 ** (attempt - 1))
    return False


# --- Cookies ---
def save_cookies(cookies):
    with open(COOKIES_FILE, "w") as f:
        json.dump(cookies, f)


def load_cookies():
    if os.path.exists(COOKIES_FILE):
        with open(COOKIES_FILE, "r") as f:
            return json.load(f)
    return None


EMAIL_SELECTORS = "#UserEmail, input[type='email'], input[name*='email' i], input[autocomplete='username']"
PASSWORD_SELECTORS = "#UserPassword, input[type='password']"
SUBMIT_SELECTORS = "[data-cy='sign-in-btn'], button[type='submit'], input[type='submit']"
LOGIN_TIMEOUT_MS = 60000
LOGIN_RETRY_SECONDS = 300  # після невдалого логіну не пробуємо знову частіше, ніж раз на 5 хв
_last_login_failure = 0.0


class LoginFailed(Exception):
    pass


async def _dump_login_page(page, reason):
    """Пише в лог, що насправді показала сторінка логіну (щоб видно було причину збою)."""
    try:
        title = await page.title()
        body = (await page.inner_text("body"))[:500].replace("\n", " | ")
        inputs = await page.eval_on_selector_all(
            "input, button",
            "els => els.map(e => `${e.tagName.toLowerCase()}#${e.id}[name=${e.name}][type=${e.type}]`).slice(0, 20)")
        print(f"❌ Login failed: {reason}\n   URL: {page.url}\n   Title: {title}\n"
              f"   Inputs: {inputs}\n   Text: {body}")
    except Exception as e:
        print(f"❌ Login failed: {reason} (page dump failed: {e})")


async def login_and_get_cookies():
    if not EMAIL or not PASSWORD:
        raise LoginFailed("EMAIL or PASSWORD is not set")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            page.set_default_timeout(LOGIN_TIMEOUT_MS)
            await page.goto(LOGIN_URL, wait_until="domcontentloaded")
            try:
                email = page.locator(EMAIL_SELECTORS).first
                await email.wait_for(state="visible")
            except Exception:
                await _dump_login_page(page, "email field not found")
                raise LoginFailed("email field not found")

            await email.fill(EMAIL)
            await page.locator(PASSWORD_SELECTORS).first.fill(PASSWORD)
            submit = page.locator(SUBMIT_SELECTORS).first
            if await submit.count():
                await submit.click()
            else:
                await page.keyboard.press("Enter")
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            await page.wait_for_timeout(2000)

            cookies_list = await page.context.cookies()
        finally:
            await browser.close()

    cookies_dict = {c['name']: c['value'] for c in cookies_list}
    save_cookies(cookies_dict)
    print("🔑 Cookies refreshed!")
    return cookies_dict


def relogin():
    """Логін через браузер. Кидає LoginFailed, але не частіше ніж раз на LOGIN_RETRY_SECONDS."""
    global _last_login_failure
    wait = LOGIN_RETRY_SECONDS - (time.time() - _last_login_failure)
    if wait > 0:
        raise LoginFailed(f"previous login failed, next attempt in {int(wait)}s")
    try:
        return asyncio.run(login_and_get_cookies())
    except Exception as e:
        _last_login_failure = time.time()
        if os.path.exists(COOKIES_FILE):
            os.remove(COOKIES_FILE)  # старі cookies вже не працюють
        if isinstance(e, LoginFailed):
            raise
        raise LoginFailed(f"{type(e).__name__}: {e}") from e


def get_cookies():
    cookies = load_cookies()
    if not cookies:
        cookies = relogin()
    return cookies

def safe_json(resp):
    """Безпечний JSON-парсер, який не ламає скрейпер."""
    try:
        return resp.json()
    except Exception:
        print("❌ Non‑JSON response")
        print("STATUS:", resp.status_code)
        print("TEXT:", resp.text[:500])
        return None


def refresh_cookies_if_needed(resp, cookies, payload, headers):
    """Перевіряє чи протухли cookies, і оновлює їх."""
    # 1. Явний 401
    if resp.status_code == 401:
        print("⚠️ Cookies expired (401), refreshing...")
        cookies = relogin()
        return requests.post(API_URL, json=payload, headers=headers, cookies=cookies, timeout=HTTP_TIMEOUT), cookies

    # 2. HTML login page
    if "login" in resp.text.lower() or "<html" in resp.text.lower():
        print("⚠️ Cookies expired (HTML login page), refreshing...")
        cookies = relogin()
        return requests.post(API_URL, json=payload, headers=headers, cookies=cookies, timeout=HTTP_TIMEOUT), cookies

    return resp, cookies


# --- Scraper ---
def scrape():
    cookies = get_cookies()
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://shameless.sinch.cz",
        "Referer": "https://shameless.sinch.cz/react/position",
        "User-Agent": "Mozilla/5.0"
    }

    payload_index = {
        "key": "worker/Positions/Index",
        "meta": {"page": PAGE, "limit": LIMIT},
        "params": {"attend": True, "ignoreCapacity": True, "ignoreRating": True}
    }

    # --- ПЕРШИЙ ЗАПИТ ---
    resp = requests.post(API_URL, json=payload_index, headers=headers, cookies=cookies, timeout=HTTP_TIMEOUT)
    resp, cookies = refresh_cookies_if_needed(resp, cookies, payload_index, headers)

    data = safe_json(resp)
    if not data:
        print("❌ Cannot parse first page, aborting scrape()")
        return
    meta_count = (
            data.get("entities", {}).get("meta", {}).get("count")
            or data.get("meta", {}).get("count")
            or 0
    )
    total_pages = math.ceil(meta_count / LIMIT)

    all_ids = set()

    with SessionLocal() as db:
        for page in range(1, total_pages + 1):
            payload_index["meta"]["page"] = page
            resp = requests.post(API_URL, json=payload_index, headers=headers, cookies=cookies, timeout=HTTP_TIMEOUT)

            resp, cookies = refresh_cookies_if_needed(resp, cookies, payload_index, headers)

            data = safe_json(resp)
            if not data:
                print(f"⚠️ Skipping page {page}, invalid JSON")
                continue

            positions = data.get("entities", {}).get("Position", {})

            updates = []
            for pos_id, pos in positions.items():
                # перевірка чи змінилась capacity
                prev_capacity_row = db.execute(sqlalchemy.text(
                    "SELECT free_capacity FROM positions_v4 WHERE position_id = :position_id"
                ), {"position_id": pos_id}).fetchone()

                prev_capacity = prev_capacity_row[0] if prev_capacity_row else None
                new_free_capacity = pos.get("freeCapacity")

                if prev_capacity == new_free_capacity:
                    continue  # пропускаємо, якщо нічого не змінилось

                # детальний запит
                payload_view = {"key": f"worker/Positions/View/{pos_id}", "meta": {}, "params": {"id": pos_id}}
                detail_resp = requests.post(API_URL, json=payload_view, headers=headers, cookies=cookies, timeout=HTTP_TIMEOUT)
                detail_resp, cookies = refresh_cookies_if_needed(detail_resp, cookies, payload_view, headers)

                detail_data = safe_json(detail_resp)
                if not detail_data or not isinstance(detail_data, dict):
                    continue

                # --- Entities ---
                entities = detail_data.get("entities", {})
                if not isinstance(entities, dict):
                    continue

                entity = entities.get("Position", {}).get(str(pos_id), {})
                shift = entities.get("Shift", {}).get(str(entity.get("shift")), {})
                company = entities.get("Company", {}).get(str(shift.get("company")), {})
                profession = entities.get("Profession", {}).get(str(entity.get("profession")), {})
                location = entities.get("Location", {}).get(str(entity.get("location")), {})

                # wage
                wage = (detail_data.get("result") or {}).get("wage") or {}
                wage_hour = wage.get("hour")
                wage_fix = wage.get("fix")

                # координати
                point = entity.get("point") or location.get("point") or {}
                lat = point.get("lat")
                lng = point.get("lng")

                start = entity.get("startTime")
                end = entity.get("endTime")

                CZ_WEEKDAYS = {
                    "Monday": "pondĕlí", "Tuesday": "úterý", "Wednesday": "středa",
                    "Thursday": "čtvrtek", "Friday": "pátek", "Saturday": "sobota", "Sunday": "nedĕle"
                }

                ROLES = {0: "Pracovník", 1: "Crewboss", 2: "Záložník"}
                ROLE_ICONS = {0: "🔧", 1: "💼", 2: "🛡️"}
                LOCAL_TZ = pytz.timezone("Europe/Prague")

                start_fmt, end_fmt, sd_fmt, hours_diff = "", "", "", None
                sd_date = None
                if start:
                    start_dt = datetime.fromisoformat(start).astimezone(LOCAL_TZ)
                    sd_date = start_dt.date()  # <-- чиста дата для БД
                    start_fmt = start_dt.strftime("%H:%M")
                    sd_fmt = start_dt.strftime("%d.%m.%Y")
                    sd_weekday_en = start_dt.strftime("%A")
                    sd_weekday_cz = CZ_WEEKDAYS.get(sd_weekday_en, sd_weekday_en)
                if end:
                    end_dt = datetime.fromisoformat(end).astimezone(LOCAL_TZ)
                    end_fmt = end_dt.strftime("%H:%M")
                    hours_diff = (end_dt - start_dt).total_seconds() / 3600

                pretty = {
                    "Дата": sd_fmt,
                    "ID Позиції": pos_id,
                    "Назва": shift.get("name", ""),
                    "Компанія": company.get("name"),
                    "ID Компанії": company.get("id"),
                    "Час": f"{start_fmt} - {end_fmt} ({hours_diff} h)",
                    "Локація": location.get("address"),
                    "Локація (lat)": lat,
                    "Локація (lng)": lng,
                    "ID Role": entity.get('role'),
                    "Icon": ROLE_ICONS.get(entity.get('role')),
                    "Професія": f"{profession.get('name')} - {ROLES.get(entity.get('role'))}",
                    "freeCapacity": entity.get('freeCapacity'),
                    "totalCapacity": entity.get('totalCapacity'),
                    "Вільних місць з Усього": f"{entity.get('freeCapacity')}/{entity.get('totalCapacity')}",
                    "Оплата (година)": wage_hour,
                    "Оплата (фікс)": wage_fix,
                    "scrapped_at": datetime.utcnow()
                }

                # визначаємо статус
                has_free = new_free_capacity is not None and new_free_capacity > 0  # API може повернути null
                if prev_capacity is None and has_free:
                    status_text = "Nová změna"
                elif prev_capacity == 0 and has_free:
                    status_text = "Znovuotevřená změna"
                else:
                    status_text = None  # не відправляємо повідомлення

                # --- Повне повідомлення ---
                if status_text:
                    link = f"https://shameless.sinch.cz/react/position/{pretty['ID Позиції']}"
                    if pretty["Локація (lat)"] and pretty["Локація (lng)"]:
                        maps_link = f"https://www.google.com/maps/search/?api=1&query={pretty['Локація (lat)']},{pretty['Локація (lng)']}"
                        maps_line = f"📍 <a href='{maps_link}'>{pretty['Локація']}</a>\n"
                    else:
                        maps_line = f"📍 {pretty['Локація']}\n"
                    message = (
                        f"📢 <b>{status_text}!</b>\n"
                        f'🎯 <a href="{link}">{pretty["Назва"]}</a>\n'
                        f"📅 {pretty['Дата']} ({sd_weekday_cz})\n"
                        f"🏢 {pretty['Компанія']}\n"
                        f"⏱️ {pretty['Час']}\n"
                        f"💰 {pretty['Оплата (година)']} Kč/h + {pretty['Оплата (фікс)']} Kč\n"
                        f"{maps_line}"
                        f"{pretty['Icon']} {pretty['Професія']}\n"
                        f"👥 Volná místa: {pretty['Вільних місць з Усього']}\n"
                    )

                    # канал (приватний адмін-канал) отримує всі компанії, включно з 555.
                    # Якщо він недоступний, позицію не записуємо в БД: наступний скрап
                    # побачить ту саму зміну і спробує ще раз, а не втратить її.
                    if not send_to_telegram(message, CHAT_ID):
                        print(f"⚠️ Position {pos_id} not delivered, will retry on next scrape")
                        continue

                    if str(pretty["ID Компанії"]) == "555" and pretty.get('ID Role') != 2:
                        send_to_telegram(message, CHAT_ID_PARTY)

                    # особисті підписники: фільтр за днем/часом зміни і компанією, у фоновому потоці
                    if subscribers:
                        try:
                            subscribers.enqueue(
                                message,
                                start_dt if start else None,
                                end_dt if end else None,
                                pretty["ID Компанії"],
                                pretty.get("ID Role"),
                            )
                        except Exception as e:
                            print(f"⚠️ subscribers.enqueue failed: {e}")

                updates.append({
                    "date": sd_date,
                    "position_id": pretty["ID Позиції"],
                    "name": pretty["Назва"],
                    "company": pretty["Компанія"],
                    "company_id": pretty["ID Компанії"],
                    "working_hours": pretty["Час"],
                    "location": pretty["Локація"],
                    "role_id": pretty["ID Role"],
                    "profession": pretty["Професія"],
                    "free_capacity": pretty["freeCapacity"],
                    "total_capacity": pretty["totalCapacity"],
                    "wage_hour": pretty["Оплата (година)"],
                    "wage_fix": pretty["Оплата (фікс)"],
                    "scrapped_at": pretty["scrapped_at"],
                })

            # save to DB
            if updates:
                db.execute(sqlalchemy.text("""
                    INSERT INTO positions_v4 (
                        date,
                        position_id,
                        name,
                        company,
                        company_id,
                        working_hours,
                        location,
                        role_id,
                        profession,
                        free_capacity,
                        total_capacity,
                        wage_hour,
                        wage_fix,
                        scrapped_at
                    )
                    VALUES (
                        :date, 
                        :position_id, 
                        :name, 
                        :company, 
                        :company_id, 
                        :working_hours, 
                        :location, 
                        :role_id,
                        :profession,
                        :free_capacity,
                        :total_capacity,
                        :wage_hour,
                        :wage_fix,
                        :scrapped_at)
                    ON CONFLICT (position_id) DO UPDATE
                    SET
                        date = EXCLUDED.date,
                        name = EXCLUDED.name,
                        company = EXCLUDED.company,
                        company_id = EXCLUDED.company_id,
                        working_hours = EXCLUDED.working_hours,
                        location = EXCLUDED.location,
                        role_id = EXCLUDED.role_id,
                        profession = EXCLUDED.profession,
                        free_capacity = EXCLUDED.free_capacity,
                        total_capacity = EXCLUDED.total_capacity,
                        wage_hour = EXCLUDED.wage_hour,
                        wage_fix = EXCLUDED.wage_fix,
                        scrapped_at = EXCLUDED.scrapped_at;
                """), updates)
                db.commit()

                ids = [str(u["position_id"]) for u in updates]
                all_ids.update(ids)

    print(
        f"Scrapped at {time.strftime('%Y-%m-%d %H:%M:%S')} "
        f"Pages: {total_pages}, Positions {len(all_ids)} (IDs: "
        + ", ".join(sorted(all_ids))
        + ")"
    )


def safe_scrape():
    """Помилка одного проходу (логін, мережа, API) не зупиняє процес: наступна спроба за розкладом."""
    try:
        scrape()
    except LoginFailed as e:
        print(f"⚠️ Scrape skipped, login failed: {e}")
    except Exception:
        print("❌ Scrape failed:")
        traceback.print_exc()


# --- Запуск ---
if __name__ == "__main__":
    # фонові потоки для команд бота і розсилки підписникам
    if subscribers:
        try:
            subscribers.start(engine, BOT_TOKEN)
        except Exception as e:
            print(f"⚠️ subscribers.start failed: {e}")

    # один раз при старті
    safe_scrape()

    # далі кожні 25 секунд
    schedule.every(25).seconds.do(safe_scrape)

    while True:
        schedule.run_pending()
        time.sleep(1)