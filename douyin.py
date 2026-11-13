"""抖音视频解析：分享链接 → 作品信息 → 音频下载。

抖音的内容接口（aweme/v1/web/aweme/detail）有风控：不带 cookie 时返回 200 但
body 是空的。cookie 不需要登录账号，但必须由真实浏览器现场生成——里面的
s_v_web_id 是前端 JS 算出来的，手工伪造的无效。

实测结论（决定了这里的架构）：
  1. cookie 生成一次后可以长期复用，而且**不绑 IP**——本地生成的 cookie 拿到
     服务器上照样能用。所以服务器不需要常驻浏览器，只在失效时刷新一次。
  2. 分享页 / 爬虫 UA 那条老路已经不通了：iesdouyin 的 _ROUTER_DATA 里不再有
     视频信息，Googlebot UA 也拿不到，只有 detail 接口可用。
  3. yt-dlp 自带的 Douyin extractor 不含签名（源码里还是 TODO），必须喂 cookie，
     否则报 "Fresh cookies are needed"。

playwright 只在刷新 cookie 时用得到，所以做成了惰性导入：没装 playwright 时，
读已有 cookie、调接口、下载这些功能照常可用。
"""
import os
import re
import threading
import time

import requests


def _get_env(name: str, default: str = "") -> str:
    """读取环境变量，优先 os.environ，其次仓库根目录 .env。

    与 video_to_note.py 的同名函数保持一致；本模块刻意不 import 它，
    以免与 video_to_note 的导入形成循环。
    """
    val = os.getenv(name, "")
    if val:
        return val
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env_path = os.path.join(repo_root, ".env")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{name}="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    return val or default


_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = _get_env("DATA_DIR", os.path.join(_THIS_DIR, "data"))

# cookie 文件路径：Netscape 格式，yt-dlp 直接吃，requests 侧自己解析
DOUYIN_COOKIES_FILE = _get_env("DOUYIN_COOKIES_FILE", os.path.join(_DATA_DIR, "douyin_cookies.txt"))

DOUYIN_HOME_URL = "https://www.douyin.com/"
DOUYIN_DETAIL_API = "https://www.douyin.com/aweme/v1/web/aweme/detail/"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

# 浏览器刷新 cookie 的等待上限：抖音要靠前端 JS 把 s_v_web_id 算出来写进 cookie，
# 页面 domcontentloaded 之后还要跑一会儿，所以是轮询等待而不是固定 sleep。
_BROWSER_WAIT_SEC = 25
_BROWSER_POLL_SEC = 0.5

_COOKIE_CACHE = {"mtime": 0.0, "cookies": {}}
# 必须是可重入锁：ensure_cookies 持锁期间会调用 load_cookies / save_cookies，
# 它们内部也要拿这把锁。用普通 Lock 会自己把自己锁死。
_COOKIE_LOCK = threading.RLock()


class DouyinError(Exception):
    """抖音解析相关的可读错误。"""


# ---------- 1. cookie 存取 ----------
def parse_cookie_text(text: str) -> dict:
    """把用户粘贴的 cookie 文本归一化成 dict。

    两种格式都认：
      - 浏览器 F12 里复制的请求头格式：`k=v; k2=v2`
      - Netscape cookie 文件格式：`domain\tTRUE\t/\tTRUE\texpires\tname\tvalue`
    """
    text = (text or "").strip()
    if not text:
        return {}
    cookies = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) >= 7:  # Netscape 格式
            cookies[parts[5].strip()] = parts[6].strip()
            continue
        for pair in line.split(";"):  # 请求头格式
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                cookies[k] = v
    return cookies


def to_netscape(cookies: dict, domain: str = ".douyin.com") -> str:
    """把 cookie dict 写成 Netscape 格式文本（yt-dlp / curl 消费）。"""
    expires = "1800000000"  # 固定远期时间戳，和 B站 cookie 的写法保持一致
    lines = ["# Netscape HTTP Cookie File", "# 由 video-note 生成"]
    for name, value in cookies.items():
        if not name or value is None:
            continue
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t{expires}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def save_cookies(cookies: dict) -> None:
    """写 cookie 文件（Netscape 格式），并刷新进程内缓存。"""
    path = DOUYIN_COOKIES_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(to_netscape(cookies))
    with _COOKIE_LOCK:
        _COOKIE_CACHE["cookies"] = dict(cookies)
        _COOKIE_CACHE["mtime"] = os.path.getmtime(path)


def load_cookies() -> dict:
    """读取 cookie（按文件 mtime 缓存，避免每个任务重复读盘）。"""
    path = DOUYIN_COOKIES_FILE
    if not os.path.exists(path):
        return {}
    mtime = os.path.getmtime(path)
    with _COOKIE_LOCK:
        if _COOKIE_CACHE["mtime"] == mtime and _COOKIE_CACHE["cookies"]:
            return dict(_COOKIE_CACHE["cookies"])
    try:
        with open(path, encoding="utf-8") as f:
            cookies = parse_cookie_text(f.read())
    except OSError:
        return {}
    with _COOKIE_LOCK:
        _COOKIE_CACHE["cookies"] = dict(cookies)
        _COOKIE_CACHE["mtime"] = mtime
    return cookies


