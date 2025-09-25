from telethon import TelegramClient, events
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO
import arabic_reshaper
from bidi.algorithm import get_display
import os
import json
import base64
from jinja2 import Template
from html2image import Html2Image
from telethon import Button
import uuid
from PIL import ImageSequence
from MicrocacheV2 import microcache
from PIL import ImageColor

# تنظیمات اکانت شما
API_ID = 12345678 # api id خودت را وارد کن
API_HASH = 'ApiHash' # api hash خودت را وارد کن
SESSION_NAME = 'my_account' # نام سشن

# تنظیمات فونت فارسی
FONT_PATH = 'Vazir-Bold.ttf'  # مسیر فونت فارسی روی سیستم
DEFAULT_FONT_RATIO = 0.078   # تغییر نکند

# متن دلخواه پایین عکس 
SETTINGS_FILE = 'settings.txt'
DEFAULT_TEXT = '`متن`'
DEFAULT_BG_COLOR = '#FFFFFF'
DEFAULT_TEXT_COLOR = '#000000'
DEFAULT_CANVAS_SIZE = (512, 512)
DEFAULT_AVATAR_RATIO = 0.39  # تغییر نکند
DEFAULT_OUTPUT_FORMAT = 'png'  # قابل تغییر میتون هم gif و یا png باشد (توی بات هم میتونید تغییر بدید)
DEFAULT_TRIGGER_COMMAND = 'مسخره کردن کاربر'

# بارگذاری تنظیمات از فایل (در صورت وجود)
def load_settings():
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                data = f.read().strip()
                if data.startswith('{'):
                    settings = json.loads(data)
                    if 'text_color' not in settings:
                        settings['text_color'] = DEFAULT_TEXT_COLOR
                    if 'canvas_size' not in settings:
                        settings['canvas_size'] = list(DEFAULT_CANVAS_SIZE)
                    if 'output_format' not in settings:
                        settings['output_format'] = DEFAULT_OUTPUT_FORMAT
                    if 'trigger_command' not in settings:
                        settings['trigger_command'] = DEFAULT_TRIGGER_COMMAND
                    if 'show_logo' not in settings:
                        settings['show_logo'] = True
                    if 'show_admin_id' not in settings:
                        settings['show_admin_id'] = True
                    return settings
                else:
                    return {"text": data, "bg_color": DEFAULT_BG_COLOR, "text_color": DEFAULT_TEXT_COLOR, "canvas_size": list(DEFAULT_CANVAS_SIZE), "output_format": DEFAULT_OUTPUT_FORMAT, "trigger_command": DEFAULT_TRIGGER_COMMAND, "show_logo": True, "show_admin_id": True}
        except Exception:
            pass
    return {"text": DEFAULT_TEXT, "bg_color": DEFAULT_BG_COLOR, "text_color": DEFAULT_TEXT_COLOR, "canvas_size": list(DEFAULT_CANVAS_SIZE), "output_format": DEFAULT_OUTPUT_FORMAT, "trigger_command": DEFAULT_TRIGGER_COMMAND, "show_logo": True, "show_admin_id": True}

def save_settings(settings):
    with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
        json.dump(settings, f, ensure_ascii=False)

settings = load_settings()
waiting_for_text = False
waiting_for_bgcolor = False
waiting_for_textcolor = False
waiting_for_size = False
waiting_for_format = False
waiting_for_logo = False
waiting_for_trigger = False
waiting_for_show_logo = False
waiting_for_show_admin_id = False
LOGO_PATH = 'logo.png'
OWNER_ID = 1234567890  # اینجا آیدی عددی خودت را وارد کن

# وضعیت موقت گیف‌های در حال ویرایش
editing_gifs = {}

# ابعاد و نسبت‌ها
CANVAS_SIZE = tuple(settings.get('canvas_size', list(DEFAULT_CANVAS_SIZE)))
AVATAR_SIZE = int(CANVAS_SIZE[0] * DEFAULT_AVATAR_RATIO)
FONT_SIZE = int(CANVAS_SIZE[0] * DEFAULT_FONT_RATIO)

client = TelegramClient(SESSION_NAME, API_ID, API_HASH)

def circular_crop(im, size):
    """برش دایره‌ای برای عکس کاربر"""
    im = im.resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0,0,size,size), fill=255)
    im.putalpha(mask)
    return im

