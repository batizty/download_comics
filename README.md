# 漫画下载与转换工具

从 kxo.moe 下载漫画 EPUB / MOBI / ZIP，并可选地把 EPUB 转成兼容版 EPUB2 或 CBZ。

## 文件说明

- `download_comics.py`：下载漫画（纯 Python 标准库，无需第三方依赖）
- `convert_epub.py`：把下载的 EPUB 转成兼容版 EPUB2 或 CBZ（手动运行）
- `requirements.txt`：转换脚本的可选依赖（Pillow，用于旋转横置图片）
- `LICENSE`：Apache License 2.0
- `.gitignore`：忽略下载产物、转换产物和 Python 缓存

## 环境与安装

要求：Python 3.9+，支持 macOS / Linux / Windows。

- `download_comics.py` 只用 Python 标准库，**不需要安装任何依赖**。
- `convert_epub.py` 在旋转横置页时需要 Pillow；推荐安装 `requirements.txt`：
  - 如果没有 Pillow，脚本会尝试使用 macOS 自带的 `sips` 或 ImageMagick（`magick` / `convert`）
  - 都没有时可以用 `--rotate none` 关闭旋转（但横置页会保持原方向）

安装依赖（推荐使用虚拟环境）：

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python3 -m pip install -r requirements.txt
```

如果不想用虚拟环境，也可以直接：

```bash
python3 -m pip install -r requirements.txt
```

---

## 一、下载漫画

进入项目目录（克隆或解压后的目录）：

```bash
cd download_comics
```

### 登录信息

- 登录邮箱通过 `--email` 或环境变量 `KXO_EMAIL` 提供；未提供时会在终端提示输入。
- 密码每次运行在终端输入，输入时不显示、不保存，不依赖图形弹窗。
- 非交互环境（脚本/管道）可以从 stdin 传入一行密码。

```bash
export KXO_EMAIL="you@example.com"

# 交互输入密码
python3 download_comics.py "https://kxo.moe/c/52989.htm"

# 或者指定邮箱
python3 download_comics.py "https://kxo.moe/c/52989.htm" --email "you@example.com"

# 非交互方式（密码不保存，注意不要写进历史文件）
printf '%s\n' "$KXO_PASSWORD" | python3 download_comics.py "https://kxo.moe/c/52989.htm"
```

### 常用命令

```bash
# 下载一整部漫画（默认：EPUB、并发 2、优先「卷」、下载全部选中项）
python3 download_comics.py "https://kxo.moe/c/52989.htm"

# 只查看会下载哪些卷，不实际下载
python3 download_comics.py "https://kxo.moe/c/52989.htm" --list

# 只下载前 5 项
python3 download_comics.py "https://kxo.moe/c/52989.htm" --limit 5

# 只下载指定 volid（可先用 --list 查看）
python3 download_comics.py "https://kxo.moe/c/52989.htm" --vols 1,2,3

# 只校验已下载文件，不下载
python3 download_comics.py "https://kxo.moe/c/52989.htm" --verify-only
```

### 批量下载多部漫画

脚本一次接收一个漫画链接；多部漫画用 shell 循环：

```bash
for url in \
  "https://kxo.moe/c/52989.htm" \
  "https://kxo.moe/c/18281.htm"
do
  python3 download_comics.py "$url" --format epub --concurrency 2
done
```

每次运行都会提示输入一次密码；每部漫画内部最多并发 2 个下载。

如果担心电脑休眠，可以在 macOS 上套一层 `caffeinate`：

```bash
caffeinate -i python3 -u download_comics.py "https://kxo.moe/c/52989.htm"
```

### 参数说明

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `url` | 必填 | 漫画页面链接，例如 `https://kxo.moe/c/52989.htm` |
| `--email` | 环境变量 `KXO_EMAIL` | 登录邮箱，未提供时提示输入 |
| `--format` | `epub` | 下载格式：`epub` / `mobi` / `zip` |
| `--concurrency` | `2` | 并发数，只允许 1~2 |
| `--limit` | `0` | 只下载前 N 项，0 表示全部 |
| `--vols` | 空 | 只下载指定 volid，逗号分隔 |
| `--select` | `auto` | `auto`=优先卷、卷未覆盖时补话；`volume`=只下卷；`chapter`=只下话；`all`=全部 |
| `--out` | `.` | 输出根目录，漫画文件夹建在该目录下 |
| `--line` | `0` | 下载线路：`0`=线路1，`1`=线路2 |
| `--retries` | `3` | 单卷下载失败重试次数 |
| `--timeout` | `60` | 网络超时秒数 |
| `--list` | - | 只列出卷信息，不下载 |
| `--verify-only` | - | 只校验已下载文件，不下载 |

