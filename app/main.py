import asyncio, hashlib, hmac, html, logging, os, secrets, time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

pool = AsyncConnectionPool(os.environ["DATABASE_URL"], open=False,
                           kwargs={"row_factory": dict_row})

@asynccontextmanager
async def lifespan(_):
    await pool.open()
    async with pool.connection() as c:
        await c.execute(Path(__file__).with_name("init.sql").read_text(encoding="utf-8"),
                        prepare=False)
        await c.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS "
                        "status TEXT NOT NULL DEFAULT 'new'")
    yield
    await pool.close()

app = FastAPI(lifespan=lifespan)

OAUTH_STATE_COOKIE = "google_oauth_state"
USER_SESSION_COOKIE = "user_session"
USER_SESSION_DAYS = 30

def google_oauth_configured() -> bool:
    return all(os.getenv(key) for key in (
        "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI"))

def cookie_is_secure(request: Request) -> bool:
    return request.url.scheme == "https" or os.getenv("COOKIE_SECURE", "").lower() == "true"

async def find_user(request: Request):
    token = request.cookies.get(USER_SESSION_COOKIE)
    if not token:
        return None
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT u.id, u.name, u.email FROM user_sessions s "
            "JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=%s AND s.expires_at > now()",
            (hashlib.sha256(token.encode()).hexdigest(),))
        return await cur.fetchone()

@app.get("/api/auth/config")
async def auth_config():
    return {"google_enabled": google_oauth_configured()}

@app.get("/api/auth/me")
async def auth_me(request: Request):
    user = await find_user(request)
    return {"user": user}

@app.get("/auth/google")
async def google_login(request: Request):
    if not google_oauth_configured():
        raise HTTPException(503, "Google sign-in is not configured")
    state = secrets.token_urlsafe(32)
    redirect_uri = os.environ["GOOGLE_REDIRECT_URI"]
    query = urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
    })
    response = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{query}")
    response.set_cookie(OAUTH_STATE_COOKIE, state, max_age=600, httponly=True,
                        samesite="lax", secure=cookie_is_secure(request), path="/")
    return response

@app.get("/auth/google/callback")
async def google_callback(request: Request, code: str | None = None,
                          state: str | None = None, error: str | None = None):
    if not google_oauth_configured():
        raise HTTPException(503, "Google sign-in is not configured")
    if error or not code or not state:
        raise HTTPException(400, "Google sign-in was not completed")
    saved_state = request.cookies.get(OAUTH_STATE_COOKIE, "")
    if not saved_state or not secrets.compare_digest(state, saved_state):
        raise HTTPException(400, "Invalid OAuth state")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            token_response = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": os.environ["GOOGLE_CLIENT_ID"],
                    "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                    "redirect_uri": os.environ["GOOGLE_REDIRECT_URI"],
                    "grant_type": "authorization_code",
                })
            if token_response.status_code != 200:
                logging.error("Google token exchange failed with status %s",
                              token_response.status_code)
                raise HTTPException(502, "Google sign-in failed")
            access_token = token_response.json().get("access_token")
            if not access_token:
                raise HTTPException(502, "Google did not return an access token")
            profile_response = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"})
            if profile_response.status_code != 200:
                logging.error("Google user info request failed with status %s",
                              profile_response.status_code)
                raise HTTPException(502, "Could not retrieve Google account")
            profile = profile_response.json()
    except httpx.HTTPError as exc:
        logging.error("Google OAuth request failed: %s", exc)
        raise HTTPException(502, "Could not contact Google") from exc

    google_sub = profile.get("id")
    email = profile.get("email")
    name = profile.get("name")
    if not google_sub or not email or not name or not profile.get("verified_email"):
        raise HTTPException(400, "Google account must have a verified email")

    async with pool.connection() as c:
        await c.execute("DELETE FROM user_sessions WHERE expires_at <= now()")
        cur = await c.execute(
            "INSERT INTO users (google_sub, email, name) VALUES (%s,%s,%s) "
            "ON CONFLICT (google_sub) DO UPDATE SET email=EXCLUDED.email, "
            "name=EXCLUDED.name RETURNING id",
            (google_sub, email, name))
        user = await cur.fetchone()
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(days=USER_SESSION_DAYS)
        await c.execute(
            "INSERT INTO user_sessions (token_hash, user_id, expires_at) "
            "VALUES (%s,%s,%s)",
            (hashlib.sha256(token.encode()).hexdigest(), user["id"], expires_at))

    response = RedirectResponse("/")
    response.delete_cookie(OAUTH_STATE_COOKIE, path="/", samesite="lax",
                           secure=cookie_is_secure(request))
    response.set_cookie(USER_SESSION_COOKIE, token, max_age=USER_SESSION_DAYS * 86400,
                        httponly=True, samesite="lax",
                        secure=cookie_is_secure(request), path="/")
    return response

