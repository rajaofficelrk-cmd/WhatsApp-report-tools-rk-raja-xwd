import os
import time
import uuid
import threading
import urllib.parse
import traceback
from flask import Flask, request, jsonify, send_from_directory, Response

app = Flask(__name__, static_folder='.')

# ----------------- CONFIG -----------------
PORT = int(os.environ.get("PORT", 5000))
IS_RENDER = os.environ.get("RENDER", "") != ""
HEADLESS = os.environ.get("HEADLESS", "true" if IS_RENDER else "false").lower() == "true"

USER_DATA_DIR = os.environ.get(
    "WA_PROFILE_DIR",
    os.path.join(os.getcwd(), "wa_profile")
)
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
browser_lock = threading.RLock()   # RLock — warna nested lock deadlock karega
_browser = None
last_error = ""
logged_in_cache = False
last_proof_time = 0


def find_chrome_binary():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


def _init_browser_locked():
    global _browser
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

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
    if HEADLESS:
        opts.add_argument("--headless=new")

    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    _browser = webdriver.Chrome(options=opts)
    _browser.get("https://web.whatsapp.com")
    time.sleep(5)


def get_browser(force_new=False):
    global _browser
    with browser_lock:
        if force_new and _browser is not None:
            try:
                _browser.quit()
            except Exception:
                pass
            _browser = None

        if _browser is not None:
            try:
                _ = _browser.current_url
                return _browser
            except Exception:
                _browser = None

        _init_browser_locked()
        return _browser


def is_whatsapp_logged_in(driver):
    from selenium.webdriver.common.by import By
    try:
        driver.find_element(By.ID, "side")
        return True
    except Exception:
        try:
            driver.find_element(By.CSS_SELECTOR, 'div[contenteditable="true"]')
            return True
        except Exception:
            return False


def save_qr_screenshot(driver):
    from selenium.webdriver.common.by import By
    try:
        canvas = driver.find_element(By.CSS_SELECTOR, "canvas[aria-label*='Scan'], canvas")
        canvas.screenshot(QR_FILE)
    except Exception:
        try:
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
    raw_s = str(raw).strip()
    if len(digits) == 10:
        digits = "91" + digits
    elif len(digits) == 12 and digits.startswith("91"):
        pass
    elif len(digits) > 12 and raw_s.startswith("+"):
        pass
    else:
        if raw_s.startswith("+"):
            return "+" + digits
        return None
    if len(digits) < 10 or len(digits) > 15:
        return None
    return "+" + digits


def _invalid_xpath():
    return (
        '//*[contains(text(), "Phone number shared via url is invalid") '
        'or contains(text(), "isn\'t on WhatsApp") '
        'or contains(text(), "not on WhatsApp") '
        'or contains(text(), "Invalid")]'
    )


# ----------------- REAL SEND -----------------
def send_one_real(phone, message):
    global last_error, logged_in_cache

    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    start = time.time()
    status = "Failed"
    detail = ""

    norm = normalize_phone(phone)
    if not norm:
        return round(time.time() - start, 2), "Invalid Number", "Phone format galat hai"

    token = uuid.uuid4().hex[:6].upper()
    full_msg = f"{message} [ID:{token}]"

    with browser_lock:
        try:
            driver = get_browser()

            if not is_whatsapp_logged_in(driver):
                logged_in_cache = False
                save_qr_screenshot(driver)
                raise RuntimeError("WhatsApp logged in nahi hai. /qr par QR scan karo.")

            logged_in_cache = True

            url = (
                "https://web.whatsapp.com/send"
                f"?phone={urllib.parse.quote(norm)}"
                f"&text={urllib.parse.quote(full_msg)}"
            )
            driver.get(url)

            wait = WebDriverWait(driver, 25)

            msgbox_xpath = (
                '//footer//div[@contenteditable="true"] | '
                '//div[@contenteditable="true"][@data-tab="10"]'
            )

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
                    boxes = driver.find_elements(By.XPATH, msgbox_xpath)
                    if boxes:
                        msgbox = boxes[-1]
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

            current_text = ""
            try:
                current_text = msgbox.get_attribute("textContent") or msgbox.text or ""
            except Exception:
                pass

            if token not in current_text:
                try:
                    msgbox.click()
                except Exception:
                    pass
                try:
                    msgbox.send_keys(full_msg)
                    time.sleep(1)
                except Exception:
                    driver.execute_script(
                        "arguments[0].innerText = arguments[1];",
                        msgbox, full_msg
                    )
                    time.sleep(1)

            send_btn = wait.until(EC.element_to_be_clickable((
                By.XPATH,
                '//span[@data-icon="send"] | //div[@aria-label="Send"] | //button[@aria-label="Send"]'
            )))
            send_btn.click()

            bubble_xpath = (
                f'//div[contains(@class,"message-out")][contains(., "{token}")]'
            )
            WebDriverWait(driver, 20).until(
                EC.presence_of_element_located((By.XPATH, bubble_xpath))
            )

            time.sleep(2)

            tick_status = "Sent ✓"
            try:
                last_out = driver.find_elements(By.XPATH, '//div[contains(@class,"message-out")]')
                if last_out:
                    bubble = last_out[-1]
                    html = bubble.get_attribute("outerHTML") or ""
                    if "msg-dblcheck" in html:
                        tick_status = "Delivered ✓✓"
                    elif "msg-check" in html:
                        tick_status = "Sent ✓"
                    elif "msg-time" in html:
                        tick_status = "Pending 🕒"
            except Exception:
                pass

            status = tick_status
            detail = f"Verified bubble ID:{token}"
            save_proof_screenshot(driver)

        except Exception as e:
            detail = str(e)[:180]
            last_error = f"{detail}\n{traceback.format_exc()[-300:]}"
            print(">>> SEND ERROR:", last_error)

            if "invalid session" in detail.lower() or "chrome not reachable" in detail.lower():
                try:
                    _browser.quit()
                except Exception:
                    pass
                globals()["_browser"] = None

            if "invalid" in detail.lower() or "registered nahi" in detail.lower():
                status = "Invalid Number"
            elif "logged in" in detail.lower():
                status = "Not Logged In"
            else:
                status = "Failed"

    dur = round(time.time() - start, 2)

    with lock:
        report_logs.insert(0, {
            "phone": norm,
            "status": status,
            "detail": detail,
            "token": token,
            "duration_seconds": dur,
            "timestamp": time.strftime("%H:%M:%S"),
        })
        if len(report_logs) > 100:
            report_logs.pop()

    return dur, status, detail


