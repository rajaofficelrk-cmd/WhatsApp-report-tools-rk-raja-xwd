import os
import time
import uuid
import threading
import urllib.parse
import traceback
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

# Tip: If you attach a Render Disk at /var/data, set WA_PROFILE_DIR=/var/data/wa_profile
DEFAULT_PROFILE_DIR = (
    "/opt/render/project/src/wa_profile"
    if os.path.isdir("/opt/render/project/src")
    else os.path.join(os.getcwd(), "wa_profile")
)
USER_DATA_DIR = os.environ.get("WA_PROFILE_DIR", DEFAULT_PROFILE_DIR)
os.makedirs(USER_DATA_DIR, exist_ok=True)

PROOF_FILE = os.path.join(os.getcwd(), "proof_last.png")
QR_FILE = os.path.join(os.getcwd(), "qr.png")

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

# ----------------- GLOBAL STATE -----------------
report_logs = []
is_running = False
current_config = {}
lock = threading.Lock()
browser_lock = threading.RLock()
_browser = None
last_error = ""
logged_in_cache = False
last_proof_time = 0


def find_chrome_binary():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


def _clear_stale_profile_locks():
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(USER_DATA_DIR, lock_name)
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


def _init_browser_locked():
    global _browser
    _clear_stale_profile_locks()

    opts = Options()
    binary = find_chrome_binary()
    if binary:
        opts.binary_location = binary

    opts.add_argument(f"--user-data-dir={USER_DATA_DIR}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--disable-notifications")
    opts.add_argument("--disable-popup-blocking")
    opts.add_argument("--lang=en-US")
    opts.add_argument(
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    if HEADLESS:
        opts.add_argument("--headless=new")

    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    _browser = webdriver.Chrome(options=opts)
    _browser.set_page_load_timeout(60)
    _browser.get("https://web.whatsapp.com")


def get_browser(force_new=False):
    global _browser
    with browser_lock:
        if force_new:
            _quit_browser_locked()

        if _browser is not None:
            try:
                _ = _browser.current_url
                return _browser
            except Exception:
                _quit_browser_locked()

        _init_browser_locked()
        return _browser


def check_login_state_now(driver):
    """Returns True if logged in, False if QR screen visible, None if still loading."""
    try:
        if driver.find_elements(By.ID, "side") or driver.find_elements(By.CSS_SELECTOR, 'div[aria-label="Chat list"]'):
            return True
        if driver.find_elements(By.CSS_SELECTOR, "canvas"):
            return False
        return None
    except Exception:
        return None


def wait_for_login_state(driver, timeout=25):
    """Waits for WhatsApp Web to finish initial sync and return True (logged in) or False (QR/logged out)."""
    deadline = time.time() + timeout
    last_state = None
    while time.time() < deadline:
        st = check_login_state_now(driver)
        if st is True:
            return True
        if st is False:
            last_state = False
        time.sleep(0.6)
    return bool(last_state)


def ensure_logged_in(driver, timeout=25):
    global logged_in_cache
    logged = wait_for_login_state(driver, timeout=timeout)
    with lock:
        logged_in_cache = logged
    if not logged:
        save_qr_screenshot(driver)
        save_proof_screenshot(driver)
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


def _record_log(phone_disp, status, detail, token, dur):
    with lock:
        report_logs.insert(0, {
            "phone": phone_disp,
            "status": status,
            "detail": detail,
            "token": token,
            "duration_seconds": dur,
            "timestamp": time.strftime("%H:%M:%S"),
        })
        if len(report_logs) > 200:
            report_logs.pop()


# ----------------- REAL SEND -----------------
def send_one_real(phone, message):
    global last_error

    start = time.time()
    status = "Failed"
    detail = ""
    token = uuid.uuid4().hex[:6].upper()

    disp_phone, wa_digits = normalize_phone(phone)
    if not wa_digits:
        dur = round(time.time() - start, 2)
        _record_log(str(phone).strip() or "Unknown", "Invalid Number", "Phone format galat hai (10 digits ya country code daalo)", token, dur)
        return dur, "Invalid Number", "Phone format galat hai"

    full_msg = f"{message} [ID:{token}]"

    with browser_lock:
        try:
            driver = get_browser()

            if not ensure_logged_in(driver, timeout=25):
                raise RuntimeError("WhatsApp logged in nahi hai. /qr par QR scan karo.")

            url = (
                "https://web.whatsapp.com/send"
                f"?phone={wa_digits}"
                f"&text={urllib.parse.quote(full_msg)}"
            )
            driver.get(url)

            msgbox = None
            invalid_found = False
            deadline = time.time() + 35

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
                raise RuntimeError("Number invalid ya WhatsApp par registered nahi hai")

            if msgbox is None:
                save_proof_screenshot(driver)
                raise RuntimeError("Message box load nahi hua (timeout)")

            try:
                driver.execute_script("arguments[0].focus();", msgbox)
                msgbox.click()
            except Exception:
                pass
            time.sleep(0.3)

            current_text = (msgbox.get_attribute("textContent") or msgbox.text or "").strip()
            if token not in current_text:
                msgbox.send_keys(Keys.CONTROL + "a")
                msgbox.send_keys(Keys.BACKSPACE)
                msgbox.send_keys(full_msg)
                time.sleep(0.8)

            if not _click_send_button(driver, msgbox):
                raise RuntimeError("Send button click nahi ho paya")

            bubble_xpath = f'//div[contains(@class,"message-out")][.//*[contains(text(), "{token}")]]'
            WebDriverWait(driver, 20).until(
                EC.presence_of_element_located((By.XPATH, bubble_xpath))
            )

            time.sleep(2)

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
            detail = f"Sent to {disp_phone} (ID:{token})"
            save_proof_screenshot(driver)

        except Exception as e:
            detail = str(e)[:200]
            with lock:
                last_error = f"{detail}\n{traceback.format_exc()[-400:]}"
            print(">>> SEND ERROR:", last_error)

            low = detail.lower()
            if "invalid session" in low or "chrome not reachable" in low or "disconnected" in low:
                _quit_browser_locked()

            if "invalid" in low or "registered nahi" in low:
                status = "Invalid Number"
            elif "logged in" in low:
                status = "Not Logged In"
            else:
                status = "Failed"

    dur = round(time.time() - start, 2)
    _record_log(disp_phone, status, detail, token, dur)
    return dur, status, detail


def is_success_status(s):
    return s in ("Sent ✓", "Delivered ✓✓", "Pending 🕒")


# ----------------- LOOKUP NUMBER DATA -----------------
def lookup_number(phone):
    global last_error

    start = time.time()
    disp_phone, wa_digits = normalize_phone(phone)
    if not wa_digits:
        return {"error": "Phone format galat hai", "duration": 0}

    result = {
        "phone": disp_phone,
        "name": "",
        "about": "",
        "business_info": [],
        "profile_pic": "",
        "messages": [],
        "valid": False,
        "note": "",
        "duration": 0,
    }

    with browser_lock:
        try:
            driver = get_browser()

            if not ensure_logged_in(driver, timeout=25):
                return {"error": "WhatsApp logged in nahi hai. /qr par scan karo"}

            driver.get(f"https://web.whatsapp.com/send?phone={wa_digits}")

            deadline = time.time() + 30
            loaded = False
            invalid = False
            while time.time() < deadline:
                try:
                    if driver.find_elements(By.XPATH, _invalid_xpath()):
                        invalid = True
                        break
                except Exception:
                    pass
                try:
                    if driver.find_elements(By.CSS_SELECTOR, "#main header"):
                        loaded = True
                        break
                except Exception:
                    pass
                time.sleep(0.5)

            if invalid:
                result["valid"] = False
                result["note"] = "Number WhatsApp par registered nahi hai"
                result["duration"] = round(time.time() - start, 2)
                save_proof_screenshot(driver)
                return result

            if not loaded:
                result["note"] = "Chat load nahi hua (timeout)"
                result["duration"] = round(time.time() - start, 2)
                save_proof_screenshot(driver)
                return result

            result["valid"] = True
            time.sleep(1.5)

            # 1. Header Name + Avatar
            try:
                header = driver.find_element(By.CSS_SELECTOR, "#main header")
                candidates = []
                for el in header.find_elements(By.CSS_SELECTOR, 'span[dir="auto"]'):
                    txt = (el.get_attribute("title") or el.text or "").strip()
                    if txt and len(txt) < 120 and "click here for contact info" not in txt.lower():
                        candidates.append(txt)
                if candidates:
                    result["name"] = candidates[0]

                imgs = header.find_elements(By.CSS_SELECTOR, "img")
                for img in imgs:
                    src = img.get_attribute("src") or ""
                    if src.startswith("http") or src.startswith("data:image"):
                        result["profile_pic"] = src
                        break
            except Exception:
                pass

            # 2. Open Contact / Business Info Drawer for About, Category, Address, Hours
            try:
                header_el = driver.find_element(By.CSS_SELECTOR, "#main header")
                header_el.click()
                time.sleep(2.2)

                # Grab profile image from drawer if header didn't have one
                if not result["profile_pic"]:
                    drawer_imgs = driver.find_elements(By.CSS_SELECTOR, 'section img, div[role="region"] img')
                    for img in drawer_imgs:
                        src = img.get_attribute("src") or ""
                        if src.startswith("http") or src.startswith("data:image"):
                            result["profile_pic"] = src
                            break

                skip_phrases = {
                    "contact info", "business info", "about", "phone number",
                    "encryption", "messages are end-to-end encrypted", "media, links and docs",
                    "mute notifications", "starred messages", "disappearing messages",
                    "block", "report", "delete chat", "add to favourites", "add to favorites",
                }
                collected = []
                for el in driver.find_elements(By.XPATH, '//section//span[@dir="auto"] | //section//div[@dir="auto"]'):
                    txt = (el.get_attribute("title") or el.text or "").strip()
                    if not txt or len(txt) > 300:
                        continue
                    low = txt.lower()
                    if low in skip_phrases or low == result["name"].lower():
                        continue
                    if txt not in collected:
                        collected.append(txt)

                if collected:
                    result["about"] = collected[0]
                    result["business_info"] = collected[:10]

                try:
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
                except Exception:
                    pass
                time.sleep(0.8)
            except Exception:
                pass

            # 3. Recent visible messages
            try:
                msg_nodes = driver.find_elements(By.CSS_SELECTOR, "div[data-id]")
                parsed = []
                for node in msg_nodes[-30:]:
                    cls = node.get_attribute("class") or ""
                    direction = "out" if "message-out" in cls else ("in" if "message-in" in cls else "")
                    if not direction:
                        continue
                    spans = node.find_elements(By.CSS_SELECTOR, "span.selectable-text")
                    text = " ".join((s.text or "").strip() for s in spans).strip()
                    if not text:
                        continue
                    meta = ""
                    try:
                        pre = node.find_element(By.CSS_SELECTOR, "div.copyable-text")
                        meta = pre.get_attribute("data-pre-plain-text") or ""
                    except Exception:
                        pass
                    parsed.append({
                        "direction": direction,
                        "text": text[:200],
                        "meta": meta[:80],
                    })
                result["messages"] = parsed[-20:]
            except Exception:
                pass

            save_proof_screenshot(driver)

        except Exception as e:
            with lock:
                last_error = str(e)[:300]
            result["note"] = f"Error: {str(e)[:150]}"

    result["duration"] = round(time.time() - start, 2)
    return result


def continuous_worker(phone, message, interval):
    global is_running
    consecutive_not_logged_in = 0
    while True:
        with lock:
            if not is_running:
                break

        _, st, _ = send_one_real(phone, f"{message} | {time.strftime('%H:%M:%S')}")

        if st == "Not Logged In":
            consecutive_not_logged_in += 1
            if consecutive_not_logged_in >= 2:
                with lock:
                    is_running = False
                break
        else:
            consecutive_not_logged_in = 0

        waited = 0
        while waited < interval:
            with lock:
                if not is_running:
                    break
            time.sleep(1)
            waited += 1

        with lock:
            if not is_running:
                break


# ----------------- ROUTES -----------------
@app.route('/')
def index():
    return send_from_directory('.', 'index.html')


@app.route('/qr')
def qr_page():
    try:
        with browser_lock:
            driver = get_browser()
            logged = ensure_logged_in(driver, timeout=20)

        if logged:
            return Response(
                "<h2 style='font-family:Arial;color:green'>✅ WhatsApp already logged in!</h2>"
                "<p><a href='/'>Dashboard par jao</a></p>",
                mimetype="text/html"
            )
        return Response(
            "<html><body style='font-family:Arial;text-align:center;background:#f0f2f5'>"
            "<h2>📱 WhatsApp QR Scan karo</h2>"
            "<p>Phone → WhatsApp → Linked Devices → Link a Device</p>"
            "<img src='/qr.png?t=" + str(int(time.time())) + "' "
            "style='width:300px;height:300px;border:5px solid #25D366;border-radius:10px'/>"
            "<p style='color:#666'>QR 20-30 sec mein expire hota hai. Refresh karo.</p>"
            "<button onclick='location.reload()' style='padding:10px 20px;background:#25D366;"
            "color:white;border:none;border-radius:5px;font-size:16px;cursor:pointer'>"
            "🔄 Refresh QR</button><br><br><a href='/'>Dashboard</a></body></html>",
            mimetype="text/html"
        )
    except Exception as e:
        return Response(
            f"<h2 style='color:red'>Error: {e}</h2><pre>{traceback.format_exc()}</pre>",
            mimetype="text/html"
        )


@app.route('/qr.png')
def qr_png():
    if not os.path.exists(QR_FILE):
        return Response("QR nahi hai. Pehle /qr kholo.", status=404)
    resp = send_from_directory(os.path.dirname(QR_FILE), os.path.basename(QR_FILE))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/proof.png')
def proof_png():
    if not os.path.exists(PROOF_FILE):
        return Response("Abhi koi proof screenshot nahi hai.", status=404)
    resp = send_from_directory(os.path.dirname(PROOF_FILE), os.path.basename(PROOF_FILE))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/lookup', methods=['POST'])
def lookup():
    data = request.get_json(silent=True) or {}
    phone = str(data.get('phone', '')).strip()
    if not phone:
        return jsonify({"error": "Number daalo"}), 400
    return jsonify(lookup_number(phone))


@app.route('/send_once', methods=['POST'])
def send_once():
    data = request.get_json(silent=True) or {}
    phone = str(data.get('phone', '')).strip()
    message = str(data.get('message', 'Report')).strip()
    if not phone:
        return jsonify({"error": "Phone number daalo"}), 400
    dur, status, detail = send_one_real(phone, message)
    return jsonify({
        "success": is_success_status(status),
        "real_status": status,
        "duration": dur,
        "detail": detail,
        "last_error": last_error,
        "proof_url": f"/proof.png?t={int(time.time())}"
    })


@app.route('/start', methods=['POST'])
def start():
    global is_running, current_config
    data = request.get_json(silent=True) or {}
    phone = str(data.get('phone', '')).strip()
    message = str(data.get('message', 'Report')).strip()
    try:
        interval = max(10, float(data.get('interval', 30)))
    except Exception:
        interval = 30

    if not phone:
        return jsonify({"error": "Phone number daalo"}), 400

    with lock:
        if is_running:
            return jsonify({"error": "Pehle se chal raha hai"}), 400
        is_running = True
        current_config = {"phone": phone, "message": message, "interval": interval}

    threading.Thread(
        target=continuous_worker,
        args=(phone, message, interval),
        daemon=True
    ).start()
    return jsonify({"success": True})


@app.route('/stop', methods=['POST'])
def stop():
    global is_running
    with lock:
        is_running = False
    return jsonify({"success": True})


@app.route('/status')
def status():
    with lock:
        return jsonify({
            "running": is_running,
            "logged_in": logged_in_cache,
            "headless": HEADLESS,
            "profile_dir": USER_DATA_DIR,
            "config": dict(current_config) if is_running else None,
            "last_error": last_error,
            "proof_time": last_proof_time
        })


@app.route('/live_reports')
def live_reports():
    with lock:
        return jsonify(list(report_logs[:30]))


@app.route('/reset_browser', methods=['POST'])
def reset_browser():
    global logged_in_cache
    with browser_lock:
        _quit_browser_locked()
        _clear_stale_profile_locks()
        with lock:
            logged_in_cache = False
    return jsonify({"success": True})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=PORT, debug=False, threaded=True)
