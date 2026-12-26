import asyncio
import os
import re
import time
from datetime import datetime

from dotenv import load_dotenv
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ButtonStyle
from aytgcalls import AyClient, AyCreds
from pymongo import MongoClient

load_dotenv()

# ---------- Config ----------
API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")

db = MongoClient(MONGO_URI)["vc_controller"]
accounts_col = db["accounts"]
gc_col = db["target_gc"]
state_col = db["user_state"]

bot = Client("vc_bot", bot_token=BOT_TOKEN, api_id=API_ID, api_hash=API_HASH)

active_clients = {}
PAGE_SIZE = 10


# ---------- Helpers ----------
def get_accounts(user_id):
    return list(accounts_col.find({"user_id": user_id}).sort("added_at", 1))


def get_state(user_id):
    doc = state_col.find_one({"user_id": user_id})
    return doc.get("state") if doc else None


def get_state_data(user_id):
    doc = state_col.find_one({"user_id": user_id})
    return doc.get("data", {}) if doc else {}


def set_state(user_id, state, data=None):
    state_col.update_one(
        {"user_id": user_id},
        {"$set": {"state": state, "data": data or {}}},
        upsert=True,
    )


def clear_state(user_id):
    state_col.delete_one({"user_id": user_id})


def normalize_phone(raw: str) -> str:
    """Spaces, dashes, brackets sab hata ke + prefix ke saath clean number."""
    cleaned = re.sub(r"[^\d+]", "", raw.strip())
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        cleaned = "+" + cleaned
    return cleaned


def main_kb(user_id):
    accs = get_accounts(user_id)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Account", callback_data="add_acc", style=ButtonStyle.SUCCESS)],
        [InlineKeyboardButton(f"📋 Accounts ({len(accs)})", callback_data="list_acc:0", style=ButtonStyle.PRIMARY)],
        [InlineKeyboardButton("🗑 Remove Account", callback_data="remove_acc:0", style=ButtonStyle.DANGER)],
        [InlineKeyboardButton("➕ Add GC", callback_data="add_gc", style=ButtonStyle.SUCCESS)],
        [InlineKeyboardButton("🗑 Remove GC", callback_data="remove_gc", style=ButtonStyle.DANGER)],
        [InlineKeyboardButton("▶️ START", callback_data="start_join", style=ButtonStyle.PRIMARY)],
        [InlineKeyboardButton("⏹ Leave VC", callback_data="leave_vc", style=ButtonStyle.DANGER)],
    ])


# ---------- /start ----------
@bot.on_message(filters.command("start") & filters.private)
async def start(_, msg):
    clear_state(msg.from_user.id)
    await msg.reply(
        "**VC Controller**\n\nAccounts add karo, GC set karo, phir START dabao.",
        reply_markup=main_kb(msg.from_user.id),
    )


# ---------- Add Account (session generation) ----------
@bot.on_callback_query(filters.regex("^add_acc$"))
async def add_acc_cb(_, query):
    set_state(query.from_user.id, "awaiting_api_id")
    await query.message.edit_text(
        "**Session Generate**\n\nStep 1: Apna `API_ID` bhejo.\n\n"
        "(my.telegram.org → API development tools se lo)",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔙 Cancel", callback_data="back_main", style=ButtonStyle.DANGER)
        ]]),
    )


