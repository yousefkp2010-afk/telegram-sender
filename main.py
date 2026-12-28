import asyncio
import html
import logging
import os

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
from telethon.errors import SessionPasswordNeededError

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get('BOT_TOKEN')
BOT_PASSWORD = os.environ.get('BOT_PASSWORD', '')

if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN environment variable is required")
if not BOT_PASSWORD:
    raise ValueError("❌ BOT_PASSWORD environment variable is required")

AUTH_USERS: set[int] = set()
USER_CLIENT: TelegramClient | None = None
login_sessions: dict[int, dict] = {}


def is_authenticated(user_id: int) -> bool:
    return user_id in AUTH_USERS


async def require_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if is_authenticated(update.effective_user.id):
        return True
    await update.message.reply_text(
        "🔐 هذا البوت محمي بكلمة سر.\nأرسل كلمة السر للوصول."
    )
    return False


async def health(request):
    return web.Response(text="OK")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_authenticated(update.effective_user.id):
        await update.message.reply_text(
            "✅ أنت مصادق بالفعل.\nأرسل /help لرؤية الأوامر."
        )
        return
    await update.message.reply_text(
        "🔐 أهلاً! هذا البوت محمي.\nأرسل كلمة السر للمتابعة:"
    )


async def ping_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return
    await update.message.reply_text("🏓 Pong!")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return
    await update.message.reply_text(
        "📋 الأوامر المتاحة:\n\n"
        "/start - بدء\n"
        "/ping - اختبار الاتصال\n"
        "/login - ربط حسابك الشخصي (Telethon)\n"
        "/whoami - عرض معلومات حسابك الشخصي\n"
        "/cancel - إلغاء عملية تسجيل الدخول\n"
        "/logout - تسجيل الخروج من البوت\n"
        "/help - هذه القائمة"
    )


async def logout_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id in AUTH_USERS:
        AUTH_USERS.discard(user_id)
        await update.message.reply_text(
            "✅ تم تسجيل الخروج. أرسل كلمة السر مرة أخرى للدخول."
        )
    else:
        await update.message.reply_text("ℹ️ أنت غير مسجل الدخول أصلًا.")


async def login_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return
    user_id = update.effective_user.id

    if USER_CLIENT and await USER_CLIENT.is_user_authorized():
        me = await USER_CLIENT.get_me()
        await update.message.reply_text(
            f"✅ أنت مسجل الدخول بالفعل كـ {me.first_name} "
            f"(@{me.username or 'بدون'})."
        )
        return

    if user_id in login_sessions:
        await update.message.reply_text(
            "⚠️ لديك عملية تسجيل دخول قيد التنفيذ.\n"
            "أكملها أو أرسل /cancel لإلغائها."
        )
        return

    api_id = os.environ.get('API_ID', '').strip()
    api_hash = os.environ.get('API_HASH', '').strip()
    if not api_id or not api_hash:
        await update.message.reply_text(
            "❌ API_ID أو API_HASH غير مضبوطين في متغيرات البيئة.\n"
            "أضفهما في Render ثم أعد المحاولة."
        )
        return

    login_sessions[user_id] = {"step": "phone"}
    await update.message.reply_text(
        "📱 أرسل رقم هاتفك بالصيغة الدولية.\nمثال: +963912345678"
    )


