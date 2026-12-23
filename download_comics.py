#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Copyright 2026 download_comics contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
kxo.moe 漫画下载器（纯 Python 标准库实现，无第三方依赖）

用法示例:
    python3 download_comics.py "https://kxo.moe/c/52989.htm" --format epub --concurrency 2 --limit 1

特性:
    - 每次运行在终端输入密码（不显示、不保存）；非交互环境可从 stdin 读取一行密码
    - 登录邮箱通过 --email 或环境变量 KXO_EMAIL 提供，未提供时在终端提示输入
    - 并发数可调，最大限制为 2（--concurrency 1|2）
    - 选卷策略默认 auto：优先下载「卷」，卷未覆盖的后续内容再用「話」补齐，已被卷覆盖的话自动跳过
    - 流式下载 + 断点续传 + 自动重试，尽量跑满带宽
    - 下载完成自动校验完整性（EPUB/ZIP CRC、MOBI 文件头、字节数）
    - 通过状态清单跳过已下载且校验通过的卷，同一个文件不重复下载
    - 所有文件保存在以漫画名命名的文件夹内
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse

BASE_URL = "https://kxo.moe"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
KAPI = "KJS/1.0.3 Brower(1)"

FORMATS = {"epub": 2, "mobi": 1, "zip": 0}
FORMAT_EXT = {"epub": ".epub", "mobi": ".mobi", "zip": ".zip"}
SIZE_IDX = {"epub": 11, "mobi": 9, "zip": 8}

STATE_FILENAME = ".download_state.json"


class ApiError(Exception):
    pass


class DownloadError(Exception):
    pass


class IntegrityError(DownloadError):
    pass


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
class Reporter:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def _emit(self, text: str) -> None:
        with self._lock:
            print(text, flush=True)

    def info(self, msg: str) -> None:
        self._emit(f"{time.strftime('%H:%M:%S')} {msg}")

    def warn(self, msg: str) -> None:
        self._emit(f"{time.strftime('%H:%M:%S')} ⚠️  {msg}")

    def error(self, msg: str) -> None:
        self._emit(f"{time.strftime('%H:%M:%S')} ❌ {msg}")

    def progress(self, label: str, loaded: int, total: int | None, speed: float) -> None:
        if total:
            pct = loaded * 100.0 / total
            self._emit(
                f"   [{label}] {pct:5.1f}%  {loaded / 1048576:6.1f}/{total / 1048576:.1f}MB  "
                f"{speed / 1048576:5.1f}MB/s"
            )
        else:
            self._emit(f"   [{label}] {loaded / 1048576:6.1f}MB  {speed / 1048576:5.1f}MB/s")


# ---------------------------------------------------------------------------
# Cookie 管理
# ---------------------------------------------------------------------------
class CookieJar:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cookies: dict[tuple[str, str], str] = {}

    def update_from_headers(self, host: str, set_cookie_values: list[str]) -> None:
        with self._lock:
            for raw in set_cookie_values:
                parts = raw.split(";")
                if not parts or "=" not in parts[0]:
                    continue
                name, value = parts[0].split("=", 1)
                name, value = name.strip(), value.strip()
                domain = host.lower()
                for p in parts[1:]:
                    k, _, v = p.strip().partition("=")
                    if k.lower() == "domain" and v:
                        domain = v.lstrip(".").lower()
                self._cookies[(domain, name)] = value

    def header_for(self, host: str) -> str:
        host = host.lower()
        with self._lock:
            items = []
            for (domain, name), value in self._cookies.items():
                if host == domain or host.endswith("." + domain):
                    items.append(f"{name}={value}")
            return "; ".join(items)


