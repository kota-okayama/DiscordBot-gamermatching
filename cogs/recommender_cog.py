"""RecommenderCog: cosine-similarity matching and game recommendation."""
import discord
from discord import app_commands
from discord.ext import commands
import sqlite3
import numpy as np
import os
import pickle

from cogs.game_metadata import store_link_markdown
from cogs.steam_game_meta import load_steam_games_json
from cogs.ui_constants import ICON_FIELD, LOG_OK
from cogs.player_match_ui import (
    FOOTER_DISCOVER,
    FOOTER_DISCOVER_DUMMY,
    FOOTER_SIMILAR_DUMMY,
    HEADING_DISCOVER,
    PlayerMatchLayout,
    format_discover_intro,
    progress_bar,
    send_player_match_view,
)

DB_PATH = 'data/game_history.db'

# Cumulative VC time (seconds) at/above which a pair is treated as already known.
KNOWN_VC_SECONDS = 100 * 60

# Fallback avatar for dummy_* (Discord default embed avatar)
_DEFAULT_AVATAR_URL = 'https://cdn.discordapp.com/embed/avatars/0.png'

# Multiplayer title set (needs data/filtered_games_data_final.json in Swarm)
_MULTIPLAYER_TITLES: set[str] = set()
_steam_games = load_steam_games_json(log_prefix='RecommenderCog')
if _steam_games:
    for _g in _steam_games:
        cats = _g.get('categories') or []
        if any('マルチプレイヤー' in c or 'Multi-player' in c or 'Multiplayer' in c
               for c in cats):
            title = _g.get('title')
            if title:
                _MULTIPLAYER_TITLES.add(title)
    print(f'{LOG_OK} RecommenderCog: {len(_MULTIPLAYER_TITLES)} multiplayer titles indexed')
del _steam_games

# Embedding load
GAME_EMBEDDINGS = {}
if os.path.exists('data/game_embeddings.pkl'):
    try:
        with open('data/game_embeddings.pkl', 'rb') as f:
            GAME_EMBEDDINGS = pickle.load(f)
        if GAME_EMBEDDINGS:
            emb_matrix = np.array(list(GAME_EMBEDDINGS.values()))
            mean_vec = np.mean(emb_matrix, axis=0)
            for gname, vec in GAME_EMBEDDINGS.items():
                centered = vec - mean_vec
                norm = np.linalg.norm(centered)
                GAME_EMBEDDINGS[gname] = centered / norm if norm > 0 else centered
        print(f"Loaded {len(GAME_EMBEDDINGS)} game embeddings (Applied Mean Centering).")
    except Exception as e:
        print(f"Failed to load game embeddings: {e}")


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _build_user_vectors(cursor, days: int):
    cursor.execute(
        "SELECT DISTINCT game_name FROM game_sessions WHERE datetime(start_time) > datetime('now', ?)",
        (f'-{days} days',))
    all_games = sorted([r[0] for r in cursor.fetchall()])
    game_idx = {g: i for i, g in enumerate(all_games)}

    cursor.execute(
        "SELECT DISTINCT user_id FROM game_sessions WHERE datetime(start_time) > datetime('now', ?)",
        (f'-{days} days',))
    user_ids = [r[0] for r in cursor.fetchall()]

    n, m = len(user_ids), len(all_games)
    game_mat = np.zeros((n, m), dtype=np.float64)
    hour_mat = np.zeros((n, 24), dtype=np.float64)

    for ui, uid in enumerate(user_ids):
        cursor.execute('''
            SELECT game_name, SUM(duration) FROM game_sessions
            WHERE user_id=? AND datetime(start_time) > datetime('now', ?)
            GROUP BY game_name
        ''', (uid, f'-{days} days'))
        for gname, total in cursor.fetchall():
            if gname in game_idx:
                game_mat[ui, game_idx[gname]] = total

        cursor.execute('''
            SELECT CAST(strftime('%H', start_time) AS INTEGER) as h, COUNT(*)
            FROM game_sessions
            WHERE user_id=? AND datetime(start_time) > datetime('now', ?)
            GROUP BY h
        ''', (uid, f'-{days} days'))
        for hour, cnt in cursor.fetchall():
            hour_mat[ui, hour] = cnt

    return user_ids, all_games, game_mat, hour_mat


