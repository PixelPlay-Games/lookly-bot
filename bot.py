import asyncio
import base64
import json
import os
from io import BytesIO
from PIL import Image
from pillow_heif import register_heif_opener
register_heif_opener()

import aiohttp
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
            "Ты люксовый фэшн-стилист. Проанализируй вещь или аксессуар на фото и верни ТОЛЬКО валидный JSON:\n"
            '{"category": "top | bottom | outerwear | shoes | accessory", '
            '"color": "цвет на русском с большой буквы", '
            '"style": "стиль на русском (Кэжуал, Офис, Вечерний, Спорт, Олд Мани)", '
            '"season": "сезон на русском (Всесезон, Лето, Демисезон, Зима)", '
            '"description": "точное название из 2-4 слов (например: Серебряная цепь, Классические часы, Белая рубашка)"}'
        )

        item_data = await ask_gemini_json([img, prompt])
        db.add_item(user_id, file_id, item_data)
        return web.json_response({"status": "ok", "item": item_data})
    except Exception as e:
        return web.json_response({"error": f"Ошибка ИИ: {str(e)[:120]}"})


async def get_city_weather(city: str) -> str:
    if not city:
        return ""
    try:
        async with aiohttp.ClientSession() as session:
            geo_url = f"https://open-meteo.com{city}&count=1&language=ru&format=json"
            async with session.get(geo_url, timeout=5) as resp:
                geo = await resp.json()
            results = geo.get("results")
            if results:
                loc = next(iter(results))
                lat, lon, resolved_name = loc["latitude"], loc["longitude"], loc["name"]
                w_url = f"https://open-meteo.com{lat}&longitude={lon}&current=temperature_2m,apparent_temperature,precipitation,wind_speed_10m"
                async with session.get(w_url, timeout=5) as w_resp:
                    w_data = await w_resp.json()
                curr = w_data.get("current", {})
                temp = curr.get("temperature_2m")
                feels = curr.get("apparent_temperature")
                precip = curr.get("precipitation", 0)
                rain_txt = "осадки" if precip > 0 else "без осадков"
                return f"{resolved_name} • {temp}°C (ощущается {feels}°C, {rain_txt})"
    except Exception:
        pass
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"https://wttr.in{city}?format=%l:+%t+(%f)&lang=ru", timeout=5) as r:
                if r.status == 200:
                    return (await r.text()).strip()
    except Exception:
        pass
    return ""



async def api_generate_look(request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    occasion = data.get("occasion", "casual")
    city = data.get("city", "").strip()

    items = db.get_user_wardrobe(user_id)
    if len(items) < 2:
        return web.json_response({"error": "Добавьте в гардероб хотя бы 2–3 вещи для создания образа."})

    user = db.get_or_create_user(user_id)
    is_pro = bool(user.get("is_pro"))

    if not db.check_and_increment_gen_limit(user_id, FREE_GENS_PER_DAY):
        return web.json_response({"error": f"Дневной лимит ({FREE_GENS_PER_DAY} образа) исчерпан. Активируйте Privé PRO для безлимита."})

    weather_info = await get_city_weather(city)
    weather_block = f"\nАктуальная погода: {weather_info}\nОбязательно подбери одежду и верхний слой строго по этой температуре и погоде!" if weather_info else ""

    if is_pro:
        acc_rule = (
            "2. Клиент имеет статус PRIVÉ PRO: если в гардеробе есть подходящие аксессуары (часы, цепочки, браслеты, ремни, очки, сумки), "
            "ОБЯЗАТЕЛЬНО включи их ID в образ и подробно поясни в вердикте, почему именно эти часы или цепочка подходят к этому комплекту."
        )
    else:
        acc_rule = (
            "2. Клиент на базовом тарифе: подбери только одежду и обувь (не добавляй аксессуары), а в конце совета одной фразой намекни, "
            "какой тип аксессуара (например, часы или цепь) завершил бы этот образ в режиме PRIVÉ PRO."
        )

    wardrobe_text = "\n".join([
        f"ID:{i['id']} | Категория:{i['category']} | {i['description']} (Цвет: {i['color']}, Стиль: {i['style']}, Сезон: {i['season']})"
        for i in items
    ])
    prompt = (
        f"Гардероб клиента:\n{wardrobe_text}\n\n"
           f"Собери безупречный образ под повод: { {'casual': 'повседневный город (Quiet Luxury)', 'business': 'деловой офис и встречи', 'evening': 'вечерний выход и ужин', 'travel': 'комфортная поездка и дорога', 'sport': 'спорт, зал и активный отдых', 'date': 'романтическое свидание с акцентами'}.get(occasion, occasion) }.{weather_block}\n"
        "Правила подбора:\n"
        "1. Собери гармоничную базу (верх + низ, и при необходимости верхнюю одежду и обувь).\n"
        f"{acc_rule}\n"
        "Верни ТОЛЬКО валидный JSON:\n"
        '{"selected_ids": [список числовых ID выбранных вещей], '
        '"advice": "лаконичный, экспертный совет персонального стилиста на русском"}'
    )

    try:
        result = await ask_gemini_json(prompt)
        selected_ids = result.get("selected_ids", [])
        selected_items = [i for i in items if i["id"] in selected_ids]
        return web.json_response({
            "items": selected_items,
            "advice": result.get("advice", ""),
            "weather": weather_info
        })
    except Exception:
        return web.json_response({"error": "Стилист сейчас занят. Нажмите кнопку еще раз."})


async def api_delete_item(request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    item_id = int(data.get("item_id", 0))
    if not user_id or not item_id:
        return web.json_response({"error": "Неверные данные"}, status=400)
    db.delete_item(user_id, item_id)
    return web.json_response({"status": "ok"})



async def api_create_invoice(request):
    link = await bot.create_invoice_link(
        title="LOOKLY PRIVÉ",
        description="Пожизненный доступ без ограничений к ИИ-стилисту и архиву гардероба",
        payload="pro_forever",
        currency="XTR",
        prices=[LabeledPrice(label="LOOKLY PRIVÉ", amount=150)]
    )
    return web.json_response({"invoice_link": link})
async def api_save_look(request):
    try:
        data = await request.json()
        user_id = int(data.get("user_id", 0))
        occasion = data.get("occasion", "")
        advice = data.get("advice", "")
        items = data.get("items", [])
        if not user_id or not items:
            return web.json_response({"error": "Нет данных образа"}, status=400)
        db.save_look(user_id, occasion, advice, items)
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"error": f"Ошибка БД: {str(e)[:100]}"}, status=500)


