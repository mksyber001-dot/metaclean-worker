import asyncio
import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Maximum size for both incoming and cleaned files: 10 MiB.
MAX_BYTES = 10 * 1024 * 1024
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def clean_image(source: Path, destination: Path) -> None:
    """Re-encode a supported still image without embedded image metadata."""
    try:
        with Image.open(source) as opened:
            image_format = (opened.format or "").upper()
            if image_format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Please send a JPG, PNG, or WEBP image.")
            if getattr(opened, "n_frames", 1) > 1:
                raise ValueError("Animated images are not supported yet. Send a still image.")

            # Apply the camera orientation before removing EXIF orientation data.
            image = ImageOps.exif_transpose(opened)

            if image_format == "JPEG":
                if image.mode not in {"RGB", "L", "CMYK"}:
                    image = image.convert("RGB")
                for quality in (95, 90, 85, 80, 75):
                    image.save(
                        destination,
                        format="JPEG",
                        quality=quality,
                        optimize=True,
                        progressive=True,
                        exif=b"",
                        icc_profile=None,
                    )
                    if destination.stat().st_size <= MAX_BYTES:
                        return

            elif image_format == "PNG":
                image.save(
                    destination,
                    format="PNG",
                    optimize=True,
                    exif=b"",
                    icc_profile=None,
                )

            elif image_format == "WEBP":
                for quality in (95, 90, 85, 80, 75):
                    image.save(
                        destination,
                        format="WEBP",
                        quality=quality,
                        method=6,
                        exif=b"",
                        xmp=b"",
                        icc_profile=None,
                    )
                    if destination.stat().st_size <= MAX_BYTES:
                        return

    except UnidentifiedImageError as exc:
        raise ValueError("I could not read that image. Please send a valid image file.") from exc

    if not destination.exists() or destination.stat().st_size > MAX_BYTES:
        raise ValueError("The cleaned image is still over 10 MB. Try a smaller image.")


