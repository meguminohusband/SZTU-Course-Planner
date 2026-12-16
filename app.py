"""选课助手本地服务：用户配置页、爬虫触发与自动选课任务。

- 只绑定 127.0.0.1
- 学号密码只保存在进程内存，不写入磁盘、不回传前端
- 同一时刻只允许一个爬取任务或自动选课任务
"""

import os
import threading
import time
from collections import Counter, deque
from datetime import datetime

from flask import Flask, jsonify, render_template, request

import crawler
import selector
from core import loader

app = Flask(__name__)

LOCK = threading.Lock()
CRAWL_LOCK = threading.Lock()
SELECTION_CONTROL = threading.Lock()
SELECTION = {"runner": None}
CREDENTIALS = {"username": "", "password": ""}
LOGS = deque(maxlen=400)
STATE = {
    "running": False,
    "phase": "idle",          # idle / running / done / error
    "message": "尚未开始",
    "started_at": None,
    "finished_at": None,
    "elapsed": None,
    "error": None,
    "summary": None,
}


def log(message):
    line = {"time": datetime.now().strftime("%H:%M:%S"), "text": str(message)}
    with LOCK:
        LOGS.append(line)


def update(**kwargs):
    with LOCK:
        STATE.update(kwargs)


def snapshot():
    with LOCK:
        state = dict(STATE)
        state["logs"] = list(LOGS)
        state["has_credentials"] = bool(CREDENTIALS["username"] and CREDENTIALS["password"])
    return state


def summarize(courses, stats):
    return {
        "classes": len(courses),
        "courses": len({c.get("kch") for c in courses}),
        "types": stats,
        "natures": dict(Counter(c.get("kcsxmc") or "未知" for c in courses)),
    }


def local_data():
    return loader.local_data_info()


def worker(username, password):
    started = time.time()
    try:
        courses, stats = crawler.crawl(username, password, log=log)
        update(
            phase="done",
            message=f"爬取完成：{len(courses)} 条教学班",
            summary=summarize(courses, stats),
            error=None,
        )
    except crawler.CrawlError as exc:
        log(f"❌ {exc}")
        update(phase="error", message="爬取失败，可先使用本地数据进入", error=str(exc))
    except Exception as exc:  # 未预期异常也要让前端看到
        log(f"❌ 未预期错误：{exc}")
        update(phase="error", message="爬取失败", error=f"{type(exc).__name__}: {exc}")
    finally:
        update(
            running=False,
            finished_at=time.time(),
            elapsed=round(time.time() - started, 1),
        )
        CRAWL_LOCK.release()


def selection_running():
    with LOCK:
        runner = SELECTION["runner"]
    return bool(runner and runner.running)


def start_crawl(username, password):
    if not CRAWL_LOCK.acquire(blocking=False):
        return False
    with LOCK:
        LOGS.clear()
    update(
        running=True,
        phase="running",
        message="正在爬取…",
        started_at=time.time(),
        finished_at=None,
        elapsed=None,
        error=None,
        summary=None,
    )
    threading.Thread(target=worker, args=(username, password), daemon=True).start()
    return True


@app.get("/")
def index():
    return render_template("config.html")


@app.get("/app")
def main_app():
    return render_template("app.html")


@app.get("/selection")
def selection_page():
    return render_template("selection.html")


@app.get("/api/data")
def api_data():
    payload = loader.get_payload()
    if not payload:
        return jsonify({"ok": False, "error": "本地没有课程数据，请先在配置页登录并爬取"}), 404
    return jsonify(payload)


@app.post("/api/crawl")
def api_crawl():
    body = request.get_json(silent=True) or {}
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if not username or not password:
        return jsonify({"ok": False, "error": "请填写学号和密码"}), 400
    if selection_running():
        return jsonify({"ok": False, "error": "自动选课任务正在运行，请先停止"}), 409

    with LOCK:
        CREDENTIALS["username"] = username
        CREDENTIALS["password"] = password
    if not start_crawl(username, password):
        return jsonify({"ok": False, "error": "已有爬取任务在运行"}), 409
    return jsonify({"ok": True}), 202


