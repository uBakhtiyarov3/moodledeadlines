import base64
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app.api.deps import bot, current_user
from app.db import Session
from app.i18n import LANGS
from app.models import ChatMessage, Deadline, User
from app.moodle import ws
from app.moodle.ical import IcalUrlError
from app.services import agent, ai, coursenames, coursework, files, linking, profile, support, users
from app.services import settings as rt
from app.services.sync import sync_user
from app.services.tg_html import markdown_to_tg
from app.version import RELEASED, VERSION, changes

router = APIRouter(prefix="/api")


def user_out(u: User) -> dict:
    return {
        "id": u.id,
        "first_name": u.first_name,
        "lang": u.lang,
        "is_admin": users.is_admin(u),
        "linked": bool(u.ical_url_enc),
        "account_linked": bool(u.ws_token_enc),
        "last_sync_at": u.last_sync_at.isoformat() if u.last_sync_at else None,
        "last_sync_error": u.last_sync_error,
        "offsets": u.offsets,
        "paused": u.paused,
        "muted_courses": u.muted_courses or [],
        "allowed_offsets": rt.get("allowed_offsets"),
        "ai_enabled": bool(rt.get("ai_enabled")),
        "ai_left": max(0, int(rt.get("ai_daily_limit")) - (u.ai_used_today if u.ai_day == ai.today() else 0)),
    }


def deadline_out(d: Deadline) -> dict:
    return {
        "id": d.id,
        "title": d.title,
        "course": coursenames.full(d.course),
        "course_code": d.course,
        "description": d.description[:600],
        "url": d.url,
        "due_at": d.due_at.isoformat(),
        "completed": d.completed,
        "completed_auto": d.completed_auto,
        "hidden": d.hidden,
    }


@router.get("/me")
async def me(user: User = Depends(current_user)):
    return {**user_out(user), "support_unread": await support.unread_for_student(user.id),
            "version": VERSION, "released": RELEASED, "changes": changes(user.lang)}


class Prefs(BaseModel):
    lang: str | None = None
    offsets: list[int] | None = None
    paused: bool | None = None
    muted_courses: list[str] | None = None


@router.patch("/me")
async def update_me(p: Prefs, user: User = Depends(current_user)):
    async with Session() as s:
        u = await s.get(User, user.id)
        if p.lang in LANGS:
            u.lang = p.lang
        if p.offsets is not None:
            allowed = set(rt.get("allowed_offsets"))
            u.offsets = sorted({o for o in p.offsets if o in allowed}, reverse=True)
        if p.paused is not None:
            u.paused = p.paused
        if p.muted_courses is not None:
            u.muted_courses = [c[:255] for c in p.muted_courses][:100]
        await s.commit()
        return user_out(u)


@router.get("/deadlines")
async def deadlines(scope: str = "upcoming", user: User = Depends(current_user)):
    now = datetime.now(timezone.utc)
    q = select(Deadline).where(Deadline.user_id == user.id, Deadline.gone.is_(False))
    if scope == "upcoming":
        q = q.where(Deadline.due_at > now, Deadline.completed.is_(False), Deadline.hidden.is_(False)).order_by(Deadline.due_at)
    elif scope == "done":
        q = q.where(Deadline.completed.is_(True), Deadline.due_at > now - timedelta(days=30)).order_by(Deadline.due_at.desc())
    else:  # past
        q = q.where(Deadline.due_at <= now, Deadline.due_at > now - timedelta(days=30)).order_by(Deadline.due_at.desc())
    hidden = await coursework.hidden_names(user.id)
    async with Session() as s:
        rows = (await s.execute(q.limit(100))).scalars().all()
        courses = sorted(
            {c for c in (await s.execute(select(Deadline.course).where(Deadline.user_id == user.id))).scalars() if c}
        )
    shown = [c for c in courses if c not in hidden and coursenames.full(c) not in hidden]
    return {"items": [deadline_out(d) for d in rows if d.course not in hidden and coursenames.full(d.course) not in hidden],
            "courses": shown, "course_names": {c: coursenames.full(c) for c in shown}}


