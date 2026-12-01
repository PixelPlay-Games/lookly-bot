import os
from datetime import date
from supabase import create_client, Client

url: str = os.environ.get("SUPABASE_URL")
key: str = os.environ.get("SUPABASE_KEY")
supabase: Client = create_client(url, key)

def get_or_create_user(user_id: int, username: str = None):
    res = supabase.table("users").select("*").eq("user_id", user_id).execute()
    if not res.data:
        new_user = {"user_id": user_id, "username": username}
        supabase.table("users").insert(new_user).execute()
        return new_user
    return res.data[0]

def get_user_items_count(user_id: int) -> int:
    res = supabase.table("wardrobe").select("id", count="exact").eq("user_id", user_id).execute()
    return res.count or 0

def add_item(user_id: int, file_id: str, item_data: dict):
    data = {
        "user_id": user_id,
        "file_id": file_id,
        "category": item_data.get("category", "other"),
        "color": item_data.get("color", ""),
        "style": item_data.get("style", ""),
        "season": item_data.get("season", ""),
        "description": item_data.get("description", "Вещь")
    }
    supabase.table("wardrobe").insert(data).execute()

def get_user_wardrobe(user_id: int) -> list:
    res = supabase.table("wardrobe").select("*").eq("user_id", user_id).order("id", desc=True).execute()
    return res.data

def delete_item(user_id: int, item_id: int):
    supabase.table("wardrobe").delete().eq("user_id", user_id).eq("id", item_id).execute()


def check_and_increment_gen_limit(user_id: int, free_limit: int = 2) -> bool:
    user = get_or_create_user(user_id)
    if user.get("is_pro"):
        return True
    
    today = str(date.today())
    if user.get("last_gen_date") != today:
        supabase.table("users").update({"generations_today": 1, "last_gen_date": today}).eq("user_id", user_id).execute()
        return True
    
    if user.get("generations_today", 0) < free_limit:
        supabase.table("users").update({"generations_today": user["generations_today"] + 1}).eq("user_id", user_id).execute()
        return True
        
    return False

def delete_user_data(user_id: int):
    supabase.table("users").delete().eq("user_id", user_id).execute()
import json

def save_look(user_id: int, occasion: str, advice: str, items: list):
    data = {
        "user_id": int(user_id),
        "occasion": str(occasion),
        "advice": str(advice),
        "items_json": json.dumps(items, ensure_ascii=False)
    }
    res = supabase.table("looks").insert(data).execute()
    return res.data if res.data else {"ok": True}

def get_user_looks(user_id: int) -> list:
    res = supabase.table("looks").select("*").eq("user_id", user_id).order("id", desc=True).execute()
    looks = []
    for row in res.data:
        try:
            row["items"] = json.loads(row.get("items_json") or "[]")
        except Exception:
            row["items"] = []
        looks.append(row)
    return looks

def delete_look(user_id: int, look_id: int):
    supabase.table("looks").delete().eq("user_id", user_id).eq("id", look_id).execute()