def probe_video(source: Path) -> tuple[float, bool]:
    """Return video duration and whether it contains an audio stream."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=codec_type",
            "-of", "json", str(source),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    info = json.loads(result.stdout or "{}")
    duration = float((info.get("format") or {}).get("duration") or 0)
    has_audio = any(
        stream.get("codec_type") == "audio"
        for stream in info.get("streams", [])
    )
    if duration <= 0:
        raise ValueError("I could not read the video duration. Please send another video.")
    return duration, has_audio


def clean_video(source: Path, destination: Path) -> bool:
    """Re-encode a video as MP4, remove container/stream metadata, and retain audio."""
    duration, has_audio = probe_video(source)

    # Aim below 10 MiB to leave room for MP4 container overhead.
    target_bytes = int(9.2 * 1024 * 1024)
    audio_bitrate = 96_000 if has_audio else 0
    minimum_video_bitrate = 100_000

    for _attempt in range(4):
        total_bitrate = int((target_bytes * 8) / duration)
        video_bitrate = total_bitrate - audio_bitrate
        if video_bitrate < minimum_video_bitrate:
            raise ValueError(
                "This video is too long to fit under 10 MB while keeping its audio. "
                "Please send a shorter or smaller video."
            )

        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source),
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-map_metadata", "-1",
            "-map_metadata:s", "-1",
            "-map_chapters", "-1",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-b:v", str(video_bitrate),
            "-maxrate", str(video_bitrate),
            "-bufsize", str(video_bitrate * 2),
            "-c:a", "aac",
            "-b:a", "96k",
            "-movflags", "+faststart",
            "-metadata", "title=",
            "-metadata", "comment=",
            str(destination),
        ]
        try:
            subprocess.run(command, capture_output=True, text=True, check=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Video processing took too long. Try a shorter video.") from exc
        except subprocess.CalledProcessError as exc:
            logger.error("FFmpeg error: %s", (exc.stderr or "")[-2000:])
            raise ValueError("I could not process this video format. Try an MP4 video.") from exc

        if destination.exists() and destination.stat().st_size <= MAX_BYTES:
            return has_audio

        # Lower the next attempt's target bitrate if container overhead pushed it over.
        actual_size = destination.stat().st_size if destination.exists() else target_bytes
        target_bytes = int(target_bytes * min(0.85, (MAX_BYTES * 0.96) / max(actual_size, 1)))

    raise ValueError("The cleaned video could not be reduced below 10 MB. Try a shorter video.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 Welcome to Metadata Cleaner.\n\n"
        "Send me a JPG, PNG, WEBP image, or a video. I will remove embedded metadata "
        "and return the cleaned file.\n\n"
        "• Maximum incoming file size: 10 MB\n"
        "• Maximum cleaned file size: 10 MB\n"
        "• Videos are returned as MP4 and their audio track is kept.\n\n"
        "For the best image quality, send the image as a File/Document instead of as a Telegram photo.\n\n"
        "Use /help to see these instructions again."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start(update, context)


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return

    media = None
    kind = None
    original_name = "upload"

    if message.photo:
        media = message.photo[-1]
        kind = "image"
        original_name = "telegram_photo.jpg"
    elif message.video:
        media = message.video
        kind = "video"
        original_name = getattr(media, "file_name", None) or "telegram_video.mp4"
    elif message.document:
        media = message.document
        original_name = media.file_name or "upload"
        suffix = Path(original_name).suffix.lower()
        mime_type = (media.mime_type or "").lower()
        if mime_type.startswith("image/") or suffix in IMAGE_EXTENSIONS:
            kind = "image"
        elif mime_type.startswith("video/") or suffix in VIDEO_EXTENSIONS:
            kind = "video"

    if media is None or kind is None:
        await message.reply_text("Please send a JPG, PNG, WEBP image, or a video file.")
        return

    declared_size = getattr(media, "file_size", None)
    if declared_size and declared_size > MAX_BYTES:
        await message.reply_text("❌ File too large. The maximum upload size is 10 MB.")
        return

    status = await message.reply_text("⏳ Processing your file...")

    try:
        suffix = Path(original_name).suffix.lower()
        if kind == "image":
            mime_type = (getattr(media, "mime_type", "") or "").lower()
            if suffix not in IMAGE_EXTENSIONS:
                suffix = {
                    "image/png": ".png",
                    "image/webp": ".webp",
                    "image/jpeg": ".jpg",
                }.get(mime_type, ".jpg")
        else:
            suffix = ".mp4"

        with tempfile.TemporaryDirectory(prefix="metadata_cleaner_") as temp_dir:
            folder = Path(temp_dir)
            input_path = folder / f"input{suffix}"
            output_path = folder / ("cleaned_image" + suffix if kind == "image" else "cleaned_video.mp4")

            telegram_file = await context.bot.get_file(media.file_id)
            await telegram_file.download_to_drive(custom_path=str(input_path))

            if input_path.stat().st_size > MAX_BYTES:
                raise ValueError("The uploaded file is over 10 MB. Please send a smaller file.")

            if kind == "image":
                await asyncio.to_thread(clean_image, input_path, output_path)
                with output_path.open("rb") as cleaned_file:
                    await message.reply_document(
                        document=cleaned_file,
                        filename=output_path.name,
                        caption="✅ Image cleaned. Embedded image metadata has been removed.",
                    )
            else:
                has_audio = await asyncio.to_thread(clean_video, input_path, output_path)
                with output_path.open("rb") as cleaned_file:
                    await message.reply_video(
                        video=cleaned_file,
                        filename="cleaned_video.mp4",
                        supports_streaming=True,
                        caption=(
                            "✅ Video cleaned. Embedded video/audio metadata has been removed. "
                            + ("Original audio track kept." if has_audio else "This video had no audio track.")
                        ),
                    )

        await status.delete()

    except ValueError as exc:
        await status.edit_text(f"❌ {exc}")
    except Exception:
        logger.exception("Unexpected media-processing error")
        await status.edit_text("❌ Something went wrong while processing that file. Please try again.")


async def post_init(application: Application) -> None:
    logger.info("Metadata Cleaner bot is running")


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN is missing. Add it in Replit Secrets.")

    application = Application.builder().token(token).post_init(post_init).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(
        MessageHandler(filters.PHOTO | filters.VIDEO | filters.Document.ALL, handle_media)
    )
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
