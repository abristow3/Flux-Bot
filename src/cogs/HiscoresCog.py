from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import discord
from discord.ext import tasks, commands

from src.services.WOM.ClanHiscores import build_headers, get_clan_hiscores, load_json, save_json

logger = logging.getLogger(__name__)

DEFAULT_PAGE = "Overall"
DEFAULT_CATEGORY = "Summary"


class HiscoresCog(commands.Cog):
    """
    Keeps one public hiscores message up to date. Using its buttons or dropdown opens a private
    copy that only that person sees, so nobody changes the page for everyone else.
    """

    def __init__(self, bot):
        self.bot = bot
        self.wom_group_id = 141
        self.hiscores_channel_id = 1386683231289479241
        self.storage_path = Path("data/clan_hiscores.json")
        self.dates_path = Path("data/200m_dates.json")
        # {"channel_id", "message_id", "hiscores"}, where the ids are of the message last posted
        self.state: dict = {}
        self.session: aiohttp.ClientSession | None = None

    async def cog_load(self) -> None:
        try:
            self.state = load_json(self.storage_path)
            self.session = aiohttp.ClientSession(
                headers=build_headers(), timeout=aiohttp.ClientTimeout(total=120)
            )
            self.start_hiscores_refresh.start()
        except Exception as e:
            logger.error(f"[Hiscores Cog] Failed to load Hiscores Cog: {e}")
            return

    async def cog_unload(self) -> None:
        self.start_hiscores_refresh.cancel()

        if self.session:
            await self.session.close()

    def _save_state(self) -> None:
        save_json(self.storage_path, self.state)

    # ---------- MESSAGE ----------
    def _build_embed(self, page: str, category: str) -> discord.Embed:
        hiscores = self.state["hiscores"]
        table = hiscores["pages"][page][category]
        embed = discord.Embed(
            title=f"{hiscores['group_name']} Clan Hiscores: {page}",
            description=f"**{category}**\n```\n{table}\n```",
            color=discord.Color.gold(),
            timestamp=datetime.fromtimestamp(hiscores["updated_at"], tz=timezone.utc),
        )
        embed.set_footer(text=f"{hiscores['member_count']} members | Updated daily from Wise Old Man")
        return embed

    def _build_view(self, page: str, category: str) -> discord.ui.View:
        """
        Each custom_id says what to show next, and on_interaction reads it. The view is stopped
        so discord.py doesn't track it, which means clicks never time out or break on a restart.
        """
        pages = self.state["hiscores"]["pages"]
        view = discord.ui.View(timeout=None)

        for name in pages:
            view.add_item(discord.ui.Button(
                label=name,
                style=discord.ButtonStyle.primary if name == page else discord.ButtonStyle.secondary,
                custom_id=f"hiscores:page:{name}:{category}",
            ))

        view.add_item(discord.ui.Select(
            custom_id=f"hiscores:category:{page}",
            options=[discord.SelectOption(label=name, default=name == category) for name in pages[page]],
        ))
        view.stop()
        return view

    async def _publish(self) -> None:
        """Edits the public message, or posts it if there isn't one in the configured channel."""
        if not self.hiscores_channel_id:
            logger.error("[Hiscores Cog] hiscores_channel_id is not set in HiscoresCog.py")
            return

        channel = self.bot.get_channel(self.hiscores_channel_id) or \
                  await self.bot.fetch_channel(self.hiscores_channel_id)
        embed = self._build_embed(DEFAULT_PAGE, DEFAULT_CATEGORY)
        view = self._build_view(DEFAULT_PAGE, DEFAULT_CATEGORY)

        old_channel_id, old_message_id = self.state.get("channel_id"), self.state.get("message_id")
        same_channel = old_channel_id == self.hiscores_channel_id

        if same_channel and old_message_id:
            try:
                await channel.get_partial_message(old_message_id).edit(embed=embed, view=view)
                return
            except discord.NotFound:
                logger.info("[Hiscores Cog] Hiscores message was deleted, posting a new one.")

        message = await channel.send(embed=embed, view=view)
        self.state["channel_id"] = self.hiscores_channel_id
        self.state["message_id"] = message.id
        self._save_state()

        if not same_channel:
            await self._delete_old_message(old_channel_id, old_message_id)

    async def _delete_old_message(self, channel_id: int | None, message_id: int | None) -> None:
        if not channel_id or not message_id:
            return
        try:
            channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
            await channel.get_partial_message(message_id).delete()
        except discord.HTTPException as e:
            logger.warning(f"[Hiscores Cog] Could not delete the old hiscores message: {e}")

    # ---------- DAILY REFRESH ----------
    async def _refresh(self) -> None:
        self.state["hiscores"] = await get_clan_hiscores(self.session, self.wom_group_id, self.dates_path)
        self._save_state()

    @tasks.loop(hours=24)
    async def start_hiscores_refresh(self) -> None:
        try:
            await self._refresh()
            await self._publish()
        except Exception as e:
            # The last good results stay up until the next run
            logger.error("[Hiscores Cog] Error when refreshing clan hiscores", exc_info=e)

    @start_hiscores_refresh.before_loop
    async def before_hiscores_refresh(self):
        await self.bot.wait_until_ready()

    # ---------- BUTTONS AND DROPDOWN ----------
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is not discord.InteractionType.component:
            return

        parts = interaction.data.get("custom_id", "").split(":")
        if parts[0] != "hiscores":
            return

        try:
            if parts[1] == "page":
                page, category = parts[2], parts[3]
            else:
                page, category = parts[2], interaction.data["values"][0]

            embed, view = self._build_embed(page, category), self._build_view(page, category)
        except (KeyError, IndexError):
            await interaction.response.send_message("Those hiscores aren't available right now.", ephemeral=True)
            return

        if interaction.message.flags.ephemeral:
            await interaction.response.edit_message(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)