@bot.on_message(filters.private & ~filters.command(["start"]))
async def handle_input(_, msg):
    uid = msg.from_user.id
    st = get_state(uid)
    if not st:
        return

    # ---------- Session Generation Steps ----------
    if st == "awaiting_api_id":
        try:
            api_id = int(msg.text.strip())
        except ValueError:
            await msg.reply("❌ API_ID sirf number hona chahiye. Dobara bhejo.")
            return
        set_state(uid, "awaiting_api_hash", {"api_id": api_id})
        await msg.reply("Step 2: `API_HASH` bhejo.")

    elif st == "awaiting_api_hash":
        data = get_state_data(uid)
        set_state(uid, "awaiting_phone", {**data, "api_hash": msg.text.strip()})
        await msg.reply("Step 3: Phone number bhejo (`+91...` ya `91...` ya spaces ke saath bhi chalega).")

    elif st == "awaiting_phone":
        data = get_state_data(uid)
        phone = normalize_phone(msg.text)
        await msg.reply(f"⏳ `{phone}` par code bhej raha hu...")

        try:
            tmp = Client(
                f"tmp_{uid}_{int(time.time())}",
                api_id=data["api_id"],
                api_hash=data["api_hash"],
                in_memory=True,
            )
            await tmp.connect()
            sent = await tmp.send_code(phone)
            await tmp.disconnect()
            set_state(uid, "awaiting_otp", {**data, "phone": phone, "phone_code_hash": sent.phone_code_hash})
            await msg.reply("Step 4: OTP bhejo (Telegram pe aaya hoga).")
        except Exception as e:
            await msg.reply(f"❌ Code bhejne mein error: `{e}`\nDobara phone bhejo.")
            set_state(uid, "awaiting_phone", data)

    elif st == "awaiting_otp":
        data = get_state_data(uid)
        otp = msg.text.strip().replace(" ", "")
        await msg.reply("⏳ Verify kar raha hu...")

        try:
            tmp = Client(
                f"tmp_{uid}_{int(time.time())}",
                api_id=data["api_id"],
                api_hash=data["api_hash"],
                in_memory=True,
            )
            await tmp.connect()
            await tmp.sign_in(
                phone_number=data["phone"],
                phone_code_hash=data["phone_code_hash"],
                phone_code=otp,
            )
            # 2FA check
            me = await tmp.get_me()
            await tmp.disconnect()
            set_state(uid, "awaiting_2fa", {**data, "otp": otp})
            await msg.reply("Step 5: 2FA password bhejo (agar hai, warna `skip` likho).")
        except Exception as e:
            err = str(e).lower()
            if "password" in err or "session_password_needed" in err:
                set_state(uid, "awaiting_2fa", {**data, "otp": otp})
                await msg.reply("Step 5: 2FA password bhejo (agar hai, warna `skip` likho).")
            else:
                await msg.reply(f"❌ OTP verify error: `{e}`\nDobara OTP bhejo.")
                set_state(uid, "awaiting_otp", data)

    elif st == "awaiting_2fa":
        data = get_state_data(uid)
        pwd = msg.text.strip()
        await msg.reply("⏳ Session generate kar raha hu...")

        try:
            tmp = Client(
                f"tmp_{uid}_{int(time.time())}",
                api_id=data["api_id"],
                api_hash=data["api_hash"],
                in_memory=True,
            )
            await tmp.connect()
            await tmp.sign_in(
                phone_number=data["phone"],
                phone_code_hash=data["phone_code_hash"],
                phone_code=data["otp"],
            )
            if pwd.lower() != "skip":
                await tmp.check_password(pwd)
            session_string = await tmp.export_session_string()
            me = await tmp.get_me()
            await tmp.disconnect()

            name = f"{me.first_name or 'acc'}_{me.id}"
            acc_id = f"{uid}_{me.id}_{int(time.time())}"
            accounts_col.insert_one({
                "user_id": uid,
                "acc_id": acc_id,
                "name": name,
                "session": session_string,
                "tg_user_id": me.id,
                "added_at": datetime.utcnow(),
            })
            clear_state(uid)
            await msg.reply(
                f"✅ **{name}** add ho gaya!\nTotal accounts: {len(get_accounts(uid))}",
                reply_markup=main_kb(uid),
            )
        except Exception as e:
            await msg.reply(f"❌ Session error: `{e}`\nDobara try karo.")
            clear_state(uid)
            await msg.reply("**Main Menu**", reply_markup=main_kb(uid))

    # ---------- GC Add ----------
    elif st == "awaiting_gc":
        text = msg.text.strip()
        try:
            # Link / username / chat_id resolve
            if text.startswith("http") or text.startswith("t.me/"):
                chat = await bot.get_chat(text)
            else:
                chat = await bot.get_chat(text)
            gc_col.update_one(
                {"user_id": uid},
                {"$set": {"chat_id": chat.id, "title": chat.title, "link": text}},
                upsert=True,
            )
            clear_state(uid)
            await msg.reply(
                f"✅ GC set: **{chat.title}** (`{chat.id}`)",
                reply_markup=main_kb(uid),
            )
        except Exception as e:
            await msg.reply(f"❌ GC resolve error: `{e}`\nDobara link/username/chat_id bhejo.")

    # ---------- Custom Count ----------
    elif st == "awaiting_custom_count":
        try:
            count = int(msg.text.strip())
            total = len(get_accounts(uid))
            if count < 1 or count > total:
                await msg.reply(f"❌ Number 1 se {total} ke beech hona chahiye.")
                return
            await do_join(msg, count)
        except ValueError:
            await msg.reply("❌ Sirf number bhejo.")


