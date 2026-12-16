"""深圳技术大学教务系统只读爬虫。

参考 SZTU-Course-Selector-Self 的登录与抓取实现，仅保留课程列表的只读获取：
- 统一身份认证登录（DES 加密密码）
- 自动发现当前选课批次 ID
- 抓取 5 类选课入口的全部课程（含已满、冲突、限选）
- 按 jx0404id 去重，覆盖 data/选课数据_最新.json 并留档

本模块导入时无副作用，可被 Flask 后台线程直接调用。
"""

import base64
import getpass
import json
import os
import re
import shutil
import time
from datetime import datetime

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from Crypto.Cipher import DES
except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可读提示
    raise ImportError("缺少 pycryptodome，请先执行 pip install -r requirements.txt") from exc

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
LATEST_NAME = "选课数据_最新.json"
KEEP_ARCHIVES = 20

JWXT = "https://jwxt.sztu.edu.cn"
AUTH = "https://auth.sztu.edu.cn"
BATCH_LIST_URL = f"{JWXT}/jsxsd/xsxk/xklc_list"
BATCH_RE = re.compile(r"(?:jx0502zbid=|toxk\(['\"])([A-Fa-f0-9]{32})")
REQ_TIMEOUT = (5, 20)

# (接口, 选课类型标签, 是否需要遍历首字符)
COURSE_TYPES = (
    ("xsxkBxqjhxk", "本学期计划选课", False),
    ("xsxkKnjxk", "专业内跨年级选课", True),
    ("xsxkGgxxkxk", "公选课选课", False),
    ("xsxkSyxk", "实验选课", False),
    ("xsxkFawxk", "跨专业选课", True),
)
LOOP_QUERIES = [str(i) for i in range(10)] + [chr(i) for i in range(ord("a"), ord("z") + 1)]


class CrawlError(Exception):
    """爬取失败，message 直接展示给用户。"""


def _log(log, message):
    (log or print)(message)