### 卷 / 话 选择规则

网站有些漫画按「卷」划分，有些按「話」划分。默认 `--select auto`：

1. 优先下载「卷」；
2. 已经被卷覆盖的「話」自动跳过；
3. 卷没有覆盖到的后续内容，用对应的「話」补齐。

### 输出与断点续传

- 输出目录：`<out>/<漫画名>/`，例如 `大唐雙龍傳/001-005.epub`
- 状态文件：漫画目录下的 `.download_state.json`
- 临时文件：下载中的 `.part` 文件
- 已存在且校验通过的文件会自动跳过，不会重复下载
- 下载中断、锁屏打断后，重新运行同一条命令即可继续
- 下载完成后自动校验 ZIP / EPUB 完整性和文件大小

---

## 二、转换 EPUB（手动）

### 为什么需要转换

网站下载的 EPUB 是 **EPUB3 固定版式**，每页是 `html/page-xxxxxx.html`，里面再引用 `../image/xxx.jpg`。Apple Books 能正常打开，但华为鸿蒙阅读等软件可能只显示封面，正文显示 `html/page-xxxxxx.html`。

转换工具会生成标准、简单的版本，默认不会自动转换，需要手动运行。

### 常用命令

```bash
# 先转换一本，导入阅读器确认效果
python3 convert_epub.py 大唐雙龍傳/001-005.epub

# 转换整个漫画目录
python3 convert_epub.py 大唐雙龍傳

# 生成 CBZ（适合支持 CBZ 的漫画阅读器）
python3 convert_epub.py 大唐雙龍傳/001-005.epub --to cbz

# 同时生成 EPUB2 和 CBZ
python3 convert_epub.py 大唐雙龍傳 --to both

# 指定输出目录
python3 convert_epub.py 大唐雙龍傳 --out /path/to/output

# 覆盖已存在的转换结果（默认会跳过）
python3 convert_epub.py 大唐雙龍傳 --overwrite
```

### 输出命名

- EPUB2：`<漫画目录>/兼容版/<卷名>_epub2.epub`
- CBZ：`<漫画目录>/CBZ/<卷名>_cbz.cbz`
- 如果指定 `--out DIR`：`<卷名>_epub2.epub` / `<卷名>_cbz.cbz`

例如：

```text
大唐雙龍傳/兼容版/001-005_epub2.epub
大唐雙龍傳/CBZ/001-005_cbz.cbz
```

### 参数说明

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `paths` | 必填 | EPUB 文件或包含 EPUB 的目录，可多个 |
| `--to` | `epub2` | `epub2`=兼容版 EPUB2；`cbz`=图片压缩包；`both`=两种都生成 |
| `--out` | 见上 | 统一输出目录 |
| `--rotate` | `auto` | `auto`=自动旋转 `kmoetag="rotate:1"` 的横置页；`none`=保持原图 |
| `--overwrite` | - | 覆盖已存在的输出文件 |
| `--verbose` / `-v` | - | 输出更多细节 |

### 转换说明

- 自动把 `kmoetag="rotate:1"` 的横置图片顺时针旋转 90°
- 转换后自动校验：ZIP 完整性、XML 结构、页数、图片数量、图片尺寸
- 默认跳过已存在的输出文件，需要覆盖时加 `--overwrite`
- 原始 EPUB 不会被修改，转换结果放在单独目录

---

## 三、完整使用流程

```bash
cd download_comics
export KXO_EMAIL="you@example.com"

# 1. 下载整部漫画
python3 download_comics.py "https://kxo.moe/c/52989.htm"

# 2. 需要时校验
python3 download_comics.py "https://kxo.moe/c/52989.htm" --verify-only

# 3. 手动转换成兼容版 EPUB2
python3 convert_epub.py 大唐雙龍傳

# 4. 把 大唐雙龍傳/兼容版/ 下的 *_epub2.epub 导入阅读器
```

---

## 四、注意事项

- 密码每次运行在终端输入，不保存
- 并发数最大为 2
- 账号额度：脚本登录后会显示剩余/已用额度，额度不足会提示失败原因
- 不要删除 `.download_state.json`，否则会失去已下载校验记录
- 锁屏或网络中断后，重新运行原命令即可继续
- `.gitignore` 已忽略漫画、转换产物、状态文件、日志和虚拟环境，方便上传 GitHub

---

## License

本项目基于 [Apache License 2.0](LICENSE) 开源。
