import os
import hashlib
import json
import uuid
import asyncio
from datetime import datetime
from typing import Optional, Dict

from fastapi import FastAPI, Request, Form, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import redis.asyncio as aioredis
from sqlalchemy import create_engine, Column, Integer, String, DateTime
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.exc import IntegrityError

# -----------------------
# Konfiguracija
# -----------------------
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
MYSQL_URL = os.getenv("MYSQL_URL", "mysql+mysqlconnector://root:root@mysql:3306/taskdb")

SECRET_PREFIX = "taskmgr:"

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

redis = aioredis.from_url(REDIS_URL, decode_responses=True)

engine = create_engine(MYSQL_URL, echo=False, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
Base = declarative_base()

# -----------------------
# SQLAlchemy modeli
# -----------------------
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, nullable=False)
    password = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

class Group(Base):
    __tablename__ = "groups"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(50), unique=True, nullable=False)
    password = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

Base.metadata.create_all(bind=engine)

# -----------------------
# Helper funkcije
# -----------------------
def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def hash_group_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def db_create_user_sync(username: str, password: str) -> bool:
    db = SessionLocal()
    try:
        u = User(username=username, password=hash_password(password))
        db.add(u)
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False
    finally:
        db.close()

def db_verify_user_sync(username: str, password: str) -> bool:
    db = SessionLocal()
    try:
        u = db.query(User).filter_by(username=username).first()
        if not u:
            return False
        return u.password == hash_password(password)
    finally:
        db.close()

def db_create_group_sync(name: str, password: str) -> bool:
    db = SessionLocal()
    try:
        g = Group(name=name, password=hash_group_password(password))
        db.add(g)
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False
    finally:
        db.close()

def db_verify_group_sync(name: str, password: str) -> Optional[int]:
    db = SessionLocal()
    try:
        g = db.query(Group).filter_by(name=name).first()
        if not g or g.password != hash_group_password(password):
            return None
        return g.id
    finally:
        db.close()

async def create_user(username: str, password: str) -> bool:
    return await asyncio.to_thread(db_create_user_sync, username, password)

async def verify_user(username: str, password: str) -> bool:
    return await asyncio.to_thread(db_verify_user_sync, username, password)

async def create_group(name: str, password: str) -> bool:
    return await asyncio.to_thread(db_create_group_sync, name, password)

async def verify_group(name: str, password: str) -> Optional[int]:
    return await asyncio.to_thread(db_verify_group_sync, name, password)

# -----------------------
# Session
# -----------------------
async def create_session(username: str, group_id: Optional[int] = None) -> str:
    session_token = str(uuid.uuid4())
    key = SECRET_PREFIX + "session:" + session_token
    mapping = {"username": username}
    if group_id:
        mapping["group_id"] = str(group_id)
    await redis.hset(key, mapping=mapping)
    await redis.expire(key, 60*60*24)
    return session_token

async def get_session_data(session_token: Optional[str]) -> Optional[Dict]:
    if not session_token:
        return None
    key = SECRET_PREFIX + "session:" + session_token
    if not await redis.exists(key):
        return None
    return await redis.hgetall(key)

# -----------------------
# Taskovi po grupi
# -----------------------
async def add_task(group_id: int, title: str, description: str = "") -> Dict:
    task_id = str(uuid.uuid4())
    task_key = SECRET_PREFIX + f"task:group:{group_id}:{task_id}"
    data = {
        "id": task_id,
        "title": title,
        "description": description,
        "done": "0",
        "created_at": datetime.utcnow().isoformat()
    }
    await redis.hset(task_key, mapping=data)
    index_key = SECRET_PREFIX + f"tasks:group:{group_id}"
    await redis.zadd(index_key, {task_id: datetime.utcnow().timestamp()})
    await redis.publish(SECRET_PREFIX + f"channel:group:{group_id}", json.dumps({"action":"add","task":data}))
    return data

async def toggle_task(group_id: int, task_id: str) -> Optional[Dict]:
    task_key = SECRET_PREFIX + f"task:group:{group_id}:{task_id}"
    if not await redis.exists(task_key):
        return None
    cur = await redis.hget(task_key, "done")
    new = "0" if cur == "1" else "1"
    await redis.hset(task_key, mapping={"done": new})
    res = await redis.hgetall(task_key)
    await redis.publish(SECRET_PREFIX + f"channel:group:{group_id}", json.dumps({"action":"update","task":res}))
    return res

async def delete_task(group_id: int, task_id: str) -> bool:
    task_key = SECRET_PREFIX + f"task:group:{group_id}:{task_id}"
    if not await redis.exists(task_key):
        return False
    await redis.delete(task_key)
    index_key = SECRET_PREFIX + f"tasks:group:{group_id}"
    await redis.zrem(index_key, task_id)
    await redis.publish(SECRET_PREFIX + f"channel:group:{group_id}", json.dumps({"action":"delete","task_id":task_id}))
    return True

async def list_tasks(group_id: int) -> list:
    index_key = SECRET_PREFIX + f"tasks:group:{group_id}"
    ids = await redis.zrange(index_key, 0, -1)
    tasks = []
    for tid in ids:
        task_key = SECRET_PREFIX + f"task:group:{group_id}:{tid}"
        if await redis.exists(task_key):
            tasks.append(await redis.hgetall(task_key))
    return tasks

