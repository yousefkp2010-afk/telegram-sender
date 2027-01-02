import asyncio
import io
import logging
import os
import re
import time
from datetime import datetime

from aiohttp import web
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError

from video_gen import (
    generate_full_video,
    init_video_support,
    AVAILABLE_VOICES,
    DEFAULT_VOICE_KEY,
    STYLES,
    DEFAULT_STYLE,
    GEMINI_API_KEY,
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get('BOT_TOKEN')
BOT_PASSWORD = os.environ.get('BOT_PASSWORD', '')

if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN required")
if not BOT_PASSWORD:
    raise ValueError("❌ BOT_PASSWORD required")

AUTH_USERS: set[int] = set()
USER_CLIENT: TelegramClient | None = None
BOT_APP: Application | None = None

TASKS: dict[str, 'Task'] = {}
TASK_COUNTER = 0
EVENT_LOG: list[dict] = []
MAX_LOG = 100
STATS = {
    'total_sent': 0, 'total_failed': 0,
    'sendget_ok': 0, 'sendget_fail': 0,
    'superask_ok': 0, 'superask_fail': 0,
    'video_ok': 0, 'video_fail': 0,
}

LAST_SUPERASK: dict | None = None

MAX_MEDIA_BYTES = 50 * 1024 * 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_DOWNLOAD_COUNT = 30

SOURCE_TIMEOUT = 150.0
MERGER_TIMEOUT = 240.0
MERGER_PROMPT_MAX = 3800
PREVIEW_LEN = 400

PROCESSING_KEYWORDS = [
    'processing', 'thinking', 'generating', 'creating', 'drawing',
    'rendering', 'crafting', 'composing', 'building', 'loading',
    'please wait', 'hold on', 'one moment', 'working on it', 'working',
    'got it', 'sure thing', 'on it', 'starting to', 'beginning to',
    'let me', "i'll", 'i will', "i'm going to", 'i am going to',
    'جاري', 'انتظر', 'الانتظار', 'لحظة', 'تفكير', 'معالجة',
    'إنشاء', 'توليد', 'رسم', 'تحضير', 'إعداد',
]
PROCESSING_EMOJIS = [
    '🎨', '🖌️', '🖼️', '⏳', '⌛', '🔄', '⚙️', '✍️', '✏️',
    '🛠️', '🔨', '📝', '💭', '🤔', '👨‍🎨', '🎭', '🎬',
]
SUBSTANTIVE_MARKERS = [
    "here's", "here is", "here are", "this is", "that's",
    "your image", "your photo", "your video", "your file",
    "the image", "the photo", "the video",
    "final", "result", "answer", "done!",
    "هذه", "هذا", "الصورة", "النتيجة", "الجواب", "تم",
]
ACTIVE_SENDGETS: set[tuple] = set()


class Task:
    def __init__(self, task_id, chat, message, mode, interval, delay, count, user_id, description):
        self.task_id = task_id
        self.chat = chat
        self.message = message
        self.mode = mode
        self.interval = interval
        self.delay = delay
        self.count = count
        self.user_id = user_id
        self.description = description
        self.sent = 0
        self.failed = 0
        self.running = True
        self.asyncio_task: asyncio.Task | None = None

    def cancel(self):
        self.running = False
        if self.asyncio_task and not self.asyncio_task.done():
            self.asyncio_task.cancel()


def log_event(text: str):
    entry = {'time': datetime.now().strftime('%H:%M:%S'), 'text': text}
    EVENT_LOG.append(entry)
    if len(EVENT_LOG) > MAX_LOG:
        EVENT_LOG.pop(0)
    logger.info(text)


async def notify_user(user_id: int, text: str):
    if BOT_APP:
        try:
            await BOT_APP.bot.send_message(user_id, text)
        except Exception as e:
            logger.warning(f"Failed to notify user: {e}")


def parse_duration(s: str) -> float:
    s = s.strip().lower()
    if s.endswith('ms'):
        return float(s[:-2]) / 1000.0
    if s.endswith('s'):
        return float(s[:-1])
    if s.endswith('m'):
        return float(s[:-1]) * 60.0
    if s.endswith('h'):
        return float(s[:-1]) * 3600.0
    if s.endswith('d'):
        return float(s[:-1]) * 86400.0
    return float(s)


def format_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds*1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.2f}s"
    if seconds < 3600:
        return f"{seconds/60:.2f}m"
    if seconds < 86400:
        return f"{seconds/3600:.2f}h"
    return f"{seconds/86400:.2f}d"


def parse_schedule(parts: list[str]) -> tuple:
    if not parts:
        raise ValueError("جدولة فارغة")
    first = parts[0].lower()
    if first == 'now':
        return ('once', 0.0, 0.0, 1)
    if first == 'once':
        if len(parts) < 2:
            raise ValueError("once يحتاج مدة")
        delay = parse_duration(parts[1])
        return ('once', 0.0, delay, 1)
    if first == 'every':
        if len(parts) < 2:
            raise ValueError("every يحتاج فاصلًا")
        interval = parse_duration(parts[1])
        count = None
        if len(parts) >= 3:
            try:
                count = int(parts[2])
                if count < 1:
                    raise ValueError
            except ValueError:
                raise ValueError(f"عدد غير صحيح: {parts[2]}")
        return ('every', interval, 0.0, count)
    raise ValueError(f"وضع غير معروف: {first}")


async def resolve_chat(chat_input: str):
    chat_input = chat_input.strip()
    if 't.me/' in chat_input and not chat_input.startswith(('http://', 'https://')):
        chat_input = 'https://' + chat_input
    if chat_input.lstrip('-').isdigit():
        try:
            return await USER_CLIENT.get_entity(int(chat_input))
        except Exception:
            pass
    return await USER_CLIENT.get_entity(chat_input)


async def _send_one(task: Task, entity) -> bool:
    while task.running:
        try:
            await USER_CLIENT.send_message(entity, task.message)
            task.sent += 1
            STATS['total_sent'] += 1
            log_event(f"✅ Task #{task.task_id}: أُرسل إلى {task.chat} (sent={task.sent})")
            return True
        except FloodWaitError as e:
            log_event(f"⏳ FloodWait {e.seconds}s — Task #{task.task_id}")
            try:
                await asyncio.sleep(e.seconds + 1)
            except asyncio.CancelledError:
                raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            task.failed += 1
            STATS['total_failed'] += 1
            log_event(f"❌ Task #{task.task_id}: {e}")
            return False
    return False


