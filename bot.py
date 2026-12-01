import asyncio
import base64
import json
import os
from io import BytesIO
from PIL import Image
from pillow_heif import register_heif_opener
register_heif_opener()

from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, LabeledPrice, PreCheckoutQuery
from google import genai
from google.genai import types as genai_types
from gradio_client import Client, handle_file

import db

bot = Bot(token=os.environ.get("BOT_TOKEN"))
dp = Dispatcher()
ai_client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

APP_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://onrender.com")
FREE_ITEMS_LIMIT = 10
FREE_GENS_PER_DAY = 2
MODELS_FALLBACK = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen"
]



def cutout_to_white_bg(raw_bytes):
    temp_path = "/tmp/input_item.jpg"
    with open(temp_path, "wb") as f:
        f.write(raw_bytes)

    spaces = [
        ("briaai/RMBG-1.4", "/predict"),
        ("not-lain/background-removal", "/image"),
    ]
    for space_id, endpoint in spaces:
        try:
            hf_client = Client(space_id)
            result_path = hf_client.predict(handle_file(temp_path), api_name=endpoint)
            if isinstance(result_path, (list, tuple)):
                result_path = result_path
            fg = Image.open(result_path).convert("RGBA")
            white_bg = Image.new("RGBA", fg.size, (255, 255, 255, 255))
            white_bg.paste(fg, (0, 0), fg)
            final_img = white_bg.convert("RGB")
            out = BytesIO()
            final_img.save(out, format="JPEG", quality=88)
            return out.getvalue(), final_img
        except Exception:
            continue

    img = Image.open(BytesIO(raw_bytes)).convert("RGB")
    return raw_bytes, img



async def ask_gemini_json(contents):
    last_error = None
    for attempt, model_name in enumerate(MODELS_FALLBACK, start=1):
        try:
            response = await ai_client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=genai_types.GenerateContentConfig(response_mime_type="application/json")
            )
            parsed = json.loads(response.text)
            if isinstance(parsed, list) and len(parsed) > 0:
                return parsed[0]
            return parsed
        except Exception as e:
            last_error = e
            await asyncio.sleep(attempt * 1.2)
    raise last_error



@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    db.get_or_create_user(message.from_user.id, message.from_user.username)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть LOOKLY Atelier", web_app=WebAppInfo(url=f"{APP_URL}?uid={message.from_user.id}"))]
    ])
    await message.answer(
        "Добро пожаловать в **LOOKLY** — ваше персональное ИИ-ателье и цифровой архив гардероба.\n\n"
        "Нажмите кнопку ниже, чтобы открыть приложение в полноэкранном режиме.",
        reply_markup=kb,
        parse_mode="Markdown"
    )


@dp.pre_checkout_query()
async def pre_checkout_handler(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def successful_payment_handler(message: types.Message):
    db.supabase.table("users").update({"is_pro": True}).eq("user_id", message.from_user.id).execute()


async def serve_index(request):
    return web.FileResponse("static/index.html")


async def api_wardrobe(request):
    user_id = int(request.query.get("user_id", 0))
    user = db.get_or_create_user(user_id)
    items = db.get_user_wardrobe(user_id)
    return web.json_response({"is_pro": user.get("is_pro", False), "items": items})


async def api_photo(request):
    file_id = request.match_info["file_id"]
    file_info = await bot.get_file(file_id)
    photo_bytes = await bot.download_file(file_info.file_path)
    return web.Response(body=photo_bytes.read(), content_type="image/jpeg")


async def api_upload(request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    b64 = data.get("image_base64", "")

    if not b64 or not user_id:
        return web.json_response({"error": "Файл не получен"}, status=400)

    user = db.get_or_create_user(user_id)
    if not user.get("is_pro") and db.get_user_items_count(user_id) >= FREE_ITEMS_LIMIT:
        return web.json_response({"error": f"Лимит бесплатного тарифа ({FREE_ITEMS_LIMIT} вещей). Активируйте Privé PRO."})

    try:
        raw_bytes = base64.b64decode(b64.split(",")[-1])
        loop = asyncio.get_running_loop()
        clean_bytes, img = await loop.run_in_executor(None, cutout_to_white_bg, raw_bytes)

        sent_msg = await bot.send_photo(
            chat_id=user_id,
            photo=types.BufferedInputFile(clean_bytes, filename="item.jpg"),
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
    except Exception as e:
        return web.json_response({"error": f"Ошибка ИИ: {str(e)[:120]}"})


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