# تابع کش شده برای رندر گیف با متن و تنظیمات
@microcache(ttl=300, max_items=20)
def render_gif_with_text(gif_path, text, color, pos, font_path):
    from PIL import Image, ImageDraw, ImageFont, ImageSequence
    im = Image.open(gif_path)
    frames = []
    w, h = im.size
    font_size = max(12, int(min(w, h) / (max(1, len(text.splitlines())) * 1.7)))
    font = ImageFont.truetype(font_path, font_size)
    for frame in ImageSequence.Iterator(im):
        fr = frame.convert('RGBA')
        draw = ImageDraw.Draw(fr)
        lines = text.splitlines()
        total_text_height = sum([draw.textbbox((0,0), line, font=font)[3] - draw.textbbox((0,0), line, font=font)[1] for line in lines])
        y = {
            'top': 10,
            'center': (h - total_text_height) // 2,
            'bottom': h - total_text_height - 10
        }.get(pos, (h - total_text_height) // 2)
        for line in lines:
            bbox = draw.textbbox((0,0), line, font=font)
            text_width = bbox[2] - bbox[0]
            x = {
                'left': 10,
                'center': (w - text_width) // 2,
                'right': w - text_width - 10
            }.get(pos, (w - text_width) // 2)
            draw.text((x, y), line, font=font, fill=color)
            y += bbox[3] - bbox[1]
        frames.append(fr)
    out_path = f'cached_render_{hash((gif_path, text, color, pos))}.gif'
    frames[0].save(out_path, save_all=True, append_images=frames[1:], loop=0, duration=im.info.get('duration', 40), disposal=2)
    return out_path

@client.on(events.NewMessage(pattern='/settings'))
async def settings_handler(event):
    global waiting_for_text, waiting_for_bgcolor, waiting_for_textcolor, waiting_for_size, waiting_for_format, waiting_for_logo, waiting_for_trigger, waiting_for_show_logo, waiting_for_show_admin_id
    msg = (
        'تنظیمات:\n\n'
        '1️⃣ تنظیم متن\n'
        '2️⃣ تنظیم رنگ بکگراند\n'
        '3️⃣ تنظیم رنگ متن\n'
        '4️⃣ تنظیم ابعاد تصویر\n'
        '5️⃣ تنظیم فرمت خروجی (png/gif)\n'
        '6️⃣ تنظیم لوگو\n'
        '7️⃣ تنظیم دستور فعال‌سازی\n'
        '8️⃣ نمایش/عدم نمایش لوگو\n'
        '9️⃣ نمایش/عدم نمایش آیدی ادمین\n\n'
        'برای تغییر هر مورد، عدد مربوطه را ارسال کنید.'
    )
    await event.reply(msg)
    waiting_for_text = False
    waiting_for_bgcolor = False
    waiting_for_textcolor = False
    waiting_for_size = False
    waiting_for_format = False
    waiting_for_logo = False
    waiting_for_trigger = False
    waiting_for_show_logo = False
    waiting_for_show_admin_id = False

@client.on(events.NewMessage)
async def all_messages_handler(event):
    global waiting_for_text, waiting_for_bgcolor, waiting_for_textcolor, waiting_for_size, waiting_for_format, waiting_for_logo, waiting_for_trigger, waiting_for_show_logo, waiting_for_show_admin_id, settings
    text = event.raw_text.strip()
    sender_id = event.sender_id
    chat_id = event.chat_id
    trigger_command = settings.get('trigger_command', DEFAULT_TRIGGER_COMMAND)
    if event.is_reply and trigger_command in text:
        reply_msg = await event.get_reply_message()
        user = reply_msg.sender
        sender = reply_msg.sender
        if hasattr(sender, 'first_name') and sender.first_name:
            reply_name = sender.first_name
            if hasattr(sender, 'last_name') and sender.last_name:
                reply_name += ' ' + sender.last_name
        else:
            reply_name = 'بدون نام'
        admin_username = None
        try:
            admin_entity = await client.get_entity(OWNER_ID)
            admin_username = getattr(admin_entity, 'username', None)
        except Exception:
            admin_username = None
        CANVAS_SIZE = tuple(settings.get('canvas_size', list(DEFAULT_CANVAS_SIZE)))
        AVATAR_SIZE = int(CANVAS_SIZE[0] * DEFAULT_AVATAR_RATIO)
        FONT_SIZE = int(CANVAS_SIZE[0] * DEFAULT_FONT_RATIO)
        bg_color = settings.get('bg_color', DEFAULT_BG_COLOR)
        text_color = settings.get('text_color', DEFAULT_TEXT_COLOR)
        output_format = settings.get('output_format', DEFAULT_OUTPUT_FORMAT).lower()
        photos = await client.get_profile_photos(user, limit=1)
        if not photos:
            await event.reply("این کاربر عکس پروفایل ندارد.")
            return
        photo_bytes = BytesIO()
        await client.download_media(photos[0], file=photo_bytes)
        photo_bytes.seek(0)
        from PIL import UnidentifiedImageError
        try:
        avatar_image = Image.open(photo_bytes)
        except UnidentifiedImageError:
            await event.reply("عکس پروفایل کاربر قابل دریافت یا شناسایی نیست (شاید ویدیو یا استیکر باشد).")
            return
        def circular_crop(im, size):
            im = im.resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")
            mask = Image.new("L", (size, size), 0)
            draw = ImageDraw.Draw(mask)
            draw.ellipse((0,0,size,size), fill=255)
            im.putalpha(mask)
            return im
        avatar_image = circular_crop(avatar_image, AVATAR_SIZE)
        final_image = Image.new("RGBA", CANVAS_SIZE, bg_color)
        avatar_x = (CANVAS_SIZE[0] - AVATAR_SIZE) // 2
        avatar_y = int(CANVAS_SIZE[1] * 0.04)
        final_image.paste(avatar_image, (avatar_x, avatar_y), avatar_image)
        reshaped_text = arabic_reshaper.reshape(settings.get('text', DEFAULT_TEXT))
        bidi_text = get_display(reshaped_text)
        reshaped_name = arabic_reshaper.reshape(reply_name)
        bidi_name = get_display(reshaped_name)
        draw = ImageDraw.Draw(final_image)
        font = ImageFont.truetype(FONT_PATH, FONT_SIZE)
        name_bbox = draw.textbbox((0,0), bidi_name, font=font)
        name_width = name_bbox[2] - name_bbox[0]
        name_height = name_bbox[3] - name_bbox[1]
        name_x = (CANVAS_SIZE[0] - name_width) // 2
        name_y = avatar_y + AVATAR_SIZE + int(CANVAS_SIZE[1] * 0.02)
        draw.text((name_x, name_y), bidi_name, font=font, fill=text_color)
        bbox = draw.textbbox((0,0), bidi_text, font=font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]
        text_x = (CANVAS_SIZE[0] - text_width) // 2
        text_y = name_y + name_height + int(CANVAS_SIZE[1] * 0.01)
        if text_y + text_height > CANVAS_SIZE[1]:
            text_y = CANVAS_SIZE[1] - text_height - int(CANVAS_SIZE[1] * 0.04)
        draw.text((text_x, text_y), bidi_text, font=font, fill=text_color)
        import os
        if settings.get('show_logo', True) and os.path.exists(LOGO_PATH):
            logo_img = Image.open(LOGO_PATH).convert("RGBA")
            logo_size = int(CANVAS_SIZE[0] * 0.18)
            logo_img = circular_crop(logo_img, logo_size)
            logo_x = CANVAS_SIZE[0] - logo_size - int(CANVAS_SIZE[0] * 0.03)
            logo_y = CANVAS_SIZE[1] - logo_size - int(CANVAS_SIZE[1] * 0.03)
            final_image.paste(logo_img, (logo_x, logo_y), logo_img)
            if settings.get('show_admin_id', True) and admin_username:
                admin_font = ImageFont.truetype(FONT_PATH, int(FONT_SIZE*0.8))
                admin_text = f"@{admin_username}"
                admin_bbox = draw.textbbox((0,0), admin_text, font=admin_font)
                admin_width = admin_bbox[2] - admin_bbox[0]
                admin_height = admin_bbox[3] - admin_bbox[1]
                admin_x = logo_x - admin_width - int(CANVAS_SIZE[0]*0.01)
                admin_y = logo_y + (logo_size - admin_height)//2
                draw.text((admin_x, admin_y), admin_text, font=admin_font, fill=text_color)
        if output_format == 'gif':
        output_path = os.path.join(os.getcwd(), "output.gif")
        final_image.save(output_path, format="GIF")
        else:
            output_path = os.path.join(os.getcwd(), "output.png")
            final_image.save(output_path, format="PNG")
        await event.reply(file=output_path)
        return
    if sender_id != OWNER_ID or chat_id != OWNER_ID or event.is_channel or event.is_group:
        return
    if text == '1' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_text = True
        await event.reply('لطفاً متن جدید را ارسال کنید:')
        return
    if text == '2' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_bgcolor = True
        await event.reply('لطفاً کد رنگ بکگراند را ارسال کنید (مثلاً #FF0000 یا red):')
        return
    if text == '3' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_textcolor = True
        await event.reply('لطفاً کد رنگ متن را ارسال کنید (مثلاً #000000 یا white):')
        return
    if text == '4' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_size = True
        await event.reply('لطفاً ابعاد تصویر را به صورت عرضxارتفاع ارسال کنید (مثلاً 1080x1080 یا 800x600):')
        return
    if text == '5' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_format = True
        await event.reply('لطفاً فرمت خروجی را وارد کنید (png یا gif):')
        return
    if text == '6' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_logo = True
        await event.reply('لطفاً لوگوی مورد نظر را به صورت عکس ارسال کنید (PNG با پس‌زمینه شفاف پیشنهاد می‌شود):')
        return
    if text == '7' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_trigger = True
        await event.reply('لطفاً دستور فعال‌سازی جدید را وارد کنید (مثلاً: شوخی کن با کاربر):')
        return
    if text == '8' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_show_logo = True
        await event.reply('نمایش لوگو را روشن یا خاموش کن (on/off):')
        return
    if text == '9' and not (waiting_for_text or waiting_for_bgcolor or waiting_for_textcolor or waiting_for_size or waiting_for_format or waiting_for_logo or waiting_for_trigger or waiting_for_show_logo or waiting_for_show_admin_id):
        waiting_for_show_admin_id = True
        await event.reply('نمایش آیدی ادمین را روشن یا خاموش کن (on/off):')
        return
    if waiting_for_text:
        if text:
            settings['text'] = text
            save_settings(settings)
            await event.reply('متن جدید با موفقیت ذخیره شد!')
        else:
            await event.reply('متن نمی‌تواند خالی باشد.')
        waiting_for_text = False
        return
    if waiting_for_bgcolor:
        if text:
            try:
                ImageColor.getrgb(text)
                settings['bg_color'] = text
                save_settings(settings)
                await event.reply('رنگ بکگراند با موفقیت ذخیره شد!')
            except Exception:
                await event.reply('کد رنگ نامعتبر است. مثلاً #FF0000 یا red را وارد کن:')
        else:
            await event.reply('کد رنگ نمی‌تواند خالی باشد.')
        waiting_for_bgcolor = False
        return
    if waiting_for_textcolor:
        if text:
            settings['text_color'] = text
            save_settings(settings)
            await event.reply('رنگ متن با موفقیت ذخیره شد!')
        else:
            await event.reply('کد رنگ نمی‌تواند خالی باشد.')
        waiting_for_textcolor = False
        return
    if waiting_for_size:
        import re
        match = re.match(r'^(\d{2,5})[xX×](\d{2,5})$', text)
        if match:
            w, h = int(match.group(1)), int(match.group(2))
            if 100 <= w <= 4000 and 100 <= h <= 4000:
                settings['canvas_size'] = [w, h]
                save_settings(settings)
                await event.reply(f'ابعاد تصویر با موفقیت ذخیره شد! ({w}x{h})')
            else:
                await event.reply('ابعاد باید بین 100 و 4000 پیکسل باشد.')
        else:
            await event.reply('فرمت ابعاد صحیح نیست. مثال: 1080x1080')
        waiting_for_size = False
        return
    if waiting_for_format:
        if text.lower() in ['png', 'gif']:
            settings['output_format'] = text.lower()
            save_settings(settings)
            await event.reply(f'فرمت خروجی با موفقیت ذخیره شد! ({text.lower()})')
        else:
            await event.reply('فرمت فقط باید png یا gif باشد.')
        waiting_for_format = False
        return
    if waiting_for_logo and event.file:
        await event.download_media(LOGO_PATH)
        await event.reply('لوگو با موفقیت ذخیره شد!')
        waiting_for_logo = False
        return
    if waiting_for_logo and not event.file:
        await event.reply('لطفاً لوگو را به صورت فایل عکس ارسال کنید.')
        return
    if waiting_for_trigger:
        if text:
            settings['trigger_command'] = text
            save_settings(settings)
            await event.reply(f'دستور فعال‌سازی جدید با موفقیت ذخیره شد! ("{text}")')
        else:
            await event.reply('دستور فعال‌سازی نمی‌تواند خالی باشد.')
        waiting_for_trigger = False
        return
    if waiting_for_show_logo:
        if text.lower() == 'on':
            settings['show_logo'] = True
            save_settings(settings)
            await event.reply('نمایش لوگو فعال شد!')
        elif text.lower() == 'off':
            settings['show_logo'] = False
            save_settings(settings)
            await event.reply('نمایش لوگو غیرفعال شد!')
        else:
            await event.reply('فقط on یا off را وارد کن.')
        waiting_for_show_logo = False
        return
    if waiting_for_show_admin_id:
        if text.lower() == 'on':
            settings['show_admin_id'] = True
            save_settings(settings)
            await event.reply('نمایش آیدی ادمین فعال شد!')
        elif text.lower() == 'off':
            settings['show_admin_id'] = False
            save_settings(settings)
            await event.reply('نمایش آیدی ادمین غیرفعال شد!')
        else:
            await event.reply('فقط on یا off را وارد کن.')
        waiting_for_show_admin_id = False
        return

client.start()
print("سلف‌بوت آماده است...")
client.run_until_disconnected()
