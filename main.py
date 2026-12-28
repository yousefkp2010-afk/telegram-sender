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

# === حالة المصادقة (مؤقتًا في الذاكرة — سيتم نقلها لقاعدة بيانات لاحقًا) ===
AUTH_USERS: set[int] = set()


def is_authenticated(user_id: int) -> bool:
    return user_id in AUTH_USERS


async def require_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """يُعيد True إذا كان المستخدم مصادقًا، وإلا يرسل رسالة ويُعيد False."""
    if is_authenticated(update.effective_user.id):
        return True
    await update.message.reply_text(
        "🔐 هذا البوت محمي بكلمة سر.\n"
        "أرسل كلمة السر للوصول."
    )
    return False


# === Health check (لإبقاء Render متيقظًا) ===
async def health(request):
    return web.Response(text="OK")


# === أوامر البوت ===
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_authenticated(update.effective_user.id):
        await update.message.reply_text(
            "✅ أنت مصادق بالفعل.\n"
            "أرسل /help لرؤية الأوامر."
        )
        return
    await update.message.reply_text(
        "🔐 أهلاً! هذا البوت محمي.\n"
        "أرسل كلمة السر للمتابعة:"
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
        "/help - هذه القائمة\n"
        "/logout - تسجيل الخروج من البوت"
    )


async def logout_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id in AUTH_USERS:
        AUTH_USERS.discard(user_id)
        await update.message.reply_text("✅ تم تسجيل الخروج. أرسل كلمة السر مرة أخرى للدخول.")
    else:
        await update.message.reply_text("ℹ️ أنت غير مسجل الدخول أصلًا.")


# === معالج النصوص الحرة (كلمة السر) ===
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text

    if is_authenticated(user_id):
        await update.message.reply_text(
            "❓ أمر غير معروف. استخدم /help لعرض الأوامر."
        )
        return

    if text == BOT_PASSWORD:
        AUTH_USERS.add(user_id)
        logger.info(f"✅ User {user_id} authenticated successfully")
        await update.message.reply_text(
            "✅ تم التحقق بنجاح!\n"
            "أرسل /help لرؤية الأوامر."
        )
    else:
        logger.warning(f"❌ Failed auth attempt from user {user_id}")
        await update.message.reply_text("❌ كلمة سر خاطئة. حاول مرة أخرى.")


# === خادم HTTP لـ Render ===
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
    application = Application.builder().token(BOT_TOKEN).build()

    # أوامر
    application.add_handler(CommandHandler("start", start_cmd))
    application.add_handler(CommandHandler("ping", ping_cmd))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("logout", logout_cmd))

    # نصوص حرة (كلمة السر)
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    logger.info("✅ Bot polling started")

    await run_web_server()

    # إبقاء الحلقة حيّة
    await asyncio.Event().wait()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Shutting down...")
