# video_cog.py
import asyncio
import base64
import contextlib
import json
import ipaddress
import socket
import io
import sqlite3
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import logging
import math
import mimetypes
import os
import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

import aiohttp
import discord

try:
    from PIL import Image as PILImage, ImageOps as PILImageOps
except Exception:
    PILImage = None
    PILImageOps = None
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from venice_shared import (
    DEFAULT_VIDEO_MODEL,
    MAX_VIDEO_RENDER_SECONDS,
    SERVER_ANIM_ICON,
    TEXT_VIDEO_CHANNEL_ID,
    TEXT_VIDEO_MODEL_PROFILES,
    VIDEO_MODEL_PROFILES,
    R2V_MODEL_PROFILES,
    VENICE_VIDEO_R2V_MODEL_MINIMAX,
    VENICE_VIDEO_R2V_MODEL_SEEDANCE,
    VENICE_VIDEO_R2V_MODEL_SEEDANCE_MINI,
    VENICE_VIDEO_R2V_MODEL_SEEDANCE_FAST,
    VENICE_VIDEO_R2V_MODEL_SEEDANCE_25_FLASH,
    VENICE_VIDEO_R2V_MODEL_WAN3,
    VENICE_VIDEO_R2V_MODEL_WAN3_PRO,
    VENICE_VIDEO_R2V_MODEL_HAPPYWAN_PRIME,
    VENICE_VIDEO_R2V_MODEL_HAPPYWAN_REFERENCE,
    T2VStarterView,
    build_generation_success_text,
    build_progress_embed,
    build_t2v_starter_text,
    build_video_quota_text,
    bytes_to_data_url,
    channel_upload_limit_bytes,
    check_source_image_for_model,
    cleanup_temp_files,
    codeblock_safe,
    estimate_render_seconds,
    extract_urls_from_payload,
    file_looks_like_image,
    file_looks_like_video,
    file_size,
    get_member_tier,
    get_model_durations,
    get_model_label,
    get_model_min_short_side,
    get_model_prompt_limit,
    get_model_resolution,
    get_quota_store,
    get_r2v_project_store,
    get_t2v_profile,
    get_video_budget_for_member,
    has_video_access,
    human_bytes,
    is_known_t2v_model,
    is_known_video_model,
    is_t2v_starter_message,
    log_memory_usage,
    looks_like_image,
    prepare_source_image_for_upload,
    purge_stale_temp_files,
    refresh_starter_message,
    register_starter_reposter,
    repost_starter_for_channel,
    resolve_t2v_aspect_ratio,
    resolve_video_aspect_ratio,
    safe_int,
    sanitize_error_text,
    send_ephemeral,
    send_video_role_locked,
    temp_path,
    trim,
    utc_now,
)

load_dotenv()
logger = logging.getLogger("venice_video_cog")

# ============ ENV ============
VENICE_API_KEY = os.getenv("VENICE_API_KEY")
VENICE_VIDEO_QUEUE_URL = os.getenv("VENICE_VIDEO_QUEUE_URL")
VENICE_VIDEO_RETRIEVE_URL = os.getenv("VENICE_VIDEO_RETRIEVE_URL")

VENICE_VIDEO_RESOLUTION_FALLBACK = os.getenv("VENICE_VIDEO_RESOLUTION", "720p")
VENICE_VIDEO_I2V_MODEL_DEFAULT = os.getenv("VENICE_VIDEO_I2V_MODEL", DEFAULT_VIDEO_MODEL)

# Reference-to-video models exposed through the unified /r2v command.
MINIMAX_H3_CHILI_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_MINIMAX
SEEDANCE_2_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_SEEDANCE
SEEDANCE_2_MINI_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_SEEDANCE_MINI
SEEDANCE_2_FAST_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_SEEDANCE_FAST
SEEDANCE_25_FLASH_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_SEEDANCE_25_FLASH
WAN_3_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_WAN3
WAN_3_PRO_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_WAN3_PRO
HAPPYWAN_PRIME_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_HAPPYWAN_PRIME
HAPPYWAN_REFERENCE_R2V_MODEL = VENICE_VIDEO_R2V_MODEL_HAPPYWAN_REFERENCE
R2V_MODELS = {
    "minimax": R2V_MODEL_PROFILES[MINIMAX_H3_CHILI_R2V_MODEL],
    "seedance": R2V_MODEL_PROFILES[SEEDANCE_2_R2V_MODEL],
    "seedance_mini": R2V_MODEL_PROFILES[SEEDANCE_2_MINI_R2V_MODEL],
    "seedance_fast": R2V_MODEL_PROFILES[SEEDANCE_2_FAST_R2V_MODEL],
    "seedance_25_flash": R2V_MODEL_PROFILES[SEEDANCE_25_FLASH_R2V_MODEL],
    "wan3": R2V_MODEL_PROFILES[WAN_3_R2V_MODEL],
    "wan3pro": R2V_MODEL_PROFILES[WAN_3_PRO_R2V_MODEL],
    "happywan_prime": R2V_MODEL_PROFILES[HAPPYWAN_PRIME_R2V_MODEL],
    "happywan_reference": R2V_MODEL_PROFILES[HAPPYWAN_REFERENCE_R2V_MODEL],
}
R2V_MODEL_CHOICES = [
    app_commands.Choice(name="MiniMax H3 Chili", value="minimax"),
    app_commands.Choice(name="Seedance 2.0", value="seedance"),
    app_commands.Choice(name="Seedance 2.0 Mini R2V", value="seedance_mini"),
    app_commands.Choice(name="Seedance 2.0 Fast R2V", value="seedance_fast"),
    app_commands.Choice(name="Seedance 2.5 Flash R2V", value="seedance_25_flash"),
    app_commands.Choice(name="WAN 3.0 Reference", value="wan3"),
    app_commands.Choice(name="WAN 3.0 Pro Reference", value="wan3pro"),
    app_commands.Choice(name="HappyWan Prime Reference", value="happywan_prime"),
    app_commands.Choice(name="HappyWan Reference", value="happywan_reference"),
]
# Per-model reference image limits. Audio is a separate optional upload
# and is limited to exactly one file by its FileUpload component and validation.
# Maximum reference images selectable per R2V render.
# Discord's multi-select supports up to 25 values per component.
# Reference-to-image uses Venice's image-edit model variants. The live
# /models?type=inpaint catalog is queried at runtime for each model's limits.
R2I_MODELS = {
    "krea3": {
        "label": "Krea 3",
        "edit_model_id": "krea-3-edit",
    },
    "seedream55": {
        "label": "Seedream V5.5",
        "edit_model_id": "seedream-v5-5-edit",
    },
    "seedream5_pro": {
        "label": "Seedream V5 Pro",
        "edit_model_id": "seedream-v5-pro-edit",
    },
    "qwen21_pro": {
        "label": "Qwen Image 2.1 Pro",
        "edit_model_id": "qwen-image-2-1-pro-edit",
    },
    "flux3": {
        "label": "Flux 3",
        "edit_model_id": "flux-3-image-edit",
    },
    "ideogram45": {
        "label": "Ideogram V4.5",
        "edit_model_id": "ideogram-v4-5-edit",
    },
    "gpt25_flare": {
        "label": "GPT Image 2.5 Flare",
        "edit_model_id": "gpt-image-2-5-flare-edit",
    },
    "qwen3_pro": {
        "label": "Qwen Image 3 Pro",
        "edit_model_id": "qwen-image-3-pro-edit",
    },
}
R2I_MODEL_CHOICES = [
    app_commands.Choice(name="Krea 3", value="krea3"),
    app_commands.Choice(name="Seedream V5.5", value="seedream55"),
    app_commands.Choice(name="Seedream V5 Pro", value="seedream5_pro"),
    app_commands.Choice(name="Qwen Image 2.1 Pro", value="qwen21_pro"),
    app_commands.Choice(name="Flux 3", value="flux3"),
    app_commands.Choice(name="Ideogram V4.5", value="ideogram45"),
    app_commands.Choice(name="GPT Image 2.5 Flare", value="gpt25_flare"),
    app_commands.Choice(name="Qwen Image 3 Pro", value="qwen3_pro"),
]
# Global ceiling only. The actual selectable count is reduced per model
# using Venice's live maxInputImages/combineImages constraints.
R2I_MAX_REFERENCES = 10

# Optional model-specific parent channels. Each model gets its own private
# per-user workspace thread underneath the configured parent channel.
R2V_WORKSPACE_CHANNEL_ENVS = {
    "minimax": "R2V_CHANNEL_MINIMAX_ID",
    "seedance": "R2V_CHANNEL_SEEDANCE_ID",
    "seedance_mini": "R2V_CHANNEL_SEEDANCE_MINI_ID",
    "seedance_fast": "R2V_CHANNEL_SEEDANCE_FAST_ID",
    "seedance_25_flash": "R2V_CHANNEL_SEEDANCE_25_FLASH_ID",
    "wan3": "R2V_CHANNEL_WAN3_ID",
    "wan3pro": "R2V_CHANNEL_WAN3_PRO_ID",
    "happywan_prime": "R2V_CHANNEL_HAPPYWAN_PRIME_ID",
    "happywan_reference": "R2V_CHANNEL_HAPPYWAN_REFERENCE_ID",
}
R2I_WORKSPACE_CHANNEL_ENVS = {
    "krea3": "R2I_CHANNEL_KREA3_ID",
    "seedream55": "R2I_CHANNEL_SEEDREAM55_ID",
    "seedream5_pro": "R2I_CHANNEL_SEEDREAM5_PRO_ID",
    "qwen21_pro": "R2I_CHANNEL_QWEN21_PRO_ID",
    "flux3": "R2I_CHANNEL_FLUX3_ID",
    "ideogram45": "R2I_CHANNEL_IDEOGRAM45_ID",
    "gpt25_flare": "R2I_CHANNEL_GPT25_FLARE_ID",
    "qwen3_pro": "R2I_CHANNEL_QWEN3_PRO_ID",
}

R2V_IMAGE_LIMITS = {
    "minimax": 20,
    "seedance": 20,
    "seedance_mini": 20,
    "seedance_fast": 10,
    "seedance_25_flash": 10,
    "wan3": 20,
    "wan3pro": 20,
    "happywan_prime": 25,
    "happywan_reference": 25,
}

VIDEO_QUOTA_FILE = os.getenv("VIDEO_QUOTA_FILE", "goonhut_video_quota.json")

# ============ SETTINGS ============
# Poll interval is derived per render. A flat 6s gives a fast model only a
# handful of bar updates before it is already finished.
VIDEO_POLL_MIN_SECONDS = 2.0
VIDEO_POLL_MAX_SECONDS = 6.0
VIDEO_POLL_TARGET_UPDATES = 25

VIDEO_HARD_TIMEOUT_SECONDS = 3000
VIDEO_ADAPTIVE_TIMEOUT_SECONDS = 900
VIDEO_ADAPTIVE_BASE_OVERHEAD = 180
VIDEO_MAX_CONSECUTIVE_5XX = 8
VIDEO_5XX_WINDOW_SECONDS = 180

# Streamed download chunk size (never buffer a whole clip in RAM).
DOWNLOAD_CHUNK = 256 * 1024
DOWNLOAD_MAX_BYTES = 600 * 1024 * 1024

PROGRESS_EMBED_TITLE = "🎬 VIDEO RENDER"


# ============ HELPERS ============
def _parse_retry_after_seconds(headers: Any, text: str) -> int:
    retry_after = 0
    try:
        raw = headers.get("Retry-After")
        if raw is not None:
            retry_after = int(str(raw).strip())
    except Exception:
        retry_after = 0
    if retry_after <= 0:
        m = re.search(r"retry(?:\s+after)?\s*[:=]?\s*(\d+)",
                      text or "", flags=re.IGNORECASE)
        if m:
            retry_after = int(m.group(1))
    return max(2, min(retry_after if retry_after > 0 else 20, 90))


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


def _resolution_for_model(model_id: str) -> str:
    for spec in R2V_MODELS.values():
        if spec["id"] == model_id:
            return spec["default_resolution"]
    return get_model_resolution(model_id) or VENICE_VIDEO_RESOLUTION_FALLBACK


def _adaptive_budget_for(model_id: str, seconds: int) -> int:
    """Wall-clock budget for the poll loop, based on the model's own speed."""
    scaled = estimate_render_seconds(model_id, seconds)
    return min(
        VIDEO_HARD_TIMEOUT_SECONDS,
        max(VIDEO_ADAPTIVE_TIMEOUT_SECONDS, scaled + VIDEO_ADAPTIVE_BASE_OVERHEAD),
    )



def _split_file_for_total_commander(
    source_path: Path,
    part_size: int,
) -> list[Path]:
    """Split a file byte-for-byte into Total Commander .001, .002, ... parts."""
    if part_size <= 0:
        raise ValueError("Part size must be greater than zero.")

    parts: list[Path] = []
    try:
        with open(source_path, "rb") as source:
            index = 1
            while True:
                chunk = source.read(part_size)
                if not chunk:
                    break

                temp_base = temp_path("vpart", "bin")
                part_path = temp_base.with_name(f"{temp_base.name}.{index:03d}")
                with open(part_path, "wb") as target:
                    target.write(chunk)
                parts.append(part_path)
                index += 1

        if not parts:
            raise ValueError("The source video is empty.")
        return parts
    except Exception:
        for part_path in parts:
            cleanup_temp_files(part_path)
        raise


def _poll_interval_for(model_id: str, seconds: int) -> float:
    """Aim for ~25 bar updates across the expected runtime."""
    expected = estimate_render_seconds(model_id, seconds)
    return max(VIDEO_POLL_MIN_SECONDS,
               min(VIDEO_POLL_MAX_SECONDS, expected / VIDEO_POLL_TARGET_UPDATES))




# R2V prompt capture uses a private thread instead of a modal. Discord modals
# are fixed overlays and cannot show the reference thumbnails beside the prompt.
class R2VResolutionView(discord.ui.View):
    def __init__(self, *, cog, model_key, prompt, aspect_value, duration,
                 image_urls, audio_url, owner_id, library_images=None, prepared_images=None):
        super().__init__(timeout=600)
        self.cog, self.model_key, self.prompt = cog, model_key, prompt
        self.aspect_value, self.duration = aspect_value, int(duration)
        self.image_urls, self.audio_url, self.owner_id = list(image_urls), audio_url, owner_id
        self.library_images = list(library_images or [])
        self.prepared_images = list(prepared_images or [])
        spec = R2V_MODELS[model_key]
        self.resolution = spec["default_resolution"]

        self.aspect_select = discord.ui.Select(
            placeholder="Aspect ratio", min_values=1, max_values=1,
            options=[discord.SelectOption(
                label=("Adaptive · Follow references" if a == "adaptive" else a),
                value=a, default=a == self.aspect_value)
                for a in spec["aspects"]])
        self.aspect_select.callback = self._select_aspect
        self.add_item(self.aspect_select)

        self.duration_select = discord.ui.Select(
            placeholder="Clip duration", min_values=1, max_values=1,
            options=[discord.SelectOption(
                label=f"{d} seconds", value=str(d), default=d == self.duration)
                for d in spec.get("duration_choices", spec["durations"])])
        self.duration_select.callback = self._select_duration
        self.add_item(self.duration_select)

        self.resolution_select = discord.ui.Select(
            placeholder="Output resolution", min_values=1, max_values=1,
            options=[discord.SelectOption(
                label=str(v), value=str(v), default=v == self.resolution)
                for v in spec["resolutions"]])
        self.resolution_select.callback = self._select_resolution
        self.add_item(self.resolution_select)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This R2V setup belongs to another user.", ephemeral=True)
            return False
        return True

    def _sync_select_defaults(self):
        """Keep Discord's visible selected options in sync with the stored values."""
        for option in self.aspect_select.options:
            option.default = option.value == self.aspect_value

        for option in self.duration_select.options:
            option.default = int(option.value) == self.duration

        for option in self.resolution_select.options:
            option.default = option.value == str(self.resolution)

    async def _refresh(self, interaction):
        # Discord does not reliably preserve Select defaults when a View is
        # edited. Rebuild the default flags from our authoritative state first.
        self._sync_select_defaults()
        await interaction.response.edit_message(
            content=(f"🎞️ **{R2V_MODELS[self.model_key]['label']}** · "
                     f"**{self.aspect_value}** · **{self.duration}s** · "
                     f"**{self.resolution}**\n"
                     "Check the settings, then press **Start rendering**."),
            view=self)

    async def _select_aspect(self, interaction):
        self.aspect_value = self.aspect_select.values[0]
        await self._refresh(interaction)

    async def _select_duration(self, interaction):
        self.duration = int(self.duration_select.values[0])
        await self._refresh(interaction)

    async def _select_resolution(self, interaction):
        self.resolution = self.resolution_select.values[0]
        await self._refresh(interaction)

    @discord.ui.button(label="Check price & balance", style=discord.ButtonStyle.success, row=3)
    async def start_rendering(self, interaction, button):
        logger.info("[R2V] STAGE=balance_begin user=%s model=%s",
                    interaction.user.id, self.model_key)
        await interaction.response.defer(ephemeral=True, thinking=True)

        # Check the account first. This gives us a useful balance/access error
        # before contacting the quote endpoint, which may otherwise return an
        # opaque 502 when the account cannot spend.
        try:
            balance = await self.cog._get_venice_balance_snapshot()
            logger.info(
                "[R2V] STAGE=balance_done user=%s model=%s diem=%s usd=%s bundled=%s access_permitted=%s",
                interaction.user.id, self.model_key, balance.get("diem"),
                balance.get("usd"), balance.get("bundled"),
                balance.get("access_permitted"))
        except Exception as balance_exc:
            logger.exception("[R2V] STAGE=balance_failed model=%s", self.model_key)
            await interaction.followup.send(
                "❌ Could not retrieve the Venice balance, so the R2V price check was not attempted.\n"
                f"**Balance error:** {sanitize_error_text(str(balance_exc), 450)}\n"
                "No render was started.", ephemeral=True)
            return

        if balance.get("access_permitted") is False:
            await interaction.followup.send(
                "⛔ Venice reports that inference is not currently permitted for this API key. "
                "The R2V price check was skipped and no render was started.",
                ephemeral=True)
            return

        known_total = balance.get("known_total_usd")
        if known_total is not None and known_total <= 0:
            def zero_balance_value(key, suffix):
                value = balance.get(key)
                return "not reported" if value is None else f"{value:.4f} {suffix}"

            embed = discord.Embed(
                title="⛔ No visible Venice balance",
                description=(
                    "The balance endpoint reports no available DIEM, USD, or bundled credits. "
                    "The R2V price check was skipped. Please top up the account or check the API key. "
                    "No render was started."),
                color=discord.Color.red())
            embed.add_field(name="DIEM", value=zero_balance_value("diem", "DIEM"), inline=True)
            embed.add_field(name="USD", value=zero_balance_value("usd", "USD"), inline=True)
            embed.add_field(name="Bundled credits", value=zero_balance_value("bundled", "credits"), inline=True)
            embed.add_field(name="API access permitted",
                            value=str(balance.get("access_permitted", "not reported")), inline=True)
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        logger.info("[R2V] STAGE=quote_begin user=%s model=%s resolution=%s duration=%s",
                    interaction.user.id, self.model_key, self.resolution, self.duration)
        try:
            quote = await self.cog._get_r2v_quote(
                R2V_MODELS[self.model_key]["id"], self.duration,
                self.resolution, self.aspect_value)
        except Exception as quote_exc:
            logger.exception("[R2V] STAGE=quote_failed model=%s", self.model_key)
            embed = discord.Embed(
                title="⚠️ R2V Price Quote Unavailable",
                description=(
                    "The Venice balance was retrieved, but the quote endpoint failed. "
                    "This is not, by itself, proof of insufficient credits.\n\n"
                    f"**Quote error:** {sanitize_error_text(str(quote_exc), 500)}\n"
                    "No render was started."),
                color=discord.Color.orange())

            def balance_value(key, suffix):
                value = balance.get(key)
                return "not reported" if value is None else f"{value:.4f} {suffix}"

            embed.add_field(name="DIEM", value=balance_value("diem", "DIEM"), inline=True)
            embed.add_field(name="USD", value=balance_value("usd", "USD"), inline=True)
            embed.add_field(name="Bundled credits", value=balance_value("bundled", "credits"), inline=True)
            embed.add_field(name="API access permitted",
                            value=str(balance.get("access_permitted", "not reported")), inline=True)
            if balance.get("next_epoch") is not None:
                embed.add_field(name="Next epoch", value=str(balance["next_epoch"]), inline=True)
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        quote_view = R2VCostConfirmView(
            cog=self.cog, owner_id=self.owner_id, parent_view=self,
            quote=quote, balance=balance)
        embed = self.cog._r2v_cost_embed(
            self.model_key, self.duration, self.resolution, quote, balance)
        await interaction.followup.send(
            embed=embed, view=quote_view, ephemeral=True)