async def _run_task(task: Task):
    try:
        try:
            entity = await resolve_chat(task.chat)
        except Exception as e:
            log_event(f"❌ Task #{task.task_id}: تعذّر الوصول إلى '{task.chat}': {e}")
            await notify_user(task.user_id, f"❌ المهمة #{task.task_id}: تعذّر الوصول إلى {task.chat}\n{e}")
            return

        if task.mode == 'once':
            if task.delay > 0:
                try:
                    await asyncio.sleep(task.delay)
                except asyncio.CancelledError:
                    raise
            if not task.running:
                return
            await _send_one(task, entity)
        else:
            while task.running:
                if task.count is not None and task.sent >= task.count:
                    break
                if not USER_CLIENT or not USER_CLIENT.is_connected():
                    log_event(f"⚠️ Task #{task.task_id}: USER_CLIENT disconnected")
                    await notify_user(task.user_id, f"⚠️ المهمة #{task.task_id}: الحساب غير متصل.")
                    break
                await _send_one(task, entity)
                if task.count is not None and task.sent >= task.count:
                    break
                if task.interval > 0:
                    try:
                        await asyncio.sleep(task.interval)
                    except asyncio.CancelledError:
                        raise
    except asyncio.CancelledError:
        log_event(f"🛑 Task #{task.task_id} أُلغيت")
    except Exception as e:
        log_event(f"❌ Task #{task.task_id} انهارت: {e}")
    finally:
        task.running = False
        TASKS.pop(str(task.task_id), None)
        log_event(f"🏁 Task #{task.task_id} انتهت (sent={task.sent}, failed={task.failed})")


def is_authenticated(uid):
    return uid in AUTH_USERS


async def require_auth(update, context):
    if is_authenticated(update.effective_user.id):
        return True
    await update.message.reply_text("🔐 هذا البوت محمي بكلمة سر.\nأرسل كلمة السر للوصول.")
    return False


async def health(request):
    return web.Response(text="OK")


async def start_cmd(update, context):
    if is_authenticated(update.effective_user.id):
        await update.message.reply_text("✅ أنت مصادق بالفعل.\nأرسل /help لرؤية الأوامر.")
        return
    await update.message.reply_text("🔐 أهلاً! هذا البوت محمي.\nأرسل كلمة السر للمتابعة:")


async def ping_cmd(update, context):
    if not await require_auth(update, context):
        return
    await update.message.reply_text("🏓 Pong!")


async def help_cmd(update, context):
    if not await require_auth(update, context):
        return
    await update.message.reply_text(
        "📋 الأوامر:\n\n"
        "/send <chat> <schedule> | <message> — إرسال رسالة\n"
        "/sendget <chat> [timeout=60s] | <message> — إرسال وانتظار الرد\n"
        "/superask @b1 & @b2 then @merger : <msg> — دمج آراء عدة بوتات\n"
        "/superask_full — عرض آخر /superask بالتفصيل الكامل\n"
        "/animatedvideo [voice=x] [style=y] <desc> | <narration> — فيديو قصير\n"
        "/ask — اسم بديل لـ /sendget\n"
        "/get <chat> [count] [save] [media] [download] — جلب الرسائل\n"
        "/tasks / /cancel / /stats / /log / /status / /whoami / /logout / /help\n\n"
        "📝 مثال /animatedvideo:\n"
        "/animatedvideo sunset over sea | The sun sets quietly on the ocean\n"
        "/animatedvideo style=anime white cat | A cat plays outside\n"
        "/animatedvideo voice=guy style=pixel space | Stars fill the night sky\n\n"
        "🎤 الأصوات: aria (افتراضي), guy, jenny, ryan, sonia\n"
        "🎨 الستايلات: flat (افتراضي), cartoon, anime, pixel, comic, minimal, "
        "sketch, watercolor, 3d, vector\n"
        "🌍 الصوت والكابشنز بالإنجليزية (Gemini يترجم النص تلقائيًا)\n"
        "✂️ التعليق الصوتي قصير جدًا (5-8 كلمات)"
    )


async def logout_cmd(update, context):
    uid = update.effective_user.id
    if uid in AUTH_USERS:
        AUTH_USERS.discard(uid)
        await update.message.reply_text("✅ تم تسجيل الخروج.")
    else:
        await update.message.reply_text("ℹ️ غير مسجل الدخول.")


async def status_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not USER_CLIENT:
        await update.message.reply_text("❌ عميل المستخدم غير مهيأ.")
        return
    try:
        connected = USER_CLIENT.is_connected()
        authorized = await USER_CLIENT.is_user_authorized()
        if connected and authorized:
            me = await USER_CLIENT.get_me()
            await update.message.reply_text(
                f"✅ متصل ومصادق\nالحساب: {me.first_name} (@{me.username or 'N/A'})\nID: {me.id}"
            )
        elif connected:
            await update.message.reply_text("⚠️ متصل لكن غير مصادق.")
        else:
            await update.message.reply_text("❌ غير متصل.")
    except Exception as e:
        await update.message.reply_text(f"❌ خطأ: {e}")


async def whoami_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text("❌ الحساب غير متصل.")
        return
    me = await USER_CLIENT.get_me()
    phone = f"+{me.phone}" if me.phone else "غير متاح"
    await update.message.reply_text(
        f"👤 الاسم: {me.first_name} {me.last_name or ''}\n"
        f"Username: @{me.username or 'بدون'}\n"
        f"ID: {me.id}\n"
        f"الهاتف: {phone}"
    )


async def send_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text("❌ الحساب الشخصي غير متصل.")
        return

    text = update.message.text or ''
    first_space = text.find(' ')
    rest = text[first_space + 1:].strip() if first_space != -1 else ''

    if '|' not in rest:
        await update.message.reply_text("❌ الصيغة:\n/send <chat> <schedule> | <message>")
        return

    left, message = rest.split('|', 1)
    message = message.strip()
    if not message:
        await update.message.reply_text("❌ الرسالة فارغة.")
        return

    parts = left.strip().split()
    if len(parts) < 2:
        await update.message.reply_text("❌ يجب تحديد الدردشة والجدولة.")
        return

    chat = parts[0]
    schedule_parts = parts[1:]

    try:
        mode, interval, delay, count = parse_schedule(schedule_parts)
    except ValueError as e:
        await update.message.reply_text(f"❌ خطأ في الجدولة: {e}")
        return

    global TASK_COUNTER
    TASK_COUNTER += 1
    tid = TASK_COUNTER

    if mode == 'once':
        desc = f"مرة واحدة {'الآن' if delay == 0 else f'بعد {format_duration(delay)}'}"
    else:
        cnt = f"{count} مرة" if count else "لا نهائي"
        desc = f"متكرر كل {format_duration(interval)} ({cnt})"

    task = Task(tid, chat, message, mode, interval, delay, count, update.effective_user.id, desc)
    TASKS[str(tid)] = task
    task.asyncio_task = asyncio.create_task(_run_task(task))

    await update.message.reply_text(
        f"✅ المهمة #{tid}\n📤 {desc}\n🎯 إلى: {chat}\n\n"
        f"استخدم /tasks للمتابعة، /cancel {tid} للإلغاء."
    )