@app.post("/api/auth/logout")
async def user_logout(request: Request, response: Response):
    token = request.cookies.get(USER_SESSION_COOKIE)
    if token:
        async with pool.connection() as c:
            await c.execute("DELETE FROM user_sessions WHERE token_hash=%s",
                            (hashlib.sha256(token.encode()).hexdigest(),))
    response.delete_cookie(USER_SESSION_COOKIE, path="/", samesite="lax",
                           secure=cookie_is_secure(request))
    return {"ok": True}

class Booking(BaseModel):
    tour_id: int
    name: str = Field(min_length=2, max_length=100)
    contact: str = Field(min_length=3, max_length=100)
    start_date: date | None = None
    people: int = Field(1, ge=1, le=50)
    comment: str | None = Field(None, max_length=1000)
    lang: str = "en"

@app.get("/api/tours")
async def tours():
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT id, slug, title, description, days, price_usd, region, color "
            "FROM tours WHERE active ORDER BY id")
        return await cur.fetchall()

async def notify(text: str):
    token, chat = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID")
    if not token or not chat:
        logging.error("Telegram: TG_BOT_TOKEN or TG_CHAT_ID is empty")
        return
    try:
        async with httpx.AsyncClient(timeout=10) as h:
            r = await h.post(f"https://api.telegram.org/bot{token}/sendMessage",
                             json={"chat_id": chat, "text": text, "parse_mode": "HTML"})
            if r.status_code != 200:
                logging.error("Telegram error %s: %s", r.status_code, r.text)
    except Exception:
        logging.exception("Telegram notify failed")

