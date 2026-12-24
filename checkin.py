#!/usr/bin/env python3
"""Daily check-in for Telegram bot @MusePromoteBot via Telethon.

Env: TG_API_ID, TG_API_HASH, TG_SESSION (StringSession),
     DINGTALK_WEBHOOK (optional), FINAL=1 on the last run of the day,
     FORCE_NOTIFY=1 to always send a DingTalk result (manual test runs).
Public-repo safe: logs only a status category, never the bot's reply text.
"""
import asyncio
import json
import os
import sys
import urllib.request

BOT = os.environ.get("BOT_USERNAME", "MusePromoteBot")
CHECKIN_BUTTON = "每日签到"
MENU_BUTTON = "主菜单"


def classify(text: str) -> str:
    t = text or ""
    if any(k in t for k in ("已经签到", "已签到过", "今天已签", "明天再来")):
        return "already"
    if any(k in t for k in ("签到成功", "已连续签到", "连续签到：", "连续签到:", "签到完成", "获得 1 次", "获得1次", "+1 次机会", "+1次机会")):
        return "success"
    return "unknown"


def dingtalk(text: str) -> None:
    url = os.environ.get("DINGTALK_WEBHOOK", "").strip()
    if not url:
        return
    body = json.dumps({"msgtype": "text", "text": {"content": text}}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:  # never print the webhook
        print(f"dingtalk notify failed: {type(e).__name__}")


def find_button(message, needle):
    for row in (getattr(message, "buttons", None) or []):
        for btn in row:
            if needle in (btn.text or ""):
                return btn
    return None


async def collect_texts(client, bot, conv, menu, seconds=8):
    """Gather bot reply texts after the click: new conversation messages,
    plus history newer than the menu (or the menu edited in place)."""
    texts = []
    try:
        while True:
            msg = await conv.get_response(timeout=seconds)
            if msg and msg.text:
                texts.append(msg.text)
            seconds = 3
    except (asyncio.TimeoutError, TimeoutError):
        pass
    async for msg in client.iter_messages(bot, limit=5):
        if not msg.text or msg.text in texts:
            continue
        if msg.id > menu.id or (msg.id == menu.id and msg.text != menu.text):
            texts.append(msg.text)
    return texts


async def run() -> str:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_SESSION"]

    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return "unauthorized"
        bot = await client.get_entity(BOT)
        async with client.conversation(bot, timeout=60) as conv:
            await conv.send_message("/start")
            menu = await conv.get_response(timeout=30)
            btn = find_button(menu, CHECKIN_BUTTON)
            if btn is None:  # maybe /start landed on a sub-page
                back = find_button(menu, MENU_BUTTON)
                if back is not None:
                    await back.click()
                    menu = await conv.get_response(timeout=30)
                    btn = find_button(menu, CHECKIN_BUTTON)
            if btn is None:
                return "button_not_found"
            answer = await btn.click()
            texts = []
            if answer is not None and getattr(answer, "message", None):
                texts.append(answer.message)
            texts += await collect_texts(client, bot, conv, menu)
            joined = "\n".join(texts)
            status = classify(joined)
            # Stash reply excerpt for DingTalk only (not printed to logs).
            run.reply_excerpt = joined[:400]
            return status
    finally:
        await client.disconnect()


def main() -> int:
    final = os.environ.get("FINAL") == "1"
    force = os.environ.get("FORCE_NOTIFY") == "1"
    try:
        status = asyncio.run(run())
    except KeyError as e:
        status = f"missing_env:{e.args[0]}"
    except Exception as e:
        status = f"error:{type(e).__name__}"
    print(f"checkin status: {status}")
    excerpt = getattr(run, "reply_excerpt", "")
    if status == "success" or force:
        dingtalk(f"✅ Telegram 每日签到：{status}\n{excerpt}".strip())
    elif status == "already":
        pass  # signed already (manual, or bot resets later; morning run retries)
    elif final:
        dingtalk(f"⚠️ Telegram 每日签到失败：{status}\n{excerpt}".strip())
    return 0 if status in ("success", "already") else 1


if __name__ == "__main__":
    sys.exit(main())