async def api_get_looks(request):
    user_id = int(request.query.get("user_id", 0))
    looks = db.get_user_looks(user_id)
    return web.json_response({"looks": looks})

async def api_delete_look(request):
    data = await request.json()
    user_id = int(data.get("user_id", 0))
    look_id = int(data.get("look_id", 0))
    db.delete_look(user_id, look_id)
    return web.json_response({"status": "ok"})

def run_virtual_tryon(person_bytes, garment_bytes, category_type):
    errors = []
    person_path = "/tmp/tryon_person.jpg"
    garment_path = "/tmp/tryon_garment.jpg"
    with open(person_path, "wb") as f:
        f.write(person_bytes)
    with open(garment_path, "wb") as f:
        f.write(garment_bytes)

    spaces = [
        "Nymbo/Virtual-Try-On",
        "franciszzj/Leffa",
        "Kwai-Kolors/Kolors-Virtual-Try-On",
        "yisol/IDM-VTON"
    ]
    for space_name in spaces:
        try:
            client = Client(space_name)
            api_info = client.view_api(return_format="dict")
            endpoints = list(api_info.get("named_endpoints", {}).keys())
            if not endpoints:
                errors.append(f"{space_name.split('/')[-1]}: no endpoints")
                continue
            target_ep = endpoints
            for ep in endpoints:
                if "tryon" in ep.lower() or "predict" in ep.lower() or "run" in ep.lower() or "viton" in ep.lower():
                    target_ep = ep
                    break

            ep_params = api_info["named_endpoints"][target_ep].get("parameters", [])
            kwargs = {}
            img_idx = 0
            for p in ep_params:
                pname = p.get("parameter_name") or p.get("label")
                ptype = str(p.get("type", "")).lower()
                if "image" in ptype or "file" in ptype or "dict" in ptype or "editor" in ptype:
                    val = handle_file(person_path) if img_idx == 0 else handle_file(garment_path)
                    if "dict" in ptype or "editor" in ptype:
                        val = {"background": val, "layers": [], "composite": None}
                    kwargs[pname] = val
                    img_idx += 1
                elif p.get("parameter_has_default"):
                    kwargs[pname] = p.get("parameter_default")
                elif "str" in ptype or "text" in ptype:
                    kwargs[pname] = "fashion clothing item"
                elif "bool" in ptype:
                    kwargs[pname] = True
                elif "int" in ptype or "float" in ptype or "number" in ptype:
                    kwargs[pname] = 20


            res = client.predict(**kwargs, api_name=target_ep)
            out_path = next(iter(res)) if isinstance(res, (list, tuple)) else res
            if isinstance(out_path, dict):
                out_path = out_path.get("path") or out_path.get("url")
            with open(out_path, "rb") as f:
                return base64.b64encode(f.read()).decode("utf-8"), None
        except Exception as e:
            errors.append(f"{space_name.split('/')[-1]}: {str(e)[:65]}")


    return None, " | ".join(errors)



