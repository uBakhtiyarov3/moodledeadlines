import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandStart, Filter
from aiogram.types import BufferedInputFile, CallbackQuery, ReactionTypeEmoji, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject, WebAppInfo
from sqlalchemy import delete, select

from app.bot import rich
from app.bot.keyboards import admin_kb, lang_kb, main_kb, open_app_kb
from app.config import get_settings
from app.db import Session
from app.i18n import LEGACY_BUTTONS, T, humanize_left, t
from app.models import AgentButton, ChatMessage, Deadline, GradeSeen, User
from app.moodle.ical import IcalUrlError
from app.services import agent, ai, coursenames, files, linking, support, tts, users
from app.services import settings as rt

router = Router()
# The bot only talks in private chats (it may be added to groups for broadcasts later)
router.message.filter(F.chat.type == "private")
EXPORT_RE = re.compile(r"(?:https?|webcal)://\S*calendar/export_execute\.php\S*", re.I)


class UserMiddleware(BaseMiddleware):
    """Registers the user, enforces bans and maintenance mode, injects `user`."""

    async def __call__(self, handler, event: TelegramObject, data: dict):
        tg = data.get("event_from_user")
        if tg is None:
            return await handler(event, data)
        user, created = await users.upsert(tg.id, tg.first_name, tg.username, tg.language_code, tg.last_name)
        data["user"], data["created"] = user, created
        async def notify(key: str):
            if isinstance(event, Message):
                await say(event, t(key, user.lang))
            elif isinstance(event, CallbackQuery):
                await event.answer(t(key, user.lang), show_alert=True)

        if user.is_banned:
            await notify("banned")
            return None
        if rt.get("maintenance") and not users.is_admin(user):
            await notify("maintenance")
            return None
        return await handler(event, data)


async def say(msg: Message, text: str, kb=None) -> None:
    """Every bot reply goes out as a Telegram rich message (classic HTML fallback)."""
    await rich.send(msg.bot, msg.chat.id, rich.from_html(text), kb)


def _texts(key: str) -> set[str]:
    return set(T[key].values()) | LEGACY_BUTTONS.get(key, set())


@router.message(CommandStart())
async def start(message: Message, user: User, created: bool):
    if created:
        await say(message, t("choose_lang", user.lang), lang_kb())
        return
    await send_welcome(message, user)


async def send_welcome(message: Message, user: User):
    name = rich.esc(user.first_name or "talaba")
    await rich.send(message.bot, message.chat.id, t("welcome_md", user.lang, name=name), main_kb(user.lang))
    kb = open_app_kb(user.lang, "" if user.ical_url_enc else "connect")
    if kb:
        await say(message, t("open_app_hint", user.lang), kb)


@router.callback_query(F.data.startswith("lang:"))
async def set_lang(cb: CallbackQuery, user: User):
    lang = cb.data.split(":", 1)[1]
    async with Session() as s:
        u = await s.get(User, user.id)
        u.lang = lang
        await s.commit()
    user.lang = lang
    await cb.answer(t("lang_set", lang))
    await cb.message.delete()
    await send_welcome(cb.message, user)


@router.message(Command("lang"))
@router.message(F.text.in_(_texts("btn_lang")))
async def ask_lang(message: Message, user: User):
    await say(message, t("choose_lang", user.lang), lang_kb())


@router.message(Command("admin"))
async def admin(message: Message, user: User):
    if users.is_admin(user):
        kb = admin_kb(user.lang)
        await say(message, t("admin_hint" if kb else "app_unavailable", user.lang), kb)


@router.message(F.text.in_(_texts("btn_settings")))
@router.message(Command("settings"))
async def open_settings(message: Message, user: User):
    kb = open_app_kb(user.lang, "settings", "open_settings")
    await say(message, t("settings_hint" if kb else "app_unavailable", user.lang), kb)


