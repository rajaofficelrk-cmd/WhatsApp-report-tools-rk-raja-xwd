import time
import threading
import os
import urllib.parse
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder='.')

report_logs = []
is_running = False
current_config = {}
lock = threading.Lock()
_browser = None

USER_DATA_DIR = os.path.join(os.getcwd(), "wa_profile")
os.makedirs(USER_DATA_DIR, exist_ok=True)


def get_browser():
    """Ek hi browser instance reuse karo - WhatsApp Web logged-in rehta hai"""
    global _browser
    if _browser is not None:
        try:
            _ = _browser.current_url
            return _browser
        except Exception:
            _browser = None

    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from webdriver_manager.chrome import ChromeDriverManager

    opts = Options()
    opts.add_argument(f"--user-data-dir={USER_DATA_DIR}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--start-maximized")
    opts.add_experimental_option("detach", True)

    service = Service(ChromeDriverManager().install())
    _browser = webdriver.Chrome(service=service, options=opts)
    _browser.get("https://web.whatsapp.com")
    print("\n>>> WhatsApp Web khol diya. Agar QR dikhe to phone se scan karo.")
    print(">>> Login hone ke baad 30 second ruko, phir dashboard use karo.\n")
    time.sleep(30)
    return _browser


def send_one(phone, message):
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    start = time.time()
    status = "Unknown"
    try:
        driver = get_browser()
        url = (f"https://web.whatsapp.com/send"
               f"?phone={phone}&text={urllib.parse.quote(message)}")
        driver.get(url)

        wait = WebDriverWait(driver, 45)
        send_btn = wait.until(EC.element_to_be_clickable((
            By.XPATH,
            '//button[@aria-label="Send"] | '
            '//span[@data-icon="send"] | '
            '//div[@aria-label="Send"]'
        )))
        send_btn.click()
        time.sleep(2)
        status = "Success"
    except Exception as e:
        status = f"Error: {str(e)[:120]}"
        print(">>> SEND ERROR:", e)

    dur = round(time.time() - start, 2)
    with lock:
        report_logs.insert(0, {
            "phone": phone,
            "status": status,
            "duration_seconds": dur,
            "timestamp": time.strftime("%H:%M:%S"),
        })
        if len(report_logs) > 100:
            report_logs.pop()
    return dur, status


def continuous_worker(phone, message, interval):
    global is_running
    while is_running:
        send_one(phone, f"{message} | {time.strftime('%H:%M:%S')}")
        for _ in range(int(interval)):
            if not is_running:
                break
            time.sleep(1)


@app.route('/')
def index():
    return send_from_directory('.', 'index.html')


@app.route('/open_browser', methods=['POST'])
def open_browser():
    """Pehli baar browser kholo aur QR scan karo"""
    try:
        get_browser()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/send_once', methods=['POST'])
def send_once():
    data = request.json
    phone = data.get('phone', '').strip()
    message = data.get('message', 'Report').strip()
    if not phone:
        return jsonify({"error": "Phone number daalo"}), 400
    if not phone.startswith('+'):
        phone = '+91' + phone
    dur, status = send_one(phone, message)
    return jsonify({"success": status == "Success",
                    "duration": dur, "status": status})


@app.route('/start', methods=['POST'])
def start():
    global is_running, current_config
    data = request.json
    phone = data.get('phone', '').strip()
    message = data.get('message', 'Report').strip()
    interval = float(data.get('interval', 30))
    if not phone:
        return jsonify({"error": "Phone number daalo"}), 400
    if not phone.startswith('+'):
        phone = '+91' + phone
    with lock:
        if is_running:
            return jsonify({"error": "Pehle se chal raha hai"}), 400
        is_running = True
        current_config = {"phone": phone, "message": message, "interval": interval}
    threading.Thread(target=continuous_worker,
                     args=(phone, message, interval), daemon=True).start()
    return jsonify({"success": True})


@app.route('/stop', methods=['POST'])
def stop():
    global is_running
    with lock:
        is_running = False
    return jsonify({"success": True})


@app.route('/status')
def status():
    return jsonify({"running": is_running,
                    "config": current_config if is_running else None})


@app.route('/live_reports')
def live_reports():
    with lock:
        return jsonify(list(report_logs[-30:]))


if __name__ == '__main__':
    app.run(debug=False, threaded=True, host='0.0.0.0', port=5000)
