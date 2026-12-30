import asyncio
import io
import json
import logging
import os
import random
import re
import shutil
import tempfile
import urllib.parse

import aiohttp
import edge_tts
import imageio_ffmpeg
import google.generativeai as genai
from mutagen.mp3 import MP3

logger = logging.getLogger(__name__)

GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')

VIDEO_WIDTH = 640
VIDEO_HEIGHT = 480
VIDEO_FPS = 24
SCALE_UP_WIDTH = 1280
SCALE_UP_HEIGHT = 960
ZOOM_INCREMENT = 0.0015
ZOOM_MAX = 1.3
MAX_DURATION_S = 20.0
MAX_NARRATION_CHARS = 500
FFMPEG_TIMEOUT_S = 180
IMAGE_TIMEOUT_S = 90

AVAILABLE_VOICES = {
    "salma": "ar-EG-SalmaNeural",
    "hamed": "ar-SA-HamedNeural",
    "zariyah": "ar-SA-ZariyahNeural",
    "amany": "ar-SY-AmanyNeural",
}
DEFAULT_VOICE_KEY = "salma"

ARABIC_FONT_URL = (
    "https://github.com/notofonts/notofonts.github.io/raw/main/"
    "fonts/NotoSansArabic/hinted/ttf/NotoSansArabic-Regular.ttf"
)
ARABIC_FONT_PATH = "/tmp/NotoSansArabic-Regular.ttf"
ARABIC_FONT_FAMILY = "Noto Sans Arabic"

_ASS_AVAILABLE = None


async def ensure_arabic_font():
    if os.path.exists(ARABIC_FONT_PATH):
        return ARABIC_FONT_PATH
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                ARABIC_FONT_URL,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 200:
                    content = await resp.read()
                    with open(ARABIC_FONT_PATH, "wb") as f:
                        f.write(content)
                    logger.info(f"✅ Arabic font downloaded ({len(content)} bytes)")
                    return ARABIC_FONT_PATH
                logger.warning(f"Font download status {resp.status}")
    except Exception as e:
        logger.warning(f"Font download failed: {e}")
    return None


async def check_ass_available():
    global _ASS_AVAILABLE
    if _ASS_AVAILABLE is not None:
        return _ASS_AVAILABLE
    try:
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-filters",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        _ASS_AVAILABLE = b" ass " in stdout or b" ass " in stdout.lower()
        logger.info(f"ASS filter available: {_ASS_AVAILABLE}")
    except Exception as e:
        logger.warning(f"check_ass_available failed: {e}")
        _ASS_AVAILABLE = False
    return _ASS_AVAILABLE


async def init_video_support():
    try:
        ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
        logger.info(f"✅ FFmpeg ready: {ffmpeg_path}")
    except Exception as e:
        logger.error(f"❌ FFmpeg init failed: {e}")
    font = await ensure_arabic_font()
    if font:
        logger.info(f"✅ Arabic font ready: {font}")
    await check_ass_available()


async def enhance_with_gemini(image_desc: str, narration: str):
    if not GEMINI_API_KEY:
        return {"image_prompt": image_desc, "narration": narration}

    try:
        genai.configure(api_key=GEMINI_API_KEY)
    except Exception as e:
        logger.warning(f"Gemini config failed: {e}")
        return {"image_prompt": image_desc, "narration": narration}

    prompt = f"""أنت مساعد لإنتاج فيديوهات قصيرة سينمائية.
سأعطيك وصفًا للصورة ونصًا للتعليق الصوتي بالعربية.

أعطني JSON فقط (بدون أي نص إضافي) بهذا الشكل:
{{
  "image_prompt": "وصف الصورة بالإنجليزية - مفصل، سينمائي، يشمل الإضاءة والمزاج والأسلوب (15-25 كلمة)",
  "narration": "النص الصوتي بعد تحسينه للتلاوة (علامات ترقيم طبيعية، إملاء صحيح)"
}}

قواعد:
- image_prompt بالإنجليزية
- narration بالعربية الفصحى المبسطة
- لا تضف أي شرح أو نص خارج JSON

المدخل:
وصف الصورة: {image_desc}
النص الصوتي: {narration}"""

    models = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]

    for model_name in models:
        try:
            model = genai.GenerativeModel(
                model_name,
                generation_config={
                    "response_mime_type": "application/json",
                    "temperature": 0.6,
                    "max_output_tokens": 500,
                },
            )
            response = await model.generate_content_async(prompt)
            try:
                data = json.loads(response.text)
            except json.JSONDecodeError:
                match = re.search(r"\{.*\}", response.text, re.DOTALL)
                if match:
                    data = json.loads(match.group())
                else:
                    raise Exception("No JSON in response")
            return {
                "image_prompt": data.get("image_prompt", image_desc),
                "narration": data.get("narration", narration),
            }
        except Exception as e:
            logger.warning(f"Gemini {model_name} failed: {e}")
            continue

    return {"image_prompt": image_desc, "narration": narration}