# -----------------------
# Web rute
# -----------------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data:
        return RedirectResponse("/login")
    group_id = data.get("group_id")
    if not group_id:
        return RedirectResponse("/groups")
    tasks = await list_tasks(group_id)
    return templates.TemplateResponse("index.html", {"request": request, "username": data["username"], "tasks": tasks, "group_id": group_id})

@app.get("/register", response_class=HTMLResponse)
async def register_get(request: Request):
    return templates.TemplateResponse("register.html", {"request": request, "error": None})

@app.post("/register")
async def register_post(request: Request, username: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    if password != password2:
        return templates.TemplateResponse("register.html", {"request": request, "error": "Lozinke se ne podudaraju."})
    ok = await create_user(username, password)
    if not ok:
        return templates.TemplateResponse("register.html", {"request": request, "error": "Korisničko ime već postoji."})
    session = await create_session(username)
    response = RedirectResponse("/groups", status_code=303)
    response.set_cookie("session", session, httponly=True)
    return response

@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "error": None})

@app.post("/login")
async def login_post(request: Request, username: str = Form(...), password: str = Form(...)):
    ok = await verify_user(username, password)
    if not ok:
        return templates.TemplateResponse("login.html", {"request": request, "error": "Neispravno korisničko ime ili lozinka."})
    session = await create_session(username)
    response = RedirectResponse("/groups", status_code=303)
    response.set_cookie("session", session, httponly=True)
    return response

# -----------------------
# Logout ruta
# -----------------------
@app.get("/logout")
async def logout():
    response = RedirectResponse("/login")
    response.delete_cookie("session")
    return response

@app.get("/groups", response_class=HTMLResponse)
async def groups_page(request: Request):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data:
        return RedirectResponse("/login")
    return templates.TemplateResponse("groups.html", {"request": request, "username": data["username"]})

@app.post("/groups/create")
async def create_group_post(request: Request, name: str = Form(...), password: str = Form(...)):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data:
        return RedirectResponse("/login")
    ok = await create_group(name, password)
    if not ok:
        return HTMLResponse("Grupa već postoji", status_code=400)
    group_id = await verify_group(name, password)
    session_token = await create_session(data["username"], group_id)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie("session", session_token, httponly=True)
    return response

@app.post("/groups/join")
async def join_group_post(request: Request, name: str = Form(...), password: str = Form(...)):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data:
        return RedirectResponse("/login")
    group_id = await verify_group(name, password)
    if not group_id:
        return HTMLResponse("Neispravna grupa ili lozinka", status_code=400)
    session_token = await create_session(data["username"], group_id)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie("session", session_token, httponly=True)
    return response

# -----------------------
# API za CRUD po grupi
# -----------------------
@app.post("/api/tasks")
async def api_add_task(request: Request, title: str = Form(...), description: str = Form("")):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data or "group_id" not in data:
        raise HTTPException(status_code=401, detail="Not authenticated")
    task = await add_task(data["group_id"], title, description)
    return {"ok": True, "task": task}

@app.post("/api/tasks/{task_id}/toggle")
async def api_toggle_task(request: Request, task_id: str):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data or "group_id" not in data:
        raise HTTPException(status_code=401, detail="Not authenticated")
    res = await toggle_task(data["group_id"], task_id)
    if not res:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ok": True}

@app.post("/api/tasks/{task_id}/delete")
async def api_delete_task(request: Request, task_id: str):
    session = request.cookies.get("session")
    data = await get_session_data(session)
    if not data or "group_id" not in data:
        raise HTTPException(status_code=401, detail="Not authenticated")
    ok = await delete_task(data["group_id"], task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ok": True}

# -----------------------
# WebSocket za real-time
# -----------------------
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        data = json.loads(await websocket.receive_text())
        session = data.get("session")
        sdata = await get_session_data(session)
        if not sdata or "group_id" not in sdata:
            await websocket.send_text(json.dumps({"error": "not authenticated"}))
            await websocket.close()
            return

        group_id = sdata["group_id"]
        pubsub = redis.pubsub()
        await pubsub.subscribe(SECRET_PREFIX + f"channel:group:{group_id}")

        tasks = await list_tasks(group_id)
        await websocket.send_text(json.dumps({"action":"init","tasks":tasks}))

        async def reader():
            async for message in pubsub.listen():
                if message and message.get("type")=="message":
                    await websocket.send_text(message["data"])

        task = asyncio.create_task(reader())

        while True:
            await websocket.receive_text()
            await asyncio.sleep(0.01)

    except WebSocketDisconnect:
        pass
    finally:
        try:
            await pubsub.unsubscribe(SECRET_PREFIX + f"channel:group:{group_id}")
            await pubsub.close()
        except:
            pass

# -----------------------
# Startup / Shutdown
# -----------------------
@app.on_event("startup")
async def startup_event():
    try:
        await redis.ping()
        print("Connected to Redis")
    except Exception as e:
        print("Redis connection failed:", e)

@app.on_event("shutdown")
async def shutdown_event():
    await redis.close()
