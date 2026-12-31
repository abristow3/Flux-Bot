from __future__ import annotations

import logging
from pathlib import Path

import aiohttp
import discord
from discord.ext import tasks, commands

from src.services.WOM.ClanHiscores import build_headers, get_clan_hiscores, load_json, save_json

logger = logging.getLogger(__name__)

DEFAULT_PAGE = "Overall"
DEFAULT_CATEGORY = "Summary"

# Goes up when the message can't just be edited into its new look and has to be reposted
MESSAGE_FORMAT = 2


class HiscoresCog(commands.Cog):
    """
    Keeps one public hiscores message up to date. Using its buttons opens a private
    copy that only that person sees, so nobody changes the page for everyone else.
    """

    def __init__(self, bot):
        self.bot = bot
        self.wom_group_id = 141
        self.hiscores_channel_id = 1588181506726043872
        self.storage_path = Path("data/clan_hiscores.json")
        self.dates_path = Path("data/200m_dates.json")
        # {"channel_id", "message_id", "message_format", "hiscores"}, where the ids are of the message last posted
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
    def _build_view(self, page: str, category: str) -> discord.ui.LayoutView:
        """
        The whole message: table, page buttons, divider, category buttons.

        Each custom_id says what to show next, and on_interaction reads it. The view is stopped
        so discord.py doesn't track it, which means clicks never time out or break on a restart.
        """
        hiscores = self.state["hiscores"]
        pages = hiscores["pages"]

        text = discord.ui.TextDisplay(
            f"### {hiscores['group_name']} Clan Hiscores: {page}\n"
            f"**{category}**\n"
            f"```\n{pages[page][category]}\n```\n"
            f"-# {hiscores['member_count']} members | Wise Old Man | Updates every 12 hours | Last Updated <t:{hiscores['updated_at']}:R>"
        )

        page_row = discord.ui.ActionRow()
        for name in pages:
            page_row.add_item(discord.ui.Button(
                label=name,
                style=discord.ButtonStyle.primary if name == page else discord.ButtonStyle.secondary,
                custom_id=f"hiscores:page:{name}:{category}",
            ))

        # Three categories to a row
        categories = list(pages[page])
        category_rows = []
        for start in range(0, len(categories), 3):
            row = discord.ui.ActionRow()
            for name in categories[start:start + 3]:
                row.add_item(discord.ui.Button(
                    label=name,
                    style=discord.ButtonStyle.success if name == category else discord.ButtonStyle.secondary,
                    custom_id=f"hiscores:category:{page}:{name}",
                ))
            category_rows.append(row)

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(discord.ui.Container(
            text, page_row, discord.ui.Separator(spacing=discord.SeparatorSpacing.large), *category_rows, accent_color=discord.Color.gold()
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
        view = self._build_view(DEFAULT_PAGE, DEFAULT_CATEGORY)

        old_channel_id, old_message_id = self.state.get("channel_id"), self.state.get("message_id")
        editable = (old_channel_id == self.hiscores_channel_id
                    and self.state.get("message_format") == MESSAGE_FORMAT)

        if editable and old_message_id:
            try:
                await channel.get_partial_message(old_message_id).edit(view=view)
                return
            except discord.NotFound:
                logger.info("[Hiscores Cog] Hiscores message was deleted, posting a new one.")

        message = await channel.send(view=view)
        self.state["channel_id"] = self.hiscores_channel_id
        self.state["message_id"] = message.id
        self.state["message_format"] = MESSAGE_FORMAT
        self._save_state()

        if not editable:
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

    @tasks.loop(hours=12)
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

    # ---------- BUTTONS ----------
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is not discord.InteractionType.component:
            return

        parts = interaction.data.get("custom_id", "").split(":")
        if parts[0] != "hiscores":
            return

        try:
            page, category = parts[2], parts[3]
            view = self._build_view(page, category)
        except (KeyError, IndexError):
            await interaction.response.send_message("Those hiscores aren't available right now.", ephemeral=True)
            return

        # Private copies in the old message format can't be edited into this one
        flags = interaction.message.flags
        if flags.ephemeral and flags.components_v2:
            await interaction.response.edit_message(view=view)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)