class Auth:
    """教务系统登录会话。不做选课提交，只用于读取课程列表。"""

    def __init__(self):
        self.session = requests.Session()
        retry = Retry(total=3, connect=3, backoff_factor=0.1)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/97.0.4692.99 Safari/537.36"
            ),
            "Host": "auth.sztu.edu.cn",
            "Referer": f"{AUTH}/idp/authcenter/ActionAuthChain?entityId=jiaowu",
            "Origin": AUTH,
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-ch-ua": '" Not A;Brand";v="99", "Chromium";v="98", "Google Chrome";v="98"',
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        })
        self.ok = False

    def get(self, url, timeout=None):
        return self.session.get(url, timeout=timeout or REQ_TIMEOUT,
                                verify=False, allow_redirects=False)

    def post(self, url, data, timeout=None):
        return self.session.post(url, timeout=timeout or REQ_TIMEOUT,
                                 verify=False, allow_redirects=False, data=data)

    @staticmethod
    def encrypt_password(message, key="PassB01Il71"):
        """DES-ECB + PKCS5 填充，与教务系统前端保持一致。"""
        key1 = key.encode("utf-8")[:8]
        length = 8 - (len(message.encode("utf-8")) % 8)
        padded = message.encode("utf-8") + (chr(length) * length).encode("utf-8")
        encrypted = DES.new(key=key1, mode=DES.MODE_ECB).encrypt(padded)
        return base64.b64encode(encrypted).decode("utf-8")

    def _follow(self, resp, stage):
        location = resp.headers.get("Location")
        if not location:
            raise CrawlError(f"登录失败（{stage}）：未获得重定向地址")
        return self.get(location)

    def login(self, school_id, password):
        """完成 SSO 登录。失败抛 CrawlError；成功返回 True。"""
        try:
            self.session.headers["Host"] = "jwxt.sztu.edu.cn"
            resp = self.get(f"{JWXT}/")
            resp = self._follow(resp, "跳转统一认证")
            resp = self._follow(resp, "进入认证页")

            self.session.headers["Host"] = "auth.sztu.edu.cn"
            self.get(resp.headers["Location"])
            self.get(f"{AUTH}/idp/AuthnEngine")
            self.get(f"{AUTH}/idp/authcenter/ActionAuthChain?entityId=jiaowu")

            data = {
                "j_username": school_id,
                "j_password": self.encrypt_password(password),
                "j_checkcode": "验证码",
                "op": "login",
                "spAuthChainCode": "cc2fdbc3599b48a69d5c82a665256b6b",
            }
            resp = self.post(f"{AUTH}/idp/authcenter/ActionAuthChain", data=data)
            try:
                result = resp.json()
            except ValueError as exc:
                raise CrawlError("登录失败：认证服务器返回了非 JSON 响应") from exc
            if result.get("loginFailed") != "false":
                raise CrawlError("登录失败：学号或密码错误")

            resp = self.post(
                f"{AUTH}/idp/AuthnEngine?currentAuth="
                "urn_oasis_names_tc_SAML_2.0_ac_classes_BAMUsernamePassword",
                data=data,
            )
            resp = self._follow(resp, "SAML 认证")
            logon_url = resp.headers.get("Location")
            if not logon_url:
                raise CrawlError("登录失败：SAML 认证未返回落地地址")

            self.session.headers["Host"] = "jwxt.sztu.edu.cn"
            resp = self.get(logon_url)
            login_to_tk_url = resp.headers.get("Location")
            if not login_to_tk_url:
                raise CrawlError("登录失败：教务系统未返回登录地址")
            self.get(login_to_tk_url)
            self.get(f"{JWXT}/jsxsd/framework/xsMain.htmlx")

            self.ok = self.check_login()
            if not self.ok:
                raise CrawlError("登录失败：无法进入教务系统主页面")
            return True
        except CrawlError:
            raise
        except (KeyError, requests.RequestException) as exc:
            raise CrawlError(f"登录请求异常：{exc}") from exc

    def check_login(self):
        try:
            resp = self.get(f"{JWXT}/jsxsd/framework/xsMain.htmlx")
            return resp.status_code == 200
        except requests.RequestException:
            return False


def extract_batch_ids(html):
    """从 xklc_list 页面提取批次 ID，保持出现顺序并去重。"""
    seen = []
    for batch_id in BATCH_RE.findall(html or ""):
        if batch_id not in seen:
            seen.append(batch_id)
    return seen


def detect_batch_id(auth, log=None):
    resp = auth.get(BATCH_LIST_URL)
    ids = extract_batch_ids(resp.text)
    if not ids:
        raise CrawlError("未找到选课批次 ID：当前可能不在选课时间，或登录状态已失效")
    if len(ids) > 1:
        _log(log, f"ℹ️ 页面中有 {len(ids)} 个批次，使用第一个")
    return ids[0]


def _build_url(endpoint, batch_id, kcxx=""):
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
    if endpoint == "xsxkKnjxk":
        params["endJc"] = ""
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"{JWXT}/jsxsd/xsxkkc/{endpoint}?{query}"


def _datatable_payload():
    data = {
        "sEcho": 1,
        "iColumns": 15,
        "sColumns": "",
        "iDisplayStart": 0,
        "iDisplayLength": 10000,
        "mDataProp_0": "kch",
    }
    for i in range(1, 15):
        data[f"mDataProp_{i}"] = "test"
    return data


