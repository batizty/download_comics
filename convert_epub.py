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
kxo.moe 漫画 EPUB 转换工具（Python 3 标准库 + 图片旋转依赖 Pillow）

依赖:
    - 不旋转页面时只需要 Python 标准库
    - 旋转横置页需要 Pillow（推荐，见 requirements.txt）
    - 未安装 Pillow 时，会尝试系统自带的 sips（macOS）或 ImageMagick（magick/convert）

背景:
    网站下载的 EPUB 是 EPUB3 固定版式（fixed-layout），每一页是
    html/page-xxxxxx.html，里面再用 <img src="../image/xxx.jpg"> 引用图片。
    部分阅读器（如华为鸿蒙阅读）不兼容这种结构，导入后只显示封面，
    正文显示 html/page-xxxxxx.html。

功能:
    - 转换为兼容版 EPUB2（默认）：标准 EPUB 2.0.1，每页一个最简 XHTML，
      补全 toc.ncx，去掉固定版式与非标准属性，图片按 spine 顺序重新编号
    - 转换为 CBZ：按阅读顺序把图片打包成 .cbz，适合支持 CBZ 的漫画阅读器
    - 自动识别 kmoetag="rotate:1" 的横置页并顺时针旋转 90°（可用 --rotate none 关闭）
    - 转换完成后自动校验 ZIP、XML、页面/图片数量和图片尺寸
    - 输出文件名自动加后缀，方便识别：xxx_epub2.epub / xxx_cbz.cbz
    - 默认不会自动转换；只有手动运行本脚本时才会转换

用法示例:
    python3 convert_epub.py 大唐雙龍傳/001-005.epub
    python3 convert_epub.py 大唐雙龍傳 --to epub2
    python3 convert_epub.py 大唐雙龍傳 --to cbz
    python3 convert_epub.py 大唐雙龍傳/001-005.epub --to both --overwrite