async def api_try_on(request):
    data = await request.json()
    person_b64 = data.get("person_base64", "")
    garment_file_id = data.get("garment_file_id", "")
    category_type = data.get("category", "top")

    if not person_b64 or not garment_file_id:
        return web.json_response({"error": "Загрузите ваше фото для примерки"}, status=400)

    try:
        person_bytes = base64.b64decode(person_b64.split(",")[-1])
        file_info = await bot.get_file(garment_file_id)
        garment_stream = await bot.download_file(file_info.file_path)
        garment_bytes = garment_stream.read()

        loop = asyncio.get_running_loop()
        result_b64, err_text = await loop.run_in_executor(None, run_virtual_tryon, person_bytes, garment_bytes, category_type)
        if not result_b64:
            return web.json_response({"error": f"Примерочная: {err_text}"})
        return web.json_response({"result_base64": "data:image/jpeg;base64," + result_b64})
    except Exception as e:
        return web.json_response({"error": f"Ошибка примерки: {str(e)[:100]}"})

async def api_wardrobe_audit(request):
    data = await request.json()
    user_id, mode, hero_id = int(data.get("user_id", 0)), data.get("mode", "audit"), int(data.get("item_id", 0))
    if not db.get_or_create_user(user_id).get("is_pro"):
        return web.json_response({"error": "PRO_REQUIRED"})
    items = db.get_user_wardrobe(user_id)
    if len(items) < 2:
        return web.json_response({"error": "Добавьте хотя бы 2–3 вещи в гардероб."})
    w_txt = "\n".join([f"ID:{i['id']} | {i['category']} | {i['description']} ({i['color']}, {i['style']}, {i['season']})" for i in items])
    if mode == "audit":
        prompt = f"Гардероб:\n{w_txt}\nПроведи аудит базы Quiet Luxury и назови 4 вещи/аксессуара для докупки. Верни JSON: {{\"title\": \"Аудит гардероба\", \"report\": \"текст с \\n\", \"days\": []}}"
    else:
        tasks = {
            "capsule": "Собери капсулу на 5 дней (День 1 — День 5) из этих вещей.",
            "weekend": "Собери компактную капсулу на 3 дня поездки/уикенда (День 1 — День 3).",
            "hero": f"Собери 3 разных образа (Офис, Прогулка, Вечер) обязательно с вещью ID:{hero_id}."
        }
        prompt = f"Гардероб:\n{w_txt}\n{tasks.get(mode, tasks['capsule'])}\nВерни JSON: {{\"title\": \"Название капсулы\", \"report\": \"краткий совет\", \"days\": [{{\"label\": \"День 1 • Офис\", \"ids\":, \"note\": \"пояснение\"}}]}}"
    try:
        res = await ask_gemini_json(prompt)
        by_id = {i["id"]: i for i in items}
        days = [{"label": d.get("label", ""), "note": d.get("note", ""), "items": [by_id[x] for x in d.get("ids", []) if x in by_id]} for d in res.get("days", [])]
        return web.json_response({"title": res.get("title", "Капсула"), "report": res.get("report", ""), "days": days})
    except Exception:
        return web.json_response({"error": "Не удалось собрать капсулу. Попробуйте ещё раз."})



async def start_web_server():
    app = web.Application(client_max_size=15 * 1024 * 1024)
    app.router.add_get("/", serve_index)
    app.router.add_get("/api/wardrobe", api_wardrobe)
    app.router.add_get("/api/photo/{file_id}", api_photo)
    app.router.add_post("/api/upload", api_upload)
    app.router.add_post("/api/generate_look", api_generate_look)
    app.router.add_post("/api/create_invoice", api_create_invoice)
    app.router.add_post("/api/delete_item", api_delete_item)
    app.router.add_post("/api/save_look", api_save_look)
    app.router.add_get("/api/looks", api_get_looks)
    app.router.add_post("/api/delete_look", api_delete_look)
    app.router.add_post("/api/wardrobe_audit", api_wardrobe_audit)
    app.router.add_post("/api/try_on", api_try_on)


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
