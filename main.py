import asyncio
import hashlib
import logging
import traceback
from datetime import timedelta
from bson import ObjectId
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from auth_token import make_access_payload
from config import ADMIN_IDS, BOT_TOKEN, CONTENT_BOT_USERNAME, SUPPORT_URL
from mongo_db import (
    broadcast_jobs_col,
    demos_col,
    get_setting,
    now_utc,
    plans_col,
    seed_defaults,
    set_setting,
    upsert_user,
    used_screenshots_col,
    users_col,
)

logging.basicConfig(level=logging.INFO)


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def parse_int(v: str) -> int | None:
    try:
        return int(v)
    except Exception:
        return None


def get_segment_users(segment: str) -> list[int]:
    if segment == "vip":
        q = {"status": "approved", "revoked": 0}
    elif segment in ("no_plan", "unpaid"):
        q = {"$or": [{"status": {"$ne": "approved"}}, {"revoked": 1}]}
    elif segment == "expired":
        q = {"status": "expired"}
    else:
        q = {}
    return [d["user_id"] for d in users_col.find(q, {"user_id": 1})]


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str, photo_id: str | None = None, markup=None):
    for aid in ADMIN_IDS:
        try:
            if photo_id:
                await context.bot.send_photo(aid, photo_id, caption=text, parse_mode="Markdown", reply_markup=markup)
            else:
                await context.bot.send_message(aid, text, parse_mode="Markdown", reply_markup=markup)
        except Exception:
            pass


def main_menu_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("💎 View Plans", callback_data="menu_plans")],
        [InlineKeyboardButton("🎬 Free Demos", callback_data="menu_demo")],
        [InlineKeyboardButton("📌 My Status", callback_data="menu_status")],
    ]
    if get_setting("offer_active", "0") == "1" and get_setting("offer_text", "").strip():
        rows.insert(0, [InlineKeyboardButton("🔥 Active Offer", callback_data="menu_offer")])
    rows.append([InlineKeyboardButton("🆘 Support", url=SUPPORT_URL)])
    return InlineKeyboardMarkup(rows)


def plans_kb() -> InlineKeyboardMarkup:
    plans = list(plans_col.find({"active": 1}))
    rows = [
        [InlineKeyboardButton(f"{p['name']} — {p['price']}", callback_data=f"select_plan:{p['plan_key']}")]
        for p in plans
    ]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="back_home")])
    return InlineKeyboardMarkup(rows)


def admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Stats", callback_data="adm_stats"), InlineKeyboardButton("📣 Broadcast", callback_data="adm_bcast_menu")],
        [InlineKeyboardButton("🎬 Demos", callback_data="adm_demos"), InlineKeyboardButton("🔥 Toggle Offer", callback_data="adm_offer_toggle")],
        [InlineKeyboardButton("⏳ Pending", callback_data="adm_pending"), InlineKeyboardButton("⬅️ User Menu", callback_data="back_home")],
    ])


def bcast_menu_kb() -> InlineKeyboardMarkup:
    offer_on = get_setting("offer_active", "0") == "1"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 All Users (+VIP)", callback_data="bcast_pick:all_vip")],
        [InlineKeyboardButton("🆓 No Plan Only", callback_data="bcast_pick:no_plan")],
        [InlineKeyboardButton("👑 VIP Only", callback_data="bcast_pick:vip"), InlineKeyboardButton("⌛ Expired", callback_data="bcast_pick:expired")],
        [InlineKeyboardButton(f"🔥 Offer Mode: {'ON' if offer_on else 'OFF'}", callback_data="bcast_toggle_offer")],
        [InlineKeyboardButton("⬅️ Back", callback_data="adm_back")],
    ])