# ---------------------------------------------------------------------------
# HTTP 客户端（API 请求）
# ---------------------------------------------------------------------------
class HttpClient:
    def __init__(self, jar: CookieJar) -> None:
        self.jar = jar
        self.ssl_ctx = ssl.create_default_context()

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | bytes | None = None,
        timeout: float = 30,
        max_redirects: int = 5,
    ) -> tuple[int, dict[str, str], bytes]:
        cur_url = url
        cur_method = method
        cur_data = data
        for _ in range(max_redirects + 1):
            parsed = urlparse(cur_url)
            host = parsed.hostname
            if not host:
                raise ApiError(f"无效 URL: {cur_url}")
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query

            h: dict[str, str] = {
                "User-Agent": UA,
                "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            if headers:
                h.update(headers)
            cookie = self.jar.header_for(host)
            if cookie:
                h["Cookie"] = cookie

            body: bytes | None = None
            if cur_data is not None:
                if isinstance(cur_data, dict):
                    body = urlencode(cur_data).encode("utf-8")
                    h.setdefault("Content-Type", "application/x-www-form-urlencoded")
                else:
                    body = cur_data
            if cur_method == "POST" and body is not None:
                h["Content-Length"] = str(len(body))

            if parsed.scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self.ssl_ctx)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            try:
                conn.request(cur_method, path, body=body, headers=h)
                resp = conn.getresponse()
                set_cookies = resp.headers.get_all("Set-Cookie") or []
                if set_cookies:
                    self.jar.update_from_headers(host, set_cookies)
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.getheader("Location")
                    resp.read()
                    if not loc:
                        raise ApiError(f"HTTP {resp.status} 缺少 Location")
                    cur_url = urljoin(cur_url, loc)
                    if resp.status == 303 or (resp.status in (301, 302) and cur_method == "POST"):
                        cur_method = "GET"
                        cur_data = None
                    continue
                raw = resp.read()
                return resp.status, dict(resp.getheaders()), raw
            finally:
                conn.close()
        raise ApiError("重定向次数过多")


# ---------------------------------------------------------------------------
# 密码输入（终端交互，不依赖 GUI）
# ---------------------------------------------------------------------------
def ask_password(email: str) -> str:
    """在终端读取密码；非交互环境可从 stdin 读取一行。"""
    if sys.stdin.isatty():
        try:
            pw = getpass.getpass(f"请输入 kxo.moe 账号 {email} 的登录密码（输入时不显示）: ")
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("\n已取消输入密码")
    else:
        line = sys.stdin.readline()
        if not line:
            raise SystemExit(
                "无法获取密码：当前不是交互终端，且 stdin 没有提供密码；"
                "请在终端中运行脚本，或通过管道传入一行密码"
            )
        pw = line.rstrip("\r\n")
    if not pw:
        raise SystemExit("密码不能为空")
    return pw