def _get_sender_name(msg) -> str:
    if msg.sender:
        return (
            getattr(msg.sender, 'first_name', None)
            or getattr(msg.sender, 'title', None)
            or 'Unknown'
        )
    return '?'


def _get_message_text(msg) -> str:
    text = (msg.message or '').strip().replace('\n', ' ')
    if not text and msg.media:
        text = f"[وسائط: {type(msg.media).__name__}]"
    if not text:
        text = "[رسالة فارغة]"
    return text


async def _send_as_text(update, messages, chat_input, media_only):
    MAX_LEN = 4000
    header = f"📬 آخر {len(messages)} رسالة من {chat_input}"
    if media_only:
        header += " (وسائط فقط)"
    header += ":"

    def build_lines(per_msg_limit: int):
        lines = [header, ""]
        for i, msg in enumerate(messages, 1):
            sender = _get_sender_name(msg)
            text = _get_message_text(msg)
            if len(text) > per_msg_limit:
                text = text[:per_msg_limit] + '…'
            lines.append(f"{i}. {sender}: {text}")
        return lines

    for limit in (500, 300, 200, 150, 100, 60, 40, 20):
        result = "\n".join(build_lines(limit))
        if len(result) <= MAX_LEN:
            await update.message.reply_text(result)
            return

    await update.message.reply_text("⚠️ عدد كبير جدًا، سيتم الإرسال على أجزاء.")
    lines = build_lines(40)
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > MAX_LEN:
            if chunk:
                await update.message.reply_text(chunk)
            chunk = line
        else:
            chunk = (chunk + "\n" + line) if chunk else line
    if chunk:
        await update.message.reply_text(chunk)


async def _send_as_txt_file(update, messages, chat_input, media_only):
    lines = [f"# آخر {len(messages)} رسالة من {chat_input}"]
    if media_only:
        lines.append("# وسائط فقط")
    lines.append(f"# التاريخ: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")

    for i, msg in enumerate(messages, 1):
        sender = _get_sender_name(msg)
        text = _get_message_text(msg)
        date_str = msg.date.strftime('%Y-%m-%d %H:%M:%S') if msg.date else '?'
        lines.append(f"[{i}] {date_str}")
        lines.append(f"    من: {sender}")
        lines.append(f"    {text}")
        lines.append("")

    content = "\n".join(lines).encode('utf-8')
    bio = io.BytesIO(content)
    safe_name = chat_input.replace('/', '_').replace('@', '').replace(':', '_')
    bio.name = f"messages_{safe_name}_{len(messages)}.txt"

    caption = f"📄 آخر {len(messages)} رسالة من {chat_input}"
    if media_only:
        caption += " (وسائط فقط)"

    await update.message.reply_document(document=bio, caption=caption)
    log_event(f"📄 /get save: {len(messages)} messages from {chat_input}")


async def _download_and_send_one(update, msg, index):
    try:
        data = await USER_CLIENT.download_media(msg, file=bytes)
        if not data:
            return 'failed'

        size_mb = len(data) / (1024 * 1024)
        if len(data) > MAX_MEDIA_BYTES:
            await update.message.reply_text(
                f"⚠️ #{index}: {size_mb:.1f}MB > 50MB — تخطّي"
            )
            return 'too_big'

        bio = io.BytesIO(data)
        sender = _get_sender_name(msg)
        caption = f"#{index} — {sender}"
        if msg.message:
            text = msg.message.strip()
            if len(text) > 200:
                text = text[:200] + '…'
            caption += f"\n{text}"

        media_type = type(msg.media).__name__

        if media_type == 'MessageMediaPhoto':
            bio.name = f"photo_{index}.jpg"
            if len(data) > MAX_PHOTO_BYTES:
                await update.message.reply_document(document=bio, caption=caption)
            else:
                try:
                    await update.message.reply_photo(photo=bio, caption=caption)
                except Exception:
                    bio.seek(0)
                    await update.message.reply_document(document=bio, caption=caption)

        elif media_type == 'MessageMediaDocument':
            doc = getattr(msg.media, 'document', None)
            mime = (getattr(doc, 'mime_type', '') or '').lower()
            file_name = f"file_{index}.bin"
            if doc and doc.attributes:
                for attr in doc.attributes:
                    if getattr(attr, 'file_name', None):
                        file_name = attr.file_name
                        break
            bio.name = file_name

            if mime.startswith('video/'):
                await update.message.reply_video(video=bio, caption=caption)
            elif mime.startswith('image/'):
                if len(data) > MAX_PHOTO_BYTES:
                    await update.message.reply_document(document=bio, caption=caption)
                else:
                    try:
                        await update.message.reply_photo(photo=bio, caption=caption)
                    except Exception:
                        bio.seek(0)
                        await update.message.reply_document(document=bio, caption=caption)
            elif mime.startswith('audio/'):
                is_voice = False
                if doc and doc.attributes:
                    for attr in doc.attributes:
                        if getattr(attr, 'voice', False):
                            is_voice = True
                            break
                if is_voice:
                    await update.message.reply_voice(voice=bio, caption=caption)
                else:
                    await update.message.reply_audio(audio=bio, caption=caption)
            else:
                await update.message.reply_document(document=bio, caption=caption)
        elif media_type == 'MessageMediaWebPage':
            return 'failed'
        else:
            bio.name = f"media_{index}.bin"
            await update.message.reply_document(document=bio, caption=caption)

        return 'sent'
    except Exception as e:
        logger.error(f"Media download error #{index}: {e}")
        return 'failed'


async def _download_media_batch(update, messages, chat_input, also_save_txt=False):
    media_msgs = [m for m in messages if m.media]
    if not media_msgs:
        await update.message.reply_text("📭 لا توجد وسائط لتحميلها.")
        return

    if also_save_txt:
        await _send_as_txt_file(update, messages, chat_input, True)

    if len(media_msgs) > MAX_DOWNLOAD_COUNT:
        await update.message.reply_text(
            f"⚠️ عدد الوسائط {len(media_msgs)} كبير. سيتم تحميل أول {MAX_DOWNLOAD_COUNT}."
        )
        media_msgs = media_msgs[:MAX_DOWNLOAD_COUNT]

    await update.message.reply_text(
        f"⏳ جاري تحميل {len(media_msgs)} وسائط..."
    )

    sent = skipped = failed = 0
    for i, msg in enumerate(media_msgs, 1):
        try:
            result = await _download_and_send_one(update, msg, i)
            if result == 'sent':
                sent += 1
            elif result == 'too_big':
                skipped += 1
            else:
                failed += 1
        except Exception as e:
            logger.error(f"Download batch error #{i}: {e}")
            failed += 1
        await asyncio.sleep(0.3)

    await update.message.reply_text(
        f"🏁 اكتمل التحميل:\n✅ أُرسل: {sent}\n⚠️ تخطّي: {skipped}\n❌ فشل: {failed}"
    )
    log_event(f"📥 /get download: sent={sent} skipped={skipped} failed={failed} from {chat_input}")


