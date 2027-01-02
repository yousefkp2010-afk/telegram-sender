import asyncio
import io
import json
import logging
import os
import random
import re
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
ZOOM_TARGET = 1.3
MAX_DURATION_S = 25.0
MAX_NARRATION_CHARS = 800
FFMPEG_TIMEOUT_S = 180
IMAGE_TIMEOUT_S = 90

AVAILABLE_VOICES = {
    "aria": "en-US-AriaNeural",
    "guy": "en-US-GuyNeural",
    "jenny": "en-US-JennyNeural",
    "ryan": "en-GB-RyanNeural",
    "sonia": "en-GB-SoniaNeural",
}
DEFAULT_VOICE_KEY = "aria"

# ═══ Image Styles ═══
STYLES = {
    "flat": {
        "label": "Flat Design",
        "prompt": (
            "flat design illustration, minimalist, clean simple shapes, "
            "solid flat colors, vector art style, no gradients, no 3D, "
            "no realistic details, no photo, no textures, simple composition"
        ),
    },
    "cartoon": {
        "label": "Cartoon",
        "prompt": (
            "cartoon illustration, bold outlines, vibrant colors, "
            "simple shapes, playful style, no realistic details, no photo"
        ),
    },
    "anime": {
        "label": "Anime",
        "prompt": (
            "anime style illustration, cel shading, clean lines, "
            "Japanese animation style, expressive, no realistic details"
        ),
    },
    "pixel": {
        "label": "Pixel Art",
        "prompt": (
            "pixel art, 16-bit retro video game style, blocky, "
            "sharp pixels, limited color palette"
        ),
    },
    "comic": {
        "label": "Comic Book",
        "prompt": (
            "comic book style illustration, bold ink lines, "
            "halftone dots, vibrant colors, dynamic composition"
        ),
    },
    "minimal": {
        "label": "Minimalist",
        "prompt": (
            "minimalist art, simple geometric shapes, limited color palette, "
            "white space, clean composition, no realistic details"
        ),
    },
    "sketch": {
        "label": "Pencil Sketch",
        "prompt": (
            "pencil sketch drawing, hand-drawn, graphite lines, monochrome, "
            "artistic, no colors, no realistic details"
        ),
    },
    "watercolor": {
        "label": "Watercolor",
        "prompt": (
            "watercolor painting, soft washes, artistic, painterly, "
            "organic, no realistic details"
        ),
    },
    "3d": {
        "label": "3D Render",
        "prompt": (
            "3D render, Pixar style, cute cartoon 3D, stylized, "
            "smooth shading, soft lighting, no realistic details"
        ),
    },
    "vector": {
        "label": "Vector Art",
        "prompt": (
            "vector illustration, clean lines, flat colors, "
            "geometric shapes, modern, no realistic details"
        ),
    },
}
DEFAULT_STYLE = "flat"

FONT_URLS = [
    "https://github.com/dejavu-fonts/dejavu-fonts/raw/v2.37/ttf/DejaVuSans-Bold.ttf",
    "https://github.com/notofonts/notofonts.github.io/raw/main/fonts/NotoSans/hinted/ttf/NotoSans-Bold.ttf",
]
FONT_PATH = "/tmp/caption_font.ttf"

_FILTER_CACHE = {}


async def check_filter_available(filter_name: str) -> bool:
    if filter_name in _FILTER_CACHE:
        return _FILTER_CACHE[filter_name]
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-filters",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        text = stdout.decode("utf-8", errors="replace")
        found = re.search(rf'\b{re.escape(filter_name)}\b', text) is not None
        _FILTER_CACHE[filter_name] = found
        logger.info(f"Filter '{filter_name}': {'✅' if found else '❌'}")
        return found
    except Exception as e:
        logger.warning(f"Filter check {filter_name} failed: {e}")
        _FILTER_CACHE[filter_name] = False
        return False


async def ensure_font():
    if os.path.exists(FONT_PATH) and os.path.getsize(FONT_PATH) > 1000:
        return FONT_PATH
    for url in FONT_URLS:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
                    if resp.status == 200:
                        content = await resp.read()
                        if len(content) > 1000:
                            with open(FONT_PATH, "wb") as f:
                                f.write(content)
                            logger.info(f"✅ Font downloaded ({len(content)} bytes)")
                            return FONT_PATH
        except Exception as e:
            logger.warning(f"Font fetch failed: {e}")
    logger.error("❌ No font available")
    return None