async def generate_image(prompt: str) -> bytes:
    encoded = urllib.parse.quote(prompt, safe="")
    url = f"https://image.pollinations.ai/prompt/{encoded}"
    params = {
        "width": VIDEO_WIDTH,
        "height": VIDEO_HEIGHT,
        "nologo": "true",
        "enhance": "true",
        "seed": str(random.randint(1, 1000000)),
    }
    timeout = aiohttp.ClientTimeout(total=IMAGE_TIMEOUT_S)
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params, timeout=timeout) as resp:
            resp.raise_for_status()
            data = await resp.read()
            if len(data) < 1000:
                raise Exception(f"Image too small ({len(data)} bytes)")
            return data


async def generate_audio_and_captions(text: str, voice: str):
    communicate = edge_tts.Communicate(text, voice)
    audio_chunks = []
    word_boundaries = []

    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_chunks.append(chunk["data"])
        elif chunk["type"] == "WordBoundary":
            word_boundaries.append({
                "offset": chunk["offset"],
                "duration": chunk["duration"],
                "text": chunk["text"],
            })

    audio = b"".join(audio_chunks)
    if not audio:
        raise Exception("TTS returned empty audio")

    return audio, word_boundaries


def get_audio_duration(audio_bytes: bytes) -> float:
    audio_file = MP3(io.BytesIO(audio_bytes))
    return audio_file.info.length


