# -*- coding: utf-8 -*-
"""
news_video_builder.py — Zero-CapCut Automated News Video Engine for ሰከላ ሚዲያ | SEKELA MEDIA

Supports:
  - mode="short": 1080x1920 vertical (<= 60s) for YouTube Shorts / Telegram / Facebook Reels
  - mode="long":  1920x1080 horizontal (~3-8 min) multi-story roundup for YouTube + 1280x720 thumbnail PNG

100% Free Stack:
  - Real editorial photos only (article og:image / RSS media -> duckduckgo-search fallback)
  - Strict watermark domain blocklist & >=500px check (ZERO AI-generated fake images)
  - edge-tts (am-ET-AmehaNeural / am-ET-MekdesNeural) + human voice-note override
  - Pillow mixed-font rendering (NotoSansEthiopic + DejaVuSans, ZERO tofu boxes)
  - numpy broadcast ambient pulse bed + breaking intro chime + cut ticks + loudnorm=-14
  - Render Free 512MB RAM safe (-threads 2 -preset fast -crf 20, /tmp cleanup in finally)
"""

import asyncio
import hashlib
import io
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import wave
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

try:
    import numpy as np
    NP_OK = True
except Exception:
    NP_OK = False

try:
    from bs4 import BeautifulSoup
    BS4_OK = True
except Exception:
    BS4_OK = False

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
    PIL_OK = True
except Exception:
    PIL_OK = False

log = logging.getLogger("news_video_builder")

# Sekela Media v6 Brand Palette
CHARCOAL = (20, 21, 24)      # #141518 Matte Charcoal
CRIMSON = (200, 16, 46)      # #C8102E Signal Crimson
WHITE = (246, 247, 249)      # #F6F7F9 Editorial White
MUTED = (182, 188, 198)

BLOCKED_IMAGE_DOMAINS = (
    "istockphoto", "shutterstock", "gettyimages", "alamy",
    "dreamstime", "123rf", "depositphotos", "vecteezy", "stock.adobe",
)

UA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SekelaMediaVideoBot/1.0; +https://t.me/sekelamediaET)"
}

_ETH_MONTHS = (
    "መስከረም", "ጥቅምት", "ህዳር", "ታህሳስ", "ጥር", "የካቲት",
    "መጋቢት", "ሚያዝያ", "ግንቦት", "ሰኔ", "ሐምሌ", "ነሐሴ", "ጳጉሜ",
)


