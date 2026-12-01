import asyncio
import json
import os
from io import BytesIO
from PIL import Image
from aiohttp import web

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, PreCheckoutQuery
from google import genai
from google.genai import types as genai_types

import db

bot = Bot(token=os.environ.get("BOT_TOKEN"))
dp = Dispatcher()
ai_client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

FREE_ITEMS_LIMIT = 10
FREE_GENS_PER_DAY = 2

MODELS_FALLBACK = [
    "gemini-3.8-flash",
    "gemini-3.8-flash",
    "gemini-3.8-flash",
    "gemini-3.8-flash"
]

async def ask_gemini_json(contents):
    last_error = None
    for attempt, model_name in enumerate(MODELS_FALLBACK, start=1):
        try:
            response = await ai_client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=genai_types.GenerateContentConfig(response_mime_type="application/json")
            )
            return json.loads(response.text)
        except Exception as e:
            last_error = e
            await asyncio.sleep(attempt * 1.5)
    raise last_error



def main_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👗 Собрать лук", callback_data="make_look")],
        [InlineKeyboardButton(text="🗄 Мой гардероб", callback_data="my_wardrobe"),
         InlineKeyboardButton(text="⭐ Купить PRO", callback_data="buy_pro")]
    ])

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    db.get_or_create_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "👋 Привет! Я твой персональный ИИ-стилист **Lookly**.\n\n"
        "📸 **Просто отправь мне фото любой своей вещи** (футболки, джинсов, кроссовок) — я добавлю её в твой цифровой шкаф.\n"
        "✨ Когда загрузишь хотя бы 3–4 вещи, нажми **«Собрать лук»**!",
        reply_markup=main_keyboard(),
        parse_mode="Markdown"
    )

@dp.message(Command("delete_me"))
async def cmd_delete(message: types.Message):
    db.delete_user_data(message.from_user.id)
    await message.answer("🗑 Все твои данные и гардероб полностью удалены из базы.")

@dp.message(F.photo)
async def handle_clothing_photo(message: types.Message):
    user_id = message.from_user.id
    user = db.get_or_create_user(user_id, message.from_user.username)
    
    if not user.get("is_pro"):
        count = db.get_user_items_count(user_id)
        if count >= FREE_ITEMS_LIMIT:
            await message.answer(
                f"🔒 В бесплатной версии можно сохранить до {FREE_ITEMS_LIMIT} вещей.\n"
                "Оформи **PRO-доступ**, чтобы оцифровать весь гардероб без ограничений!",
                reply_markup=main_keyboard(),
                parse_mode="Markdown"
            )
            return

    wait_msg = await message.answer("🔍 Анализирую вещь...")
    
    photo = message.photo[-1]
    file_info = await bot.get_file(photo.file_id)
    photo_bytes = await bot.download_file(file_info.file_path)
    img = Image.open(BytesIO(photo_bytes.read()))

    prompt = (
        "Ты профессиональный стилист. Проанализируй одежду или обувь на фото и верни ТОЛЬКО валидный JSON со следующими ключами:\n"
        '{"category": "top | bottom | outerwear | shoes | accessory", '
        '"color": "основной цвет на русском", '
        '"style": "стиль на русском (кэжуал, офис, спорт и т.д.)", '
        '"season": "сезон на русском", '
        '"description": "короткое название вещи из 2-4 слов на русском"}'
    )

    try:
        item_data = await ask_gemini_json([img, prompt])
        db.add_item(user_id, photo.file_id, item_data)
        
        await wait_msg.edit_text(
            f"✅ Добавлено в гардероб:\n"
            f"**{item_data.get('description')}**\n"
            f"🎨 Цвет: {item_data.get('color')} | 🏷 Стиль: {item_data.get('style')}",
            reply_markup=main_keyboard(),
            parse_mode="Markdown"
        )
    except Exception as e:
        err_text = str(e)[:120]
        await wait_msg.edit_text(f"⏳ Сбой ИИ ({err_text}). Попробуй еще раз!")

