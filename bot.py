import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, BackgroundTasks, HTTPException, Request
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
from telegram.ext import ApplicationBuilder, CommandHandler, CallbackQueryHandler, MessageHandler, filters
from invite_sign import verify_invite

load_dotenv()
TOKEN=os.getenv("TOKEN") or os.getenv("TELEGRAM_TOKEN") or ""
WEBAPP_URL=os.getenv("WEBAPP_URL","https://gulyai-webapp.vercel.app").rstrip("/")
ADMIN_ID=int(os.getenv("ADMIN_ID","987664835"))
log=logging.getLogger("gulyai")
logging.basicConfig(level=logging.INFO)
# Prevent httpx logging Telegram URLs (which contain the token).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
class RedactToken(logging.Filter):
    def filter(self,record):
        if TOKEN and isinstance(record.args,tuple):
            record.args=tuple(value.replace(TOKEN,"[redacted]") if isinstance(value,str) else value for value in record.args)
        return True
logging.getLogger("uvicorn.access").addFilter(RedactToken())
bot_app=None

def admin(update):
    return update.effective_user.id==ADMIN_ID and update.effective_chat.type=="private"

def open_app(label="🌿 Гулять"):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label,web_app=WebAppInfo(url=WEBAPP_URL))]])

def event(name,uid,**fields):
    digest=hmac.new(TOKEN.encode(),f"analytics:{uid}".encode(),hashlib.sha256).hexdigest()[:16]
    log.info("event=%s user=%s %s",name,digest," ".join(f"{k}={v}" for k,v in fields.items()))

async def start(update,context):
    source=context.args[0] if context.args and re.fullmatch(r"[A-Za-z0-9_-]{1,64}",context.args[0]) else "direct"
    event("start",update.effective_user.id,source=source)
    await update.message.reply_text(
        "Привет! Это Gulyai 👣\n\n"
        "Прогулка, кофе, пробежка или компания для прогулки с собакой. Найди людей рядом, выбери занятие и предложи встречу.\n\n"
        "📲 Добавь Gulyai на главный экран телефона через меню приложения, чтобы открывать его одним касанием.\n\n"
        "Только 18+. Встречайся в людных местах и не сообщай незнакомцам домашний адрес.",
        reply_markup=open_app())

async def form(update,context):
    await update.message.reply_text("Открой свой профиль и заполни или обнови анкету.",reply_markup=open_app("Мой профиль"))

async def continue_warning(update,context):
    q=update.callback_query;await q.answer()
    await q.message.reply_text("Гуляй в людных местах и делись контактом только по взаимному согласию.",reply_markup=open_app())

def db_access():
    url=os.environ["SUPABASE_URL"].rstrip("/")+"/rest/v1/"
    key=os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_ANON_KEY"]
    return url,{"apikey":key,"Authorization":"Bearer "+key}

def filters_for(active=False,online=False):
    params={}
    if active or online:
        cutoff=datetime.now(timezone.utc)-timedelta(days=30)
        params["or"]=f"(created_at.gte.{cutoff.isoformat()},last_online_date.gte.{cutoff.date().isoformat()})"
    if online:
        params.update(status="eq.online",online_until=f"gt.{int(time.time()*1000)}")
    return params

async def profile_ids(active=False):
    """Explicit admin-selected audience; never include IDs that have been deleted."""
    url,headers=db_access();ids=[]
    async with httpx.AsyncClient(headers=headers,timeout=20) as client:
        for offset in range(0,100000,500):
            res=await client.get(url+"users",params={"select":"chat_id","order":"chat_id.asc","offset":offset,"limit":500,**filters_for(active)})
            res.raise_for_status();rows=res.json()
            ids.extend(str(row["chat_id"]) for row in rows)
            if len(rows)<500:break
    return list(dict.fromkeys(ids))