"""

from __future__ import annotations

import argparse
import html as html_mod
import io
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

EPUB_MIMETYPE = b"application/epub+zip"
DEFAULT_EPUB_DIR = "兼容版"
DEFAULT_CBZ_DIR = "CBZ"
OUTPUT_DIR_NAMES = {DEFAULT_EPUB_DIR, DEFAULT_CBZ_DIR}

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

ATTR_RE = re.compile(
    r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))',
    re.S,
)


class ConvertError(Exception):
    pass


class VerifyError(ConvertError):
    pass


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
class Reporter:
    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def info(self, msg: str) -> None:
        print(msg, flush=True)

    def warn(self, msg: str) -> None:
        print(f"警告: {msg}", file=sys.stderr, flush=True)

    def detail(self, msg: str) -> None:
        if self.verbose:
            print(f"  {msg}", flush=True)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class ImageRef:
    src: str
    alt: str = ""
    rotation: int = 0


@dataclass
class Page:
    title: str
    source_href: str
    images: list[ImageRef]


@dataclass
class SourceBook:
    path: Path
    title: str
    creator: str
    language: str
    publisher: str
    date: str
    identifier: str
    rights: str
    page_progression: str
    pages: list[Page]
    cover_src: str | None
    warnings: list[str] = field(default_factory=list)


@dataclass
class ImageJob:
    src: str
    rotation: int
    out_name: str
    media_type: str
    alt: str
    page_index: int
    src_size: int = 0
    out_dims: tuple[int, int] | None = None


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def resolve_zip_path(base_dir: str, href: str) -> str:
    href = href.split("#", 1)[0].split("?", 1)[0]
    href = unquote(href)
    if href.startswith("/"):
        return posixpath.normpath(href.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, href))


def parse_attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in ATTR_RE.finditer(tag):
        name = m.group(1).lower()
        val = next((g for g in m.groups()[1:] if g is not None), "")
        attrs[name] = html_mod.unescape(val)
    return attrs


def parse_rotation(attrs: dict[str, str]) -> int:
    tag = attrs.get("kmoetag", "")
    m = re.search(r"rotate\s*:\s*(-?\d+)", tag)
    if not m:
        return 0
    try:
        return int(m.group(1)) % 4
    except ValueError:
        return 0


def image_dims(data: bytes) -> tuple[int, int] | None:
    """只读取文件头，返回 (width, height)。支持 JPEG / PNG / GIF。"""
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if marker == 0xDA:  # SOS，后面是压缩数据
                break
            if i + 2 > n:
                break
            seg_len = int.from_bytes(data[i : i + 2], "big")
            if seg_len < 2:
                break
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if i + 7 <= n:
                    h = int.from_bytes(data[i + 3 : i + 5], "big")
                    w = int.from_bytes(data[i + 5 : i + 7], "big")
                    return w, h
                break
            i += seg_len
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w = int.from_bytes(data[6:8], "little")
        h = int.from_bytes(data[8:10], "little")
        return w, h
    return None


def rotate_bytes(data: bytes, ext: str, turns: int) -> bytes:
    """按顺时针 turns * 90° 旋转图片。优先 Pillow，其次 sips / ImageMagick。"""
    turns %= 4
    if turns == 0:
        return data
    deg = turns * 90

    try:
        from PIL import Image  # type: ignore
    except ImportError:
        Image = None  # type: ignore

    if Image is not None:
        img = Image.open(io.BytesIO(data))
        img.load()
        if turns == 1:
            img = img.transpose(Image.Transpose.ROTATE_270)
        elif turns == 2:
            img = img.transpose(Image.Transpose.ROTATE_180)
        elif turns == 3:
            img = img.transpose(Image.Transpose.ROTATE_90)
        buf = io.BytesIO()
        if ext in (".jpg", ".jpeg"):
            img.save(buf, format="JPEG", quality=95, subsampling=0)
        elif ext == ".png":
            img.save(buf, format="PNG")
        else:
            raise ConvertError(f"不支持旋转的图片格式: {ext}")
        return buf.getvalue()

    if ext in (".jpg", ".jpeg"):
        fmt = "jpeg"
    elif ext == ".png":
        fmt = "png"
    else:
        raise ConvertError(f"不支持旋转的图片格式: {ext}")

    sips = shutil.which("sips")
    if sips:
        with tempfile.TemporaryDirectory(prefix="epub_rotate_") as td:
            src_path = Path(td) / f"in{ext}"
            dst_path = Path(td) / f"out{ext}"
            src_path.write_bytes(data)
            cmd = [sips, "-s", "format", fmt]
            if fmt == "jpeg":
                cmd += ["-s", "formatOptions", "95"]
            cmd += ["-r", str(deg), str(src_path), "--out", str(dst_path)]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                raise ConvertError(f"sips 旋转失败: {e.stderr.strip() or e}") from e
            if not dst_path.exists():
                raise ConvertError("sips 未生成旋转后的图片")
            return dst_path.read_bytes()

    # ImageMagick：magick（IM7）或 convert（IM6，Windows 上的 convert.exe 不是它）
    magick = shutil.which("magick")
    if not magick and sys.platform != "win32":
        magick = shutil.which("convert")
    if magick:
        with tempfile.TemporaryDirectory(prefix="epub_rotate_") as td:
            src_path = Path(td) / f"in{ext}"
            dst_path = Path(td) / f"out{ext}"
            src_path.write_bytes(data)
            cmd = [magick, str(src_path), "-rotate", str(deg)]
            if fmt == "jpeg":
                cmd += ["-quality", "95"]
            cmd += [str(dst_path)]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                raise ConvertError(f"ImageMagick 旋转失败: {e.stderr.strip() or e}") from e
            if not dst_path.exists():
                raise ConvertError("ImageMagick 未生成旋转后的图片")
            return dst_path.read_bytes()

    raise ConvertError(
        "需要旋转横置页面，但未找到 Pillow、sips（macOS）或 ImageMagick；"
        "请执行 pip install -r requirements.txt 安装 Pillow，"
        "或使用 --rotate none 关闭自动旋转"
    )


def human_size(n: int) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.2f} GB"
    if n >= 1024**2:
        return f"{n / 1024**2:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


# ---------------------------------------------------------------------------
# 解析源 EPUB
# ---------------------------------------------------------------------------
def read_source(path: Path, do_rotate: bool, rep: Reporter) -> SourceBook:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        raise ConvertError(f"无法打开 EPUB: {e}") from e

    with zf:
        names = set(zf.namelist())
        if "META-INF/container.xml" not in names:
            raise ConvertError("缺少 META-INF/container.xml")

        container = ET.fromstring(zf.read("META-INF/container.xml"))
        opf_path = None
        for el in container.iter():
            if local_name(el.tag) == "rootfile":
                opf_path = el.attrib.get("full-path")
                if opf_path:
                    break
        if not opf_path:
            raise ConvertError("container.xml 中找不到 rootfile")
        opf_path = posixpath.normpath(opf_path)
        if opf_path not in names:
            raise ConvertError(f"找不到 OPF 文件: {opf_path}")
        opf_dir = posixpath.dirname(opf_path)

        opf = ET.fromstring(zf.read(opf_path))
        meta_el = next((e for e in opf if local_name(e.tag) == "metadata"), None)

        title = creator = language = publisher = date = identifier = rights = ""
        cover_id = None
        for el in list(meta_el) if meta_el is not None else []:
            ln = local_name(el.tag)
            text = (el.text or "").strip()
            if ln == "title" and not title:
                title = text
            elif ln == "creator" and not creator:
                creator = text
            elif ln == "language" and not language:
                language = text
            elif ln == "publisher" and not publisher:
                publisher = text
            elif ln == "date" and not date:
                date = text
            elif ln == "identifier" and not identifier:
                identifier = text
            elif ln == "rights" and not rights:
                rights = text
            elif ln == "meta" and el.attrib.get("name") == "cover":
                cover_id = el.attrib.get("content")

        manifest: dict[str, dict[str, str]] = {}
        for el in opf.iter():
            if local_name(el.tag) != "item":
                continue
            iid = el.attrib.get("id")
            href = el.attrib.get("href")
            if not iid or not href:
                continue
            manifest[iid] = {
                "href": href,
                "media_type": el.attrib.get("media-type", ""),
                "properties": el.attrib.get("properties", ""),
            }

        spine_el = next((e for e in opf if local_name(e.tag) == "spine"), None)
        if spine_el is None:
            raise ConvertError("OPF 缺少 spine")
        page_progression = spine_el.attrib.get("page-progression-direction", "")
        itemrefs = [
            e.attrib.get("idref")
            for e in list(spine_el)
            if local_name(e.tag) == "itemref"
        ]
        if not itemrefs:
            raise ConvertError("OPF spine 为空")

        guide_cover_href = None
        guide_el = next((e for e in opf if local_name(e.tag) == "guide"), None)
        if guide_el is not None:
            for el in list(guide_el):
                if local_name(el.tag) == "reference" and el.attrib.get("type") == "cover":
                    guide_cover_href = el.attrib.get("href")
                    break

        cover_src = None
        if cover_id and cover_id in manifest:
            cover_src = resolve_zip_path(opf_dir, manifest[cover_id]["href"])
        if not cover_src:
            for item in manifest.values():
                if "cover-image" in item["properties"].split():
                    cover_src = resolve_zip_path(opf_dir, item["href"])
                    break
        if not cover_src and guide_cover_href:
            cover_src = resolve_zip_path(opf_dir, guide_cover_href)
            # guide 可能指向 cover.xhtml，再解析其中的 <img>
            if (
                cover_src in names
                and posixpath.splitext(cover_src)[1].lower() not in IMAGE_EXTS
            ):
                try:
                    guide_text = zf.read(cover_src).decode("utf-8", "ignore")
                    m = re.search(r'<img\b[^>]*src\s*=\s*["\']([^"\']+)["\']', guide_text, re.I | re.S)
                    if m:
                        cover_src = resolve_zip_path(posixpath.dirname(cover_src), m.group(1))
                except KeyError:
                    pass

        pages: list[Page] = []
        warnings: list[str] = []
        for idref in itemrefs:
            item = manifest.get(idref or "")
            if not item:
                warnings.append(f"spine 项 {idref} 不在 manifest 中，已跳过")
                continue
            href = resolve_zip_path(opf_dir, item["href"])
            ext = posixpath.splitext(href)[1].lower()
            if item["media_type"].lower().startswith("image/") or ext in IMAGE_EXTS:
                if href not in names:
                    raise ConvertError(f"图片不存在: {href}")
                pages.append(
                    Page(
                        title=f"第 {len(pages) + 1} 頁",
                        source_href=href,
                        images=[ImageRef(src=href)],
                    )
                )
                continue
            if href not in names:
                warnings.append(f"页面文件不存在: {href}，已跳过")
                continue

            raw = zf.read(href)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", "ignore")

            title_m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            page_title = ""
            if title_m:
                page_title = html_mod.unescape(
                    re.sub(r"<[^>]+>", "", title_m.group(1)).strip()
                )

            images: list[ImageRef] = []
            for tag in re.findall(r"<img\b[^>]*>", text, re.I | re.S):
                attrs = parse_attrs(tag)
                src = attrs.get("src", "").strip()
                if not src or src.startswith("data:"):
                    continue
                img_path = resolve_zip_path(posixpath.dirname(href), src)
                if img_path not in names:
                    raise ConvertError(f"{href} 引用的图片不存在: {src}")
                images.append(
                    ImageRef(
                        src=img_path,
                        alt=attrs.get("alt", ""),
                        rotation=parse_rotation(attrs) if do_rotate else 0,
                    )
                )
            if not images:
                warnings.append(f"页面没有图片: {href}，已跳过")
                continue
            pages.append(
                Page(
                    title=page_title or f"第 {len(pages) + 1} 頁",
                    source_href=href,
                    images=images,
                )
            )

        if not pages:
            raise ConvertError("没有找到任何图片页")

        if not cover_src or posixpath.splitext(cover_src)[1].lower() not in IMAGE_EXTS or cover_src not in names:
            cover_src = pages[0].images[0].src

        rep.detail(
            f"源 EPUB: {len(pages)} 页，{sum(len(p.images) for p in pages)} 张图，"
            f"阅读方向={page_progression or '默认'}"
        )
        return SourceBook(
            path=path,
            title=title,
            creator=creator,
            language=language,
            publisher=publisher,
            date=date,
            identifier=identifier,
            rights=rights,
            page_progression=page_progression,
            pages=pages,
            cover_src=cover_src,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# 图片任务
# ---------------------------------------------------------------------------
def build_image_jobs(book: SourceBook) -> tuple[list[ImageJob], list[list[int]]]:
    jobs: list[ImageJob] = []
    page_jobs: list[list[int]] = []
    for pi, page in enumerate(book.pages):
        idxs: list[int] = []
        for img in page.images:
            ext = posixpath.splitext(img.src)[1].lower()
            if ext == ".jpeg":
                ext = ".jpg"
            if ext not in MEDIA_TYPES:
                ext = ".jpg"
            out_name = f"{len(jobs) + 1:04d}{ext}"
            jobs.append(
                ImageJob(
                    src=img.src,
                    rotation=img.rotation % 4,
                    out_name=out_name,
                    media_type=MEDIA_TYPES.get(ext, "image/jpeg"),
                    alt=img.alt,
                    page_index=pi,
                )
            )
            idxs.append(len(jobs) - 1)
        page_jobs.append(idxs)
    return jobs, page_jobs


# ---------------------------------------------------------------------------
# EPUB2 生成
# ---------------------------------------------------------------------------
def build_container_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml" />
  </rootfiles>
</container>
"""


