import os
import re
import time
import uuid
import threading
import urllib.parse
import traceback
import requests
from flask import Flask, request, jsonify, send_from_directory, Response

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

app = Flask(__name__, static_folder='.')

# ----------------- CONFIG -----------------
PORT = int(os.environ.get("PORT", 5000))
IS_RENDER = os.environ.get("RENDER", "") != ""
HEADLESS = os.environ.get("HEADLESS", "true" if IS_RENDER else "false").lower() == "true"

BASE_PROFILE_ROOT = (
    "/opt/render/project/src/wa_profiles"
    if os.path.isdir("/opt/render/project/src")
    else os.path.join(os.getcwd(), "wa_profiles")
)
os.makedirs(BASE_PROFILE_ROOT, exist_ok=True)

PROOF_FILE = os.path.join(os.getcwd(), "proof_last.png")
QR_FILE = os.path.join(os.getcwd(), "qr.png")
PAIR_PROOF_FILE = os.path.join(os.getcwd(), "pair_proof.png")

CHROME_CANDIDATES = [
    os.environ.get("CHROME_BIN", ""),
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/opt/render/project/.render/chrome/opt/google/chrome/google-chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

USER_AGENTS = [
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

# ----------------- GLOBAL STATE -----------------
report_logs = []
live_steps = []
is_running = False
current_config = {}
lock = threading.Lock()
browser_lock = threading.RLock()

_browser = None
_active_profile_id = "default"
last_error = ""
logged_in_cache = False
last_proof_time = 0
active_step = "Idle"

api_pool = []
api_index = 0
ua_index = 0

stats_counter = {
    "total_attempts": 0,
    "success_count": 0,
    "failed_count": 0,
    "api_rotations": 0,
}


def get_profile_dir(profile_id="default"):
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", (profile_id or "default").strip()) or "default"
    path = os.path.join(BASE_PROFILE_ROOT, safe_id)
    os.makedirs(path, exist_ok=True)
    return path


def push_step(step_text, target=""):
    global active_step
    ts = time.strftime("%H:%M:%S")
    label = f"{step_text} ({target})" if target else step_text
    with lock:
        active_step = label
        live_steps.insert(0, {"time": ts, "step": label})
        if len(live_steps) > 60:
            live_steps.pop()


def find_chrome_binary():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


def _clear_stale_profile_locks(pdir):
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(pdir, lock_name)
        if os.path.exists(p) or os.path.islink(p):
            try:
                os.remove(p)
            except Exception:
                pass


def _quit_browser_locked():
    global _browser
    if _browser is not None:
        try:
            _browser.quit()
        except Exception:
            pass
        _browser = None


def _next_ua_locked():
    global ua_index
    ua = USER_AGENTS[ua_index % len(USER_AGENTS)]
    ua_index += 1
    return ua


def set_api_endpoints(raw_list):
    global api_pool, api_index
    if isinstance(raw_list, str):
        items = [x.strip() for x in re.split(r"[,\n]+", raw_list) if x.strip()]
    elif isinstance(raw_list, list):
        items = [str(x).strip() for x in raw_list if str(x).strip()]
    else:
        items = []

    with lock:
        api_pool = items
        api_index = 0
        if items:
            stats_counter["api_rotations"] += 1
    push_step(f"API pool updated ({len(items)} endpoints)")


def rotate_api_endpoint():
    global api_index
    with lock:
        if not api_pool:
            return "internal://whatsapp-web"
        ep = api_pool[api_index % len(api_pool)]
        api_index = (api_index + 1) % len(api_pool)
        stats_counter["api_rotations"] += 1
        return ep


def _notify_external_api(endpoint, payload):
    if not endpoint or endpoint.startswith("internal://"):
        return
    try:
        requests.post(endpoint, json=payload, timeout=5)
    except Exception:
        pass


def _init_browser_locked(profile_id="default"):
    global _browser, _active_profile_id
    pdir = get_profile_dir(profile_id)
    _active_profile_id = profile_id
    push_step(f"Chrome launch ho raha hai [Profile: {profile_id}]...")
    _clear_stale_profile_locks(pdir)

    opts = Options()
    binary = find_chrome_binary()
    if binary:
        opts.binary_location = binary

    ua = _next_ua_locked()
    opts.add_argument(f"--user-data-dir={pdir}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1366,900")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--disable-notifications")
    opts.add_argument("--disable-popup-blocking")
    opts.add_argument("--lang=en-US")
    opts.add_argument(f"--user-agent={ua}")
    if HEADLESS:
        opts.add_argument("--headless=new")

    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    _browser = webdriver.Chrome(options=opts)
    _browser.set_page_load_timeout(60)
    push_step("web.whatsapp.com open ho raha hai...", profile_id)
    _browser.get("https://web.whatsapp.com")


def get_browser(profile_id="default", force_new=False):
    global _browser, _active_profile_id
    with browser_lock:
        if profile_id and profile_id != _active_profile_id and _browser is not None:
            _quit_browser_locked()

        if force_new:
            _quit_browser_locked()

        if _browser is not None:
            try:
                _ = _browser.current_url
                return _browser
            except Exception:
                _quit_browser_locked()

        _init_browser_locked(profile_id or "default")
        return _browser


def check_login_state_now(driver):
    try:
        logged_xpaths = [
            '//*[@id="pane-side"]',
            '//*[@id="side"]',
            '//*[@id="main"]',
            '//footer//div[@contenteditable="true"]',
            '//div[@contenteditable="true"][@data-tab]',
            '//div[@role="grid"]',
            '//span[@data-icon="chat"]',
            '//span[@data-icon="new-chat-outline"]',
        ]
        for xp in logged_xpaths:
            if driver.find_elements(By.XPATH, xp):
                return True

        if driver.find_elements(By.CSS_SELECTOR, "canvas"):
            return False

        body_txt = ""
        try:
            body_txt = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
        except Exception:
            pass

        if (
            "scan the qr code" in body_txt
            or "log in with phone number" in body_txt
            or "use whatsapp on your computer" in body_txt
        ):
            return False

        return None
    except Exception:
        return None


def wait_for_login_state(driver, timeout=20):
    push_step("WhatsApp login status check ho raha hai...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = check_login_state_now(driver)
        if st is True:
            return True
        time.sleep(0.5)
    return check_login_state_now(driver) is True


def ensure_logged_in(driver, timeout=20):
    global logged_in_cache
    logged = wait_for_login_state(driver, timeout=timeout)
    with lock:
        logged_in_cache = logged
    if not logged:
        push_step("Account link nahi hai — pair code ya QR se link karo")
        save_qr_screenshot(driver)
        save_proof_screenshot(driver)
    else:
        push_step("WhatsApp session linked & active hai")
    return logged


def save_qr_screenshot(driver):
    try:
        canvases = driver.find_elements(By.CSS_SELECTOR, "canvas")
        if canvases:
            canvases[0].screenshot(QR_FILE)
            return
        driver.save_screenshot(QR_FILE)
    except Exception:
        pass


def save_proof_screenshot(driver):
    global last_proof_time
    try:
        driver.save_screenshot(PROOF_FILE)
        last_proof_time = time.time()
    except Exception:
        pass


def normalize_phone(raw):
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    if len(digits) < 11 or len(digits) > 15:
        return None, None
    return "+" + digits, digits


def parse_target_phones(raw_input):
    if isinstance(raw_input, list):
        parts = [str(x).strip() for x in raw_input if str(x).strip()]
    else:
        parts = [x.strip() for x in re.split(r"[,\n;]+", str(raw_input or "")) if x.strip()]

    cleaned = []
    seen = set()
    for p in parts:
        disp, _ = normalize_phone(p)
        key = disp or p
        if key and key not in seen:
            seen.add(key)
            cleaned.append(key)
    return cleaned


def _invalid_xpath():
    return (
        '//*[contains(translate(text(), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "phone number shared via url is invalid") '
        'or contains(translate(text(), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "isn\'t on whatsapp") '
        'or contains(translate(text(), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "not on whatsapp")]'
    )


def _find_compose_box(driver):
    selectors = [
        '//footer//div[@contenteditable="true" and @role="textbox"]',
        '//footer//div[@contenteditable="true"]',
        '//div[@id="main"]//div[@contenteditable="true" and @role="textbox"]',
        '//div[@id="main"]//div[@contenteditable="true"]',
    ]
    for xp in selectors:
        els = driver.find_elements(By.XPATH, xp)
        if els:
            return els[-1]
    return None


def _click_send_button(driver, msgbox):
    send_selectors = [
        '//footer//button[@aria-label="Send"]',
        '//footer//span[@data-icon="send"]/ancestor::button[1]',
        '//footer//span[@data-icon="send"]',
        '//button[@data-testid="compose-btn-send"]',
    ]
    for xp in send_selectors:
        btns = driver.find_elements(By.XPATH, xp)
        if btns:
            try:
                btns[-1].click()
                return True
            except Exception:
                try:
                    driver.execute_script("arguments[0].click();", btns[-1])
                    return True
                except Exception:
                    pass
    try:
        msgbox.send_keys(Keys.ENTER)
        return True
    except Exception:
        return False


def is_success_status(s):
    return s in ("Sent ✓", "Delivered ✓✓", "Pending 🕒")


def _record_log(phone_disp, status, detail, token, dur, api_used=""):
    ok = is_success_status(status)
    with lock:
        stats_counter["total_attempts"] += 1
        if ok:
            stats_counter["success_count"] += 1
        else:
            stats_counter["failed_count"] += 1

        report_logs.insert(0, {
            "phone": phone_disp,
            "status": status,
            "detail": detail,
            "token": token,
            "api_used": api_used or "internal",
            "duration_seconds": dur,
            "timestamp": time.strftime("%H:%M:%S"),
        })
        if len(report_logs) > 400:
            report_logs.pop()


# ----------------- PAIR CODE -----------------
def extract_pair_code_from_page(driver):
    candidates = driver.find_elements(
        By.XPATH,
        '//*[@data-link-code] | //div[contains(@aria-label, "code")]//span | //span[string-length(normalize-space(text()))=1]'
    )
    joined_chars = ""
    for el in candidates:
        txt = (el.get_attribute("data-link-code") or el.text or "").strip()
        if re.fullmatch(r"[A-Z0-9]{8}|[A-Z0-9]{4}-[A-Z0-9]{4}", txt):
            return txt
        if re.fullmatch(r"[A-Z0-9]", txt):
            joined_chars += txt

    if len(joined_chars) >= 8:
        code8 = joined_chars[:8]
        return f"{code8[:4]}-{code8[4:8]}"

    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text or ""
        m = re.search(r"\b([A-Z0-9]{4}[-\s]?[A-Z0-9]{4})\b", body_text)
        if m:
            raw_code = m.group(1).replace(" ", "")
            if len(raw_code) == 8 and "-" not in raw_code:
                return f"{raw_code[:4]}-{raw_code[4:]}"
            return raw_code
    except Exception:
        pass
    return None


def request_pair_code(phone_raw, profile_id="default"):
    global logged_in_cache
    disp_phone, digits = normalize_phone(phone_raw)
    if not digits:
        return {"error": "Sahi number daalo (10-digit ya +91 ke saath)"}

    prof = (profile_id or "default").strip() or "default"

    with browser_lock:
        push_step(f"Pair code generate ho raha hai [{prof}]", disp_phone)
        driver = get_browser(profile_id=prof, force_new=False)

        deadline = time.time() + 25
        while time.time() < deadline:
            if check_login_state_now(driver) is True:
                with lock:
                    logged_in_cache = True
                driver.save_screenshot(PAIR_PROOF_FILE)
                push_step(f"Account [{prof}] pehle se link hai", disp_phone)
                return {"logged_in": True, "profile_id": prof, "proof_url": "/pair_proof.png"}
            if driver.find_elements(By.CSS_SELECTOR, "canvas") or driver.find_elements(By.TAG_NAME, "input"):
                break
            time.sleep(0.5)

        link_triggers = driver.find_elements(
            By.XPATH,
            '//*[contains(translate(text(), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "link with phone number")]'
        )
        for trig in link_triggers:
            try:
                trig.click()
                time.sleep(1.5)
                break
            except Exception:
                pass

        inputs = driver.find_elements(By.CSS_SELECTOR, 'input[type="tel"], input[type="text"], input')
        target_input = None
        for inp in inputs:
            try:
                if inp.is_displayed():
                    target_input = inp
                    break
            except Exception:
                pass

        if target_input:
            try:
                target_input.click()
                target_input.send_keys(Keys.CONTROL + "a")
                target_input.send_keys(Keys.BACKSPACE)
                target_input.send_keys(digits[2:] if digits.startswith("91") else digits)
                time.sleep(0.8)
            except Exception:
                pass

        next_btns = driver.find_elements(
            By.XPATH,
            '//button[contains(translate(text(), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "next")] | //div[@role="button"][contains(., "Next")]'
        )
        for btn in next_btns:
            try:
                if btn.is_displayed():
                    btn.click()
                    break
            except Exception:
                pass

        code_deadline = time.time() + 15
        found_code = None
        while time.time() < code_deadline:
            found_code = extract_pair_code_from_page(driver)
            if found_code:
                break
            time.sleep(0.5)

        driver.save_screenshot(PAIR_PROOF_FILE)

        if found_code:
            push_step(f"Pair code ready [{prof}]: {found_code}", disp_phone)
            return {
                "logged_in": False,
                "profile_id": prof,
                "code": found_code,
                "phone": disp_phone,
                "proof_url": "/pair_proof.png"
            }

        push_step("Pair code text nahi mila — pair_proof.png dekho", disp_phone)
        return {
            "logged_in": False,
            "profile_id": prof,
            "error": "Pair code screen par nahi dikha. Neeche preview dekho ya /qr scan karo.",
            "proof_url": "/pair_proof.png"
        }


# ----------------- REAL SEND -----------------
def send_one_real(phone, message, profile_id="default", rotate_api_each=True):
    global last_error

    start = time.time()
    status = "Failed"
    detail = ""
    token = uuid.uuid4().hex[:6].upper()
    api_used = rotate_api_endpoint() if rotate_api_each else (api_pool[0] if api_pool else "internal://whatsapp-web")

    disp_phone, wa_digits = normalize_phone(phone)
    if not wa_digits:
        dur = round(time.time() - start, 2)
        push_step("Invalid target number", str(phone))
        _record_log(str(phone).strip() or "Unknown", "Invalid Number", "Phone format galat hai", token, dur, api_used)
        return dur, "Invalid Number", "Phone format galat hai"

    full_msg = f"{message} [ID:{token}]"
    prof = (profile_id or "default").strip() or "default"
    push_step(f"Report bheja ja raha hai [{prof}]", f"{disp_phone} | ID:{token}")

    with browser_lock:
        try:
            driver = get_browser(profile_id=prof, force_new=False)

            if not ensure_logged_in(driver, timeout=20):
                raise RuntimeError(f"Profile '{prof}' link nahi hai. Pair code ya QR se link karo.")

            push_step("Target WhatsApp chat open ho raha hai", disp_phone)
            url = (
                "https://web.whatsapp.com/send"
                f"?phone={wa_digits}"
                f"&text={urllib.parse.quote(full_msg)}"
            )
            driver.get(url)

            push_step("Chat box ka wait ho raha hai", disp_phone)
            msgbox = None
            invalid_found = False
            deadline = time.time() + 25

            while time.time() < deadline:
                try:
                    if driver.find_elements(By.XPATH, _invalid_xpath()):
                        invalid_found = True
                        break
                except Exception:
                    pass

                try:
                    box = _find_compose_box(driver)
                    if box is not None and box.is_displayed():
                        msgbox = box
                        break
                except Exception:
                    pass

                time.sleep(0.5)

            if invalid_found:
                save_proof_screenshot(driver)
                raise RuntimeError("Number invalid ya WhatsApp par nahi hai")

            if msgbox is None:
                save_proof_screenshot(driver)
                raise RuntimeError("Message box load nahi hua")

            push_step("Message send ho raha hai", f"{disp_phone} | ID:{token}")
            try:
                driver.execute_script("arguments[0].focus();", msgbox)
                msgbox.click()
            except Exception:
                pass
            time.sleep(0.25)

            current_text = (msgbox.get_attribute("textContent") or msgbox.text or "").strip()
            if token not in current_text:
                msgbox.send_keys(Keys.CONTROL + "a")
                msgbox.send_keys(Keys.BACKSPACE)
                msgbox.send_keys(full_msg)
                time.sleep(0.6)

            if not _click_send_button(driver, msgbox):
                raise RuntimeError("Send button click nahi hua")

            push_step("Report delivery verify ho rahi hai", f"ID:{token}")
            bubble_xpath = f'//div[contains(@class,"message-out")][.//*[contains(text(), "{token}")]]'
            WebDriverWait(driver, 18).until(
                EC.presence_of_element_located((By.XPATH, bubble_xpath))
            )

            time.sleep(1.2)

            tick_status = "Sent ✓"
            try:
                bubbles = driver.find_elements(By.XPATH, bubble_xpath)
                if bubbles:
                    html = bubbles[-1].get_attribute("outerHTML") or ""
                    if "msg-dblcheck" in html:
                        tick_status = "Delivered ✓✓"
                    elif "msg-check" in html:
                        tick_status = "Sent ✓"
                    elif "msg-time" in html:
                        tick_status = "Pending 🕒"
            except Exception:
                pass

            status = tick_status
            detail = f"Report laga on {disp_phone} via {api_used}"
            save_proof_screenshot(driver)
            push_step(f"Report laga: {status}", disp_phone)
            _notify_external_api(api_used, {
                "phone": disp_phone,
                "status": status,
                "token": token,
                "profile_id": prof,
                "timestamp": time.strftime("%H:%M:%S"),
            })

        except Exception as e:
            detail = str(e)[:200]
            with lock:
                last_error = f"{detail}\n{traceback.format_exc()[-400:]}"
            print(">>> SEND ERROR:", last_error)

            low = detail.lower()
            if "invalid session" in low or "chrome not reachable" in low or "disconnected" in low:
                _quit_browser_locked()

            if "invalid" in low or "nahi hai" in low:
                status = "Invalid Number"
            elif "link nahi hai" in low:
                status = "Not Logged In"
            else:
                status = "Failed"

            push_step(f"Report status: {status}", disp_phone)

    dur = round(time.time() - start, 2)
    _record_log(disp_phone, status, detail, token, dur, api_used)
    return dur, status, detail


def continuous_worker(phones, message, interval, profile_id="default"):
    global is_running
    consecutive_not_logged_in = 0
    idx = 0

    while True:
        with lock:
            if not is_running:
                break

        target_phone = phones[idx % len(phones)]
        idx += 1

        send_one_real(target_phone, f"{message} | {time.strftime('%H:%M:%S')}", profile_id=profile_id, rotate_api_each=True)

        with lock:
            last_st = report_logs[0]["status"] if report_logs else ""
        if last_st == "Not Logged In":
            consecutive_not_logged_in += 1
            if consecutive_not_logged_in >= 2:
                with lock:
                    is_running = False
                push_step("Auto-stop: pehle apna number pair/link karo")
                break
        else:
            consecutive_not_logged_in = 0

        waited = 0.0
        step_sleep = 0.5
        while waited < interval:
            with lock:
                if not is_running:
                    break
            time.sleep(step_sleep)
            waited += step_sleep

        with lock:
            if not is_running:
                break


# ----------------- MAIN UI -----------------
MAIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Multi-Number Pair + Rotating API Report Dashboard</title>
<style>
  body { font-family: Arial, sans-serif; max-width: 1020px; margin: 18px auto;
         padding: 10px; background: #111b21; color: #e9edef; }
  .card { background: #202c33; padding: 20px; border-radius: 12px;
          margin-bottom: 15px; box-shadow: 0 4px 14px rgba(0,0,0,.35); }
  h1, h3 { margin-top: 0; color: #25D366; }
  label { display: block; margin-top: 10px; font-weight: bold; font-size: 13px; color: #d1d7db; }
  input, textarea { width: 100%; padding: 10px; box-sizing: border-box; margin-top: 5px;
                    border: 1px solid #374151; border-radius: 7px; font-size: 14px;
                    background: #111b21; color: #fff; font-family: Arial, sans-serif; }
  textarea { min-height: 76px; resize: vertical; }
  button { border: none; padding: 10px 15px; border-radius: 7px;
           cursor: pointer; font-weight: bold; margin: 10px 6px 0 0; font-size: 13px; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .green { background: #25D366; color: #111b21; }
  .red { background: #ef4444; color: #fff; }
  .blue { background: #3b82f6; color: #fff; }
  .purple { background: #8b5cf6; color: #fff; }
  .gray { background: #374151; color: #fff; }
  .pair-box { margin-top: 12px; padding: 14px; background: #111b21;
              border: 2px dashed #25D366; border-radius: 10px; text-align: center; }
  .pair-code { font-size: 26px; font-weight: bold; letter-spacing: 5px;
               color: #25D366; margin: 6px 0; }
  .stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-top: 12px; }
  .stat-box { background: #111b21; padding: 12px; border-radius: 8px; text-align: center;
              border: 1px solid #2a3942; }
  .stat-num { font-size: 21px; font-weight: bold; color: #25D366; }
  .stat-lbl { font-size: 12px; color: #aebac1; margin-top: 3px; }
  .badge { padding: 3px 8px; border-radius: 5px; font-size: 11px; font-weight: bold; display: inline-block; }
  .ok { background: #25D366; color: #111b21; }
  .fail { background: #ef4444; color: #fff; }
  .pend { background: #f59e0b; color: #111b21; }
  .run { background: #25D366; color: #111b21; }
  .stop { background: #4b5563; color: #fff; }
  .live-bar { background: #111b21; border-left: 4px solid #25D366;
              padding: 10px 12px; border-radius: 8px; margin-top: 12px; font-size: 13px; }
  .step-feed { max-height: 140px; overflow-y: auto; margin-top: 8px; font-size: 12px; color: #d1d7db; }
  .step-item { padding: 3px 0; border-bottom: 1px dashed #2a3942; }
  table { width: 100%; border-collapse: collapse; }
  th, td { padding: 8px; border-bottom: 1px solid #2a3942; text-align: left; font-size: 12.5px; }
  th { background: #075E54; color: #fff; }
  .proof img, .pair-box img { max-width: 100%; border-radius: 8px; margin-top: 10px;
                                border: 1px solid #374151; display: none; }
</style>
</head>
<body>
  <h1>⚡ Multi-Number Pair + Rotating API Report Dashboard</h1>

  <!-- STEP 1: PAIR / SENDER PROFILE -->
  <div class="card">
    <h3>1️⃣ Apna Number Pair Code (Link Device / Profile)</h3>
    <label>Profile ID (jaise default, acc1, acc2 — alag number pair karne ke liye)</label>
    <input id="profileId" placeholder="acc1" value="default">

    <label>Apna WhatsApp Number (Sender)</label>
    <input id="myPhone" placeholder="+919876543210" value="+91">

    <button class="green" onclick="generatePairCode()">🔢 Pair Code Nikalo</button>
    <button class="gray" onclick="window.open('/qr','_blank')">📷 QR Page</button>
    <button class="gray" onclick="resetBrowser()">♻️ Reset Browser</button>

    <div class="pair-box">
      <div style="font-size:12px;color:#aebac1;">PAIR CODE</div>
      <div id="pairCodeDisplay" class="pair-code">--------</div>
      <div id="pairMsg" style="font-size:13px;color:#d1d7db;">
        Apna number daal kar code nikalo → Phone WhatsApp: Linked Devices → Link a Device → Link with phone number instead
      </div>
      <img id="pairProofImg" src="" alt="Pair preview" />
    </div>
  </div>

  <!-- STEP 2: ROTATING API CONFIG -->
  <div class="card">
    <h3>2️⃣ Rotating API / Relay Endpoints (Change Hota Rahega)</h3>
    <label>API / Relay URLs (comma ya new line se multiple daalo — har report ke saath rotate hoga)</label>
    <textarea id="apiEndpoints" placeholder="https://api1.example.com/hook, https://api2.example.com/hook"></textarea>
    <button class="purple" onclick="saveAndRotateApi()">🔄 API Pool Save & Rotate</button>
    <span id="currentApiLabel" style="margin-left:10px;font-size:12.5px;color:#38bdf8;">Active API: internal://whatsapp-web</span>
  </div>

  <!-- STEP 3: MULTIPLE TARGET NUMBERS & START -->
  <div class="card">
    <h3>3️⃣ Multiple Target Numbers (Jinko Report Karni Hai) & Start</h3>
    <label>Target WhatsApp Numbers (comma ya new line se multiple numbers daalo)</label>
    <textarea id="targetPhones" placeholder="+919336946133, +919876543210"></textarea>

    <label>Report Message</label>
    <input id="reportMsg" value="Report">

    <label>Interval (seconds — jaise 5 ya 10)</label>
    <input id="intervalSec" type="number" value="5" min="1" step="1">

    <div>
      <button class="green" onclick="startReport()">▶️ Start Multi-Report</button>
      <button class="red" onclick="stopReport()">⏹️ Stop</button>
      <button class="blue" onclick="sendBatchOnce()">📤 Sabhi Numbers Par Ek Baar Bhejo</button>
    </div>

    <p style="margin-top:12px;">
      Report Loop: <span id="runBadge" class="badge stop">Stopped</span>
      &nbsp;|&nbsp;
      Account Link: <span id="loginBadge" class="badge fail">Not Linked</span>
    </p>

    <div class="stats-grid">
      <div class="stat-box">
        <div id="statTotal" class="stat-num">0</div>
        <div class="stat-lbl">Total Report Lage</div>
      </div>
      <div class="stat-box">
        <div id="statSuccess" class="stat-num">0</div>
        <div class="stat-lbl">Sent / Delivered</div>
      </div>
      <div class="stat-box">
        <div id="statFailed" class="stat-num" style="color:#ef4444;">0</div>
        <div class="stat-lbl">Failed / Invalid</div>
      </div>
      <div class="stat-box">
        <div id="statRotations" class="stat-num" style="color:#a78bfa;">0</div>
        <div class="stat-lbl">API Changes</div>
      </div>
    </div>

    <div class="live-bar">
      <div><b>⚡ Live Status:</b> <span id="activeStep">Idle</span></div>
      <div id="stepFeed" class="step-feed">
        <div class="step-item" style="color:#8696a0;">Waiting...</div>
      </div>
    </div>
  </div>

  <!-- STEP 4: LIVE REPORTS TABLE -->
  <div class="card">
    <h3>📊 Live Reports Log</h3>
    <table>
      <thead>
        <tr><th>Target Number</th><th>Time</th><th>Status</th><th>API Used</th><th>Detail / ID</th><th>Clock</th></tr>
      </thead>
      <tbody id="reportBody">
        <tr><td colspan="6" style="text-align:center;color:#8696a0;">Abhi koi report nahi laga...</td></tr>
      </tbody>
    </table>
  </div>

  <!-- STEP 5: PROOF SCREENSHOT -->
  <div class="card proof">
    <h3>📸 Last Proof Screenshot</h3>
    <img id="proofImg" src="" alt="Proof" />
  </div>

<script>
let lastProof = 0;

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function badgeClass(s) {
  s = String(s || '');
  if (s.startsWith('Sent') || s.startsWith('Delivered')) return 'badge ok';
  if (s.startsWith('Pending')) return 'badge pend';
  return 'badge fail';
}

async function generatePairCode() {
  const phone = document.getElementById('myPhone').value.trim();
  const profile_id = document.getElementById('profileId').value.trim() || 'default';
  if (!phone) return alert('Apna number daalo');
  document.getElementById('pairCodeDisplay').innerText = 'WAIT...';
  document.getElementById('pairMsg').innerText = 'Pair code generate ho raha hai...';

  const res = await fetch('/pair_code', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({phone, profile_id})
  });
  const d = await res.json();

  if (d.logged_in) {
    document.getElementById('pairCodeDisplay').innerText = 'LINKED ✅';
    document.getElementById('pairMsg').innerText = `Profile [${profile_id}] pehle se linked hai!`;
  } else if (d.code) {
    document.getElementById('pairCodeDisplay').innerText = d.code;
    document.getElementById('pairMsg').innerText = 'Code aagaya: ' + d.code + ' (Phone Linked Devices mein daalo)';
  } else {
    document.getElementById('pairCodeDisplay').innerText = 'CHECK';
    document.getElementById('pairMsg').innerText = d.error || 'Preview dekho';
  }

  if (d.proof_url) {
    const img = document.getElementById('pairProofImg');
    img.src = d.proof_url + '?t=' + Date.now();
    img.style.display = 'block';
  }
}

async function saveAndRotateApi() {
  const raw = document.getElementById('apiEndpoints').value;
  const res = await fetch('/set_apis', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({apis: raw})
  });
  const d = await res.json();
  document.getElementById('currentApiLabel').innerText =
    'Active APIs: ' + ((d.apis && d.apis.length) ? d.apis.join(' | ') : 'internal://whatsapp-web');
  refreshAll();
}

async function startReport() {
  const phones = document.getElementById('targetPhones').value.trim();
  const message = document.getElementById('reportMsg').value.trim() || 'Report';
  const interval = document.getElementById('intervalSec').value || 5;
  const profile_id = document.getElementById('profileId').value.trim() || 'default';
  if (!phones) return alert('Kam se kam ek target number daalo');

  const res = await fetch('/start', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({phones, message, interval, profile_id})
  });
  const d = await res.json();
  if (d.error) alert(d.error);
  refreshAll();
}

async function stopReport() {
  await fetch('/stop', {method: 'POST'});
  refreshAll();
}

async function sendBatchOnce() {
  const phones = document.getElementById('targetPhones').value.trim();
  const message = document.getElementById('reportMsg').value.trim() || 'Report';
  const profile_id = document.getElementById('profileId').value.trim() || 'default';
  if (!phones) return alert('Kam se kam ek target number daalo');

  const res = await fetch('/send_batch', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({phones, message, profile_id})
  });
  const d = await res.json();
  if (d.error) alert(d.error);
  refreshAll();
}

async function resetBrowser() {
  const profile_id = document.getElementById('profileId').value.trim() || 'default';
  await fetch('/reset_browser', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({profile_id})
  });
  lastProof = 0;
  refreshAll();
}

async function refreshAll() {
  try {
    const stRes = await fetch('/status');
    const s = await stRes.json();

    const rb = document.getElementById('runBadge');
    if (s.running) {
      const cnt = (s.config && s.config.phones) ? s.config.phones.length : 1;
      rb.textContent = `Running (${cnt} nos, ${s.config.interval}s)`;
      rb.className = 'badge run';
    } else {
      rb.textContent = 'Stopped';
      rb.className = 'badge stop';
    }

    const lb = document.getElementById('loginBadge');
    lb.textContent = s.logged_in ? 'Linked ✓' : 'Not Linked';
    lb.className = 'badge ' + (s.logged_in ? 'ok' : 'fail');

    if (s.stats) {
      document.getElementById('statTotal').textContent = s.stats.total_attempts;
      document.getElementById('statSuccess').textContent = s.stats.success_count;
      document.getElementById('statFailed').textContent = s.stats.failed_count;
      document.getElementById('statRotations').textContent = s.stats.api_rotations || 0;
    }

    document.getElementById('activeStep').textContent = s.active_step || 'Idle';
    if (Array.isArray(s.steps) && s.steps.length) {
      document.getElementById('stepFeed').innerHTML = s.steps.map(x =>
        `<div class="step-item"><b>[${esc(x.time)}]</b> ${esc(x.step)}</div>`
      ).join('');
    }

    if (s.proof_time && s.proof_time !== lastProof) {
      lastProof = s.proof_time;
      const pImg = document.getElementById('proofImg');
      pImg.src = '/proof.png?t=' + s.proof_time;
      pImg.style.display = 'block';
    }

    const repRes = await fetch('/live_reports');
    const reports = await repRes.json();
    const tbody = document.getElementById('reportBody');
    if (!Array.isArray(reports) || reports.length === 0) {
      tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:#8696a0;">Abhi koi report nahi laga...</td></tr>';
    } else {
      tbody.innerHTML = reports.map(r => `
        <tr>
          <td><b>${esc(r.phone)}</b></td>
          <td>${esc(r.duration_seconds)}s</td>
          <td><span class="${badgeClass(r.status)}">${esc(r.status)}</span></td>
          <td><code style="color:#38bdf8;">${esc(r.api_used || 'internal')}</code></td>
          <td>${esc(r.detail)} <small style="color:#9ca3af;">[${esc(r.token)}]</small></td>
          <td>${esc(r.timestamp)}</td>
        </tr>
      `).join('');
    }
  } catch (e) {}
}

setInterval(refreshAll, 1500);
refreshAll();
</script>
</body>
</html>
"""

# ----------------- ROUTES -----------------
@app.route('/')
def index():
    return Response(MAIN_HTML, mimetype="text/html")


@app.route('/set_apis', methods=['POST'])
def set_apis_route():
    data = request.get_json(silent=True) or {}
    set_api_endpoints(data.get("apis", []))
    return jsonify({"success": True, "apis": list(api_pool)})


@app.route('/pair_code', methods=['POST'])
def pair_code_api():
    data = request.get_json(silent=True) or {}
    return jsonify(request_pair_code(data.get("phone", ""), data.get("profile_id", "default")))


@app.route('/pair_proof.png')
def pair_proof_png():
    if not os.path.exists(PAIR_PROOF_FILE):
        return Response("Pair preview nahi hai", status=404)
    resp = send_from_directory(os.path.dirname(PAIR_PROOF_FILE), os.path.basename(PAIR_PROOF_FILE))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/qr')
def qr_page():
    prof = request.args.get("profile_id", "default")
    try:
        with browser_lock:
            driver = get_browser(profile_id=prof)
            logged = ensure_logged_in(driver, timeout=18)
        if logged:
            return Response(
                "<h2 style='font-family:Arial;color:green;text-align:center;margin-top:40px;'>"
                "✅ WhatsApp Linked!</h2><p style='text-align:center'><a href='/'>Dashboard</a></p>",
                mimetype="text/html"
            )
        return Response(
            "<html><body style='font-family:Arial;text-align:center;background:#111b21;color:#fff'>"
            "<h2>📱 QR Scan Karo</h2>"
            "<img src='/qr.png?t=" + str(int(time.time())) + "' style='width:280px;border:4px solid #25D366;border-radius:10px'/>"
            "<br><br><button onclick='location.reload()'>🔄 Refresh QR</button></body></html>",
            mimetype="text/html"
        )
    except Exception:
        return Response(f"<pre>{traceback.format_exc()}</pre>", mimetype="text/html")


@app.route('/qr.png')
def qr_png():
    if not os.path.exists(QR_FILE):
        return Response("QR nahi hai", status=404)
    resp = send_from_directory(os.path.dirname(QR_FILE), os.path.basename(QR_FILE))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/proof.png')
def proof_png():
    if not os.path.exists(PROOF_FILE):
        return Response("Proof nahi hai", status=404)
    resp = send_from_directory(os.path.dirname(PROOF_FILE), os.path.basename(PROOF_FILE))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/send_once', methods=['POST'])
def send_once():
    data = request.get_json(silent=True) or {}
    phone = str(data.get('phone', '')).strip()
    message = str(data.get('message', 'Report')).strip()
    prof = str(data.get('profile_id', 'default')).strip() or "default"
    if not phone:
        return jsonify({"error": "Target number daalo"}), 400
    dur, status, detail = send_one_real(phone, message, profile_id=prof, rotate_api_each=True)
    return jsonify({
        "success": is_success_status(status),
        "real_status": status,
        "duration": dur,
        "detail": detail,
        "last_error": last_error,
        "proof_url": f"/proof.png?t={int(time.time())}"
    })


@app.route('/send_batch', methods=['POST'])
def send_batch():
    data = request.get_json(silent=True) or {}
    phones = parse_target_phones(data.get('phones', data.get('phone', '')))
    message = str(data.get('message', 'Report')).strip()
    prof = str(data.get('profile_id', 'default')).strip() or "default"
    if not phones:
        return jsonify({"error": "Kam se kam ek target number daalo"}), 400

    results = []
    for p in phones:
        dur, status, detail = send_one_real(p, f"{message} | {time.strftime('%H:%M:%S')}", profile_id=prof, rotate_api_each=True)
        results.append({"phone": p, "status": status, "duration": dur, "detail": detail})

    return jsonify({"success": True, "results": results})


@app.route('/start', methods=['POST'])
def start():
    global is_running, current_config
    data = request.get_json(silent=True) or {}
    phones = parse_target_phones(data.get('phones', data.get('phone', '')))
    message = str(data.get('message', 'Report')).strip()
    prof = str(data.get('profile_id', 'default')).strip() or "default"
    try:
        interval = max(1.0, float(data.get('interval', 5)))
    except Exception:
        interval = 5.0

    if not phones:
        return jsonify({"error": "Kam se kam ek target number daalo"}), 400

    with lock:
        if is_running:
            return jsonify({"error": "Report pehle se chal raha hai"}), 400
        is_running = True
        current_config = {"phones": phones, "message": message, "interval": interval, "profile_id": prof}

    push_step(f"Multi-report start ({len(phones)} nos, {interval}s)", ", ".join(phones[:3]))
    threading.Thread(
        target=continuous_worker,
        args=(phones, message, interval, prof),
        daemon=True
    ).start()
    return jsonify({"success": True, "phones": phones})


@app.route('/stop', methods=['POST'])
def stop():
    global is_running
    with lock:
        is_running = False
    push_step("Report stop kar diya gaya")
    return jsonify({"success": True})


@app.route('/status')
def status():
    with lock:
        return jsonify({
            "running": is_running,
            "logged_in": logged_in_cache,
            "headless": HEADLESS,
            "active_profile": _active_profile_id,
            "active_step": active_step,
            "steps": list(live_steps[:25]),
            "stats": dict(stats_counter),
            "api_pool": list(api_pool),
            "config": dict(current_config) if is_running else None,
            "last_error": last_error,
            "proof_time": last_proof_time
        })


@app.route('/live_reports')
def live_reports():
    with lock:
        return jsonify(list(report_logs[:50]))


@app.route('/reset_browser', methods=['POST'])
def reset_browser():
    global logged_in_cache
    data = request.get_json(silent=True) or {}
    prof = str(data.get('profile_id', _active_profile_id or 'default')).strip() or "default"
    with browser_lock:
        _quit_browser_locked()
        _clear_stale_profile_locks(get_profile_dir(prof))
        with lock:
            logged_in_cache = False
    push_step(f"Browser reset [{prof}] — dobara pair code nikalo")
    return jsonify({"success": True})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=PORT, debug=False, threaded=True)