# ---------- Accounts List (paginated) ----------
@bot.on_callback_query(filters.regex("^list_acc:(\\d+)$"))
async def list_acc_cb(_, query):
    page = int(query.data.split(":")[1])
    accs = get_accounts(query.from_user.id)
    if not accs:
        await query.answer("Koi account nahi", show_alert=True)
        return

    total_pages = (len(accs) + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(page, total_pages - 1))
    start_i = page * PAGE_SIZE
    page_accs = accs[start_i:start_i + PAGE_SIZE]

    kb = []
    for a in page_accs:
        kb.append([InlineKeyboardButton(
            f"👤 {a['name']}",
            callback_data=f"acc_detail:{a['acc_id']}",
            style=ButtonStyle.DEFAULT,
        )])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"list_acc:{page-1}", style=ButtonStyle.PRIMARY))
    nav.append(InlineKeyboardButton(f"{page+1}/{total_pages}", callback_data="noop", style=ButtonStyle.DEFAULT))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"list_acc:{page+1}", style=ButtonStyle.PRIMARY))
    kb.append(nav)
    kb.append([InlineKeyboardButton("🔙 Back", callback_data="back_main", style=ButtonStyle.DANGER)])

    await query.message.edit_text(
        f"**Accounts** (Total: {len(accs)})",
        reply_markup=InlineKeyboardMarkup(kb),
    )


# ---------- Account Detail / Remove ----------
@bot.on_callback_query(filters.regex("^acc_detail:"))
async def acc_detail_cb(_, query):
    acc_id = query.data.split(":")[1]
    acc = accounts_col.find_one({"user_id": query.from_user.id, "acc_id": acc_id})
    if not acc:
        await query.answer("Account nahi mila", show_alert=True)
        return
    await query.message.edit_text(
        f"**Account:** {acc['name']}\n"
        f"**ID:** `{acc_id}`\n"
        f"**Added:** {acc['added_at'].strftime('%Y-%m-%d %H:%M')}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Remove This Account", callback_data=f"del_acc:{acc_id}", style=ButtonStyle.DANGER)],
            [InlineKeyboardButton("🔙 Back", callback_data="list_acc:0", style=ButtonStyle.PRIMARY)],
        ]),
    )


@bot.on_callback_query(filters.regex("^del_acc:"))
async def del_acc_cb(_, query):
    acc_id = query.data.split(":")[1]
    uid = query.from_user.id
    if uid in active_clients and acc_id in active_clients[uid]:
        try:
            gc = gc_col.find_one({"user_id": uid})
            if gc:
                await active_clients[uid][acc_id].leave(gc["chat_id"])
            await active_clients[uid][acc_id].stop()
        except Exception:
            pass
        del active_clients[uid][acc_id]
    accounts_col.delete_one({"user_id": uid, "acc_id": acc_id})
    await query.answer("Removed ✅")
    await list_acc_cb(_, query)


# ---------- Remove Account Menu ----------
@bot.on_callback_query(filters.regex("^remove_acc:(\\d+)$"))
async def remove_acc_menu(_, query):
    page = int(query.data.split(":")[1])
    accs = get_accounts(query.from_user.id)
    if not accs:
        await query.answer("Koi account nahi", show_alert=True)
        return

    total_pages = (len(accs) + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(page, total_pages - 1))
    page_accs = accs[page*PAGE_SIZE:(page+1)*PAGE_SIZE]

    kb = []
    for a in page_accs:
        kb.append([InlineKeyboardButton(
            f"❌ {a['name']}",
            callback_data=f"del_acc:{a['acc_id']}",
            style=ButtonStyle.DANGER,
        )])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"remove_acc:{page-1}", style=ButtonStyle.PRIMARY))
    nav.append(InlineKeyboardButton(f"{page+1}/{total_pages}", callback_data="noop", style=ButtonStyle.DEFAULT))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"remove_acc:{page+1}", style=ButtonStyle.PRIMARY))
    kb.append(nav)
    kb.append([InlineKeyboardButton("🔙 Back", callback_data="back_main", style=ButtonStyle.DANGER)])

    await query.message.edit_text("**Remove Account:**", reply_markup=InlineKeyboardMarkup(kb))


# ---------- Add GC ----------
@bot.on_callback_query(filters.regex("^add_gc$"))
async def add_gc_cb(_, query):
    set_state(query.from_user.id, "awaiting_gc")
    await query.message.edit_text(
        "**GC Add**\n\nGroup ka link / username / chat_id bhejo.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔙 Cancel", callback_data="back_main", style=ButtonStyle.DANGER)
        ]]),
    )