@router.message(Command("deadlines"))
@router.message(F.text.in_(_texts("btn_deadlines")))
async def list_deadlines(message: Message, user: User):
    if not user.ical_url_enc:
        await say(message, t("connect_hint", user.lang), open_app_kb(user.lang, "connect"))
        return
    now = datetime.now(timezone.utc)
    async with Session() as s:
        rows = (
            await s.execute(
                select(Deadline)
                .where(
                    Deadline.user_id == user.id,
                    Deadline.due_at > now,
                    Deadline.completed.is_(False),
                    Deadline.hidden.is_(False),
                    Deadline.gone.is_(False),
                )
                .order_by(Deadline.due_at)
                .limit(10)
            )
        ).scalars().all()
    if not rows:
        await say(message, t("no_deadlines", user.lang), open_app_kb(user.lang))
        return
    await rich.send(message.bot, message.chat.id, deadlines_markdown(rows, user.lang, now),
                    open_app_kb(user.lang, "deadlines"))


def deadlines_markdown(rows: list[Deadline], lang: str, now: datetime) -> str:
    """Rich table; dates render in each student's own language and timezone."""
    tz = ZoneInfo(get_settings().timezone)
    lines = [t("dl_title", lang), "", t("dl_cols", lang), "|:-:|:--|:--|:--|"]
    for d in rows:
        left = int((d.due_at - now).total_seconds() // 60)
        dot = "🔴" if left < 360 else "🟠" if left < 1440 else "🟢"
        local = d.due_at.astimezone(tz)
        task = f"**{rich.esc(d.title)}**" + (f"<br>*{rich.esc(coursenames.full(d.course))}*" if d.course else "")
        due = rich.tg_time(d.due_at, "wDT", f"{local:%d.%m %H:%M}")
        rel = rich.tg_time(d.due_at, "r", humanize_left(left, lang))
        lines.append(f"| {dot} | {task} | {due} | {rel} |")
    lines += ["", f"<sub>{t('dl_legend', lang)}</sub>"]
    return "\n".join(lines)


@router.callback_query(F.data.startswith("done:"))
async def mark_done(cb: CallbackQuery, user: User):
    did = int(cb.data.split(":", 1)[1])
    async with Session() as s:
        d = await s.get(Deadline, did)
        if d and d.user_id == user.id:
            d.completed = True
            await s.commit()
    await cb.answer(t("marked_done", user.lang), show_alert=False)
    await cb.message.edit_reply_markup(reply_markup=None)
    await say(cb.message, t("marked_done", user.lang))


# ================================================================ admin chat (support)

def _support_kb(lang: str):
    from app.bot.keyboards import app_enabled, app_url

    row = [InlineKeyboardButton(text=t("support_btn_close", lang), callback_data="sup:close", style="danger")]
    if app_enabled():
        from aiogram.types import WebAppInfo

        row.insert(0, InlineKeyboardButton(text=t("support_btn_app", lang), web_app=WebAppInfo(url=app_url() + "?p=support")))
    return InlineKeyboardMarkup(inline_keyboard=[row])


async def _open_support(message: Message, user: User):
    await support.set_state(user.id, "chat")
    await rich.send(message.bot, message.chat.id, t("support_intro", user.lang), _support_kb(user.lang))


@router.message(F.text.in_(_texts("btn_support")))
@router.message(Command("support"))
async def support_open(message: Message, user: User):
    await _open_support(message, user)


@router.callback_query(F.data == "sup:open")
async def support_open_cb(cb: CallbackQuery, user: User):
    await cb.answer()
    await _open_support(cb.message, user)


@router.callback_query(F.data == "sup:close")
async def support_close_cb(cb: CallbackQuery, user: User):
    await support.set_state(user.id, None)
    await cb.answer()
    await cb.message.edit_reply_markup(reply_markup=None)
    await say(cb.message, t("support_closed", user.lang))


@router.message(Command("cancel"))
async def support_cancel(message: Message, user: User):
    state = await support.get_state(user.id)
    await support.set_state(user.id, None)
    key = "support_closed" if state and state.mode == "chat" else "sup_cancelled"
    await say(message, t(key, user.lang))


@router.callback_query(F.data.startswith("sup:reply:"))
async def support_reply_cb(cb: CallbackQuery, user: User):
    if not users.is_admin(user):
        await cb.answer()
        return
    student_id = int(cb.data.rsplit(":", 1)[1])
    student = await users.get(student_id)
    await support.set_state(user.id, "reply", student_id)
    await cb.answer()
    name = rich.esc(student.first_name if student else str(student_id))
    await rich.send(cb.message.bot, cb.message.chat.id, t("sup_reply_prompt", user.lang, name=name))


class AdminReplying(Filter):
    """An admin answering a student: native reply to a relayed card, or after "↩️ Javob beriş"."""

    async def __call__(self, message: Message, user: User) -> bool | dict:
        if not users.is_admin(user) or (message.text or "").startswith("/"):
            return False
        if message.reply_to_message:
            target = await support.relay_target(user.id, message.reply_to_message.message_id)
            if target:
                return {"student_id": target}
        state = await support.get_state(user.id)
        if state and state.mode == "reply" and state.target_user_id:
            return {"student_id": state.target_user_id}
        return False


class InSupportChat(Filter):
    async def __call__(self, message: Message, user: User) -> bool:
        if (message.text or "").startswith("/"):
            return False
        state = await support.get_state(user.id)
        return bool(state and state.mode == "chat")


@router.message(AdminReplying())
async def support_admin_answer(message: Message, user: User, student_id: int):
    text = message.text or message.caption or ""
    if not text.strip():
        await say(message, t("support_text_only", user.lang))
        return
    await support.from_admin(message.bot, user, student_id, text)
    await support.set_state(user.id, None)  # one reply per tap; native replies need no state
    student = await users.get(student_id)
    await say(message, t("sup_delivered", user.lang, name=student.first_name if student else student_id))


@router.message(InSupportChat())
async def support_student_message(message: Message, user: User):
    text = message.text or message.caption or ""
    if message.photo:
        text = ("🖼 " + text).strip()
    elif not text.strip():
        await say(message, t("support_text_only", user.lang))
        return
    await support.from_student(message.bot, user, text)
    if message.photo:  # the picture itself goes to admins too
        for admin_id in await users.admin_ids():
            if admin_id != user.id:
                try:
                    await message.copy_to(admin_id)
                except Exception:  # noqa: BLE001
                    pass
    try:
        await message.react([ReactionTypeEmoji(emoji="👌")])
    except Exception:  # noqa: BLE001  (reactions may be unavailable → say it in words)
        await say(message, t("support_sent", user.lang))


@router.message(F.text.func(lambda s: bool(EXPORT_RE.search(s))))
async def link_from_chat(message: Message, user: User):
    url = EXPORT_RE.search(message.text).group(0)
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
    try:
        n = await linking.link_ical(user.id, url)
    except IcalUrlError as e:
        await say(message, t(f"err_{e.args[0]}", user.lang))
        return
    except httpx.HTTPError:
        await say(message, t("err_network", user.lang))
        return
    try:
        await message.delete()  # the link contains a private token
    except Exception:  # noqa: BLE001
        pass
    await say(message, t("linked_ok", user.lang, n=n), open_app_kb(user.lang, "deadlines"))


@router.message(F.text.in_(_texts("btn_ai")))
@router.message(Command("ai"))
async def ai_intro(message: Message, user: User):
    await support.set_state(user.id, None)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("btn_new_chat", user.lang), callback_data="ai:new")]]
    )
    await say(message, t("ai_intro", user.lang), kb)