class R2VCostConfirmView(discord.ui.View):
    def __init__(self, *, cog, owner_id, parent_view, quote, balance):
        super().__init__(timeout=300)
        self.cog, self.owner_id, self.parent_view = cog, owner_id, parent_view
        self.quote, self.balance = float(quote), balance

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This cost confirmation belongs to another user.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm render", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            # Refresh immediately before queueing because the shared account may
            # have been used by another integration since the quote was shown.
            latest = await self.cog._get_venice_balance_snapshot()
            if latest.get("access_permitted") is False:
                await interaction.followup.send(
                    "⛔ Venice currently blocks inference with this API key. No render was started.",
                    ephemeral=True)
                return
            if latest.get("known_total_usd") is not None and latest["known_total_usd"] + 1e-9 < self.quote:
                await interaction.followup.send(
                    "⛔ The visible balance is now below this quote. No render was started.",
                    ephemeral=True)
                return
            await self.cog._process_r2v_submission(
                interaction, self.parent_view.model_key, self.parent_view.prompt,
                self.parent_view.aspect_value, self.parent_view.duration,
                self.parent_view.resolution, self.parent_view.image_urls,
                self.parent_view.audio_url,
                library_images=self.parent_view.library_images,
                prepared_images=self.parent_view.prepared_images)
        finally:
            self.parent_view.prepared_images.clear()
            self.parent_view.stop()
            self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction, button):
        self.parent_view.prepared_images.clear()
        self.parent_view.stop()
        self.stop()
        await interaction.response.send_message("R2V render cancelled. No job was queued.", ephemeral=True)


class R2VThreadPromptView(discord.ui.View):
    """Collect a prompt as a normal thread message, keeping reference thumbnails visible."""
    def __init__(self, *, cog, owner_id, model_key, selected_images, cache_token,
                 thread, prompt_after_id):
        super().__init__(timeout=900)
        self.cog, self.owner_id, self.model_key = cog, owner_id, model_key
        self.selected_images = list(selected_images)
        self.cache_token, self.thread = cache_token, thread
        self.prompt_after_id = int(prompt_after_id)
        # This prompt-capture view intentionally has no resolution/aspect state.
        # Those controls belong to R2VResolutionView, shown after prompt capture.

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This private R2V setup belongs to another user.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Use latest prompt message", style=discord.ButtonStyle.success, emoji="📝")
    async def use_prompt(self, interaction, button):
        session = self.cog._peek_r2v_prepared_session(
            self.cache_token, self.owner_id, self.model_key)
        if session is None:
            await interaction.response.send_message(
                "❌ The prepared image session expired. Please run `/r2v` again.",
                ephemeral=True)
            self.stop()
            return

        prompt_message = None
        # Only inspect messages written after this particular setup post. This
        # prevents two active R2V sessions in the same reused thread from
        # accidentally consuming each other's prompts.
        async for message in self.thread.history(
                after=discord.Object(id=self.prompt_after_id),
                limit=30, oldest_first=False):
            if message.author.id == self.owner_id and not message.author.bot:
                prompt_message = message
                break
        if prompt_message is None or not prompt_message.content.strip():
            await interaction.response.send_message(
                "Please write your prompt as a normal message in this thread first.",
                ephemeral=True)
            return

        raw_text = prompt_message.content.strip()
        audio_url = None
        audio_match = re.search(
            r"(?im)^\s*(?:audio(?:\s+url)?|soundtrack)\s*:\s*(https?://\S+)\s*$",
            raw_text)
        if audio_match:
            audio_url = audio_match.group(1).rstrip(".,)")
            raw_text = (raw_text[:audio_match.start()] + raw_text[audio_match.end():]).strip()

        spec = R2V_MODELS[self.model_key]
        if not raw_text:
            await interaction.response.send_message(
                "The prompt is empty after extracting the audio URL.", ephemeral=True)
            return
        if len(raw_text) > int(spec["prompt_limit"]):
            await interaction.response.send_message(
                f"Prompt exceeds the {spec['prompt_limit']:,} character limit.",
                ephemeral=True)
            return
        if audio_url and not spec.get("audio"):
            await interaction.response.send_message(
                f"{spec['label']} does not accept audio input. Remove the `Audio URL:` line.",
                ephemeral=True)
            return

        prepared_session = self.cog._peek_r2v_prepared_session(
            self.cache_token, interaction.user.id, self.model_key)
        if prepared_session is None:
            await interaction.response.send_message(
                "❌ The prepared image session expired. Please select the images again.",
                ephemeral=True)
            self.stop()
            return

        urls = [str(item["source_url"]) for item in self.selected_images]
        embeds = []
        for index, item in enumerate(self.selected_images, 1):
            embed = discord.Embed(
                title=f"Image {index}: {discord.utils.escape_markdown(str(item.get('name') or 'Reference'))}",
                color=discord.Color.green())
            source_url = str(item.get("source_url") or "").strip()
            if source_url:
                embed.set_thumbnail(url=source_url)
            embeds.append(embed)

        prepared_images = list(prepared_session["images"])
        settings_view = R2VResolutionView(
            cog=self.cog, model_key=self.model_key, prompt=raw_text,
            aspect_value=spec.get("default_aspect", "16:9"),
            duration=(5 if 5 in spec["durations"] else spec["durations"][0]),
            image_urls=urls, audio_url=audio_url, owner_id=self.owner_id,
            library_images=self.selected_images, prepared_images=prepared_images)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.thread.send(
                content=(f"✅ Prompt captured ({len(raw_text):,} characters). "
                         + ("🎵 Audio URL attached.\n" if audio_url else "\n")
                         + "Choose the render settings below. The reference order is unchanged."),
                embeds=embeds, view=settings_view)
            self.cog._r2v_prepared_sessions.pop(self.cache_token, None)
            await interaction.followup.send(
                "Your prompt and render settings are ready in this private thread.",
                ephemeral=True)
        except Exception as exc:
            logger.exception("[R2V] STAGE=thread_settings_message_failed user=%s", self.owner_id)
            await interaction.followup.send(
                f"❌ Could not post render settings: {sanitize_error_text(str(exc), 250)}",
                ephemeral=True)
        self.stop()

    @discord.ui.button(label="Cancel R2V", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction, button):
        self.cog._r2v_prepared_sessions.pop(self.cache_token, None)
        await interaction.response.send_message(
            "R2V setup cancelled. You can close this private thread.", ephemeral=True)
        self.stop()


class R2VPreparedPreviewView(discord.ui.View):
    """Creates a private prompt thread after reference images are prepared."""
    def __init__(self, *, cog, owner_id, model_key, selected_images, cache_token):
        super().__init__(timeout=300)
        self.cog, self.owner_id, self.model_key = cog, owner_id, model_key
        self.selected_images = list(selected_images)
        self.cache_token = cache_token

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This prepared image set belongs to another user.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Open R2V prompt workspace", style=discord.ButtonStyle.success, emoji="📝")
    async def open_prompt(self, interaction, button):
        session = self.cog._peek_r2v_prepared_session(
            self.cache_token, self.owner_id, self.model_key)
        if session is None:
            await interaction.response.send_message(
                "❌ The prepared image session expired. Run `/r2v` again.",
                ephemeral=True)
            self.stop()
            return
        parent = interaction.channel
        if not isinstance(parent, discord.TextChannel):
            await interaction.response.send_message(
                "❌ A private R2V thread can only be created from a server text channel.",
                ephemeral=True)
            return

        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ R2V workspaces are only available inside a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        thread = None
        try:
            parent = await self.cog._resolve_model_workspace_parent(
                interaction=interaction, workspace_kind="r2v", model_key=self.model_key)
            thread = await self.cog._get_or_create_model_workspace_thread(
                guild=interaction.guild, user=interaction.user, parent=parent,
                workspace_kind="r2v", model_key=self.model_key,
                model_label=R2V_MODELS[self.model_key]["label"])

            embeds = []
            for index, item in enumerate(self.selected_images, 1):
                embed = discord.Embed(
                    title=f"Image {index}: {discord.utils.escape_markdown(str(item.get('name') or 'Reference'))}",
                    description="Reference image · Ready",
                    color=discord.Color.green())
                source_url = str(item.get("source_url") or "").strip()
                if source_url:
                    embed.set_thumbnail(url=source_url)
                embeds.append(embed)

            setup_message = await thread.send(
                content=(
                    f"## 🎬 {R2V_MODELS[self.model_key]['label']} · Prompt workspace\n"
                    "The numbered thumbnails are your references. Use `@Image1`, `@Image2`, etc. "
                    "in your prompt to refer to them.\n\n"
                    "**Write your complete video prompt as a normal message below.**\n"
                    "Optional soundtrack: add a separate line like `Audio URL: https://…` "
                    "(MP3/WAV direct link).\n"
                    "When you're ready, press **Use latest prompt message**."
                ),
                embeds=embeds)
            prompt_view = R2VThreadPromptView(
                cog=self.cog, owner_id=self.owner_id, model_key=self.model_key,
                selected_images=self.selected_images, cache_token=self.cache_token,
                thread=thread, prompt_after_id=setup_message.id)
            await setup_message.edit(view=prompt_view)
            await interaction.followup.send(
                f"✅ Your private R2V workspace is ready: {thread.mention}",
                ephemeral=True)
            self.stop()
        except Exception as exc:
            logger.exception("[R2V] STAGE=private_thread_create_failed user=%s", self.owner_id)
            await interaction.followup.send(
                "❌ Could not open or post to your private R2V workspace. Check that the bot has "
                "`Create Private Threads`, `Send Messages in Threads` and `Manage Threads` "
                f"permissions. Details: {sanitize_error_text(str(exc), 250)}",
                ephemeral=True)


class R2VLibraryImageModal(discord.ui.Modal):
    def __init__(self, *, cog, image=None):
        super().__init__(title="Edit R2V image" if image else "Add R2V image", timeout=300)
        self.cog = cog
        self.image = image
        self.name_input = discord.ui.TextInput(
            label="Image name", required=True, max_length=80,
            default=str(image["name"]) if image else None, placeholder="e.g. Piper portrait")
        self.url_input = discord.ui.TextInput(
            label="Direct image URL", required=True, max_length=1000,
            default=str(image["source_url"]) if image else None, placeholder="https://…/image.jpg")
        self.add_item(self.name_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction):
        # Acknowledge the modal submission immediately. Image downloads can
        # take longer than Discord's 3-second initial response deadline.
        await interaction.response.defer(ephemeral=True, thinking=True)

        if not interaction.guild:
            await interaction.followup.send(
                "Use this inside the server.", ephemeral=True)
            return

        name = str(self.name_input.value).strip()
        url = str(self.url_input.value).strip()
        if not name or not url:
            await interaction.followup.send(
                "Image name and direct image URL are required.", ephemeral=True)
            return

        try:
            if self.image:
                # Editing a library entry must save the URL even when the host
                # temporarily rate-limits downloads (for example Imgur HTTP 429).
                # Validate its basic shape here; the actual media download and
                # content validation happen when the image is used for an R2V job.
                parsed_url = urlparse(url)
                if (parsed_url.scheme not in {"http", "https"}
                        or not parsed_url.hostname
                        or parsed_url.username or parsed_url.password):
                    raise ValueError("Enter a valid public http:// or https:// image URL.")

                image_id = int(self.image["image_id"])
                updated = await self.cog.r2v_projects.update_library_image(
                    guild_id=interaction.guild.id,
                    user_id=interaction.user.id,
                    image_id=image_id,
                    name=name,
                    source_url=url,
                )

                # Read the exact row back from the same store after the write.
                # This catches a wrong owner/id and confirms the new URL, not
                # merely that the modal submission completed.
                if not updated:
                    raise RuntimeError(
                        f"Library entry {image_id} was not updated (entry not found or not owned).")

                saved_image = await self.cog.r2v_projects.get_library_image(
                    interaction.guild.id, interaction.user.id, image_id)
                if saved_image is None:
                    raise RuntimeError(
                        f"Library entry {image_id} could not be reloaded after saving.")

                saved_name = str(saved_image.get("name") or "")
                saved_url = str(saved_image.get("source_url") or "")
                if saved_name != name or saved_url != url:
                    raise RuntimeError(
                        "The database did not return the new image name and URL after saving. "
                        "The existing entry was not confirmed as updated.")

                # Keep the modal's local record current. The management message
                # is ephemeral and cannot reliably be edited through Message.edit;
                # rebuilding its View would also invalidate the old component IDs.
                self.image.update(saved_image)
            else:
                # Adding an image to the personal library stores only its name
                # and direct URL. Do not fetch the remote image here: R2V passes
                # public reference URLs directly to Venice when a render starts.
                parsed_url = urlparse(url)
                if (parsed_url.scheme not in {"http", "https"}
                        or not parsed_url.hostname
                        or parsed_url.username or parsed_url.password):
                    raise ValueError("Enter a valid public http:// or https:// image URL.")

                new_image_id = await self.cog.r2v_projects.add_library_image(
                    interaction.guild.id, interaction.user.id, name, url)

                # Verify the new entry exists before reporting success.
                saved_image = await self.cog.r2v_projects.get_library_image(
                    interaction.guild.id, interaction.user.id, new_image_id)
                if (saved_image is None
                        or str(saved_image.get("name") or "") != name
                        or str(saved_image.get("source_url") or "") != url):
                    raise RuntimeError(
                        "The new image was not found in the library after saving.")

        except Exception as exc:
            logger.exception(
                "[R2V] STAGE=library_image_save_failed guild=%s user=%s image_id=%s",
                interaction.guild.id,
                interaction.user.id,
                self.image.get("image_id") if self.image else "new",
            )
            await interaction.followup.send(
                f"Could not save image: {sanitize_error_text(str(exc), 300)}",
                ephemeral=True)
            return

        logger.info(
            "[R2V] STAGE=library_image_save_verified guild=%s user=%s image_id=%s host=%s db=%s",
            interaction.guild.id,
            interaction.user.id,
            self.image.get("image_id") if self.image else "new",
            urlparse(url).hostname or "unknown",
            getattr(self.cog.r2v_projects, "db_path", "unknown"),
        )
        await interaction.followup.send(
            f"✅ Saved and verified **{discord.utils.escape_markdown(name)}** "
            "in your R2V library. Reopen `/r2v_image_library` to see the updated preview.",
            ephemeral=True)


class R2VImageSelectionView(discord.ui.View):
    def __init__(self, *, cog, owner_id, guild_id, model_key, images, page=0):
        super().__init__(timeout=300)
        self.cog, self.owner_id, self.guild_id, self.model_key = cog, owner_id, guild_id, model_key
        self.images, self.page, self.selected_ids = images, page, set()
        self._build()
    def _build(self):
        self.clear_items()
        page_items = self.images[self.page*25:(self.page+1)*25]
        if page_items:
            select = discord.ui.Select(
                placeholder=f"Select up to {R2V_IMAGE_LIMITS[self.model_key]} references",
                min_values=0, max_values=min( R2V_IMAGE_LIMITS[self.model_key], len(page_items)),
                options=[discord.SelectOption(
                    label=str(x["name"])[:100], value=str(x["image_id"]),
                    default=int(x["image_id"]) in self.selected_ids) for x in page_items])
            select.callback = self._select
            self.add_item(select)
        if self.page:
            b=discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary)
            b.callback=self._previous; self.add_item(b)
        if (self.page+1)*25 < len(self.images):
            b=discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary)
            b.callback=self._next; self.add_item(b)
        b=discord.ui.Button(label=f"Use {len(self.selected_ids)} selected", style=discord.ButtonStyle.success,
                            disabled=not self.selected_ids or len(self.selected_ids)>R2V_IMAGE_LIMITS[self.model_key])
        b.callback=self._confirm; self.add_item(b); self.confirm_button=b
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This selection belongs to another user.", ephemeral=True)
            return False
        return True
    def _ordered(self):
        return [x for x in self.images if int(x["image_id"]) in self.selected_ids]
    def _summary(self):
        rows=[f"**{i}.** {discord.utils.escape_markdown(x['name'])}" for i,x in enumerate(self._ordered(),1)]
        return (f"Select 1–{R2V_IMAGE_LIMITS[self.model_key]} images. Numbering follows this displayed order.\n\n"
                + ("\n".join(rows) if rows else "No images selected yet."))
    async def _select(self, interaction):
        page_ids={int(x["image_id"]) for x in self.images[self.page*25:(self.page+1)*25]}
        self.selected_ids.difference_update(page_ids)
        self.selected_ids.update(int(v) for v in interaction.data.get("values",[]))
        self._build()
        await interaction.response.edit_message(content=self._summary(), view=self)
    async def _confirm(self, interaction):
        selected=self._ordered()
        if not selected or len(selected)>R2V_IMAGE_LIMITS[self.model_key]:
            await interaction.response.send_message("Select a valid number of images first.",ephemeral=True); return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            cache_token, prepared = await self.cog._prepare_r2v_image_session(
                selected, self.model_key, self.owner_id, self.guild_id
            )
        except Exception as exc:
            logger.exception("[R2V] STAGE=pre_form_prepare_failed model=%s user=%s", self.model_key, self.owner_id)
            await interaction.followup.send(
                f"❌ Could not prepare the selected images: {sanitize_error_text(str(exc), 350)}",
                ephemeral=True)
            return
        # Compact reference strip. The next step opens a private thread so the
        # user can compose a prompt while these thumbnails remain visible.
        embeds = []
        for index, item in enumerate(prepared, 1):
            source = selected[index - 1]
            source_url = str(source.get("source_url") or "").strip()
            width = item.get("width") or source.get("width")
            height = item.get("height") or source.get("height")
            dimensions = (f"{width} × {height}" if width and height else "Public image URL")
            embed = discord.Embed(
                title=f"Image {index}: {discord.utils.escape_markdown(str(source.get('name') or 'Reference'))}",
                description=f"{dimensions} · Ready",
                color=discord.Color.green())
            if source_url:
                embed.set_thumbnail(url=source_url)
            embeds.append(embed)
        view = R2VPreparedPreviewView(
            cog=self.cog, owner_id=self.owner_id, model_key=self.model_key,
            selected_images=selected, cache_token=cache_token)
        await interaction.followup.send(
            content=(f"✅ **{len(prepared)} reference image(s) loaded and prepared.**\n"
                     "The numbered order below is the order used for `@Image1`, `@Image2`, etc. "
                     "Open the private prompt workspace when you're ready."),
            embeds=embeds, view=view, ephemeral=True)
        self.stop()
    async def _previous(self, interaction):
        self.page-=1; self._build()
        await interaction.response.edit_message(content=self._summary(),view=self)
    async def _next(self, interaction):
        self.page+=1; self._build()
        await interaction.response.edit_message(content=self._summary(),view=self)


