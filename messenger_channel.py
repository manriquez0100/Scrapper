"""Messenger webhooks and operator-reviewed replies for the local agent."""
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from customer_lifecycle import route


class Reply(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


def setting(name):
    value = os.getenv("META_" + name)
    if not value:
        raise HTTPException(503, f"Configura META_{name} en el backend.")
    return value


def messenger_router(load, save):
    router = APIRouter()

    @router.get("/facebook/webhook", response_class=PlainTextResponse)
    async def verify(request: Request):
        q = request.query_params
        if q.get("hub.mode") != "subscribe" or not hmac.compare_digest(q.get("hub.verify_token", "").encode(), setting("VERIFY_TOKEN").encode()):
            raise HTTPException(403)
        return q.get("hub.challenge", "")

    @router.post("/facebook/webhook")
    async def receive(request: Request):
        body = await request.body()
        digest = hmac.new(setting("APP_SECRET").encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest("sha256=" + digest, request.headers.get("x-hub-signature-256", "")):
            raise HTTPException(403)
        payload = json.loads(body)
        page = setting("PAGE_ID")
        data = await load()
        changed = False
        for entry in payload.get("entry", []) if payload.get("object") == "page" else []:
            if entry.get("id") != page:
                continue
            for event in entry.get("messaging", []):
                msg = event.get("message", {})
                sender = event.get("sender", {}).get("id")
                if not sender or msg.get("is_echo") or not msg.get("mid") or event.get("recipient", {}).get("id") != page:
                    continue
                key = f"messenger:{page}:{sender}"
                at = datetime.fromtimestamp(event["timestamp"]/1000, timezone.utc).isoformat()
                profile = data["clients"].setdefault(key, dict(name=f"Messenger {sender}", psid=sender, page=page, first_seen=at, conversation_ids=[]))
                events = profile.setdefault("events", [])
                eid = str(uuid5(NAMESPACE_URL, key + ":" + msg["mid"]))
                if any(e["id"] == eid for e in events):
                    continue
                message = msg.get("text", "")
                intent, draft = route(profile, message, at) if message else ("adjunto", "")
                events.append(dict(id=eid, at=at, channel="Messenger", intent=intent, message=message or "[Adjunto]", response=draft, delivery="pending"))
                profile["last_seen"] = max(profile.get("last_seen", at), at)
                profile["last_messenger_inbound"] = max(profile.get("last_messenger_inbound", at), at)
                changed = True
        if changed:
            await save(data)
        return {"ok": True}

    def entries(data):
        for p in data["clients"].values():
            if p.get("psid") and p.get("page") == os.getenv("META_PAGE_ID"):
                for e in p.get("events", []):
                    if "delivery" in e:
                        yield p, e

    @router.get("/facebook/inbox")
    async def inbox():
        items = [dict(**e, name=p["name"]) for p, e in entries(await load()) if e["delivery"] != "sent"]
        return sorted(items, key=lambda e: e["at"], reverse=True)

    @router.post("/facebook/inbox/{eid}/reply")
    async def reply(eid: str, body: Reply):
        page, token, version = (setting(k) for k in ("PAGE_ID", "PAGE_TOKEN", "GRAPH_VERSION"))
        data = await load()
        match = next(((p,e) for p,e in entries(data) if e["id"] == eid), None)
        if not match:
            raise HTTPException(404)
        p, e = match
        if e["delivery"] != "pending" or time.time() - datetime.fromisoformat(p["last_messenger_inbound"]).timestamp() >= 86400:
            raise HTTPException(409, "Revisa el estado o la ventana de respuesta en Business Suite.")
        if not body.text.strip():
            raise HTTPException(422, "Escribe la respuesta.")
        e.update(delivery="sending", outgoing=body.text.strip())
        await save(data)
        try:
            async with httpx.AsyncClient(timeout=12) as client:
                res = await client.post(f"https://graph.facebook.com/{version}/{page}/messages",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"messaging_type":"RESPONSE", "recipient":{"id":p["psid"]}, "message":{"text":e["outgoing"]}})
            state = "sent" if res.is_success and res.json().get("message_id") else ("pending" if 400 <= res.status_code < 500 else "unknown")
        except (httpx.HTTPError, ValueError):
            state = "unknown"
        data = await load()
        stored = next(item for _, item in entries(data) if item["id"] == eid)
        stored["delivery"] = state
        await save(data)
        if state != "sent":
            raise HTTPException(502, "Verifica el envío en Business Suite.")
        return {"status": state}

    return router