def _fetch_courses(auth, url, data, label, log):
    """请求一个列表接口，返回按 jx0404id 去重的课程记录。"""
    for attempt in range(1, 4):
        try:
            resp = auth.post(url, data=data)
            if "My JSP" in resp.text:
                _log(log, f"  ⚠️ {label}：接口返回占位页，跳过")
                return []
            try:
                result = resp.json()
            except ValueError:
                _log(log, f"  ❌ {label}：非 JSON 响应（第 {attempt} 次）")
                if attempt < 3:
                    time.sleep(2)
                continue

            courses = result.get("aaData")
            if courses is None:
                _log(log, f"  ⚠️ {label}：响应中没有 aaData")
                return []

            seen = set()
            unique = []
            for course in courses:
                jx_id = str(course.get("jx0404id") or "")
                if jx_id and jx_id not in seen:
                    seen.add(jx_id)
                    course["_course_type"] = label
                    unique.append(course)
            return unique
        except requests.RequestException as exc:
            _log(log, f"  ❌ {label}：请求错误（第 {attempt} 次）{exc}")
            if attempt < 3:
                time.sleep(3)
    return []


def save_results(courses):
    """写入最新文件并留档，返回保存信息。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    latest = os.path.join(DATA_DIR, LATEST_NAME)
    archive_name = f"选课数据_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    archive = os.path.join(ARCHIVE_DIR, archive_name)

    tmp = latest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(courses, f, ensure_ascii=False, indent=2)
    os.replace(tmp, latest)
    shutil.copyfile(latest, archive)

    olds = sorted(
        name for name in os.listdir(ARCHIVE_DIR)
        if name.startswith("选课数据_") and name.endswith(".json")
    )[:-KEEP_ARCHIVES]
    for name in olds:
        os.remove(os.path.join(ARCHIVE_DIR, name))

    return {
        "latest": latest,
        "archive": archive,
        "size": os.path.getsize(latest),
        "mtime": os.path.getmtime(latest),
        "pruned": len(olds),
    }


def crawl(username, password, log=None):
    """登录并抓取全部课程。返回 (courses, stats)。失败抛 CrawlError。"""
    if not username or not password:
        raise CrawlError("请填写学号和密码")

    auth = Auth()
    _log(log, "🔐 正在登录统一身份认证…")
    auth.login(username, password)
    _log(log, "✅ 登录成功")

    batch_id = detect_batch_id(auth, log)
    _log(log, f"🆔 选课批次：{batch_id}")
    auth.get(f"{JWXT}/jsxsd/xsxk/xsxk_index?jx0502zbid={batch_id}")

    payload = _datatable_payload()
    all_courses = []
    seen_ids = set()
    stats = {}

    for endpoint, label, needs_loop in COURSE_TYPES:
        _log(log, f"📥 抓取「{label}」" + ("（按首字符遍历）" if needs_loop else ""))
        raw = []
        if needs_loop:
            for query in LOOP_QUERIES:
                raw.extend(_fetch_courses(auth, _build_url(endpoint, batch_id, query), payload, label, log))
                time.sleep(0.1)
        else:
            raw = _fetch_courses(auth, _build_url(endpoint, batch_id), payload, label, log)

        added = 0
        for course in raw:
            jx_id = str(course.get("jx0404id") or "")
            if not jx_id or jx_id in seen_ids:
                continue
            seen_ids.add(jx_id)
            all_courses.append(course)
            added += 1
        stats[label] = added
        _log(log, f"  ✅ {label}：{added} 条教学班（累计 {len(all_courses)}）")
        time.sleep(0.5)

    if not all_courses:
        raise CrawlError("未抓取到任何课程，请确认当前账号与选课批次是否有效")

    saved = save_results(all_courses)
    _log(log, f"💾 已保存 {len(all_courses)} 条教学班（{saved['size'] / 1e6:.1f} MB）")
    return all_courses, stats


def main():
    username = os.environ.get("SZTU_USERNAME") or input("学号: ").strip()
    password = os.environ.get("SZTU_PASSWORD") or getpass.getpass("密码: ")
    courses, stats = crawl(username, password)
    print("\n抓取完成：")
    for label, count in stats.items():
        print(f"  {label}: {count}")
    print(f"  合计: {len(courses)} 条教学班")


if __name__ == "__main__":
    try:
        main()
    except CrawlError as exc:
        print(f"❌ {exc}")
        raise SystemExit(1)