# ---------------------------------------------------------------------------
# kxo.moe 业务客户端
# ---------------------------------------------------------------------------
class KxoClient:
    def __init__(self, reporter: Reporter) -> None:
        self.reporter = reporter
        self.jar = CookieJar()
        self.http = HttpClient(self.jar)
        self.bookid: str = ""
        self.book_path: str = "/"
        self.book_url: str = ""
        self.hash: str = ""
        self.meta_name: str | None = None
        self.uin = ""
        self.ulevel = "0"
        self.is_vip = "0"
        self.iCanDown = "1"
        self.quota_now = "0"
        self.quota_used = "0"

    def kapi_headers(self, method: str = "GET") -> dict[str, str]:
        return {"X-KAPI-FROM": f"{KAPI} {method} {self.book_path}"}

    def login(self, email: str, password: str) -> None:
        # 先访问登录页，建立基础会话
        try:
            self.http.request("GET", f"{BASE_URL}/login.php", timeout=30)
        except Exception:
            pass
        # 站点前端使用 FormData（multipart/form-data）提交，这里保持一致
        boundary = "----WebKitFormBoundary" + secrets.token_hex(8)
        parts = []
        for key, value in (("email", email), ("passwd", password)):
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body_bytes = b"".join(parts)
        status, _, body = self.http.request(
            "POST",
            f"{BASE_URL}/login_act.php",
            data=body_bytes,
            headers={
                "X-KM-FROM": "KMOE/3.0.0(WEB) POST /login.php",
                "Origin": BASE_URL,
                "Referer": f"{BASE_URL}/login.php",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            timeout=30,
        )
        text = body.decode("utf-8", "replace").strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ApiError(f"登录响应异常: HTTP {status} {text[:200]}")
        if data.get("msgid") == "m100" or data.get("ret") == 0:
            return
        raise ApiError(f"登录失败: {data.get('msg') or text[:200]}")

    def load_book(self, book_url: str) -> None:
        m = re.search(r"/c/(\d+)\.htm", book_url) or re.search(r"(\d+)", book_url)
        if not m:
            raise SystemExit(f"无法从链接解析漫画 ID: {book_url}")
        self.bookid = m.group(1)
        self.book_path = f"/c/{self.bookid}.htm"
        self.book_url = f"{BASE_URL}{self.book_path}"
        status, _, body = self.http.request("GET", self.book_url, timeout=30)
        if status != 200:
            raise ApiError(f"获取漫画页面失败: HTTP {status}")
        html = body.decode("utf-8-sig", "replace")

        def jsvar(name: str, pattern: str = r'"([^"]*)"') -> str | None:
            mm = re.search(r"var\s+" + name + r"\s*=\s*" + pattern, html)
            return mm.group(1) if mm else None

        self.uin = jsvar("uin") or ""
        self.ulevel = jsvar("ulevel", r'parseInt\(\s*"([^"]*)"\s*\)') or "0"
        self.is_vip = jsvar("is_vip", r'parseInt\(\s*"([^"]*)"\s*\)') or "0"
        self.iCanDown = jsvar("iCanDown", r'parseInt\(\s*"([^"]*)"\s*\)') or "1"
        self.quota_now = jsvar("quota_now") or "0"
        self.quota_used = jsvar("quota_used") or "0"

        mhash = re.search(r'Kmoe\.book\(\s*dispBook\s*,\s*"([^"]+)"', html)
        if not mhash:
            raise ApiError("页面中未找到章节数据 hash（可能未登录成功）")
        self.hash = mhash.group(1)
        mname = re.search(r'<meta name="keywords" content="([^"]*)"', html)
        if mname:
            self.meta_name = mname.group(1).split(",")[0].strip() or None

        if not self.uin or self.uin == "0":
            raise ApiError("登录状态校验失败：页面未显示已登录（请检查账号密码）")

    def fetch_book_data(self) -> dict:
        status, _, body = self.http.request(
            "GET",
            f"{BASE_URL}/data_book.php?h={self.hash}",
            headers=self.kapi_headers(),
            timeout=30,
        )
        text = body.decode("utf-8-sig", "replace")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ApiError(f"章节数据响应异常: HTTP {status} {text[:200]}")
        if not data.get("voldata"):
            raise ApiError("章节数据为空（登录状态可能已失效）")
        return data

    def get_download_url(self, volid: int, fmt: str, line: int = 0) -> tuple[str, dict]:
        ftype = FORMATS[fmt]
        url = (
            f"{BASE_URL}/getdownurl.php?b={self.bookid}&v={volid}"
            f"&mobi={ftype}&vip={line}&speed=0&json=1"
        )
        status, _, body = self.http.request(
            "GET",
            url,
            headers={**self.kapi_headers(), "Referer": self.book_url},
            timeout=30,
        )
        text = body.decode("utf-8-sig", "replace").strip()
        if status == 403:
            raise ApiError("HTTP 403：登录状态失效或无权下载")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ApiError(f"获取下载地址失败: HTTP {status} {text[:200]}")
        if data.get("url"):
            return str(data["url"]), data
        msg = data.get("msg") or data.get("error") or text[:200]
        msgid = data.get("msgid") or ""
        raise ApiError(f"获取下载地址失败: {msg} {f'({msgid})' if msgid else ''}".strip())


# ---------------------------------------------------------------------------
# 文件校验
# ---------------------------------------------------------------------------
def verify_file(path: str | Path, fmt: str) -> tuple[bool, str]:
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return False, "文件不存在"
    if size <= 0:
        return False, "文件为空"
    if fmt == "epub":
        try:
            with zipfile.ZipFile(p) as z:
                bad = z.testzip()
                if bad is not None:
                    return False, f"ZIP CRC 校验失败: {bad}"
                if "mimetype" not in z.namelist():
                    return False, "缺少 mimetype 文件"
                if z.read("mimetype").strip() != b"application/epub+zip":
                    return False, "mimetype 内容不正确"
        except zipfile.BadZipFile as e:
            return False, f"不是有效的 ZIP/EPUB: {e}"
        except Exception as e:
            return False, f"EPUB 校验异常: {e}"
    elif fmt == "zip":
        try:
            with zipfile.ZipFile(p) as z:
                bad = z.testzip()
                if bad is not None:
                    return False, f"ZIP CRC 校验失败: {bad}"
        except zipfile.BadZipFile as e:
            return False, f"不是有效的 ZIP: {e}"
        except Exception as e:
            return False, f"ZIP 校验异常: {e}"
    elif fmt == "mobi":
        try:
            with open(p, "rb") as f:
                head = f.read(128)
        except OSError as e:
            return False, str(e)
        if b"BOOKMOBI" not in head:
            return False, "缺少 MOBI 文件头(BOOKMOBI)"
    return True, "OK"


def sha256_file(path: str | Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 流式下载（支持断点续传）
# ---------------------------------------------------------------------------
def _stream_once(
    http_client: HttpClient,
    url: str,
    part_path: str,
    timeout: float,
    reporter: Reporter,
    label: str,
) -> int:
    existing = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    base_headers = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "identity",
        "Referer": f"{BASE_URL}/",
    }
    if existing > 0:
        base_headers["Range"] = f"bytes={existing}-"

    cur_url = url
    resp = None
    conn = None
    for _ in range(6):
        parsed = urlparse(cur_url)
        host = parsed.hostname
        if not host:
            raise DownloadError(f"无效下载地址: {cur_url}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        h = dict(base_headers)
        h["Host"] = parsed.netloc
        cookie = http_client.jar.header_for(host)
        if cookie:
            h["Cookie"] = cookie
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=http_client.ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", path, headers=h)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.getheader("Location")
            resp.read()
            conn.close()
            if not loc:
                raise DownloadError(f"HTTP {resp.status} 缺少 Location")
            cur_url = urljoin(cur_url, loc)
            continue
        break
    if resp is None or conn is None:
        raise DownloadError("重定向次数过多")

    if resp.status == 416:
        cr = resp.getheader("Content-Range", "")
        m = re.search(r"/(\d+)", cr)
        total = int(m.group(1)) if m else None
        resp.read()
        conn.close()
        if total is not None and existing == total:
            return existing
        try:
            os.remove(part_path)
        except FileNotFoundError:
            pass
        return _stream_once(http_client, url, part_path, timeout, reporter, label)

    if resp.status not in (200, 206):
        snippet = resp.read(400).decode("utf-8", "replace").strip().replace("\n", " ")
        conn.close()
        raise DownloadError(f"HTTP {resp.status} {snippet[:200]}")

    total: int | None = None
    if resp.status == 206:
        cr = resp.getheader("Content-Range", "")
        m = re.search(r"/(\d+)\s*$", cr)
        if m:
            total = int(m.group(1))
        mode = "ab"
        start = existing
    else:
        cl = resp.getheader("Content-Length")
        if cl and cl.isdigit():
            total = int(cl)
        mode = "wb"
        start = 0
        existing = 0

    if reporter:
        if total:
            reporter.info(f"[{label}] 开始下载: {total / 1048576:.1f}MB" + ("（续传）" if start else ""))
        else:
            reporter.info(f"[{label}] 开始下载" + ("（续传）" if start else ""))

    loaded = start
    t0 = time.time()
    last_report = t0
    last_loaded = loaded
    with open(part_path, mode) as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            loaded += len(chunk)
            now = time.time()
            if reporter and now - last_report >= 1.5:
                speed = (loaded - last_loaded) / (now - last_report)
                reporter.progress(label, loaded, total, speed)
                last_report = now
                last_loaded = loaded
    conn.close()

    if total is not None and loaded != total:
        raise DownloadError(f"数据不完整: 收到 {loaded} 字节 / 期望 {total} 字节")
    elapsed = max(time.time() - t0, 0.001)
    if reporter:
        reporter.info(
            f"[{label}] 接收完成: {loaded / 1048576:.1f}MB, {elapsed:.1f}s, "
            f"平均 {(loaded - start) / elapsed / 1048576:.1f}MB/s"
        )
    return loaded


def download_with_retry(
    http_client: HttpClient,
    url: str,
    part_path: str,
    dest_path: str,
    fmt: str,
    retries: int,
    timeout: float,
    reporter: Reporter,
    label: str,
) -> int:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            size = _stream_once(http_client, url, part_path, timeout, reporter, label)
            ok, reason = verify_file(part_path, fmt)
            if not ok:
                raise IntegrityError(f"完整性校验失败: {reason}")
            os.replace(part_path, dest_path)
            return size
        except KeyboardInterrupt:
            raise
        except Exception as e:
            last_err = e
            if reporter:
                reporter.warn(f"[{label}] 第 {attempt}/{retries} 次尝试失败: {e}")
            if isinstance(e, IntegrityError):
                try:
                    os.remove(part_path)
                except FileNotFoundError:
                    pass
            if attempt < retries:
                time.sleep(min(1.5 * attempt, 5))
    raise DownloadError(f"下载失败（重试 {retries} 次）: {last_err}")


# ---------------------------------------------------------------------------
# 状态清单（去重 / 续传记录）
# ---------------------------------------------------------------------------
class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
                if isinstance(d, dict):
                    d.setdefault("volumes", {})
                    return d
        except (OSError, json.JSONDecodeError):
            pass
        return {"version": 1, "volumes": {}}

    def get(self, volid: int) -> dict:
        with self.lock:
            return dict(self.data.get("volumes", {}).get(str(volid), {}))

    def set(self, volid: int, info: dict) -> None:
        with self.lock:
            self.data.setdefault("volumes", {})[str(volid)] = info
            self._save_locked()

    def update_meta(self, **kwargs) -> None:
        with self.lock:
            self.data.update(kwargs)
            self._save_locked()

    def _save_locked(self) -> None:
        tmp = str(self.path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def sanitize_filename(name: str, fallback: str = "untitled") -> str:
    name = str(name).replace("\x00", "")
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if not name:
        name = fallback
    while len(name.encode("utf-8")) > 200:
        name = name[:-1]
    return name


def parse_volumes(voldata: list, fmt: str) -> list[dict]:
    size_idx = SIZE_IDX[fmt]
    vols: list[dict] = []
    for item in voldata:
        try:
            volid = int(item[0])
        except (TypeError, ValueError, IndexError):
            continue
        name = str(item[5]).strip() if len(item) > 5 and item[5] is not None else f"vol_{volid:03d}"
        try:
            size_mb = float(item[size_idx]) if len(item) > size_idx and item[size_idx] is not None else 0.0
        except (TypeError, ValueError):
            size_mb = 0.0
        try:
            pages = int(item[7]) if len(item) > 7 and item[7] is not None else 0
        except (TypeError, ValueError):
            pages = 0
        vols.append(
            {
                "volid": volid,
                "name": name,
                "size_mb": size_mb,
                "pages": pages,
                "type": str(item[3]) if len(item) > 3 else "",
                "complete": str(item[2]) if len(item) > 2 else "",
            }
        )
    return vols


def build_filenames(vols: list[dict], fmt: str) -> dict[int, str]:
    ext = FORMAT_EXT[fmt]
    used: set[str] = set()
    result: dict[int, str] = {}
    for vol in vols:
        base = sanitize_filename(vol["name"], fallback=f"vol_{vol['volid']:03d}")
        fn = base + ext
        if fn in used:
            fn = f"{base}_{vol['volid']}{ext}"
        used.add(fn)
        result[vol["volid"]] = fn
    return result


# ---------------------------------------------------------------------------
# 卷 / 话 选择策略
#   卷   = 单行本/合订本划分，一卷包含多话
#   話   = 杂志连载话划分，一话是最小连载单元
#   两者可能同时存在且内容重叠，默认优先下载卷，卷未覆盖的部分再补话
# ---------------------------------------------------------------------------
def is_chapter_vol(vol: dict) -> bool:
    vtype = str(vol.get("type", "")).strip()
    if vtype:
        return vtype in ("話", "话", "章", "連載", "连载")
    return str(vol.get("name", "")).strip().startswith(("話", "话"))


def _norm_title(text: str) -> str:
    text = re.sub(r"\s+", "", str(text))
    text = re.sub(r"[0-9０-９]+", "", text)
    text = re.sub(r"[-~～—－_·.、:：()（）\[\]【】]+", "", text)
    return text


def extract_chapter_title(name: str) -> str:
    """从话名提取标题，例如 '話 001-007 花都刺客1-7' -> '花都刺客'。"""
    n = str(name).strip()
    n = re.sub(r"^(話|话|章|chapter|ch)\s*", "", n, flags=re.I)
    n = re.sub(r"^[0-9０-９]+\s*[-~～—－至]\s*[0-9０-９]+\s*", "", n)
    n = re.sub(r"^[0-9０-９]+\s*", "", n)
    return _norm_title(n)


def extract_volume_title(name: str) -> str:
    """从卷名提取标题，例如 '卷 01 花都刺客' -> '花都刺客'。"""
    n = str(name).strip()
    n = re.sub(r"^(卷|單行本|单行本|volume|vol\.?)\s*", "", n, flags=re.I)
    n = re.sub(r"^第?\s*[0-9０-９]+\s*[卷冊册]?\s*", "", n)
    n = re.sub(r"^[0-9０-９]+\s*", "", n)
    return _norm_title(n)


def select_volumes(vols: list[dict], mode: str) -> tuple[list[dict], list[dict], str]:
    """按策略选择要下载的条目，返回 (选中, 被规则跳过, 策略说明)。"""
    volumes = [v for v in vols if not is_chapter_vol(v)]
    chapters = [v for v in vols if is_chapter_vol(v)]

    if mode == "all":
        return list(vols), [], "全部下载（卷 + 话）"
    if mode == "volume":
        return volumes, chapters, "仅下载卷"
    if mode == "chapter":
        return chapters, volumes, "仅下载话"

    # auto：优先卷，卷未覆盖的话补上
    if not volumes:
        return chapters, [], "该书只有话，下载全部话"
    if not chapters:
        return volumes, [], "该书只有卷，下载全部卷"

    # 只有当前格式可用的卷才算“已覆盖”；不可用的卷由对应的话补充
    cover_volumes = [v for v in volumes if v.get("size_mb", 0) > 0]
    vol_titles = [extract_volume_title(v["name"]) for v in cover_volumes]
    vol_titles = [t for t in vol_titles if t]
    covered_ids: set[int] = set()
    matched = 0
    for ch in chapters:
        ct = extract_chapter_title(ch["name"])
        if ct and vol_titles and any(ct == vt or ct in vt or vt in ct for vt in vol_titles):
            covered_ids.add(ch["volid"])
            matched += 1

    if matched == 0:
        # 标题无法对应时用页数累计对齐兜底：卷累计页数落在哪一话的累计范围内，就认为该话已被卷覆盖
        vol_pages = [max(v["pages"], 0) for v in cover_volumes]
        ch_pages = [max(c["pages"], 0) for c in chapters]
        if sum(vol_pages) > 0 and sum(ch_pages) > 0:
            ch_cum = []
            acc = 0
            for p in ch_pages:
                acc += p
                ch_cum.append(acc)
            vol_acc = 0
            for p in vol_pages:
                vol_acc += p
                for idx, cum in enumerate(ch_cum):
                    if chapters[idx]["volid"] in covered_ids:
                        continue
                    if vol_acc <= cum:
                        covered_ids.add(chapters[idx]["volid"])
                        break
        else:
            for ch in chapters[: len(cover_volumes)]:
                covered_ids.add(ch["volid"])

    selected = list(volumes)
    skipped: list[dict] = []
    for ch in chapters:
        if ch["volid"] in covered_ids:
            skipped.append(ch)
        else:
            selected.append(ch)
    desc = (
        f"优先卷，卷未覆盖时补话（卷 {len(volumes)} 个，"
        f"跳过被卷覆盖的话 {len(skipped)} 个，补话 {len(selected) - len(volumes)} 个）"
    )
    return selected, skipped, desc


def check_existing(
    vol: dict,
    fmt: str,
    comic_dir: Path,
    state: StateStore,
    expected_filename: str,
    reporter: Reporter,
) -> tuple[Path | None, dict]:
    st = state.get(vol["volid"])
    candidates: list[Path] = []
    if st.get("filename"):
        candidates.append(comic_dir / st["filename"])
    candidates.append(comic_dir / expected_filename)
    seen: set[Path] = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        if not path.is_file():
            continue
        if st.get("status") == "verified" and st.get("size") and path.stat().st_size != st["size"]:
            continue
        ok, reason = verify_file(path, fmt)
        if not ok:
            reporter.warn(f"[{vol['name']}] 现有文件校验未通过（{reason}），将重新下载: {path.name}")
            return None, {}
        if st.get("sha256") and sha256_file(path) != st["sha256"]:
            reporter.warn(f"[{vol['name']}] 现有文件哈希与记录不一致，将重新下载: {path.name}")
            return None, {}
        return path, st
    return None, {}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="kxo.moe 漫画下载器（并发<=2、自动校验完整性、已下载文件不重复下载）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("url", help="漫画页面链接，例如 https://kxo.moe/c/52989.htm")
    parser.add_argument(
        "--email",
        default=os.environ.get("KXO_EMAIL", ""),
        help="登录邮箱（默认读取环境变量 KXO_EMAIL；未提供时运行中提示输入）",
    )
    parser.add_argument("--format", choices=["epub", "mobi", "zip"], default="epub", help="下载格式")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=2,
        help="最大并发下载数，范围 1~2（最大限制为 2）",
    )
    parser.add_argument("--limit", type=int, default=0, help="只下载前 N 项（0 表示全部）")
    parser.add_argument("--vols", default="", help="只下载指定卷 ID，逗号分隔，例如 1,2,3")
    parser.add_argument(
        "--select",
        choices=["auto", "volume", "chapter", "all"],
        default="auto",
        help="选卷策略：auto=优先卷、卷未覆盖时补话；volume=只下卷；chapter=只下话；all=全部",
    )
    parser.add_argument("--out", default=".", help="输出根目录，漫画文件夹将创建在该目录下")
    parser.add_argument("--line", type=int, choices=[0, 1], default=0, help="下载线路：0=线路1，1=线路2")
    parser.add_argument("--retries", type=int, default=3, help="单卷下载失败重试次数")
    parser.add_argument("--timeout", type=float, default=60, help="网络超时秒数")
    parser.add_argument("--list", action="store_true", help="只列出卷信息，不下载")
    parser.add_argument("--verify-only", action="store_true", help="只校验已下载文件，不下载")
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 2:
        parser.error("--concurrency 必须在 1~2 之间（最大并发限制为 2）")
    if args.retries < 1:
        parser.error("--retries 必须 >= 1")
    return args


def main() -> int:
    args = parse_args()
    reporter = Reporter()

    try:
        email = args.email.strip()
        if not email and sys.stdin.isatty():
            try:
                email = input("请输入 kxo.moe 登录邮箱: ").strip()
            except (EOFError, KeyboardInterrupt):
                raise SystemExit("\n已取消输入邮箱")
        if not email:
            raise SystemExit(
                "未提供登录邮箱：请使用 --email 或设置环境变量 KXO_EMAIL"
            )
        password = ask_password(email)
        client = KxoClient(reporter)
        reporter.info(f"正在登录账号 {email} ...")
        client.login(email, password)
        del password
        reporter.info("登录成功")

        client.load_book(args.url)
        reporter.info(
            f"账号状态: 等级 Lv{client.ulevel}, VIP={client.is_vip}, "
            f"剩余额度={client.quota_now}MB, 已用额度={client.quota_used}MB"
        )
        if int(client.iCanDown or "0") <= 0:
            raise ApiError("该账号需要先完成手机验证后才能下载（页面提示 iCanDown=0）")

        data = client.fetch_book_data()
        bookname = str(data.get("bookname") or client.meta_name or f"comic_{client.bookid}").strip()
        all_vols = parse_volumes(data["voldata"], args.format)
        if not all_vols:
            raise ApiError("没有解析到任何卷")

        # 选卷：默认优先卷，卷未覆盖的部分补话
        if args.vols:
            wanted = {int(x) for x in args.vols.split(",") if x.strip().isdigit()}
            vols = [v for v in all_vols if v["volid"] in wanted]
            rule_skipped: list[dict] = []
            select_desc = f"手动指定 volid: {args.vols}"
        else:
            vols, rule_skipped, select_desc = select_volumes(all_vols, args.select)
        if args.limit and args.limit > 0:
            vols = vols[: args.limit]
        if not vols:
            raise ApiError("筛选后没有可处理的卷")

        filenames = build_filenames(vols, args.format)
        comic_dir = Path(args.out).expanduser().resolve() / sanitize_filename(bookname, f"comic_{client.bookid}")
        comic_dir.mkdir(parents=True, exist_ok=True)

        reporter.info(f"漫画: {bookname}（ID {client.bookid}）")
        reporter.info(f"选卷策略: {select_desc}")
        reporter.info(f"格式: {args.format} | 并发: {args.concurrency} | 本次计划: {len(vols)} 项")
        reporter.info(f"输出目录: {comic_dir}")

        if args.list:
            print()
            selected_ids = {v["volid"] for v in vols}
            rule_skipped_ids = {v["volid"] for v in rule_skipped}
            for i, v in enumerate(all_vols, 1):
                kind = "话" if is_chapter_vol(v) else "卷"
                if v["volid"] in selected_ids:
                    mark = "  ✔ 选中"
                elif v["volid"] in rule_skipped_ids:
                    mark = "  - 跳过(卷已覆盖)"
                else:
                    mark = "  - 未选"
                flag = "" if v["size_mb"] > 0 else " [文档制作中/不可用]"
                print(
                    f"{i:3d}. volid={v['volid']:<4} [{kind}] {v['name']}  "
                    f"{v['size_mb']:.0f}MB {v['pages']}页{flag}{mark}"
                )
            total_sel = sum(v["size_mb"] for v in vols if v["size_mb"] > 0)
            print(f"\n选卷策略: {select_desc}")
            print(f"本次计划下载: {len(vols)} 项，标称合计 {total_sel:.0f}MB")
            return 0

        state = StateStore(comic_dir / STATE_FILENAME)
        state.update_meta(bookid=client.bookid, bookname=bookname, format=args.format)

        # 预检查：已存在的文件直接跳过，不重复下载
        pending: list[dict] = []
        skipped: list[dict] = []
        unavailable: list[dict] = []
        for vol in vols:
            fn = filenames[vol["volid"]]
            if vol["size_mb"] <= 0:
                reporter.warn(f"[{vol['name']}] 该卷 {args.format} 文档制作中/不可用，跳过")
                unavailable.append(vol)
                continue
            existing_path, st = check_existing(vol, args.format, comic_dir, state, fn, reporter)
            if existing_path is not None:
                reporter.info(f"⏭️  [{vol['name']}] 已存在且校验通过，跳过: {existing_path.name}")
                if st.get("filename") != existing_path.name or st.get("status") != "verified":
                    size = existing_path.stat().st_size
                    state.set(
                        vol["volid"],
                        {
                            "volid": vol["volid"],
                            "name": vol["name"],
                            "format": args.format,
                            "filename": existing_path.name,
                            "size": size,
                            "sha256": sha256_file(existing_path),
                            "pages": vol["pages"],
                            "status": "verified",
                            "verified_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        },
                    )
                skipped.append({**vol, "filename": existing_path.name})
            else:
                pending.append(vol)

        if args.verify_only:
            ok_count = 0
            for vol in vols:
                fn = filenames[vol["volid"]]
                path = comic_dir / fn
                ok, reason = verify_file(path, args.format)
                print(f"{'✅' if ok else '❌'} {vol['name']} -> {fn}: {reason}")
                ok_count += int(ok)
            print(f"\n校验完成: {ok_count}/{len(vols)} 通过")
            return 0 if ok_count == len(vols) else 1

        results: list[dict] = []

        def worker(vol: dict) -> dict:
            fn = filenames[vol["volid"]]
            dest = comic_dir / fn
            part = str(comic_dir / (fn + ".part"))
            label = vol["name"][:24]
            t0 = time.time()
            try:
                url, meta = client.get_download_url(vol["volid"], args.format, args.line)
                size = download_with_retry(
                    client.http,
                    url,
                    part,
                    str(dest),
                    args.format,
                    args.retries,
                    args.timeout,
                    reporter,
                    label,
                )
                sha = sha256_file(dest)
                state.set(
                    vol["volid"],
                    {
                        "volid": vol["volid"],
                        "name": vol["name"],
                        "format": args.format,
                        "filename": fn,
                        "size": size,
                        "sha256": sha,
                        "pages": vol["pages"],
                        "status": "verified",
                        "verified_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "server_name": meta.get("name") if isinstance(meta, dict) else None,
                    },
                )
                elapsed = max(time.time() - t0, 0.001)
                reporter.info(
                    f"✅ [{label}] 下载完成: {fn} ({size / 1048576:.2f}MB, "
                    f"用时 {elapsed:.1f}s, 平均 {size / elapsed / 1048576:.1f}MB/s)，完整性校验通过"
                )
                return {"status": "ok", "vol": vol, "filename": fn, "size": size}
            except Exception as e:
                reporter.error(f"[{label}] 下载失败: {e}")
                return {"status": "fail", "vol": vol, "filename": fn, "error": str(e)}

        if pending:
            reporter.info(f"开始下载: 待下载 {len(pending)} 卷，已跳过 {len(skipped)} 卷")
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                futures = [pool.submit(worker, v) for v in pending]
                for fut in as_completed(futures):
                    results.append(fut.result())

        # 最终完整性校验
        print()
        print("=" * 60)
        print("最终完整性校验")
        print("=" * 60)
        verify_ok = 0
        verify_fail: list[str] = []
        for vol in vols:
            if vol in unavailable:
                continue
            fn = filenames[vol["volid"]]
            path = comic_dir / fn
            ok, reason = verify_file(path, args.format)
            if ok:
                verify_ok += 1
                print(f"✅ {vol['name']} ({path.stat().st_size / 1048576:.2f}MB) {reason}")
            else:
                verify_fail.append(f"{vol['name']}: {reason}")
                print(f"❌ {vol['name']} ({fn}): {reason}")

        downloaded = sum(1 for r in results if r["status"] == "ok")
        failed = [r for r in results if r["status"] == "fail"]
        print()
        print("=" * 60)
        print("下载汇总")
        print("=" * 60)
        print(f"漫画: {bookname}")
        print(f"目录: {comic_dir}")
        print(f"格式: {args.format}")
        print(
            f"计划: {len(vols)} 项 | 本次下载: {downloaded} | 跳过(已存在): {len(skipped)} | "
            f"不可用: {len(unavailable)} | 失败: {len(failed)}"
        )
        print(f"完整性校验: {verify_ok} 通过, {len(verify_fail)} 失败")
        if failed:
            print("失败列表:")
            for r in failed:
                print(f"  - {r['vol']['name']}: {r['error']}")
        if verify_fail:
            print("校验失败列表:")
            for item in verify_fail:
                print(f"  - {item}")

        if failed or verify_fail:
            return 1
        print("\n🎉 全部完成，所有文件完整性校验通过")
        return 0

    except ApiError as e:
        reporter.error(str(e))
        return 1
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