def _build_user_embedding(user_game_vec, all_games):
    """Weighted average of game embeddings by playtime (user preference vector)."""
    if not GAME_EMBEDDINGS:
        return np.zeros(384)

    vecs = []
    weights = []
    for j, gname in enumerate(all_games):
        w = user_game_vec[j]
        if w > 0 and gname in GAME_EMBEDDINGS:
            vecs.append(GAME_EMBEDDINGS[gname])
            weights.append(w)

    if not vecs:
        return np.zeros(384)

    vecs = np.array(vecs)
    weights = np.array(weights)

    weights = weights / weights.sum()
    user_emb = np.average(vecs, axis=0, weights=weights)
    return user_emb


def _format_games(games: list[str], limit: int = 5) -> str:
    if not games:
        return 'なし'
    shown = ', '.join(games[:limit])
    if len(games) > limit:
        shown += f' 他{len(games) - limit}本'
    return shown


def _format_voice_badge(seconds: int) -> str:
    """Badge text for known voice partners (shown on !similar)."""
    hours = seconds / 3600
    if hours < 1:
        mins = max(1, seconds // 60)
        return f'直近の通話時間 {mins}分'
    if hours < 10:
        return f'直近の通話時間 {hours:.1f}時間'
    return f'直近の通話時間{int(hours)}時間'


def _invite_games(common: list[str]) -> list[str]:
    """Prefer multiplayer titles among common games; fall back to all common."""
    if not common:
        return []
    if not _MULTIPLAYER_TITLES:
        return list(common)
    mp = [g for g in common if g in _MULTIPLAYER_TITLES]
    return mp if mp else list(common)


def _get_voice_co_seconds(cursor, user_id: str) -> dict[str, int]:
    """Return {other_user_id: cumulative_voice_seconds} for one user.

    Read-only SELECT against voice_co_sessions (no schema / write changes).
    """
    cursor.execute('''
        SELECT user_id_b AS other_id, SUM(COALESCE(duration, 0)) AS total
        FROM voice_co_sessions
        WHERE user_id_a = ?
        GROUP BY user_id_b
        UNION ALL
        SELECT user_id_a AS other_id, SUM(COALESCE(duration, 0)) AS total
        FROM voice_co_sessions
        WHERE user_id_b = ?
        GROUP BY user_id_a
    ''', (user_id, user_id))
    totals: dict[str, int] = {}
    for other_id, total in cursor.fetchall():
        totals[other_id] = totals.get(other_id, 0) + int(total or 0)
    return totals


def _score_players(me: int, user_ids, all_games, game_mat, hour_mat, user_embs):
    """Same scoring as !similar: title 30% + hour 20% + taste 50%."""
    results = []
    me_uid = user_ids[me]
    for i, uid in enumerate(user_ids):
        if uid == me_uid:
            continue
        sg = _cosine_similarity(game_mat[me], game_mat[i])
        sh = _cosine_similarity(hour_mat[me], hour_mat[i])
        sc = _cosine_similarity(user_embs[me], user_embs[i])
        score = sg * 0.3 + sh * 0.2 + sc * 0.5
        common = [
            all_games[j] for j in range(len(all_games))
            if game_mat[me, j] > 0 and game_mat[i, j] > 0
        ]
        results.append((uid, score, sg, sh, sc, common))
    results.sort(key=lambda x: x[1], reverse=True)
    return results


def build_similar_entries(
    results,
    bot,
    limit: int = 5,
    voice_seconds: dict[str, int] | None = None,
    *,
    include_voice_badge: bool = False,
    include_invite_games: bool = False,
) -> list[dict]:
    """Build display entries from scored results (shared by similar / discover).

    Each entry: user_id, display_name, pct, sg, sh, sc, common, avatar_url,
                optional badge / invite
    """
    voice_seconds = voice_seconds or {}
    entries = []
    for uid, score, sg, sh, sc, common in results:
        user = bot.get_user(int(uid))
        if not user:
            continue
        entry = {
            'user_id': int(uid),
            'display_name': user.display_name,
            'pct': int(score * 100),
            'sg': int(sg * 100),
            'sh': int(sh * 100),
            'sc': int(sc * 100),
            'common': _format_games(common),
            'avatar_url': user.display_avatar.url,
        }
        secs = voice_seconds.get(str(uid), 0)
        if include_voice_badge and secs > 0:
            entry['badge'] = _format_voice_badge(secs)
        if include_invite_games:
            entry['invite'] = _format_games(_invite_games(common))
        entries.append(entry)
        if len(entries) >= limit:
            break
    return entries


class RecommenderCog(commands.Cog, name='Recommender'):

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._app_commands_synced = False

    @commands.Cog.listener()
    async def on_ready(self):
        """Sync slash commands once (e.g. /discover) without editing main.py."""
        if self._app_commands_synced:
            return
        try:
            synced = await self.bot.tree.sync()
            self._app_commands_synced = True
            print(f"{LOG_OK} App commands synced: {len(synced)}")
        except Exception as e:
            print(f"App command sync failed: {e}")

    def _load_match_context(self, user_id: str, days: int):
        """Load vectors + voice totals for similar / discover.

        Returns (user_ids, all_games, game_mat, hour_mat, user_embs, me, voice_seconds)
        or None if the requester has no play history.
        """
        conn = sqlite3.connect(DB_PATH, timeout=10)
        cur = conn.cursor()
        user_ids, all_games, game_mat, hour_mat = _build_user_vectors(cur, days)
        voice_seconds = _get_voice_co_seconds(cur, user_id)
        conn.close()

        if user_id not in user_ids:
            return None

        me = user_ids.index(user_id)
        user_embs = [
            _build_user_embedding(game_mat[i], all_games)
            for i in range(len(user_ids))
        ]
        return user_ids, all_games, game_mat, hour_mat, user_embs, me, voice_seconds

    @commands.command(name='similar')
    async def find_similar_players(self, ctx, days: int = 30):
        """Show server members with similar play style (cosine similarity)."""
        try:
            ctx_data = self._load_match_context(str(ctx.author.id), days)
            if ctx_data is None:
                await ctx.send(embed=discord.Embed(
                    title="プレイ記録なし",
                    description=f"過去{days}日間のプレイ記録が見つかりませんでした。",
                    color=discord.Color.orange()))
                return

            user_ids, all_games, game_mat, hour_mat, user_embs, me, voice_seconds = (
                ctx_data)
            results = _score_players(
                me, user_ids, all_games, game_mat, hour_mat, user_embs)
            entries = build_similar_entries(
                results, self.bot,
                voice_seconds=voice_seconds,
                include_voice_badge=True,
            )

            if not entries:
                await ctx.send("類似したプレイヤーが見つかりませんでした。")
                return

            view = PlayerMatchLayout(ctx.author.display_name, days, entries)
            await send_player_match_view(ctx.send, view)

        except Exception as e:
            print(f"Error in !similar: {e}")
            await ctx.send(f"エラーが発生しました: {e}")

    @app_commands.command(
        name='discover',
        description='新しい通話相手を探す（通話実績のない相性上位ユーザー）',
    )
    @app_commands.describe(days='集計する日数（デフォルト30）')
    async def discover(
        self,
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, 365] = 30,
    ):
        """Recommend similar players excluding known voice partners."""
        await interaction.response.defer()
        try:
            ctx_data = self._load_match_context(str(interaction.user.id), days)
            if ctx_data is None:
                await interaction.followup.send(embed=discord.Embed(
                    title="プレイ記録なし",
                    description=f"過去{days}日間のプレイ記録が見つかりませんでした。",
                    color=discord.Color.orange()))
                return

            user_ids, all_games, game_mat, hour_mat, user_embs, me, voice_seconds = (
                ctx_data)
            results = _score_players(
                me, user_ids, all_games, game_mat, hour_mat, user_embs)
            # Exclude pairs with cumulative VC time >= threshold (known contacts)
            results = [
                r for r in results
                if voice_seconds.get(str(r[0]), 0) < KNOWN_VC_SECONDS
            ]
            entries = build_similar_entries(
                results, self.bot,
                voice_seconds=voice_seconds,
                include_invite_games=True,
            )

            if not entries:
                await interaction.followup.send(
                    "新しい通話相手候補が見つかりませんでした。"
                    "（通話実績のない類似プレイヤーがいないか、記録が不足しています）")
                return

            view = PlayerMatchLayout(
                interaction.user.display_name,
                days,
                entries,
                heading=HEADING_DISCOVER,
                intro=format_discover_intro(
                    interaction.user.display_name,
                    days,
                    KNOWN_VC_SECONDS // 60,
                ),
                footer=FOOTER_DISCOVER,
                accent_color=discord.Color.teal(),
            )
            await send_player_match_view(
                interaction.followup.send, view, wait=True)

        except Exception as e:
            print(f"Error in /discover: {e}")
            await interaction.followup.send(f"エラーが発生しました: {e}")

    @commands.command(name='recommend')
    async def recommend_games(self, ctx, days: int = 30, top_k: int = 5):
        """Recommend games via hybrid collaborative + content filtering."""
        try:
            conn = sqlite3.connect(DB_PATH, timeout=10)
            user_ids, all_games, game_mat, hour_mat = _build_user_vectors(
                conn.cursor(), days)
            conn.close()

            if str(ctx.author.id) not in user_ids:
                await ctx.send(embed=discord.Embed(
                    title="プレイ記録なし",
                    description=f"過去{days}日間のプレイ記録が見つかりませんでした。",
                    color=discord.Color.orange()))
                return

            me = user_ids.index(str(ctx.author.id))
            unplayed = [j for j, v in enumerate(game_mat[me]) if v == 0]
            if not unplayed:
                await ctx.send("このサーバーで記録されているゲームはすべてプレイ済みです！")
                return

            user_embs = [
                _build_user_embedding(game_mat[i], all_games)
                for i in range(len(user_ids))
            ]

            sim_scores = {}
            for i, uid in enumerate(user_ids):
                if uid == str(ctx.author.id):
                    continue
                sg = _cosine_similarity(game_mat[me], game_mat[i])
                sh = _cosine_similarity(hour_mat[me], hour_mat[i])
                sc = _cosine_similarity(user_embs[me], user_embs[i])
                sim_scores[i] = sg * 0.3 + sh * 0.2 + sc * 0.5

            rec_cf = {}
            for j in unplayed:
                # log1p playtime so heavy users do not dominate CF
                s = sum(
                    sim * np.log1p(game_mat[i, j])
                    for i, sim in sim_scores.items() if sim > 0
                )
                if s > 0:
                    rec_cf[j] = s

            if not rec_cf:
                await ctx.send("推薦できるゲームが見つかりませんでした。")
                return

            max_cf = max(rec_cf.values()) if rec_cf else 1

            final_rec = []
            for j, cf_raw in rec_cf.items():
                cf_score = cf_raw / max_cf

                game_name = all_games[j]
                cb_score = 0.0
                if game_name in GAME_EMBEDDINGS:
                    cb_score = _cosine_similarity(
                        user_embs[me], GAME_EMBEDDINGS[game_name])

                total_score = cf_score * 0.5 + max(0, cb_score) * 0.5
                final_rec.append((j, total_score, cf_score, cb_score))

            final_rec.sort(key=lambda x: x[1], reverse=True)
            max_total = final_rec[0][1] if final_rec else 1

            embed = discord.Embed(
                title="おすすめのゲーム",
                description=(
                    f"**{ctx.author.display_name}** さんへのハイブリッド推薦（過去{days}日）\n"
                    "スコア = フレンドのプレイ状況50% ＋ ジャンルの一致度50%"
                ),
                color=discord.Color.green())

            for j, total, cf, cb in final_rec[:top_k]:
                pct = int(total / max_total * 100) if max_total > 0 else 0

                players = [
                    (self.bot.get_user(int(user_ids[i])), sim_scores[i])
                    for i in sim_scores if game_mat[i, j] > 0
                ]
                players = [p for p in players if p[0]]
                players.sort(key=lambda x: x[1], reverse=True)

                names = ', '.join(p[0].display_name for p in players[:3])
                if len(players) > 3:
                    names += f' 他{len(players)-3}人'

                store_md = store_link_markdown(all_games[j])
                value = (
                    f"{progress_bar(pct)} **{pct}%**\n"
                    f"流行度(CF): {int(cf*100)}% / ジャンル(CB): {int(max(0, cb)*100)}%\n"
                    f"プレイ中: {names or 'なし'}"
                )
                if store_md:
                    value += f"\n{store_md}"

                embed.add_field(
                    name=f"{ICON_FIELD}{all_games[j]}",
                    value=value,
                    inline=False)

            embed.set_footer(text="ハイブリッド推薦（協調フィルタリング ＋ コンテンツベース）")
            await ctx.send(embed=embed)

        except Exception as e:
            print(f"Error in !recommend: {e}")
            await ctx.send(f"エラーが発生しました: {e}")

    @commands.command(name='dummy_similar')
    async def dummy_similar(self, ctx):
        """[Dummy] similar UI via Components V2 (no DB / no profile Select)."""
        dummy_entries = [
            {
                'user_id': 1,
                'display_name': 'kurara_ra',
                'pct': 85, 'sg': 80, 'sh': 92, 'sc': 50,
                'common': 'Counter-Strike 2, Apex Legends',
                'badge': '通話実績あり（累計2.5時間）',
                'avatar_url': _DEFAULT_AVATAR_URL,
            },
            {
                'user_id': 2,
                'display_name': 'test_gamer',
                'pct': 62, 'sg': 70, 'sh': 50, 'sc': 30,
                'common': 'Stardew Valley',
                'avatar_url': 'https://cdn.discordapp.com/embed/avatars/1.png',
            },
            {
                'user_id': 3,
                'display_name': 'pro_player',
                'pct': 45, 'sg': 30, 'sh': 67, 'sc': 20,
                'common': 'Genshin Impact',
                'badge': '通話実績あり（累計45分）',
                'avatar_url': 'https://cdn.discordapp.com/embed/avatars/2.png',
            },
        ]
        view = PlayerMatchLayout(
            ctx.author.display_name,
            30,
            dummy_entries,
            footer=FOOTER_SIMILAR_DUMMY,
            enable_profile_select=False,
        )
        await send_player_match_view(ctx.send, view)

    @commands.command(name='dummy_discover')
    async def dummy_discover(self, ctx):
        """[Dummy] discover UI via Components V2 (no DB / no profile Select)."""
        dummy_entries = [
            {
                'user_id': 1,
                'display_name': 'new_friend',
                'pct': 78, 'sg': 72, 'sh': 85, 'sc': 70,
                'common': 'Counter-Strike 2, Apex Legends, Stardew Valley',
                'invite': 'Counter-Strike 2, Apex Legends',
                'avatar_url': _DEFAULT_AVATAR_URL,
            },
            {
                'user_id': 2,
                'display_name': 'night_owl',
                'pct': 55, 'sg': 40, 'sh': 90, 'sc': 45,
                'common': 'Counter-Strike 2',
                'invite': 'Counter-Strike 2',
                'avatar_url': 'https://cdn.discordapp.com/embed/avatars/1.png',
            },
            {
                'user_id': 3,
                'display_name': 'casual_gamer',
                'pct': 41, 'sg': 50, 'sh': 30, 'sc': 40,
                'common': 'Stardew Valley, Minecraft',
                'invite': 'Stardew Valley',
                'avatar_url': 'https://cdn.discordapp.com/embed/avatars/2.png',
            },
        ]
        view = PlayerMatchLayout(
            ctx.author.display_name,
            30,
            dummy_entries,
            heading=HEADING_DISCOVER,
            intro=format_discover_intro(
                ctx.author.display_name, 30, KNOWN_VC_SECONDS // 60),
            footer=FOOTER_DISCOVER_DUMMY,
            accent_color=discord.Color.teal(),
            enable_profile_select=False,
        )
        await send_player_match_view(ctx.send, view)

    @commands.command(name='dummy_recommend')
    async def dummy_recommend(self, ctx):
        """[Dummy] recommend games."""
        embed = discord.Embed(
            title="おすすめのゲーム",
            description=(
                f"**{ctx.author.display_name}** さんへのハイブリッド推薦（過去30日）\n"
                "スコア = フレンドのプレイ状況50% ＋ ジャンルの一致度50%"
            ),
            color=discord.Color.green())

        embed.add_field(
            name=f"{ICON_FIELD}Counter-Strike 2",
            value=(
                f"{progress_bar(95)} **95%**\n"
                "流行度(CF): 80% / ジャンル(CB): 100%\n"
                "プレイ中: kurara_ra, test_gamer\n"
                "[Steamストア](https://store.steampowered.com/app/730)"
            ),
            inline=False)
        embed.add_field(
            name=f"{ICON_FIELD}Apex Legends",
            value=(
                f"{progress_bar(78)} **78%**\n"
                "流行度(CF): 90% / ジャンル(CB): 66%\n"
                "プレイ中: pro_player, user123\n"
                "[Steamストア](https://store.steampowered.com/app/1172470)"
            ),
            inline=False)
        embed.add_field(
            name=f"{ICON_FIELD}League of Legends",
            value=(
                f"{progress_bar(52)} **52%**\n"
                "流行度(CF): 100% / ジャンル(CB): 4%\n"
                "プレイ中: kurara_ra"
            ),
            inline=False)

        embed.set_footer(text="ハイブリッド推薦（ダミーデータ）")
        await ctx.send(embed=embed)