class R2VLibraryManageView(discord.ui.View):
    def __init__(self, *, cog, owner_id, guild_id, images, page=0):
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = owner_id
        self.guild_id = guild_id
        self.images = images
        self.page=max(0,min(page,max(0,(len(images)-1)//25)))
        self.selected_id=None
        self._build()
    def _build(self):
        self.clear_items()
        page_items=self.images[self.page*25:(self.page+1)*25]
        options=[discord.SelectOption(label=str(x["name"])[:100],value=str(x["image_id"])) for x in page_items]
        if options:
            select=discord.ui.Select(placeholder="Choose image to preview/edit/delete",min_values=1,max_values=1,options=options)
            select.callback=self._select; self.add_item(select)
        if self.page:
            b=discord.ui.Button(label="Previous",style=discord.ButtonStyle.secondary)
            b.callback=self._previous; self.add_item(b)
        if (self.page+1)*25<len(self.images):
            b=discord.ui.Button(label="Next",style=discord.ButtonStyle.secondary)
            b.callback=self._next; self.add_item(b)
        self.edit_btn=discord.ui.Button(label="Edit selected",style=discord.ButtonStyle.primary,disabled=self.selected_id is None)
        self.edit_btn.callback=self._edit; self.add_item(self.edit_btn)
        self.del_btn=discord.ui.Button(label="Delete selected",style=discord.ButtonStyle.danger,disabled=self.selected_id is None)
        self.del_btn.callback=self._delete; self.add_item(self.del_btn)
    async def interaction_check(self, interaction):
        if interaction.user.id!=self.owner_id:
            await interaction.response.send_message("This library belongs to another user.",ephemeral=True); return False
        return True
    async def _select(self,interaction):
        self.selected_id=int(interaction.data["values"][0])
        self._build()
        item=next(x for x in self.images if int(x["image_id"])==self.selected_id)
        embed=discord.Embed(title=item["name"],description=f"Library entry `{self.selected_id}`")
        embed.set_image(url=item["source_url"])
        await interaction.response.edit_message(embed=embed,view=self)
    async def _edit(self, interaction):
        item = next(
            (entry for entry in self.images if int(entry["image_id"]) == self.selected_id),
            None,
        )
        if item is None:
            await interaction.response.send_message("Image not found.", ephemeral=True)
            return

        await interaction.response.send_modal(
            R2VLibraryImageModal(cog=self.cog, image=item)
        )
    async def _delete(self,interaction):
        ok=await self.cog.r2v_projects.delete_library_image(self.guild_id,self.owner_id,self.selected_id)
        self.images=await self.cog.r2v_projects.list_library_images(self.guild_id,self.owner_id)
        self.selected_id=None
        self.page=min(self.page,max(0,(len(self.images)-1)//25))
        self._build()
        await interaction.response.edit_message(content="Image deleted." if ok else "Image not found.",embed=None,view=self)
    async def _previous(self,interaction):
        self.page-=1; self.selected_id=None; self._build()
        await interaction.response.edit_message(content="R2V image library",embed=None,view=self)
    async def _next(self,interaction):
        self.page+=1; self.selected_id=None; self._build()
        await interaction.response.edit_message(content="R2V image library",embed=None,view=self)

class R2IPromptModal(discord.ui.Modal):
    """Collect the R2I prompt after the user has selected library references."""

    def __init__(self, *, cog, model_key, profile, selected_images):
        super().__init__(title=f"R2I · {R2I_MODELS[model_key]['label']}"[:45], timeout=300)
        self.cog = cog
        self.model_key = model_key
        self.profile = dict(profile)
        self.selected_images = list(selected_images)
        self.prompt_input = discord.ui.TextInput(
            label="Describe the image you want",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=min(4000, int(profile.get("prompt_limit") or 4000)),
            placeholder="Describe the composition, style, subjects and changes…",
        )
        self.add_item(self.prompt_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog._process_r2i_submission(
            interaction=interaction,
            model_key=self.model_key,
            profile=self.profile,
            prompt=str(self.prompt_input.value or ""),
            selected_images=self.selected_images,
        )


class R2IPreparedPreviewView(discord.ui.View):
    """Opens the same private prompt-workspace pattern used by R2V."""

    def __init__(self, *, cog, owner_id, model_key, profile, selected_images, cache_token):
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = int(owner_id)
        self.model_key = model_key
        self.profile = dict(profile)
        self.selected_images = list(selected_images)
        self.cache_token = cache_token
        supported_resolutions = [str(v).upper() for v in self.profile.get("resolutions", [])]
        supported_resolutions = [v for v in supported_resolutions if v in {"1K", "2K", "4K"}]
        self.resolution_options = ["auto"] + sorted(set(supported_resolutions), key=lambda v: {"1K": 1, "2K": 2, "4K": 3}[v])
        supported_aspects = [str(v) for v in self.profile.get("aspect_ratios", []) if str(v).lower() != "auto"]
        self.aspect_options = ["auto"] + list(dict.fromkeys(supported_aspects))
        default_resolution = str(self.profile.get("default_resolution") or "auto").upper()
        self.selected_resolution = default_resolution if default_resolution in self.resolution_options else "auto"
        self.selected_aspect = "auto"
        self.add_item(self._resolution_select())
        self.add_item(self._aspect_select())

    def _resolution_select(self):
        select = discord.ui.Select(
            placeholder="Output resolution",
            min_values=1, max_values=1,
            options=[discord.SelectOption(
                label=("Auto (model default)" if value == "auto" else value),
                value=value, default=value == self.selected_resolution,
            ) for value in self.resolution_options[:25]],
            row=0,
        )
        select.callback = self._select_resolution
        return select

    def _aspect_select(self):
        select = discord.ui.Select(
            placeholder="Aspect ratio",
            min_values=1, max_values=1,
            options=[discord.SelectOption(
                label=("Auto (match model/reference)" if value == "auto" else value),
                value=value, default=value == self.selected_aspect,
            ) for value in self.aspect_options[:25]],
            row=1,
        )
        select.callback = self._select_aspect
        return select

    def _sync_selection_defaults(self):
        """Keep Discord's visible dropdown defaults aligned with the stored selections."""
        for child in self.children:
            if not isinstance(child, discord.ui.Select):
                continue
            if child.placeholder == "Output resolution":
                selected = self.selected_resolution
            elif child.placeholder == "Aspect ratio":
                selected = self.selected_aspect
            else:
                continue
            for option in child.options:
                option.default = option.value == selected

    async def _select_resolution(self, interaction: discord.Interaction):
        self.selected_resolution = interaction.data["values"][0]
        self._sync_selection_defaults()
        await interaction.response.edit_message(view=self)

    async def _select_aspect(self, interaction: discord.Interaction):
        self.selected_aspect = interaction.data["values"][0]
        self._sync_selection_defaults()
        await interaction.response.edit_message(view=self)

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This prepared R2I image set belongs to another user.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Open R2I prompt workspace", style=discord.ButtonStyle.success, emoji="📝", row=2)
    async def open_prompt(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.cog._peek_r2i_prepared_session(
            self.cache_token, self.owner_id, self.model_key
        )
        if session is None:
            await interaction.response.send_message(
                "❌ The prepared image session expired. Run `/r2i` again.", ephemeral=True
            )
            self.stop()
            return
        parent = interaction.channel
        if not isinstance(parent, discord.TextChannel) or interaction.guild is None:
            await interaction.response.send_message(
                "❌ An R2I workspace can only be created from a server text channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            parent = await self.cog._resolve_model_workspace_parent(
                interaction=interaction, workspace_kind="r2i", model_key=self.model_key)
            thread = await self.cog._get_or_create_model_workspace_thread(
                guild=interaction.guild, user=interaction.user, parent=parent,
                workspace_kind="r2i", model_key=self.model_key,
                model_label=R2I_MODELS[self.model_key]["label"])

            embeds = []
            for index, item in enumerate(self.selected_images, 1):
                embed = discord.Embed(
                    title=f"Image {index}: {discord.utils.escape_markdown(str(item.get('name') or 'Reference'))}",
                    description="Reference image · Ready",
                    color=discord.Color.green(),
                )
                source_url = str(item.get("source_url") or "").strip()
                if source_url:
                    embed.set_thumbnail(url=source_url)
                embeds.append(embed)

            setup_message = await thread.send(
                content=(
                    f"## 🖼️ {R2I_MODELS[self.model_key]['label']} · Prompt workspace\\n"
                    "The numbered thumbnails are your references. Use `@Image1`, `@Image2`, etc. "
                    "in your prompt to refer to them.\\n\\n"
                    "**Write your complete image prompt as a normal message below.**\\n"
                    "When you're ready, press **Use latest prompt message**."
                ),
                embeds=embeds,
            )
            prompt_view = R2IThreadPromptView(
                cog=self.cog, owner_id=self.owner_id, model_key=self.model_key,
                profile=self.profile, selected_images=self.selected_images,
                cache_token=self.cache_token, thread=thread,
                prompt_after_id=setup_message.id,
                resolution=self.selected_resolution, aspect_ratio=self.selected_aspect,
            )
            await setup_message.edit(view=prompt_view)
            await interaction.followup.send(
                f"✅ Your private R2I workspace is ready: {thread.mention}", ephemeral=True
            )
            self.stop()
        except Exception as exc:
            logger.exception("[R2I] STAGE=private_thread_create_failed user=%s", self.owner_id)
            await interaction.followup.send(
                "❌ Could not open or post to your private R2I workspace. Check the bot's "
                "`Create Private Threads`, `Send Messages in Threads` and `Manage Threads` "
                f"permissions. Details: {sanitize_error_text(str(exc), 250)}",
                ephemeral=True,
            )


class R2IThreadPromptView(discord.ui.View):
    """Captures a normal thread message as the R2I prompt, like the R2V flow."""

    def __init__(self, *, cog, owner_id, model_key, profile, selected_images,
                 cache_token, thread, prompt_after_id, resolution="auto", aspect_ratio="auto"):
        super().__init__(timeout=900)
        self.cog = cog
        self.owner_id = int(owner_id)
        self.model_key = model_key
        self.profile = dict(profile)
        self.selected_images = list(selected_images)
        self.cache_token = cache_token
        self.thread = thread
        self.prompt_after_id = int(prompt_after_id)
        self.resolution = resolution
        self.aspect_ratio = aspect_ratio

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This private R2I setup belongs to another user.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Use latest prompt message", style=discord.ButtonStyle.success, emoji="📝")
    async def use_prompt(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.cog._peek_r2i_prepared_session(
            self.cache_token, self.owner_id, self.model_key
        )
        if session is None:
            await interaction.response.send_message(
                "❌ The prepared image session expired. Please run `/r2i` again.",
                ephemeral=True,
            )
            self.stop()
            return

        prompt_message = None
        async for message in self.thread.history(
            after=discord.Object(id=self.prompt_after_id), limit=30, oldest_first=False
        ):
            if message.author.id == self.owner_id and not message.author.bot:
                prompt_message = message
                break

        if prompt_message is None or not prompt_message.content.strip():
            await interaction.response.send_message(
                "Please write your image prompt as a normal message in this thread first.",
                ephemeral=True,
            )
            return

        prompt = prompt_message.content.strip()
        if len(prompt) > int(self.profile.get("prompt_limit") or 10000):
            await interaction.response.send_message(
                f"Prompt exceeds the {int(self.profile.get('prompt_limit') or 10000):,} character limit.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.cog._process_r2i_submission(
                interaction=interaction,
                model_key=self.model_key,
                profile=self.profile,
                prompt=prompt,
                selected_images=self.selected_images,
                resolution_override=self.resolution,
                aspect_override=self.aspect_ratio,
            )
        finally:
            self.cog._r2i_prepared_sessions.pop(self.cache_token, None)
            self.stop()

    @discord.ui.button(label="Cancel R2I", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.cog._r2i_prepared_sessions.pop(self.cache_token, None)
        await interaction.response.send_message(
            "R2I setup cancelled. No image edit was started.", ephemeral=True
        )
        self.stop()


class R2IImageSelectionView(discord.ui.View):
    """Select the model-supported number of images from the shared R2V image library."""

    def __init__(self, *, cog, owner_id, guild_id, model_key, profile, images, page=0):
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = int(owner_id)
        self.guild_id = int(guild_id)
        self.model_key = model_key
        self.profile = dict(profile)
        self.images = list(images)
        self.page = max(0, min(int(page), max(0, (len(self.images) - 1) // 25)))
        self.max_images = min(R2I_MAX_REFERENCES, int(profile.get("max_input_images") or 1))
        self.selected_ids: set[int] = set()
        self._build()

    def _ordered(self):
        return [
            item for item in self.images
            if int(item["image_id"]) in self.selected_ids
        ]

    def _summary(self):
        ordered = self._ordered()
        rows = [
            f"**{index}.** {discord.utils.escape_markdown(str(item.get('name') or 'Reference'))}"
            for index, item in enumerate(ordered, 1)
        ]
        return (
            f"**{R2I_MODELS[self.model_key]['label']} · Reference images**\n"
            f"Select 1–{self.max_images} images. The first listed image defines the base composition.\n\n"
            + ("\n".join(rows) if rows else "No images selected yet.")
        )

    def _build(self):
        self.clear_items()
        page_items = self.images[self.page * 25:(self.page + 1) * 25]
        if page_items:
            select = discord.ui.Select(
                placeholder=f"Select up to {self.max_images} references",
                min_values=0,
                max_values=min(self.max_images, len(page_items)),
                options=[
                    discord.SelectOption(
                        label=str(item.get("name") or "Reference")[:100],
                        value=str(item["image_id"]),
                        default=int(item["image_id"]) in self.selected_ids,
                    )
                    for item in page_items
                ],
            )
            select.callback = self._select
            self.add_item(select)

        if self.page > 0:
            button = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary)
            button.callback = self._previous
            self.add_item(button)

        if (self.page + 1) * 25 < len(self.images):
            button = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary)
            button.callback = self._next
            self.add_item(button)

        confirm = discord.ui.Button(
            label=f"Use {len(self.selected_ids)} selected",
            style=discord.ButtonStyle.success,
            disabled=not self.selected_ids or len(self.selected_ids) > self.max_images,
        )
        confirm.callback = self._confirm
        self.add_item(confirm)

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This R2I selection belongs to another user.", ephemeral=True
            )
            return False
        return True

    async def _select(self, interaction: discord.Interaction):
        page_ids = {
            int(item["image_id"])
            for item in self.images[self.page * 25:(self.page + 1) * 25]
        }
        previous = set(self.selected_ids)
        self.selected_ids.difference_update(page_ids)
        self.selected_ids.update(int(value) for value in interaction.data.get("values", []))
        if len(self.selected_ids) > self.max_images:
            self.selected_ids = previous
            self._build()
            await interaction.response.send_message(
                f"This model accepts up to {self.max_images} reference images.",
                ephemeral=True,
            )
            return
        self._build()
        await interaction.response.edit_message(content=self._summary(), view=self)

    async def _confirm(self, interaction: discord.Interaction):
        selected = self._ordered()
        if not selected or len(selected) > self.max_images:
            await interaction.response.send_message(
                "Select a valid number of reference images first.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            cache_token = self.cog._prepare_r2i_image_session(
                selected, self.model_key, self.owner_id, self.guild_id
            )
        except Exception as exc:
            logger.exception("[R2I] STAGE=pre_form_prepare_failed model=%s user=%s",
                             self.model_key, self.owner_id)
            await interaction.followup.send(
                f"❌ Could not prepare the selected images: {sanitize_error_text(str(exc), 350)}",
                ephemeral=True,
            )
            return

        embeds = []
        for index, item in enumerate(selected, 1):
            embed = discord.Embed(
                title=f"Image {index}: {discord.utils.escape_markdown(str(item.get('name') or 'Reference'))}",
                description="Reference image · Ready",
                color=discord.Color.green(),
            )
            source_url = str(item.get("source_url") or "").strip()
            if source_url:
                embed.set_thumbnail(url=source_url)
            embeds.append(embed)

        view = R2IPreparedPreviewView(
            cog=self.cog, owner_id=self.owner_id, model_key=self.model_key,
            profile=self.profile, selected_images=selected, cache_token=cache_token,
        )
        await interaction.followup.send(
            content=(
                f"✅ **{len(selected)} reference image(s) selected and prepared.**\\n"
                "The numbered order below is the order used for `@Image1`, `@Image2`, etc. "
                "Open the private prompt workspace when you're ready."
            ),
            embeds=embeds,
            view=view,
            ephemeral=True,
        )
        self.stop()

    async def _previous(self, interaction: discord.Interaction):
        self.page -= 1
        self._build()
        await interaction.response.edit_message(content=self._summary(), view=self)

    async def _next(self, interaction: discord.Interaction):
        self.page += 1
        self._build()
        await interaction.response.edit_message(content=self._summary(), view=self)


# ============ COG ============
class VeniceVideoCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session: Optional[aiohttp.ClientSession] = None
        self.session_lock = asyncio.Lock()

        self.global_busy = False
        self.global_busy_lock = asyncio.Lock()

        self._active_users: set[int] = set()
        self._active_users_lock = asyncio.Lock()

        self.video_quota = get_quota_store(VIDEO_QUOTA_FILE)
        self.r2v_projects = get_r2v_project_store()
        # Short-lived, process-memory cache only. Canonical library entries remain URL-based.
        self._r2v_prepared_sessions: dict[str, dict[str, Any]] = {}
        self._r2v_prepared_session_ttl = 15 * 60
        self._r2i_prepared_sessions: dict[str, dict[str, Any]] = {}
        self._r2i_prepared_session_ttl = 15 * 60
        self._r2v_thread_locks: dict[tuple[int, int, str, str], asyncio.Lock] = {}
        self._starter_ready = False

    async def _workspace_db_call(self, operation, *args):
        """Run the small workspace-index query without blocking Discord's loop."""
        db_path = getattr(self.r2v_projects, "db_path", None)
        if not db_path:
            db_path = os.getenv("R2V_WORKSPACE_THREADS_DB", "r2v_workspace_threads.sqlite3")
        db_path = str(db_path)

        def run():
            with sqlite3.connect(db_path, timeout=20) as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS model_workspace_threads (
                        guild_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        workspace_kind TEXT NOT NULL,
                        model_key TEXT NOT NULL,
                        thread_id INTEGER NOT NULL,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (guild_id, user_id, workspace_kind, model_key)
                    )
                """)
                if operation == "get":
                    row = conn.execute(
                        "SELECT thread_id FROM model_workspace_threads "
                        "WHERE guild_id=? AND user_id=? AND workspace_kind=? AND model_key=?",
                        args,
                    ).fetchone()
                    return int(row[0]) if row else None
                if operation == "set":
                    conn.execute(
                        "INSERT INTO model_workspace_threads "
                        "(guild_id,user_id,workspace_kind,model_key,thread_id) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(guild_id,user_id,workspace_kind,model_key) DO UPDATE SET "
                        "thread_id=excluded.thread_id, updated_at=CURRENT_TIMESTAMP",
                        args,
                    )
                    return True
                if operation == "delete":
                    conn.execute(
                        "DELETE FROM model_workspace_threads "
                        "WHERE guild_id=? AND user_id=? AND workspace_kind=? AND model_key=?",
                        args,
                    )
                    return True
                raise ValueError("Unknown workspace DB operation")
        return await asyncio.to_thread(run)

    async def _get_or_create_model_workspace_thread(
        self, *, guild, user, parent, workspace_kind: str, model_key: str, model_label: str
    ):
        """Return this user's persistent private thread for one exact model."""
        key = (int(guild.id), int(user.id), workspace_kind, model_key)
        lock = self._r2v_thread_locks.setdefault(key, asyncio.Lock())
        async with lock:
            thread_id = await self._workspace_db_call("get", *key)
            thread = None
            if thread_id:
                try:
                    candidate = self.bot.get_channel(thread_id)
                    if candidate is None:
                        candidate = await self.bot.fetch_channel(thread_id)
                    if (isinstance(candidate, discord.Thread)
                            and candidate.guild.id == guild.id
                            and candidate.parent_id == parent.id
                            and candidate.type == discord.ChannelType.private_thread):
                        thread = candidate
                        if thread.locked or thread.archived:
                            await thread.edit(archived=False, locked=False,
                                              reason=f"Reopen {workspace_kind} model workspace")
                        await thread.add_user(user)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.info("[%s] Stored model workspace unavailable | guild=%s user=%s model=%s thread=%s",
                                workspace_kind.upper(), guild.id, user.id, model_key, thread_id)
                    thread = None
                except Exception:
                    logger.exception("[%s] Could not reopen stored model workspace | guild=%s user=%s model=%s",
                                     workspace_kind.upper(), guild.id, user.id, model_key)
                    thread = None
                if thread is None:
                    await self._workspace_db_call("delete", *key)

            if thread is None:
                prefix = "r2v" if workspace_kind == "r2v" else "r2i"
                safe_model = re.sub(r"[^a-z0-9-]+", "-", model_key.lower()).strip("-")[:16]
                thread = await parent.create_thread(
                    name=f"{prefix}-{safe_model}-{user.display_name[:20]}",
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    reason=f"Create private {workspace_kind.upper()} workspace for {model_label}",
                )
                try:
                    await thread.add_user(user)
                    await self._workspace_db_call("set", *key, int(thread.id))
                except Exception:
                    with contextlib.suppress(Exception):
                        await thread.delete(reason="Model workspace setup failed")
                    raise
            return thread

    async def _resolve_model_workspace_parent(
        self, *, interaction: discord.Interaction, workspace_kind: str, model_key: str
    ):
        """Resolve configured per-model parent channel, preserving legacy fallback."""
        env_map = R2V_WORKSPACE_CHANNEL_ENVS if workspace_kind == "r2v" else R2I_WORKSPACE_CHANNEL_ENVS
        env_name = env_map.get(model_key)
        raw_id = os.getenv(env_name, "").strip() if env_name else ""
        if not raw_id:
            parent = interaction.channel
            if isinstance(parent, discord.Thread):
                parent = parent.parent
            if isinstance(parent, discord.TextChannel):
                return parent
            raise RuntimeError(f"Set {env_name} to the model's parent text-channel ID.")
        try:
            channel_id = int(raw_id)
        except ValueError:
            raise RuntimeError(f"{env_name} must contain a numeric Discord channel ID.")
        parent = self.bot.get_channel(channel_id)
        if parent is None:
            parent = await self.bot.fetch_channel(channel_id)
        if not isinstance(parent, discord.TextChannel) or parent.guild.id != interaction.guild.id:
            raise RuntimeError(f"{env_name} must point to a text channel in this server.")
        return parent

    # ---------- lifecycle ----------
    async def _ensure_session(self):
        async with self.session_lock:
            if self.session is None or self.session.closed:
                self.session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=None, connect=15),
                    connector=aiohttp.TCPConnector(limit=40, ttl_dns_cache=300),
                )

    async def cog_load(self):
        await self._ensure_session()
        await self.r2v_projects.initialize()
        if TEXT_VIDEO_CHANNEL_ID > 0:
            self.bot.add_view(T2VStarterView(TEXT_VIDEO_CHANNEL_ID))
            register_starter_reposter(TEXT_VIDEO_CHANNEL_ID, self._repost_t2v_starter)
        else:
            logger.warning("TEXT_VIDEO_CHANNEL_ID is not set - text-to-video disabled.")
        self.temp_janitor.start()

    def cog_unload(self):
        with contextlib.suppress(Exception):
            self.temp_janitor.cancel()
        if self.session and not self.session.closed:
            asyncio.create_task(self.session.close())

    @tasks.loop(minutes=30)
    async def temp_janitor(self):
        with contextlib.suppress(Exception):
            await asyncio.to_thread(purge_stale_temp_files, 3600)

    @temp_janitor.before_loop
    async def _before_janitor(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self):
        if self._starter_ready or TEXT_VIDEO_CHANNEL_ID <= 0:
            return
        self._starter_ready = True
        channel = self.bot.get_channel(TEXT_VIDEO_CHANNEL_ID)
        if isinstance(channel, discord.TextChannel):
            await self._repost_t2v_starter(channel)
        else:
            logger.warning("T2V channel %s not found.", TEXT_VIDEO_CHANNEL_ID)

    async def _repost_t2v_starter(self, channel: discord.TextChannel):
        await refresh_starter_message(
            channel=channel,
            bot_user_id=self.bot.user.id if self.bot.user else None,
            content=build_t2v_starter_text(),
            view_factory=lambda: T2VStarterView(channel.id),
            matcher=is_t2v_starter_message,
            scan_limit=15,
        )

    # ---------- locks ----------
    async def _try_begin_global(self) -> bool:
        async with self.global_busy_lock:
            if self.global_busy:
                return False
            self.global_busy = True
            return True

    async def _end_global(self):
        async with self.global_busy_lock:
            self.global_busy = False

    async def _try_lock_user(self, user_id: int) -> bool:
        async with self._active_users_lock:
            if user_id in self._active_users:
                return False
            self._active_users.add(user_id)
            return True

    async def _unlock_user(self, user_id: int):
        async with self._active_users_lock:
            self._active_users.discard(user_id)

    # ---------- quota ----------
    async def get_remaining_info(
        self, guild_id: int, member: discord.Member
    ) -> dict[str, int]:
        tier = get_member_tier(member)
        budget = get_video_budget_for_member(member)
        state = await self.video_quota.peek(guild_id, member.id, budget)
        return {
            "tier": tier,
            "used": int(state["used"]),
            "limit": int(state["limit"]),
            "remaining": int(state["remaining"]),
            "reset_in": int(state["reset_in"]),
            "reset_at": int(state.get("reset_at", 0) or 0),
        }

    # ---------- embeds ----------
    def _progress_embed(
        self, user: discord.abc.User, prompt: str, percent: int,
        elapsed_sec: int, stage_text: str, quota: dict[str, int], model_id: str,
    ) -> discord.Embed:
        display_label = next((spec["label"] for spec in R2V_MODELS.values() if spec["id"] == model_id), get_model_label(model_id))
        return build_progress_embed(
            title=PROGRESS_EMBED_TITLE,
            color=discord.Color.purple(),
            user=user,
            prompt=prompt,
            percent=percent,
            status_lines=[stage_text, f"Elapsed: `{elapsed_sec}s`"],
            quota_name="Quota (24h)",
            quota_state=quota,
            quota_unit="s",
            footer=(f"🎞️ {display_label} "
                    f"• 📺 {_resolution_for_model(model_id)}"),
        )

    def _result_embed(
        self, prompt: str, seconds: int, model_id: str,
        guild_icon_url: Optional[str], note: str = "", resolution_override: Optional[str] = None,
    ) -> discord.Embed:
        embed = discord.Embed(color=discord.Color.dark_magenta(), timestamp=utc_now())

        # Discord limits each embed field value to 1024 characters. Keep a
        # strict margin instead of wrapping the prompt in code fences, whose
        # extra characters previously pushed long prompts over the API limit.
        prompt_value = str(prompt or "")
        if len(prompt_value) > 1000:
            prompt_value = prompt_value[:997] + "..."
        embed.add_field(name="Prompt", value=prompt_value or "No prompt provided.", inline=False)

        if note:
            note_value = str(note)
            if len(note_value) > 1000:
                note_value = note_value[:997] + "..."
            embed.add_field(name="Note", value=note_value, inline=False)

        display_label = next((spec["label"] for spec in R2V_MODELS.values() if spec["id"] == model_id), get_model_label(model_id))
        embed.set_footer(
            text=(f"🎞️ {display_label} "
                  f"• 📺 {resolution_override or _resolution_for_model(model_id)} • ⏱️ {seconds}s"),
            icon_url=guild_icon_url,
        )
        return embed

    async def _send_video_attachment(
        self,
        channel: discord.abc.Messageable,
        *,
        content: str,
        embed: Optional[discord.Embed],
        file_path: Path,
        filename: str,
        allowed_mentions: discord.AllowedMentions,
    ) -> discord.Message:
        """Post a video attachment; retry without its embed if Discord rejects the embed body."""
        try:
            with open(file_path, "rb") as fh:
                return await channel.send(
                    content=content,
                    embed=embed,
                    file=discord.File(fh, filename=filename),
                    allowed_mentions=allowed_mentions,
                )
        except discord.HTTPException as exc:
            # 50035 is Discord's Invalid Form Body response. The file upload
            # was rejected with the message, so reopen it and retry without
            # the optional embed. Other HTTP errors must keep their normal path.
            if embed is None or getattr(exc, "code", None) != 50035:
                raise

            logger.warning(
                "Discord rejected the video result embed (50035); retrying "
                "the attachment without an embed. filename=%s",
                filename,
            )
            with open(file_path, "rb") as fh:
                return await channel.send(
                    content=content,
                    file=discord.File(fh, filename=filename),
                    allowed_mentions=allowed_mentions,
                )

    # ---------- cleanup ----------
    def _is_progress_leak_post(self, msg: discord.Message) -> bool:
        if not self.bot.user or msg.author.id != self.bot.user.id:
            return False
        if not msg.embeds:
            return False
        return (msg.embeds[0].title or "").strip() == PROGRESS_EMBED_TITLE

    async def _cleanup_progress_leaks(
        self, channel: discord.abc.Messageable,
        keep_ids: Optional[set[int]] = None, limit: int = 20,
    ):
        keep_ids = keep_ids or set()
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        async for msg in channel.history(limit=limit):
            if msg.id in keep_ids:
                continue
            if self._is_progress_leak_post(msg):
                with contextlib.suppress(Exception):
                    await msg.delete()

    async def _safe_edit_progress(
        self, message: Optional[discord.Message], embed: discord.Embed
    ):
        if message:
            with contextlib.suppress(Exception):
                await message.edit(embed=embed)

    async def _safe_delete_message(self, message: Optional[discord.Message]):
        if message:
            with contextlib.suppress(Exception):
                await message.delete()

    # ---------- streamed media download ----------
    async def _download_to_file(
        self, url: str, headers: dict[str, str], visited: Optional[set[str]] = None
    ) -> tuple[Optional[Path], Optional[str]]:
        """
        Stream a URL to a temp file. Returns (path, kind) with kind in
        {'video','image'}. Never holds more than one chunk in RAM.
        """
        if not isinstance(url, str) or not url.startswith("http"):
            return None, None
        visited = visited or set()
        if url in visited or len(visited) > 12:
            return None, None
        visited.add(url)

        await self._ensure_session()
        assert self.session is not None
        timeout = aiohttp.ClientTimeout(total=1200, connect=15, sock_read=120)

        for use_auth in (True, False):
            out_path = temp_path("vdl", "bin")
            try:
                req_headers = dict(headers) if use_auth else {}
                async with self.session.get(
                    url, headers=req_headers, timeout=timeout
                ) as resp:
                    if resp.status >= 400:
                        cleanup_temp_files(out_path)
                        continue

                    ctype = (resp.headers.get("content-type") or "").lower()

                    # JSON indirection: small, safe to buffer.
                    if "json" in ctype:
                        body = await resp.read()
                        cleanup_temp_files(out_path)
                        try:
                            nested = json.loads(body.decode("utf-8", errors="ignore"))
                        except Exception:
                            nested = None
                        if nested:
                            for nested_url in extract_urls_from_payload(nested):
                                p, k = await self._download_to_file(
                                    nested_url, headers, visited)
                                if p:
                                    return p, k
                        continue

                    total = 0
                    with open(out_path, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > DOWNLOAD_MAX_BYTES:
                                raise ValueError("download exceeded size cap")
                            fh.write(chunk)

                    if total == 0:
                        cleanup_temp_files(out_path)
                        continue

                    if "video" in ctype or file_looks_like_video(out_path):
                        return out_path, "video"
                    if "image" in ctype or file_looks_like_image(out_path):
                        return out_path, "image"

                    cleanup_temp_files(out_path)
            except Exception as e:
                logger.debug("download failed (%s): %s", url[:80], e)
                cleanup_temp_files(out_path)
                continue

        return None, None

    async def _get_r2v_quote(self, model_id: str, duration: int,
                             resolution: str, aspect_ratio: str) -> float:
        if not VENICE_API_KEY:
            raise RuntimeError("VENICE_API_KEY is missing")
        await self._ensure_session()
        assert self.session is not None
        payload = {"model": model_id, "duration": f"{int(duration)}s",
                   "resolution": resolution}
        if aspect_ratio:
            payload["aspect_ratio"] = aspect_ratio
        url = "https://api.venice.ai/api/v1/video/quote"
        headers = {"Authorization": f"Bearer {VENICE_API_KEY}",
                   "Content-Type": "application/json"}
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with self.session.post(url, headers=headers, json=payload, timeout=timeout) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Venice quote failed ({resp.status}): {sanitize_error_text(body, 350)}")
            data = json.loads(body) if body else {}
            value = data.get("quote") if isinstance(data, dict) else None
            if value is None and isinstance(data, dict) and isinstance(data.get("data"), dict):
                value = data["data"].get("quote")
            amount = float(value)
            if amount < 0:
                raise ValueError("Venice returned a negative quote")
            return amount

    async def _get_venice_balance_snapshot(self) -> dict[str, Any]:
        if not VENICE_API_KEY:
            raise RuntimeError("VENICE_API_KEY is missing")
        await self._ensure_session()
        assert self.session is not None
        url = "https://api.venice.ai/api/v1/api_keys/rate_limits"
        headers = {"Authorization": f"Bearer {VENICE_API_KEY}"}
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with self.session.get(url, headers=headers, timeout=timeout) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Venice balance failed ({resp.status}): {sanitize_error_text(body, 300)}")
            payload = json.loads(body) if body else {}
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        balances = data.get("balances", {}) if isinstance(data, dict) else {}
        def number(key):
            value = balances.get(key)
            try:
                return float(value) if value is not None else None
            except (TypeError, ValueError):
                return None
        diem, usd, bundled = number("DIEM"), number("USD"), number("BUNDLED_CREDITS")
        # DIEM is valued 1:1 with USD for API spend. The endpoint does not
        # expose every intermediate credit bucket, so this is a known-balance
        # subtotal, not a guarantee of total account funds.
        known = sum(v for v in (diem, usd, bundled) if v is not None)
        return {"diem": diem, "usd": usd, "bundled": bundled,
                "known_total_usd": known if any(v is not None for v in (diem, usd, bundled)) else None,
                "access_permitted": data.get("accessPermitted"),
                "next_epoch": data.get("nextEpochBegins")}

    def _r2v_cost_embed(self, model_key: str, duration: int, resolution: str,
                        quote: float, balance: dict[str, Any]) -> discord.Embed:
        spec = R2V_MODELS[model_key]
        embed = discord.Embed(title="💳 R2V Cost Preview", color=discord.Color.blurple())
        embed.add_field(name="Render", value=(f"**{spec['label']}**\n{duration}s · {resolution}"), inline=False)

        # Venice quotes video jobs in USD. DIEM provides $1 of API allowance
        # per DIEM, so the quote has the same numeric DIEM-equivalent value.
        # The actual debit currency still follows Venice's bucket-selection rules.
        embed.add_field(
            name="Estimated cost",
            value=f"**{quote:.4f} DIEM**\n≈ ${quote:.4f} USD",
            inline=True)

        def fmt(value, suffix="USD"):
            return "not reported" if value is None else f"{value:.4f} {suffix}"

        diem = balance.get("diem")
        usd = balance.get("usd")
        bundled = balance.get("bundled")
        embed.add_field(name="Available balance", value=(
            f"**DIEM: {fmt(diem, 'DIEM')}**\n"
            f"USD: {fmt(usd)}\n"
            f"Bundled: {fmt(bundled)}"), inline=True)

        if diem is None:
            diem_projection = "DIEM balance not reported."
        elif diem + 1e-9 >= quote:
            diem_projection = f"Approx. **{diem - quote:.4f} DIEM** remaining, if DIEM is the bucket charged."
        else:
            diem_projection = (
                f"DIEM alone is short by **{quote - diem:.4f} DIEM**.\n"
                "Another credit bucket may cover the full quote; Venice does not split a queued-job charge across buckets.")

        total = balance.get("known_total_usd")
        if total is None:
            overall_projection = "Other available credit totals are unknown."
        elif total + 1e-9 < quote:
            overall_projection = f"Visible balances are short by **{quote - total:.4f} USD-equivalent**."
        else:
            overall_projection = "Visible balance total covers the quote, subject to Venice's per-bucket charging rules."

        embed.add_field(
            name="Projected balance after render",
            value=f"{diem_projection}\n{overall_projection}",
            inline=False)
        permitted = balance.get("access_permitted")
        embed.add_field(name="API access", value=(
            "✅ Currently permitted" if permitted is True else
            "⛔ Currently blocked" if permitted is False else "⚠️ Not reported"), inline=False)
        embed.set_footer(text="Live USD quote shown as its DIEM-equivalent ($1 = 1 DIEM). Actual debit currency follows Venice's bucket rules. Balance is a snapshot; other API users may spend between preview and confirmation.")
        return embed

    # ---------- provider: queue ----------
    async def _queue_render(
        self,
        model_id: str,
        prompt: str,
        seconds: int,
        aspect_value: Optional[str],
        image_variants: Optional[list[dict[str, Any]]] = None,
        resolution_override: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[str], str]:
        """
        Unified queue call. image_variants is None for text-to-video.
        Returns (queue_id, raw_response, error, request_id).
        """
        if not VENICE_VIDEO_QUEUE_URL:
            return None, None, "VENICE_VIDEO_QUEUE_URL is missing.", "noid"
        if not VENICE_API_KEY:
            return None, None, "VENICE_API_KEY is missing.", "noid"

        await self._ensure_session()
        assert self.session is not None

        headers = {
            "Authorization": f"Bearer {VENICE_API_KEY}",
            "Content-Type": "application/json",
        }
        request_id = uuid.uuid4().hex[:8]
        resolution = resolution_override or _resolution_for_model(model_id)

        prompt_limit = next((spec["prompt_limit"] for spec in R2V_MODELS.values() if spec["id"] == model_id), get_model_prompt_limit(model_id))
        base_payload: dict[str, Any] = {
            "model": model_id,
            "prompt": trim(prompt, prompt_limit),
            "resolution": resolution,
            "duration": f"{seconds}s",
        }
        if aspect_value:
            base_payload["aspect_ratio"] = aspect_value

        variants = image_variants if image_variants else [{}]
        timeout = aiohttp.ClientTimeout(total=90, connect=10, sock_read=70)
        last_error = "Queue request failed."
        logger.info("[VID %s] STAGE=queue_begin model=%s resolution=%s duration=%s aspect=%s variants=%d payload_keys=%s prompt_chars=%d",
                    request_id, model_id, resolution, seconds, base_payload.get("aspect_ratio", "-"),
                    len(variants), sorted(set(base_payload).union(*(v.keys() for v in variants))), len(prompt or ""))

        for attempt in range(2):
            for variant_idx, variant in enumerate(variants):
                payload = {**base_payload, **variant}
                try:
                    async with self.session.post(
                        VENICE_VIDEO_QUEUE_URL, headers=headers,
                        json=payload, timeout=timeout,
                    ) as resp:
                        text = await resp.text()
                        logger.info("[VID %s] STAGE=queue_response status=%s body=%s",
                                    request_id, resp.status, sanitize_error_text(text, 1200))
                        logger.info(
                            "[VID %s] queue status=%s try=%s variant=%s model=%s "
                            "res=%s dur=%ss ar=%s",
                            request_id, resp.status, attempt + 1,
                            (next(iter(variant)) if variant else "text"),
                            model_id, resolution, seconds,
                            base_payload.get("aspect_ratio", "-"),
                        )

                        if resp.status in (400, 415, 422):
                            last_error = (f"Queue error ({resp.status}): "
                                          f"{sanitize_error_text(text)}")
                            if variant_idx < len(variants) - 1:
                                continue
                            return None, {"raw": text}, last_error, request_id

                        if resp.status in (401, 403, 404):
                            return (None, {"raw": text},
                                    f"Queue error ({resp.status}): "
                                    f"{sanitize_error_text(text)}", request_id)

                        if resp.status == 429:
                            if "too many failed attempts" in (text or "").lower():
                                return (None, {"raw": text},
                                        f"Provider rate limit: "
                                        f"{sanitize_error_text(text)}", request_id)
                            await asyncio.sleep(
                                _parse_retry_after_seconds(resp.headers, text))
                            continue

                        if resp.status >= 500:
                            last_error = f"Provider error ({resp.status})"
                            await asyncio.sleep(2 + attempt * 2)
                            continue

                        try:
                            data = json.loads(text) if text else {}
                        except Exception:
                            data = {"raw": text}

                        queue_id = _extract_queue_id(data)
                        if queue_id:
                            return queue_id, data, None, request_id
                        last_error = "Queue response did not include queue_id."
                except asyncio.TimeoutError:
                    last_error = "Queue request timed out."
                except Exception as e:
                    last_error = f"Queue request error: {e}"

            await asyncio.sleep(1.2 + attempt)

        return None, None, last_error, request_id

    # ---------- provider: poll ----------
    async def _wait_for_result(
        self,
        model_id: str,
        queue_id: str,
        progress_message: Optional[discord.Message],
        user: discord.abc.User,
        prompt: str,
        quota: dict[str, int],
        queue_download_url: Optional[str] = None,
        request_id: str = "unknown",
        requested_seconds: int = 5,
    ) -> tuple[Optional[Path], Optional[str], Optional[str]]:
        if not VENICE_VIDEO_RETRIEVE_URL:
            return None, None, "VENICE_VIDEO_RETRIEVE_URL is missing."
        if not VENICE_API_KEY:
            return None, None, "VENICE_API_KEY is missing."

        await self._ensure_session()
        assert self.session is not None

        headers = {
            "Authorization": f"Bearer {VENICE_API_KEY}",
            "Content-Type": "application/json",
        }
        started = utc_now()
        hard_deadline = started + timedelta(seconds=VIDEO_HARD_TIMEOUT_SECONDS)
        adaptive_deadline = started + timedelta(
            seconds=_adaptive_budget_for(model_id, requested_seconds))

        # Our own estimate is the baseline for the progress bar. The provider
        # average is only blended in when it looks plausible.
        own_estimate_ms = estimate_render_seconds(model_id, requested_seconds) * 1000
        poll_interval = _poll_interval_for(model_id, requested_seconds)

        logger.info("[VID %s] polling every %.1fs, estimate %.0fs",
                    request_id, poll_interval, own_estimate_ms / 1000)

        consecutive_5xx = 0
        total_5xx = 0
        first_5xx_at = None
        finalize_attempts = 0
        last_percent = 8

        timeout = aiohttp.ClientTimeout(total=180, connect=15, sock_read=120)

        while True:
            if utc_now() >= hard_deadline or utc_now() >= adaptive_deadline:
                break

            await asyncio.sleep(poll_interval)
            elapsed_sec = int((utc_now() - started).total_seconds())

            try:
                async with self.session.post(
                    VENICE_VIDEO_RETRIEVE_URL, headers=headers,
                    json={"model": model_id, "queue_id": queue_id}, timeout=timeout,
                ) as response:
                    ctype = (response.headers.get("content-type") or "").lower()
                    logger.info("[VID %s] STAGE=poll_response status=%s content_type=%s elapsed=%ss",
                                request_id, response.status, ctype or "unknown", elapsed_sec)

                    if response.status == 429:
                        t429 = await response.text()
                        await asyncio.sleep(
                            _parse_retry_after_seconds(response.headers, t429))
                        continue

                    if response.status >= 400:
                        error_body = await response.text()
                        logger.error(
                            "[VID %s] STAGE=poll_http_error status=%s "
                            "elapsed=%ss url=%s queue_id=%s model=%s body=%s",
                            request_id, response.status, elapsed_sec,
                            VENICE_VIDEO_RETRIEVE_URL, queue_id, model_id,
                            sanitize_error_text(error_body, 1800),
                        )

                        # A 4xx response means the retrieve request itself was
                        # rejected. Retrying the identical request every few
                        # seconds cannot fix it, so stop and expose the
                        # provider's explanation instead of silently polling
                        # until the render deadline.
                        if response.status == 400:
                            detail = sanitize_error_text(error_body, 500)
                            return None, None, (
                                "Retrieve request rejected (400)"
                                + (f": {detail}" if detail else
                                   ". Check retrieve URL and request format.")
                            )
                        if response.status >= 500:
                            total_5xx += 1
                            consecutive_5xx += 1
                            if first_5xx_at is None:
                                first_5xx_at = utc_now()

                            p = max(last_percent, 12)
                            await self._safe_edit_progress(
                                progress_message,
                                self._progress_embed(
                                    user, prompt, p, elapsed_sec,
                                    f"Provider error {response.status} "
                                    f"(retry {total_5xx})...",
                                    quota, model_id),
                            )
                            last_percent = p

                            too_many = consecutive_5xx >= VIDEO_MAX_CONSECUTIVE_5XX
                            too_long = first_5xx_at and (
                                (utc_now() - first_5xx_at).total_seconds()
                                >= VIDEO_5XX_WINDOW_SECONDS)
                            if too_many or too_long:
                                return None, None, "Provider unavailable (repeated 5xx)."
                            continue

                        consecutive_5xx, first_5xx_at = 0, None
                        if response.status in (401, 403):
                            return None, None, (
                                "API authentication failed "
                                f"({response.status}): "
                                f"{sanitize_error_text(error_body, 300)}"
                            )
                        if response.status == 404:
                            return None, None, (
                                "Retrieve endpoint not found (404): "
                                f"{sanitize_error_text(error_body, 300)}"
                            )
                        if response.status == 422:
                            return None, None, (
                                "Retrieve request rejected (422): "
                                f"{sanitize_error_text(error_body, 300)}"
                            )
                        continue

                    consecutive_5xx, first_5xx_at = 0, None

                    # Direct binary body -> stream straight to disk.
                    if "video" in ctype or "image" in ctype:
                        out_path = temp_path("vdl", "bin")
                        total = 0
                        try:
                            with open(out_path, "wb") as fh:
                                async for chunk in response.content.iter_chunked(
                                        DOWNLOAD_CHUNK):
                                    if not chunk:
                                        continue
                                    total += len(chunk)
                                    if total > DOWNLOAD_MAX_BYTES:
                                        raise ValueError("stream exceeded cap")
                                    fh.write(chunk)
                        except Exception:
                            cleanup_temp_files(out_path)
                            continue

                        if file_looks_like_video(out_path):
                            return out_path, "video", None
                        if file_looks_like_image(out_path):
                            return out_path, "image", None
                        cleanup_temp_files(out_path)
                        continue

                    raw = await response.text()
                    try:
                        data = json.loads(raw) if raw else {}
                    except Exception:
                        continue

                    status = str(data.get("status", "")).lower()
                    logger.info("[VID %s] STAGE=provider_status status=%s elapsed=%ss response_keys=%s",
                                request_id, status or "missing", elapsed_sec,
                                sorted(data.keys()) if isinstance(data, dict) else "non-dict")
                    avg_ms = safe_int(data.get("average_execution_time", 0), 0)
                    exec_ms = safe_int(data.get("execution_duration", 0), 0)
                    if exec_ms <= 0:
                        exec_ms = elapsed_sec * 1000

                    if status in {"failed", "error", "cancelled", "canceled"}:
                        err = data.get("error")
                        msg = (err.get("message") if isinstance(err, dict)
                               else err if isinstance(err, str)
                               else data.get("message"))
                        return None, None, (
                            f"Rendering aborted: "
                            f"{sanitize_error_text(str(msg or 'unknown'))}")

                    if status == "completed":
                        candidate_urls: list[str] = []
                        if (isinstance(queue_download_url, str)
                                and queue_download_url.startswith("http")):
                            candidate_urls.append(queue_download_url)
                        candidate_urls.extend(extract_urls_from_payload(data))
                        candidate_urls = list(dict.fromkeys(candidate_urls))

                        for media_url in candidate_urls:
                            path, kind = await self._download_to_file(media_url, headers)
                            if path:
                                return path, kind, None

                        finalize_attempts += 1
                        p = max(last_percent, 98)
                        await self._safe_edit_progress(
                            progress_message,
                            self._progress_embed(
                                user, prompt, p, elapsed_sec,
                                "Finalizing file delivery...", quota, model_id),
                        )
                        last_percent = p

                        if finalize_attempts >= 25:
                            return None, None, (
                                "Rendering finished, but no file was returned.")
                        continue

                    # Progress. The old code used max(avg_ms, 120000) as the
                    # denominator, which pinned fast models near 20%: a 25s
                    # MiniMax render divided by 120s can never climb higher.
                    if 5000 < avg_ms < own_estimate_ms * 3:
                        target_ms = (avg_ms + own_estimate_ms) // 2
                    else:
                        target_ms = own_estimate_ms
                    target_ms = max(target_ms, 15000)

                    # Stretch the estimate if the render outlives it, so the
                    # bar keeps creeping instead of sticking at the cap.
                    if exec_ms > target_ms:
                        own_estimate_ms = int(exec_ms * 1.25)
                        target_ms = own_estimate_ms

                        # A slower-than-expected render also needs more budget.
                        stretched = started + timedelta(
                            seconds=int(own_estimate_ms / 1000) + 120)
                        if stretched > adaptive_deadline:
                            adaptive_deadline = min(stretched, hard_deadline)

                    percent = min(97, max(8, int((exec_ms / target_ms) * 100)))
                    percent = max(percent, last_percent)

                    if percent != last_percent:
                        await self._safe_edit_progress(
                            progress_message,
                            self._progress_embed(
                                user, prompt, percent, elapsed_sec,
                                "Rendering...", quota, model_id),
                        )
                        last_percent = percent

            except asyncio.TimeoutError:
                logger.warning("[VID %s] STAGE=poll_timeout elapsed=%ss", request_id, elapsed_sec)
                continue
            except Exception:
                logger.exception("[VID %s] STAGE=poll_exception elapsed=%ss", request_id, elapsed_sec)
                continue

        logger.error("[VID %s] STAGE=poll_deadline queue_id=%s elapsed=%.1fs",
                     request_id, queue_id, (utc_now() - started).total_seconds())
        return None, None, "Generation timed out."

    # ---------- shared render core ----------
    async def _run_render(
        self,
        interaction: discord.Interaction,
        model_id: str,
        prompt: str,
        seconds: int,
        aspect_value: Optional[str],
        target_channel: discord.abc.Messageable,
        image_variants: Optional[list[dict[str, Any]]],
        kind: str,
        resolution_override: Optional[str] = None,
    ) -> bool:
        """Locking, quota, queue, poll, compress and post. Used by both modes."""
        if not await self._try_lock_user(interaction.user.id):
            await send_ephemeral(
                interaction, "⏳ You already have a render running. Please wait.")
            return False

        member = interaction.user
        tier = get_member_tier(member)
        budget = get_video_budget_for_member(member)

        if budget <= 0:
            await send_video_role_locked(interaction)
            await self._unlock_user(interaction.user.id)
            return False

        ok_q, state_q, token = await self.video_quota.reserve(
            interaction.guild.id, interaction.user.id, budget, seconds)
        if not ok_q:
            await send_ephemeral(interaction, build_video_quota_text(tier, state_q))
            await self._unlock_user(interaction.user.id)
            return False

        if not await self._try_begin_global():
            await self.video_quota.rollback(token)
            await send_ephemeral(
                interaction, "⏳ Another render is currently running. Please wait.")
            await self._unlock_user(interaction.user.id)
            return False

        progress_message: Optional[discord.Message] = None
        quota_success = False
        keep_ids: set[int] = set()
        media_path: Optional[Path] = None
        upload_path: Optional[Path] = None
        split_parts: list[Path] = []

        if isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            await self._cleanup_progress_leaks(target_channel, keep_ids=set(), limit=20)

        try:
            logger.info("[VID] STAGE=render_orchestration_begin user=%s model=%s seconds=%s image_variants=%d resolution=%s",
                        interaction.user.id, model_id, seconds, len(image_variants or []), resolution_override or "default")
            log_memory_usage("render-start")

            progress_message = await target_channel.send(
                embed=self._progress_embed(
                    interaction.user, prompt, 5, 0,
                    "Sending queue request...", state_q, model_id)
            )
            keep_ids.add(progress_message.id)
            logger.info("[VID] STAGE=progress_message_sent message_id=%s channel_id=%s",
                        progress_message.id, getattr(target_channel, "id", None))

            queue_id, queue_response, queue_error, request_id = await self._queue_render(
                model_id=model_id, prompt=prompt, seconds=seconds,
                aspect_value=aspect_value, image_variants=image_variants,
                resolution_override=resolution_override,
            )
            if not queue_id:
                logger.error("[VID %s] STAGE=queue_failed error=%s", request_id, sanitize_error_text(queue_error or "unknown", 1000))
                await send_ephemeral(
                    interaction,
                    f"❌ Render failed: "
                    f"{sanitize_error_text(queue_error or 'Queue failed.')}")
                return False

            queue_download_url = None
            if isinstance(queue_response, dict):
                qdu = queue_response.get("download_url")
                if isinstance(qdu, str):
                    queue_download_url = qdu

            logger.info("[VID %s] STAGE=queue_accepted queue_id=%s", request_id, queue_id)
            await self._safe_edit_progress(
                progress_message,
                self._progress_embed(
                    interaction.user, prompt, 8, 1,
                    "Queue accepted. Rendering started.", state_q, model_id),
            )

            media_path, media_type, error_message = await self._wait_for_result(
                model_id=model_id, queue_id=queue_id,
                progress_message=progress_message, user=interaction.user,
                prompt=prompt, quota=state_q,
                queue_download_url=queue_download_url,
                request_id=request_id, requested_seconds=seconds,
            )

            if not media_path:
                logger.error("[VID %s] STAGE=result_missing error=%s", request_id, sanitize_error_text(error_message or "unknown", 1000))
                await send_ephemeral(
                    interaction,
                    f"❌ Render failed: "
                    f"{sanitize_error_text(error_message or 'Unknown error')}")
                return False
            if media_type != "video":
                await send_ephemeral(interaction, "❌ Provider returned non-video output.")
                return False

            logger.info("[VID %s] STAGE=result_downloaded path=%s media_type=%s bytes=%s",
                        request_id, media_path.name, media_type, file_size(media_path))
            log_memory_usage("download-done")

            guild = getattr(target_channel, "guild", None)
            guild_icon_url = guild.icon.url if (guild and guild.icon) else None
            upload_limit = channel_upload_limit_bytes(target_channel)
            raw_size = file_size(media_path)
            # Unique, sortable attachment name; UTC keeps it consistent on Railway.
            output_stamp = utc_now().strftime("%Y-%m-%d_%H-%M-%S-%f")
            output_basename = f"AI-Video_{output_stamp}"
            note = ""
            upload_path = media_path

            if raw_size > upload_limit:
                # Leave headroom for Discord request overhead. File bytes are
                # copied unchanged: no transcoding, compression, or remuxing.
                part_size = max(1024 *  1024, upload_limit - 512 * 1024)
                await self._safe_edit_progress(
                    progress_message,
                    self._progress_embed(
                        interaction.user, prompt, 99, 0,
                        f"Splitting original video into upload parts "
                        f"({human_bytes(part_size)} each, lossless)...",
                        state_q, model_id),
                )
                split_parts = await asyncio.to_thread(
                    _split_file_for_total_commander, media_path, part_size)

                total_parts = len(split_parts)
                note = (
                    f"📦 Original video split into **{total_parts} parts** "
                    f"without re-encoding. Download every attachment, keep all "
                    f"parts in the same folder, then select `{output_basename}.mp4.001` "
                    f"in Total Commander and choose **Files → Combine files**."
                )
                logger.info(
                    "[VID %s] STAGE=video_split_done original_bytes=%s "
                    "part_size=%s parts=%s",
                    request_id, raw_size, part_size, total_parts,
                )

                video_post = None
                for part_index, part_path in enumerate(split_parts, start=1):
                    part_filename = f"{output_basename}.mp4.{part_index:03d}"
                    part_bytes = file_size(part_path)
                    logger.info(
                        "[VID %s] STAGE=discord_upload_part_begin "
                        "part=%s/%s bytes=%s filename=%s limit=%s",
                        request_id, part_index, total_parts, part_bytes,
                        part_filename, upload_limit,
                    )
                    part_content = (
                        f"{SERVER_ANIM_ICON} 🎬 **Video parts** • "
                        f"{interaction.user.mention} • "
                        f"Part **{part_index}/{total_parts}**"
                    )
                    first_part = part_index == 1
                    part_post = await self._send_video_attachment(
                        target_channel,
                        content=part_content,
                        embed=(self._result_embed(
                            prompt, seconds, model_id, guild_icon_url,
                            note, resolution_override) if first_part else None),
                        file_path=part_path,
                        filename=part_filename,
                        allowed_mentions=discord.AllowedMentions(
                            users=True, roles=False, everyone=False),
                    )
                    keep_ids.add(part_post.id)
                    if video_post is None:
                        video_post = part_post
                    logger.info(
                        "[VID %s] STAGE=discord_upload_part_done "
                        "part=%s/%s message_id=%s",
                        request_id, part_index, total_parts, part_post.id,
                    )

                if video_post is None:
                    raise RuntimeError("Video split produced no upload parts.")

            else:
                logger.info(
                    "[VID %s] STAGE=discord_upload_begin bytes=%s upload_limit=%s",
                    request_id, raw_size, upload_limit,
                )
                video_post = await self._send_video_attachment(
                    target_channel,
                    content=(f"{SERVER_ANIM_ICON} 🎬 **Video** • "
                             f"{interaction.user.mention} • ▶ **CLICK TO PLAY**"),
                    embed=self._result_embed(
                        prompt, seconds, model_id, guild_icon_url,
                        note, resolution_override),
                    file_path=upload_path,
                    filename=f"{output_basename}.mp4",
                    allowed_mentions=discord.AllowedMentions(
                        users=True, roles=False, everyone=False),
                )
                keep_ids.add(video_post.id)
                logger.info(
                    "[VID %s] STAGE=discord_upload_done message_id=%s",
                    request_id, video_post.id,
                )

            quota_success = True
            info = await self.get_remaining_info(interaction.guild.id, interaction.user)
            await send_ephemeral(
                interaction,
                build_generation_success_text(
                    info, kind=kind, unit="s", quota_label="Remaining today"),
            )
            log_memory_usage("render-done")
            return True

        except discord.Forbidden:
            await send_ephemeral(
                interaction, "❌ Missing Discord permissions to post video.")
            return False
        except Exception as e:
            logger.exception("render failed: %s", e)
            await send_ephemeral(
                interaction, f"❌ Render failed: {sanitize_error_text(str(e))}")
            return False
        finally:
            if not quota_success:
                await self.video_quota.rollback(token)

            cleanup_temp_files(media_path)
            if upload_path and upload_path != media_path:
                cleanup_temp_files(upload_path)
            for part_path in split_parts:
                cleanup_temp_files(part_path)

            await self._safe_delete_message(progress_message)
            await self._end_global()
            await self._unlock_user(interaction.user.id)

            if isinstance(target_channel, (discord.TextChannel, discord.Thread)):
                await self._cleanup_progress_leaks(
                    target_channel, keep_ids=keep_ids, limit=25)
                with contextlib.suppress(Exception):
                    await repost_starter_for_channel(target_channel)

            asyncio.create_task(self._cleanup_user_ephemerals_delayed(interaction))

    # ---------- public: image to video ----------
    async def animate_image_to_video(
        self,
        interaction: discord.Interaction,
        image_url: str,
        image_bytes: Optional[bytes],
        prompt: str,
        aspect: str,
        seconds: int,
        target_channel: discord.abc.Messageable,
        model_id: Optional[str] = None,
    ) -> bool:
        if not VENICE_API_KEY:
            await send_ephemeral(interaction, "❌ VENICE_API_KEY is missing.")
            return False
        if not VENICE_VIDEO_QUEUE_URL or not VENICE_VIDEO_RETRIEVE_URL:
            await send_ephemeral(interaction, "❌ Video API endpoints missing in .env.")
            return False
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_ephemeral(interaction, "❌ This action is server-only.")
            return False
        if not has_video_access(interaction.user):
            await send_video_role_locked(interaction)
            return False
        if seconds <= 0:
            await send_ephemeral(interaction, "❌ Invalid duration.")
            return False
        if seconds > MAX_VIDEO_RENDER_SECONDS:
            await send_ephemeral(
                interaction,
                f"❌ Max duration per render is {MAX_VIDEO_RENDER_SECONDS} seconds.")
            return False

        effective_model_id = (model_id or VENICE_VIDEO_I2V_MODEL_DEFAULT).strip()
        if not effective_model_id:
            await send_ephemeral(interaction, "❌ No video model configured.")
            return False

        if not is_known_video_model(effective_model_id):
            available = ", ".join(get_model_label(m) for m in VIDEO_MODEL_PROFILES)
            await send_ephemeral(
                interaction,
                f"❌ Unknown video model `{effective_model_id}`.\nAvailable: {available}")
            return False

        model_durations = get_model_durations(effective_model_id)
        if seconds not in model_durations:
            allowed = ", ".join(f"{s}s" for s in model_durations)
            await send_ephemeral(
                interaction, f"❌ Allowed durations for this model: {allowed}.")
            return False

        has_url = bool(image_url and image_url.startswith("http"))
        has_bytes = bool(image_bytes and looks_like_image(image_bytes))
        if not has_url and not has_bytes:
            await send_ephemeral(interaction, "❌ No valid source image.")
            return False

        size_error = check_source_image_for_model(effective_model_id, image_bytes)
        if size_error:
            await send_ephemeral(interaction, f"❌ {size_error}")
            return False

        # Canonical field is 'image_url' (accepts http and data URLs).
        image_variants: list[dict[str, Any]] = []
        if has_url:
            image_variants.append({"image_url": image_url})
        if has_bytes:
            prepared = prepare_source_image_for_upload(
                image_bytes,
                min_short_side=get_model_min_short_side(effective_model_id),
            )
            if prepared and looks_like_image(prepared):
                image_variants.append({"image_url": bytes_to_data_url(prepared)})

        if not image_variants:
            await send_ephemeral(interaction, "❌ No usable source image.")
            return False

        return await self._run_render(
            interaction=interaction,
            model_id=effective_model_id,
            prompt=prompt,
            seconds=seconds,
            aspect_value=resolve_video_aspect_ratio(effective_model_id, aspect),
            target_channel=target_channel,
            image_variants=image_variants,
            kind="video",
        )

    # ---------- public: text to video ----------
    async def text_to_video(
        self,
        interaction: discord.Interaction,
        prompt: str,
        aspect: str,
        seconds: int,
        target_channel: discord.abc.Messageable,
        model_id: str,
    ) -> bool:
        if not VENICE_API_KEY:
            await send_ephemeral(interaction, "❌ VENICE_API_KEY is missing.")
            return False
        if not VENICE_VIDEO_QUEUE_URL or not VENICE_VIDEO_RETRIEVE_URL:
            await send_ephemeral(interaction, "❌ Video API endpoints missing in .env.")
            return False
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_ephemeral(interaction, "❌ This action is server-only.")
            return False
        if not has_video_access(interaction.user):
            await send_video_role_locked(interaction)
            return False

        model_id = (model_id or "").strip()
        if not is_known_t2v_model(model_id):
            available = ", ".join(
                p["button_label"] for p in TEXT_VIDEO_MODEL_PROFILES.values())
            await send_ephemeral(
                interaction,
                f"❌ Unknown text-to-video model.\nAvailable: {available}")
            return False

        profile = get_t2v_profile(model_id)
        if seconds <= 0 or seconds > MAX_VIDEO_RENDER_SECONDS:
            await send_ephemeral(
                interaction,
                f"❌ Max duration per render is {MAX_VIDEO_RENDER_SECONDS} seconds.")
            return False
        if seconds not in profile["durations"]:
            allowed = ", ".join(f"{s}s" for s in profile["durations"])
            await send_ephemeral(
                interaction, f"❌ Allowed durations for this model: {allowed}.")
            return False

        prompt = (prompt or "").strip()
        if not prompt:
            await send_ephemeral(interaction, "❌ Prompt is empty.")
            return False

        return await self._run_render(
            interaction=interaction,
            model_id=model_id,
            prompt=prompt,
            seconds=seconds,
            aspect_value=resolve_t2v_aspect_ratio(model_id, aspect),
            target_channel=target_channel,
            image_variants=None,
            kind="text_video",
        )

    # ---------- MiniMax H3 Chili: reference-to-video only ----------
    @staticmethod
    def _minimax_audio_data_url(binary: bytes, mime: str) -> str:
        encoded = base64.b64encode(binary).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    @staticmethod
    def _minimax_attachment_mime(attachment: discord.Attachment) -> str:
        if attachment.content_type:
            return attachment.content_type.split(";", 1)[0].strip().lower()
        guessed, _ = mimetypes.guess_type(attachment.filename)
        return (guessed or "application/octet-stream").lower()

    @staticmethod
    def _minimax_image_mime(binary: bytes) -> Optional[str]:
        if binary.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if binary.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if binary[:4] == b"RIFF" and binary[8:12] == b"WEBP":
            return "image/webp"
        if binary.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        return None

    @staticmethod
    def _normalize_reference_image(binary: bytes) -> bytes:
        """Strictly decode and re-encode a complete reference as baseline JPEG.

        Truncated-image recovery is deliberately disabled: Pillow's permissive
        mode can fill missing scan data with a flat gray/black area and still
        return a seemingly valid JPEG. A reference is only marked ready after
        both the source and the normalized JPEG have been fully decoded.
        """
        if PILImage is None:
            raise RuntimeError("Pillow is required to validate and normalize R2V reference images.")
        if not binary:
            raise ValueError("The downloaded image is empty.")

        try:
            # First pass checks the container/stream integrity without accepting
            # partially decoded pixel data.
            with PILImage.open(io.BytesIO(binary)) as probe:
                probe.verify()

            # verify() invalidates the image object, so reopen and fully decode.
            with PILImage.open(io.BytesIO(binary)) as source:
                source.seek(0)
                source.load()
                image = PILImageOps.exif_transpose(source) if PILImageOps else source.copy()
                if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    background = PILImage.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=92, optimize=True, progressive=False)
                normalized = output.getvalue()

            if not normalized.startswith(b"\xff\xd8\xff"):
                raise ValueError("JPEG encoder returned an invalid image.")

            # Final round-trip validation catches encoder/output corruption too.
            with PILImage.open(io.BytesIO(normalized)) as check:
                check.load()
                if check.format != "JPEG" or check.width < 1 or check.height < 1:
                    raise ValueError("Normalized JPEG failed its full decode check.")
            return normalized
        except Exception as exc:
            raise ValueError(f"Reference image is incomplete, corrupted or unsupported: {exc}") from exc


    # ---------- reference-to-image ----------
    def _prune_r2i_prepared_sessions(self):
        now = asyncio.get_running_loop().time()
        expired = [
            token for token, session in self._r2i_prepared_sessions.items()
            if now - session["created_at"] > self._r2i_prepared_session_ttl
        ]
        for token in expired:
            self._r2i_prepared_sessions.pop(token, None)
        while len(self._r2i_prepared_sessions) > 20:
            oldest = min(
                self._r2i_prepared_sessions,
                key=lambda key: self._r2i_prepared_sessions[key]["created_at"],
            )
            self._r2i_prepared_sessions.pop(oldest, None)

    def _prepare_r2i_image_session(self, selected_images, model_key, owner_id, guild_id):
        """Validate and cache the ordered R2I reference URLs without downloading them."""
        self._prune_r2i_prepared_sessions()
        prepared = []
        for index, item in enumerate(selected_images, 1):
            url = str(item.get("source_url") or "").strip()
            parsed = urlparse(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password):
                raise ValueError(f"Image {index} does not have a valid public HTTP(S) URL.")
            prepared.append({
                "label": str(item.get("name") or f"Image {index}"),
                "image_id": item.get("image_id"),
                "source_url": url,
                "width": item.get("width"),
                "height": item.get("height"),
            })
        token = uuid.uuid4().hex
        self._r2i_prepared_sessions[token] = {
            "owner_id": int(owner_id),
            "guild_id": int(guild_id),
            "model_key": model_key,
            "created_at": asyncio.get_running_loop().time(),
            "images": prepared,
        }
        self._prune_r2i_prepared_sessions()
        logger.info("[R2I] STAGE=pre_form_prepare_done user=%s model=%s images=%d token=%s",
                    owner_id, model_key, len(prepared), token[:8])
        return token

    def _peek_r2i_prepared_session(self, token, owner_id, model_key):
        self._prune_r2i_prepared_sessions()
        session = self._r2i_prepared_sessions.get(token)
        if (not session or session["owner_id"] != int(owner_id)
                or session["model_key"] != model_key):
            return None
        return session

    async def _get_r2i_model_profile(self, model_key: str) -> dict[str, Any]:
        """Resolve the selected edit model against Venice's live inpaint catalog."""
        if model_key not in R2I_MODELS:
            raise ValueError("Unknown R2I model selection.")
        if not VENICE_API_KEY:
            raise RuntimeError("VENICE_API_KEY is missing.")

        await self._ensure_session()
        assert self.session is not None
        url = "https://api.venice.ai/api/v1/models?type=inpaint"
        headers = {"Authorization": f"Bearer {VENICE_API_KEY}"}
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with self.session.get(url, headers=headers, timeout=timeout) as response:
            body = await response.text()
            if response.status != 200:
                raise RuntimeError(
                    f"Venice model catalog failed ({response.status}): "
                    f"{sanitize_error_text(body, 300)}"
                )
            try:
                payload = json.loads(body) if body else {}
            except Exception as exc:
                raise RuntimeError("Venice returned invalid JSON for its image-edit model catalog.") from exc

        entries = payload.get("data", []) if isinstance(payload, dict) else []
        if isinstance(entries, dict):
            entries = entries.get("data", []) or entries.get("models", [])
        if not isinstance(entries, list):
            raise RuntimeError("Venice returned an unexpected image-edit model catalog.")

        wanted_id = R2I_MODELS[model_key]["edit_model_id"]
        entry = next(
            (item for item in entries if isinstance(item, dict) and item.get("id") == wanted_id),
            None,
        )
        if entry is None:
            raise RuntimeError(
                f"Venice does not currently list the required edit model `{wanted_id}`."
            )

        model_spec = entry.get("model_spec") or entry.get("modelSpec") or {}
        if not isinstance(model_spec, dict):
            model_spec = {}
        constraints = model_spec.get("constraints") or entry.get("constraints") or {}
        if not isinstance(constraints, dict):
            constraints = {}

        def values(*keys):
            for key in keys:
                value = constraints.get(key)
                if value is None:
                    value = model_spec.get(key)
                if value is None:
                    value = entry.get(key)
                if isinstance(value, list):
                    return [str(item) for item in value]
            return []

        combine_images = constraints.get(
            "combineImages", model_spec.get("combineImages", entry.get("combineImages", True))
        )
        max_input_images = constraints.get(
            "maxInputImages", model_spec.get("maxInputImages", entry.get("maxInputImages"))
        )
        if combine_images is False:
            max_input_images = 1
        elif max_input_images is None:
            max_input_images = 3
        try:
            max_input_images = max(1, int(max_input_images))
        except (TypeError, ValueError):
            max_input_images = 1

        prompt_limit = (
            constraints.get("promptCharacterLimit")
            or model_spec.get("promptCharacterLimit")
            or entry.get("promptCharacterLimit")
            or 10000
        )
        try:
            prompt_limit = max(1, int(prompt_limit))
        except (TypeError, ValueError):
            prompt_limit = 10000

        return {
            "id": wanted_id,
            "label": R2I_MODELS[model_key]["label"],
            "aspect_ratios": values("aspectRatios", "aspect_ratios"),
            "resolutions": values("resolutions"),
            "qualities": values("qualities"),
            "default_resolution": (
                constraints.get("defaultResolution")
                or model_spec.get("defaultResolution")
                or entry.get("defaultResolution")
            ),
            "default_quality": (
                constraints.get("defaultQuality")
                or model_spec.get("defaultQuality")
                or entry.get("defaultQuality")
            ),
            "max_input_images": max_input_images,
            "prompt_limit": prompt_limit,
            "combine_images": bool(combine_images),
        }

    @staticmethod
    def _r2i_choose_resolution(profile: dict[str, Any], dimensions: Optional[tuple[int, int]]) -> Optional[str]:
        supported = [value.upper() for value in profile.get("resolutions", [])]
        supported = [value for value in supported if value in {"1K", "2K", "4K"}]
        if not supported:
            return None
        if dimensions:
            longest = max(dimensions)
            desired = "1K" if longest <= 1536 else "2K" if longest <= 3072 else "4K"
        else:
            desired = str(profile.get("default_resolution") or "1K").upper()
        rank = {"1K": 1, "2K": 2, "4K": 3}
        supported = sorted(set(supported), key=lambda item: rank[item])
        target_rank = rank.get(desired, 1)
        candidates = [value for value in supported if rank[value] >= target_rank]
        return candidates[0] if candidates else supported[-1]

    @staticmethod
    def _r2i_choose_aspect(profile: dict[str, Any], dimensions: Optional[tuple[int, int]]) -> Optional[str]:
        supported = profile.get("aspect_ratios") or []
        if "auto" in supported:
            return "auto"
        if not supported:
            return None
        if not dimensions or not dimensions[1]:
            return supported[0]
        actual = dimensions[0] / dimensions[1]
        candidates = []
        for ratio in supported:
            try:
                left, right = str(ratio).split(":", 1)
                numeric = float(left) / float(right)
                candidates.append((abs(math.log(max(numeric, 1e-6) / max(actual, 1e-6))), str(ratio)))
            except (TypeError, ValueError, ZeroDivisionError):
                continue
        return min(candidates, key=lambda item: item[0])[1] if candidates else supported[0]

    @app_commands.command(
        name="r2i",
        description="Create an image using multiple references from your R2V image library.",
    )
    @app_commands.describe(model="Choose the reference-to-image edit model.")
    @app_commands.choices(model=R2I_MODEL_CHOICES)
    async def r2i(
        self, interaction: discord.Interaction, model: app_commands.Choice[str],
    ):
        # Acknowledge the slash command before doing even lightweight setup.
        # Discord requires the initial response within ~3 seconds; doing this
        # first avoids spending that window on validation or other callbacks.
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.NotFound:
            # The interaction token has already expired (often because the event
            # loop was delayed before this callback could run). There is no valid
            # response channel left, so log it cleanly instead of raising a
            # noisy CommandInvokeError.
            logger.warning(
                "[R2I] STAGE=interaction_expired user=%s model=%s interaction_id=%s",
                getattr(interaction.user, "id", "unknown"),
                getattr(model, "value", "unknown"),
                getattr(interaction, "id", "unknown"),
            )
            return
        except discord.HTTPException:
            logger.exception(
                "[R2I] STAGE=interaction_defer_failed user=%s model=%s interaction_id=%s",
                getattr(interaction.user, "id", "unknown"),
                getattr(model, "value", "unknown"),
                getattr(interaction, "id", "unknown"),
            )
            return

        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "❌ `/r2i` can only be used inside the server.", ephemeral=True
            )
            return
        if not has_video_access(interaction.user):
            await interaction.followup.send(
                "❌ You don't have access to R2I. A video-access role is required.",
                ephemeral=True,
            )
            return
        if not VENICE_API_KEY:
            await interaction.followup.send(
                "❌ `VENICE_API_KEY` is missing.", ephemeral=True
            )
            return

        try:
            profile = await self._get_r2i_model_profile(model.value)
            images = await self.r2v_projects.list_library_images(
                interaction.guild.id, interaction.user.id
            )
        except Exception as exc:
            logger.exception("[R2I] Model/library setup failed for user=%s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not prepare R2I: {sanitize_error_text(str(exc), 400)}",
                ephemeral=True,
            )
            return

        if not images:
            await interaction.followup.send(
                "Your shared reference image library is empty. Add images with `/r2v_image_add`.",
                ephemeral=True,
            )
            return

        max_images = min(R2I_MAX_REFERENCES, int(profile["max_input_images"]))
        if max_images < R2I_MAX_REFERENCES:
            intro = (
                f"Venice currently allows **{max_images}** references for this model. "
                "The selection limit has been adjusted automatically.\n\n"
            )
        else:
            intro = ""
        view = R2IImageSelectionView(
            cog=self,
            owner_id=interaction.user.id,
            guild_id=interaction.guild.id,
            model_key=model.value,
            profile=profile,
            images=images,
        )
        await interaction.followup.send(
            intro + view._summary() + "\n\nSelect the references for this image:",
            ephemeral=True,
            view=view,
        )

    async def _process_r2i_submission(
        self,
        *,
        interaction: discord.Interaction,
        model_key: str,
        profile: dict[str, Any],
        prompt: str,
        selected_images: list[dict[str, Any]],
        resolution_override: Optional[str] = None,
        aspect_override: Optional[str] = None,
    ):
        trace_id = uuid.uuid4().hex[:8]
        prompt = (prompt or "").strip()
        urls = [str(item.get("source_url") or "").strip() for item in selected_images]
        if not prompt:
            await interaction.followup.send("❌ Please enter an image prompt.", ephemeral=True)
            return
        if len(prompt) > int(profile.get("prompt_limit") or 10000):
            await interaction.followup.send(
                f"❌ Prompt exceeds this model's {profile['prompt_limit']:,}-character limit.",
                ephemeral=True,
            )
            return
        if not urls or len(urls) > min(R2I_MAX_REFERENCES, int(profile.get("max_input_images") or 1)):
            await interaction.followup.send("❌ The selected reference count is not supported.", ephemeral=True)
            return
        for url in urls:
            parsed = urlparse(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password):
                await interaction.followup.send(
                    "❌ One of the saved references has an invalid public image URL.",
                    ephemeral=True,
                )
                return

        # Match the working R2V reference path: pass public library URLs to
        # Venice instead of downloading them through the bot. This avoids
        # Imgur rate limits on Railway. Venice /image/multi-edit accepts an
        # application/json body with an ordered images[] URL array.
        first_image = selected_images[0]
        try:
            raw_width = first_image.get("width")
            raw_height = first_image.get("height")
            dimensions = (int(raw_width), int(raw_height)) if raw_width and raw_height else None
            if dimensions and (dimensions[0] < 64 or dimensions[1] < 64
                               or dimensions[0] * dimensions[1] < 65536):
                raise ValueError("The first reference image is too small for Venice.")
        except (TypeError, ValueError) as exc:
            await interaction.followup.send(
                f"❌ Could not read the first reference image dimensions: {sanitize_error_text(str(exc), 250)}",
                ephemeral=True,
            )
            return

        resolution = (
            str(resolution_override).upper()
            if resolution_override and str(resolution_override).lower() != "auto"
            else self._r2i_choose_resolution(profile, dimensions)
        )
        aspect_ratio = (
            str(aspect_override)
            if aspect_override and str(aspect_override).lower() != "auto"
            else self._r2i_choose_aspect(profile, dimensions)
        )
        qualities = profile.get("qualities") or []
        quality = profile.get("default_quality")
        if quality not in qualities:
            quality = "high" if "high" in qualities else (qualities[0] if qualities else None)

        payload: dict[str, Any] = {
            "modelId": profile["id"],
            "prompt": prompt,
            "images": urls,
            "safe_mode": False,
        }
        if aspect_ratio:
            payload["aspect_ratio"] = aspect_ratio
        if resolution:
            payload["resolution"] = resolution
        if quality:
            payload["quality"] = quality

        logger.info(
            "[R2I %s] STAGE=request_begin user=%s model=%s images=%d mode=direct_urls resolution=%s aspect=%s quality=%s dimensions=%s",
            trace_id, interaction.user.id, profile["id"], len(urls),
            resolution or "model-default", aspect_ratio or "model-default",
            quality or "model-default", dimensions,
        )
        await self._ensure_session()
        assert self.session is not None
        headers = {
            "Authorization": f"Bearer {VENICE_API_KEY}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=900, connect=20, sock_read=180)
        progress_message = None
        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            with contextlib.suppress(Exception):
                progress_message = await interaction.channel.send(
                    f"⏳ <@{interaction.user.id}> · **{R2I_MODELS[model_key]['label']}** is creating your image…",
                    allowed_mentions=discord.AllowedMentions(users=True),
                )

        async def update_r2i_progress(message: str):
            if progress_message is not None:
                with contextlib.suppress(Exception):
                    await progress_message.edit(content=message)

        try:
            async with self.session.post(
                "https://api.venice.ai/api/v1/image/multi-edit",
                headers=headers,
                json=payload,
                timeout=timeout,
            ) as response:
                body = await response.read()
                if response.status != 200:
                    detail = body.decode("utf-8", errors="replace")
                    logger.warning(
                        "[R2I %s] STAGE=request_failed status=%s body=%s",
                        trace_id, response.status, sanitize_error_text(detail, 700),
                    )
                    await update_r2i_progress(
                        f"❌ <@{interaction.user.id}> · **{R2I_MODELS[model_key]['label']}** failed ({response.status})."
                    )
                    await interaction.followup.send(
                        f"❌ Venice image edit failed ({response.status}): "
                        f"{sanitize_error_text(detail, 500)}",
                        ephemeral=True,
                    )
                    return
        except asyncio.TimeoutError:
            await update_r2i_progress(
                f"⌛ <@{interaction.user.id}> · **{R2I_MODELS[model_key]['label']}** timed out."
            )
            await interaction.followup.send(
                "❌ R2I timed out while waiting for Venice. No image was returned.",
                ephemeral=True,
            )
            return
        except Exception as exc:
            logger.exception("[R2I %s] STAGE=request_exception", trace_id)
            await update_r2i_progress(
                f"❌ <@{interaction.user.id}> · **{R2I_MODELS[model_key]['label']}** could not contact Venice."
            )
            await interaction.followup.send(
                f"❌ Could not contact Venice: {sanitize_error_text(str(exc), 400)}",
                ephemeral=True,
            )
            return

        if not body or not looks_like_image(body):
            await update_r2i_progress(
                f"❌ <@{interaction.user.id}> · **{R2I_MODELS[model_key]['label']}** returned an invalid image."
            )
            await interaction.followup.send(
                "❌ Venice returned an empty or invalid image file.",
                ephemeral=True,
            )
            return

        if body.startswith(b"\\x89PNG\\r\\n\\x1a\\n"):
            filename = "r2i_result.png"
        elif body.startswith(b"\\xff\\xd8\\xff"):
            filename = "r2i_result.jpg"
        elif body[:4] == b"RIFF" and body[8:12] == b"WEBP":
            filename = "r2i_result.webp"
        else:
            filename = "r2i_result.png"

        embed = discord.Embed(
            title=f"🖼️ R2I · {R2I_MODELS[model_key]['label']}",
            description=(
                f"{len(urls)} reference image(s) · "
                f"{resolution or 'Model default resolution'} · "
                f"{aspect_ratio or 'Model default aspect ratio'}"
            ),
            color=discord.Color.dark_teal(),
            timestamp=utc_now(),
        )
        embed.set_image(url=f"attachment://{filename}")
        try:
            target = interaction.channel
            if not isinstance(target, (discord.Thread, discord.TextChannel)):
                raise RuntimeError("The R2I result channel is unavailable.")
            await target.send(
                content=f"✅ <@{interaction.user.id}> · Reference-to-image render complete.",
                embed=embed,
                file=discord.File(io.BytesIO(body), filename=filename),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
            await update_r2i_progress(
                f"✅ <@{interaction.user.id}> · **{R2I_MODELS[model_key]['label']}** image ready."
            )
            await interaction.followup.send(
                "✅ Your image is ready in your private model workspace.", ephemeral=True
            )
            logger.info("[R2I %s] STAGE=success bytes=%d channel=%s", trace_id, len(body), target.id)
        except Exception as exc:
            logger.exception("[R2I %s] STAGE=discord_delivery_failed", trace_id)
            await update_r2i_progress(
                f"⚠️ <@{interaction.user.id}> · Venice created the image, but Discord delivery failed."
            )
            await interaction.followup.send(
                f"❌ Venice created the image, but Discord could not deliver it: "
                f"{sanitize_error_text(str(exc), 300)}",
                ephemeral=True,
            )

    @app_commands.command(
        name="r2v",
        description="Create a reference-to-video clip with Seedance, MiniMax or WAN.",
    )
    @app_commands.describe(
        model="Choose the reference-to-video model first.",
    )
    @app_commands.choices(model=R2V_MODEL_CHOICES)
    async def r2v(
        self, interaction: discord.Interaction, model: app_commands.Choice[str],
    ):
        r2v_started = asyncio.get_running_loop().time()
        logger.info("[R2V] STAGE=slash_command user=%s guild=%s model=%s",
                    interaction.user.id, getattr(interaction.guild, "id", None), model.value)
        member = interaction.user
        if not interaction.guild or not isinstance(member, discord.Member):
            await send_ephemeral(interaction, "❌ `/r2v` can only be used inside the server.")
            return
        if not has_video_access(member):
            await send_video_role_locked(interaction)
            return
        if not VENICE_API_KEY or not VENICE_VIDEO_QUEUE_URL or not VENICE_VIDEO_RETRIEVE_URL:
            await send_ephemeral(interaction, "❌ Venice video API configuration is incomplete. Check the API key and queue/retrieve URLs.")
            return
        if model.value not in R2V_MODELS:
            await send_ephemeral(interaction, "❌ Unknown R2V model selection.")
            return
        logger.info("[R2V] STAGE=library_lookup_begin user=%s guild=%s",
                    interaction.user.id, interaction.guild.id)
        images = await self.r2v_projects.list_library_images(interaction.guild.id, interaction.user.id)
        logger.info("[R2V] STAGE=library_lookup_done user=%s images=%d elapsed=%.2fs",
                    interaction.user.id, len(images), asyncio.get_running_loop().time() - r2v_started)
        if not images:
            await interaction.response.send_message(
                "Your R2V image library is empty. Add images first with `/r2v_image_add`.",
                ephemeral=True)
            return
        view = R2VImageSelectionView(
            cog=self, owner_id=interaction.user.id, guild_id=interaction.guild.id,
            model_key=model.value, images=images)
        await interaction.response.send_message(
            view._summary() + "\n\nSelect the references for this render:",
            ephemeral=True, view=view)

    @app_commands.command(name="r2v_image_add", description="Add an image URL to your personal R2V library.")
    async def r2v_image_add(self, interaction: discord.Interaction):
        if not interaction.guild:
            await send_ephemeral(interaction, "Use this command inside the server.")
            return
        await interaction.response.send_modal(R2VLibraryImageModal(cog=self))

    @app_commands.command(name="r2v_image_library", description="Manage your saved R2V reference images.")
    async def r2v_image_library(self, interaction: discord.Interaction):
        if not interaction.guild:
            await send_ephemeral(interaction, "Use this command inside the server.")
            return
        images = await self.r2v_projects.list_library_images(interaction.guild.id, interaction.user.id)
        if not images:
            await interaction.response.send_message(
                "Your R2V image library is empty. Use `/r2v_image_add` to add your first image.",
                ephemeral=True)
            return
        view = R2VLibraryManageView(
            cog=self, owner_id=interaction.user.id, guild_id=interaction.guild.id, images=images)
        await interaction.response.send_message(
            f"**Your R2V image library** · {len(images)} image(s)\nChoose an entry to preview, edit or delete.",
            ephemeral=True, view=view)

    async def _download_r2v_url(self, url: str, *, role: str) -> tuple[bytes, str]:
        """Fetch a public direct media URL with size, scheme and SSRF checks."""
        started = asyncio.get_running_loop().time()
        parsed = urlparse(url)
        logger.info("[R2V] STAGE=media_download_begin role=%s host=%s", role, parsed.hostname or "unknown")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Only public http:// or https:// media URLs are accepted.")
        host = parsed.hostname.rstrip(".").lower()
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
            raise ValueError("Local network URLs are not allowed.")
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            addresses = {ipaddress.ip_address(info[4][0]) for info in infos}
            if not addresses or any(not ip.is_global for ip in addresses):
                raise ValueError("The URL must point to a publicly reachable host.")
        except socket.gaierror as exc:
            raise ValueError("The media URL host could not be resolved.") from exc
        await self._ensure_session()
        limit = 15 * 1024 * 1024 if role == "audio" else 12 * 1024 * 1024
        mime = ""
        data = b""
        # Imgur occasionally rate-limits a burst of otherwise valid image
        # requests. Retry only HTTP 429, honouring Retry-After when supplied.
        # The selected references are still fetched one at a time.
        for attempt in range(1, 6):
            async with self.session.get(
                url, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=45)
            ) as response:
                if response.status == 429:
                    body = await response.text(errors="ignore")
                    if attempt >= 5:
                        raise ValueError("Imgur is still rate-limiting image downloads (HTTP 429) after 5 attempts. Please retry shortly.")
                    wait_seconds = _parse_retry_after_seconds(response.headers, body)
                    logger.warning(
                        "[R2V] STAGE=media_download_rate_limited role=%s host=%s attempt=%d/5 wait=%ds",
                        role, host, attempt, wait_seconds,
                    )
                elif response.status != 200:
                    raise ValueError(f"URL returned HTTP {response.status}.")
                else:
                    mime = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    length = safe_int(response.headers.get("Content-Length"), 0)
                    if length and length > limit:
                        raise ValueError(f"Media exceeds the {limit // (1024*1024)} MB limit.")
                    # Stream the complete response, not a possibly partial read.
                    chunks = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        chunks.extend(chunk)
                        if len(chunks) > limit:
                            raise ValueError(
                                f"Media exceeds the {limit // (1024*1024)} MB limit."
                            )
                    data = bytes(chunks)
                    if length and not response.headers.get("Content-Encoding") and len(data) != length:
                        raise ValueError(
                            f"Incomplete media download: received {len(data):,} of {length:,} bytes."
                        )
                    break
            await asyncio.sleep(wait_seconds)
        if not data:
            raise ValueError("The media URL returned an empty file.")
        logger.info("[R2V] STAGE=media_download_done role=%s bytes=%d mime=%s elapsed=%.2fs",
                    role, len(data), mime or "unknown", asyncio.get_running_loop().time() - started)
        if role == "image":
            detected = self._minimax_image_mime(data)
            if not detected:
                raise ValueError("URL does not contain a supported PNG, JPEG, WebP or GIF image.")
            return data, detected
        if mime not in {"audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav"}:
            if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
                mime = "audio/wav"
            elif data.startswith(b"ID3") or data[:2] == b"\xff\xfb":
                mime = "audio/mpeg"
            else:
                raise ValueError("Audio URL must contain an MP3 or WAV file.")
        return data, "audio/wav" if mime in {"audio/wav", "audio/x-wav"} else "audio/mpeg"

    @staticmethod
    def _discord_png_fallback_url(url: str) -> Optional[str]:
        """Ask Discord's CDN to transcode a WebP reference to PNG.

        This avoids relying on the host's Pillow/libwebp animation decoder,
        which may be missing or incompatible in some deployment images.
        The library's original URL is never changed or persisted.
        """
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host not in {"media.discordapp.net", "cdn.discordapp.com"}:
            return None
        query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                 if key.lower() != "format"]
        query.append(("format", "png"))
        return urlunparse(parsed._replace(query=urlencode(query)))

    def _prune_r2v_prepared_sessions(self):
        now = asyncio.get_running_loop().time()
        expired = [token for token, session in self._r2v_prepared_sessions.items()
                   if now - session["created_at"] > self._r2v_prepared_session_ttl]
        for token in expired:
            self._r2v_prepared_sessions.pop(token, None)
        # Hard cap protects RAM if users repeatedly open the selection flow.
        def cached_bytes():
            return sum(
                len(image.get("bytes", b""))
                for session in self._r2v_prepared_sessions.values()
                for image in session.get("images", [])
            )
        while len(self._r2v_prepared_sessions) > 20 or cached_bytes() > 128 * 1024 * 1024:
            oldest = min(self._r2v_prepared_sessions,
                         key=lambda key: self._r2v_prepared_sessions[key]["created_at"])
            self._r2v_prepared_sessions.pop(oldest, None)

    async def _prepare_r2v_image_session(self, selected_images, model_key, owner_id, guild_id):
        """Prepare URL references without downloading them through the bot.

        Venice R2V accepts public image URLs directly in reference_image_urls.
        Passing those URLs through lets the provider fetch the references and
        avoids Imgur rate-limiting the Railway bot during preflight.
        """
        self._prune_r2v_prepared_sessions()
        prepared = []
        for index, item in enumerate(selected_images, 1):
            url = str(item.get("source_url") or "").strip()
            parsed = urlparse(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password):
                raise ValueError(f"Image {index} does not have a valid public HTTP(S) URL.")
            prepared.append({
                "label": str(item.get("name") or f"Image {index}"),
                "image_id": item.get("image_id"),
                "source_url": url,
                # Preserve optional library metadata for the preview UI. The
                # direct-URL path deliberately does not fetch image bytes.
                "width": item.get("width"),
                "height": item.get("height"),
            })
            logger.info(
                "[R2V] STAGE=reference_url_ready index=%d host=%s image_id=%s",
                index, parsed.hostname, item.get("image_id", "-")
            )
        token = uuid.uuid4().hex
        self._r2v_prepared_sessions[token] = {
            "owner_id": int(owner_id), "model_key": model_key,
            "created_at": asyncio.get_running_loop().time(), "images": prepared,
        }
        self._prune_r2v_prepared_sessions()
        logger.info(
            "[R2V] STAGE=pre_form_prepare_done user=%s model=%s images=%d mode=direct_urls token=%s",
            owner_id, model_key, len(prepared), token[:8]
        )
        return token, prepared

    def _peek_r2v_prepared_session(self, token, owner_id, model_key):
        self._prune_r2v_prepared_sessions()
        session = self._r2v_prepared_sessions.get(token)
        if not session or session["owner_id"] != int(owner_id) or session["model_key"] != model_key:
            return None
        return session

    def _consume_r2v_prepared_session(self, token, owner_id, model_key):
        session = self._peek_r2v_prepared_session(token, owner_id, model_key)
        if session is None:
            return None
        self._r2v_prepared_sessions.pop(token, None)
        return list(session["images"])

    async def _process_r2v_submission(
        self, interaction: discord.Interaction, model_key: str, prompt: str, aspect_value: str,
        duration: int, resolution: str, image_urls: list[str], audio_url: Optional[str] = None,
        library_images: Optional[list[dict[str, Any]]] = None,
        prepared_images: Optional[list[dict[str, Any]]] = None,
    ):
        started = asyncio.get_running_loop().time()
        trace_id = uuid.uuid4().hex[:8]
        spec = R2V_MODELS[model_key]
        model_id = spec["id"]
        member = interaction.user
        logger.info("[R2V %s] STAGE=submission_begin user=%s model_key=%s model_id=%s images=%d audio=%s aspect=%s duration=%s resolution=%s prompt_chars=%d",
                    trace_id, member.id, model_key, model_id, len(image_urls), bool(audio_url),
                    aspect_value, duration, resolution, len(prompt or ""))
        if not interaction.guild or not isinstance(member, discord.Member):
            await send_ephemeral(interaction, "❌ `/r2v` can only be used inside the server.")
            return
        if not has_video_access(member):
            await send_video_role_locked(interaction)
            return
        final_prompt = (prompt or "").strip()
        if not final_prompt:
            await send_ephemeral(interaction, "❌ Please enter a video prompt.")
            return
        if len(final_prompt) > spec["prompt_limit"]:
            await send_ephemeral(interaction, f"❌ Prompt exceeds the {spec['prompt_limit']:,} character limit.")
            return
        if not image_urls or len(image_urls) > R2V_IMAGE_LIMITS[model_key]:
            await send_ephemeral(interaction, f"❌ Provide 1–{R2V_IMAGE_LIMITS[model_key]} image URLs.")
            return
        if audio_url and not spec.get("audio"):
            await send_ephemeral(interaction, f"❌ {spec['label']} does not accept audio input.")
            return
        if aspect_value not in spec["aspects"] or duration not in spec["durations"] or resolution not in spec["resolutions"]:
            await send_ephemeral(interaction, "❌ One of the selected render settings is not supported by this model.")
            return
        if interaction.channel is None:
            await send_ephemeral(interaction, "❌ Could not determine the result channel.")
            return

        image_reference_urls = []
        audio_data_url = None
        try:
            library_images = list(library_images or [])
            prepared_images = list(prepared_images or [])
            if len(prepared_images) != len(image_urls):
                raise ValueError("Prepared reference URLs are missing or no longer match the selection. Please run `/r2v` again.")
            # Keep the original public URLs. Venice fetches these directly;
            # the bot must not download Imgur references itself.
            image_reference_urls = [str(url).strip() for url in image_urls]
            if not all(urlparse(url).scheme in {"http", "https"} and urlparse(url).hostname
                       and not urlparse(url).username and not urlparse(url).password
                       for url in image_reference_urls):
                raise ValueError("One or more reference image URLs are invalid.")
            logger.info("[R2V %s] STAGE=direct_reference_urls_ready images=%d", trace_id, len(image_reference_urls))
            if audio_url:
                binary, mime = await self._download_r2v_url(audio_url, role="audio")
                audio_data_url = self._minimax_audio_data_url(binary, mime)
                logger.info("[R2V %s] STAGE=audio_ready bytes=%d mime=%s", trace_id, len(binary), mime)
            logger.info("[R2V %s] STAGE=media_prepare_done images=%d mode=direct_urls audio=%s elapsed=%.2fs",
                        trace_id, len(image_reference_urls), bool(audio_data_url), asyncio.get_running_loop().time() - started)
        except Exception as exc:
            logger.exception("[R2V %s] STAGE=media_prepare_failed", trace_id)
            await send_ephemeral(interaction, f"❌ Could not load reference media: {sanitize_error_text(str(exc), 400)}")
            return

        try:
            logger.info("[R2V %s] STAGE=project_create_begin", trace_id)
            project_id = await self.r2v_projects.create_project(
                guild_id=interaction.guild.id, user_id=member.id, channel_id=interaction.channel.id,
                model_key=model_key, model_id=model_id, prompt=final_prompt,
                aspect_value=aspect_value, duration=duration, resolution=resolution,
            )
            library_images = list(library_images or [])
            for position, url in enumerate(image_urls, 1):
                item = library_images[position - 1] if position <= len(library_images) else {}
                await self.r2v_projects.save_reference(
                    project_id, position, "image", url,
                    library_image_id=int(item["image_id"]) if item.get("image_id") else None,
                    label=str(item.get("name") or f"Image {position}"),
                )
            if audio_url:
                await self.r2v_projects.save_reference(project_id, len(image_urls) + 1, "audio", audio_url)
            await self.r2v_projects.update_status(project_id, "ready")
            logger.info("[R2V %s] STAGE=project_ready project_id=%s references=%d elapsed=%.2fs",
                        trace_id, project_id, len(image_urls) + bool(audio_url), asyncio.get_running_loop().time() - started)
        except Exception as exc:
            logger.exception("R2V URL project persistence failed")
            await send_ephemeral(interaction, "❌ Could not save this R2V project. The render was not started.")
            return

        reference_payload: dict[str, Any] = {"reference_image_urls": image_reference_urls}
        logger.info("[R2V %s] STAGE=render_call_begin model=%s image_count=%d mode=direct_urls audio=%s",
                    trace_id, model_id, len(image_reference_urls), bool(audio_data_url))
        if audio_data_url:
            reference_payload["reference_audio_urls"] = [audio_data_url]
        try:
            render_ok = await self._run_render(
                interaction=interaction, model_id=model_id, prompt=final_prompt, seconds=duration,
                aspect_value=aspect_value, target_channel=interaction.channel,
                image_variants=[reference_payload], kind="video", resolution_override=resolution,
            )
            await self.r2v_projects.update_status(project_id, "completed" if render_ok else "failed")
            logger.info("[R2V %s] STAGE=render_call_done result=%s total_elapsed=%.2fs",
                        trace_id, "success" if render_ok else "failed", asyncio.get_running_loop().time() - started)
        except Exception as exc:
            logger.exception("[R2V %s] STAGE=render_call_exception total_elapsed=%.2fs",
                             trace_id, asyncio.get_running_loop().time() - started)
            with contextlib.suppress(Exception):
                await self.r2v_projects.update_status(project_id, "failed", sanitize_error_text(str(exc), 500))
            raise

    async def _cleanup_user_ephemerals_delayed(
        self, interaction: discord.Interaction, delay: float = 8.0
    ):
        from venice_shared import cleanup_user_ephemerals
        await cleanup_user_ephemerals(interaction, delay=delay)

    # ---------- admin ----------
    @commands.command(name="video_quota_prune")
    @commands.has_permissions(administrator=True)
    async def video_quota_prune(self, ctx: commands.Context):
        pruned = await self.video_quota.prune()
        await ctx.send(f"✅ Pruned {pruned} expired video quota entr(ies).")

    @commands.command(name="video_tmp_purge")
    @commands.has_permissions(administrator=True)
    async def video_tmp_purge(self, ctx: commands.Context):
        removed = await asyncio.to_thread(purge_stale_temp_files, 0)
        await ctx.send(f"🧹 Removed {removed} temp file(s).")

    @commands.command(name="video_starter")
    @commands.has_permissions(administrator=True)
    async def video_starter(self, ctx: commands.Context):
        if TEXT_VIDEO_CHANNEL_ID <= 0:
            await ctx.send("❌ TEXT_VIDEO_CHANNEL_ID is not set in .env.")
            return
        channel = self.bot.get_channel(TEXT_VIDEO_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await ctx.send("❌ Text-to-video channel not found.")
            return
        await self._repost_t2v_starter(channel)
        await ctx.send(f"✅ Starter refreshed in {channel.mention}.")

    @commands.command(name="video_profiles")
    @commands.has_permissions(administrator=True)
    async def video_profiles(self, ctx: commands.Context):
        lines = ["🎞️ **Image → Video**"]
        for model_id, profile in VIDEO_MODEL_PROFILES.items():
            durations = ", ".join(f"{d}s" for d in profile["durations"])
            if profile.get("require_aspect_ratio"):
                auto = profile.get("aspect_ratio_auto") or "-"
                allowed = profile.get("allowed_aspect_ratios") or []
                aspect_info = f" • AR: {auto} ({'/'.join(allowed)})"
            else:
                aspect_info = " • AR: none"
            min_side = profile.get("min_short_side") or 0
            min_info = f" • min short side: {min_side}px" if min_side else ""
            speed = profile.get("est_seconds_per_second")
            lines.append(f"• `{model_id}` → {profile['button_label']}\n"
                         f"  {profile['resolution']} • {durations}"
                         f"{aspect_info}{min_info} • ~{speed}x realtime")

        lines.append("\n🎬 **Text → Video**")
        for model_id, profile in TEXT_VIDEO_MODEL_PROFILES.items():
            durations = ", ".join(f"{d}s" for d in profile["durations"])
            ratios = "/".join(profile["aspect_ratios"])
            speed = profile.get("est_seconds_per_second")
            lines.append(f"• `{model_id}` → {profile['button_label']}\n"
                         f"  {profile['resolution']} • {durations} • AR: {ratios}"
                         f" • ~{speed}x realtime")

        lines.append("\n🎞️ **Reference → Video (/r2v)**")
        for model_id, profile in R2V_MODEL_PROFILES.items():
            durations = ", ".join(f"{d}s" for d in profile["durations"])
            ratios = "/".join(profile["aspects"])
            resolutions = "/".join(profile["resolutions"])
            lines.append(f"• `{model_id}` → {profile['label']}\n"
                         f"  {resolutions} • {durations} • AR: {ratios}"
                         f" • audio input: {'yes' if profile['audio'] else 'no'}"
                         f" • native audio output: {'yes' if profile.get('audio_output') else 'no'}")

        channel_info = (f"<#{TEXT_VIDEO_CHANNEL_ID}>" if TEXT_VIDEO_CHANNEL_ID > 0
                        else "`not configured`")
        lines.append(f"\nLegacy I2V/T2V max per render: **{MAX_VIDEO_RENDER_SECONDS}s** "
                     f"• R2V uses each model's listed duration limits"
                     f" • T2V channel: {channel_info}")
        await ctx.send("\n".join(lines)[:1950])

    @commands.command(name="video_timing")
    @commands.has_permissions(administrator=True)
    async def video_timing(self, ctx: commands.Context):
        """Show the estimates that drive the progress bar and poll interval."""
        lines = ["⏱️ **Render estimates**"]
        seen: set[str] = set()
        for table in (VIDEO_MODEL_PROFILES, TEXT_VIDEO_MODEL_PROFILES, R2V_MODEL_PROFILES):
            for model_id, profile in table.items():
                if model_id in seen:
                    continue
                seen.add(model_id)
                parts = []
                for d in profile["durations"][:3]:
                    est = estimate_render_seconds(model_id, d)
                    parts.append(f"{d}s→~{est}s")
                poll = _poll_interval_for(model_id, profile["durations"][0])
                lines.append(f"`{model_id}`\n  {' • '.join(parts)} "
                             f"• poll {poll:.1f}s")
        await ctx.send("\n".join(lines)[:1950])

    @app_commands.command(
        name="venice_balance",
        description="Show Venice API balances and current spending permission.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def venice_balance(self, interaction: discord.Interaction):
        """Show Venice API balances and whether this API key may currently spend."""
        if not VENICE_API_KEY:
            await interaction.response.send_message(
                "❌ `VENICE_API_KEY` is not configured.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._ensure_session()
        assert self.session is not None

        url = "https://api.venice.ai/api/v1/api_keys/rate_limits"
        headers = {"Authorization": f"Bearer {VENICE_API_KEY}"}
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=20)

        try:
            async with self.session.get(url, headers=headers, timeout=timeout) as resp:
                body = await resp.text()
                if resp.status != 200:
                    try:
                        error_data = json.loads(body) if body else {}
                    except Exception:
                        error_data = {}
                    detail = sanitize_error_text(
                        str(error_data.get("error") or body or "No response body."), 500)
                    if resp.status == 401:
                        message = (
                            "❌ Venice rejected the API key (401). Check that "
                            "`VENICE_API_KEY` is valid."
                        )
                    elif resp.status == 403:
                        message = (
                            "❌ Venice denied this request (403). Check the API key's "
                            "IP restrictions or permissions."
                        )
                    else:
                        message = f"❌ Venice balance request failed ({resp.status}): {detail}"
                    await interaction.followup.send(message, ephemeral=True)
                    return
                try:
                    payload = json.loads(body) if body else {}
                except Exception:
                    await interaction.followup.send(
                        "❌ Venice returned invalid JSON for the balance request.",
                        ephemeral=True,
                    )
                    return
        except asyncio.TimeoutError:
            await interaction.followup.send(
                "❌ Venice balance request timed out.", ephemeral=True
            )
            return
        except Exception as exc:
            logger.exception("[VENICE_BALANCE] request failed")
            await interaction.followup.send(
                f"❌ Could not contact Venice: {sanitize_error_text(str(exc), 300)}",
                ephemeral=True,
            )
            return

        data = payload.get("data") if isinstance(payload, dict) else {}
        data = data if isinstance(data, dict) else {}
        balances = data.get("balances") if isinstance(data.get("balances"), dict) else {}

        def money(value):
            if value is None:
                return "not reported"
            try:
                return f"${float(value):,.2f}"
            except (TypeError, ValueError):
                return str(value)

        def amount(value):
            if value is None:
                return "not reported"
            try:
                return f"{float(value):,.3f}"
            except (TypeError, ValueError):
                return str(value)

        permitted = data.get("accessPermitted")
        status_text = (
            "✅ Spending currently permitted" if permitted is True
            else "⛔ Spending currently blocked" if permitted is False
            else "⚠️ Permission status not reported"
        )
        tier = data.get("apiTier") or {}
        tier_name = tier.get("id", "unknown") if isinstance(tier, dict) else str(tier)
        next_epoch = data.get("nextEpochBegins")

        lines = [
            "💳 **Venice API Balance**",
            status_text,
            "",
            f"**USD:** {money(balances.get('USD'))}",
            f"**DIEM:** {amount(balances.get('DIEM'))}",
            f"**Bundled credits:** {money(balances.get('BUNDLED_CREDITS'))}",
            f"**API tier:** {tier_name}",
        ]
        if next_epoch:
            lines.append(f"**Next epoch:** {discord.utils.escape_markdown(str(next_epoch))}")
        lines += [
            "",
            "This shows the balances visible to the current API key.",
            "It does **not** show the key's configured USD spending cap.",
        ]
        if permitted is False:
            lines.append(
                "⚠️ Venice currently blocks inference with this key. "
                "A per-key spend limit may be exhausted even when account funds remain."
            )

        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)

    @commands.command(name="video_test_model")
    @commands.has_permissions(administrator=True)
    async def video_test_model(self, ctx: commands.Context):
        base = (VENICE_VIDEO_QUEUE_URL or "").split("/api/")[0]
        if not base or not VENICE_API_KEY:
            await ctx.send("❌ Queue URL or API key missing.")
            return

        await self._ensure_session()
        assert self.session is not None
        url = f"{base}/api/v1/models?type=video"
        headers = {"Authorization": f"Bearer {VENICE_API_KEY}"}

        try:
            async with self.session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    await ctx.send(f"❌ Models endpoint returned {resp.status}.")
                    return
                data = await resp.json()
        except Exception as e:
            await ctx.send(f"❌ Request failed: {sanitize_error_text(str(e))}")
            return

        live_ids = {m.get("id") for m in data.get("data", []) if isinstance(m, dict)}
        lines = ["🔍 **Configured vs. live**", "", "**I2V**"]
        for model_id in VIDEO_MODEL_PROFILES:
            lines.append(f"{'✅' if model_id in live_ids else '❌'} `{model_id}`")
        lines += ["", "**T2V**"]
        for model_id in TEXT_VIDEO_MODEL_PROFILES:
            lines.append(f"{'✅' if model_id in live_ids else '❌'} `{model_id}`")
        lines += ["", "**R2V**"]
        for model_id in R2V_MODEL_PROFILES:
            lines.append(f"{'✅' if model_id in live_ids else '❌'} `{model_id}`")
        await ctx.send("\n".join(lines)[:1900])


async def setup(bot: commands.Bot):
    await bot.add_cog(VeniceVideoCog(bot))