def _ffmpeg_bin():
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _ffprobe_duration(path):
    """Best-effort audio/video duration in seconds using ffmpeg stderr parsing."""
    ff = _ffmpeg_bin()
    try:
        p = subprocess.run([ff, "-i", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def _find_ethiopic_font():
    candidates = [
        os.environ.get("ETHIOPIC_FONT", "").strip(),
        "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Regular.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansEthiopic-Bold.otf",
        "/usr/share/fonts/truetype/abyssinica/AbyssinicaSIL-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSerif.ttf",
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def _find_latin_font():
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return _find_ethiopic_font()


def _load_font(path, size):
    if path and os.path.isfile(path):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def _split_runs(text):
    """Switch fonts per character run: Ethiopic -> NotoSansEthiopic, Latin/digits/punct -> DejaVuSans."""
    s = str(text or "")
    if not s:
        return []
    runs, cur, cur_eth = [], [], None
    for ch in s:
        cp = ord(ch)
        is_eth = 0x1200 <= cp <= 0x137F or 0x1380 <= cp <= 0x139F or 0x2D80 <= cp <= 0x2DDF
        if ch.isspace() and cur_eth is not None:
            cur.append(ch)
            continue
        if cur_eth is None:
            cur_eth = is_eth
            cur.append(ch)
        elif is_eth == cur_eth:
            cur.append(ch)
        else:
            runs.append(("".join(cur), cur_eth))
            cur, cur_eth = [ch], is_eth
    if cur:
        runs.append(("".join(cur), bool(cur_eth)))
    return runs


def _measure_mixed(text, f_eth, f_lat):
    total = 0.0
    for seg, is_eth in _split_runs(text):
        fnt = f_eth if is_eth else f_lat
        total += fnt.getlength(seg)
    return total


def _draw_mixed(draw, x, baseline_y, text, f_eth, f_lat, fill):
    cx = float(x)
    for seg, is_eth in _split_runs(text):
        fnt = f_eth if is_eth else f_lat
        draw.text((cx, baseline_y), seg, font=fnt, fill=fill, anchor="ls")
        cx += fnt.getlength(seg)
    return cx - float(x)


def _wrap_mixed(text, f_eth, f_lat, max_w, max_lines=3):
    words = str(text or "").split()
    lines, cur = [], ""
    for w in words:
        cand = (cur + " " + w).strip()
        if not cur or _measure_mixed(cand, f_eth, f_lat) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines


def ethiopian_date_label():
    """Lightweight Ethiopian calendar date string in EAT."""
    now = datetime.now(timezone(timedelta(hours=3)))
    g_year, g_month, g_day = now.year, now.month, now.day
    offset = 8 if g_year % 4 == 3 else 7
    eth_year = g_year - 8 if (g_month < 9 or (g_month == 9 and g_day < (12 if g_year % 4 == 3 else 11))) else g_year - 7
    # Approximate day count from Ethiopian New Year (Sep 11/12)
    ny_day = 12 if g_year % 4 == 3 else 11
    ny = datetime(g_year if (g_month > 9 or (g_month == 9 and g_day >= ny_day)) else g_year - 1, 9, ny_day, tzinfo=now.tzinfo)
    days = max(0, (now - ny).days)
    m_idx = min(12, days // 30)
    d_num = (days % 30) + 1
    return f"{_ETH_MONTHS[m_idx]} {d_num} • {eth_year}"


def _is_blocked_url(url):
    u = str(url or "").lower()
    if not u.startswith(("http://", "https://")):
        return True
    return any(dom in u for dom in BLOCKED_IMAGE_DOMAINS)


def _domain_label(url):
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return "verified source"


def _download_valid_photo(url, min_px=500, timeout=10):
    """Download image bytes only if valid editorial photo >= min_px and non-watermarked."""
    if _is_blocked_url(url):
        return None, ""
    try:
        r = requests.get(url, headers=UA_HEADERS, timeout=timeout, stream=True)
        if r.status_code != 200:
            return None, ""
        data = r.content
        if len(data) < 12000 or len(data) > 12 * 1024 * 1024:
            return None, ""
        if PIL_OK:
            im = Image.open(io.BytesIO(data)).convert("RGB")
            if max(im.size) < min_px or min(im.size) < 320:
                return None, ""
        return data, _domain_label(url)
    except Exception:
        return None, ""


def _extract_og_image(article_url):
    if _is_blocked_url(article_url):
        return None
    try:
        r = requests.get(article_url, headers=UA_HEADERS, timeout=9)
        if r.status_code != 200:
            return None
        html = r.text[:250000]
        if BS4_OK:
            soup = BeautifulSoup(html, "html.parser")
            for attr, key in (("property", "og:image"), ("name", "twitter:image")):
                tag = soup.find("meta", attrs={attr: key})
                if tag and tag.get("content"):
                    return tag["content"].strip()
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html, re.I)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return None


def fetch_real_editorial_photo(image_url="", article_url="", image_query="", seen_hashes=None):
    """100% real editorial photo fetcher: direct URL -> article og:image -> duckduckgo-search."""
    seen = seen_hashes if seen_hashes is not None else set()

    def _accept(url):
        b, dom = _download_valid_photo(url)
        if not b:
            return None, ""
        h = hashlib.md5(b).hexdigest()
        if h in seen:
            return None, ""
        seen.add(h)
        return b, dom

    if image_url:
        b, dom = _accept(image_url)
        if b:
            return b, dom

    if article_url:
        og = _extract_og_image(article_url)
        if og:
            b, dom = _accept(og)
            if b:
                return b, dom

    if image_query:
        try:
            from duckduckgo_search import DDGS
            with DDGS() as ddgs:
                for res in ddgs.images(keywords=f"{image_query} news photo", max_results=10):
                    u = (res or {}).get("image") or ""
                    if _is_blocked_url(u):
                        continue
                    b, dom = _accept(u)
                    if b:
                        return b, dom
        except Exception as e:
            log.info("duckduckgo-search fallback skipped: %s", e)

    return None, ""


async def _edge_tts_save(text, voice, out_mp3):
    import edge_tts
    comm = edge_tts.Communicate(text, voice, rate="+2%")
    await comm.save(out_mp3)


def synthesize_narration(text, out_mp3, voice="am-ET-AmehaNeural"):
    """Generate free Amharic neural voice-over via edge-tts."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return False
    try:
        asyncio.run(_edge_tts_save(clean, voice, out_mp3))
        return os.path.isfile(out_mp3) and os.path.getsize(out_mp3) > 500
    except Exception as e:
        log.warning("edge-tts failed (%s): %s", voice, e)
        return False


def _generate_broadcast_bed_wav(duration_s, out_wav, sample_rate=44100, cut_times=None):
    """Synthesize subtle broadcast news ambient pulse + intro chime + soft cut ticks (0 external assets)."""
    n_samples = max(sample_rate, int(duration_s * sample_rate))
    if NP_OK:
        t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)
        # Subtle warm low broadcast drone/pulse
        pulse = 0.5 + 0.5 * np.sin(2.0 * math.pi * 1.35 * t)
        bed = (0.024 * np.sin(2.0 * math.pi * 110.0 * t) + 0.014 * np.sin(2.0 * math.pi * 165.0 * t)) * (0.65 + 0.35 * pulse)
        # Breaking-news intro chime (0.0 -> 0.9s)
        chime_len = min(n_samples, int(0.9 * sample_rate))
        ct = t[:chime_len]
        env = np.exp(-3.8 * ct)
        bed[:chime_len] += 0.14 * env * (np.sin(2.0 * math.pi * 587.33 * ct) + 0.6 * np.sin(2.0 * math.pi * 880.0 * ct))
        # Soft cut ticks between segments
        for cut_s in (cut_times or []):
            idx = int(cut_s * sample_rate)
            tl = min(int(0.12 * sample_rate), n_samples - idx)
            if idx >= 0 and tl > 0:
                dt = np.arange(tl, dtype=np.float32) / float(sample_rate)
                bed[idx:idx + tl] += 0.08 * np.exp(-22.0 * dt) * np.sin(2.0 * math.pi * 740.0 * dt)
        pcm = np.clip(bed, -0.95, 0.95)
        pcm16 = (pcm * 32767.0).astype(np.int16)
        with wave.open(out_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm16.tobytes())
        return True
    # Pure-stdlib silence fallback if numpy missing
    with wave.open(out_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_samples)
    return True


def _cover_resize(im, W, H):
    iw, ih = im.size
    scale = max(W / float(iw), H / float(ih))
    nw, nh = int(round(iw * scale)), int(round(ih * scale))
    im_r = im.resize((nw, nh), Image.LANCZOS)
    x0 = max(0, (nw - W) // 2)
    y0 = max(0, (nh - H) // 2)
    return im_r.crop((x0, y0, x0 + W, y0 + H))


def _render_scene_canvas(photo_bytes, headline, subline, category, source_domain, W, H, is_short):
    """Render a single crisp Sekela Media v6 news frame (JPEG bytes) with zero tofu boxes."""
    f_eth_path = _find_ethiopic_font()
    f_lat_path = _find_latin_font()

    # 1. Background: blurred dark full-bleed press photo (keeps faces uncropped on 9:16 Shorts!)
    if photo_bytes:
        raw = Image.open(io.BytesIO(photo_bytes)).convert("RGB")
        bg = _cover_resize(raw, W, H).filter(ImageFilter.GaussianBlur(radius=22))
        bg = ImageEnhance.Brightness(bg).enhance(0.42)
    else:
        bg = Image.new("RGB", (W, H), CHARCOAL)
    canvas = bg.convert("RGBA")

    if photo_bytes and is_short:
        # Center uncropped sharp press photo above the lower-third card
        raw = Image.open(io.BytesIO(photo_bytes)).convert("RGB")
        raw = ImageEnhance.Sharpness(raw).enhance(1.12)
        max_pw = W - 48
        max_ph = int(H * 0.46)
        raw.thumbnail((max_pw, max_ph), Image.LANCZOS)
        px = (W - raw.width) // 2
        py = int(H * 0.14) + max(0, (max_ph - raw.height) // 2)
        shadow = ImageDraw.Draw(canvas, "RGBA")
        shadow.rounded_rectangle([px - 4, py - 4, px + raw.width + 4, py + raw.height + 4], radius=16, fill=(0, 0, 0, 140))
        canvas.paste(raw.convert("RGBA"), (px, py))
    elif photo_bytes and not is_short:
        # Full-bleed crisp photo for 16:9 Long (Ken Burns will zoom/pan via ffmpeg)
        raw = Image.open(io.BytesIO(photo_bytes)).convert("RGB")
        canvas = _cover_resize(raw, W, H).convert("RGBA")

    # Subtle bottom gradient behind lower-third card
    grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    g_start = int(H * (0.58 if is_short else 0.56))
    for yy in range(g_start, H):
        t = (yy - g_start) / float(max(1, H - g_start))
        gd.line([(0, yy), (W, yy)], fill=(12, 13, 16, int(235 * (t ** 1.15))))
    canvas = Image.alpha_composite(canvas, grad)
    draw = ImageDraw.Draw(canvas, "RGBA")

    # Top brand bar: Sekela Media pill + Ethiopian date pill
    pad = 44 if is_short else 56
    f_pill_e = _load_font(f_eth_path, 26 if is_short else 24)
    f_pill_l = _load_font(f_lat_path, 22 if is_short else 20)
    brand_txt = "ሰከላ ሚዲያ / SEKELA MEDIA"
    bw = int(_measure_mixed(brand_txt, f_pill_e, f_pill_l))
    draw.rounded_rectangle([pad, 40, pad + bw + 40, 94], radius=14, fill=(*CHARCOAL, 225), outline=(*CRIMSON, 255), width=2)
    _draw_mixed(draw, pad + 20, 77, brand_txt, f_pill_e, f_pill_l, (*WHITE, 255))

    date_txt = ethiopian_date_label()
    dw = int(_measure_mixed(date_txt, f_pill_e, f_pill_l))
    draw.rounded_rectangle([W - pad - dw - 36, 40, W - pad, 94], radius=14, fill=(*CHARCOAL, 215), outline=(255, 255, 255, 85), width=1)
    _draw_mixed(draw, W - pad - dw - 18, 77, date_txt, f_pill_e, f_pill_l, (*WHITE, 240))

    # Lower-third editorial card with crimson left bar
    card_l, card_r = pad, W - pad
    card_b = H - (110 if is_short else 68)
    card_t = card_b - (340 if is_short else 245)
    draw.rounded_rectangle([card_l, card_t, card_r, card_b], radius=18, fill=(*CHARCOAL, 232))
    draw.rectangle([card_l, card_t + 16, card_l + 10, card_b - 16], fill=(*CRIMSON, 255))

    # Crimson category / breaking pill
    cat_txt = (category or "ሰበር ዜና").strip()[:24]
    f_cat_e = _load_font(f_eth_path, 24 if is_short else 22)
    f_cat_l = _load_font(f_lat_path, 21 if is_short else 19)
    cw = int(_measure_mixed(cat_txt, f_cat_e, f_cat_l))
    draw.rounded_rectangle([card_l + 30, card_t - 24, card_l + 30 + cw + 34, card_t + 26], radius=10, fill=(*CRIMSON, 255))
    _draw_mixed(draw, card_l + 47, card_t + 11, cat_txt, f_cat_e, f_cat_l, (*WHITE, 255))

    # Headline
    f_hl_e = _load_font(f_eth_path, 48 if is_short else 44)
    f_hl_l = _load_font(f_lat_path, 44 if is_short else 40)
    hl_lines = _wrap_mixed(headline, f_hl_e, f_hl_l, (card_r - card_l) - 66, max_lines=2)
    hy = card_t + (92 if is_short else 84)
    for ln in hl_lines:
        _draw_mixed(draw, card_l + 34, hy, ln, f_hl_e, f_hl_l, (*WHITE, 255))
        hy += 62 if is_short else 56

    # Subline
    if subline:
        f_sub_e = _load_font(f_eth_path, 29 if is_short else 26)
        f_sub_l = _load_font(f_lat_path, 26 if is_short else 24)
        sub_lines = _wrap_mixed(subline, f_sub_e, f_sub_l, (card_r - card_l) - 66, max_lines=2)
        sy = hy + 10
        for ln in sub_lines:
            _draw_mixed(draw, card_l + 34, sy, ln, f_sub_e, f_sub_l, (*MUTED, 255))
            sy += 38 if is_short else 34

    # Attribution line
    if source_domain:
        f_at_e = _load_font(f_eth_path, 22 if is_short else 20)
        f_at_l = _load_font(f_lat_path, 20 if is_short else 18)
        attr = f"ፎቶ/ምንጭ፦ {source_domain}"
        _draw_mixed(draw, card_l + 34, card_b - 22, attr, f_at_e, f_at_l, (*MUTED, 230))

    # Static dark track for animated sliding crimson progress bar
    draw.rectangle([0, H - 14, W, H], fill=(32, 34, 40, 240))
    return canvas.convert("RGB")


def _render_outro_card(W, H, is_short):
    """Branded Sekela Media outro subscribe card."""
    f_eth_path = _find_ethiopic_font()
    f_lat_path = _find_latin_font()
    canvas = Image.new("RGB", (W, H), CHARCOAL)
    draw = ImageDraw.Draw(canvas, "RGBA")
    draw.rectangle([0, 0, W, 12], fill=(*CRIMSON, 255))
    draw.rectangle([0, H - 12, W, H], fill=(*CRIMSON, 255))

    cx, cy = W // 2, H // 2
    f_big_e = _load_font(f_eth_path, 76 if is_short else 82)
    f_big_l = _load_font(f_lat_path, 66 if is_short else 72)
    t1 = "ሰከላ ሚዲያ"
    w1 = _measure_mixed(t1, f_big_e, f_big_l)
    _draw_mixed(draw, cx - w1 / 2.0, cy - 55, t1, f_big_e, f_big_l, (*WHITE, 255))

    f_sub_e = _load_font(f_eth_path, 38 if is_short else 40)
    f_sub_l = _load_font(f_lat_path, 34 if is_short else 36)
    t2 = "SEKELA MEDIA"
    w2 = _measure_mixed(t2, f_sub_e, f_sub_l)
    _draw_mixed(draw, cx - w2 / 2.0, cy + 16, t2, f_sub_e, f_sub_l, (*CRIMSON, 255))

    cta = "ሰብስክራይብ እና Follow ያድርጉ"
    w3 = _measure_mixed(cta, f_sub_e, f_sub_l)
    draw.rounded_rectangle([cx - w3 / 2.0 - 38, cy + 62, cx + w3 / 2.0 + 38, cy + 132], radius=16, fill=(*CRIMSON, 255))
    _draw_mixed(draw, cx - w3 / 2.0, cy + 110, cta, f_sub_e, f_sub_l, (*WHITE, 255))

    handle = "@sekelamediaET"
    f_h = _load_font(f_lat_path, 30)
    wh = f_h.getlength(handle)
    draw.text((cx - wh / 2.0, cy + 190), handle, font=f_h, fill=(*MUTED, 255), anchor="ls")
    return canvas


def generate_youtube_thumbnail(headline, photo_bytes=None, category="ሰበር ዜና", out_path=None):
    """Crisp 1280x720 YouTube thumbnail PNG in Sekela Media v6 style."""
    if not PIL_OK:
        return None
    im = _render_scene_canvas(photo_bytes, headline, "", category, "", 1280, 720, is_short=False)
    if out_path:
        im.save(out_path, "PNG")
        return out_path
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def build_news_video(storyboard, mode="short", voice="am-ET-AmehaNeural", voice_override_path=None, out_path=None):
    """
    Build a broadcast-ready MP4 from a structured storyboard dict:
      {
        "title": "...",
        "category": "ሰበር ዜና",
        "scenes": [
          {"narration": "...", "headline": "...", "subline": "...",
           "image_url": "...", "article_url": "...", "image_query": "...", "source": "..."}
        ]
      }
    Returns dict: {"video_path", "thumbnail_path", "duration", "title", "mode", "sources"}.
    """
    if not PIL_OK:
        raise RuntimeError("Pillow is required for news_video_builder.")
    is_short = (mode == "short")
    W, H = (1080, 1920) if is_short else (1920, 1080)
    fps = 24
    ff = _ffmpeg_bin()
    tmp = tempfile.mkdtemp(prefix="sekela_nvb_")
    seen_hashes = set()
    used_sources = []
    scenes = list((storyboard or {}).get("scenes") or [])[:(6 if is_short else 12)]
    if not scenes:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("Storyboard has no scenes.")

    try:
        # 1. Build narration audio (human override OR edge-tts joined)
        narr_path = os.path.join(tmp, "narration.mp3")
        seg_durations = []
        if voice_override_path and os.path.isfile(voice_override_path):
            shutil.copyfile(voice_override_path, narr_path)
            total_narr = max(4.0, _ffprobe_duration(narr_path))
            if is_short and total_narr > 56.0:
                total_narr = 56.0
            per_s = total_narr / float(len(scenes))
            seg_durations = [max(2.5, per_s)] * len(scenes)
        else:
            part_files = []
            for idx, sc in enumerate(scenes):
                p_mp3 = os.path.join(tmp, f"voice_{idx}.mp3")
                ok = synthesize_narration(sc.get("narration") or sc.get("headline") or "", p_mp3, voice=voice)
                dur = _ffprobe_duration(p_mp3) if ok else 0.0
                if not ok or dur <= 0.2:
                    dur = 5.0
                    # create silent filler segment
                    subprocess.run([ff, "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", f"{dur:.2f}", p_mp3],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
                part_files.append(p_mp3)
                seg_durations.append(max(2.8, dur + 0.25))
            concat_a = os.path.join(tmp, "audio_list.txt")
            with open(concat_a, "w", encoding="utf-8") as cf:
                for pf in part_files:
                    cf.write(f"file '{pf}'\n")
            subprocess.run([ff, "-y", "-f", "concat", "-safe", "0", "-i", concat_a, "-c", "copy", narr_path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=False)

        # Enforce <= 60s hard cap for Shorts (including 3s outro)
        outro_dur = 3.0
        if is_short and sum(seg_durations) + outro_dur > 59.5:
            scale = 56.0 / sum(seg_durations)
            seg_durations = [max(2.0, d * scale) for d in seg_durations]

        # 2. Fetch 100% real editorial photos & render scene PNGs + video segments
        seg_videos = []
        cut_times = []
        elapsed = 0.0
        first_photo_bytes = None
        for idx, sc in enumerate(scenes):
            p_bytes, dom = fetch_real_editorial_photo(
                image_url=sc.get("image_url", ""),
                article_url=sc.get("article_url", ""),
                image_query=sc.get("image_query") or sc.get("headline", ""),
                seen_hashes=seen_hashes,
            )
            if p_bytes and first_photo_bytes is None:
                first_photo_bytes = p_bytes
            src_lbl = dom or sc.get("source") or "Sekela Media"
            if src_lbl not in used_sources:
                used_sources.append(src_lbl)
            img = _render_scene_canvas(
                p_bytes, sc.get("headline", ""), sc.get("subline", ""),
                storyboard.get("category", "ሰበር ዜና"), src_lbl, W, H, is_short=is_short,
            )
            png_path = os.path.join(tmp, f"scene_{idx}.png")
            img.save(png_path, "PNG")

            dur = seg_durations[idx]
            seg_mp4 = os.path.join(tmp, f"seg_{idx}.mp4")
            if is_short:
                vf = f"scale={W}:{H},format=yuv420p"
            else:
                n_frames = max(24, int(round(dur * fps)))
                vf = (f"scale={int(W*1.08)}:{int(H*1.08)},"
                      f"zoompan=z='min(zoom+0.0005,1.07)':d={n_frames}:s={W}x{H}:fps={fps},format=yuv420p")
            subprocess.run(
                [ff, "-y", "-threads", "2", "-loop", "1", "-i", png_path, "-t", f"{dur:.2f}",
                 "-vf", vf, "-r", str(fps), "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-an", seg_mp4],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True,
            )
            seg_videos.append(seg_mp4)
            elapsed += dur
            cut_times.append(elapsed)

        # Branded outro card
        outro_png = os.path.join(tmp, "outro.png")
        _render_outro_card(W, H, is_short=is_short).save(outro_png, "PNG")
        outro_mp4 = os.path.join(tmp, "seg_outro.mp4")
        subprocess.run(
            [ff, "-y", "-threads", "2", "-loop", "1", "-i", outro_png, "-t", f"{outro_dur:.2f}",
             "-vf", f"scale={W}:{H},format=yuv420p", "-r", str(fps), "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-an", outro_mp4],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True,
        )
        seg_videos.append(outro_mp4)
        total_dur = elapsed + outro_dur

        # 3. Concatenate visual track
        vlist = os.path.join(tmp, "vlist.txt")
        with open(vlist, "w", encoding="utf-8") as vf:
            for sv in seg_videos:
                vf.write(f"file '{sv}'\n")
        raw_v = os.path.join(tmp, "visual.mp4")
        subprocess.run([ff, "-y", "-f", "concat", "-safe", "0", "-i", vlist, "-c", "copy", raw_v],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True)

        # 4. Generate broadcast ambient pulse + mix with loudnorm=-14 + animated sliding crimson progress bar
        bed_wav = os.path.join(tmp, "bed.wav")
        _generate_broadcast_bed_wav(total_dur, bed_wav, cut_times=cut_times)

        final_mp4 = out_path or os.path.join(tempfile.gettempdir(), f"sekela_{mode}_{int(datetime.now().timestamp())}.mp4")
        # Animated sliding crimson progress bar (true motion, NOT static drawbox)
        prog_filter = (
            f"color=c=#C8102E:s={W}x14:d={total_dur:.2f}[bar];"
            f"[0:v][bar]overlay=x='-w+w*(t/{total_dur:.2f})':y={H - 14}:shortest=1[vout]"
        )
        audio_filter = "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[nar];[2:a]volume=0.85[bed];[nar][bed]amix=inputs=2:duration=longest:dropout_transition=2[aout]"
        subprocess.run(
            [ff, "-y", "-threads", "2", "-i", raw_v, "-i", narr_path, "-i", bed_wav,
             "-filter_complex", f"{prog_filter};{audio_filter}",
             "-map", "[vout]", "-map", "[aout]",
             "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "128k", "-t", f"{total_dur:.2f}", "-movflags", "+faststart", final_mp4],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300, check=True,
        )

        # 5. Thumbnail PNG (for Long YouTube upload or Short preview)
        thumb_path = final_mp4.rsplit(".", 1)[0] + "_thumb.png"
        generate_youtube_thumbnail(
            storyboard.get("title") or scenes[0].get("headline", "ሰከላ ሚዲያ"),
            photo_bytes=first_photo_bytes,
            category=storyboard.get("category", "ሰበር ዜና"),
            out_path=thumb_path,
        )
        return {
            "video_path": final_mp4,
            "thumbnail_path": thumb_path,
            "duration": round(total_dur, 1),
            "title": storyboard.get("title", "ሰከላ ሚዲያ"),
            "mode": mode,
            "sources": used_sources,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)