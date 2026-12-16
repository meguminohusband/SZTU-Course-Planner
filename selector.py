"""自动选课：选课通道、只读自检与后台抢课任务。

- 只读自检不调用任何提交接口，可在选课系统未开放时确认页面与列表接口。
- 提交接口参数参考 SZTU-Course-Selector-Self；跨专业/实验端点为待验证候选值。
- SelectionRunner 在后台线程执行，凭据只保存在内存，不写入日志或状态。
"""

import copy
import random
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event, RLock, Thread
from time import time
from urllib.parse import urljoin, urlparse

import requests

from crawler import BATCH_LIST_URL, JWXT, Auth, CrawlError, extract_batch_ids

# 选课类型 → 抓取/进入上下文用列表接口、提交 oper、是否已验证
CHANNELS = {
    "本学期计划选课": {
        "list_endpoint": "xsxkBxqjhxk",
        "oper": "bxqjhxkOper",
        "verified": True,
    },
    "专业内跨年级选课": {
        "list_endpoint": "xsxkKnjxk",
        "oper": "knjxkOper",
        "verified": True,
    },
    "公选课选课": {
        "list_endpoint": "xsxkGgxxkxk",
        "oper": "ggxxkxkOper",
        "verified": True,
    },
    "跨专业选课": {
        "list_endpoint": "xsxkFawxk",
        "oper": "fawxkOper",
        "verified": False,
    },
    "实验选课": {
        "list_endpoint": "xsxkSyxk",
        "oper": "syxkOper",
        "verified": False,
    },
}

OPER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,30}Oper")
SCRIPT_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+\.js[^"']*)["']""", re.I)
OPER_PATH_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,40}$")


class _Stopped(Exception):
    pass


def _datatable_payload(limit=15):
    data = {
        "sEcho": 1,
        "iColumns": 15,
        "sColumns": "",
        "iDisplayStart": 0,
        "iDisplayLength": limit,
        "mDataProp_0": "kch",
    }
    for i in range(1, 15):
        data[f"mDataProp_{i}"] = "test"
    return data


def _build_list_url(list_endpoint, batch_id, kcxx=""):
    params = {
        "jx0502zbid": batch_id,
        "kcxx": kcxx,
        "skls": "",
        "skxq": "",
        "skjc": "",
        "sfym": "false",
        "sfct": "false",
        "sfxx": "false",
        "skfs": "",
    }
    if list_endpoint == "xsxkKnjxk":
        params["endJc"] = ""
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"{JWXT}/jsxsd/xsxkkc/{list_endpoint}?{query}"


def enter_selection(auth, course_type, batch_id):
    """进入某类选课的页面上下文（只读）。类型未知时抛 CrawlError。"""
    channel = CHANNELS.get(course_type)
    if not channel:
        raise CrawlError(f"未知选课类型：{course_type}")
    auth.get(f"{JWXT}/jsxsd/xsxk/xsxk_index?jx0502zbid={batch_id}")
    auth.post(
        _build_list_url(channel["list_endpoint"], batch_id),
        data=_datatable_payload(15),
    )


def classify_response(resp):
    """把提交响应归类为 ok / session / channel / busy / fail / error。"""
    text = getattr(resp, "text", "") or ""
    status_code = getattr(resp, "status_code", 200)
    if status_code in (301, 302):
        return {"status": "session", "message": "会话已失效"}
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        message = str(data.get("message") or "").strip()
        if "选课成功" in message:
            return {"status": "ok", "message": message or "选课成功"}
        if "登录" in message or "会话" in message:
            return {"status": "session", "message": message}
        return {"status": "fail", "message": message or "未知响应"}
    if (
        "登录" in text[:2000]
        or "idp" in str(getattr(resp, "url", "") or "")
        or status_code in (401, 403)
    ):
        return {"status": "session", "message": "会话已失效"}
    if "频繁" in text:
        return {"status": "busy", "message": "系统繁忙"}
    lowered = text[:500].lower()
    if status_code == 404 or "<html" in lowered or "<!doctype" in lowered:
        return {"status": "channel", "message": "提交接口不可用（返回非 JSON 页面）"}
    snippet = re.sub(r"\s+", " ", text).strip()[:60]
    return {
        "status": "error",
        "message": f"非 JSON 响应：{snippet}" if snippet else "空响应",
    }