async def send_demo_with_reopen(context: ContextTypes.DEFAULT_TYPE, chat_id: int, demo_id: str):
    try:
        doc = demos_col.find_one({"_id": ObjectId(demo_id)})
    except Exception:
        return
    if not doc:
        return
    default_ttl = parse_int(get_setting("default_demo_ttl", "60")) or 60
    ttl = int(doc.get("ttl_seconds") or default_ttl)
    title = doc.get("title", "Demo")
    pos = doc.get("position", 1)
    cap = f"🎬 *{title}* (Pos:{pos} | Auto-delete:{ttl}s)"
    if doc.get("media_type") == "photo":
        msg = await context.bot.send_photo(chat_id, doc["file_id"], caption=cap, parse_mode="Markdown")
    else:
        msg = await context.bot.send_video(chat_id, doc["file_id"], caption=cap, parse_mode="Markdown", protect_content=True)

    async def _task():
        await asyncio.sleep(ttl)
        try:
            await context.bot.delete_message(chat_id, msg.message_id)
        except Exception:
            pass
        try:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🔄 Show Demo Again ({title})", callback_data=f"reopen_demo:{demo_id}")]])
            await context.bot.send_message(chat_id, f"🗑️ Demo *{title}* delete ho gaya. Dobara dekhne ke liye click karein:", parse_mode="Markdown", reply_markup=kb)
        except Exception:
            pass

    asyncio.create_task(_task())


async def expiry_reminder_job(context: ContextTypes.DEFAULT_TYPE):
    now = now_utc()
    soon = now + timedelta(hours=24)
    for u in users_col.find({"status": "approved", "revoked": 0, "expires_at": {"$ne": None}}):
        exp = u.get("expires_at")
        if not exp:
            continue
        exp_dt = exp if getattr(exp, "tzinfo", None) else exp.replace(tzinfo=timezone.utc)
        uid = u["user_id"]
        if exp_dt <= now:
            users_col.update_one({"user_id": uid}, {"$set": {"status": "expired", "updated_at": now}})
            try:
                await context.bot.send_message(uid, "⌛ Aapka plan expire ho gaya hai. Renew ke liye `/start` dabayein.", parse_mode="Markdown")
            except Exception:
                pass
        elif exp_dt <= soon and int(u.get("reminded_24h", 0)) == 0:
            users_col.update_one({"user_id": uid}, {"$set": {"reminded_24h": 1}})
            try:
                await context.bot.send_message(uid, "⏰ Reminder: Aapka plan 24 ghante mein expire hone wala hai.")
            except Exception:
                pass


async def broadcast_worker_job(context: ContextTypes.DEFAULT_TYPE):
    job = broadcast_jobs_col.find_one({"status": "running"}, sort=[("_id", 1)])
    if not job:
        return
    user_ids = get_segment_users(job["segment"])
    total = len(user_ids)
    idx = int(job.get("cursor_idx", 0))
    sent = int(job.get("sent_count", 0))
    blocked = int(job.get("blocked_count", 0))
    failed = int(job.get("failed_count", 0))

    offer_txt = get_setting("offer_text", "").strip()
    body = job.get("text") or ""
    if job.get("include_offer") and offer_txt:
        body = f"🔥 *Offer:* {offer_txt}\n\n{body}".strip()

    cta = InlineKeyboardMarkup([[InlineKeyboardButton("💎 Open Content Bot", url=f"https://t.me/{CONTENT_BOT_USERNAME}")]])

    processed = 0
    while idx < total and processed < 25:
        cur_job = broadcast_jobs_col.find_one({"_id": job["_id"]}, {"status": 1})
        if not cur_job or cur_job.get("status") != "running":
            return
        uid = user_ids[idx]
        while True:
            try:
                if job.get("media_type") == "photo" and job.get("file_id"):
                    await context.bot.send_photo(uid, job["file_id"], caption=body or None, parse_mode="Markdown", reply_markup=cta)
                elif job.get("media_type") == "video" and job.get("file_id"):
                    await context.bot.send_video(uid, job["file_id"], caption=body or None, parse_mode="Markdown", protect_content=True, reply_markup=cta)
                else:
                    await context.bot.send_message(uid, body or "Update!", parse_mode="Markdown", reply_markup=cta)
                sent += 1
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except Forbidden:
                blocked += 1
                break
            except Exception:
                failed += 1
                break
        idx += 1
        processed += 1
        await asyncio.sleep(0.06)

    new_status = "completed" if idx >= total else "running"
    broadcast_jobs_col.update_one(
        {"_id": job["_id"]},
        {"$set": {
            "total_count": total, "cursor_idx": idx, "sent_count": sent,
            "blocked_count": blocked, "failed_count": failed,
            "status": new_status, "updated_at": now_utc(),
        }},
    )
    if new_status == "completed":
        await notify_admins(context, f"✅ Broadcast complete! Sent:{sent} | Blocked:{blocked} | Failed:{failed}")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    upsert_user(u.id, u.full_name, u.username)
    for k in ("pending_demo", "pending_bcast", "awaiting_qr"):
        context.user_data.pop(k, None)

    if context.args and context.args[0].startswith("renew_"):
        await update.message.reply_text("⌛ Aapka plan expire/lock ho gaya hai. Renew ke liye plan chunein:", reply_markup=plans_kb())
        return

    await update.message.reply_text(f"Namaste {u.first_name}! 👋", reply_markup=main_menu_kb())


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "🛠️ **Admin Commands**\n"
        "• `/addplan <key> <days> <price> <Name>` | `/delplan <key>`\n"
        "• `/setupi <upi>` | `/setqr` | `/setoffer <text>`\n"
        "• `/grant <uid> <plan_key> <days>` | `/unlock <uid>` | `/revoke <uid>` | `/unrevoke <uid>`\n"
        "• `/adddemo <pos> <ttl> <title>` | `/setdemottl <sec>`\n"
        "• `/bcast_pause` | `/bcast_resume` | `/bcast_cancel`",
        parse_mode="Markdown",
        reply_markup=admin_kb(),
    )