@dp.callback_query(F.data == "make_look")
async def choose_occasion(callback: types.CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="☕ Прогулка / Кэжуал", callback_data="gen_casual"),
         InlineKeyboardButton(text="💼 Офис / Учеба", callback_data="gen_office")],
        [InlineKeyboardButton(text="🥂 Свидание / Вечер", callback_data="gen_date"),
         InlineKeyboardButton(text="🏃 Спорт / Комфорт", callback_data="gen_sport")]
    ])
    await callback.message.edit_text("Куда собираемся? Выбери настроение образа:", reply_markup=kb)

@dp.callback_query(F.data.startswith("gen_"))
async def generate_outfit(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    occasion = callback.data.split("_")
    
    if not db.check_and_increment_gen_limit(user_id, FREE_GENS_PER_DAY):
        await callback.message.edit_text(
            f"⏳ Бесплатный лимит ({FREE_GENS_PER_DAY} образа в день) исчерпан.\n"
            "Подключи **PRO**, чтобы подбирать луки без ограничений!",
            reply_markup=main_keyboard(),
            parse_mode="Markdown"
        )
        return

    items = db.get_user_wardrobe(user_id)
    if len(items) < 2:
        await callback.message.edit_text("🤷‍♂️ В шкафу пока маловато вещей. Отправь мне хотя бы 2–3 фото одежды!", reply_markup=main_keyboard())
        return

    await callback.message.edit_text("✨ Подбираю идеальное сочетание из твоих вещей...")

    wardrobe_text = "\n".join([f"ID:{i['id']} | {i['category']} | {i['description']} ({i['color']}, {i['style']})" for i in items])
    
    prompt = (
        f"Вот список вещей пользователя:\n{wardrobe_text}\n\n"
        f"Собери лучший образ под повод: {occasion}. "
        "Верни ТОЛЬКО валидный JSON:\n"
        '{"selected_ids": [список числовых ID выбранных вещей], '
        '"advice": "короткий совет стилиста на русском, как это красиво носить и почему вещи сочетаются"}'
    )

    try:
        result = await ask_gemini_json(prompt)
        selected_ids = result.get("selected_ids", [])
        selected_items = [i for i in items if i["id"] in selected_ids]

        if not selected_items:
            await callback.message.answer("Не удалось собрать подходящий комплект. Добавь еще пару базовых вещей!", reply_markup=main_keyboard())
            return

        media = [types.InputMediaPhoto(media=item["file_id"]) for item in selected_items[:10]]
        await bot.send_media_group(chat_id=user_id, media=media)
        await bot.send_message(
            chat_id=user_id,
            text=f"🔥 **Твой образ готов!**\n\n💡 *Совет стилиста:* {result.get('advice')}",
            reply_markup=main_keyboard(),
            parse_mode="Markdown"
        )
    except Exception as e:
        err_text = str(e)[:120]
        await callback.message.answer(f"⏳ Сбой подбора ({err_text}). Нажми кнопку еще раз!", reply_markup=main_keyboard())

@dp.callback_query(F.data == "my_wardrobe")
async def show_wardrobe(callback: types.CallbackQuery):
    items = db.get_user_wardrobe(callback.from_user.id)
    if not items:
        await callback.message.edit_text("Твой гардероб пуст. Просто отправь мне фото одежды!", reply_markup=main_keyboard())
        return
    text = "🗄 **Твои вещи:**\n\n" + "\n".join([f"• {i['description']} ({i['color']})" for i in items])
    await callback.message.edit_text(text, reply_markup=main_keyboard(), parse_mode="Markdown")

@dp.callback_query(F.data == "buy_pro")
async def send_invoice(callback: types.CallbackQuery):
    prices = [LabeledPrice(label="PRO-доступ навсегда", amount=150)]
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title="PRO ИИ-Стилист",
        description="Безлимитный гардероб и неограниченный подбор образов каждый день!",
        payload="pro_forever",
        currency="XTR",
        prices=prices
    )

@dp.pre_checkout_query()
async def pre_checkout_handler(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)

@dp.message(F.successful_payment)
async def successful_payment_handler(message: types.Message):
    db.supabase.table("users").update({"is_pro": True}).eq("user_id", message.from_user.id).execute()
    await message.answer("🎉 Оплата прошла успешно! Тебе открыт полный **PRO-доступ** без ограничений!", parse_mode="Markdown")