# ---------- START: Ask count ----------
@bot.on_callback_query(filters.regex("^start_join$"))
async def start_join_cb(_, query):
    uid = query.from_user.id
    accs = get_accounts(uid)
    if not accs:
        await query.answer("Pehle account add karo", show_alert=True)
        return
    gc = gc_col.find_one({"user_id": uid})
    if not gc:
        await query.answer("Pehle GC add karo", show_alert=True)
        return

    set_state(uid, "awaiting_count", {"total": len(accs)})
    await query.message.edit_text(
        f"**Total Accounts:** {len(accs)}\n\n"
        f"Kitne accounts bithane hai? Number bhejo (1-{len(accs)}).\n\n"
        f"Ya niche se choose karo:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"All ({len(accs)})", callback_data=f"join_count:{len(accs)}", style=ButtonStyle.PRIMARY)],
            [InlineKeyboardButton("Custom Number", callback_data="join_custom", style=ButtonStyle.SUCCESS)],
            [InlineKeyboardButton("🔙 Back", callback_data="back_main", style=ButtonStyle.DANGER)],
        ]),
    )


@bot.on_callback_query(filters.regex("^join_count:(\\d+)$"))
async def join_count_cb(_, query):
    count = int(query.data.split(":")[1])
    await do_join(query, count)


@bot.on_callback_query(filters.regex("^join_custom$"))
async def join_custom_cb(_, query):
    set_state(query.from_user.id, "awaiting_custom_count")
    await query.message.edit_text("Number bhejo (kitne accounts bithane hai):")


# ---------- JOIN LOGIC (mic muted) ----------
async def do_join(event_or_msg, count):
    if hasattr(event_or_msg, "message"):
        uid = event_or_msg.from_user.id
        edit = event_or_msg.message.edit_text
    else:
        uid = event_or_msg.from_user.id
        edit = event_or_msg.reply

    accs = get_accounts(uid)
    gc = gc_col.find_one({"user_id": uid})
    chat_id = gc["chat_id"]

    selected = accs[:count]
    await edit(f"⏳ Joining {len(selected)} accounts into VC (mic muted)...")

    clients = active_clients.get(uid, {})
    joined = 0
    for i, acc in enumerate(selected):
        try:
            creds = AyCreds(
                api_id=API_ID,
                api_hash=API_HASH,
                session_string=acc["session"],
            )
            ay = AyClient(creds)
            await ay.start()
            await ay.join(chat_id)
            # Mic muted rakho
            try:
                await ay.mute(chat_id)
            except Exception:
                pass  # Agar mute method na chale toh join toh ho gaya
            clients[acc["acc_id"]] = ay
            joined += 1
            await asyncio.sleep(3 + (i % 3))
        except Exception as e:
            print(f"Failed {acc['name']}: {e}")

    active_clients[uid] = clients
    await edit(
        f"✅ **{joined}/{len(selected)}** accounts VC me join ho gaye (mic muted).\n"
        f"GC: `{chat_id}`\n\n"
        f"Leave karne ke liye ⏹ Leave VC dabao.",
        reply_markup=main_kb(uid),
    )


# ---------- Leave VC ----------
@bot.on_callback_query(filters.regex("^leave_vc$"))
async def leave_vc_cb(_, query):
    uid = query.from_user.id
    clients = active_clients.get(uid, {})
    if not clients:
        await query.answer("Koi active client nahi", show_alert=True)
        return
    gc = gc_col.find_one({"user_id": uid})
    chat_id = gc["chat_id"] if gc else None

    left = 0
    for acc_id, ay in list(clients.items()):
        try:
            if chat_id:
                await ay.leave(chat_id)
            await ay.stop()
            left += 1
        except Exception:
            pass
    active_clients[uid] = {}
    await query.answer(f"{left} accounts left ✅")
    await query.message.edit_text("**Sab leave ho gaye.**", reply_markup=main_kb(uid))


# ---------- Back / Noop ----------
@bot.on_callback_query(filters.regex("^back_main$"))
async def back_main(_, query):
    clear_state(query.from_user.id)
    await query.message.edit_text("**Main Menu**", reply_markup=main_kb(query.from_user.id))


@bot.on_callback_query(filters.regex("^noop$"))
async def noop(_, query):
    await query.answer()


bot.run()