def cookies_look_valid(cookies: dict = None) -> bool:
    """粗筛：cookie 里有没有风控认的那几个键。

    真正的有效性判断只能靠实际请求（见 fetch_aweme_detail），这里只是避免
    拿着一个空文件白跑一趟网络。
    """
    cookies = load_cookies() if cookies is None else cookies
    return bool(cookies.get("s_v_web_id") or cookies.get("ttwid"))


# ---------- 2. cookie 刷新（无头浏览器）----------
def refresh_cookies_via_browser() -> dict:
    """用无头 Chromium 打开抖音首页，取回浏览器生成的 cookie。

    只在这里 import playwright：没装也不影响其它功能，报错信息会明确指向
    「自动刷新不可用」。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise DouyinError("服务器未安装 playwright，无法自动刷新抖音 cookie，请在后台手动粘贴")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=[
                "--no-sandbox", "--disable-blink-features=AutomationControlled"])
            try:
                ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900},
                                          locale="zh-CN")
                # headless 的 navigator.webdriver 会被抖音识别，抹掉它
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
                page = ctx.new_page()
                page.goto(DOUYIN_HOME_URL, wait_until="domcontentloaded",
                          timeout=_BROWSER_WAIT_SEC * 1000)
                cookies = _wait_for_cookies(ctx)
            finally:
                browser.close()
    except DouyinError:
        raise
    except Exception as e:
        raise DouyinError(f"启动浏览器获取抖音 cookie 失败：{type(e).__name__}: {e}")

    if not cookies_look_valid(cookies):
        raise DouyinError("浏览器已打开但没拿到有效 cookie（可能触发风控），请到后台手动粘贴")
    return cookies


def _wait_for_cookies(ctx) -> dict:
    """轮询等页面把风控需要的 cookie 写出来。

    关键项齐了还要再等一拍：抖音是分批写 cookie 的，其中 s_v_web_id / ttwid 来得早，
    odin_tt、UIFID_TEMP 这些设备指纹晚一点。抢在它们之前返回会拿到一份残缺的 cookie，
    请求 detail 接口照样是空 body。
    """
    key_names = ("s_v_web_id", "ttwid", "odin_tt")
    deadline = time.time() + _BROWSER_WAIT_SEC
    cookies = {}
    while time.time() < deadline:
        cookies = {c["name"]: c["value"] for c in ctx.cookies()}
        if all(cookies.get(n) for n in key_names):
            time.sleep(1.0)  # 再等一拍，让其余 cookie 落定
            return {c["name"]: c["value"] for c in ctx.cookies()}
        time.sleep(_BROWSER_POLL_SEC)
    return cookies


def ensure_cookies(force: bool = False) -> dict:
    """拿到可用的 cookie：文件里有就直接用，否则刷新一次。

    加锁是为了避免多个并发任务同时拉起浏览器（内存和风控都受不了）。
    """
    if not force:
        cookies = load_cookies()
        if cookies_look_valid(cookies):
            return cookies
    with _COOKIE_LOCK:  # 注意：刷新期间持锁，并发的第二个调用进来时直接用刷好的结果
        if not force:
            cookies = load_cookies()
            if cookies_look_valid(cookies):
                return cookies
        cookies = refresh_cookies_via_browser()
        save_cookies(cookies)
        return cookies


# ---------- 3. 链接解析 ----------
def extract_url(text: str) -> str:
    """从分享文本里抠出 http(s) 链接。

    抖音的分享文本长这样（前后都是噪声）：
        3.58 复制打开抖音，看看【这很斯远的作品】一人崩盘… https://v.douyin.com/cpWl0XFsMFE/ :4pm 07/06 K@j.ca dAG:/
    所以这里按「合法 URL 字符」截断，避免把后面的 `:4pm` 之类粘进来。
    """
    m = re.search(r"https?://[-\w./?=&%#:+~@!$'()*,;]+", text or "")
    if not m:
        return ""
    # 尾部常见的标点/噪声再削一刀（URL 一般不会以这些结尾）
    return m.group(0).rstrip(".,;:)]}'\"、，。；：）】》」』")


def resolve_aweme_id(text: str) -> str:
    """从分享文本 / 短链 / 纯 ID 里解析出 aweme_id（19 位数字）。"""
    text = (text or "").strip()
    if not text:
        raise DouyinError("链接为空")

    # 已经是纯 ID（前端二次提交时传的就是它，省掉一次重定向请求）
    if re.fullmatch(r"\d{15,25}", text):
        return text

    if m := re.search(r"(?:video|note|share/video)/(\d{15,25})", text):
        return m.group(1)

    url = extract_url(text)
    if not url:
        raise DouyinError(f"没能从这段文本里找到抖音链接：{text[:60]}")
    try:
        r = requests.get(url, headers={"User-Agent": UA}, allow_redirects=True, timeout=20)
    except Exception as e:
        raise DouyinError(f"打开抖音短链失败：{e}")
    if m := re.search(r"(?:video|note|share/video)/(\d{15,25})", r.url):
        return m.group(1)
    if m := re.search(r"(\d{15,25})", r.url):
        return m.group(1)
    raise DouyinError(f"短链没跳转到作品页：{r.url[:100]}")


# ---------- 4. 作品信息（detail 接口）----------
def fetch_aweme_detail(aweme_id: str, cookies: dict = None) -> dict:
    """调 detail 接口取作品数据；返回 None 表示 cookie 失效或接口无响应。"""
    cookies = load_cookies() if cookies is None else cookies
    params = {
        "aweme_id": aweme_id,
        "device_platform": "webapp",
        "aid": "6383",
        "channel": "channel_pc_web",
        "pc_client_type": "1",
        "version_code": "170400",
        "version_name": "17.4.0",
        "cookie_enabled": "true",
        "platform": "PC",
    }
    headers = {
        "User-Agent": UA,
        "Referer": f"https://www.douyin.com/video/{aweme_id}",
        "Accept": "application/json, text/plain, */*",
    }
    try:
        r = requests.get(DOUYIN_DETAIL_API, params=params, headers=headers,
                         cookies=cookies, timeout=20)
    except Exception:
        return None
    if r.status_code != 200 or not r.text.strip():
        return None  # 风控拦截的典型表现：200 + 空 body
    try:
        return (r.json() or {}).get("aweme_detail") or None
    except ValueError:
        return None


def _clean_title(desc: str, limit: int = 60) -> str:
    """把抖音文案压成一行短标题（多行文案直接当文件名会超长）。"""
    text = re.sub(r"\s+", " ", (desc or "").strip())
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text or "抖音视频"


def _fetch_detail_with_refresh(aweme_id: str) -> dict:
    """取 detail；拿不到就当作 cookie 过期，刷一次再试。"""
    detail = fetch_aweme_detail(aweme_id, ensure_cookies())
    if detail is None:
        detail = fetch_aweme_detail(aweme_id, ensure_cookies(force=True))
    return detail


def get_video_info(aweme_id: str) -> dict:
    """取作品信息，返回与 B站 对齐的统一结构（duration 已转成秒）。"""
    detail = _fetch_detail_with_refresh(aweme_id)
    if detail is None:
        raise DouyinError("抖音接口没有返回数据（cookie 可能已失效，请在后台重新配置）")

    video = detail.get("video") or {}
    if not (video.get("play_addr") or {}).get("url_list"):
        # 图集作品（纯图片轮播）没有播放地址，也就没有音频可转写
        raise DouyinError("该作品是图集（图片轮播），没有音频，暂不支持")

    duration_ms = detail.get("duration") or video.get("duration") or 0
    title = _clean_title(detail.get("desc"))
    owner = ((detail.get("author") or {}).get("nickname") or "").strip() or "抖音作者"
    return {
        "platform": "douyin",
        "video_id": aweme_id,
        "title": title,
        "owner": owner,
        # 抖音没有分P概念，固定单条，保持前端「pages 恒为非空 1-based 数组」的约定
        "pages": [{"page": 1, "title": title, "duration": int(duration_ms / 1000)}],
    }


# ---------- 5. 下载 ----------
def download_video(aweme_id: str, outdir: str) -> str:
    """下载作品音频轨（音视频一体的 mp4）。

    直接走 detail 接口返回的播放直链，**不用 yt-dlp**：yt-dlp 的 Douyin extractor
    请求的是同一个接口，但它的响应结构判断更严，线上实测会把可用 cookie 误判成
    「Fresh cookies are needed」而失败。我们自己的请求已经验证可用，少绕一层。

    抖音没有独立音频流，只能整段下。url_list 是同一份资源的多个 CDN，逐个重试。
    """
    detail = _fetch_detail_with_refresh(aweme_id)
    if detail is None:
        raise DouyinError("拿不到播放地址（cookie 可能已失效，请在后台重新配置）")
    # 只用主 play_addr。它自带多个 CDN 地址（同一份文件），逐个重试就够。
    # 别去 video.bit_rate 里挑「低码率省带宽」：那个列表里混着**纯视频流**，
    # 按码率从低到高选会选中没有音轨的那条，转写会无声失败（实测踩过）。
    urls = ((detail.get("video") or {}).get("play_addr") or {}).get("url_list") or []
    if not urls:
        raise DouyinError("该作品没有可用的播放地址")

    os.makedirs(outdir, exist_ok=True)
    out_path = os.path.join(outdir, f"audio_douyin_{aweme_id}.mp4")
    headers = {"User-Agent": UA, "Referer": "https://www.douyin.com/"}
    last_err = None
    for url in urls:
        try:
            with requests.get(url, headers=headers, stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(out_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            f.write(chunk)
            if os.path.getsize(out_path) > 0:
                return out_path
            last_err = DouyinError("下载到的文件是空的")
        except Exception as e:
            last_err = e
    raise DouyinError(f"下载失败：{type(last_err).__name__}: {last_err}")