async def addplan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args) < 4:
        return
    key = context.args[0].lower()
    days = parse_int(context.args[1])
    if not days:
        return
    plans_col.update_one(
        {"plan_key": key},
        {"$set": {"name": " ".join(context.args[3:]), "price": context.args[2], "days": days, "active": 1}},
        upsert=True,
    )
    await update.message.reply_text(f"✅ Plan `{key}` saved.", parse_mode="Markdown")


async def delplan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    plans_col.update_one({"plan_key": context.args[0].lower()}, {"$set": {"active": 0}})
    await update.message.reply_text("✅ Plan disabled.")


async def setupi_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    set_setting("upi_id", context.args[0].strip())
    await update.message.reply_text("✅ UPI updated.")


async def setqr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    context.user_data["awaiting_qr"] = True
    await update.message.reply_text("📸 QR photo bhejein.")


async def setoffer_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    set_setting("offer_text", " ".join(context.args).strip())
    set_setting("offer_active", "1")
    await update.message.reply_text("✅ Offer active.")


async def setdemottl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    ttl = parse_int(context.args[0])
    if ttl and ttl >= 10:
        set_setting("default_demo_ttl", str(ttl))
        await update.message.reply_text(f"✅ Default TTL: `{ttl}s`", parse_mode="Markdown")


async def adddemo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args) < 3:
        return
    pos, ttl = parse_int(context.args[0]), parse_int(context.args[1])
    if pos is None or ttl is None:
        return
    context.user_data["pending_demo"] = {"position": pos, "ttl": ttl, "title": " ".join(context.args[2:])}
    await update.message.reply_text("🎬 Demo photo/video bhejein.")


async def grant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args) < 3:
        return
    uid = parse_int(context.args[0])
    days = parse_int(context.args[2])
    if not uid or not days:
        return
    exp = now_utc() + timedelta(days=days)
    users_col.update_one(
        {"user_id": uid},
        {"$set": {"plan_key": context.args[1].lower(), "status": "approved", "revoked": 0, "expires_at": exp, "reminded_24h": 0, "updated_at": now_utc()}},
        upsert=True,
    )
    await update.message.reply_text(f"✅ Granted `{uid}`.", parse_mode="Markdown")


async def unlock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    uid = parse_int(context.args[0])
    if uid:
        users_col.update_one({"user_id": uid}, {"$set": {"status": "none", "updated_at": now_utc()}})
        await update.message.reply_text(f"🔓 `{uid}` unlocked.", parse_mode="Markdown")


async def revoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    uid = parse_int(context.args[0])
    if uid:
        users_col.update_one({"user_id": uid}, {"$set": {"revoked": 1, "updated_at": now_utc()}})
        await update.message.reply_text(f"🚫 `{uid}` revoked.", parse_mode="Markdown")