async def get_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text("❌ الحساب الشخصي غير متصل.")
        return

    if not context.args:
        await update.message.reply_text(
            "❌ الصيغة: /get <chat> [count] [save] [media] [download]"
        )
        return

    args = list(context.args)
    save_mode = media_only = download_mode = False

    for flag in ('save', 'media', 'download'):
        while flag in args:
            args.remove(flag)
            if flag == 'save':
                save_mode = True
            elif flag == 'media':
                media_only = True
            elif flag == 'download':
                download_mode = True

    if not args:
        await update.message.reply_text("❌ يجب تحديد المحادثة.")
        return

    chat_input = args[0]
    count = 10
    if len(args) >= 2:
        try:
            count = int(args[1])
            if count < 1 or count > 100:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ العدد 1-100.")
            return

    try:
        entity = await resolve_chat(chat_input)
    except Exception as e:
        await update.message.reply_text(f"❌ تعذّر الوصول إلى '{chat_input}':\n{e}")
        return

    try:
        messages = await USER_CLIENT.get_messages(entity, limit=count)
    except Exception as e:
        await update.message.reply_text(f"❌ خطأ: {e}")
        return

    if media_only or download_mode:
        messages = [m for m in messages if m.media]

    if not messages:
        await update.message.reply_text("📭 لا توجد رسائل مطابقة.")
        return

    messages = list(reversed(messages))

    if download_mode:
        await _download_media_batch(update, messages, chat_input, also_save_txt=save_mode)
    elif save_mode:
        await _send_as_txt_file(update, messages, chat_input, media_only)
    else:
        await _send_as_text(update, messages, chat_input, media_only)


def looks_like_processing(text: str) -> bool:
    if not text:
        return False
    stripped = text.strip()
    if len(stripped) > 150:
        return False
    lower = stripped.lower()

    for marker in SUBSTANTIVE_MARKERS:
        if marker in lower:
            return False

    for kw in PROCESSING_KEYWORDS:
        if kw in lower:
            return True

    if (stripped.endswith('...') or stripped.endswith('…')) and len(stripped) < 100:
        return True

    if len(stripped) < 50:
        for emoji in PROCESSING_EMOJIS:
            if emoji in stripped:
                return True

    return False


def classify_message(msg) -> str:
    text = msg.message or ''
    if msg.media:
        return 'substantive'
    if text and looks_like_processing(text):
        return 'processing'
    return 'substantive'


async def collect_bot_responses(entity, sent_id, timeout=60.0, quiet_period=5.0,
                                progress_callback=None):
    responses = []
    start = asyncio.get_event_loop().time()
    last_received = None
    last_id = sent_id
    last_progress = start
    last_refresh = start

    substantive_ids: set[int] = set()
    processing_ids: set[int] = set()
    REFRESH_INTERVAL = 10.0

    while True:
        now = asyncio.get_event_loop().time()
        elapsed = now - start

        if elapsed > timeout:
            break

        if last_received:
            time_since_last = now - last_received

            if substantive_ids and not processing_ids:
                if time_since_last > quiet_period:
                    break
            elif substantive_ids and processing_ids:
                latest_id = max(substantive_ids | processing_ids)
                if latest_id in substantive_ids and time_since_last > quiet_period:
                    break
                elif time_since_last > 20.0:
                    break

        if progress_callback and not substantive_ids and now - last_progress > 15:
            try:
                await progress_callback(elapsed)
            except Exception:
                pass
            last_progress = now

        try:
            new_msgs = await USER_CLIENT.get_messages(entity, min_id=last_id, limit=10)
            new_msgs = [m for m in new_msgs if not m.out and m.id > last_id]
            if new_msgs:
                new_msgs.sort(key=lambda m: m.id)
                for m in new_msgs:
                    responses.append(m)
                    c = classify_message(m)
                    if c == 'processing':
                        processing_ids.add(m.id)
                        substantive_ids.discard(m.id)
                    else:
                        substantive_ids.add(m.id)
                        processing_ids.discard(m.id)
                last_id = new_msgs[-1].id
                last_received = now
        except Exception as e:
            logger.error(f"Poll error: {e}")

        if responses and now - last_refresh > REFRESH_INTERVAL:
            try:
                ids = [m.id for m in responses]
                fresh = await USER_CLIENT.get_messages(entity, ids=ids)
                if fresh:
                    if not isinstance(fresh, list):
                        fresh = [fresh]
                    fresh = [m for m in fresh if m is not None]
                    fresh.sort(key=lambda m: m.id)
                    if fresh:
                        responses = fresh
                        substantive_ids.clear()
                        processing_ids.clear()
                        for m in fresh:
                            c = classify_message(m)
                            if c == 'processing':
                                processing_ids.add(m.id)
                            else:
                                substantive_ids.add(m.id)
            except Exception as e:
                logger.error(f"Refresh error: {e}")
            last_refresh = now

        await asyncio.sleep(0.5)

    if responses:
        try:
            ids = [m.id for m in responses]
            fresh = await USER_CLIENT.get_messages(entity, ids=ids)
            if fresh:
                if not isinstance(fresh, list):
                    fresh = [fresh]
                fresh = [m for m in fresh if m is not None]
                fresh.sort(key=lambda m: m.id)
                if fresh:
                    responses = fresh
        except Exception as e:
            logger.error(f"Final refresh error: {e}")

    substantive = []
    processing = []
    for m in responses:
        c = classify_message(m)
        if c == 'processing':
            processing.append(m)
        else:
            substantive.append(m)

    return {'all': responses, 'substantive': substantive, 'processing': processing}


async def run_single_ask(entity, chat_name, message, timeout, progress_callback=None):
    try:
        sent = await USER_CLIENT.send_message(entity, message)
    except FloodWaitError as e:
        try:
            await asyncio.sleep(e.seconds + 1)
            sent = await USER_CLIENT.send_message(entity, message)
        except Exception as e2:
            return {'error': f"FloodWait ثم فشل: {e2}", 'substantive': [], 'processing': []}
    except Exception as e:
        return {'error': str(e), 'substantive': [], 'processing': []}

    result = await collect_bot_responses(
        entity, sent.id, timeout=timeout, quiet_period=5.0,
        progress_callback=progress_callback
    )
    return result


