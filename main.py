import os
import json
import asyncio
import logging
import tempfile
from pathlib import Path

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from instagrapi import Client
from instagrapi.exceptions import LoginRequired, BadPassword, TwoFactorRequired

# ─── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("ReelBot")

# ─── Config ─────────────────────────────────────────────────────────────────
CONFIG_FILE = Path("config.json")
SESSION_DIR = Path("sessions")
SESSION_DIR.mkdir(exist_ok=True)


def load_config() -> dict:
    with open(CONFIG_FILE) as f:
        return json.load(f)


# ─── Session Management ──────────────────────────────────────────────────────

def session_path(username: str) -> Path:
    return SESSION_DIR / f"{username}.json"


def get_client(username: str, password: str) -> Client:
    """
    Return an authenticated instagrapi Client.
    - If a saved session exists, load and verify it.
    - If the session is stale/expired, re-login and save a fresh session.
    - If no session exists, perform a fresh login and save.
    """
    cl = Client()
    cl.delay_range = [2, 5]          # polite request spacing (seconds)
    sp = session_path(username)

    if sp.exists():
        logger.info("[%s] Loading saved session …", username)
        cl.load_settings(sp)
        cl.set_settings(cl.get_settings())   # apply loaded cookies/tokens
        cl.set_user_agent()

        # Try a cheap request to verify the session is still alive
        try:
            cl.get_timeline_feed()
            logger.info("[%s] Session is valid ✓", username)
            return cl
        except LoginRequired:
            logger.warning("[%s] Session expired – re-logging in …", username)
            # Reuse the same device fingerprint to avoid challenges
            old = cl.get_settings()
            cl = Client()
            cl.set_settings(old)

    # Fresh / re-login
    logger.info("[%s] Logging in …", username)
    try:
        cl.login(username, password, verification_code=input("Enter 2FA code: "))
    except TwoFactorRequired:
        raise RuntimeError(
            f"[{username}] 2FA is enabled. Disable it or handle manually."
        )
    except BadPassword:
        raise RuntimeError(f"[{username}] Bad password.")

    cl.dump_settings(sp)
    logger.info("[%s] Logged in and session saved ✓", username)
    return cl


def get_all_clients(accounts: list[dict]) -> list[tuple[str, Client]]:
    """Return (username, Client) pairs for every configured account."""
    clients = []
    for acc in accounts:
        try:
            cl = get_client(acc["username"], acc["password"])
            clients.append((acc["username"], cl))
        except Exception as e:
            logger.error("Could not authenticate %s: %s", acc["username"], e)
    return clients


# ─── Instagram helpers ───────────────────────────────────────────────────────

# ✅ NEW — accepts an authenticated client
def download_reel(cl: Client, url: str, dest_dir: str) -> tuple[Path, object]:
    media_pk = cl.media_pk_from_url(url)
    media_info = cl.media_info(media_pk)
    path = cl.video_download(media_pk, folder=dest_dir)
    return Path(path), media_info


# ✅ NEW
def upload_reel(cl: Client, video_path: Path, caption: str = "") -> str:
    thumbnail_path = Path("thumbnail_img.jpg")
    media = cl.clip_upload(
        video_path,
        caption=caption,
        thumbnail=thumbnail_path if thumbnail_path.exists() else None,
    )
    return f"https://www.instagram.com/reel/{media.code}/"


# ─── Telegram handlers ───────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 *Reel Uploader Bot*\n\n"
        "Forward or send me an Instagram Reel link and I'll upload it to "
        "all configured accounts.\n\n"
        "Commands:\n"
        "• /start – this message\n"
        "• /accounts – list configured accounts\n"
        "• /refresh – re-authenticate all sessions",
        parse_mode="Markdown",
    )


async def list_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cfg = load_config()
    names = [a["username"] for a in cfg["accounts"]]
    text = "📋 *Configured accounts:*\n" + "\n".join(f"• `{n}`" for n in names)
    await update.message.reply_text(text, parse_mode="Markdown")


