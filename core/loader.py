"""把爬虫输出的原始 JSON 转成主界面可直接使用的课程结构。

优先读取 data/选课数据_最新.json；如果文件缺失或损坏，自动回退到
data/archive/ 中最近一份可用备份。转换结果按文件 mtime 缓存。
"""

import json
import os
import re
import threading
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
LATEST_PATH = os.path.join(DATA_DIR, "选课数据_最新.json")
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
ARCHIVE_PREFIX = "选课数据_"

DAY_NAMES = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# (分组 key, 短标签, 完整标签)
TYPE_GROUPS = (
    ("plan", "本学期计划", "本学期计划选课"),
    ("cross", "跨专业", "跨专业 / 跨年级"),
    ("public", "公选课", "公选课选课"),
    ("lab", "实验课", "实验选课"),
    ("other", "其他", "其他选课类型"),
)
GROUP_LABELS = {key: label for key, label, _full in TYPE_GROUPS}
RAW_TO_GROUP = {
    "本学期计划选课": "plan",
    "专业内跨年级选课": "cross",
    "跨专业选课": "cross",
    "公选课选课": "public",
    "实验选课": "lab",
}

_LOCK = threading.Lock()
_CACHE = {"key": None, "payload": None}


def _candidates():
    """按优先级产出 (路径, 来源)：最新文件在前，归档从新到旧。"""
    yield LATEST_PATH, "latest"
    try:
        names = sorted(
            (n for n in os.listdir(ARCHIVE_DIR)
             if n.startswith(ARCHIVE_PREFIX) and n.endswith(".json")),
            reverse=True,
        )
    except OSError:
        names = []
    for name in names:
        yield os.path.join(ARCHIVE_DIR, name), "archive"


def _read_records(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list) or not data:
        raise ValueError("数据文件为空")
    return data