@app.post("/api/bookings")
async def book(b: Booking):
    async with pool.connection() as c:
        cur = await c.execute("SELECT title FROM tours WHERE id=%s AND active", (b.tour_id,))
        tour = await cur.fetchone()
        if not tour:
            raise HTTPException(404, "Tour not found")
        cur = await c.execute(
            "INSERT INTO bookings (tour_id,name,contact,start_date,people,comment,lang) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (b.tour_id, b.name, b.contact, b.start_date, b.people, b.comment, b.lang))
        row = await cur.fetchone()
    e = html.escape
    await notify(
        f"🆕 <b>Заявка #{row['id']}</b>\n"
        f"Тур: {e(tour['title'].get('ru') or tour['title']['en'])}\n"
        f"Имя: {e(b.name)}\nКонтакт: {e(b.contact)}\n"
        f"Дата: {b.start_date or '—'}\nЧеловек: {b.people}\n"
        f"Язык сайта: {e(b.lang)}\nКомментарий: {e(b.comment or '—')}")
    return {"ok": True, "id": row["id"]}

# ---------- ADMIN ----------
SESSION_HOURS = 8

def _sign(exp: int) -> str:
    key = (os.getenv("ADMIN_PASSWORD") or "").encode()
    return hmac.new(key, f"admin:{exp}".encode(), hashlib.sha256).hexdigest()

def admin(request: Request):
    pw = os.getenv("ADMIN_PASSWORD")
    try:
        exp_s, sig = request.cookies.get("admin", "").split(".", 1)
        exp = int(exp_s)
    except ValueError:
        raise HTTPException(401, "Unauthorized")
    if not pw or exp < time.time() or not hmac.compare_digest(sig, _sign(exp)):
        raise HTTPException(401, "Unauthorized")

class Login(BaseModel):
    password: str

class TourIn(BaseModel):
    slug: str = Field(min_length=2)
    title: dict[str, str]
    description: dict[str, str]
    days: int = Field(ge=1)
    price_usd: int = Field(ge=0)
    region: str | None = None
    color: str = "#0E3B4F"
    active: bool = True

class StatusIn(BaseModel):
    status: Literal["new", "contacted", "confirmed", "cancelled"]

@app.post("/api/admin/login")
async def admin_login(l: Login, response: Response):
    pw = os.getenv("ADMIN_PASSWORD")
    if not pw or not secrets.compare_digest(l.password.encode(), pw.encode()):
        await asyncio.sleep(0.7)  # замедляем подбор пароля
        raise HTTPException(401, "Wrong password")
    exp = int(time.time()) + SESSION_HOURS * 3600
    response.set_cookie("admin", f"{exp}.{_sign(exp)}", max_age=SESSION_HOURS * 3600,
                        httponly=True, samesite="lax", path="/")
    return {"ok": True}

@app.post("/api/admin/logout")
async def admin_logout(response: Response):
    response.delete_cookie("admin", path="/")
    return {"ok": True}

@app.get("/admin/login")
async def admin_login_page(request: Request):
    try:
        admin(request)
    except HTTPException:
        return FileResponse("static/admin-login.html")
    return RedirectResponse("/admin")

@app.get("/admin")
async def admin_page(request: Request):
    try:
        admin(request)
    except HTTPException:
        return RedirectResponse("/")
    return FileResponse("admin.html")

@app.get("/api/admin/bookings", dependencies=[Depends(admin)])
async def a_bookings():
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT b.id, b.name, b.contact, b.start_date, b.people, b.comment, "
            "b.lang, b.status, b.created_at, t.title->>'ru' AS tour "
            "FROM bookings b JOIN tours t ON t.id=b.tour_id ORDER BY b.id DESC")
        return await cur.fetchall()

@app.patch("/api/admin/bookings/{bid}", dependencies=[Depends(admin)])
async def a_booking_status(bid: int, s: StatusIn):
    async with pool.connection() as c:
        await c.execute("UPDATE bookings SET status=%s WHERE id=%s", (s.status, bid))
    return {"ok": True}

@app.get("/api/admin/tours", dependencies=[Depends(admin)])
async def a_tours():
    async with pool.connection() as c:
        cur = await c.execute("SELECT * FROM tours ORDER BY id")
        return await cur.fetchall()

@app.post("/api/admin/tours", dependencies=[Depends(admin)])
async def a_tour_new(t: TourIn):
    async with pool.connection() as c:
        cur = await c.execute(
            "INSERT INTO tours (slug,title,description,days,price_usd,region,color,active) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (t.slug, Jsonb(t.title), Jsonb(t.description), t.days, t.price_usd,
             t.region, t.color, t.active))
        return await cur.fetchone()

@app.put("/api/admin/tours/{tid}", dependencies=[Depends(admin)])
async def a_tour_edit(tid: int, t: TourIn):
    async with pool.connection() as c:
        await c.execute(
            "UPDATE tours SET slug=%s,title=%s,description=%s,days=%s,price_usd=%s,"
            "region=%s,color=%s,active=%s WHERE id=%s",
            (t.slug, Jsonb(t.title), Jsonb(t.description), t.days, t.price_usd,
             t.region, t.color, t.active, tid))
    return {"ok": True}
# ---------- /ADMIN ----------

app.mount("/", StaticFiles(directory="static", html=True), name="static")