async def sendget_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text("❌ الحساب الشخصي غير متصل.")
        return

    text = update.message.text or ''
    first_space = text.find(' ')
    rest = text[first_space + 1:].strip() if first_space != -1 else ''

    if '|' not in rest:
        await update.message.reply_text(
            "❌ الصيغة:\n/sendget <chat> [timeout=60s] | <message>"
        )
        return

    left, message = rest.split('|', 1)
    message = message.strip()
    if not message:
        await update.message.reply_text("❌ الرسالة فارغة.")
        return

    parts = left.strip().split()
    if not parts:
        await update.message.reply_text("❌ يجب تحديد الدردشة/البوت.")
        return

    chat_input = parts[0]
    timeout = 60.0

    for p in parts[1:]:
        if p.lower().startswith('timeout='):
            try:
                timeout = parse_duration(p[8:])
                if timeout < 1 or timeout > 600:
                    raise ValueError("timeout must be 1-600s")
            except ValueError as e:
                await update.message.reply_text(f"❌ timeout غير صحيح: {e}")
                return
        else:
            await update.message.reply_text(f"❌ معامل غير معروف: {p}")
            return

    key = (update.effective_user.id, chat_input)
    if key in ACTIVE_SENDGETS:
        await update.message.reply_text("⚠️ لديك عملية جارية مع هذا الهدف.")
        return

    try:
        entity = await resolve_chat(chat_input)
    except Exception as e:
        await update.message.reply_text(f"❌ تعذّر الوصول إلى '{chat_input}':\n{e}")
        return

    ACTIVE_SENDGETS.add(key)
    try:
        sent = await USER_CLIENT.send_message(entity, message)
        progress_msg = await update.message.reply_text(
            f"📤 أُرسلت الرسالة إلى {chat_input}\n"
            f"⏳ جاري الانتظار (حد أقصى: {int(timeout)}s)..."
        )

        async def on_progress(elapsed):
            try:
                await progress_msg.edit_text(
                    f"⏳ ما زال ينتظر... ({int(elapsed)}s / {int(timeout)}s)"
                )
            except Exception:
                pass

        result = await collect_bot_responses(
            entity, sent.id, timeout=timeout, quiet_period=5.0,
            progress_callback=on_progress
        )

        try:
            await progress_msg.delete()
        except Exception:
            pass

        substantive = result['substantive']
        processing = result['processing']

        if not substantive and not processing:
            STATS['sendget_fail'] += 1
            await update.message.reply_text(
                f"⏱️ انتهى الوقت ({int(timeout)}s) بدون رد من {chat_input}."
            )
            log_event(f"⏱️ /sendget: no response from {chat_input}")
            return

        if not substantive and processing:
            STATS['sendget_fail'] += 1
            await update.message.reply_text(
                f"⚠️ البوت ردّ برسالة 'جاري المعالجة' لكن لم يُرسل نتيجة نهائية خلال {int(timeout)}s."
            )
            for m in processing:
                try:
                    await update.message.reply_text(f"• {m.message}")
                except Exception:
                    pass
            return

        summary_parts = []
        if processing:
            summary_parts.append(f"{len(processing)} معالجة")
        summary_parts.append(f"{len(substantive)} نهائي")
        summary = "، ".join(summary_parts)

        await update.message.reply_text(
            f"📥 استُلم رد من {chat_input} ({summary}):"
        )

        text_responses = [m for m in substantive if not m.media and m.message]
        media_responses = [m for m in substantive if m.media]

        total = len(text_responses)
        for i, msg in enumerate(text_responses, 1):
            prefix = f"[{i}/{total}]\n" if total > 1 else ""
            body = prefix + msg.message
            try:
                if len(body) <= 4000:
                    await update.message.reply_text(body)
                else:
                    if prefix:
                        await update.message.reply_text(prefix.rstrip())
                    for j in range(0, len(msg.message), 4000):
                        await update.message.reply_text(msg.message[j:j + 4000])
            except Exception as e:
                logger.error(f"Forward text error: {e}")
            await asyncio.sleep(0.2)

        if media_responses:
            await update.message.reply_text(
                f"📎 جاري تحميل {len(media_responses)} وسائط..."
            )
            for i, msg in enumerate(media_responses, 1):
                try:
                    await _download_and_send_one(update, msg, i)
                except Exception as e:
                    logger.error(f"Forward media #{i} error: {e}")
                await asyncio.sleep(0.3)

        STATS['sendget_ok'] += 1
        log_event(f"✅ /sendget: {len(substantive)} substantive from {chat_input}")

    finally:
        ACTIVE_SENDGETS.discard(key)


