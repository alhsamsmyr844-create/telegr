import asyncio
import contextlib
import os
import re
import tempfile
from pathlib import Path
from typing import Optional, Dict, Any, List

from telegram import Update, InputFile, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction, ChatMemberStatus
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes,
    CallbackQueryHandler, filters
)

# سنستخدم yt_dlp عبر الـ API
import yt_dlp

# ============== إعدادات قابلة للتعديل ==============
DEFAULT_MAX_MB = 45  # حد الحجم بالميغابايت
VIDEO_FORMAT = (
    "bv*+ba/b[ext=mp4]/b"  # أفضل فيديو+صوت، ثم mp4 إن أمكن، ثم أي صيغة
)
FILENAME_TEMPLATE = "%(title).80s.%(ext)s"
PROGRESS_UPDATE_EVERY = 2.5  # ثواني

# 🔗 حدّد هنا القنوات المطلوبة للاشتراك
# ملاحظة مهمة: ليقدر البوت يتحقق من العضوية يجب إضافته كـ Admin في القنوات.
CHANNELS: List[Dict[str, str]] = [
    {"id": "@SAMEER_AL_HOSAME_SM", "link": "https://t.me/SAMEER_AL_HOSAME_SM"},
    {"id": "@AL_YEMEN_TAIZ_SM", "link": "https://t.me/AL_YEMEN_TAIZ_SM"},
]
# ====================================================

URL_REGEX = re.compile(r"https?://[^\s]+", re.IGNORECASE)

# لتجنّب تشغيل أكثر من مهمة تنزيل لكل محادثة في نفس الوقت
active_jobs: Dict[int, bool] = {}


def human_size(num_bytes: Optional[int]) -> str:
    if not num_bytes:
        return "غير معروف"
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(num_bytes)
    i = 0
    while size >= 1024 and i < len(units) - 1:
        size /= 1024
        i += 1
    return f"{size:.1f} {units[i]}"


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "مرحبًا! 👋\n\nأرسل لي رابط فيديو،   لي ارساله لك.\n\n"
        "⚠   .سمير الحسامي"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "طريقة الاستخدام:\n"
        "• اشترك في القنوات المطلوبة أولًا.\n"
        f"• أرسل الرابط مباشرة. الحد الأقصى الافتراضي للحجم: ~{DEFAULT_MAX_MB}MB.\n"
        "• الروابط الخاصة/المحمية قد لا تعمل.\n"
        "• للتأكد يدويًا من الاشتراك: /check"
    )
    await update.message.reply_text(text)


# ======= التحقق من الاشتراك في القنوات =======
async def check_required_subscriptions(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> List[Dict[str, str]]:
    """يرجع قائمة القنوات التي لم يشترك فيها المستخدم بعد."""
    missing = []
    for ch in CHANNELS:
        try:
            member = await context.bot.get_chat_member(chat_id=ch["id"], user_id=user_id)
            status = getattr(member, "status", None)
            if status not in (
                ChatMemberStatus.MEMBER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.OWNER,
            ):
                missing.append(ch)
        except Exception:
            # إذا فشل الإحضار (مثلاً البوت ليس أدمن في القناة)، نعتبرها مفقودة
            missing.append(ch)
    return missing


def join_keyboard(missing: List[Dict[str, str]]) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text=f"📢 اشترك في {c['id']}", url=c["link"])] for c in missing]
    # زر إعادة التحقق
    buttons.append([InlineKeyboardButton(text="✅ تحقّق", callback_data="check_sub")])
    return InlineKeyboardMarkup(buttons)


async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    missing = await check_required_subscriptions(user_id, context)
    if not missing:
        await update.message.reply_text("✅ ممتاز! أنت مشترك في كل القنوات. يمكنك إرسال الرابط الآن.")
    else:
        await update.message.reply_text(
            "🚧 للاستخدام، يُرجى الاشتراك في القنوات أدناه ثم اضغط \"تحقّق\".",
            reply_markup=join_keyboard(missing),
        )


async def on_check_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    missing = await check_required_subscriptions(user_id, context)
    if not missing:
        await query.edit_message_text("✅ تم التحقق: أنت مشترك في كل القنوات. أرسل الرابط الآن.")
    else:
        await query.edit_message_text(
            "لا تزال هناك قنوات غير مشترَك بها. اشترك ثم اضغط \"تحقّق\".",
            reply_markup=join_keyboard(missing),
        )