def submit_course(auth, course_type, kcid, jxid, oper_override=None):
    channel = CHANNELS.get(course_type)
    if not channel:
        return {"status": "channel", "message": f"未知选课类型：{course_type}"}
    oper = str(oper_override or "").strip() or channel["oper"]
    url = (
        f"{JWXT}/jsxsd/xsxkkc/{oper}?kcid={kcid}&cfbs=null"
        f"&jx0404id={jxid}&xkzy=&trjf="
    )
    try:
        resp = auth.get(url)
    except requests.RequestException as exc:
        return {"status": "network", "message": f"网络异常：{type(exc).__name__}"}
    return classify_response(resp)


def discover_oper_names(auth, batch_id):
    """只读扫描选课页面及相关 JS，提取类似 bxqjhxkOper 的操作名。"""
    found = set()
    scripts = []
    pages = [f"{JWXT}/jsxsd/xsxk/xsxk_index?jx0502zbid={batch_id}"]
    for channel in CHANNELS.values():
        pages.append(
            f"{JWXT}/jsxsd/xsxkkc/{channel['list_endpoint']}?jx0502zbid={batch_id}"
        )
    for url in pages:
        try:
            resp = auth.get(url)
        except requests.RequestException:
            continue
        if resp.status_code in (301, 302) or resp.status_code >= 400:
            continue
        html = resp.text or ""
        found.update(OPER_RE.findall(html))
        scripts.extend(SCRIPT_RE.findall(html))

    seen_scripts = set()
    for src in scripts:
        if len(seen_scripts) >= 12:
            break
        url = urljoin(JWXT + "/", src)
        if url in seen_scripts:
            continue
        seen_scripts.add(url)
        if urlparse(url).hostname != "jwxt.sztu.edu.cn":
            continue
        try:
            resp = auth.get(url)
        except requests.RequestException:
            continue
        if resp.status_code != 200:
            continue
        found.update(OPER_RE.findall(resp.text or ""))
    return sorted(found)


def _probe_list(auth, list_endpoint, batch_id):
    url = _build_list_url(list_endpoint, batch_id)
    try:
        resp = auth.post(url, data=_datatable_payload(15))
    except requests.RequestException as exc:
        return {"list_ok": False, "count": None, "note": f"请求异常：{type(exc).__name__}"}
    text = resp.text or ""
    if "My JSP" in text:
        return {
            "list_ok": False,
            "count": None,
            "note": "接口返回占位页，当前批次未开放或已截止",
        }
    try:
        data = resp.json()
    except ValueError:
        if resp.status_code in (301, 302):
            return {"list_ok": False, "count": None, "note": "被重定向，可能需要重新登录"}
        return {
            "list_ok": False,
            "count": None,
            "note": f"非 JSON 响应（HTTP {resp.status_code}）",
        }
    courses = data.get("aaData") if isinstance(data, dict) else None
    if courses is None:
        return {"list_ok": False, "count": None, "note": "响应中没有 aaData"}
    return {"list_ok": True, "count": len(courses), "note": ""}


def verify_setup(username, password):
    """只读自检：登录、探测页面操作名与各类型列表接口，不调用任何提交接口。"""
    logs = []

    def note(text):
        logs.append(str(text))

    report = {
        "ok": False,
        "batch_id": "",
        "found_oper_names": [],
        "types": [],
        "logs": logs,
    }
    try:
        auth = Auth()
        note("正在登录教务系统…")
        auth.login(username, password)
        note("登录成功")
        resp = auth.get(BATCH_LIST_URL)
        ids = extract_batch_ids(resp.text)
        batch_id = ids[0] if ids else ""
        if not batch_id:
            report["error"] = "未找到选课批次（当前可能不在选课时段）"
            return report
        report["batch_id"] = batch_id
        note(f"当前批次：{batch_id}")

        found = discover_oper_names(auth, batch_id)
        report["found_oper_names"] = found
        if found:
            note(f"页面中发现操作名：{'、'.join(found)}")
        else:
            note("未能从选课页面发现操作名（开放后需再确认）")

        for ctype, channel in CHANNELS.items():
            probe = _probe_list(auth, channel["list_endpoint"], batch_id)
            oper = channel["oper"]
            oper_found = oper in found
            if found:
                status = "已在页面中发现该提交端点" if oper_found else "未在页面中发现该端点，候选值可能不正确"
            else:
                status = "未能从页面发现操作名，端点待开放后确认"
            if probe["note"]:
                status += "；" + probe["note"]
            report["types"].append({
                "type": ctype,
                "list_endpoint": channel["list_endpoint"],
                "list_ok": probe["list_ok"],
                "count": probe["count"],
                "oper": oper,
                "verified": channel["verified"],
                "oper_found": oper_found,
                "note": status,
            })
        report["ok"] = True
        note("只读自检完成（未提交任何选课请求）")
    except CrawlError as exc:
        report["error"] = str(exc)
    except requests.RequestException as exc:
        report["error"] = f"网络异常：{exc}"
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    return report