async def _clear_chat(user_id: int) -> None:
    async with Session() as s:
        await s.execute(delete(ChatMessage).where(ChatMessage.user_id == user_id))
        await s.commit()


@router.message(Command("new"))
async def ai_new(message: Message, user: User):
    await support.set_state(user.id, None)
    await _clear_chat(user.id)
    await say(message, t("ai_new", user.lang))


@router.callback_query(F.data == "ai:new")
async def ai_new_cb(cb: CallbackQuery, user: User):
    await _clear_chat(user.id)
    await cb.answer()
    await say(cb.message, t("ai_new", user.lang))


AI_ERRORS = {"disabled": "ai_disabled", "limit": "ai_limit", "busy": "ai_busy", "unsupported": "unsupported_file"}
MAX_FILE = 20 * 1024 * 1024  # Telegram's limit for bot downloads
MAX_INLINE = 14 * 1024 * 1024  # media sent to the AI as is (base64 must fit Gemini's 20 MB request)


async def _answer_ai(message: Message, user: User, text: str, media: list | None = None, voice: bool = False):
    """Stream the answer live as a rich draft, then send it as a rich message."""
    ctx = agent.Ctx(user=user, bot=message.bot)
    if message.from_user and message.from_user.id == user.id:  # the person's own message: it can get a reaction
        ctx.chat_id, ctx.message_id = message.chat.id, message.message_id
    try:
        answer = await rich.stream(
            message.bot, message.chat.id, ai.ask_stream(user, text, media, ctx=ctx), thinking=t("thinking", user.lang)
        )
    except ai.AIUnavailable as e:
        key = AI_ERRORS.get(e.code, "ai_error")
        if e.code in ("credits", "quota"):  # students just see "busy"; admins see what to fix
            key = f"ai_{e.code}_admin" if users.is_admin(user) else "ai_busy"
        await say(message, t(key, user.lang))
        return
    await rich.send(message.bot, message.chat.id, answer.strip() or "…", await buttons_kb(user, ctx.buttons))
    for action in ctx.pending:  # high-impact actions wait for a ✅
        await rich.send(message.bot, message.chat.id,
                        f"### ⚠️ {t('act_confirm_title', user.lang)}\n\n{action['summary']}", confirm_kb(action["id"], user.lang))
    # Asked by voice → also answer by voice (text first, so nobody waits for the audio)
    if voice and tts.enabled():
        await message.bot.send_chat_action(message.chat.id, ChatAction.RECORD_VOICE)
        ogg = await tts.synthesize(answer)
        if ogg:
            await message.answer_voice(BufferedInputFile(ogg, "pulse.ogg"))