async def profile_stats():
    url,headers=db_access()
    async with httpx.AsyncClient(headers=headers,timeout=20) as client:
        async def count(active=False,online=False):
            res=await client.get(url+"users",params={"select":"chat_id","limit":1,**filters_for(active,online)},headers={"Prefer":"count=exact"})
            res.raise_for_status()
            return int(res.headers["Content-Range"].rsplit("/",1)[-1])
        total,active,online=await asyncio.gather(count(),count(True),count(True,True))
        historical=None
        try:
            res=await client.get(url+"gulyai_metrics",params={"select":"value","name":"eq.profiles_created_min","limit":1})
            res.raise_for_status();rows=res.json()
            if rows:historical=int(rows[0]["value"])
        except Exception:pass
        return historical,total,active,online

async def admin_panel(update,context):
    if not admin(update):return
    context.user_data.clear()
    await update.message.reply_text("⚙️ Админка Gulyai",reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Анкеты",callback_data="admin_count")],
        [InlineKeyboardButton("Рассылка всем",callback_data="admin_broadcast"),InlineKeyboardButton("Только действующим",callback_data="admin_broadcast_active")],
        [InlineKeyboardButton("Сообщение по ID",callback_data="admin_direct"),InlineKeyboardButton("⚠️ Жалобы",callback_data="admin_reports")]]))

async def admin_action(update,context):
    q=update.callback_query;await q.answer()
    if not admin(update):return
    if q.data=="admin_count":
        try:
            history,total,active,online=await profile_stats()
            hist=f"{history}+" if history is not None else "нет счётчика"
            await q.message.reply_text(f"📊 Gulyai\n\nСоздано анкет: {hist}\nВсего в базе: {total}\nДействующих: {active}\nСейчас онлайн: {online}")
        except Exception: await q.message.reply_text("Не удалось получить статистику.")
    elif q.data in ("admin_broadcast","admin_broadcast_active"):
        context.user_data.clear();context.user_data["mode"]="broadcast"
        active=q.data=="admin_broadcast_active"
        context.user_data["broadcast_active"]=active
        audience="действующим анкетам" if active else "всем существующим анкетам"
        await q.message.reply_text(f"Рассылка {audience}. Напиши текст. Перед отправкой покажу подтверждение.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Отмена",callback_data="cancel_broadcast")]]))
    elif q.data=="admin_reports":
        await pending_reports(q,context)
    elif q.data=="admin_direct":
        context.user_data.clear();context.user_data["mode"]="direct"
        await q.message.reply_text("Напиши ID::сообщение. Либо ответь на пересланное сообщение пользователя.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Отмена",callback_data="cancel_direct")]]))

async def send_direct(update,context,uid,text):
    try:
        await context.bot.send_message(chat_id=int(uid),text=text)
        await update.message.reply_text("✅ Личное сообщение отправлено.")
    except Exception:
        await update.message.reply_text("Не удалось отправить. Возможно, пользователь остановил бота.")