@app.post("/api/refresh")
def api_refresh():
    with LOCK:
        username = CREDENTIALS["username"]
        password = CREDENTIALS["password"]
    if not username or not password:
        return jsonify({"ok": False, "error": "请先填写学号和密码并完成一次爬取"}), 400
    if selection_running():
        return jsonify({"ok": False, "error": "自动选课任务正在运行，请先停止"}), 409
    if not start_crawl(username, password):
        return jsonify({"ok": False, "error": "已有爬取任务在运行"}), 409
    return jsonify({"ok": True}), 202


@app.get("/api/status")
def api_status():
    state = snapshot()
    state["local_data"] = local_data()
    state["data_time_text"] = state["local_data"].get("time_text")
    return jsonify(state)


@app.post("/api/selection/start")
def api_selection_start():
    if not SELECTION_CONTROL.acquire(blocking=False):
        return jsonify({"ok": False, "error": "已有自动选课任务在运行"}), 409
    try:
        with LOCK:
            username = CREDENTIALS["username"]
            password = CREDENTIALS["password"]
            runner = SELECTION["runner"]
        if not username or not password:
            return jsonify({"ok": False, "error": "请先在配置页填写学号和密码并完成一次登录/爬取"}), 400
        if state_busy() or selection_running() or (runner and runner.running):
            return jsonify({"ok": False, "error": "已有爬取或自动选课任务在运行"}), 409
        payload = loader.get_payload()
        if not payload:
            return jsonify({"ok": False, "error": "本地没有课程数据，请先登录并爬取"}), 404
        body = request.get_json(silent=True) or {}
        groups, error = selector.build_groups(payload, body.get("groups"))
        if error:
            return jsonify({"ok": False, "error": error}), 400
        settings = selector.normalize_settings(body.get("settings"))
        new_runner = selector.SelectionRunner(username, password, groups, settings)
        with LOCK:
            SELECTION["runner"] = new_runner
        new_runner.start()
        return jsonify({"ok": True}), 202
    finally:
        SELECTION_CONTROL.release()


def state_busy():
    with LOCK:
        crawl_running = STATE["running"]
    return crawl_running or CRAWL_LOCK.locked()


@app.post("/api/selection/stop")
def api_selection_stop():
    with LOCK:
        runner = SELECTION["runner"]
    if runner:
        runner.stop()
    return jsonify({"ok": True})


@app.get("/api/selection/status")
def api_selection_status():
    with LOCK:
        runner = SELECTION["runner"]
        has_credentials = bool(CREDENTIALS["username"] and CREDENTIALS["password"])
    state = runner.snapshot() if runner else selector.idle_snapshot()
    state["ok"] = True
    state["has_credentials"] = has_credentials
    return jsonify(state)


@app.post("/api/selection/verify")
def api_selection_verify():
    with LOCK:
        username = CREDENTIALS["username"]
        password = CREDENTIALS["password"]
    if not username or not password:
        return jsonify({"ok": False, "error": "请先在配置页填写学号和密码"}), 400
    if selection_running() or state_busy():
        return jsonify({"ok": False, "error": "当前有任务在运行，请停止后再自检"}), 409
    report = selector.verify_setup(username, password)
    return jsonify(report)


def _find_free_port(start):
    import socket

    for port in range(start, start + 10):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return start


def _open_browser_when_ready(port):
    import time
    import urllib.request
    import webbrowser

    url = f"http://127.0.0.1:{port}"
    ready = False
    for _ in range(50):
        try:
            urllib.request.urlopen(url + "/api/status", timeout=0.5).close()
            ready = True
            break
        except Exception:
            time.sleep(0.2)
    if ready:
        try:
            webbrowser.open(url)
        except Exception:
            pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    if os.environ.get("AUTO_PORT") == "1":
        port = _find_free_port(port)
    print(f"选课助手已启动：http://127.0.0.1:{port}")
    if os.environ.get("OPEN_BROWSER") == "1":
        threading.Thread(target=_open_browser_when_ready, args=(port,), daemon=True).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