async def buttons_kb(user: User, buttons: list[dict]) -> InlineKeyboardMarkup | None:
    """The inline keyboard the assistant asked for (reply_buttons)."""
    from app.bot.keyboards import app_enabled, app_url

    rows: dict[int, list] = {}
    async with Session() as s:
        for b in buttons:
            extra = {"style": b["style"]} if b.get("style") else {}
            if b["action"] == "url":
                btn = InlineKeyboardButton(text=b["text"], url=b["value"], **extra)
            elif b["action"] == "app":
                if not app_enabled():
                    continue
                btn = InlineKeyboardButton(text=b["text"], web_app=WebAppInfo(url=app_url() + f"?p={b['value']}"), **extra)
            else:
                row = AgentButton(user_id=user.id, text=b["value"][:2000])
                s.add(row)
                await s.flush()
                btn = InlineKeyboardButton(text=b["text"], callback_data=f"say:{row.id}", **extra)
            rows.setdefault(b.get("row", 0), []).append(btn)
        await s.commit()
    return InlineKeyboardMarkup(inline_keyboard=[rows[k] for k in sorted(rows)]) if rows else None


@router.callback_query(F.data.startswith("grade:"))
async def grade_button(cb: CallbackQuery, user: User):
    """'Analyse' under a new-grade notification: the assistant explains the grade and feedback."""
    key = cb.data.split(":", 1)[1]
    async with Session() as s:
        row = (await s.execute(select(GradeSeen).where(GradeSeen.user_id == user.id, GradeSeen.item_key == key))).scalar_one_or_none()
    await cb.answer()
    if not row or not cb.message or cb.message.chat.type != "private":
        return
    await _answer_ai(cb.message, user, t("grade_analyse_q", user.lang, name=row.name))


@router.callback_query(F.data.startswith("say:"))
async def say_button(cb: CallbackQuery, user: User):
    """A quick-reply button from the assistant: tapping it is the person's next message."""
    async with Session() as s:
        row = await s.get(AgentButton, int(cb.data.split(":")[1]))
    await cb.answer()
    if not row or not cb.message or cb.message.chat.type != "private":
        return
    await rich.send(cb.bot, cb.message.chat.id, f"› {rich.esc(row.text[:300])}")
    await _answer_ai(cb.message, user, row.text)