async def admin_text(update,context):
    if not admin(update):return
    msg=update.message;text=msg.text or ""
    replied=msg.reply_to_message
    if replied and replied.from_user and replied.from_user.id==context.bot.id:
        match=re.match(r"^Запрос Gulyai\nID: (\d+)\n",replied.text or "")
        if match:
            # Trust only our own bot message in the admin's private chat.
            await send_direct(update,context,match.group(1),text)
            return
    mode=context.user_data.get("mode")
    if mode=="direct":
        match=re.fullmatch(r"\s*(\d+)\s*::\s*(.+)",text,re.S)
        if not match:
            await msg.reply_text("Формат: ID::Текст")
            return
        context.user_data.clear()
        await send_direct(update,context,match.group(1),match.group(2))
    elif mode=="broadcast":
        if len(text)>3900:
            await msg.reply_text("Сократи текст рассылки.");return
        active=context.user_data.get("broadcast_active",False)
        context.user_data.clear();context.user_data["pending_broadcast"]=text;context.user_data["broadcast_active"]=active
        audience="действующим анкетам" if active else "всем существующим анкетам"
        await msg.reply_text(f"Подтверди рассылку {audience}:\n\n"+text,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Отправить",callback_data="confirm_broadcast"),InlineKeyboardButton("Отмена",callback_data="cancel_broadcast")]]))

async def confirm_admin(update,context):
    q=update.callback_query;await q.answer()
    if not admin(update):return
    if q.data!="confirm_broadcast":
        context.user_data.clear();await q.message.reply_text("Отменено.");return
    text=context.user_data.pop("pending_broadcast",None)
    active=context.user_data.pop("broadcast_active",False)
    if not text:
        await q.message.reply_text("Нет ожидающей рассылки.");return
    try: await q.edit_message_reply_markup(reply_markup=None)
    except Exception: pass
    try:
        ids=await profile_ids(active);sent=0
        for uid in ids:
            try:await context.bot.send_message(chat_id=int(uid),text=text);sent+=1
            except Exception:pass
            await asyncio.sleep(.05)
        await q.message.reply_text(f"✅ Доставлено: {sent} из {len(ids)}.")
    except Exception:await q.message.reply_text("Не удалось получить список пользователей.")

async def support(update,context):
    user=update.effective_user
    text=update.message.text or ""
    header=f"Запрос Gulyai\nID: {user.id}\nПользователь: {user.full_name.replace(chr(10),chr(32))}\n\n"
    try:
        await context.bot.send_message(chat_id=ADMIN_ID,text=header+text[:max(0,4000-len(header))])
        await update.message.reply_text("Сообщение передано администратору. Ответ придёт сюда. 💬")
    except Exception:await update.message.reply_text("Не удалось передать сообщение. Попробуй позже.")

def contact_button(user):
    if user.username:
        return InlineKeyboardMarkup([[InlineKeyboardButton("Открыть чат",url=f"https://t.me/{user.username}")]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("Открыть профиль",url=f"tg://user?id={user.id}")]])

async def can_exchange(sender,recipient):
    """Re-check privacy/moderation at acceptance (including already-issued invitations)."""
    url,headers=db_access()
    ids=f"({int(sender)},{int(recipient)})"
    async with httpx.AsyncClient(headers=headers,timeout=12) as client:
        res=await client.get(url+"users",params={"select":"chat_id","chat_id":"in."+ids})
        res.raise_for_status()
        if len({str(row["chat_id"]) for row in res.json()})!=2:return False
        for table,params in (
            ("gulyai_moderation",{"select":"chat_id,permanent,blocked_until","chat_id":"in."+ids}),
            ("gulyai_blocks",{"select":"owner,target","owner":"in."+ids,"target":"in."+ids})
        ):
            res=await client.get(url+table,params=params)
            if res.status_code==404 and res.json().get("code") in ("PGRST205","42P01"):continue
            res.raise_for_status()
            if table=="gulyai_blocks" and res.json():return False
            if table=="gulyai_moderation":
                for row in res.json():
                    if row.get("permanent"):return False
                    until=row.get("blocked_until")
                    if until and datetime.fromisoformat(until.replace("Z","+00:00"))>datetime.now(timezone.utc):return False
    return True

# ponytail: dedup in memory and remove buttons; durable invitation records require separate DB migration.
processed={}
async def meet_response(update,context):
    q=update.callback_query
    try:
        action,packet=q.data.split(":",1)
        sender=verify_invite(packet,q.from_user.id,TOKEN)
    except (ValueError,TypeError):
        await q.answer("Приглашение истекло или недействительно.",show_alert=True);return
    if action not in ("a","d") or not q.message or q.message.chat.type!="private":
        await q.answer("Недействительное приглашение.",show_alert=True);return
    now=time.monotonic()
    for k,v in list(processed.items()):
        if now-v>3700:processed.pop(k,None)
    if packet in processed:
        await q.answer("Ты уже ответил(-а).");return
    processed[packet]=now
    await q.answer()
    try:
        if action=="a":
            if not await can_exchange(sender,q.from_user.id):
                await q.message.reply_text("Приглашение больше недоступно.");return
            initiator=await context.bot.get_chat(sender)
            responder=q.from_user
            if not initiator.username or not responder.username:
                await q.message.reply_text("Для обмена контактами обоим нужно указать имя пользователя в Telegram.")
                processed.pop(packet,None);return
            await context.bot.send_message(chat_id=sender,text=f"✅ Твоё приглашение принято! Договорись о встрече: https://t.me/{responder.username}",reply_markup=contact_button(responder))
            await q.message.reply_text(f"✅ Ты согласился(-ась)! Напиши человеку: https://t.me/{initiator.username}",reply_markup=contact_button(initiator))
            event("invitation_accepted",sender)
            try:await context.bot.send_message(chat_id=ADMIN_ID,text=f"🤝 @{initiator.username} и @{responder.username} согласились встретиться!")
            except Exception:pass
        else:
            await context.bot.send_message(chat_id=sender,text="Человек сейчас не может встретиться. Найди другую компанию в Gulyai.")
            await q.message.reply_text("Ты отклонил(-а) приглашение. Твой статус прогулки не изменился.")
            event("invitation_declined",sender)
        try:await q.edit_message_reply_markup(reply_markup=None)
        except Exception:pass
    except Exception:
        # Avoid claiming success if Telegram rejected a delivery.
        log.warning("Ошибка обработки приглашения")
        await q.message.reply_text("Не удалось завершить действие. Обратись в поддержку.")

