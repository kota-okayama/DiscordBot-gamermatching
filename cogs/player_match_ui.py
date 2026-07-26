"""Shared Components V2 UI for player matching (!similar / /discover / dummy_*).

Format knobs live here so one change updates every caller.
When editing messages that contain <@user> mentions, always pass NO_MENTIONS
(Discord re-parses mentions on edit if allowed_mentions is omitted).
"""
from __future__ import annotations

import discord

from cogs.game_metadata import linkify_game_names
from cogs.ui_constants import NO_MENTIONS

# --- View / select copy ---
VIEW_TIMEOUT_SECONDS = 180
EXPIRED_MSG = "操作可能時間を過ぎました"
SELECT_PLACEHOLDER = "詳細を見る"

# --- Progress bar (Layout D: bar then **pct%**) ---
BAR_FILLED = "▰"
BAR_EMPTY = "▱"
BAR_LENGTH = 10
# Wrap in inline code for monospace widths in Discord clients
BAR_USE_CODE_BLOCK = False

# --- Default headings / footers ---
HEADING_SIMILAR = "Similar Players"
HEADING_DISCOVER = "Discover"
FOOTER_SIMILAR = "コサイン類似度ベース（numpy実装）"
FOOTER_SIMILAR_DUMMY = "コサイン類似度ベース（ダミーデータ）"
FOOTER_DISCOVER = "通話実績なしの相性上位（コサイン類似度）"
FOOTER_DISCOVER_DUMMY = "通話実績なしの相性上位（ダミーデータ）"

SCORE_WEIGHT_LINE = "スコア = プレイタイトル30% ＋ 時間帯20% ＋ ジャンル・好み50%"


def progress_bar(pct: int, length: int = BAR_LENGTH) -> str:
    """Geometric meter bar used by match layouts and recommend embeds."""
    filled = max(0, min(length, int(length * pct / 100)))
    bar = BAR_FILLED * filled + BAR_EMPTY * (length - filled)
    if BAR_USE_CODE_BLOCK:
        return f"`{bar}`"
    return bar


def format_similar_intro(author_name: str, days: int) -> str:
    return (
        f"**{author_name}** さんとの類似度（過去{days}日）\n"
        f"{SCORE_WEIGHT_LINE}"
    )


def format_discover_intro(author_name: str, days: int, known_vc_minutes: int) -> str:
    return (
        f"**{author_name}** さんへの新しい通話相手候補（過去{days}日）\n"
        f"{SCORE_WEIGHT_LINE}\n"
        f"累計通話{known_vc_minutes}分以上の相手は除外済み"
    )


def format_player_section_body(entry: dict) -> str:
    """Single source of truth for each player row (Layout D).

    Expected entry keys:
      user_id, display_name, pct, sg, sh, sc, common
      optional: badge, invite
    """
    uid = entry["user_id"]
    name = entry["display_name"]
    pct = entry["pct"]
    lines = [f"**{name}** <@{uid}>"]
    if entry.get("badge"):
        # Discord subtext (-#) renders muted gray
        lines.append(f"-# {entry['badge']}")
    lines.append(f"{progress_bar(pct)}  **{pct}%**")
    lines.append(
        f"タイトル {entry['sg']}% / 時間帯 {entry['sh']}% / ジャンル {entry['sc']}%"
    )
    lines.append(f"共通: {linkify_game_names(entry['common'])}")
    if entry.get("invite") is not None:
        lines.append(f"誘える: {linkify_game_names(entry['invite'])}")
    return "\n".join(lines)


async def send_player_match_view(send_fn, view: "PlayerMatchLayout", **kwargs):
    """Send a LayoutView with NO_MENTIONS and attach the message for on_timeout.

    send_fn: ctx.send / interaction.followup.send / channel.send
    Pass wait=True for followup.send when you need the Message back.
    """
    kwargs.setdefault("allowed_mentions", NO_MENTIONS)
    kwargs["view"] = view
    msg = await send_fn(**kwargs)
    view.message = msg
    return msg