def build_css() -> str:
    return """@page { margin: 0; padding: 0; }
html, body { margin: 0; padding: 0; }
body { margin: 0; padding: 0; text-align: center; }
div.page { margin: 0; padding: 0; text-align: center; }
div.page img { display: block; margin: 0 auto; max-width: 100%; max-height: 100%; height: auto; }
"""


def build_page_xhtml(
    book: SourceBook,
    page_index: int,
    jobs: list[ImageJob],
    job_indexes: list[int],
) -> str:
    page = book.pages[page_index]
    title = page.title or f"第 {page_index + 1} 頁"
    lang = book.language or "zh-CN"
    img_lines = []
    for j in job_indexes:
        job = jobs[j]
        rel = f"../images/{job.out_name}"
        img_lines.append(
            f'    <img src={quoteattr(rel)} alt={quoteattr(page.title or title)} />'
        )
    imgs = "\n".join(img_lines)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang={quoteattr(lang)}>
<head>
  <meta http-equiv="Content-Type" content="application/xhtml+xml; charset=utf-8" />
  <title>{escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="../css/style.css" />
</head>
<body>
  <div class="page">
{imgs}
  </div>
</body>
</html>
"""


def build_opf(
    book: SourceBook,
    jobs: list[ImageJob],
    page_jobs: list[list[int]],
    out_stem: str,
) -> str:
    title = book.title or out_stem or "未命名漫画"
    lang = book.language or "zh-CN"
    identifier = book.identifier or str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{book.path.name}:{title}")
    )

    cover_job = 0
    for j, job in enumerate(jobs):
        if job.src == book.cover_src:
            cover_job = j
            break
    cover_page = 0
    for pi, idxs in enumerate(page_jobs):
        if cover_job in idxs:
            cover_page = pi
            break

    manifest_lines = [
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml" />',
        '    <item id="css" href="css/style.css" media-type="text/css" />',
    ]
    for pi in range(len(book.pages)):
        manifest_lines.append(
            f'    <item id="p{pi + 1:04d}" href="text/p{pi + 1:04d}.xhtml" '
            f'media-type="application/xhtml+xml" />'
        )
    for j, job in enumerate(jobs):
        item_id = "cover_img" if j == cover_job else f"img{j + 1:04d}"
        manifest_lines.append(
            f'    <item id="{item_id}" href="images/{job.out_name}" '
            f'media-type="{job.media_type}" />'
        )

    spine_attr = ' toc="ncx"'
    if book.page_progression:
        spine_attr += f" page-progression-direction={quoteattr(book.page_progression)}"
    spine_lines = [
        f'    <itemref idref="p{pi + 1:04d}" />' for pi in range(len(book.pages))
    ]

    meta_lines = [
        f'    <dc:identifier id="BookId">{escape(identifier)}</dc:identifier>',
        f"    <dc:title>{escape(title)}</dc:title>",
    ]
    if book.creator:
        meta_lines.append(
            f'    <dc:creator opf:role="aut">{escape(book.creator)}</dc:creator>'
        )
    meta_lines.append(f"    <dc:language>{escape(lang)}</dc:language>")
    if book.publisher:
        meta_lines.append(f"    <dc:publisher>{escape(book.publisher)}</dc:publisher>")
    if book.date:
        date_val = book.date.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", date_val):
            date_val = date_val[:10]
        meta_lines.append(f"    <dc:date>{escape(date_val)}</dc:date>")
    if book.rights:
        meta_lines.append(f"    <dc:rights>{escape(book.rights)}</dc:rights>")
    meta_lines.append('    <meta name="cover" content="cover_img" />')

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
{chr(10).join(meta_lines)}
  </metadata>
  <manifest>
{chr(10).join(manifest_lines)}
  </manifest>
  <spine{spine_attr}>
{chr(10).join(spine_lines)}
  </spine>
  <guide>
    <reference type="cover" title="封面" href="text/p{cover_page + 1:04d}.xhtml" />
  </guide>
</package>
"""


def build_ncx(book: SourceBook, out_stem: str) -> str:
    title = book.title or out_stem or "未命名漫画"
    lang = book.language or "zh-CN"
    identifier = book.identifier or str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{book.path.name}:{title}")
    )
    nav_lines = []
    for pi, page in enumerate(book.pages):
        nav_title = page.title or f"第 {pi + 1} 頁"
        nav_lines.append(
            f'    <navPoint id="navPoint-{pi + 1}" playOrder="{pi + 1}">\n'
            f"      <navLabel><text>{escape(nav_title)}</text></navLabel>\n"
            f'      <content src="text/p{pi + 1:04d}.xhtml" />\n'
            f"    </navPoint>"
        )
    author_line = (
        f"  <docAuthor><text>{escape(book.creator)}</text></docAuthor>\n"
        if book.creator
        else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang={quoteattr(lang)}>
  <head>
    <meta name="dtb:uid" content={quoteattr(identifier)} />
    <meta name="dtb:depth" content="1" />
    <meta name="dtb:totalPageCount" content="0" />
    <meta name="dtb:maxPageNumber" content="0" />
  </head>
  <docTitle><text>{escape(title)}</text></docTitle>
{author_line}  <navMap>
{chr(10).join(nav_lines)}
  </navMap>
</ncx>
"""


def write_epub_text_files(
    zf: zipfile.ZipFile,
    book: SourceBook,
    jobs: list[ImageJob],
    page_jobs: list[list[int]],
    out_stem: str,
) -> None:
    # mimetype 必须是 ZIP 的第一个文件，且不能压缩
    zf.writestr(
        zipfile.ZipInfo("mimetype"), EPUB_MIMETYPE, compress_type=zipfile.ZIP_STORED
    )
    zf.writestr("META-INF/container.xml", build_container_xml())
    zf.writestr("OEBPS/css/style.css", build_css())
    for pi, idxs in enumerate(page_jobs):
        zf.writestr(
            f"OEBPS/text/p{pi + 1:04d}.xhtml",
            build_page_xhtml(book, pi, jobs, idxs),
        )
    zf.writestr("OEBPS/content.opf", build_opf(book, jobs, page_jobs, out_stem))
    zf.writestr("OEBPS/toc.ncx", build_ncx(book, out_stem))


# ---------------------------------------------------------------------------
# 转换主流程
# ---------------------------------------------------------------------------
def convert_book(
    book: SourceBook,
    jobs: list[ImageJob],
    page_jobs: list[list[int]],
    outputs: dict[str, Path],
    rep: Reporter,
) -> None:
    epub_zip = None
    cbz_zip = None
    try:
        with zipfile.ZipFile(book.path) as src_zip:
            if "epub2" in outputs:
                epub_zip = zipfile.ZipFile(
                    outputs["epub2"],
                    "w",
                    compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True,
                )
                write_epub_text_files(
                    epub_zip, book, jobs, page_jobs, outputs["epub2"].stem
                )
            if "cbz" in outputs:
                cbz_zip = zipfile.ZipFile(
                    outputs["cbz"],
                    "w",
                    compression=zipfile.ZIP_STORED,
                    allowZip64=True,
                )

            for idx, job in enumerate(jobs, 1):
                src_data = src_zip.read(job.src)
                job.src_size = len(src_data)
                src_dims = image_dims(src_data)
                if job.rotation % 4:
                    ext = posixpath.splitext(job.src)[1].lower()
                    out_data = rotate_bytes(src_data, ext, job.rotation)
                else:
                    out_data = src_data
                if not out_data:
                    raise ConvertError(f"图片为空: {job.src}")
                out_dims = image_dims(out_data)
                if src_dims and out_dims:
                    if job.rotation % 4 in (1, 3):
                        expected = (src_dims[1], src_dims[0])
                    else:
                        expected = src_dims
                    if out_dims != expected:
                        raise ConvertError(
                            f"图片旋转后尺寸异常 {job.src}: "
                            f"{src_dims} -> {out_dims}，期望 {expected}"
                        )
                job.out_dims = out_dims
                if epub_zip is not None:
                    epub_zip.writestr(
                        f"OEBPS/images/{job.out_name}",
                        out_data,
                        compress_type=zipfile.ZIP_STORED,
                    )
                if cbz_zip is not None:
                    cbz_zip.writestr(job.out_name, out_data)
                rep.detail(f"图片 {idx}/{len(jobs)}: {job.out_name}")
    finally:
        if epub_zip is not None:
            epub_zip.close()
        if cbz_zip is not None:
            cbz_zip.close()


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def verify_epub2(
    path: Path,
    book: SourceBook,
    jobs: list[ImageJob],
    page_jobs: list[list[int]],
) -> dict[str, int]:
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise VerifyError(f"ZIP CRC 校验失败: {bad}")
        infos = zf.infolist()
        if not infos or infos[0].filename != "mimetype":
            raise VerifyError("mimetype 不是 ZIP 的第一个文件")
        if infos[0].compress_type != zipfile.ZIP_STORED:
            raise VerifyError("mimetype 未以 stored 方式保存")
        if zf.read("mimetype") != EPUB_MIMETYPE:
            raise VerifyError("mimetype 内容不正确")

        names = set(zf.namelist())
        for req in (
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/toc.ncx",
            "OEBPS/css/style.css",
        ):
            if req not in names:
                raise VerifyError(f"缺少 {req}")

        ET.fromstring(zf.read("META-INF/container.xml"))
        opf = ET.fromstring(zf.read("OEBPS/content.opf"))
        ncx = ET.fromstring(zf.read("OEBPS/toc.ncx"))

        spine_el = next((e for e in opf if local_name(e.tag) == "spine"), None)
        if spine_el is None:
            raise VerifyError("OPF 缺少 spine")
        itemrefs = [
            e.attrib.get("idref")
            for e in list(spine_el)
            if local_name(e.tag) == "itemref"
        ]
        if len(itemrefs) != len(book.pages):
            raise VerifyError(
                f"spine 页数不一致: 输出 {len(itemrefs)}，源 {len(book.pages)}"
            )

        manifest: dict[str, str] = {}
        for el in opf.iter():
            if local_name(el.tag) == "item":
                iid = el.attrib.get("id")
                href = el.attrib.get("href")
                if iid and href:
                    manifest[iid] = href

        for pi, idref in enumerate(itemrefs):
            href = manifest.get(idref or "")
            if not href:
                raise VerifyError(f"spine 项 {idref} 不在 manifest 中")
            page_path = posixpath.normpath(posixpath.join("OEBPS", href))
            if page_path not in names:
                raise VerifyError(f"缺少页面文件 {page_path}")
            page_root = ET.fromstring(zf.read(page_path))
            srcs = [
                el.attrib.get("src", "")
                for el in page_root.iter()
                if local_name(el.tag) == "img"
            ]
            expected = [f"../images/{jobs[j].out_name}" for j in page_jobs[pi]]
            if srcs != expected:
                raise VerifyError(
                    f"页面 {pi + 1} 图片引用不一致: {srcs} != {expected}"
                )
            for src in srcs:
                target = posixpath.normpath(
                    posixpath.join(posixpath.dirname(page_path), src)
                )
                if target not in names:
                    raise VerifyError(f"页面 {pi + 1} 引用的图片不存在: {src}")

        image_names = [n for n in names if n.startswith("OEBPS/images/")]
        if len(image_names) != len(jobs):
            raise VerifyError(
                f"图片数量不一致: 输出 {len(image_names)}，源 {len(jobs)}"
            )
        for job in jobs:
            img_path = f"OEBPS/images/{job.out_name}"
            if img_path not in names:
                raise VerifyError(f"缺少图片 {img_path}")
            data = zf.read(img_path)
            if not data:
                raise VerifyError(f"图片为空 {img_path}")
            if job.rotation % 4 == 0 and job.src_size and len(data) != job.src_size:
                raise VerifyError(f"未旋转图片大小异常 {img_path}")
            dims = image_dims(data)
            if job.out_dims and dims and dims != job.out_dims:
                raise VerifyError(
                    f"图片尺寸异常 {img_path}: {dims} != {job.out_dims}"
                )

        navpoints = [e for e in ncx.iter() if local_name(e.tag) == "navPoint"]
        if len(navpoints) != len(book.pages):
            raise VerifyError(
                f"NCX 目录项不一致: {len(navpoints)} != {len(book.pages)}"
            )

    return {
        "pages": len(book.pages),
        "images": len(jobs),
        "rotated": sum(1 for j in jobs if j.rotation % 4),
        "size": path.stat().st_size,
    }


def verify_cbz(path: Path, jobs: list[ImageJob]) -> dict[str, int]:
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise VerifyError(f"ZIP CRC 校验失败: {bad}")
        names = zf.namelist()
        expected = [j.out_name for j in jobs]
        if names != expected:
            raise VerifyError(
                f"CBZ 图片数量/顺序不一致: 输出 {len(names)}，期望 {len(expected)}"
            )
        for job in jobs:
            data = zf.read(job.out_name)
            if not data:
                raise VerifyError(f"图片为空 {job.out_name}")
            if job.rotation % 4 == 0 and job.src_size and len(data) != job.src_size:
                raise VerifyError(f"未旋转图片大小异常 {job.out_name}")
            dims = image_dims(data)
            if job.out_dims and dims and dims != job.out_dims:
                raise VerifyError(
                    f"图片尺寸异常 {job.out_name}: {dims} != {job.out_dims}"
                )
    return {
        "pages": len(jobs),
        "images": len(jobs),
        "rotated": sum(1 for j in jobs if j.rotation % 4),
        "size": path.stat().st_size,
    }


# ---------------------------------------------------------------------------
# 输入/输出路径
# ---------------------------------------------------------------------------
def collect_epubs(raw_paths: list[str]) -> list[Path]:
    result: list[Path] = []
    for raw in raw_paths:
        p = Path(raw).expanduser()
        if not p.exists():
            raise ConvertError(f"路径不存在: {p}")
        if p.is_dir():
            for ep in sorted(p.rglob("*.epub")):
                if any(part in OUTPUT_DIR_NAMES for part in ep.parts):
                    continue
                if ep.name.startswith("."):
                    continue
                result.append(ep)
        elif p.suffix.lower() == ".epub":
            result.append(p)
        else:
            raise ConvertError(f"不是 EPUB 文件: {p}")
    seen: set[Path] = set()
    unique: list[Path] = []
    for p in result:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            unique.append(p)
    return unique


def resolve_outputs(input_path: Path, to: str, out_dir: str | None) -> dict[str, Path]:
    formats = ["epub2", "cbz"] if to == "both" else [to]
    result: dict[str, Path] = {}
    if out_dir:
        base = Path(out_dir).expanduser()
        if "epub2" in formats:
            result["epub2"] = base / f"{input_path.stem}_epub2.epub"
        if "cbz" in formats:
            result["cbz"] = base / f"{input_path.stem}_cbz.cbz"
    else:
        book_dir = input_path.parent
        if "epub2" in formats:
            result["epub2"] = (
                book_dir / DEFAULT_EPUB_DIR / f"{input_path.stem}_epub2.epub"
            )
        if "cbz" in formats:
            result["cbz"] = book_dir / DEFAULT_CBZ_DIR / f"{input_path.stem}_cbz.cbz"
    return result


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把 kxo.moe 固定版式漫画 EPUB 转换为兼容版 EPUB2 / CBZ（手动运行，不自动转换）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python3 convert_epub.py 大唐雙龍傳/001-005.epub\n"
            "  python3 convert_epub.py 大唐雙龍傳\n"
            "  python3 convert_epub.py 大唐雙龍傳 --to cbz\n"
            "  python3 convert_epub.py 大唐雙龍傳 --to both --overwrite\n"
        ),
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help="EPUB 文件或包含 EPUB 的目录（可多个）",
    )
    parser.add_argument(
        "--to",
        choices=["epub2", "epub", "cbz", "both"],
        default="epub2",
        help="输出格式：epub2=兼容版 EPUB2（默认），cbz=图片压缩包，both=两种都生成",
    )
    parser.add_argument(
        "--out",
        help=(
            "统一输出目录（默认：EPUB2 输出到漫画目录/兼容版，CBZ 输出到漫画目录/CBZ；"
            "文件名自动为 xxx_epub2.epub / xxx_cbz.cbz）"
        ),
    )
    parser.add_argument(
        "--rotate",
        choices=["auto", "none"],
        default="auto",
        help="auto=按 kmoetag rotate:N 自动旋转横置页（默认），none=保持原图",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖已存在的输出文件（默认跳过已存在的文件）",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="输出更多细节",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    rep = Reporter(args.verbose)
    to = "epub2" if args.to == "epub" else args.to

    try:
        files = collect_epubs(args.paths)
    except ConvertError as e:
        rep.warn(str(e))
        return 1
    if not files:
        rep.warn("没有找到 EPUB 文件")
        return 1

    ok = skipped = failed = 0
    for idx, src_path in enumerate(files, 1):
        try:
            outputs = resolve_outputs(src_path, to, args.out)
            needed: dict[str, Path] = {}
            for fmt, out_path in outputs.items():
                if out_path.exists() and not args.overwrite:
                    rep.info(
                        f"[{idx}/{len(files)}] {src_path.name} -> 跳过（已存在 {out_path}）"
                    )
                else:
                    needed[fmt] = out_path
            if not needed:
                skipped += 1
                continue

            rep.info(f"[{idx}/{len(files)}] 转换 {src_path.name} ...")
            book = read_source(src_path, do_rotate=(args.rotate == "auto"), rep=rep)
            for w in book.warnings:
                rep.warn(f"{src_path.name}: {w}")
            jobs, page_jobs = build_image_jobs(book)
            if not jobs:
                raise ConvertError("没有图片可转换")

            for out_path in needed.values():
                out_path.parent.mkdir(parents=True, exist_ok=True)

            convert_book(book, jobs, page_jobs, needed, rep)

            for fmt, out_path in needed.items():
                if fmt == "epub2":
                    stats = verify_epub2(out_path, book, jobs, page_jobs)
                else:
                    stats = verify_cbz(out_path, jobs)
                rep.info(
                    f"  ✔ {out_path}  {human_size(stats['size'])}  "
                    f"({stats['pages']} 页 / {stats['images']} 图 / "
                    f"旋转 {stats['rotated']} 页) 校验通过"
                )
            ok += 1
        except Exception as e:  # noqa: BLE001 - 单个文件失败不影响其他文件
            failed += 1
            rep.warn(f"转换失败 {src_path}: {e}")
            if args.verbose:
                traceback.print_exc()

    rep.info(f"完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