def report_buttons(rid):
    return InlineKeyboardMarkup([[InlineKeyboardButton("Предупредить",callback_data="rep:warned:"+rid),InlineKeyboardButton("Отклонить",callback_data="rep:dismissed:"+rid)],[InlineKeyboardButton("Блок на 7 дней",callback_data="rep:banned_7d:"+rid),InlineKeyboardButton("Навсегда",callback_data="rep:banned_permanent:"+rid)]])

async def pending_reports(q,context):
    url,headers=db_access()
    try:
        async with httpx.AsyncClient(headers=headers,timeout=15) as client:
            result=await client.get(url+"gulyai_reports",params={"status":"eq.pending","select":"id,reporter,target,reason,detail","order":"created_at.asc","limit":10})
            result.raise_for_status();rows=result.json()
        if not rows:await q.message.reply_text("Нет новых жалоб.");return
        for row in rows:
            await q.message.reply_text(f"⚠️ Жалоба\nID: {row['id']}\nОт: {row['reporter']}\nНа: {row['target']}\nПричина: {row['reason']}\n{row.get('detail') or 'Без комментария'}",reply_markup=report_buttons(str(row["id"])))
        if len(rows)==10:await q.message.reply_text("Показаны первые 10. После рассмотрения открой список снова.")
    except Exception:await q.message.reply_text("Не удалось загрузить жалобы. Проверь настройки Supabase.")