async def refresh_sessions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cfg = load_config()
    # Delete saved sessions to force fresh login
    for acc in cfg["accounts"]:
        sp = session_path(acc["username"])
        if sp.exists():
            sp.unlink()
            logger.info("Deleted session for %s", acc["username"])

    await update.message.reply_text("🔄 Sessions cleared. Re-authenticating …")
    clients = get_all_clients(cfg["accounts"])
    context.bot_data["clients"] = clients

    ok = [u for u, _ in clients]
    await update.message.reply_text(
        f"✅ Re-authenticated {len(ok)} account(s): " + ", ".join(f"`{u}`" for u in ok),
        parse_mode="Markdown",
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle any message – look for an Instagram reel URL inside it."""
    text = (update.message.text or update.message.caption or "").strip()

    # Extract URL (simple heuristic)
    url = None
    for token in text.split():
        if "instagram.com/reel" in token or "instagram.com/p/" in token:
            url = token.split("?")[0]   # strip query params
            break

    if not url:
        await update.message.reply_text(
            "ℹ️ Please send an Instagram Reel URL "
            "(e.g. https://www.instagram.com/reel/XXXXX/)."
        )
        return

    status_msg = await update.message.reply_text(f"🔗 Got URL: `{url}`\n⏬ Downloading …", parse_mode="Markdown")

    clients: list[tuple[str, Client]] = context.bot_data.get("clients", [])
    if not clients:
        await status_msg.edit_text("❌ No authenticated accounts available. Use /refresh.")
        return

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            # Download
            # ✅ NEW — use the first available authenticated client to download
            first_username, first_cl = clients[0]
            video_path, media_info = await asyncio.to_thread(download_reel, first_cl, url, tmpdir)
            original_caption = getattr(media_info, "caption_text", "") or ""
            await status_msg.edit_text(
                f"✅ Downloaded: `{video_path.name}`\n📤 Uploading to {len(clients)} account(s) …",
                parse_mode="Markdown",
            )

            results = []
            for username, cl in clients:
                try:
                    post_url = await asyncio.to_thread(upload_reel, cl, video_path, original_caption)
                    results.append(f"✅ `{username}` → [view]({post_url})")
                    logger.info("[%s] Uploaded successfully: %s", username, post_url)
                except LoginRequired:
                    # Session died mid-run – try once to recover
                    logger.warning("[%s] Session expired during upload. Re-authenticating …", username)
                    try:
                        cfg = load_config()
                        pwd = next(a["password"] for a in cfg["accounts"] if a["username"] == username)
                        sp = session_path(username)
                        if sp.exists():
                            sp.unlink()
                        new_cl = await asyncio.to_thread(get_client, username, pwd)
                        # Update the stored client
                        for i, (u, _) in enumerate(clients):
                            if u == username:
                                clients[i] = (username, new_cl)
                                break
                        post_url = await asyncio.to_thread(upload_reel, new_cl, video_path, original_caption)
                        results.append(f"✅ `{username}` (re-authed) → [view]({post_url})")
                    except Exception as retry_err:
                        results.append(f"❌ `{username}`: {retry_err}")
                except Exception as e:
                    results.append(f"❌ `{username}`: {e}")
                    logger.error("[%s] Upload failed: %s", username, e)

        report = "\n".join(results)
        await status_msg.edit_text(f"📊 *Upload report:*\n{report}", parse_mode="Markdown")

    except Exception as e:
        logger.exception("Unexpected error: %s", e)
        await status_msg.edit_text(f"❌ Error: {e}")


# ─── Entry point ─────────────────────────────────────────────────────────────

def main():
    cfg = load_config()
    token = cfg["TG_BOT_TOKEN"]

    logger.info("Authenticating Instagram accounts …")
    clients = get_all_clients(cfg["accounts"])
    if not clients:
        logger.error("No accounts could be authenticated. Check config.json.")
        return

    logger.info("Authenticated %d account(s). Starting bot …", len(clients))

    app = ApplicationBuilder().token(token).build()
    app.bot_data["clients"] = clients

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("accounts", list_accounts))
    app.add_handler(CommandHandler("refresh", refresh_sessions))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    logger.info("Bot is running. Send /start in Telegram.")
    app.run_polling()


if __name__ == "__main__":
    main()