# =============== المنطق الرئيسي ===============
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    # 1) تحقّق الاشتراك أولًا
    missing = await check_required_subscriptions(user_id, context)
    if missing:
        await update.message.reply_text(
            "🚧 هذا البوت يتطلب الاشتراك في القنوات التالية أولًا:",
            reply_markup=join_keyboard(missing),
        )
        return

    # 2) منع التعارض في التنزيلات
    if active_jobs.get(chat_id):
        await update.message.reply_text("⏳ هناك تنزيل قيد التنفيذ. من فضلك انتظر حتى ينتهي.")
        return

    urls = URL_REGEX.findall(update.message.text)
    if not urls:
        await update.message.reply_text("أرسل رابط فيديو صالحًا من فضلك ✍")
        return

    url = urls[0]

    # علِّم أن هناك مهمة قيد التنفيذ
    active_jobs[chat_id] = True
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        status_msg = await update.message.reply_text("📥 جاري تحليل الرابط…")

        file_path, info = await download_video(url, update, context, status_msg)
        if not file_path:
            await status_msg.edit_text("تعذّر تنزيل الفيديو. قد يكون الرابط غير مدعوم أو خاصًا.")
            return

        await status_msg.edit_text("📤 جاري إرسال الفيديو…")
        await send_video(update, context, file_path, info)
        await status_msg.edit_text("✅ تم الإرسال!")
    except Exception as e:
        with contextlib.suppress(Exception):
            await update.message.reply_text(f"حدث خطأ غير متوقع: {e}")
    finally:
        active_jobs[chat_id] = False


async def download_video(url: str, update: Update, context: ContextTypes.DEFAULT_TYPE, status_msg) -> tuple[Optional[Path], Optional[dict]]:
    """يحاول تنزيل الفيديو عبر yt-dlp ويعيد (مسار_الملف, معلومات_الفيديو)."""
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_VIDEO)

    # مجلّد مؤقّت لكل تنزيل
    tmpdir = Path(tempfile.mkdtemp(prefix="tgdl_"))

    max_bytes = int(DEFAULT_MAX_MB * 1024 * 1024)

    # خذ الـ event loop الجاري من الخيط الرئيسي
    loop = asyncio.get_running_loop()

    # تقدّم التنزيل (نرسل تحديثات محسوبة)
    last_update = {"t": 0.0}

    async def maybe_update_progress(pct: float, downloaded: int, total: Optional[int]):
        try:
            # استخدم الوقت من نفس الـ loop
            now = loop.time()
            if now - last_update["t"] < PROGRESS_UPDATE_EVERY:
                return
            last_update["t"] = now
            human_total = human_size(total)
            await status_msg.edit_text(
                f"📥 جاري التنزيل… {pct:.0f}%\n"
                f"⬇ تم: {human_size(downloaded)} / {human_total}"
            )
        except Exception:
            pass

    def hook(d: Dict[str, Any]):
        if d.get('status') == 'downloading':
            downloaded = d.get('downloaded_bytes') or 0
            total = d.get('total_bytes') or d.get('total_bytes_estimate')
            pct = (downloaded / total * 100.0) if total else 0.0
            # جدولة الكوروتين على نفس الـ loop الجاري
            asyncio.run_coroutine_threadsafe(
                maybe_update_progress(pct, downloaded, total),
                loop
            )

    # --- دعم إنستجرام (Reels/Posts) ---
    insta_extra_opts: Dict[str, Any] = {}
    if "instagram.com" in url.lower():
        insta_extra_opts = {
            # محاولة جلب الجودة العالية عندما تتوفر
            "extractor_args": {"instagram": {"hd": ["1"]}},
            # هيدر يساعد مع بعض الروابط
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123 Safari/537.36",
            },
        }
        # اختياري: إن كان عندك ملف كوكيز بصيغة Netscape
        cookies_path = os.getenv("INSTAGRAM_COOKIES")
        if cookies_path and Path(cookies_path).exists():
            insta_extra_opts["cookiefile"] = cookies_path

    ydl_opts = {
        'outtmpl': str(tmpdir / FILENAME_TEMPLATE),
        'format': VIDEO_FORMAT,
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'retries': 3,
        'max_filesize': max_bytes,  # تجاوز أي ملف أكبر من الحد
        'merge_output_format': 'mp4',
        'prefer_ffmpeg': True,
        'progress_hooks': [hook],
        'concurrent_fragment_downloads': 3,
        'http_headers': {
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123 Safari/537.36'
        },
        **insta_extra_opts,  # ← دمج إعدادات إنستجرام عند الحاجة فقط
    }

    file_path: Optional[Path] = None
    info_dict: Optional[dict] = None

    try:
        # استخدم نفس الـ loop الذي حصلنا عليه أعلاه
        def run_dl():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=True)
        info_dict = await loop.run_in_executor(None, run_dl)

        if info_dict is None:
            return None, None

        candidate: Optional[str] = None
        req = info_dict.get('requested_downloads')
        if req and isinstance(req, list):
            for item in req:
                candidate = item.get('filepath') or item.get('filename')
                if candidate:
                    break
        if not candidate:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                candidate = ydl.prepare_filename(info_dict)

        if candidate:
            p = Path(candidate)
            if p.exists():
                file_path = p
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if 'File is larger than max-filesize' in msg:
            await status_msg.edit_text(
                f"❌ حجم الفيديو يتجاوز الحد ({DEFAULT_MAX_MB}MB). جرّب تقليل الجودة أو اختر رابطًا أصغر."
            )
        else:
            await status_msg.edit_text("❌ تعذّر التنزيل. قد يكون الرابط غير مدعوم أو خاصًا.")
        return None, None
    except Exception as e:
        await status_msg.edit_text(f"❌ فشل غير متوقع أثناء التنزيل: {e}")
        return None, None

    return file_path, info_dict