def format_ass_time(ms: float) -> str:
    cs = int(ms // 10)
    seconds = cs // 100
    centiseconds = cs % 100
    minutes = seconds // 60
    hours = minutes // 60
    seconds = seconds % 60
    minutes = minutes % 60
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def group_words_into_lines(word_boundaries, max_chars=35, max_duration_ms=2500):
    if not word_boundaries:
        return []
    lines = []
    current_words = []
    current_start = None
    current_end = None

    for wb in word_boundaries:
        offset_ms = wb["offset"] / 10000.0
        duration_ms = wb["duration"] / 10000.0
        word = wb["text"]

        if not current_words:
            current_start = offset_ms
        current_end = offset_ms + duration_ms

        candidate_text = " ".join(current_words + [word])
        candidate_duration = current_end - current_start

        if current_words and (
            len(candidate_text) > max_chars
            or candidate_duration > max_duration_ms
        ):
            lines.append({
                "text": " ".join(current_words),
                "start_ms": current_start,
                "end_ms": current_end - duration_ms,
            })
            current_words = [word]
            current_start = offset_ms
            current_end = offset_ms + duration_ms
        else:
            current_words.append(word)

    if current_words:
        lines.append({
            "text": " ".join(current_words),
            "start_ms": current_start,
            "end_ms": current_end,
        })

    return lines


def build_ass(word_boundaries, duration_s: float) -> str:
    lines = group_words_into_lines(word_boundaries)
    if not lines:
        return ""

    total_ms = duration_s * 1000
    for line in lines:
        if line["end_ms"] > total_ms:
            line["end_ms"] = total_ms
        if line["start_ms"] >= total_ms:
            line["start_ms"] = max(0, total_ms - 100)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {VIDEO_WIDTH}
PlayResY: {VIDEO_HEIGHT}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{ARABIC_FONT_FAMILY},22,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,2,20,20,30,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    for line in lines:
        start = format_ass_time(line["start_ms"])
        end = format_ass_time(line["end_ms"])
        text = line["text"].replace("\n", "\\N")
        events.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{text}")

    return header + "\n".join(events) + "\n"


async def render_video(
    image_bytes: bytes,
    audio_bytes: bytes,
    ass_content: str,
    duration_s: float,
    font_path: str = None,
    with_captions: bool = True,
) -> bytes:
    ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()

    with tempfile.TemporaryDirectory() as tmpdir:
        image_path = os.path.join(tmpdir, "image.jpg")
        audio_path = os.path.join(tmpdir, "audio.mp3")
        output_path = os.path.join(tmpdir, "output.mp4")

        with open(image_path, "wb") as f:
            f.write(image_bytes)
        with open(audio_path, "wb") as f:
            f.write(audio_bytes)

        has_captions = (
            with_captions
            and bool(ass_content)
            and font_path
            and os.path.exists(font_path)
        )
        if has_captions:
            with open(os.path.join(tmpdir, "captions.ass"), "w", encoding="utf-8") as f:
                f.write(ass_content)
            shutil.copy(
                font_path,
                os.path.join(tmpdir, os.path.basename(font_path)),
            )

        vf_parts = [
            f"scale={SCALE_UP_WIDTH}:{SCALE_UP_HEIGHT}",
            (
                f"zoompan=z='min(zoom+{ZOOM_INCREMENT},{ZOOM_MAX})':"
                f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d=1:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"
            ),
        ]
        if has_captions:
            vf_parts.append("ass=captions.ass:fontsdir=.")

        filter_complex = f"[0:v]{','.join(vf_parts)}[v]"

        cmd = [
            ffmpeg_bin,
            "-loop", "1",
            "-t", f"{duration_s:.2f}",
            "-i", image_path,
            "-i", audio_path,
            "-filter_complex", filter_complex,
            "-map", "[v]",
            "-map", "1:a",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "128k",
            "-shortest",
            "-pix_fmt", "yuv420p",
            output_path,
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=tmpdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=FFMPEG_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise Exception(f"FFmpeg timeout ({FFMPEG_TIMEOUT_S}s)")

        if proc.returncode != 0:
            err_tail = stderr.decode("utf-8", errors="replace")[-500:]
            raise Exception(f"FFmpeg failed (code {proc.returncode}): {err_tail}")

        with open(output_path, "rb") as f:
            return f.read()


async def generate_full_video(
    image_desc: str,
    narration: str,
    voice: str,
    progress_cb=None,
):
    if len(narration) > MAX_NARRATION_CHARS:
        narration = narration[:MAX_NARRATION_CHARS]

    async def report(msg):
        if progress_cb:
            try:
                await progress_cb(msg)
            except Exception:
                pass

    await report("🤖 تحسين الوصف عبر Gemini...")
    enhanced = await enhance_with_gemini(image_desc, narration)
    image_prompt = enhanced["image_prompt"]
    narration_final = enhanced["narration"] or narration

    await report("🎨 توليد الصورة + 🔊 توليد الصوت...")
    image_task = asyncio.create_task(generate_image(image_prompt))
    audio_task = asyncio.create_task(
        generate_audio_and_captions(narration_final, voice)
    )

    try:
        image_bytes = await image_task
    except Exception as e:
        audio_task.cancel()
        raise Exception(f"Image failed: {e}")

    try:
        audio_bytes, word_boundaries = await audio_task
    except Exception as e:
        raise Exception(f"Audio failed: {e}")

    try:
        duration_s = get_audio_duration(audio_bytes)
    except Exception as e:
        raise Exception(f"Duration detection failed: {e}")

    if duration_s > MAX_DURATION_S:
        logger.warning(f"Duration {duration_s:.1f}s > {MAX_DURATION_S}s")

    await report("📝 بناء الكابشنز...")
    font_path = await ensure_arabic_font()
    ass_ok = await check_ass_available()
    ass_content = ""
    has_captions = False
    if word_boundaries and ass_ok:
        ass_content = build_ass(word_boundaries, duration_s)
        has_captions = bool(ass_content and font_path)

    await report("🎬 دمج الفيديو...")
    try:
        video_bytes = await render_video(
            image_bytes, audio_bytes, ass_content, duration_s, font_path,
            with_captions=has_captions,
        )
    except Exception as e:
        err_str = str(e).lower()
        if has_captions and ("ass" in err_str or "filter" in err_str or "font" in err_str):
            logger.warning(f"Captions render failed, retrying without: {e}")
            has_captions = False
            video_bytes = await render_video(
                image_bytes, audio_bytes, "", duration_s, font_path,
                with_captions=False,
            )
        else:
            raise

    return {
        "video": video_bytes,
        "image_prompt": image_prompt,
        "narration": narration_final,
        "duration": duration_s,
        "has_captions": has_captions,
        "voice": voice,
    }
