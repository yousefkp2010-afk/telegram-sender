import asyncio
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
        "/status - حالة الاتصال بحسابك الشخصي\n"
        "/whoami - معلومات حسابك الشخصي\n"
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


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return

    if not USER_CLIENT:
        await update.message.reply_text(
            "❌ عميل المستخدم غير مهيأ.\n"
            "TELETHON_SESSION غير موجود أو غير صالح.\n"
            "راجع السجل (Logs) على Render."
        )
        return

    try:
        connected = USER_CLIENT.is_connected()
        authorized = await USER_CLIENT.is_user_authorized()

        if connected and authorized:
            me = await USER_CLIENT.get_me()
            await update.message.reply_text(
                f"✅ متصل ومصادق\n"
                f"الحساب: {me.first_name} (@{me.username or 'N/A'})\n"
                f"ID: {me.id}"
            )
        elif connected:
            await update.message.reply_text(
                "⚠️ متصل لكن غير مصادق.\nالجلسة قد تكون منتهية."
            )
        else:
            await update.message.reply_text("❌ غير متصل.")
    except Exception as e:
        await update.message.reply_text(f"❌ خطأ: {e}")


async def whoami_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_auth(update, context):
        return

    if not USER_CLIENT or not await USER_CLIENT.is_user_authorized():
        await update.message.reply_text(
            "❌ حساب المستخدم غير متصل.\n"
            "استخدم /status للتحقق."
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


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text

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
        logger.warning(
            "⚠️ TELETHON_SESSION not set. "
            "Generate one with generate_session.py and add it to Render."
        )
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
            logger.error(
                "❌ Session not authorized. "
                "Generate a new one with generate_session.py"
            )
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
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(CommandHandler("whoami", whoami_cmd))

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