def build_merger_prompt(original_message: str, source_responses: list[tuple[str, str]]) -> str:
    header = (
        "لدي سؤال وآراء من عدة نماذج ذكاء اصطناعي.\n"
        "مهمتك: دمج هذه الآراء في جواب واحد نهائي عالي الجودة.\n\n"
    )
    footer = (
        "\n═══ التعليمات الصارمة ═══\n"
        "1. احتفظ بكل نقطة فريدة وردت في أي إجابة — لا تحذف معلومة مهمة\n"
        "2. إن تعارضت الإجابات، اختر الأصح وصحح الأخطاء\n"
        "3. نظّم الإجابة النهائية بشكل منطقي وسلس\n"
        "4. ⚠️ مهم جدًا: لا تكتب جوابًا جديدًا من عندك — مهمتك الدمج لا الإضافة\n"
        "5. يمكنك إضافة تعليق قصير جدًا (سطر أو سطرين كحد أقصى) إن رأيت ضرورة\n"
        "6. الإجابة النهائية يجب أن تكون بحجم مشابه للإجابات المصدرية (لا أطول بكثير)\n"
        "7. أعطني الإجابة النهائية مباشرة بدون مقدمات أو شرح\n"
    )

    question_block = f"═══ السؤال ═══\n{original_message}\n\n"

    available = MERGER_PROMPT_MAX - len(header) - len(footer) - len(question_block)

    if available < 300:
        max_q = MERGER_PROMPT_MAX - len(header) - len(footer) - 400
        if max_q < 100:
            max_q = 100
        original_message = original_message[:max_q] + '…'
        question_block = f"═══ السؤال ═══\n{original_message}\n\n"
        available = MERGER_PROMPT_MAX - len(header) - len(footer) - len(question_block)

    per_source = max(200, available // max(1, len(source_responses)) - 100)

    parts = [header, question_block]
    for i, (bot_name, resp) in enumerate(source_responses, 1):
        if len(resp) > per_source:
            resp = resp[:per_source] + '…'
        parts.append(f"═══ إجابة {i} (من {bot_name}) ═══\n{resp}\n")

    parts.append(footer)
    result = "\n".join(parts)

    if len(result) > MERGER_PROMPT_MAX:
        result = result[:MERGER_PROMPT_MAX - 20] + '\n... (مقتطع)'

    return result


async def superask_cmd(update, context):
    global LAST_SUPERASK

    if not await require_auth(update, context):
        return
    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text("❌ الحساب الشخصي غير متصل.")
        return

    text = update.message.text or ''
    first_space = text.find(' ')
    rest = text[first_space + 1:].strip() if first_space != -1 else ''

    if ' : ' in rest:
        left, message = rest.split(' : ', 1)
    elif ':' in rest:
        left, message = rest.split(':', 1)
    else:
        await update.message.reply_text(
            "❌ الصيغة:\n"
            "/superask @bot1 & @bot2 then @merger : <message>"
        )
        return

    message = message.strip()
    if not message:
        await update.message.reply_text("❌ الرسالة فارغة.")
        return

    left = left.strip()
    if ' then ' not in left.lower():
        await update.message.reply_text(
            "❌ يجب استخدام ' then ' لفصل المصادر عن بوت الدمج."
        )
        return

    parts = re.split(r'\s+then\s+', left, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        await update.message.reply_text("❌ صيغة 'then' غير صحيحة.")
        return

    sources_str, merger_str = parts[0].strip(), parts[1].strip()
    if not sources_str or not merger_str:
        await update.message.reply_text("❌ يجب تحديد المصادر وبوت الدمج.")
        return

    source_bots = [s.strip() for s in sources_str.split('&') if s.strip()]
    if len(source_bots) < 2:
        await update.message.reply_text("❌ يجب تحديد بوتين على الأقل مفصولين بـ &.")
        return

    merger_bot = merger_str.split()[0]

    if merger_bot in source_bots:
        await update.message.reply_text("❌ بوت الدمج يجب أن يكون مختلفًا عن المصادر.")
        return

    key = (update.effective_user.id, 'superask')
    if key in ACTIVE_SENDGETS:
        await update.message.reply_text("⚠️ لديك عملية superask جارية.")
        return

    ACTIVE_SENDGETS.add(key)
    start_time = time.time()
    try:
        source_entities = []
        for bot in source_bots:
            try:
                entity = await resolve_chat(bot)
                source_entities.append((bot, entity))
            except Exception as e:
                await update.message.reply_text(f"❌ تعذّر الوصول إلى {bot}:\n{e}")
                return

        try:
            merger_entity = await resolve_chat(merger_bot)
        except Exception as e:
            await update.message.reply_text(f"❌ تعذّر الوصول إلى {merger_bot}:\n{e}")
            return

        status_msg = await update.message.reply_text(
            f"🚀 /superask\n"
            f"📡 المصادر ({len(source_bots)}): {', '.join(source_bots)}\n"
            f"🧠 الدمج عبر: {merger_bot}\n"
            f"⏳ جاري الإرسال..."
        )

        completed_bots = []
        all_bot_names = [b for b, _ in source_entities]

        async def ask_source_with_status(name, entity):
            result = await run_single_ask(entity, name, message, SOURCE_TIMEOUT)
            completed_bots.append(name)
            remaining = [b for b in all_bot_names if b not in completed_bots]
            try:
                status_lines = [
                    "🚀 /superask",
                    f"📡 المصادر: {len(completed_bots)}/{len(source_bots)}",
                    f"✅ تم: {', '.join(completed_bots)}",
                ]
                if remaining:
                    status_lines.append(f"⏳ ينتظر: {', '.join(remaining)}")
                else:
                    status_lines.append("⏳ جاري التحضير للدمج...")
                await status_msg.edit_text("\n".join(status_lines))
            except Exception:
                pass
            return result

        results = await asyncio.gather(
            *[ask_source_with_status(name, entity) for name, entity in source_entities],
            return_exceptions=True
        )

        responses_for_merge = []
        per_bot_failed = []

        for (bot_name, _), res in zip(source_entities, results):
            if isinstance(res, Exception):
                per_bot_failed.append((bot_name, str(res)))
                continue
            if isinstance(res, dict) and res.get('error'):
                per_bot_failed.append((bot_name, res['error']))
                continue

            substantive = res.get('substantive', [])
            if not substantive:
                per_bot_failed.append((bot_name, "لا رد نهائي"))
                continue

            texts = []
            for m in substantive:
                if m.message and not m.media:
                    texts.append(m.message.strip())

            if not texts:
                per_bot_failed.append((bot_name, "ردود بدون نص"))
                continue

            combined = "\n".join(texts)
            responses_for_merge.append((bot_name, combined))

        if len(responses_for_merge) < 2:
            STATS['superask_fail'] += 1
            try:
                await status_msg.edit_text(
                    f"❌ لم يكتمل /superask\n"
                    f"نجح: {len(responses_for_merge)}/{len(source_bots)}\n"
                    f"فشل: {', '.join([b for b, _ in per_bot_failed])}\n\n"
                    f"يحتاج ردين على الأقل للدمج."
                )
            except Exception:
                pass
            log_event(f"❌ /superask: only {len(responses_for_merge)} responses")
            return

        merger_prompt = build_merger_prompt(message, responses_for_merge)

        try:
            await status_msg.edit_text(
                f"✅ استُلمت {len(responses_for_merge)} إجابة\n"
                f"⏳ إرسال إلى {merger_bot} للدمج (أقصى: {int(MERGER_TIMEOUT)}s)..."
            )
        except Exception:
            pass

        merger_result = await run_single_ask(
            merger_entity, merger_bot, merger_prompt, MERGER_TIMEOUT
        )

        if isinstance(merger_result, dict) and merger_result.get('error'):
            STATS['superask_fail'] += 1
            try:
                await status_msg.edit_text(f"❌ فشل الدمج: {merger_result['error']}")
            except Exception:
                pass
            return

        merger_substantive = merger_result.get('substantive', [])
        merger_texts = []
        for m in merger_substantive:
            if m.message:
                merger_texts.append(m.message.strip())

        if not merger_texts:
            STATS['superask_fail'] += 1
            try:
                await status_msg.edit_text(
                    f"⚠️ {merger_bot} لم يُرجع رد نهائي للدمج."
                )
            except Exception:
                pass
            return

        final_answer = "\n".join(merger_texts)
        elapsed = time.time() - start_time

        total_source_chars = sum(len(r) for _, r in responses_for_merge)
        merger_chars = len(final_answer)
        over_added = merger_chars > total_source_chars * 1.1

        LAST_SUPERASK = {
            'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'question': message,
            'sources': responses_for_merge,
            'merger': merger_bot,
            'final': final_answer,
            'elapsed': elapsed,
            'failed': [b for b, _ in per_bot_failed],
        }

        try:
            await status_msg.delete()
        except Exception:
            pass

        await update.message.reply_text(
            f"✅ اكتمل /superask في {elapsed:.1f}ث\n"
            f"📥 استُلمت {len(responses_for_merge)} إجابة\n"
            f"🧠 تم الدمج عبر: {merger_bot}\n"
            f"📊 حجم الدمج: {merger_chars} حرف / المصادر: {total_source_chars} حرف"
        )

        if over_added:
            await update.message.reply_text(
                f"⚠️ الرد المدمج أطول من المصادر بنسبة {(merger_chars/total_source_chars - 1)*100:.0f}% — "
                f"قد يكون أضاف محتوى."
            )

        if per_bot_failed:
            await update.message.reply_text(
                f"⚠️ مصادر فشلت: {', '.join([b for b, _ in per_bot_failed])}"
            )

        for bot_name, resp in responses_for_merge:
            if len(resp) > PREVIEW_LEN:
                preview = resp[:PREVIEW_LEN] + (
                    f"\n…\n[كامل: {len(resp)} حرف — استخدم /superask_full]"
                )
            else:
                preview = resp
            try:
                await update.message.reply_text(
                    f"💬 من {bot_name} ({len(resp)} حرف):\n{preview}"
                )
            except Exception:
                pass
            await asyncio.sleep(0.3)

        await update.message.reply_text("🎯 الإجابة النهائية:")
        if len(final_answer) <= 4000:
            await update.message.reply_text(final_answer)
        else:
            for i in range(0, len(final_answer), 4000):
                await update.message.reply_text(final_answer[i:i + 4000])
                await asyncio.sleep(0.3)

        STATS['superask_ok'] += 1
        log_event(
            f"✅ /superask: {len(responses_for_merge)} sources → {merger_bot} "
            f"({elapsed:.1f}s)"
        )

    finally:
        ACTIVE_SENDGETS.discard(key)


async def superask_full_cmd(update, context):
    if not await require_auth(update, context):
        return

    if LAST_SUPERASK is None:
        await update.message.reply_text(
            "📋 لا يوجد /superask سابق.\n"
            "استخدم /superask أولًا."
        )
        return

    data = LAST_SUPERASK

    header = (
        f"📋 آخر /superask\n"
        f"⏰ {data['timestamp']}\n"
        f"⏱️ استغرق: {data['elapsed']:.1f}ث\n"
        f"🧠 الدمج عبر: {data['merger']}\n"
    )
    if data.get('failed'):
        header += f"⚠️ مصادر فشلت: {', '.join(data['failed'])}\n"

    await update.message.reply_text(header)

    q = data['question']
    await update.message.reply_text(f"❓ السؤال:\n{q}")

    for bot_name, resp in data['sources']:
        await update.message.reply_text(
            f"━━━ 💬 {bot_name} ({len(resp)} حرف) ━━━"
        )
        if len(resp) <= 4000:
            await update.message.reply_text(resp)
        else:
            for i in range(0, len(resp), 4000):
                await update.message.reply_text(resp[i:i + 4000])
                await asyncio.sleep(0.3)
        await asyncio.sleep(0.3)

    final = data['final']
    await update.message.reply_text(
        f"━━━ 🎯 الإجابة النهائية ({len(final)} حرف) ━━━"
    )
    if len(final) <= 4000:
        await update.message.reply_text(final)
    else:
        for i in range(0, len(final), 4000):
            await update.message.reply_text(final[i:i + 4000])
            await asyncio.sleep(0.3)


async def animatedvideo_cmd(update, context):
    if not await require_auth(update, context):
        return

    text = update.message.text or ''
    first_space = text.find(' ')
    rest = text[first_space + 1:].strip() if first_space != -1 else ''

    if not rest:
        voices_list = ", ".join(AVAILABLE_VOICES.keys())
        styles_list = ", ".join(STYLES.keys())
        await update.message.reply_text(
            "🎬 الصيغة:\n"
            "/animatedvideo [voice=اسم] [style=اسم] <وصف الصورة> | <النص>\n\n"
            "أمثلة:\n"
            "/animatedvideo sunset over sea | The sun sets quietly on the ocean\n"
            "/animatedvideo style=anime white cat | A cat plays outside\n"
            "/animatedvideo voice=guy style=pixel space | Stars fill the night sky\n\n"
            f"🎤 الأصوات: {voices_list}\n"
            f"الافتراضي: {DEFAULT_VOICE_KEY}\n\n"
            f"🎨 الستايلات: {styles_list}\n"
            f"الافتراضي: {DEFAULT_STYLE} (Flat Design — بسيط، بعيد عن الواقعية)\n\n"
            "💡 التعليق الصوتي قصير جدًا (5-8 كلمات) — Gemini يحوّله للإنجليزية\n"
            "💡 يمكنك كتابة الوصف والنص بأي لغة — Gemini يترجمها"
        )
        return

    voice_key = DEFAULT_VOICE_KEY
    style_key = DEFAULT_STYLE

    while True:
        rest_lower = rest.lower()
        if rest_lower.startswith('voice='):
            end = rest.find(' ')
            if end != -1:
                vname = rest[6:end].strip().lower()
                rest = rest[end + 1:].strip()
                if vname in AVAILABLE_VOICES:
                    voice_key = vname
                else:
                    await update.message.reply_text(
                        f"⚠️ صوت غير معروف: {vname}\n"
                        f"المتاح: {', '.join(AVAILABLE_VOICES.keys())}"
                    )
                    return
            else:
                await update.message.reply_text("❌ صيغة voice= غير صحيحة.")
                return
        elif rest_lower.startswith('style='):
            end = rest.find(' ')
            if end != -1:
                sname = rest[6:end].strip().lower()
                rest = rest[end + 1:].strip()
                if sname in STYLES:
                    style_key = sname
                else:
                    await update.message.reply_text(
                        f"⚠️ ستايل غير معروف: {sname}\n"
                        f"المتاح: {', '.join(STYLES.keys())}"
                    )
                    return
            else:
                await update.message.reply_text("❌ صيغة style= غير صحيحة.")
                return
        else:
            break

    voice = AVAILABLE_VOICES[voice_key]

    if '|' in rest:
        image_desc, narration = rest.split('|', 1)
        image_desc = image_desc.strip()
        narration = narration.strip()
    else:
        image_desc = rest.strip()
        narration = rest.strip()

    if not image_desc or not narration:
        await update.message.reply_text("❌ يجب إدخال الوصف والنص.")
        return

    if len(narration) > 800:
        await update.message.reply_text(
            f"⚠️ النص طويل ({len(narration)} حرف). الحد الأقصى 800."
        )
        return

    if not GEMINI_API_KEY:
        await update.message.reply_text(
            "⚠️ GEMINI_API_KEY غير مضبوط.\n"
            "سيُستخدم الوصف والنص كما هما (بدون تحسين)."
        )

    status_msg = await update.message.reply_text(
        f"🎬 بدء الإنتاج...\n🎤 الصوت: {voice_key} | 🎨 الستايل: {style_key}"
    )

    async def progress_update(msg):
        try:
            await status_msg.edit_text(msg)
        except Exception:
            pass

    try:
        start = time.time()
        result = await generate_full_video(
            image_desc, narration, voice, style_key, progress_update
        )
        elapsed = time.time() - start

        await progress_update("📤 جاري الإرسال...")

        video_bio = io.BytesIO(result["video"])
        video_bio.name = "video.mp4"

        caption_lines = [
            f"🎬 فيديو جاهز ({result['duration']:.1f}s)",
            f"🎤 الصوت: {voice_key}",
            f"🎨 الستايل: {STYLES[style_key]['label']} ({style_key})",
            f"⏱️ الإنتاج: {elapsed:.1f}ث",
            f"📊 الحجم: {len(result['video']) / 1024:.0f} KB",
            f"📝 الكابشنز: {result['caption_method']}",
            f"🗣️ النص: {result['narration'][:60]}{'...' if len(result['narration']) > 60 else ''}",
        ]
        if not result["has_captions"]:
            caption_lines.append("⚠️ لا توجد كابشنز (فلاتر غير متاحة)")
        caption = "\n".join(caption_lines)

        await update.message.reply_video(
            video=video_bio,
            caption=caption,
            supports_streaming=True,
        )

        try:
            await status_msg.delete()
        except Exception:
            pass

        STATS['video_ok'] += 1
        log_event(
            f"✅ /animatedvideo: {elapsed:.1f}s, style={style_key}, "
            f"voice={voice_key}, captions={result['caption_method']}"
        )

    except Exception as e:
        logger.error(f"Animated video error: {e}", exc_info=True)
        STATS['video_fail'] += 1
        try:
            await status_msg.edit_text(f"❌ فشل الإنتاج:\n{str(e)[:500]}")
        except Exception:
            pass
        log_event(f"❌ /animatedvideo: {str(e)[:200]}")


async def tasks_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not TASKS:
        await update.message.reply_text("📋 لا توجد مهام نشطة.")
        return
    lines = ["📋 المهام النشطة:"]
    for tid, task in list(TASKS.items()):
        status = "🟢" if task.running else "🔴"
        sent = f"{task.sent}" + (f"/{task.count}" if task.count else "")
        lines.append(
            f"\n{status} #{tid} — {task.description}\n"
            f"   إلى: {task.chat}\n"
            f"   أُرسل: {sent} | فشل: {task.failed}"
        )
    await update.message.reply_text("\n".join(lines))


async def cancel_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not context.args:
        await update.message.reply_text("❌ استخدم: /cancel <id> أو /cancel all")
        return
    arg = context.args[0].lower()
    if arg == 'all':
        n = len(TASKS)
        for t in list(TASKS.values()):
            t.cancel()
        TASKS.clear()
        await update.message.reply_text(f"✅ تم إلغاء {n} مهمة.")
        return
    if arg in TASKS:
        t = TASKS.pop(arg)
        t.cancel()
        await update.message.reply_text(f"✅ تم إلغاء المهمة #{arg}.")
    else:
        await update.message.reply_text(f"❌ المهمة #{arg} غير موجودة.")


async def stats_cmd(update, context):
    if not await require_auth(update, context):
        return
    active = len([t for t in TASKS.values() if t.running])
    await update.message.reply_text(
        f"📊 الإحصائيات:\n\n"
        f"📤 رسائل مُرسلة: {STATS['total_sent']}\n"
        f"❌ فشل إرسال: {STATS['total_failed']}\n"
        f"🔄 /sendget نجح: {STATS['sendget_ok']}\n"
        f"🔄 /sendget فشل: {STATS['sendget_fail']}\n"
        f"🧠 /superask نجح: {STATS['superask_ok']}\n"
        f"🧠 /superask فشل: {STATS['superask_fail']}\n"
        f"🎬 /animatedvideo نجح: {STATS['video_ok']}\n"
        f"🎬 /animatedvideo فشل: {STATS['video_fail']}\n"
        f"🟢 مهام نشطة: {active}"
    )


async def log_cmd(update, context):
    if not await require_auth(update, context):
        return
    if not EVENT_LOG:
        await update.message.reply_text("📋 لا توجد أحداث.")
        return
    n = 20
    if context.args:
        try:
            n = min(50, max(1, int(context.args[0])))
        except ValueError:
            pass
    recent = EVENT_LOG[-n:]
    lines = [f"[{e['time']}] {e['text']}" for e in recent]
    text = "📋 آخر الأحداث:\n\n" + "\n".join(lines)
    if len(text) > 4000:
        text = text[:4000] + "\n... (مقطوع)"
    await update.message.reply_text(text)


async def handle_text(update, context):
    uid = update.effective_user.id
    text = update.message.text
    if not is_authenticated(uid):
        if text == BOT_PASSWORD:
            AUTH_USERS.add(uid)
            await update.message.reply_text("✅ تم التحقق!\nأرسل /help لرؤية الأوامر.")
        else:
            await update.message.reply_text("❌ كلمة سر خاطئة.")
        return
    await update.message.reply_text("❓ أمر غير معروف. استخدم /help.")


async def init_user_client():
    global USER_CLIENT
    session_str = os.environ.get('TELETHON_SESSION', '').strip()
    if not session_str:
        logger.warning("⚠️ TELETHON_SESSION not set")
        return
    try:
        api_id = int(os.environ.get('API_ID', '0'))
        api_hash = os.environ.get('API_HASH', '')
    except ValueError:
        logger.error("❌ Invalid API_ID/API_HASH")
        return
    try:
        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            logger.info(f"✅ User client connected as {me.first_name} (@{me.username or 'N/A'})")
            USER_CLIENT = client
        else:
            logger.error("❌ Session not authorized")
            await client.disconnect()
    except Exception as e:
        logger.error(f"❌ Failed to connect user client: {e}")


async def run_web_server():
    app = web.Application()
    app.router.add_get('/', health)
    app.router.add_get('/health', health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get('PORT', 8080))
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()
    logger.info(f"✅ Web server listening on port {port}")


async def main():
    global BOT_APP
    await run_web_server()
    asyncio.create_task(init_user_client())
    asyncio.create_task(init_video_support())

    application = Application.builder().token(BOT_TOKEN).build()
    BOT_APP = application

    application.add_handler(CommandHandler("start", start_cmd))
    application.add_handler(CommandHandler("ping", ping_cmd))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("logout", logout_cmd))
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(CommandHandler("whoami", whoami_cmd))
    application.add_handler(CommandHandler("send", send_cmd))
    application.add_handler(CommandHandler("sendget", sendget_cmd))
    application.add_handler(CommandHandler("superask", superask_cmd))
    application.add_handler(CommandHandler("superask_full", superask_full_cmd))
    application.add_handler(CommandHandler("animatedvideo", animatedvideo_cmd))
    application.add_handler(CommandHandler("ask", sendget_cmd))
    application.add_handler(CommandHandler("get", get_cmd))
    application.add_handler(CommandHandler("tasks", tasks_cmd))
    application.add_handler(CommandHandler("cancel", cancel_cmd))
    application.add_handler(CommandHandler("stats", stats_cmd))
    application.add_handler(CommandHandler("log", log_cmd))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    logger.info("✅ Bot polling started")

    await asyncio.Event().wait()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Shutting down...")
