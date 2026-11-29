import asyncio
import base64
import contextlib
import io
import json
import logging
import mimetypes
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


try:
    from venice_shared import (
        VIDEO_QUOTA_FILE,
        get_quota_store,
        get_video_budget_for_member,
        has_video_access,
    )
except ImportError:
    from .venice_shared import (
        VIDEO_QUOTA_FILE,
        get_quota_store,
        get_video_budget_for_member,
        has_video_access,
    )

load_dotenv()
logger = logging.getLogger("venice_video_cog")

VENICE_API_KEY = os.getenv("VENICE_API_KEY")
VENICE_VIDEO_QUEUE_URL = os.getenv("VENICE_VIDEO_QUEUE_URL")
VENICE_VIDEO_RETRIEVE_URL = os.getenv("VENICE_VIDEO_RETRIEVE_URL")
VENICE_VIDEO_I2V_MODEL = os.getenv("VENICE_VIDEO_I2V_MODEL", "wan-2-7-image-to-video")
VENICE_VIDEO_RESOLUTION = os.getenv("VENICE_VIDEO_RESOLUTION", "720p")

VIDEO_POLL_SECONDS = 6
VIDEO_HARD_TIMEOUT_SECONDS = 1800
VIDEO_ADAPTIVE_TIMEOUT_SECONDS = 720
VIDEO_MAX_CONSECUTIVE_5XX = 8
VIDEO_5XX_WINDOW_SECONDS = 180

MINIMAX_H3_CHILI_R2V_MODEL = "minimax-h3-chili-reference-to-video"
MINIMAX_H3_CHILI_RESOLUTION = "768P"
MINIMAX_MAX_PROMPT_CHARS = 7000
MINIMAX_MAX_IMAGES = 5
MINIMAX_MAX_TOTAL_UPLOAD_BYTES = 40 * 1024 * 1024
VIDEO_QUOTA = get_quota_store(VIDEO_QUOTA_FILE)

MINIMAX_ASPECT_CHOICES = [
    app_commands.Choice(name="Adaptive (provider default)", value="adaptive"),
    app_commands.Choice(name="16:9", value="16:9"),
    app_commands.Choice(name="21:9", value="21:9"),
    app_commands.Choice(name="4:3", value="4:3"),
    app_commands.Choice(name="1:1", value="1:1"),
    app_commands.Choice(name="3:4", value="3:4"),
    app_commands.Choice(name="9:16", value="9:16"),
]



def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _looks_like_image(binary: bytes) -> bool:
    if not binary or len(binary) < 12:
        return False
    return (
        binary.startswith(b"\x89PNG\r\n\x1a\n")
        or binary.startswith(b"\xff\xd8\xff")
        or (binary[:4] == b"RIFF" and binary[8:12] == b"WEBP")
        or binary.startswith((b"GIF87a", b"GIF89a"))
    )


def _looks_like_video(binary: bytes) -> bool:
    return bool(binary and len(binary) >= 12 and binary[4:8] == b"ftyp")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _trim(text: str, limit: int) -> str:
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[:limit] + " [...]"


def _codeblock_safe(text: str) -> str:
    return (text or "").replace("```", "'''").strip()


def _progress_bar(percent: int, blocks: int = 14) -> str:
    p = max(0, min(100, percent))
    filled = int(blocks * p / 100)
    return "█" * filled + "░" * (blocks - filled)


def _extract_queue_id(payload: Any) -> Optional[str]:
    if not isinstance(payload, dict):
        return None
    for key in ("queue_id", "id"):
        v = payload.get(key)
        if isinstance(v, str) and v:
            return v
    nested = payload.get("data")
    if isinstance(nested, dict):
        for key in ("queue_id", "id"):
            v = nested.get(key)
            if isinstance(v, str) and v:
                return v
    return None


def _extract_urls_from_payload(payload: Any) -> list[str]:
    urls: list[str] = []
    if not isinstance(payload, (dict, list)):
        return urls

    interesting = {"download_url", "url", "result_url", "video_url", "file_url", "asset_url"}

    def walk(obj: Any):
        if isinstance(obj, dict):
            for k, v in obj.items():
                lk = str(k).lower()
                if isinstance(v, str) and v.startswith("http"):
                    if lk in interesting or "url" in lk or "download" in lk:
                        urls.append(v)
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(payload)
    return list(dict.fromkeys(urls))


class VeniceVideoCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session: Optional[aiohttp.ClientSession] = None
        self.session_lock = asyncio.Lock()

        self.global_busy = False
        self.global_busy_lock = asyncio.Lock()

    async def _ensure_session(self):
        async with self.session_lock:
            if self.session is None or self.session.closed:
                self.session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=120),
                    connector=aiohttp.TCPConnector(limit=40, ttl_dns_cache=300),
                )

    async def cog_load(self):
        await self._ensure_session()

    def cog_unload(self):
        if self.session and not self.session.closed:
            asyncio.create_task(self.session.close())

    async def _ephemeral(self, interaction: discord.Interaction, content: str):
        with contextlib.suppress(Exception):
            if interaction.response.is_done():
                await interaction.followup.send(content, ephemeral=True)
            else:
                await interaction.response.send_message(content, ephemeral=True)

    async def _try_begin_global(self) -> bool:
        async with self.global_busy_lock:
            if self.global_busy:
                return False
            self.global_busy = True
            return True

    async def _end_global(self):
        async with self.global_busy_lock:
            self.global_busy = False

    def _build_progress_embed(
        self,
        user: discord.abc.User,
        prompt: str,
        aspect: str,
        seconds: int,
        percent: int,
        elapsed_sec: int,
        stage_text: str,
        model_id: Optional[str] = None,
        resolution: Optional[str] = None,
    ) -> discord.Embed:
        bar = _progress_bar(percent)
        preview = _codeblock_safe(_trim(prompt, 420))
        embed = discord.Embed(
            title="🎬 AI Video Render",
            description=f"{user.mention} • `{model_id or VENICE_VIDEO_I2V_MODEL}`",
            color=discord.Color.blurple(),
            timestamp=utc_now(),
        )
        embed.add_field(name="Prompt", value=f"```{preview}```", inline=False)
        embed.add_field(name="Progress", value=f"`{bar} {percent}%`", inline=False)
        embed.add_field(
            name="Settings",
            value=f"• Aspect: `{aspect}`\n• Duration: `{seconds}s`\n• Resolution: `{resolution or VENICE_VIDEO_RESOLUTION}`",
            inline=False
        )
        embed.add_field(name="Timing", value=f"• Elapsed: `{elapsed_sec}s`\n• Status: {stage_text}", inline=False)
        embed.set_footer(text="Reference → Video" if model_id == MINIMAX_H3_CHILI_R2V_MODEL else "Image → Video")
        return embed

    def _build_result_embed(
        self,
        user: discord.abc.User,
        prompt: str,
        aspect: str,
        seconds: int,
    ) -> discord.Embed:
        preview = _codeblock_safe(_trim(prompt, 900))
        embed = discord.Embed(
            title="✅ Video Ready",
            description=f"{user.mention} your animation is complete.",
            color=discord.Color.green(),
            timestamp=utc_now(),
        )
        embed.add_field(name="Prompt", value=f"```{preview}```", inline=False)
        embed.add_field(
            name="Settings",
            value=f"• Model: `{VENICE_VIDEO_I2V_MODEL}`\n• Aspect: `{aspect}`\n• Duration: `{seconds}s`\n• Resolution: `{VENICE_VIDEO_RESOLUTION}`",
            inline=False
        )
        embed.set_footer(text="Image → Video")
        return embed

    def _build_error_embed(
        self,
        user: discord.abc.User,
        prompt: str,
        aspect: str,
        seconds: int,
        reason: str,
    ) -> discord.Embed:
        preview = _codeblock_safe(_trim(prompt, 420))
        rs = _trim(reason or "Video generation failed.", 450)
        embed = discord.Embed(
            title="❌ Video Render Failed",
            description=f"{user.mention} your animation could not be completed.",
            color=discord.Color.red(),
            timestamp=utc_now(),
        )
        embed.add_field(name="Reason", value=rs, inline=False)
        embed.add_field(name="Prompt", value=f"```{preview}```", inline=False)
        embed.add_field(
            name="Settings",
            value=f"• Model: `{VENICE_VIDEO_I2V_MODEL}`\n• Aspect: `{aspect}`\n• Duration: `{seconds}s`\n• Resolution: `{VENICE_VIDEO_RESOLUTION}`",
            inline=False
        )
        embed.set_footer(text="Image → Video")
        return embed

    async def _safe_edit_progress(self, message: Optional[discord.Message], embed: discord.Embed):
        if not message:
            return
        with contextlib.suppress(Exception):
            await message.edit(embed=embed)

    async def _safe_delete_message(self, message: Optional[discord.Message]):
        if not message:
            return
        with contextlib.suppress(Exception):
            await message.delete()

    async def _fetch_media_from_url(self, url: str, headers: dict[str, str], visited: Optional[set[str]] = None):
        if not isinstance(url, str) or not url.startswith("http"):
            return None, None
        if visited is None:
            visited = set()
        if url in visited:
            return None, None
        visited.add(url)

        await self._ensure_session()
        assert self.session is not None
        timeout = aiohttp.ClientTimeout(total=45, connect=12, sock_read=35)

        for use_auth in (True, False):
            try:
                req_headers = dict(headers) if use_auth else {}
                async with self.session.get(url, headers=req_headers, timeout=timeout) as resp:
                    body = await resp.read()
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if resp.status >= 400 or not body:
                        continue

                    if "video" in ctype or _looks_like_video(body):
                        return body, "video"
                    if "image" in ctype or _looks_like_image(body):
                        return body, "image"

                    if "json" in ctype:
                        try:
                            nested = json.loads(body.decode("utf-8", errors="ignore"))
                        except Exception:
                            nested = None
                        if nested:
                            for nested_url in _extract_urls_from_payload(nested):
                                data, kind = await self._fetch_media_from_url(nested_url, headers, visited)
                                if data:
                                    return data, kind
            except Exception:
                continue

        return None, None

    async def _queue_i2v(
        self,
        image_bytes: bytes,
        prompt: str,
        aspect: str,
        seconds: int,
    ) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[str]]:
        if not VENICE_VIDEO_QUEUE_URL:
            return None, None, "VENICE_VIDEO_QUEUE_URL is missing."
        if not VENICE_API_KEY:
            return None, None, "VENICE_API_KEY is missing."
        if not _looks_like_image(image_bytes):
            return None, None, "Invalid source image."

        await self._ensure_session()
        assert self.session is not None

        headers = {"Authorization": f"Bearer {VENICE_API_KEY}", "Content-Type": "application/json"}
        b64 = base64.b64encode(image_bytes).decode("utf-8")

        payload_variants = [
            {
                "model": VENICE_VIDEO_I2V_MODEL,
                "prompt": prompt,
                "resolution": VENICE_VIDEO_RESOLUTION,
                "aspect_ratio": aspect,
                "duration": f"{seconds}s",
                "image": b64,
            },
            {
                "model": VENICE_VIDEO_I2V_MODEL,
                "prompt": prompt,
                "resolution": VENICE_VIDEO_RESOLUTION,
                "aspect_ratio": aspect,
                "duration": f"{seconds}s",
                "image_base64": b64,
            },
            {
                "model": VENICE_VIDEO_I2V_MODEL,
                "prompt": prompt,
                "resolution": VENICE_VIDEO_RESOLUTION,
                "aspect_ratio": aspect,
                "duration_seconds": seconds,
                "input_image": b64,
            },
            {
                "model": VENICE_VIDEO_I2V_MODEL,
                "prompt": prompt,
                "resolution": VENICE_VIDEO_RESOLUTION,
                "aspect_ratio": aspect,
                "duration": f"{seconds}s",
                "image": f"data:image/png;base64,{b64}",
            },
        ]

        timeout = aiohttp.ClientTimeout(total=35, connect=10, sock_read=30)
        last_error = "Queue request failed."

        for attempt in range(3):
            for payload in payload_variants:
                try:
                    async with self.session.post(VENICE_VIDEO_QUEUE_URL, headers=headers, json=payload, timeout=timeout) as resp:
                        text = await resp.text()
                        try:
                            data = json.loads(text) if text else {}
                        except Exception:
                            data = {"raw": text}

                        if resp.status >= 400:
                            last_error = f"Queue error ({resp.status}): {text[:250]}"
                            if resp.status in (401, 403, 422):
                                return None, data, last_error
                            continue

                        queue_id = _extract_queue_id(data)
                        if queue_id:
                            return queue_id, data, None

                        last_error = "Queue response did not include queue_id."
                except Exception as e:
                    last_error = f"Queue request error: {e}"
                    continue

            await asyncio.sleep(1.2 * (attempt + 1))

        return None, None, last_error

    async def _wait_for_result(
        self,
        queue_id: str,
        progress_message: Optional[discord.Message],
        user: discord.abc.User,
        prompt: str,
        aspect: str,
        seconds: int,
        queue_download_url: Optional[str] = None,
        model_id: Optional[str] = None,
        resolution: Optional[str] = None,
    ) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
        if not VENICE_VIDEO_RETRIEVE_URL:
            return None, None, "VENICE_VIDEO_RETRIEVE_URL is missing."
        if not VENICE_API_KEY:
            return None, None, "VENICE_API_KEY is missing."

        await self._ensure_session()
        assert self.session is not None

        headers = {"Authorization": f"Bearer {VENICE_API_KEY}", "Content-Type": "application/json"}
        started = utc_now()
        hard_deadline = started + timedelta(seconds=VIDEO_HARD_TIMEOUT_SECONDS)
        adaptive_deadline = started + timedelta(seconds=VIDEO_ADAPTIVE_TIMEOUT_SECONDS)

        consecutive_5xx = 0
        total_5xx = 0
        first_5xx_at: Optional[datetime] = None
        finalize_attempts = 0
        last_percent = 8

        timeout = aiohttp.ClientTimeout(total=90, connect=15, sock_read=70)

        while True:
            now = utc_now()
            if now >= hard_deadline or now >= adaptive_deadline:
                break

            await asyncio.sleep(VIDEO_POLL_SECONDS)
            elapsed_sec = int((utc_now() - started).total_seconds())

            try:
                async with self.session.post(
                    VENICE_VIDEO_RETRIEVE_URL,
                    headers=headers,
                    json={"model": model_id or VENICE_VIDEO_I2V_MODEL, "queue_id": queue_id},
                    timeout=timeout,
                ) as response:
                    ctype = (response.headers.get("content-type") or "").lower()

                    if response.status >= 400:
                        body_text = await response.text()

                        if response.status >= 500:
                            total_5xx += 1
                            consecutive_5xx += 1
                            if first_5xx_at is None:
                                first_5xx_at = utc_now()

                            p = max(last_percent, 12)
                            await self._safe_edit_progress(
                                progress_message,
                                self._build_progress_embed(
                                    user=user,
                                    prompt=prompt,
                                    aspect=aspect,
                                    seconds=seconds,
                                    percent=p,
                                    elapsed_sec=elapsed_sec,
                                    stage_text=f"Provider error {response.status} (retry {total_5xx})...",
                                    model_id=model_id,
                                    resolution=resolution,
                                )
                            )
                            last_percent = p

                            too_many = consecutive_5xx >= VIDEO_MAX_CONSECUTIVE_5XX
                            too_long = first_5xx_at and ((utc_now() - first_5xx_at).total_seconds() >= VIDEO_5XX_WINDOW_SECONDS)
                            if too_many or too_long:
                                return None, None, "Provider unavailable (repeated 5xx errors)."
                            continue

                        consecutive_5xx = 0
                        first_5xx_at = None

                        if response.status in (401, 403):
                            return None, None, "API authentication failed (401/403)."
                        if response.status == 422:
                            return None, None, "Request rejected by provider (422)."
                        continue

                    consecutive_5xx = 0
                    first_5xx_at = None

                    if "video" in ctype:
                        blob = await response.read()
                        if _looks_like_video(blob):
                            return blob, "video", None

                    if "image" in ctype:
                        blob = await response.read()
                        if _looks_like_image(blob):
                            return blob, "image", None

                    raw = await response.text()
                    try:
                        data = json.loads(raw) if raw else {}
                    except Exception:
                        continue

                    status = str(data.get("status", "")).lower()
                    avg_ms = _safe_int(data.get("average_execution_time", 180000), 180000)
                    exec_ms = _safe_int(data.get("execution_duration", 0), 0)
                    if exec_ms <= 0:
                        exec_ms = elapsed_sec * 1000

                    expected_total_sec = int((max(avg_ms, 60000) / 1000) * 2.5) + 120
                    candidate_deadline = started + timedelta(seconds=expected_total_sec)
                    if candidate_deadline > adaptive_deadline:
                        adaptive_deadline = min(candidate_deadline, hard_deadline)

                    if status in {"failed", "error", "cancelled", "canceled"}:
                        err = data.get("error")
                        if isinstance(err, dict):
                            msg = err.get("message") or "Rendering aborted."
                        elif isinstance(err, str):
                            msg = err
                        else:
                            msg = data.get("message") or "Rendering aborted."
                        return None, None, f"Rendering aborted: {msg}"

                    if status == "completed":
                        candidate_urls: list[str] = []
                        if isinstance(queue_download_url, str) and queue_download_url.startswith("http"):
                            candidate_urls.append(queue_download_url)
                        candidate_urls.extend(_extract_urls_from_payload(data))
                        candidate_urls = list(dict.fromkeys(candidate_urls))

                        for media_url in candidate_urls:
                            media_data, media_type = await self._fetch_media_from_url(media_url, headers)
                            if media_data:
                                return media_data, media_type, None

                        finalize_attempts += 1
                        p = max(last_percent, 98)
                        await self._safe_edit_progress(
                            progress_message,
                            self._build_progress_embed(
                                user=user,
                                prompt=prompt,
                                aspect=aspect,
                                seconds=seconds,
                                percent=p,
                                elapsed_sec=elapsed_sec,
                                stage_text="Finalizing file delivery...",
                                model_id=model_id,
                                resolution=resolution,
                            )
                        )
                        last_percent = p

                        if finalize_attempts >= 40:
                            return None, None, "Rendering finished, but no deliverable file was returned."
                        continue

                    target_ms = max(avg_ms, 120000)
                    raw_ratio = exec_ms / max(target_ms, 1)
                    percent = min(97, max(8, int(raw_ratio * 100)))
                    if percent < last_percent:
                        percent = last_percent

                    if percent != last_percent:
                        await self._safe_edit_progress(
                            progress_message,
                            self._build_progress_embed(
                                user=user,
                                prompt=prompt,
                                aspect=aspect,
                                seconds=seconds,
                                percent=percent,
                                elapsed_sec=elapsed_sec,
                                stage_text="Rendering...",
                                model_id=model_id,
                                resolution=resolution,
                            )
                        )
                        last_percent = percent

            except asyncio.TimeoutError:
                continue
            except Exception:
                continue

        return None, None, "Generation timed out."

    async def animate_image_to_video(
        self,
        interaction: discord.Interaction,
        image_bytes: bytes,
        prompt: str,
        aspect: str,
        seconds: int,
        target_channel: discord.abc.Messageable,
    ) -> bool:
        if not VENICE_API_KEY:
            await self._ephemeral(interaction, "❌ VENICE_API_KEY is missing.")
            return False
        if not VENICE_VIDEO_QUEUE_URL or not VENICE_VIDEO_RETRIEVE_URL:
            await self._ephemeral(interaction, "❌ Video API endpoints are missing in .env.")
            return False
        if not _looks_like_image(image_bytes):
            await self._ephemeral(interaction, "❌ Invalid source image.")
            return False

        acquired = await self._try_begin_global()
        if not acquired:
            await self._ephemeral(interaction, "⏳ A video render is already running. Please wait.")
            return False

        if aspect not in {"1:1", "16:9", "9:16", "21:9", "3:2", "2:3", "3:4", "4:5"}:
            aspect = "16:9"

        progress_message: Optional[discord.Message] = None
        queue_id: Optional[str] = None

        try:
            progress_embed = self._build_progress_embed(
                user=interaction.user,
                prompt=prompt,
                aspect=aspect,
                seconds=seconds,
                percent=5,
                elapsed_sec=0,
                stage_text="Sending queue request..."
            )
            progress_message = await target_channel.send(embed=progress_embed)

            queue_id, queue_response, queue_error = await self._queue_i2v(
                image_bytes=image_bytes,
                prompt=prompt,
                aspect=aspect,
                seconds=seconds,
            )

            if not queue_id:
                await target_channel.send(
                    embed=self._build_error_embed(
                        user=interaction.user,
                        prompt=prompt,
                        aspect=aspect,
                        seconds=seconds,
                        reason=queue_error or "Queue failed."
                    )
                )
                await self._ephemeral(interaction, f"❌ Animation failed: {queue_error or 'Queue failed.'}")
                return False

            queue_download_url = None
            if isinstance(queue_response, dict):
                qdu = queue_response.get("download_url")
                if isinstance(qdu, str):
                    queue_download_url = qdu

            await self._safe_edit_progress(
                progress_message,
                self._build_progress_embed(
                    user=interaction.user,
                    prompt=prompt,
                    aspect=aspect,
                    seconds=seconds,
                    percent=8,
                    elapsed_sec=1,
                    stage_text="Queue accepted. Rendering started."
                )
            )

            media_data, media_type, error_message = await self._wait_for_result(
                queue_id=queue_id,
                progress_message=progress_message,
                user=interaction.user,
                prompt=prompt,
                aspect=aspect,
                seconds=seconds,
                queue_download_url=queue_download_url
            )

            if not media_data:
                await target_channel.send(
                    embed=self._build_error_embed(
                        user=interaction.user,
                        prompt=prompt,
                        aspect=aspect,
                        seconds=seconds,
                        reason=error_message or "Generation failed or timed out."
                    )
                )
                await self._ephemeral(interaction, f"❌ Animation failed: {error_message or 'Unknown error'}")
                return False

            if media_type != "video":
                await target_channel.send(
                    embed=self._build_error_embed(
                        user=interaction.user,
                        prompt=prompt,
                        aspect=aspect,
                        seconds=seconds,
                        reason="Provider returned non-video output."
                    )
                )
                await self._ephemeral(interaction, "❌ Provider returned non-video output.")
                return False

            guild_limit = None
            if getattr(target_channel, "guild", None):
                guild_limit = getattr(target_channel.guild, "filesize_limit", None)
            if guild_limit and len(media_data) > guild_limit:
                await target_channel.send(
                    embed=self._build_error_embed(
                        user=interaction.user,
                        prompt=prompt,
                        aspect=aspect,
                        seconds=seconds,
                        reason="Video is larger than Discord upload limit for this server."
                    )
                )
                await self._ephemeral(interaction, "❌ Video too large for Discord upload limit.")
                return False

            file = discord.File(io.BytesIO(media_data), filename="AI_video.mp4")
            result_embed = self._build_result_embed(
                user=interaction.user,
                prompt=prompt,
                aspect=aspect,
                seconds=seconds,
            )
            await target_channel.send(
                content=interaction.user.mention,
                embed=result_embed,
                file=file,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            await self._ephemeral(interaction, "✅ Animation completed and posted in this image channel.")
            return True

        except discord.Forbidden:
            await self._ephemeral(interaction, "❌ Missing Discord permissions to post video.")
            return False
        except Exception as e:
            logger.exception("animate_image_to_video failed: %s", e)
            await self._ephemeral(interaction, f"❌ Animation failed: {e}")
            return False
        finally:
            await self._safe_delete_message(progress_message)
            await self._end_global()


    # =========================================================
    # MiniMax H3 Chili — REFERENCE TO VIDEO ONLY
    # =========================================================
    @staticmethod
    def _attachment_data_url(content: bytes, mime_type: str) -> str:
        encoded = base64.b64encode(content).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    @staticmethod
    def _attachment_mime(attachment: discord.Attachment) -> str:
        if attachment.content_type:
            return attachment.content_type.split(";", 1)[0].strip().lower()
        guessed, _ = mimetypes.guess_type(attachment.filename)
        return (guessed or "application/octet-stream").lower()

    async def _read_minimax_image(
        self, attachment: discord.Attachment
    ) -> tuple[Optional[bytes], Optional[str]]:
        mime = self._attachment_mime(attachment)
        if not (mime.startswith("image/") or attachment.filename.lower().endswith(
            (".png", ".jpg", ".jpeg", ".webp", ".gif")
        )):
            return None, f"`{attachment.filename}` is not an image."

        try:
            data = await attachment.read()
        except Exception as exc:
            return None, f"Could not download `{attachment.filename}`: {exc}"

        if not _looks_like_image(data):
            return None, f"`{attachment.filename}` is not a supported image file."

        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif data.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            mime = "image/webp"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"

        return data, mime

    async def _read_minimax_audio(
        self, attachment: discord.Attachment
    ) -> tuple[Optional[bytes], Optional[str]]:
        mime = self._attachment_mime(attachment)
        allowed_ext = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")
        if not (mime.startswith("audio/") or attachment.filename.lower().endswith(allowed_ext)):
            return None, "The optional audio reference must be MP3, WAV, M4A, AAC, OGG or FLAC."

        try:
            data = await attachment.read()
        except Exception as exc:
            return None, f"Could not download audio `{attachment.filename}`: {exc}"

        if not data:
            return None, "The audio reference is empty."

        if mime == "application/octet-stream":
            guessed, _ = mimetypes.guess_type(attachment.filename)
            mime = guessed or "audio/mpeg"
        return data, mime

    async def _queue_minimax_r2v(
        self,
        prompt: str,
        image_data_urls: list[str],
        audio_data_url: Optional[str],
        aspect: str,
        seconds: int,
    ) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[str]]:
        if not VENICE_VIDEO_QUEUE_URL:
            return None, None, "VENICE_VIDEO_QUEUE_URL is missing."
        if not VENICE_API_KEY:
            return None, None, "VENICE_API_KEY is missing."
        if not image_data_urls:
            return None, None, "At least one reference image is required."

        await self._ensure_session()
        assert self.session is not None

        payload: dict[str, Any] = {
            "model": MINIMAX_H3_CHILI_R2V_MODEL,
            "prompt": prompt,
            "duration": f"{seconds}s",
            "resolution": MINIMAX_H3_CHILI_RESOLUTION,
            "reference_image_urls": image_data_urls,
        }

        # "adaptive" is a UI convenience: omit aspect_ratio so the model can
        # infer framing from the supplied references. The six documented ratios
        # are sent verbatim.
        if aspect != "adaptive":
            payload["aspect_ratio"] = aspect

        # Chili R2V accepts audio references alongside at least one image.
        if audio_data_url:
            payload["reference_audio_urls"] = [audio_data_url]

        headers = {
            "Authorization": f"Bearer {VENICE_API_KEY}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=90, connect=15, sock_read=75)

        try:
            async with self.session.post(
                VENICE_VIDEO_QUEUE_URL,
                headers=headers,
                json=payload,
                timeout=timeout,
            ) as response:
                raw = await response.text()
                try:
                    data = json.loads(raw) if raw else {}
                except Exception:
                    data = {"raw": raw}

                if response.status >= 400:
                    safe_body = _trim(raw, 1200)
                    return None, data, f"Venice queue error ({response.status}): {safe_body}"

                queue_id = _extract_queue_id(data)
                if not queue_id:
                    return None, data, f"Queue response did not include queue_id: {_trim(raw, 500)}"

                return queue_id, data, None

        except asyncio.TimeoutError:
            return None, None, "Venice queue request timed out."
        except Exception as exc:
            logger.exception("MiniMax H3 Chili queue request failed")
            return None, None, f"Queue request failed: {exc}"

    def _build_minimax_embed(
        self,
        user: discord.abc.User,
        prompt: str,
        aspect: str,
        seconds: int,
        success: bool,
        reason: Optional[str] = None,
    ) -> discord.Embed:
        if success:
            embed = discord.Embed(
                title="✅ MiniMax H3 Chili R2V ready",
                description=f"{user.mention} your reference-driven video is complete.",
                color=discord.Color.green(),
                timestamp=utc_now(),
            )
        else:
            embed = discord.Embed(
                title="❌ MiniMax H3 Chili R2V failed",
                description=f"{user.mention} the render could not be completed.",
                color=discord.Color.red(),
                timestamp=utc_now(),
            )
            if reason:
                embed.add_field(name="Reason", value=_trim(reason, 900), inline=False)

        embed.add_field(
            name="Prompt",
            value=f"```{_codeblock_safe(_trim(prompt, 900))}```",
            inline=False,
        )
        embed.add_field(
            name="Settings",
            value=(
                f"• Model: `{MINIMAX_H3_CHILI_R2V_MODEL}`\n"
                f"• Aspect: `{aspect}`\n"
                f"• Duration: `{seconds}s`\n"
                f"• Resolution: `{MINIMAX_H3_CHILI_RESOLUTION}`"
            ),
            inline=False,
        )
        embed.set_footer(text="Reference → Video • MiniMax H3 Chili")
        return embed

    @app_commands.command(
        name="minimax",
        description="Render a MiniMax H3 Chili reference-to-video clip.",
    )
    @app_commands.describe(
        prompt="Video prompt (up to 6,000 chars here; attach a .txt file to reach 7,000).",
        aspect="Adaptive uses the reference framing; otherwise choose an output ratio.",
        duration="Video length in whole seconds (4–15).",
        image1="First reference image, referenced as @Image1.",
        image2="Second reference image, referenced as @Image2.",
        image3="Third reference image, referenced as @Image3.",
        image4="Fourth reference image, referenced as @Image4.",
        image5="Fifth reference image, referenced as @Image5.",
        audio="Optional audio reference, referenced as @Audio1.",
        prompt_file="Optional UTF-8 .txt prompt file for prompts longer than the slash field allows.",
    )
    @app_commands.choices(aspect=MINIMAX_ASPECT_CHOICES)
    async def minimax(
        self,
        interaction: discord.Interaction,
        aspect: app_commands.Choice[str],
        prompt: str = "",
        duration: app_commands.Range[int, 4, 15] = 5,
        image1: Optional[discord.Attachment] = None,
        image2: Optional[discord.Attachment] = None,
        image3: Optional[discord.Attachment] = None,
        image4: Optional[discord.Attachment] = None,
        image5: Optional[discord.Attachment] = None,
        audio: Optional[discord.Attachment] = None,
        prompt_file: Optional[discord.Attachment] = None,
    ):
        member = interaction.user
        guild = interaction.guild

        if guild is None or not isinstance(member, discord.Member):
            await self._ephemeral(interaction, "❌ `/minimax` can only be used in the server.")
            return

        if not has_video_access(member):
            await self._ephemeral(
                interaction,
                "🔒 Video generation requires a video-enabled Tier role.",
            )
            return

        # Prompt may be supplied as a normal slash option, or extended with a
        # UTF-8 text file. The API accepts up to 7,000 characters.
        prompt_parts = [prompt.strip()] if prompt and prompt.strip() else []
        if prompt_file is not None:
            if not prompt_file.filename.lower().endswith(".txt"):
                await self._ephemeral(interaction, "❌ `prompt_file` must be a `.txt` file.")
                return
            try:
                prompt_text = (await prompt_file.read()).decode("utf-8-sig").strip()
            except UnicodeDecodeError:
                await self._ephemeral(interaction, "❌ The prompt file must use UTF-8 text encoding.")
                return
            except Exception as exc:
                await self._ephemeral(interaction, f"❌ Could not read the prompt file: {exc}")
                return
            if prompt_text:
                prompt_parts.append(prompt_text)

        final_prompt = "\n".join(prompt_parts).strip()
        if not final_prompt:
            await self._ephemeral(interaction, "❌ Please enter a prompt or attach a `.txt` prompt file.")
            return
        if len(final_prompt) > MINIMAX_MAX_PROMPT_CHARS:
            await self._ephemeral(
                interaction,
                f"❌ Prompt is {len(final_prompt):,} characters. The MiniMax H3 Chili limit is 7,000.",
            )
            return

        image_attachments = [a for a in (image1, image2, image3, image4, image5) if a is not None]
        if not image_attachments:
            await self._ephemeral(interaction, "❌ Upload at least one reference image. Audio alone is not supported.")
            return
        if len(image_attachments) > MINIMAX_MAX_IMAGES:
            await self._ephemeral(interaction, "❌ Maximum: five reference images.")
            return

        aspect_value = aspect.value
        if aspect_value not in {"adaptive", "16:9", "21:9", "4:3", "1:1", "3:4", "9:16"}:
            await self._ephemeral(interaction, "❌ Unsupported aspect ratio.")
            return

        attachments = image_attachments + ([audio] if audio else [])
        if sum(int(a.size or 0) for a in attachments) > MINIMAX_MAX_TOTAL_UPLOAD_BYTES:
            await self._ephemeral(interaction, "❌ Combined reference uploads exceed the 40 MB safety limit.")
            return

        if not VENICE_API_KEY or not VENICE_VIDEO_QUEUE_URL or not VENICE_VIDEO_RETRIEVE_URL:
            await self._ephemeral(
                interaction,
                "❌ Venice API configuration is incomplete. Check VENICE_API_KEY, VENICE_VIDEO_QUEUE_URL and VENICE_VIDEO_RETRIEVE_URL.",
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # Serialize video jobs just like the existing animation pipeline.
        acquired = await self._try_begin_global()
        if not acquired:
            await self._ephemeral(interaction, "⏳ A video render is already running. Please wait.")
            return

        quota_token = None
        progress_message: Optional[discord.Message] = None
        generation_ok = False

        try:
            budget = get_video_budget_for_member(member)
            ok, quota_state, quota_token = await VIDEO_QUOTA.reserve(
                guild.id, member.id, budget, int(duration)
            )
            if not ok:
                await self._ephemeral(
                    interaction,
                    (
                        f"⛔ Video quota reached: **{quota_state['used']}/{quota_state['limit']}s** "
                        f"used in the current 24h window. "
                        f"Remaining: **{quota_state['remaining']}s**."
                    ),
                )
                return

            image_data_urls: list[str] = []
            for index, attachment in enumerate(image_attachments, start=1):
                data, mime = await self._read_minimax_image(attachment)
                if not data or not mime:
                    await self._ephemeral(interaction, f"❌ {mime or 'Could not read a reference image.'}")
                    return
                image_data_urls.append(self._attachment_data_url(data, mime))

            audio_data_url = None
            if audio is not None:
                audio_bytes, audio_mime = await self._read_minimax_audio(audio)
                if not audio_bytes or not audio_mime:
                    await self._ephemeral(interaction, f"❌ {audio_mime or 'Could not read the audio reference.'}")
                    return
                audio_data_url = self._attachment_data_url(audio_bytes, audio_mime)

            # If the prompt does not explicitly mention a reference tag, the
            # files are still sent in order; tags are available to the user.
            progress_embed = self._build_progress_embed(
                user=member,
                prompt=final_prompt,
                aspect=aspect_value,
                seconds=int(duration),
                percent=5,
                elapsed_sec=0,
                stage_text="Uploading references and queueing Chili R2V...",
                model_id=MINIMAX_H3_CHILI_R2V_MODEL,
                resolution=MINIMAX_H3_CHILI_RESOLUTION,
            )
            progress_message = await interaction.channel.send(embed=progress_embed)

            queue_id, queue_response, queue_error = await self._queue_minimax_r2v(
                prompt=final_prompt,
                image_data_urls=image_data_urls,
                audio_data_url=audio_data_url,
                aspect=aspect_value,
                seconds=int(duration),
            )

            if not queue_id:
                await interaction.channel.send(
                    embed=self._build_minimax_embed(
                        member, final_prompt, aspect_value, int(duration), False,
                        queue_error or "Queue failed.",
                    )
                )
                await self._ephemeral(interaction, f"❌ MiniMax H3 Chili queue failed: {queue_error or 'Unknown error'}")
                return

            queue_download_url = None
            if isinstance(queue_response, dict):
                candidate = queue_response.get("download_url")
                if isinstance(candidate, str):
                    queue_download_url = candidate

            await self._safe_edit_progress(
                progress_message,
                self._build_progress_embed(
                    user=member,
                    prompt=final_prompt,
                    aspect=aspect_value,
                    seconds=int(duration),
                    percent=8,
                    elapsed_sec=1,
                    stage_text="Queue accepted. Chili is rendering...",
                    model_id=MINIMAX_H3_CHILI_R2V_MODEL,
                    resolution=MINIMAX_H3_CHILI_RESOLUTION,
                ),
            )

            media_data, media_type, error_message = await self._wait_for_result(
                queue_id=queue_id,
                progress_message=progress_message,
                user=member,
                prompt=final_prompt,
                aspect=aspect_value,
                seconds=int(duration),
                queue_download_url=queue_download_url,
                model_id=MINIMAX_H3_CHILI_R2V_MODEL,
                resolution=MINIMAX_H3_CHILI_RESOLUTION,
            )

            if not media_data or media_type != "video":
                reason = error_message or "Provider did not return an MP4 video."
                await interaction.channel.send(
                    embed=self._build_minimax_embed(
                        member, final_prompt, aspect_value, int(duration), False, reason
                    )
                )
                await self._ephemeral(interaction, f"❌ MiniMax H3 Chili failed: {reason}")
                return

            guild_limit = getattr(guild, "filesize_limit", None)
            if guild_limit and len(media_data) > guild_limit:
                reason = "The generated video exceeds this server's Discord upload limit."
                await interaction.channel.send(
                    embed=self._build_minimax_embed(
                        member, final_prompt, aspect_value, int(duration), False, reason
                    )
                )
                await self._ephemeral(interaction, f"❌ {reason}")
                return

            video_file = discord.File(io.BytesIO(media_data), filename="MiniMax_H3_Chili_R2V.mp4")
            result_embed = self._build_minimax_embed(
                member, final_prompt, aspect_value, int(duration), True
            )
            await interaction.channel.send(
                content=member.mention,
                embed=result_embed,
                file=video_file,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            generation_ok = True
            await self._ephemeral(interaction, "✅ MiniMax H3 Chili R2V completed and posted.")

        except discord.Forbidden:
            await self._ephemeral(interaction, "❌ Missing Discord permissions to post the generated video.")
        except Exception as exc:
            logger.exception("MiniMax H3 Chili R2V command failed: %s", exc)
            await self._ephemeral(interaction, f"❌ MiniMax H3 Chili failed: {exc}")
        finally:
            if not generation_ok:
                await VIDEO_QUOTA.rollback(quota_token)
            await self._safe_delete_message(progress_message)
            await self._end_global()



async def setup(bot: commands.Bot):
    await bot.add_cog(VeniceVideoCog(bot))