class PlayerProfileSelect(discord.ui.Select):
    """Select menu to open Bot game profile; each pick replaces the last detail."""

    def __init__(self, options_data: list[tuple[int, str]]):
        options = [
            discord.SelectOption(label=name, value=str(uid))
            for uid, name in options_data
        ]
        super().__init__(
            placeholder=SELECT_PLACEHOLDER,
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if not isinstance(view, PlayerMatchLayout) or view.is_finished():
            await interaction.response.send_message(EXPIRED_MSG, ephemeral=True)
            return

        user_id = int(self.values[0])
        display_name = next(
            (opt.label for opt in self.options if opt.value == self.values[0]),
            str(user_id),
        )
        profile_cog = interaction.client.get_cog("Profile")
        if profile_cog is None:
            embed = discord.Embed(
                title="プロフィールなし",
                description="プロフィール機能が利用できません。",
                color=discord.Color.orange(),
            )
            await view.show_detail(interaction, embed, None)
            return

        embed, file = await profile_cog.build_profile_message(user_id, display_name)
        if embed is None:
            embed = discord.Embed(
                title="プロフィールなし",
                description="プレイ記録が見つかりませんでした。",
                color=discord.Color.orange(),
            )
            await view.show_detail(interaction, embed, None)
            return

        await view.show_detail(interaction, embed, file)


class PlayerMatchLayout(discord.ui.LayoutView):
    """Components V2 layout shared by !similar / /discover / dummy_*.

    Notes from discord.py Components V2 docs:
    - LayoutView messages cannot include content/embeds
    - Mentions inside TextDisplay ping by default; always send/edit with NO_MENTIONS
    """

    def __init__(
        self,
        author_name: str,
        days: int,
        entries: list[dict],
        *,
        heading: str = HEADING_SIMILAR,
        intro: str | None = None,
        footer: str = FOOTER_SIMILAR,
        accent_color: discord.Color | None = None,
        enable_profile_select: bool = True,
        timeout: float = VIEW_TIMEOUT_SECONDS,
    ):
        super().__init__(timeout=timeout)
        self.message: discord.Message | None = None
        self.detail_message: discord.Message | None = None

        if intro is None:
            intro = format_similar_intro(author_name, days)

        children: list = [
            discord.ui.TextDisplay(f"## {heading}\n{intro}"),
            discord.ui.Separator(
                visible=True,
                spacing=discord.SeparatorSpacing.large,
            ),
        ]

        select_options: list[tuple[int, str]] = []
        for i, entry in enumerate(entries):
            if i > 0:
                children.append(discord.ui.Separator(
                    visible=True,
                    spacing=discord.SeparatorSpacing.large,
                ))
            children.append(discord.ui.Section(
                format_player_section_body(entry),
                accessory=discord.ui.Thumbnail(entry["avatar_url"]),
            ))
            select_options.append((entry["user_id"], entry["display_name"]))

        children.append(discord.ui.Separator(
            visible=True,
            spacing=discord.SeparatorSpacing.small,
        ))
        children.append(discord.ui.TextDisplay(f"-# {footer}"))
        self.add_item(discord.ui.Container(
            *children,
            accent_color=accent_color or discord.Color.blue(),
        ))

        if enable_profile_select and select_options:
            row = discord.ui.ActionRow()
            row.add_item(PlayerProfileSelect(select_options))
            self.add_item(row)

    async def show_detail(
        self,
        interaction: discord.Interaction,
        embed: discord.Embed,
        file: discord.File | None,
    ) -> None:
        """Send or replace the ephemeral Bot profile detail message."""
        if self.detail_message is None:
            if file:
                await interaction.response.send_message(
                    embed=embed, file=file, ephemeral=True)
            else:
                await interaction.response.send_message(
                    embed=embed, ephemeral=True)
            self.detail_message = await interaction.original_response()
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await self.detail_message.edit(
                embed=embed,
                attachments=[file] if file else [],
            )
        except discord.HTTPException:
            if file:
                self.detail_message = await interaction.followup.send(
                    embed=embed, file=file, ephemeral=True, wait=True)
            else:
                self.detail_message = await interaction.followup.send(
                    embed=embed, ephemeral=True, wait=True)

    def _disable_selects(self) -> None:
        for item in self.walk_children():
            if isinstance(item, discord.ui.Select):
                item.disabled = True
                item.placeholder = EXPIRED_MSG

    async def on_timeout(self) -> None:
        self._disable_selects()
        if self.message is None:
            return
        try:
            # Re-assert NO_MENTIONS: edit re-parses component mentions by default
            await self.message.edit(view=self, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            pass


# Backward-compatible aliases
SimilarPlayersLayout = PlayerMatchLayout
SimilarProfileSelect = PlayerProfileSelect