async def health_check(request):
    return web.Response(text="Lookly Bot is alive!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def main():
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
    async def api_upload(request):
    reader = await request.multipart()
    user_id = 0
    photo_data = None

    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "user_id":
            user_id = int(await part.text())
        elif part.name == "photo":
            photo_data = await part.read()

    if not photo_data or not user_id:
        return web.json_response({"error": "Файл не получен"}, status=400)

    user = db.get_or_create_user(user_id)
    if not user.get("is_pro") and db.get_user_items_count(user_id) >= FREE_ITEMS_LIMIT:
        return web.json_response({"error": f"Лимит бесплатного тарифа ({FREE_ITEMS_LIMIT} вещей). Активируйте Privé PRO."})

    try:
        img = Image.open(BytesIO(photo_data))
        img.thumbnail((800, 800))

        buf = BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=85)
        buf.seek(0)
        sent_msg = await bot.send_photo(
            chat_id=user_id,
            photo=types.BufferedInputFile(buf.read(), filename="item.jpg"),
            disable_notification=True
        )
        file_id = sent_msg.photo[-1].file_id
        try:
            await bot.delete_message(chat_id=user_id, message_id=sent_msg.message_id)
        except Exception:
            pass

        prompt = (
            "Ты люксовый фэшн-стилист. Проанализируй вещь на фото и верни ТОЛЬКО валидный JSON:\n"
            '{"category": "top | bottom | outerwear | shoes | accessory", '
            '"color": "цвет на русском с большой буквы", '
            '"style": "стиль на русском (Кэжуал, Офис, Вечерний, Спорт)", '
            '"season": "сезон на русском", '
            '"description": "элегантное название вещи из 2-3 слов на русском"}'
        )
        item_data = await ask_gemini_json([img, prompt])
        db.add_item(user_id, file_id, item_data)
        return web.json_response({"status": "ok", "item": item_data})
    except Exception:
        return web.json_response({"error": "ИИ сейчас перегружен. Попробуйте загрузить фото еще раз."})

async def api_generate_look(request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    occasion = data.get("occasion", "casual")

    items = db.get_user_wardrobe(user_id)
    if len(items) < 2:
        return web.json_response({"error": "Добавьте в гардероб хотя бы 2–3 вещи для создания образа."})

    if not db.check_and_increment_gen_limit(user_id, FREE_GENS_PER_DAY):
        return web.json_response({"error": f"Дневной лимит ({FREE_GENS_PER_DAY} образа) исчерпан. Откройте Privé PRO."})

    wardrobe_text = "\n".join([f"ID:{i['id']} | {i['category']} | {i['description']} ({i['color']}, {i['style']})" for i in items])
    prompt = (
        f"Гардероб клиента:\n{wardrobe_text}\n\n"
        f"Собери безупречный образ под повод: {occasion}. "
        "Верни ТОЛЬКО валидный JSON:\n"
        '{"selected_ids": [список числовых ID], '
        '"advice": "лаконичный совет персонального стилиста на русском, как носить этот комплект"}'
    )

    try:
        result = await ask_gemini_json(prompt)
        selected_ids = result.get("selected_ids", [])
        selected_items = [i for i in items if i["id"] in selected_ids]
        return web.json_response({"items": selected_items, "advice": result.get("advice", "")})
    except Exception:
        return web.json_response({"error": "Стилист сейчас занят. Нажмите кнопку еще раз."})

async def api_create_invoice(request):
    link = await bot.create_invoice_link(
        title="LOOKLY PRIVÉ",
        description="Пожизненный доступ без ограничений к ИИ-стилисту и архиву гардероба",
        payload="pro_forever",
        currency="XTR",
        prices=[LabeledPrice(label="LOOKLY PRIVÉ", amount=150)]
    )
    return web.json_response({"invoice_link": link})

async def start_web_server():
    app = web.Application(client_max_size=15 * 1024 * 1024)
    app.router.add_get("/", serve_index)
    app.router.add_get("/api/wardrobe", api_wardrobe)
    app.router.add_get("/api/photo/{file_id}", api_photo)
    app.router.add_post("/api/upload", api_upload)
    app.router.add_post("/api/generate_look", api_generate_look)
    app.router.add_post("/api/create_invoice", api_create_invoice)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def main():
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