async def whoami_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return

    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text(
            "❌ حساب المستخدم غير متصل.\nأرسل /login للمصادقة."
        )
        return

    me = await USER_CLIENT.get_me()
    phone = f"+{me.phone}" if me.phone else "غير متاح"
    await update.message.reply_text(
        f"👤 مسجل الدخول كـ:\n"
        f"الاسم: {me.first_name} {me.last_name or ''}\n"
        f"اسم المستخدم: @{me.username or 'بدون'}\n"
        f"المعرّف: {me.id}\n"
        f"الهاتف: {phone}"
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return
    user_id = update.effective_user.id

    if user_id in login_sessions:
        state = login_sessions.pop(user_id)
        if state.get('client'):
            try:
                await state['client'].disconnect()
            except Exception:
                pass
        await update.message.reply_text("✅ تم إلغاء عملية تسجيل الدخول.")
    else:
        await update.message.reply_text(
            "ℹ️ لا توجد عملية تسجيل دخول قيد التنفيذ."
        )


async def handle_login_step(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    user_id = update.effective_user.id
    state = login_sessions[user_id]
    step = state["step"]

    if step == "phone":
        phone = text.strip()
        if not phone.startswith("+") or len(phone) < 8:
            await update.message.reply_text(
                "❌ الرقم يجب أن يبدأ بـ + ويتضمن رمز الدولة.\n"
                "مثال: +963912345678"
            )
            return

        api_id = int(os.environ.get('API_ID', '0'))
        api_hash = os.environ.get('API_HASH', '')
        client = TelegramClient(StringSession(), api_id, api_hash)
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
            state["phone"] = phone
            state["client"] = client
            state["phone_code_hash"] = sent.phone_code_hash
            state["step"] = "code"
            await update.message.reply_text(
                "📨 تم إرسال الرمز!\n"
                "أرسل الرمز الذي وصلك (عادة 5 أرقام)."
            )
        except Exception as e:
            try:
                await client.disconnect()
            except Exception:
                pass
            login_sessions.pop(user_id, None)
            await update.message.reply_text(f"❌ خطأ: {e}")

    elif step == "code":
        code = text.strip().replace(" ", "").replace("-", "")
        client = state["client"]
        try:
            await client.sign_in(
                phone=state["phone"],
                code=code,
                phone_code_hash=state["phone_code_hash"]
            )
            await complete_login(update, user_id, client)
        except SessionPasswordNeededError:
            state["step"] = "password"
            await update.message.reply_text(
                "🔐 المصادقة الثنائية (2FA) مفعّلة.\n"
                "أرسل كلمة مرور 2FA الخاصة بك."
            )
        except Exception as e:
            try:
                await client.disconnect()
            except Exception:
                pass
            login_sessions.pop(user_id, None)
            await update.message.reply_text(f"❌ خطأ: {e}")

    elif step == "password":
        password = text
        client = state["client"]
        try:
            await client.sign_in(password=password)
            await complete_login(update, user_id, client)
        except Exception as e:
            try:
                await client.disconnect()
            except Exception:
                pass
            login_sessions.pop(user_id, None)
            await update.message.reply_text(f"❌ خطأ: {e}")


async def complete_login(update, user_id, client):
    session_str = client.session.save()
    try:
        await client.disconnect()
    except Exception:
        pass
    login_sessions.pop(user_id, None)

    escaped = html.escape(session_str)
    api_id = html.escape(os.environ.get('API_ID', ''))
    api_hash = html.escape(os.environ.get('API_HASH', ''))

    await update.message.reply_text(
        f"✅ تم تسجيل الدخول بنجاح!\n\n"
        f"📋 نص الجلسة (انسخه بحذر):\n\n"
        f"<code>{escaped}</code>\n\n"
        f"⚠️ الخطوات التالية:\n"
        f"1. انسخ النص أعلاه\n"
        f"2. اذهب إلى Render → telegram-sender → Environment\n"
        f"3. أضف متغيرًا: <code>TELETHON_SESSION</code> = النص المنسوخ\n"
        f"4. تأكد من وجود: <code>API_ID</code>={api_id} و <code>API_HASH</code>={api_hash}\n"
        f"5. احفظ (Render سيعيد النشر تلقائيًا)\n\n"
        f"حتى ذلك الحين، الإرسال لن يعمل.",
        parse_mode="HTML"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text

    if user_id in login_sessions:
        await handle_login_step(update, context, text)
        return

    if not is_authenticated(user_id):
        if text == BOT_PASSWORD:
            AUTH_USERS.add(user_id)
            logger.info(f"✅ User {user_id} authenticated")
            await update.message.reply_text(
                "✅ تم التحقق بنجاح!\nأرسل /help لرؤية الأوامر."
            )
        else:
            logger.warning(f"❌ Failed auth attempt from {user_id}")
            await update.message.reply_text("❌ كلمة سر خاطئة. حاول مرة أخرى.")
        return

    await update.message.reply_text(
        "❓ أمر غير معروف. استخدم /help لعرض الأوامر."
    )


async def init_user_client():
    global USER_CLIENT
    session_str = os.environ.get('TELETHON_SESSION', '').strip()
    if not session_str:
        logger.warning("⚠️ TELETHON_SESSION not set - user client not started")
        return

    api_id_str = os.environ.get('API_ID', '').strip()
    api_hash = os.environ.get('API_HASH', '').strip()
    if not api_id_str or not api_hash:
        logger.error("❌ API_ID or API_HASH not set")
        return

    try:
        api_id = int(api_id_str)
    except ValueError:
        logger.error("❌ API_ID must be a number")
        return

    try:
        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            logger.info(
                f"✅ User client connected as {me.first_name} "
                f"(@{me.username or 'no username'})"
            )
            USER_CLIENT = client
        else:
            logger.error("❌ Session not authorized - use /login")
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
    await run_web_server()

    asyncio.create_task(init_user_client())

    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start_cmd))
    application.add_handler(CommandHandler("ping", ping_cmd))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("logout", logout_cmd))
    application.add_handler(CommandHandler("login", login_cmd))
    application.add_handler(CommandHandler("whoami", whoami_cmd))
    application.add_handler(CommandHandler("cancel", cancel_cmd))

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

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