def is_success_status(s):
    return s in ("Sent ✓", "Delivered ✓✓", "Pending 🕒")


# ----------------- LOOKUP NUMBER DATA -----------------
def lookup_number(phone):
    global last_error, logged_in_cache
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys

    start = time.time()
    norm = normalize_phone(phone)
    if not norm:
        return {"error": "Phone format galat hai", "duration": 0}

    result = {
        "phone": norm,
        "name": "",
        "about": "",
        "profile_pic": "",
        "messages": [],
        "valid": False,
        "note": "",
        "duration": 0,
    }

    with browser_lock:
        try:
            driver = get_browser()

            if not is_whatsapp_logged_in(driver):
                logged_in_cache = False
                save_qr_screenshot(driver)
                return {"error": "WhatsApp logged in nahi hai. /qr par scan karo"}

            logged_in_cache = True

            driver.get(
                "https://web.whatsapp.com/send"
                f"?phone={urllib.parse.quote(norm)}"
            )

            deadline = time.time() + 25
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
                return result

            if not loaded:
                result["note"] = "Chat load nahi hua (timeout)"
                result["duration"] = round(time.time() - start, 2)
                return result

            result["valid"] = True

            # Header: naam + profile pic
            try:
                header = driver.find_element(By.CSS_SELECTOR, "#main header")
                for el in header.find_elements(By.CSS_SELECTOR, 'span[dir="auto"]'):
                    txt = (el.get_attribute("title") or el.text or "").strip()
                    if txt and len(txt) < 100:
                        result["name"] = txt
                        break
                imgs = header.find_elements(By.CSS_SELECTOR, "img")
                if imgs:
                    result["profile_pic"] = imgs[0].get_attribute("src") or ""
            except Exception:
                pass

            # About / Last seen (best effort — contact info panel)
            try:
                header_el = driver.find_element(By.CSS_SELECTOR, "#main header")
                header_el.click()
                time.sleep(2)
                texts = []
                for el in driver.find_elements(By.XPATH, '//section//span[@dir="auto"]'):
                    t = (el.text or "").strip()
                    if t and t != result["name"] and len(t) < 200 and t not in texts:
                        texts.append(t)
                if texts:
                    result["about"] = texts[0]
                try:
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
                except Exception:
                    pass
                time.sleep(1)
            except Exception:
                pass

            # Recent visible messages
            try:
                msg_nodes = driver.find_elements(By.CSS_SELECTOR, "div[data-id]")
                parsed = []
                for node in msg_nodes[-30:]:
                    cls = node.get_attribute("class") or ""
                    direction = "out" if "message-out" in cls else ("in" if "message-in" in cls else "")
                    if not direction:
                        continue
                    text = ""
                    try:
                        spans = node.find_elements(By.CSS_SELECTOR, "span.selectable-text")
                        text = " ".join((s.text or "").strip() for s in spans).strip()
                    except Exception:
                        pass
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
            last_error = str(e)[:300]
            result["note"] = f"Error: {str(e)[:150]}"

    result["duration"] = round(time.time() - start, 2)
    return result


def continuous_worker(phone, message, interval):
    global is_running
    while True:
        with lock:
            if not is_running:
                break
        send_one_real(phone, f"{message} | {time.strftime('%H:%M:%S')}")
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
        driver = get_browser()
        logged = is_whatsapp_logged_in(driver)
        if not logged:
            save_qr_screenshot(driver)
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
    return send_from_directory(os.path.dirname(QR_FILE), os.path.basename(QR_FILE))


@app.route('/proof.png')
def proof_png():
    if not os.path.exists(PROOF_FILE):
        return Response("Abhi koi proof screenshot nahi hai.", status=404)
    resp = send_from_directory(os.path.dirname(PROOF_FILE), os.path.basename(PROOF_FILE))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/lookup', methods=['POST'])
def lookup():
    data = request.json or {}
    phone = str(data.get('phone', '')).strip()
    if not phone:
        return jsonify({"error": "Number daalo"}), 400
    return jsonify(lookup_number(phone))


@app.route('/send_once', methods=['POST'])
def send_once():
    data = request.json or {}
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
    data = request.json or {}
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
    return jsonify({
        "running": is_running,
        "logged_in": logged_in_cache,
        "headless": HEADLESS,
        "config": current_config if is_running else None,
        "last_error": last_error,
        "proof_time": last_proof_time
    })


@app.route('/live_reports')
def live_reports():
    with lock:
        return jsonify(list(report_logs[-30:]))


@app.route('/reset_browser', methods=['POST'])
def reset_browser():
    global _browser, logged_in_cache
    with browser_lock:
        if _browser is not None:
            try:
                _browser.quit()
            except Exception:
                pass
            _browser = None
        logged_in_cache = False
    return jsonify({"success": True})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=PORT, debug=False, threaded=True)