async def moderate_report(update,context):
    q=update.callback_query
    if not admin(update):await q.answer("Нет доступа",show_alert=True);return
    parts=q.data.split(":",2)
    if len(parts)!=3:return
    prefix,decision,rid=parts
    if decision not in ("dismissed","warned","banned_7d","banned_permanent") or not re.fullmatch(r"[0-9a-fA-F-]{36}",rid):
        await q.answer("Некорректное решение",show_alert=True);return
    # Administrator explicitly chooses sanctions; permanent requires an extra confirmation.
    if decision=="banned_permanent" and prefix=="rep":
        await q.answer();await q.message.reply_text("Подтвердить постоянную блокировку?",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Подтвердить",callback_data="conf:"+decision+":"+rid),InlineKeyboardButton("Отмена",callback_data="rep_cancel")]]));return
    await q.answer()
    url,headers=db_access()
    try:
        async with httpx.AsyncClient(headers=headers,timeout=15) as client:
            res=await client.post(url+"rpc/gulyai_decide_report",json={"p_id":rid,"p_decision":decision,"p_admin":str(ADMIN_ID)})
            res.raise_for_status();result=res.json()
        if not result.get("ok"):await q.message.reply_text("Жалоба уже рассмотрена.");return
        labels={"dismissed":"Отклонена","warned":"Предупреждение","banned_7d":"Блокировка на 7 дней","banned_permanent":"Блокировка без срока"}
        await q.message.reply_text("Решение сохранено: "+labels[decision])
        try:await q.edit_message_reply_markup(reply_markup=None)
        except Exception:pass
        if decision!="dismissed":
            try:await context.bot.send_message(chat_id=int(result["target"]),text="Администратор рассмотрел жалобу на твоё поведение. Решение: "+labels[decision]+". Если не согласен(-на), напиши в поддержку.")
            except Exception:pass
        try:await context.bot.send_message(chat_id=int(result["reporter"]),text="Твоя жалоба рассмотрена администратором. Спасибо за обратную связь.")
        except Exception:pass
    except Exception:await q.message.reply_text("Решение не подтверждено. Проверь список жалоб перед повтором.")

async def unban(update,context):
    if not admin(update):return
    if len(context.args)!=1 or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /unban ID_пользователя");return
    uid=context.args[0]
    await update.message.reply_text(f"Снять блокировку с ID {uid}?",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Подтвердить",callback_data="unban:"+uid),InlineKeyboardButton("Отмена",callback_data="unban:cancel")]]))

async def confirm_unban(update,context):
    q=update.callback_query
    if not admin(update):await q.answer("Нет доступа",show_alert=True);return
    await q.answer()
    uid=q.data.split(":",1)[1]
    if uid=="cancel":await q.message.reply_text("Отменено.");return
    if not uid.isdigit():return
    url,headers=db_access()
    try:
        async with httpx.AsyncClient(headers=headers,timeout=15) as client:
            res=await client.patch(url+"gulyai_moderation",params={"chat_id":"eq."+uid},json={"permanent":False,"blocked_until":None},headers={"Prefer":"return=representation"})
            res.raise_for_status()
        if not res.json():await q.message.reply_text("Блокировка не найдена.");return
        await q.message.reply_text("Блокировка снята. История жалоб сохранена.")
        try:await q.edit_message_reply_markup(reply_markup=None)
        except Exception:pass
    except Exception:await q.message.reply_text("Не удалось снять блокировку.")

async def old_invite(update,context):
    await update.callback_query.answer("Это старое приглашение. Создай новое в Gulyai.",show_alert=True)

def create_bot():
    app=ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("form",form))
    app.add_handler(CommandHandler("admin",admin_panel))
    app.add_handler(CommandHandler("unban",unban))
    app.add_handler(CallbackQueryHandler(continue_warning,pattern="^continue_warning$"))
    app.add_handler(CallbackQueryHandler(admin_action,pattern="^admin_"))
    app.add_handler(CallbackQueryHandler(confirm_admin,pattern="^(confirm_broadcast|cancel_broadcast|cancel_direct)$"))
    app.add_handler(CallbackQueryHandler(meet_response,pattern="^[ad]:"))
    app.add_handler(CallbackQueryHandler(old_invite,pattern="^(agree_|decline_)"))
    app.add_handler(CallbackQueryHandler(moderate_report,pattern="^(rep|conf):"))
    app.add_handler(CallbackQueryHandler(confirm_unban,pattern="^unban:"))
    app.add_handler(CallbackQueryHandler(lambda update,context: update.callback_query.answer("Отменено"),pattern="^rep_cancel$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.User(ADMIN_ID),admin_text))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.User(ADMIN_ID) & filters.ChatType.PRIVATE,support))
    return app

@asynccontextmanager
async def lifespan(app):
    global bot_app
    if TOKEN and os.getenv("RUN_ENV","production")=="production":
        bot_app=create_bot()
        await bot_app.initialize()
    try:yield
    finally:
        if bot_app:await bot_app.shutdown()

app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
fastapi_app=app
@app.get("/")
@app.get("/health")
def health():return {"ok":True,"service":"gulyai-bot","initialized":bot_app is not None}

@app.post("/webhook/{webhook_token}")
async def webhook(webhook_token:str,request:Request,tasks:BackgroundTasks):
    if not TOKEN or not hmac.compare_digest(webhook_token,TOKEN):raise HTTPException(404,"Not found")
    secret=os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if secret and not hmac.compare_digest(secret,request.headers.get("X-Telegram-Bot-Api-Secret-Token","")):raise HTTPException(403,"Forbidden")
    if not bot_app:raise HTTPException(503,"Bot unavailable")
    data=await request.json()
    update=Update.de_json(data,bot_app.bot)
    tasks.add_task(bot_app.process_update,update)
    return {"ok":True}
