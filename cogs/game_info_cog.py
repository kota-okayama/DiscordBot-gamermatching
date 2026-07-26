"""GameInfoCog: /game store card and dummy_game display check."""
from __future__ import annotations

import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

from cogs.game_metadata import (
    DB_PATH,
    format_genres,
    format_price,
    lookup_game_metadata,
    steam_store_url,
    truncate_text,
)
from cogs.ui_constants import ICON_BULLET, ICON_FIELD, LOG_OK

# Fixed sample for !dummy_game (no DB)
_DUMMY_META = {
    'steam_appid': '730',
    'game_name': 'Counter-Strike 2',
    'header_image': (
        'https://shared.akamai.steamstatic.com/store_item_assets/'
        'steam/apps/730/header.jpg'
    ),
    'genres': ['アクション', '無料プレイ'],
    'categories': ['マルチプレイヤー'],
    'description': (
        '20年以上にわたり、Counter-Strikeは世界中の何百万人ものプレイヤーに、'
        '最高の対戦エクスペリエンスを提供してきました。'
        'そして今、CSの次なるチャプターが幕を開けようとしています。'
        'それが『Counter-Strike 2』です。'
    ),
    'price': {'initial': '', 'final': '無料', 'discount_percent': 0},
}


def build_game_info_embed(meta: dict, *, footer: str | None = None) -> discord.Embed:
    """Build a store-info embed from game_metadata (or dummy dict)."""
    name = meta.get('game_name') or '不明なゲーム'
    appid = meta.get('steam_appid')
    store_url = steam_store_url(str(appid)) if appid else None

    embed = discord.Embed(
        title=name,
        description=truncate_text(meta.get('description'), 500),
        color=discord.Color.blue(),
        url=store_url,
    )
    embed.add_field(
        name=f'{ICON_FIELD}ジャンル',
        value=format_genres(meta.get('genres')),
        inline=True,
    )
    embed.add_field(
        name=f'{ICON_FIELD}価格',
        value=format_price(meta.get('price')),
        inline=True,
    )
    if store_url:
        embed.add_field(
            name=f'{ICON_FIELD}ストア',
            value=f'[Steamストアを開く]({store_url})',
            inline=False,
        )
    header = meta.get('header_image')
    if header:
        embed.set_image(url=header)
    if footer:
        embed.set_footer(text=footer)
    return embed


async def _play_record_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Suggest titles from this guild's recent game_sessions."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=2)
        cur = conn.cursor()
        q = (current or '').strip()
        if q:
            like = (
                '%'
                + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                + '%'
            )
            cur.execute(
                '''
                SELECT game_name, COUNT(*) AS cnt
                FROM game_sessions
                WHERE datetime(start_time) > datetime('now', '-90 days')
                  AND lower(game_name) LIKE lower(?) ESCAPE '\\'
                GROUP BY game_name
                ORDER BY cnt DESC, game_name
                LIMIT 25
                ''',
                (like,),
            )
        else:
            cur.execute(
                '''
                SELECT game_name, COUNT(*) AS cnt
                FROM game_sessions
                WHERE datetime(start_time) > datetime('now', '-90 days')
                GROUP BY game_name
                ORDER BY cnt DESC, game_name
                LIMIT 25
                '''
            )
        names = [r[0] for r in cur.fetchall() if r[0]]
        conn.close()
        return [
            app_commands.Choice(name=n[:100], value=n[:100])
            for n in names
        ]
    except Exception as e:
        print(f'GameInfoCog: game autocomplete failed: {e}')
        return []


class GameInfoCog(commands.Cog, name='GameInfo'):

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name='game',
        description='ゲームのストア情報（画像・ジャンル・価格・説明）を表示',
    )
    @app_commands.describe(name='ゲーム名（サーバー内のプレイ記録から候補表示）')
    @app_commands.autocomplete(name=_play_record_autocomplete)
    async def game_cmd(self, interaction: discord.Interaction, name: str):
        """Show Steam store card for a game name."""
        meta = lookup_game_metadata(name)
        if meta is None:
            await interaction.response.send_message(
                f'「{name}」のストア情報が見つかりませんでした。\n'
                f'{ICON_BULLET}タイトル表記が異なるか、メタデータ未登録の可能性があります。',
                ephemeral=True,
            )
            return
        embed = build_game_info_embed(meta)
        await interaction.response.send_message(embed=embed)
        print(f'{LOG_OK} /game: {meta.get("game_name")} appid={meta.get("steam_appid")}')

    @commands.command(name='dummy_game')
    async def dummy_game(self, ctx: commands.Context):
        """[Dummy] /game store card UI (fixed sample, no DB)."""
        embed = build_game_info_embed(
            _DUMMY_META,
            footer='ダミーデータ（DB非依存）',
        )
        await ctx.send(embed=embed)