def parse_hhmm(value):
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def window_wait_seconds(start_text, end_text, now=None):
    """返回距离时间窗口开启的秒数；在窗口内返回 0。只接受 HH:MM。"""
    start = parse_hhmm(start_text)
    end = parse_hhmm(end_text)
    if start is None or end is None or start == end:
        return 0
    now_dt = now or datetime.now()
    cur = now_dt.hour * 60 + now_dt.minute + now_dt.second / 60.0
    if start < end:
        if start <= cur < end:
            return 0
        delta = (start - cur) if cur < start else (1440 - cur + start)
    else:
        if cur >= start or cur < end:
            return 0
        delta = start - cur
    return max(1, int(delta * 60))


WAKE_LEAD_SECONDS = 60


def wake_wait_seconds(start_text, end_text, now=None, lead_seconds=WAKE_LEAD_SECONDS):
    """不在时间窗口内时，返回距离窗口开始前 lead_seconds 秒的休眠秒数。"""
    wait = window_wait_seconds(start_text, end_text, now)
    if wait <= 0:
        return 0
    return max(0, wait - lead_seconds)


def wake_clock_text(start_text, lead_seconds=WAKE_LEAD_SECONDS):
    """窗口开始前 lead_seconds 秒对应的唤醒时刻（HH:MM）。"""
    start = parse_hhmm(start_text)
    if start is None:
        return ""
    total = (start * 60 - lead_seconds) % 86400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}"


def format_duration(seconds):
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def build_groups(payload, raw_groups):
    """根据 /api/data 聚合结果校验课程组。返回 (groups, error)。"""
    if not isinstance(raw_groups, list) or not raw_groups:
        return None, "请至少选择一门目标课程"
    courses = {c["code"]: c for c in (payload or {}).get("courses") or []}
    groups = []
    seen_courses = set()
    for raw in raw_groups:
        if not isinstance(raw, dict):
            continue
        kch = str(raw.get("kch") or "").strip()
        course = courses.get(kch)
        if not course:
            return None, f"课程 {kch or '(空)'} 不在本地数据中"
        if kch in seen_courses:
            return None, f"课程「{course.get('name', kch)}」重复"
        raw_type = str(course.get("raw_type") or "")
        if raw_type not in CHANNELS:
            return None, f"「{course.get('name', kch)}」的选课类型「{raw_type or '未知'}」暂不支持"
        class_ids = raw.get("classes")
        if not isinstance(class_ids, list) or not class_ids:
            return None, f"课程「{course.get('name', kch)}」没有选择教学班"
        class_map = {cl["id"]: cl for cl in course.get("classes") or []}
        classes = []
        seen_ids = set()
        kcid = ""
        for cid in class_ids:
            cid = str(cid).strip()
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            cl = class_map.get(cid)
            if not cl:
                return None, f"教学班 {cid} 不属于课程「{course.get('name', kch)}」"
            cl_kcid = str(cl.get("kcid") or "").strip()
            if not cl_kcid:
                return None, f"教学班 {cid} 缺少课程 ID"
            if kcid and cl_kcid != kcid:
                return None, f"课程「{course.get('name', kch)}」的教学班课程 ID 不一致"
            kcid = kcid or cl_kcid
            classes.append({
                "id": cid,
                "section": str(cl.get("section") or ""),
                "teacher": str(cl.get("teacher") or ""),
                "sessions": copy.deepcopy(cl.get("sessions") or []),
                "status": "pending",
                "message": "",
            })
        if not classes:
            return None, f"课程「{course.get('name', kch)}」没有选择教学班"
        seen_courses.add(kch)
        groups.append({
            "kch": kch,
            "name": str(course.get("name") or kch),
            "type": raw_type,
            "kcid": kcid,
            "status": "pending",
            "winner": None,
            "message": "",
            "classes": classes,
        })
    if not groups:
        return None, "请至少选择一门目标课程"
    return groups, None