async def unrevoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args:
        return
    uid = parse_int(context.args[0])
    if uid:
        users_col.update_one({"user_id": uid}, {"$set": {"revoked": 0, "updated_at": now_utc()}})
        await update.message.reply_text(f"✅ `{uid}` unrevoked.", parse_mode="Markdown")


async def bcast_ctrl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    cmd = update.message.text.split()[0].lower()
    st = {"/bcast_pause": "paused", "/bcast_resume": "running", "/bcast_cancel": "cancelled"}.get(cmd)
    if not st:
        return
    job = broadcast_jobs_col.find_one({"status": {"$in": ["running", "paused"]}}, sort=[("_id", -1)])
    if not job:
        await update.message.reply_text("Koi active broadcast nahi hai.")
        return
    broadcast_jobs_col.update_one({"_id": job["_id"]}, {"$set": {"status": st, "updated_at": now_utc()}})
    await update.message.reply_text(f"✅ Broadcast -> `{st}`", parse_mode="Markdown")


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = q.from_user
    upsert_user(u.id, u.full_name, u.username)
    data = q.data

    if data == "back_home":
        await q.edit_message_text(f"Namaste {u.first_name}! 👋", reply_markup=main_menu_kb())
    elif data == "adm_back" and is_admin(u.id):
        await q.edit_message_text("🛠️ **Admin Panel**", parse_mode="Markdown", reply_markup=admin_kb())
    elif data == "adm_bcast_menu" and is_admin(u.id):
        await q.edit_message_text("📣 **Broadcast Segment Chunein:**", parse_mode="Markdown", reply_markup=bcast_menu_kb())
    elif data == "bcast_toggle_offer" and is_admin(u.id):
        set_setting("offer_active", "0" if get_setting("offer_active", "0") == "1" else "1")
        await q.edit_message_text("📣 **Broadcast Segment Chunein:**", parse_mode="Markdown", reply_markup=bcast_menu_kb())
    elif data.startswith("bcast_pick:") and is_admin(u.id):
        seg = data.split(":", 1)[1]
        inc = 1 if get_setting("offer_active", "0") == "1" else 0
        context.user_data["pending_bcast"] = {"segment": seg, "include_offer": inc}
        await q.edit_message_text(f"✍️ Segment: `{seg}` | Offer: `{inc}`\nAb text ya photo/video bhejein.", parse_mode="Markdown")
    elif data == "menu_offer":
        await q.edit_message_text(f"🔥 **Offer**\n\n{get_setting('offer_text', '')}", parse_mode="Markdown", reply_markup=plans_kb())
    elif data == "menu_plans":
        await q.edit_message_text("📋 **Plans**", parse_mode="Markdown", reply_markup=plans_kb())
    elif data == "menu_demo":
        demos = list(demos_col.find().sort([("position", 1), ("_id", 1)]))
        if not demos:
            await q.edit_message_text("🎬 Koi demo nahi hai.", reply_markup=main_menu_kb())
            return
        for d in demos:
            await send_demo_with_reopen(context, u.id, str(d["_id"]))
    elif data.startswith("reopen_demo:"):
        await send_demo_with_reopen(context, u.id, data.split(":", 1)[1])
    elif data == "menu_status":
        doc = users_col.find_one({"user_id": u.id}) or {}
        st = doc.get("status", "none")
        if doc.get("revoked"):
            txt = "🚫 Aapka access **REVOKED** hai."
        elif st == "approved":
            link = f"https://t.me/{CONTENT_BOT_USERNAME}?start={make_access_payload(u.id, doc.get('plan_key', 'vip'))}"
            txt = f"✅ Plan: `{doc.get('plan_key')}`\n🔗 Content Bot: {link}"
        else:
            txt = f"📌 Status: `{st.upper()}`"
        await q.edit_message_text(txt, parse_mode="Markdown", reply_markup=main_menu_kb())
    elif data.startswith("select_plan:"):
        pkey = data.split(":", 1)[1]
        plan = plans_col.find_one({"plan_key": pkey, "active": 1})
        if not plan:
            return
        doc = users_col.find_one({"user_id": u.id}) or {}
        if doc.get("status") == "pending":
            await q.edit_message_text("⏳ Screenshot pehle se **PENDING** hai.", parse_mode="Markdown")
            return
        users_col.update_one({"user_id": u.id}, {"$set": {"plan_key": pkey, "status": "awaiting_screenshot", "updated_at": now_utc()}})
        cap = f"💳 *{plan['name']}* — *{plan['price']}*\nUPI ID: `{get_setting('upi_id')}`\nPayment karke screenshot bhejein."
        qr = get_setting("qr_file_id")
        if qr:
            await q.message.reply_photo(qr, caption=cap, parse_mode="Markdown")
        else:
            await q.edit_message_text(cap, parse_mode="Markdown")
    elif is_admin(u.id) and data == "adm_stats":
        await q.edit_message_text(
            f"📊 Total:{users_col.count_documents({})} | VIP:{users_col.count_documents({'status':'approved','revoked':0})} | Pending:{users_col.count_documents({'status':'pending'})}",
            reply_markup=admin_kb(),
        )
    elif is_admin(u.id) and data == "adm_pending":
        rows = list(users_col.find({"status": "pending"}).limit(20))
        await q.edit_message_text("\n".join(f"`{r['user_id']}` | `{r.get('plan_key')}`" for r in rows) or "No pending.", parse_mode="Markdown", reply_markup=admin_kb())
    elif is_admin(u.id) and data == "adm_demos":
        rows = list(demos_col.find().sort([("position", 1), ("_id", 1)]))
        await q.edit_message_text("\n".join(f"Pos:{r.get('position')} TTL:{r.get('ttl_seconds')}s {r.get('title')}" for r in rows) or "No demos.", reply_markup=admin_kb())
    elif is_admin(u.id) and data == "adm_offer_toggle":
        set_setting("offer_active", "0" if get_setting("offer_active", "0") == "1" else "1")
        await q.edit_message_text(f"🔥 Offer: `{get_setting('offer_active')}`", parse_mode="Markdown", reply_markup=admin_kb())
    elif data.startswith("admin_approve:") or data.startswith("admin_reject:"):
        if not is_admin(u.id):
            await q.answer("Sirf Admin.", show_alert=True)
            return
        act, uid_s, pkey = data.split(":", 2)
        uid = int(uid_s)
        plan = plans_col.find_one({"plan_key": pkey}) or {"name": pkey, "days": 7}
        if act == "admin_approve":
            exp = now_utc() + timedelta(days=int(plan.get("days", 7)))
            users_col.update_one(
                {"user_id": uid},
                {"$set": {"plan_key": pkey, "status": "approved", "revoked": 0, "expires_at": exp, "reminded_24h": 0, "updated_at": now_utc()}},
            )
            link = f"https://t.me/{CONTENT_BOT_USERNAME}?start={make_access_payload(uid, pkey)}"
            await q.edit_message_caption((q.message.caption or "") + "\n\n✅ APPROVED")
            await context.bot.send_message(uid, f"🎉 *{plan['name']}* approve!\n🔗 Content Bot: {link}", parse_mode="Markdown")
        else:
            users_col.update_one({"user_id": uid}, {"$set": {"status": "rejected", "updated_at": now_utc()}})
            await q.edit_message_caption((q.message.caption or "") + "\n\n❌ REJECTED")
            await context.bot.send_message(uid, f"❌ *{plan['name']}* reject hua.", parse_mode="Markdown")