async def send_video(update: Update, context: ContextTypes.DEFAULT_TYPE, file_path: Path, info: Optional[dict]):
    caption = None
    if info:
        title = info.get('title')
        uploader = info.get('uploader') or info.get('channel')
        if title and uploader:
            caption = f"{title}\n— {uploader}"
        elif title:
            caption = title

    try:
        # افتح الملف ومرّره كـ file-like object
        with file_path.open("rb") as f:
            await update.message.reply_video(video=InputFile(f, filename=file_path.name), caption=caption)
    except Exception:
        # إن فشل الإرسال كفيديو، أرسله كمستند
        with file_path.open("rb") as f:
            await update.message.reply_document(document=InputFile(f, filename=file_path.name), caption=caption)
    finally:
        with contextlib.suppress(Exception):
            file_path.unlink(missing_ok=True)
            with contextlib.suppress(Exception):
                file_path.parent.rmdir()


async def set_max_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """تغيير حد الحجم أثناء التشغيل: /setmax 35"""
    global DEFAULT_MAX_MB
    if not context.args:
        await update.message.reply_text(f"الحجم الحالي: ~{DEFAULT_MAX_MB}MB. استخدم /setmax رقم لتغييره.")
        return
    try:
        new_val = float(context.args[0])
        if new_val <= 0:
            raise ValueError
        DEFAULT_MAX_MB = new_val
        await update.message.reply_text(f"تم ضبط الحد إلى ~{DEFAULT_MAX_MB}MB ✅")
    except Exception:
        await update.message.reply_text("صيغة غير صحيحة. مثال: /setmax 30")


def build_app() -> Application:
    token = ("8360278836:AAFGQRCSzTSX-KKDR9IUkn9hUD1789l7lrU")
    if not token:
        raise RuntimeError("الرجاء ضبط متغيّر البيئة TELEGRAM_BOT_TOKEN بتوكن البوت.")

    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("setmax", set_max_cmd))
    app.add_handler(CommandHandler("check", check_cmd))

    app.add_handler(CallbackQueryHandler(on_check_button, pattern=r"^check_sub$"))

    # أي نص فيه رابط سيتعامل معه هذا الهاندلر
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    return app


def main() -> None:
    app = build_app()
    print("🚀 البوت يعمل. "  )
    app.run_polling(close_loop=False)


if __name__ == "__main__":
    main()