def _int_setting(raw, key, default, low, high):
    try:
        value = int(float(raw.get(key, default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def normalize_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    mode = raw.get("mode") if raw.get("mode") in ("scavenge", "monitor") else "scavenge"
    workers = _int_setting(raw, "max_workers", 8, 1, 32)
    cool_min = _int_setting(raw, "cool_min", 5, 1, 600)
    cool_max = _int_setting(raw, "cool_max", max(15, cool_min), 1, 600)
    if cool_max < cool_min:
        cool_max = cool_min
    start = str(raw.get("schedule_start") or "09:00").strip()
    end = str(raw.get("schedule_end") or "22:00").strip()
    if parse_hhmm(start) is None:
        start = "09:00"
    if parse_hhmm(end) is None:
        end = "22:00"
    overrides = {}
    raw_overrides = raw.get("oper_overrides")
    if isinstance(raw_overrides, dict):
        for key, value in raw_overrides.items():
            if key not in CHANNELS:
                continue
            value = str(value or "").strip()
            if OPER_PATH_RE.fullmatch(value):
                overrides[key] = value
    return {
        "mode": mode,
        "batch_id": str(raw.get("batch_id") or "").strip(),
        "max_workers": workers,
        "cool_min": cool_min,
        "cool_max": cool_max,
        "schedule_start": start,
        "schedule_end": end,
        "oper_overrides": overrides,
    }


def sessions_overlap(sessions_a, sessions_b):
    """两个教学班是否存在周次、星期、节次都相交的时段。"""
    for a in sessions_a or []:
        for b in sessions_b or []:
            if a.get("day") != b.get("day"):
                continue
            if a.get("start", 0) > b.get("end", 0) or b.get("start", 0) > a.get("end", 0):
                continue
            if set(a.get("weeks") or []) & set(b.get("weeks") or []):
                return True
    return False


def monitor_new_batch(auth, stop_event, log, known_ids=None, interval=10.0):
    """轮询 xklc_list，直到出现初始集合之外的新批次 ID。"""
    known = set(known_ids or [])
    first = True
    while not stop_event.is_set():
        try:
            resp = auth.get(BATCH_LIST_URL)
            ids = extract_batch_ids(resp.text)
        except requests.RequestException as exc:
            log(f"批次监控网络异常：{type(exc).__name__}")
            if stop_event.wait(5):
                break
            continue
        if first:
            known.update(ids)
            first = False
            if ids:
                log(f"已记录当前 {len(ids)} 个批次，等待新批次开放…")
            else:
                log("当前暂无选课批次，等待开放…")
        else:
            new_ids = [bid for bid in ids if bid not in known]
            if new_ids:
                return new_ids[0]
        if stop_event.wait(interval):
            break
    return None


def idle_snapshot():
    return {
        "running": False,
        "phase": "idle",
        "message": "尚未开始",
        "mode": "",
        "batch_id": "",
        "started_at": None,
        "finished_at": None,
        "elapsed": None,
        "success_count": 0,
        "total": 0,
        "groups": [],
        "logs": [],
    }


class SelectionRunner:
    """后台抢课任务。外部只需 start()/stop()/snapshot()/running。"""

    BATCH_POLL_INTERVAL = 5.0

    def __init__(self, username, password, groups, settings):
        self._username = username
        self._password = password
        self._groups = copy.deepcopy(groups)
        self._settings = settings
        self._lock = RLock()
        self._stop_event = Event()
        self._logs = deque(maxlen=500)
        self._thread = None
        self._done_flags = [False] * len(self._groups)
        self._state = {
            "running": False,
            "phase": "idle",
            "message": "",
            "mode": settings["mode"],
            "batch_id": settings.get("batch_id") or "",
            "started_at": None,
            "finished_at": None,
            "elapsed": None,
            "success_count": 0,
            "total": len(self._groups),
            "groups": self._groups,
            "logs": [],
        }

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        with self._lock:
            if self.running:
                raise RuntimeError("任务已在运行")
            self._stop_event.clear()
            self._logs.clear()
            for group in self._groups:
                group["status"] = "pending"
                group["winner"] = None
                group["message"] = ""
                for clazz in group["classes"]:
                    clazz["status"] = "pending"
                    clazz["message"] = ""
            self._done_flags = [False] * len(self._groups)
            self._state.update(
                running=True,
                phase="login",
                message="正在登录…",
                batch_id=self._settings.get("batch_id") or "",
                started_at=time(),
                finished_at=None,
                elapsed=None,
                success_count=0,
                total=len(self._groups),
            )
        self._thread = Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    def snapshot(self):
        with self._lock:
            state = copy.deepcopy(self._state)
            state["logs"] = list(self._logs)
            state["running"] = self.running
            return state

    def _log(self, text):
        with self._lock:
            self._logs.append({
                "time": datetime.now().strftime("%H:%M:%S"),
                "text": str(text),
            })

    def _set(self, **kwargs):
        with self._lock:
            self._state.update(kwargs)

    def _success_count(self):
        with self._lock:
            return self._state["success_count"]

    def _window_wait_message(self, wake_wait):
        start = self._settings["schedule_start"]
        end = self._settings["schedule_end"]
        wake_time = wake_clock_text(start)
        return (
            f"不在选课时间窗口（{start}–{end}），休眠中，"
            f"将在 {wake_time} 自动唤醒（约 {format_duration(wake_wait)}）"
        )

    def _sleep_until_wake(self):
        """窗口外休眠到开始前 1 分钟；返回是否进行了休眠。"""
        lead_wait = wake_wait_seconds(
            self._settings["schedule_start"], self._settings["schedule_end"]
        )
        if lead_wait <= 0:
            return False
        message = self._window_wait_message(lead_wait)
        self._set(phase="waiting", message=message)
        self._log(f"🌙 {message}")
        if self._stop_event.wait(lead_wait):
            raise _Stopped()
        wake_time = wake_clock_text(self._settings["schedule_start"])
        self._log(f"⏰ 已提前唤醒（{wake_time}），开始准备选课…")
        return True

    def _run(self):
        started = time()
        try:
            # 不在选课时段内：先休眠到开始前 1 分钟再登录
            self._sleep_until_wake()
            if self._stop_event.is_set():
                raise _Stopped()

            auth = Auth()
            auth.login(self._username, self._password)
            if self._stop_event.is_set():
                raise _Stopped()

            mode = self._settings["mode"]
            batch_id = self._settings.get("batch_id") or ""
            if mode == "monitor":
                self._set(phase="monitoring", message="正在监控选课批次…")
                batch_id = monitor_new_batch(
                    auth,
                    self._stop_event,
                    self._log,
                    known_ids=[batch_id] if batch_id else None,
                )
                if not batch_id:
                    raise _Stopped()
                self._set(batch_id=batch_id)
                self._log(f"发现新选课批次：{batch_id}")
            else:
                if not batch_id:
                    self._log("未指定批次 ID，正在等待选课批次开放…")
                    while not self._stop_event.is_set():
                        try:
                            resp = auth.get(BATCH_LIST_URL)
                            ids = extract_batch_ids(resp.text)
                            batch_id = ids[0] if ids else ""
                        except requests.RequestException as exc:
                            self._log(f"获取选课批次失败，稍后重试：{type(exc).__name__}")
                            batch_id = ""
                        if batch_id:
                            break
                        self._set(phase="waiting", message="尚未获取到选课批次，等待批次开放…")
                        if self._stop_event.wait(self.BATCH_POLL_INTERVAL):
                            break
                    if not batch_id:
                        raise _Stopped()
                self._set(batch_id=batch_id)
                self._log(f"使用选课批次：{batch_id}")

            types = list(dict.fromkeys(group["type"] for group in self._groups))
            self._set(phase="entering", message="正在进入选课页面…")
            for course_type in types:
                enter_selection(auth, course_type, batch_id)

            round_num = 0
            while True:
                if self._stop_event.is_set():
                    break
                with self._lock:
                    pending = [
                        i for i, g in enumerate(self._groups)
                        if g["status"] == "pending"
                        and any(c.get("status") == "pending" for c in g["classes"])
                    ]
                if not pending:
                    break

                wait = window_wait_seconds(
                    self._settings["schedule_start"], self._settings["schedule_end"]
                )
                if wait > 0:
                    lead_wait = wake_wait_seconds(
                        self._settings["schedule_start"], self._settings["schedule_end"]
                    )
                    if lead_wait > 0:
                        message = self._window_wait_message(lead_wait)
                        self._set(phase="waiting", message=message)
                        self._log(f"🌙 {message}")
                        if self._stop_event.wait(lead_wait):
                            break
                        wake_time = wake_clock_text(self._settings["schedule_start"])
                        self._log(f"⏰ 已提前唤醒（{wake_time}），重新登录并准备下一时段选课…")
                        self._set(phase="login", message="已提前唤醒，正在重新登录…")
                        auth = self._relogin(batch_id)
                        wait = window_wait_seconds(
                            self._settings["schedule_start"], self._settings["schedule_end"]
                        )
                    if wait > 0:
                        self._set(
                            phase="waiting",
                            message=f"即将进入选课时间窗口，等待 {format_duration(wait)}",
                        )
                        if self._stop_event.wait(wait):
                            break
                    continue

                round_num += 1
                self._set(phase="running", message=f"第 {round_num} 轮提交中…")
                ok_before = self._success_count()
                expired = self._run_round(auth, pending)
                if self._stop_event.is_set():
                    break
                round_ok = self._success_count() - ok_before
                with self._lock:
                    remaining = sum(
                        1 for g in self._groups
                        if g["status"] == "pending"
                        and any(c.get("status") == "pending" for c in g["classes"])
                    )
                self._log(f"第 {round_num} 轮结束：本轮成功 {round_ok} 门，剩余 {remaining} 门")
                if remaining == 0:
                    break
                if expired:
                    self._log("会话已失效，正在重新登录…")
                    self._set(phase="login", message="会话已失效，正在重新登录…")
                    auth = self._relogin(batch_id)
                    continue
                delay = random.uniform(self._settings["cool_min"], self._settings["cool_max"])
                self._set(phase="cooldown", message=f"冷却 {delay:.1f} 秒后进入下一轮")
                if self._stop_event.wait(delay):
                    break

            with self._lock:
                success = self._state["success_count"]
                total = self._state["total"]
                failed = sum(1 for g in self._groups if g["status"] == "failed")
                removed = sum(1 for g in self._groups if g["status"] == "removed")
            if self._stop_event.is_set():
                self._set(phase="stopped", message=f"已停止：成功 {success}/{total} 门")
            else:
                message = f"任务完成：成功 {success}/{total} 门"
                if failed:
                    message += f"，{failed} 门通道失败"
                if removed:
                    message += f"，{removed} 门因重叠已移除"
                self._set(phase="done", message=message)
                self._log(message)
        except _Stopped:
            self._set(phase="stopped", message="已停止")
        except CrawlError as exc:
            self._set(phase="error", message=f"任务失败：{exc}")
            self._log(f"❌ {exc}")
        except Exception as exc:
            self._set(phase="error", message=f"任务异常：{type(exc).__name__}: {exc}")
            self._log(f"❌ 未预期异常：{type(exc).__name__}: {exc}")
        finally:
            self._set(running=False, finished_at=time(), elapsed=round(time() - started, 1))

    def _relogin(self, batch_id):
        last_error = None
        for attempt in range(1, 4):
            if self._stop_event.is_set():
                raise _Stopped()
            try:
                auth = Auth()
                auth.login(self._username, self._password)
                pending_types = list(dict.fromkeys(
                    g["type"] for g in self._groups if g["status"] == "pending"
                ))
                for course_type in pending_types:
                    enter_selection(auth, course_type, batch_id)
                self._log("已重新登录并恢复选课上下文")
                return auth
            except Exception as exc:
                last_error = exc
                self._log(f"重新登录失败（{attempt}/3）：{exc}")
                if self._stop_event.wait(5):
                    raise _Stopped() from exc
        raise CrawlError(f"重新登录失败：{last_error}")

    def _groups_overlap(self, gi, gj):
        if gi == gj:
            return False
        ga = self._groups[gi]
        gb = self._groups[gj]
        if ga["status"] != "pending" or gb["status"] != "pending":
            return False
        for ca in ga["classes"]:
            if ca.get("status") != "pending":
                continue
            for cb in gb["classes"]:
                if cb.get("status") != "pending":
                    continue
                if sessions_overlap(ca.get("sessions"), cb.get("sessions")):
                    return True
        return False

    def _choose_wave(self, eligible):
        """按重叠关系分组，每轮同波次只选互不冲突的课程组并发提交。"""
        visited = set()
        wave = []
        for gi in eligible:
            if gi in visited:
                continue
            cluster = []
            stack = [gi]
            visited.add(gi)
            while stack:
                cur = stack.pop()
                cluster.append(cur)
                for other in eligible:
                    if other in visited:
                        continue
                    if self._groups_overlap(cur, other):
                        visited.add(other)
                        stack.append(other)
            cluster.sort()
            wave.append(cluster[0])
        return wave

    def _submit_batch(self, auth, wave, expired):
        tasks = []
        with self._lock:
            for gi in wave:
                group = self._groups[gi]
                if group["status"] != "pending":
                    continue
                for clazz in group["classes"]:
                    if clazz.get("status") == "pending":
                        tasks.append((gi, clazz))
        if not tasks:
            return
        workers = min(self._settings["max_workers"], len(tasks))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = [
                executor.submit(self._submit_one, auth, gi, clazz, expired)
                for gi, clazz in tasks
            ]
            for future in futures:
                try:
                    future.result()
                except Exception as exc:
                    self._log(f"提交线程异常：{type(exc).__name__}: {exc}")

    def _run_round(self, auth, pending):
        expired = Event()
        attempted = set()
        while not self._stop_event.is_set() and not expired.is_set():
            with self._lock:
                eligible = [
                    gi for gi in pending
                    if gi not in attempted
                    and self._groups[gi]["status"] == "pending"
                    and any(c.get("status") == "pending" for c in self._groups[gi]["classes"])
                ]
            if not eligible:
                break
            wave = self._choose_wave(eligible)
            if not wave:
                break
            attempted.update(wave)
            self._submit_batch(auth, wave, expired)
        return expired.is_set()

    def _remove_conflicting_targets(self, win_gi, win_clazz):
        """抢到某个教学班后，把其他课程组中与其时段重叠的教学班移出抢课列表。"""
        winning_group = self._groups[win_gi]
        win_sessions = win_clazz.get("sessions") or []
        for other_gi, other in enumerate(self._groups):
            if other_gi == win_gi or other["status"] != "pending":
                continue
            removed = 0
            for other_class in other["classes"]:
                if other_class.get("status") != "pending":
                    continue
                if sessions_overlap(win_sessions, other_class.get("sessions")):
                    other_class["status"] = "removed"
                    other_class["message"] = f"与已选上的「{winning_group['name']}」时间冲突，已自动移除"
                    removed += 1
            if not removed:
                continue
            remaining = [c for c in other["classes"] if c.get("status") == "pending"]
            if not remaining:
                other["status"] = "removed"
                other["message"] = f"与已选上的「{winning_group['name']}」时间冲突，已从抢课列表移除"
                self._done_flags[other_gi] = True
                self._log(
                    f"🗑 已从抢课列表移除「{other['name']}」（与已选上的「{winning_group['name']}」冲突）"
                )
            else:
                self._log(
                    f"🗑 已从「{other['name']}」移除 {removed} 个冲突教学班"
                )

    def _submit_one(self, auth, gi, clazz, expired):
        with self._lock:
            if self._done_flags[gi] or self._stop_event.is_set():
                return
            if clazz.get("status") != "pending":
                return
            group = self._groups[gi]
            override = self._settings.get("oper_overrides", {}).get(group["type"])
        result = submit_course(auth, group["type"], group["kcid"], clazz["id"], override)
        status = result.get("status")
        message = result.get("message", "")
        if status == "ok":
            with self._lock:
                if self._done_flags[gi] or clazz.get("status") != "pending":
                    return
                self._done_flags[gi] = True
                group["status"] = "success"
                group["winner"] = clazz["id"]
                group["message"] = message or "选课成功"
                clazz["status"] = "success"
                clazz["message"] = message or "选课成功"
                self._state["success_count"] += 1
                section = clazz.get("section") or ""
                if not section or "," in section:
                    section = ""
                label = section or clazz.get("teacher") or clazz["id"]
                self._log(
                    f"✅ 成功选上「{group['name']}」- {label}（{message or '选课成功'}）"
                )
                self._remove_conflicting_targets(gi, clazz)
            return
        if status == "session":
            expired.set()
            return
        if status == "channel":
            with self._lock:
                if not self._done_flags[gi]:
                    self._done_flags[gi] = True
                    group["status"] = "failed"
                    group["message"] = message
                    self._log(f"❌ 「{group['name']}」{message}")
            return
        with self._lock:
            if not self._done_flags[gi] and clazz.get("status") == "pending":
                clazz["message"] = message