def _to_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _number(value, default=0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return int(number) if number.is_integer() else round(number, 1)


def parse_period(text):
    """'1-2' -> (1, 2)；'5' -> (5, 5)。"""
    match = re.match(r"\s*(\d+)\s*(?:[-–]\s*(\d+))?", str(text or ""))
    if not match:
        return 0, 0
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else start
    return start, end


def parse_weeks(value):
    """支持列表 ['2','3'] 或文本 '2-3,5-6,9-18周'，返回升序周次列表。"""
    weeks = set()
    if isinstance(value, (list, tuple)):
        for item in value:
            weeks.update(parse_weeks(item))
        return sorted(weeks)

    for part in re.split(r"[,，]", str(value or "")):
        part = part.strip().removesuffix("周").strip()
        if not part:
            continue
        match = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if 1 <= start <= end <= 20:
                weeks.update(range(start, end + 1))
            continue
        if part.isdigit() and 1 <= int(part) <= 20:
            weeks.add(int(part))
    return sorted(weeks)


def format_weeks(weeks):
    """[2,3,5,6,9,10] -> '第 2–3、5–6、9–10 周'。"""
    if not weeks:
        return ""
    ranges = []
    start = prev = weeks[0]
    for week in weeks[1:]:
        if week == prev + 1:
            prev = week
        else:
            ranges.append((start, prev))
            start = prev = week
    ranges.append((start, prev))
    text = "、".join(str(a) if a == b else f"{a}–{b}" for a, b in ranges)
    return f"第 {text} 周"


def _clean_text(value):
    text = str(value or "").replace("<br>", " / ").replace("<br/>", " / ").replace("&nbsp;", " ")
    return text.strip(" /").strip()


def _build_class(record, seen_ids):
    class_id = str(record.get("jx0404id") or "").strip()
    if not class_id or class_id in seen_ids:
        return None
    seen_ids.add(class_id)

    sessions = []
    rooms = []
    week_texts = []
    for item in record.get("kkapList") or []:
        day = _to_int(item.get("xq"))
        start, end = parse_period(item.get("skjcmc"))
        weeks = parse_weeks(item.get("skzcList") or item.get("kkzc"))
        if not (1 <= day <= 7) or not start or not end or not weeks:
            continue
        start = max(1, start)
        end = min(20, end)
        if start > end:
            continue
        sessions.append({"day": day, "start": start, "end": end, "weeks": weeks})
        room = str(item.get("jsmc") or "").strip()
        if room and room not in rooms:
            rooms.append(room)
        week_text = str(item.get("kkzc") or "").strip()
        if week_text and week_text not in week_texts:
            week_texts.append(week_text)

    if not rooms:
        room_text = _clean_text(record.get("skdd")) or "待定"
    else:
        room_text = " / ".join(rooms)

    if not sessions:
        time_text = "无固定时间"
        weeks_text = "无固定时间"
    else:
        labels = []
        for session in sessions:
            label = f"{DAY_NAMES[session['day']]} {session['start']}"
            if session["end"] > session["start"]:
                label += f"-{session['end']}"
            if label not in labels:
                labels.append(label)
        time_text = " · ".join(labels)
        if week_texts:
            weeks_text = " · ".join(w if w.endswith("周") else f"{w}周" for w in week_texts)
        else:
            weeks_text = format_weeks(sorted({w for s in sessions for w in s["weeks"]}))

    return {
        "id": class_id,
        "kcid": str(record.get("jx02id") or "").strip(),
        "section": str(record.get("ktmc") or record.get("fzmc") or "").strip(),
        "teacher": str(record.get("skls") or "").strip() or "未注明教师",
        "time": time_text,
        "room": room_text,
        "capacity": _to_int(record.get("pkrs")),
        "enrolled": _to_int(record.get("xkrs")),
        "weeksText": weeks_text,
        "sessions": sessions,
    }


def build_payload(records, source, mtime):
    courses_by_code = {}
    seen_ids = set()
    max_period = 12

    for record in records:
        code = str(record.get("kch") or "").strip()
        if not code:
            continue
        raw_type = str(record.get("_course_type") or "")
        group = RAW_TO_GROUP.get(raw_type, "other")

        course = courses_by_code.get(code)
        if course is None:
            course = {
                "code": code,
                "name": str(record.get("kcmc") or "").strip() or "未命名课程",
                "credits": _number(record.get("xf")),
                "nature": str(record.get("kcsxmc") or "").strip() or "未注明",
                "category": str(record.get("kcxzmc") or "").strip() or "未注明",
                "type": group,
                "raw_type": raw_type,
                "classes": [],
            }
            courses_by_code[code] = course

        clazz = _build_class(record, seen_ids)
        if clazz is None:
            continue
        course["classes"].append(clazz)
        for session in clazz["sessions"]:
            max_period = max(max_period, session["end"])

    courses = [c for c in courses_by_code.values() if c["classes"]]
    group_course_codes = {}
    for course in courses:
        group_course_codes.setdefault(course["type"], set()).add(course["code"])

    types = []
    for key, label, full in TYPE_GROUPS:
        count = len(group_course_codes.get(key, ()))
        if count:
            types.append({"key": key, "label": label, "full": full, "count": count})

    total_classes = sum(len(c["classes"]) for c in courses)
    semester = next((str(r.get("xnxq01id")) for r in records if r.get("xnxq01id")), "")
    return {
        "ok": True,
        "source": source,
        "semester": semester,
        "updated_at": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "total_courses": len(courses),
        "total_classes": total_classes,
        "max_period": min(20, max_period),
        "types": types,
        "courses": courses,
    }


def get_payload():
    """返回转换后的数据；没有任何可用文件时返回 None。结果按 mtime 缓存。"""
    with _LOCK:
        for path, source in _candidates():
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            key = (path, mtime)
            if _CACHE["key"] == key:
                return _CACHE["payload"]
            try:
                records = _read_records(path)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            payload = build_payload(records, source, mtime)
            payload["file"] = os.path.basename(path)
            _CACHE["key"] = key
            _CACHE["payload"] = payload
            return payload
        return None


def local_data_info():
    payload = get_payload()
    if not payload:
        return {"available": False}
    return {
        "available": True,
        "source": payload["source"],
        "file": payload["file"],
        "time_text": payload["updated_at"],
        "classes": payload["total_classes"],
        "courses": payload["total_courses"],
    }


def clear_cache():
    with _LOCK:
        _CACHE["key"] = None
        _CACHE["payload"] = None
