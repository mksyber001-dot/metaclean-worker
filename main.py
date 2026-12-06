import asyncio
import json
import logging
import os
import secrets
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

MAX_BYTES = 10 * 1024 * 1024
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("metadata_cleaner")


def clean_image(source: Path, destination: Path) -> None:
    """Re-encode JPG, PNG or WEBP without EXIF, XMP and ICC metadata."""
    try:
        with Image.open(source) as opened:
            fmt = (opened.format or "").upper()
            if fmt not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Supported image formats are JPG, PNG and WEBP.")
            if getattr(opened, "n_frames", 1) > 1:
                raise ValueError("Animated images are not supported. Please send a still image.")
            image = ImageOps.exif_transpose(opened)

            if fmt == "JPEG":
                if image.mode not in {"RGB", "L", "CMYK"}:
                    image = image.convert("RGB")
                for quality in (95, 90, 85, 80, 75, 70, 65):
                    image.save(destination, format="JPEG", quality=quality,
                               optimize=True, progressive=True, exif=b"", icc_profile=None)
                    if destination.stat().st_size <= MAX_BYTES:
                        return
            elif fmt == "PNG":
                image.save(destination, format="PNG", optimize=True,
                           exif=b"", icc_profile=None)
            else:
                for quality in (95, 90, 85, 80, 75, 70, 65):
                    image.save(destination, format="WEBP", quality=quality,
                               method=6, exif=b"", xmp=b"", icc_profile=None)
                    if destination.stat().st_size <= MAX_BYTES:
                        return
    except UnidentifiedImageError as exc:
        raise ValueError("I couldn't read that image. Please send a valid JPG, PNG or WEBP.") from exc

    if not destination.exists() or destination.stat().st_size > MAX_BYTES:
        raise ValueError("The cleaned image is still over 10 MB. Please send a smaller image.")


def probe_video(source: Path) -> tuple[float, bool]:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
         "-of", "json", str(source)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    data = json.loads(result.stdout or "{}")
    duration = float((data.get("format") or {}).get("duration") or 0)
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    if duration <= 0:
        raise ValueError("I couldn't read the video duration. Please try another video.")
    return duration, has_audio


def clean_video(source: Path, destination: Path) -> bool:
    """Create a metadata-stripped MP4, retaining audio where present."""
    duration, has_audio = probe_video(source)
    target_bytes = int(9.2 * 1024 * 1024)  # leave room for MP4 container overhead
    audio_bitrate = 96_000 if has_audio else 0

    for _ in range(6):
        total_bitrate = int(target_bytes * 8 / duration)
        video_bitrate = total_bitrate - audio_bitrate
        if video_bitrate < 80_000:
            raise ValueError("This video is too long to fit under 10 MB with its audio. Send a shorter video.")

        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-b:v", str(video_bitrate), "-maxrate", str(video_bitrate),
            "-bufsize", str(video_bitrate * 2),
            "-c:a", "aac", "-b:a", "96k", "-map_metadata:g", "-1",
            "-metadata", "title=", "-metadata", "comment=", "-movflags", "+faststart",
            str(destination),
        ]
        try:
            subprocess.run(command, capture_output=True, text=True, check=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Video processing took too long. Try a shorter video.") from exc
        except subprocess.CalledProcessError as exc:
            logger.error("FFmpeg failed: %s", (exc.stderr or "")[-1500:])
            raise ValueError("I couldn't process this video. Please try an MP4 file.") from exc

        size = destination.stat().st_size if destination.exists() else target_bytes
        if size <= MAX_BYTES:
            return has_audio
        target_bytes = int(target_bytes * min(0.85, (MAX_BYTES * 0.95) / max(size, 1)))

    raise ValueError("The cleaned video could not be reduced below 10 MB. Try a shorter video.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "👋 Welcome to Metadata Cleaner!\n\n"
        "Send me a JPG, PNG or WEBP image, or a video. I'll remove embedded metadata and return the cleaned file.\n\n"
        "• Maximum upload: 10 MB\n• Maximum cleaned file: 10 MB\n"
        "• Videos are returned as playable MP4 files. Their audio is preserved, while embedded metadata is stripped.\n\n"
        "For best image quality, send images as a File/Document rather than a compressed Telegram photo."
    )


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    media = None
    kind = None
    original_name = "upload"

    if message.photo:
        media, kind, original_name = message.photo[-1], "image", "telegram_photo.jpg"
    elif message.video:
        media, kind = message.video, "video"
        original_name = getattr(media, "file_name", None) or "telegram_video.mp4"
    elif message.document:
        media = message.document
        original_name = media.file_name or "upload"
        suffix = Path(original_name).suffix.lower()
        mime = (media.mime_type or "").lower()
        if mime.startswith("image/") or suffix in IMAGE_EXTENSIONS:
            kind = "image"
        elif mime.startswith("video/") or suffix in VIDEO_EXTENSIONS:
            kind = "video"

    if media is None or kind is None:
        await message.reply_text("Please send a JPG, PNG, WEBP image or a video file.")
        return
    if getattr(media, "file_size", 0) and media.file_size > MAX_BYTES:
        await message.reply_text("❌ Maximum upload size is 10 MB.")
        return

    status = await message.reply_text("⏳ Processing your file...")
    try:
        suffix = Path(original_name).suffix.lower()
        if kind == "image" and suffix not in IMAGE_EXTENSIONS:
            mime = (getattr(media, "mime_type", "") or "").lower()
            suffix = {"image/png": ".png", "image/webp": ".webp", "image/jpeg": ".jpg"}.get(mime, ".jpg")
        if kind == "video":
            suffix = ".mp4"

        with tempfile.TemporaryDirectory(prefix="metadata_cleaner_") as temp:
            folder = Path(temp)
            input_path = folder / f"input{suffix}"
            output_path = folder / (f"cleaned_image{suffix}" if kind == "image" else "cleaned_video.mp4")
            tg_file = await context.bot.get_file(media.file_id)
            await tg_file.download_to_drive(custom_path=str(input_path))
            if input_path.stat().st_size > MAX_BYTES:
                raise ValueError("Maximum upload size is 10 MB.")

            if kind == "image":
                await asyncio.to_thread(clean_image, input_path, output_path)
                with output_path.open("rb") as f:
                    await message.reply_document(document=f, filename=output_path.name,
                                                  caption="✅ Image cleaned. Embedded image metadata removed.")
            else:
                has_audio = await asyncio.to_thread(clean_video, input_path, output_path)
                with output_path.open("rb") as f:
                    await message.reply_video(
                        video=f, filename="cleaned_video.mp4", supports_streaming=True,
                        caption="✅ Video metadata removed. " + ("Audio preserved." if has_audio else "No audio track was present."),
                    )
        await status.delete()
    except ValueError as exc:
        await status.edit_text(f"❌ {exc}")
    except Exception:
        logger.exception("Media processing failed")
        await status.edit_text("❌ Something went wrong. Please try again.")


def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    public_url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    webhook_secret = os.environ.get("WEBHOOK_SECRET")
    if not token:
        raise RuntimeError("Missing BOT_TOKEN environment variable.")
    if not public_url:
        raise RuntimeError("Missing RENDER_EXTERNAL_URL. Deploy this app as a Render Web Service.")
    if not webhook_secret:
        raise RuntimeError("Missing WEBHOOK_SECRET environment variable.")

    port = int(os.environ.get("PORT", "10000"))
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.Document.ALL, handle_media))

    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=webhook_secret,
        webhook_url=f"{public_url}/{webhook_secret}",
        secret_token=webhook_secret,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