async def init_video_support():
    try:
        ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
        logger.info(f"✅ FFmpeg ready: {ffmpeg_path}")
    except Exception as e:
        logger.error(f"❌ FFmpeg init failed: {e}")
        return

    font = await ensure_font()
    if font:
        logger.info(f"✅ Font ready: {font}")
    else:
        logger.warning("⚠️ No font — captions will fail")

    has_ass = await check_filter_available("ass")
    has_subtitles = await check_filter_available("subtitles")
    has_drawtext = await check_filter_available("drawtext")
    has_zoompan = await check_filter_available("zoompan")

    logger.info(
        f"📋 Filters: ass={has_ass}, subtitles={has_subtitles}, "
        f"drawtext={has_drawtext}, zoompan={has_zoompan}"
    )
    logger.info(f"🎨 Styles available ({len(STYLES)}): {', '.join(STYLES.keys())}")


async def enhance_with_gemini(image_desc: str, narration: str) -> dict:
    if not GEMINI_API_KEY:
        return {"image_prompt": image_desc, "narration": narration}

    try:
        genai.configure(api_key=GEMINI_API_KEY)
    except Exception as e:
        logger.warning(f"Gemini config failed: {e}")
        return {"image_prompt": image_desc, "narration": narration}

    prompt = f"""You are a creative assistant producing VERY SHORT cinematic videos (2-5 seconds).

I'll give you an image description and a narration text (in any language).

Return ONLY valid JSON with this exact structure:
{{
  "image_prompt": "English SCENE description ONLY — what's in the image, subject, composition, mood, colors, lighting (15-20 words)",
  "narration": "English narration — 5 to 8 words MAX, one very short sentence"
}}

═══ CRITICAL RULES ═══
1. image_prompt: describe ONLY the SCENE CONTENT — subject, composition, mood, colors, lighting
2. ⚠️ DO NOT mention art style, realism, photography, rendering, "cinematic", "photo", "3D", "anime", "cartoon" etc. — art style will be added separately
3. narration: 5-8 words ONLY, English, one simple sentence
4. NO emojis, NO special characters, NO abbreviations
5. Natural punctuation (period, comma)

═══ EXAMPLES of good image_prompt (scene only) ═══
- "A white cat sitting by a window, warm afternoon light, cozy mood"
- "Golden sun setting over a calm ocean, purple and orange sky"
- "A single red rose in a garden, soft morning light, peaceful"
- "A busy city street at night, bright neon lights, energetic"

═══ Input ═══
Image description: {image_desc}
Narration: {narration}"""

    models = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]

    for model_name in models:
        try:
            model = genai.GenerativeModel(
                model_name,
                generation_config={
                    "response_mime_type": "application/json",
                    "temperature": 0.6,
                    "max_output_tokens": 300,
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


async def generate_image(prompt: str, style_key: str = DEFAULT_STYLE) -> bytes:
    """يولّد صورة بتطبيق الستايل المحدد."""
    style = STYLES.get(style_key, STYLES[DEFAULT_STYLE])
    full_prompt = f"{prompt}, {style['prompt']}"

    logger.info(f"Image prompt (style={style_key}, {len(full_prompt)} chars): {full_prompt[:120]}...")

    encoded = urllib.parse.quote(full_prompt, safe="")
    url = f"https://image.pollinations.ai/prompt/{encoded}"
    params = {
        "width": VIDEO_WIDTH,
        "height": VIDEO_HEIGHT,
        "nologo": "true",
        "enhance": "false",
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
        chunk_type = chunk.get("type")
        if chunk_type == "audio":
            audio_chunks.append(chunk["data"])
        elif "offset" in chunk and "duration" in chunk and "text" in chunk:
            word_boundaries.append({
                "offset": chunk["offset"],
                "duration": chunk["duration"],
                "text": chunk["text"],
            })

    audio = b"".join(audio_chunks)
    if not audio:
        raise Exception("TTS returned empty audio")

    logger.info(
        f"TTS result: {len(audio)} audio bytes, "
        f"{len(word_boundaries)} word boundaries"
    )

    return audio, word_boundaries


def get_audio_duration(audio_bytes: bytes) -> float:
    audio_file = MP3(io.BytesIO(audio_bytes))
    return audio_file.info.length


def narration_to_word_boundaries(narration: str, duration_s: float) -> list:
    words = [w for w in narration.split() if w.strip()]
    if not words:
        return []
    total_ticks = int(duration_s * 10_000_000)
    word_ticks = max(1, total_ticks // len(words))
    boundaries = []
    for i, word in enumerate(words):
        boundaries.append({
            "offset": i * word_ticks,
            "duration": word_ticks,
            "text": word,
        })
    logger.info(f"Created {len(boundaries)} fallback boundaries")
    return boundaries


def group_words_into_lines(word_boundaries, max_chars=25, max_duration_ms=2500):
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


def _escape_drawtext(text: str) -> str:
    return (
        text
        .replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace(":", "\\:")
        .replace("%", "\\%")
    )


def build_drawtext_filter(word_boundaries, duration_s: float, font_path: str) -> str:
    lines = group_words_into_lines(word_boundaries)
    if not lines:
        return ""
    total_ms = duration_s * 1000
    parts = []
    for line in lines:
        start_s = max(0, line["start_ms"]) / 1000.0
        end_s = min(total_ms, line["end_ms"]) / 1000.0
        if end_s <= start_s:
            continue
        text = _escape_drawtext(line["text"])
        parts.append(
            f"drawtext=fontfile='{font_path}'"
            f":text='{text}'"
            f":enable='between(t,{start_s:.2f},{end_s:.2f})'"
            f":x=(w-text_w)/2:y=h-90"
            f":fontsize=26:fontcolor=white"
            f":borderw=2:bordercolor=black"
            f":box=1:boxcolor=black@0.6:boxborderw=6"
        )
    return ",".join(parts)


def format_srt_time(ms: float) -> str:
    h = int(ms // 3600000)
    m = int((ms % 3600000) // 60000)
    s = int((ms % 60000) // 1000)
    ms_rem = int(ms % 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms_rem:03d}"


def build_srt(word_boundaries, duration_s: float) -> str:
    lines = group_words_into_lines(word_boundaries)
    if not lines:
        return ""
    total_ms = duration_s * 1000
    entries = []
    for i, line in enumerate(lines, 1):
        start_ms = max(0, line["start_ms"])
        end_ms = min(total_ms, line["end_ms"])
        if end_ms <= start_ms:
            continue
        entries.append(
            f"{i}\n"
            f"{format_srt_time(start_ms)} --> {format_srt_time(end_ms)}\n"
            f"{line['text']}\n"
        )
    return "\n".join(entries)


def _build_ffmpeg_cmd(
    ffmpeg_bin, image_path, audio_path, output_path,
    duration_s, full_vf
):
    return [
        ffmpeg_bin,
        "-i", image_path,
        "-i", audio_path,
        "-filter_complex", full_vf,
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


async def _run_ffmpeg(cmd, tmpdir):
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=tmpdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=FFMPEG_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        proc.kill()
        raise Exception(f"FFmpeg timeout ({FFMPEG_TIMEOUT_S}s)")
    if proc.returncode != 0:
        err_tail = stderr.decode("utf-8", errors="replace")[-500:]
        raise Exception(f"FFmpeg failed (code {proc.returncode}): {err_tail}")


async def render_video(
    image_bytes: bytes,
    audio_bytes: bytes,
    word_boundaries: list,
    duration_s: float,
    font_path: str = None,
    narration_text: str = "",
) -> tuple:
    if not word_boundaries and narration_text:
        logger.warning(
            "⚠️ TTS returned NO word boundaries — using fallback timing"
        )
        word_boundaries = narration_to_word_boundaries(narration_text, duration_s)

    ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()

    total_frames = max(int(duration_s * VIDEO_FPS) + 2, 2)
    zoom_increment = (ZOOM_TARGET - 1.0) / max(1, total_frames)

    zoompan_vf = (
        f"scale={SCALE_UP_WIDTH}:{SCALE_UP_HEIGHT}:flags=lanczos,"
        f"zoompan=z='min(zoom+{zoom_increment:.6f},{ZOOM_TARGET})':"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={total_frames}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"
    )

    logger.info(
        f"Rendering: duration={duration_s:.2f}s, "
        f"total_frames={total_frames}, zoom_inc={zoom_increment:.6f}"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        image_path = os.path.join(tmpdir, "image.jpg")
        audio_path = os.path.join(tmpdir, "audio.mp3")
        output_path = os.path.join(tmpdir, "output.mp4")

        with open(image_path, "wb") as f:
            f.write(image_bytes)
        with open(audio_path, "wb") as f:
            f.write(audio_bytes)

        methods = []

        if word_boundaries:
            dt_avail = await check_filter_available("drawtext")
            if dt_avail and font_path:
                dt = build_drawtext_filter(word_boundaries, duration_s, font_path)
                if dt:
                    methods.append(("drawtext", f"{zoompan_vf},{dt}[v]"))

            subs_avail = await check_filter_available("subtitles")
            if subs_avail:
                srt = build_srt(word_boundaries, duration_s)
                if srt:
                    with open(
                        os.path.join(tmpdir, "captions.srt"),
                        "w", encoding="utf-8"
                    ) as f:
                        f.write(srt)
                    subs_vf = (
                        "subtitles=captions.srt:force_style="
                        "'FontName=DejaVu Sans,FontSize=22,"
                        "PrimaryColour=&H00FFFFFF,"
                        "OutlineColour=&H00000000,Outline=2,Shadow=0'"
                    )
                    methods.append(("subtitles", f"{zoompan_vf},{subs_vf}[v]"))

        methods.append(("none", f"{zoompan_vf}[v]"))

        last_error = None
        for method_name, full_vf in methods:
            try:
                if os.path.exists(output_path):
                    os.remove(output_path)
                cmd = _build_ffmpeg_cmd(
                    ffmpeg_bin, image_path, audio_path, output_path,
                    duration_s, full_vf
                )
                await _run_ffmpeg(cmd, tmpdir)
                with open(output_path, "rb") as f:
                    video_bytes = f.read()
                logger.info(f"✅ Video rendered: method={method_name}")
                return video_bytes, method_name
            except Exception as e:
                logger.warning(f"Method '{method_name}' failed: {e}")
                last_error = e
                continue

        raise Exception(f"All render methods failed. Last: {last_error}")


async def generate_full_video(
    image_desc: str,
    narration: str,
    voice: str,
    style_key: str = DEFAULT_STYLE,
    progress_cb=None,
) -> dict:
    if len(narration) > MAX_NARRATION_CHARS:
        narration = narration[:MAX_NARRATION_CHARS]

    if style_key not in STYLES:
        logger.warning(f"Unknown style '{style_key}', using default '{DEFAULT_STYLE}'")
        style_key = DEFAULT_STYLE

    async def report(msg):
        if progress_cb:
            try:
                await progress_cb(msg)
            except Exception:
                pass

    await report("🤖 Enhancing with Gemini...")
    enhanced = await enhance_with_gemini(image_desc, narration)
    image_prompt = enhanced["image_prompt"]
    narration_final = enhanced["narration"] or narration

    words = narration_final.split()
    if len(words) > 12:
        logger.info(f"Truncating narration from {len(words)} to 12 words")
        narration_final = " ".join(words[:12])

    logger.info(
        f"Final narration ({len(narration_final.split())} words): {narration_final}"
    )
    logger.info(f"Style: {style_key} ({STYLES[style_key]['label']})")

    await report("🎨 Generating image + 🔊 generating audio...")
    image_task = asyncio.create_task(
        generate_image(image_prompt, style_key)
    )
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

    logger.info(
        f"Audio duration: {duration_s:.2f}s, boundaries: {len(word_boundaries)}"
    )

    if duration_s > MAX_DURATION_S:
        logger.warning(f"Duration {duration_s:.1f}s > {MAX_DURATION_S}s")

    await report("📝 Building captions...")
    font_path = await ensure_font()

    await report("🎬 Rendering video...")
    video_bytes, caption_method = await render_video(
        image_bytes, audio_bytes, word_boundaries, duration_s,
        font_path, narration_text=narration_final
    )

    return {
        "video": video_bytes,
        "image_prompt": image_prompt,
        "narration": narration_final,
        "duration": duration_s,
        "has_captions": caption_method != "none",
        "caption_method": caption_method,
        "voice": voice,
        "style": style_key,
    }