async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return
    pending = context.user_data.pop("pending_bcast", None)
    if not pending:
        return
    broadcast_jobs_col.insert_one({
        "segment": pending["segment"], "include_offer": pending["include_offer"],
        "text": update.message.text, "media_type": None, "file_id": None,
        "status": "running", "cursor_idx": 0, "total_count": 0,
        "sent_count": 0, "blocked_count": 0, "failed_count": 0,
        "created_at": now_utc(), "updated_at": now_utc(),
    })
    await update.message.reply_text("📣 Broadcast queued.")


async def media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    upsert_user(u.id, u.full_name, u.username)

    if is_admin(u.id) and context.user_data.pop("awaiting_qr", False) and update.message.photo:
        set_setting("qr_file_id", update.message.photo[-1].file_id)
        await update.message.reply_text("✅ QR updated.")
        return

    pending_bcast = context.user_data.pop("pending_bcast", None)
    if is_admin(u.id) and pending_bcast:
        mtype = "photo" if update.message.photo else ("video" if update.message.video else None)
        fid = update.message.photo[-1].file_id if update.message.photo else (update.message.video.file_id if update.message.video else None)
        if mtype and fid:
            broadcast_jobs_col.insert_one({
                "segment": pending_bcast["segment"], "include_offer": pending_bcast["include_offer"],
                "text": update.message.caption or "", "media_type": mtype, "file_id": fid,
                "status": "running", "cursor_idx": 0, "total_count": 0,
                "sent_count": 0, "blocked_count": 0, "failed_count": 0,
                "created_at": now_utc(), "updated_at": now_utc(),
            })
            await update.message.reply_text("📣 Media broadcast queued.")
            return

    pending_demo = context.user_data.pop("pending_demo", None)
    if is_admin(u.id) and pending_demo:
        mtype = "photo" if update.message.photo else ("video" if update.message.video else None)
        fid = update.message.photo[-1].file_id if update.message.photo else (update.message.video.file_id if update.message.video else None)
        if mtype and fid:
            demos_col.insert_one({
                "position": pending_demo["position"], "title": pending_demo["title"],
                "file_id": fid, "media_type": mtype, "ttl_seconds": pending_demo["ttl"],
            })
            await update.message.reply_text("✅ Demo saved.")
            return

    if not update.message.photo:
        return

    doc = users_col.find_one({"user_id": u.id}) or {}
    if doc.get("status") == "pending":
        await update.message.reply_text("⏳ Pehla screenshot **PENDING** hai.", parse_mode="Markdown")
        return
    if doc.get("status") != "awaiting_screenshot":
        await update.message.reply_text("Pehle `/start` → **View Plans** se plan chunein.", parse_mode="Markdown")
        return

    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    file_hash = hashlib.sha256(await tg_file.download_as_bytearray()).hexdigest()

    if used_screenshots_col.find_one({"file_hash": file_hash}):
        await update.message.reply_text("⚠️ Duplicate screenshot block kiya gaya.")
        return
    used_screenshots_col.insert_one({"file_hash": file_hash, "user_id": u.id, "created_at": now_utc()})

    pkey = doc.get("plan_key", "basic")
    plan = plans_col.find_one({"plan_key": pkey}) or {"name": pkey, "price": ""}
    users_col.update_one({"user_id": u.id}, {"$set": {"status": "pending", "updated_at": now_utc()}})
    await update.message.reply_text("✅ Screenshot **PENDING** mein gaya.")

    await notify_admins(
        context,
        f"🧾 **Proof**\n• User: {u.full_name} (`{u.id}`)\n• Plan: *{plan['name']}* ({plan['price']})",
        photo_id=photo.file_id,
        markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approve", callback_data=f"admin_approve:{u.id}:{pkey}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"admin_reject:{u.id}:{pkey}"),
        ]]),
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    tb = "".join(traceback.format_exception(type(context.error), context.error, context.error.__traceback__))[-800:]
    await notify_admins(context, f"⚠️ **Error**\n```\n{tb}\n```")


async def post_init(app):
    seed_defaults()
    app.job_queue.run_repeating(expiry_reminder_job, interval=3600, first=60)
    app.job_queue.run_repeating(broadcast_worker_job, interval=3, first=5)


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()
    for name, fn in [
        ("start", start_cmd), ("admin", admin_cmd), ("addplan", addplan_cmd), ("delplan", delplan_cmd),
        ("setupi", setupi_cmd), ("setqr", setqr_cmd), ("setoffer", setoffer_cmd),
        ("setdemottl", setdemottl_cmd), ("adddemo", adddemo_cmd),
        ("grant", grant_cmd), ("unlock", unlock_cmd), ("revoke", revoke_cmd), ("unrevoke", unrevoke_cmd),
        ("bcast_pause", bcast_ctrl_cmd), ("bcast_resume", bcast_ctrl_cmd), ("bcast_cancel", bcast_ctrl_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO, media_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_text))
    app.add_error_handler(error_handler)
    app.run_polling()


if __name__ == "__main__":
    main()