class DoneIn(BaseModel):
    done: bool = True


@router.post("/deadlines/{did}/done")
async def set_done(did: int, body: DoneIn, user: User = Depends(current_user)):
    async with Session() as s:
        d = await s.get(Deadline, did)
        if not d or d.user_id != user.id:
            raise HTTPException(404)
        d.completed, d.completed_auto = body.done, False
        await s.commit()
        return deadline_out(d)


class IcalIn(BaseModel):
    url: str = Field(max_length=1000)


@router.post("/moodle/ical")
async def link_ical(body: IcalIn, user: User = Depends(current_user)):
    try:
        n = await linking.link_ical(user.id, body.url)
    except IcalUrlError as e:
        raise HTTPException(400, e.args[0]) from e
    except httpx.HTTPError as e:
        raise HTTPException(502, "network") from e
    return {"count": n, "user": user_out(await users.get(user.id))}


class AccountIn(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)


@router.post("/moodle/account")
async def link_account(body: AccountIn, user: User = Depends(current_user)):
    try:
        await linking.link_account(user.id, body.username.strip(), body.password)
    except ws.MoodleAuthError as e:
        raise HTTPException(400, e.code) from e
    except httpx.HTTPError as e:
        raise HTTPException(502, "network") from e
    return {"user": user_out(await users.get(user.id))}


@router.delete("/moodle")
async def unlink(account_only: bool = False, user: User = Depends(current_user)):
    await linking.unlink(user.id, keep_ical=account_only)
    return {"user": user_out(await users.get(user.id))}


@router.post("/moodle/sync")
async def sync_now(user: User = Depends(current_user)):
    try:
        n = await sync_user(user.id)
    except IcalUrlError as e:
        raise HTTPException(400, e.args[0]) from e
    except httpx.HTTPError as e:
        raise HTTPException(502, "network") from e
    return {"count": n, "user": user_out(await users.get(user.id))}


class AskIn(BaseModel):
    message: str = Field(default="", max_length=4000)
    file_b64: str | None = Field(default=None, max_length=14_000_000)  # ~10 MB
    file_mime: str | None = None
    file_name: str | None = Field(default=None, max_length=255)


@router.post("/ai")
async def ask(body: AskIn, user: User = Depends(current_user), b=Depends(bot)):
    media = []
    if body.file_b64:
        try:
            raw = base64.b64decode(body.file_b64, validate=True)
        except ValueError as e:
            raise HTTPException(400, "bad_file") from e
        name = body.file_name or "file"
        try:
            kind, mime, data = files.prepare(name, body.file_mime or "", raw)
        except files.UnsupportedFile as e:
            raise HTTPException(400, "old_format" if e.args[0] == "old_format" else "unsupported") from e
        media.append(ai.Media(kind, mime, data, name))
    if not body.message.strip() and not media:
        raise HTTPException(400, "empty")
    ctx = agent.Ctx(user=user, bot=b)
    try:
        answer = await ai.ask(user, body.message, media, ctx=ctx)
    except ai.AIUnavailable as e:
        code = e.code if users.is_admin(user) or e.code not in ("credits", "quota") else "busy"
        raise HTTPException(429 if code in ("limit", "busy", "quota", "credits") else 503, code) from e
    actions = [{"id": a["id"], "html": markdown_to_tg(a["summary"])} for a in ctx.pending]
    return {"answer": answer, "html": markdown_to_tg(answer), "actions": actions, "buttons": ctx.buttons}


class ActionIn(BaseModel):
    approve: bool


@router.post("/ai/actions/{action_id}")
async def resolve_action(action_id: int, body: ActionIn, user: User = Depends(current_user), b=Depends(bot)):
    """✅ / ✖️ on an action the assistant prepared (broadcast, ban, delete…)."""
    status, result = await agent.resolve(user, action_id, body.approve, b)
    if status == "missing":
        raise HTTPException(404)
    return {"status": status, "error": result.get("error")}