def confirm_kb(action_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t("act_yes", lang), callback_data=f"act:ok:{action_id}", style="success"),
        InlineKeyboardButton(text=t("act_no", lang), callback_data=f"act:no:{action_id}", style="danger"),
    ]])


@router.callback_query(F.data.startswith("act:"))
async def resolve_action(cb: CallbackQuery, user: User):
    _, verdict, action_id = cb.data.split(":")
    await cb.answer()
    status, result = await agent.resolve(user, int(action_id), verdict == "ok", cb.bot)
    key = {"done": "act_done", "cancelled": "act_cancelled", "expired": "act_expired"}.get(status, "act_failed")
    note = t(key, user.lang)
    if status == "failed" and result.get("error"):
        note += f" — {rich.esc(str(result['error'])[:300])}"
    if cb.message:
        await cb.message.edit_reply_markup(reply_markup=None)
        await rich.send(cb.bot, cb.message.chat.id, note)


@router.message(F.text & ~F.text.startswith("/"))
async def ai_chat(message: Message, user: User):
    await _answer_ai(message, user, message.text)


async def download(bot, file_id: str) -> bytes:
    buf = await bot.download(file_id)
    return buf.read()


def media_spec(message: Message) -> tuple[str, str, str, int, int, str] | None:
    """(kind, mime, file_id, size, duration, file name); documents are typed later by files.prepare."""
    if message.voice:
        v = message.voice
        return "audio", v.mime_type or "audio/ogg", v.file_id, v.file_size or 0, v.duration, ""
    if message.audio:
        a = message.audio
        return "audio", a.mime_type or "audio/mpeg", a.file_id, a.file_size or 0, a.duration, a.file_name or ""
    if message.photo:
        p = message.photo[-1]
        return "image", "image/jpeg", p.file_id, p.file_size or 0, 0, ""
    if message.video or message.video_note:
        v = message.video or message.video_note
        return "video", getattr(v, "mime_type", None) or "video/mp4", v.file_id, v.file_size or 0, v.duration, ""
    if message.document:
        d = message.document
        return "file", d.mime_type or "", d.file_id, d.file_size or 0, 0, d.file_name or "file"
    return None


@router.message(F.voice | F.audio | F.photo | F.document | F.video | F.video_note)
async def ai_media(message: Message, user: User):
    spec = media_spec(message)
    if spec is None:
        await say(message, t("unsupported_file", user.lang))
        return
    kind, mime, file_id, size, duration, name = spec
    limit = get_settings().ai_max_voice_sec
    if kind in ("audio", "video") and duration > limit:
        await say(message, t("voice_too_long", user.lang, n=limit // 60))
        return
    if size > MAX_FILE:
        await say(message, t("file_too_big", user.lang))
        return
    await message.bot.send_chat_action(
        message.chat.id, ChatAction.RECORD_VOICE if kind == "audio" else ChatAction.TYPING
    )
    data = await download(message.bot, file_id)
    if kind == "file":  # Word, Excel, PowerPoint, PDF, text, code… → what the AI can read
        try:
            kind, mime, data = files.prepare(name, mime, data)
        except files.UnsupportedFile as e:
            await say(message, t("old_format" if e.args[0] == "old_format" else "unsupported_file", user.lang))
            return
    if mime != "text/plain" and len(data) > MAX_INLINE:
        await say(message, t("file_too_big", user.lang))
        return
    await _answer_ai(
        message, user, message.caption or "", [ai.Media(kind, mime, data, name)], voice=bool(message.voice)
    )


@router.message()
async def non_text(message: Message, user: User):
    await say(message, t("unsupported_file", user.lang))


def split_message(text: str, limit: int = 3500) -> list[str]:
    """Split on paragraph/line boundaries so Markdown markers aren't cut in half."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts or [text]


@router.callback_query()
async def other_button(cb: CallbackQuery, user: User):
    """Any other button (e.g. one the admin agent put on a message it sent): let the assistant handle it."""
    await cb.answer()
    if cb.message and cb.data and cb.message.chat.type == "private":  # never answer into groups/channels
        await _answer_ai(cb.message, user, f"[The person pressed an inline button with callback_data: {cb.data[:64]}]")