@router.get("/ai/history")
async def history(user: User = Depends(current_user)):
    async with Session() as s:
        rows = (
            await s.execute(
                select(ChatMessage).where(ChatMessage.user_id == user.id).order_by(ChatMessage.id.desc()).limit(40)
            )
        ).scalars().all()[::-1]
    return [
        {"role": m.role, "html": markdown_to_tg(m.content) if m.role == "assistant" else None, "text": m.content}
        for m in rows
    ]


@router.delete("/ai/history")
async def clear_history(user: User = Depends(current_user)):
    async with Session() as s:
        await s.execute(delete(ChatMessage).where(ChatMessage.user_id == user.id))
        await s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- chat with admin

def support_out(m) -> dict:
    return {"id": m.id, "from_admin": m.from_admin, "text": m.text, "at": m.created_at.isoformat(), "read": m.read}


@router.get("/support")
async def support_thread(after: int = 0, user: User = Depends(current_user)):
    msgs = [m for m in await support.thread(user.id) if m.id > after]
    await support.mark_read(user.id, by_admin=False)
    return {"items": [support_out(m) for m in msgs]}


class SupportIn(BaseModel):
    text: str = Field(min_length=1, max_length=support.MAX_LEN)


@router.post("/support")
async def support_send(body: SupportIn, user: User = Depends(current_user), b=Depends(bot)):
    if not body.text.strip():
        raise HTTPException(400, "empty")
    m = await support.from_student(b, user, body.text.strip())
    return support_out(m)


# ---------------------------------------------------------------- profile & AI memory

def profile_out(u: User, p) -> dict:
    return {
        "name": " ".join(filter(None, [u.first_name, p.last_name])),
        "username": u.username,
        "moodle_name": p.moodle_name,
        "faculty": p.faculty,
        "year": p.year,
        "group_name": p.group_name,
        "about": p.about,
        "memory": p.memory or [],
        "memory_on": p.memory_on,
    }


class ProfileIn(BaseModel):
    faculty: str | None = Field(None, max_length=160)
    year: str | None = Field(None, max_length=16)
    group_name: str | None = Field(None, max_length=64)
    about: str | None = Field(None, max_length=600)
    memory_on: bool | None = None


@router.get("/profile")
async def get_profile(user: User = Depends(current_user)):
    return profile_out(user, await profile.get(user.id))


@router.patch("/profile")
async def patch_profile(body: ProfileIn, user: User = Depends(current_user)):
    p = await profile.update(user.id, **body.model_dump(exclude_none=True))
    return profile_out(user, p)


@router.delete("/profile/memory")
async def forget(index: int | None = None, user: User = Depends(current_user)):
    """Forget one remembered fact (by index) or all of them."""
    p = await profile.get(user.id)
    memory = list(p.memory or [])
    if index is None:
        memory = []
    elif 0 <= index < len(memory):
        memory.pop(index)
    p = await profile.update(user.id, memory=memory)
    return profile_out(user, p)


# ---------------------------------------------------------------- grades (Moodle Pro)

@router.get("/grades")
async def grades(refresh: bool = False, user: User = Depends(current_user)):
    fresh = await users.get(user.id)
    hidden = await coursework.hidden(user.id)
    out = {"connected": bool(fresh.ws_token_enc), "courses": [],
           "hidden": [{"id": h.course_id, "fullname": h.fullname} for h in hidden]}
    if not out["connected"]:
        return out
    try:
        courses = await coursework.overview(fresh, refresh=refresh)
    except ws.MoodleAuthError as e:
        raise HTTPException(502, e.code) from e
    except httpx.HTTPError as e:
        raise HTTPException(502, "network") from e
    skip = {h.course_id for h in hidden}
    out["courses"] = [c for c in courses if c["id"] not in skip]
    return out


class HideIn(BaseModel):
    course_id: int
    hidden: bool = True
    fullname: str = Field(default="", max_length=255)
    shortname: str = Field(default="", max_length=255)


@router.post("/grades/hidden")
async def hide_course(body: HideIn, user: User = Depends(current_user)):
    await coursework.set_hidden(user, body.course_id, body.hidden, body.fullname, body.shortname)
    return await grades(user=user)
