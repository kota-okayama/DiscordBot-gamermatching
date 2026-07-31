"""LfgCog: /lfg recruitment panel, join buttons, data-driven target DMs."""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.recommender_cog import (
    DB_PATH,
    GAME_EMBEDDINGS,
    KNOWN_VC_SECONDS,
    _build_user_embedding,
    _build_user_vectors,
    _cosine_similarity,
    _get_voice_co_seconds,
)
from cogs.game_metadata import (
    lookup_game_metadata,
    resolve_game_image_url,
    store_link_markdown,
)
from cogs.ui_constants import ICON_BULLET, ICON_FIELD, LOG_OK, LOG_VC, NO_MENTIONS

# Fixed samples for !dummy_lfg (DB-independent appearance check)
_DUMMY_STEAM_HEADER = (
    'https://shared.akamai.steamstatic.com/store_item_assets/'
    'steam/apps/730/header.jpg'
)
_DUMMY_DISCORD_ICON = (
    'https://cdn.discordapp.com/app-icons/'
    '356875217203560458/f1f15f641188b3b0c6430deb58e6c1c1.png'
)

# --- Tunable thresholds (start strict; relax later if needed) ---
DAYS_WINDOW = 30
MIN_GAME_SECONDS = 30 * 60
CLOSE_FRIEND_VC_SECONDS = 1800 * 60  # 1800 minutes
EMBEDDING_SIM_MIN = 0.95
GAME_REF_SECONDS = 10 * 3600  # log1p normalize reference (~10h)
COMPAT_MIN = 0.4
W_GAME, W_TIME, W_FRIEND, W_COMPAT = 0.35, 0.25, 0.25, 0.15
NOTIFY_HARD_CAP = 10
# Notify near needed (capacity) with a small buffer; was min(10, max(needed*2, 5)).
NOTIFY_BUFFER = 2
MIN_NOTIFY_SCORE = 0.65  # played the LFG title (or strong game component)
MIN_NOTIFY_SCORE_UNPLAYED = 0.575  # never played LFG title (close-friend / compat-only)

# close_friend_new_game is only for casual/party titles (skill-gap games excluded).
# Discord activity names (lowercased exact match) plus substring rules below.
CASUAL_DISCORD_ALLOWLIST = {
    'minecraft',
    '7 days to die',
    'stardew valley',
    'among us',
    'golf with your friends',
    'golf with friends',
    'it takes two',
    'gang beasts',
    'party animals',
    'pummel party',
    'overcooked!',
    'overcooked! 2',
    'unrailed!',
    "don't starve together",
    'terraria',
    'lethal company',
    'content warning',
    'palworld',
    'valheim',
    'core keeper',
}

REASON_LABELS = {
    'close_friend_new_game': '超仲良し（カジュアル／未プレイ招待）',
    'friend_same_game': '仲良し＋同じゲームの実績あり',
    'same_game_time': '同じゲーム＋時間帯が近い',
    'compat_time': 'プレイ相性が近く時間帯も合う',
    'similar_title': '近いゲームの実績あり',
}


def _lookup_game_meta(game_name: str) -> Optional[tuple[list[str], list[str]]]:
    """Resolve Steam genres/categories via shared lookup_game_metadata."""
    meta = lookup_game_metadata(game_name)
    if not meta:
        return None
    return (list(meta.get('genres') or []), list(meta.get('categories') or []))


def _is_casual_or_party_game(game_name: str) -> bool:
    """Whether close-friend unplayed invites are allowed for this LFG title.

    Steam rule:
      positive = genre カジュアル OR Remote Play Together OR split-screen co-op
      block    = (PvP or オンラインPvP) and not genre カジュアル
    Discord allowlist remains a fallback for titles missing / poorly tagged in meta.
    """
    key = (game_name or '').strip().lower()
    if not key:
        return False
    if key in CASUAL_DISCORD_ALLOWLIST:
        return True
    if 'jackbox' in key:
        return True

    meta = _lookup_game_meta(game_name)
    if not meta:
        return False
    genres, cats = meta
    has_casual = any('カジュアル' in g for g in genres)
    has_rpt = any('Remote Play Together' in c for c in cats)
    has_couch_coop = any('共有／分割画面での協力プレイ' in c for c in cats)
    has_pvp = any(
        c == 'PvP' or 'オンラインPvP' in c or '共有／分割画面でのPvP' in c
        for c in cats
    )
    positive = has_casual or has_rpt or has_couch_coop
    if not positive:
        return False
    # Party-PvP (Among Us etc.) keeps カジュアル; hardcore PvP without it is blocked
    if has_pvp and not has_casual:
        return False
    return True


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec='seconds')


PLAY_AT_FREEFORM_FALLBACK_MINUTES = 30
PLAY_AT_MAX_LEN = 100
COMMENT_MAX_LEN = 200
# Required slash options still need a value in Discord UI; these mean "omit".
_BLANK_OPTION_TOKENS = frozenset({
    '-', 'ー', 'なし', '無し', 'なし。', 'n/a', 'na', 'none', 'null', '.',
})


def _is_blank_option(text: Optional[str]) -> bool:
    raw = (text or '').strip()
    if not raw:
        return True
    return raw.lower() in _BLANK_OPTION_TOKENS


def _parse_play_at(text: str, now: Optional[datetime] = None) -> datetime:
    """Parse HH:MM or YYYY-MM-DD HH:MM into a local datetime."""
    now = now or _now()
    text = text.strip()
    for fmt in ('%Y-%m-%d %H:%M', '%Y/%m/%d %H:%M'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        t = datetime.strptime(text, '%H:%M').time()
    except ValueError as e:
        raise ValueError(
            '時刻は HH:MM または YYYY-MM-DD HH:MM で指定してください'
        ) from e
    candidate = now.replace(
        hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if candidate < now - timedelta(minutes=5):
        candidate += timedelta(days=1)
    return candidate


def _resolve_play_at(
    text: Optional[str], now: Optional[datetime] = None
) -> tuple[datetime, str]:
    """Resolve play_at for scoring + storage.

    Blank /「なし」など => now+30min (ISO).
    Parseable times become ISO (scoring uses that datetime).
    Free-form text is stored as-is; scoring falls back to now+30min.
    """
    now = now or _now()
    if _is_blank_option(text):
        dt = now + timedelta(minutes=PLAY_AT_FREEFORM_FALLBACK_MINUTES)
        return dt, _iso(dt)
    raw = (text or '').strip()
    if len(raw) > PLAY_AT_MAX_LEN:
        raise ValueError(f'予定は{PLAY_AT_MAX_LEN}文字以内で指定してください')
    try:
        dt = _parse_play_at(raw, now=now)
        return dt, _iso(dt)
    except ValueError:
        return now + timedelta(minutes=PLAY_AT_FREEFORM_FALLBACK_MINUTES), raw


def _score_dt_from_stored(
    stored: str, now: Optional[datetime] = None
) -> datetime:
    """Datetime used for time-band scoring from a stored play_at value."""
    now = now or _now()
    try:
        return datetime.fromisoformat(stored)
    except ValueError:
        pass
    try:
        return _parse_play_at(stored, now=now)
    except ValueError:
        return now + timedelta(minutes=PLAY_AT_FREEFORM_FALLBACK_MINUTES)


def _play_at_display(stored: str) -> str:
    """Human-readable play_at for panel / DM / preview."""
    try:
        return datetime.fromisoformat(stored).strftime('%m/%d %H:%M')
    except ValueError:
        return stored


def _normalize_comment(text: Optional[str]) -> Optional[str]:
    """Host comment for panel / DM (None if blank /「なし」)."""
    if _is_blank_option(text):
        return None
    raw = (text or '').strip()
    if len(raw) > COMMENT_MAX_LEN:
        raise ValueError(f'コメントは{COMMENT_MAX_LEN}文字以内で指定してください')
    return raw


def _game_duration_seconds(cursor, user_id: str, game_name: str, days: int) -> int:
    """Sum playtime for a title; ongoing sessions (end_time IS NULL) count to now."""
    cursor.execute(
        '''
        SELECT start_time, end_time, duration
        FROM game_sessions
        WHERE user_id=? AND game_name=?
          AND datetime(start_time) > datetime('now', ?)
        ''',
        (user_id, game_name, f'-{days} days'),
    )
    total = 0
    now = _now()
    for start_s, end_s, dur in cursor.fetchall():
        if end_s is None:
            try:
                start = datetime.fromisoformat(start_s)
                total += max(0, int((now - start).total_seconds()))
            except ValueError:
                pass
        else:
            total += int(dur or 0)
    return total


def _hour_band_count(cursor, user_id: str, hour: int, days: int) -> int:
    """Count session starts in hour±1 over the window."""
    hours = {(hour - 1) % 24, hour % 24, (hour + 1) % 24}
    cursor.execute(
        '''
        SELECT CAST(strftime('%H', start_time) AS INTEGER) AS h, COUNT(*)
        FROM game_sessions
        WHERE user_id=? AND datetime(start_time) > datetime('now', ?)
        GROUP BY h
        ''',
        (user_id, f'-{days} days'),
    )
    total = 0
    for h, cnt in cursor.fetchall():
        if h in hours:
            total += int(cnt)
    return total


def _norm_game(seconds: int) -> float:
    if seconds <= 0:
        return 0.0
    return min(1.0, math.log1p(seconds) / math.log1p(GAME_REF_SECONDS))


def _norm_time(count: int) -> float:
    return min(1.0, count / 3.0)


def _norm_friend(vc_seconds: int) -> float:
    return min(1.0, vc_seconds / float(CLOSE_FRIEND_VC_SECONDS))


def _pick_reason(
    *,
    game_sec: int,
    time_count: int,
    vc_sec: int,
    compat: float,
    via_embedding: bool,
    close_new_allowed: bool,
) -> str:
    if via_embedding:
        return 'similar_title'
    if (
        close_new_allowed
        and vc_sec >= CLOSE_FRIEND_VC_SECONDS
        and game_sec < MIN_GAME_SECONDS
        and time_count >= 1
    ):
        return 'close_friend_new_game'
    if vc_sec >= KNOWN_VC_SECONDS and game_sec >= MIN_GAME_SECONDS:
        return 'friend_same_game'
    if game_sec >= MIN_GAME_SECONDS and time_count >= 1:
        return 'same_game_time'
    if compat >= COMPAT_MIN and time_count >= 1:
        return 'compat_time'
    return 'same_game_time'


def _neighbor_titles(game_name: str, limit: int = 2) -> list[tuple[str, float]]:
    if game_name not in GAME_EMBEDDINGS or not GAME_EMBEDDINGS:
        return []
    target = GAME_EMBEDDINGS[game_name]
    scored = []
    for name, vec in GAME_EMBEDDINGS.items():
        if name == game_name:
            continue
        sim = _cosine_similarity(target, vec)
        if sim >= EMBEDDING_SIM_MIN:
            scored.append((name, sim))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]


async def _game_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Suggest game_sessions titles (Steam / non-Steam alike).

    Filter in SQL so titles beyond alphabetical top-N (e.g. osu!) still appear.
    When the input is empty, rank by recent play frequency.
    Must finish quickly (Discord autocomplete deadline ~3s).
    """
    try:
        conn = sqlite3.connect(DB_PATH, timeout=2)
        cur = conn.cursor()
        q = (current or '').strip()
        # Escape LIKE wildcards in user input
        if q:
            like = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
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
        print(f'LfgCog: game autocomplete failed: {e}')
        return []


class LfgPanelView(discord.ui.View):
    """Persistent join / leave / close controls for one LFG session."""

    def __init__(self, cog: 'LfgCog', lfg_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.lfg_id = lfg_id
        self.join_button.custom_id = f'lfg:join:{lfg_id}'
        self.leave_button.custom_id = f'lfg:leave:{lfg_id}'
        self.close_button.custom_id = f'lfg:close:{lfg_id}'

    @discord.ui.button(label='参加', style=discord.ButtonStyle.success)
    async def join_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.handle_join(interaction, self.lfg_id)

    @discord.ui.button(label='キャンセル', style=discord.ButtonStyle.secondary)
    async def leave_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.handle_leave(interaction, self.lfg_id)

    @discord.ui.button(label='募集終了', style=discord.ButtonStyle.danger)
    async def close_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.handle_close_button(interaction, self.lfg_id)


class LfgDmInviteView(discord.ui.View):
    """DM CTA: link button to the guild recruitment panel (join there)."""

    def __init__(self, jump_url: str):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(
            label='参加する',
            style=discord.ButtonStyle.link,
            url=jump_url,
        ))


def format_target_dm_content(
    *,
    game_name: str,
    play_disp: str,
    host_label: str,
    capacity: int,
    remaining: int,
    comment: Optional[str] = None,
    jump_url: Optional[str] = None,
) -> str:
    """Build LFG target DM body (no reason/score labels)."""
    rem = max(0, int(remaining))
    cap = max(0, int(capacity))
    lines = [
        f'**{game_name}** のメンバー募集があります',
    ]
    store_md = store_link_markdown(game_name)
    if store_md:
        lines.append(f'{ICON_BULLET}{store_md}')
    lines.extend([
        f'{ICON_BULLET}ホスト: {host_label}',
        f'{ICON_BULLET}予定: {play_disp}',
        f'{ICON_BULLET}残り枠: {rem}/{cap}（ホスト除く）',
    ])
    if comment:
        lines.append(f'{ICON_BULLET}コメント: {comment}')
    if jump_url:
        lines.append(f'{ICON_BULLET}下のボタン、またはパネルへ: {jump_url}')
    else:
        lines.append(f'{ICON_BULLET}下のボタンからパネルを開いて参加できます')
    return '\n'.join(lines)


def _apply_game_image(
    embed: discord.Embed,
    game_name: str,
    image_url: Optional[str] = None,
) -> None:
    """Attach game art as embed image (larger than thumbnail). None resolves; '' skips."""
    if image_url is None:
        url = resolve_game_image_url(game_name)
    else:
        url = (image_url or '').strip() or None
    if url:
        embed.set_image(url=url)


def build_target_dm_embed(
    *,
    game_name: str,
    play_disp: str,
    host_label: str,
    capacity: int,
    remaining: int,
    comment: Optional[str] = None,
    jump_url: Optional[str] = None,
    image_url: Optional[str] = None,
) -> discord.Embed:
    """LFG target DM as embed (same body elements; no reason/score)."""
    body = format_target_dm_content(
        game_name=game_name,
        play_disp=play_disp,
        host_label=host_label,
        capacity=capacity,
        remaining=remaining,
        comment=comment,
        jump_url=jump_url,
    )
    embed = discord.Embed(description=body, color=discord.Color.green())
    _apply_game_image(embed, game_name, image_url)
    return embed


class LfgCog(commands.Cog, name='LFG'):

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._views_restored = False
        self._commands_synced = False
        self._init_db()
        self._close_ticker.start()
        self._notify_ticker.start()

    def cog_unload(self):
        self._close_ticker.cancel()
        self._notify_ticker.cancel()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(DB_PATH, timeout=10)

    def _init_db(self):
        conn = self._conn()
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS lfg_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                message_id TEXT,
                host_user_id TEXT NOT NULL,
                game_name TEXT NOT NULL,
                capacity INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                voice_channel_id TEXT,
                play_at TEXT NOT NULL,
                closes_at TEXT,
                closed_at TEXT,
                close_reason TEXT,
                created_at TEXT NOT NULL
            )
        ''')
        c.execute('''
            CREATE TABLE IF NOT EXISTS lfg_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lfg_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                joined_at TEXT NOT NULL,
                left_at TEXT,
                FOREIGN KEY (lfg_id) REFERENCES lfg_sessions(id)
            )
        ''')
        c.execute('''
            CREATE TABLE IF NOT EXISTS lfg_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lfg_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                score REAL NOT NULL,
                reason TEXT NOT NULL,
                detail TEXT,
                notified_at TEXT NOT NULL,
                delivery TEXT NOT NULL,
                UNIQUE (lfg_id, user_id),
                FOREIGN KEY (lfg_id) REFERENCES lfg_sessions(id)
            )
        ''')
        c.execute(
            'CREATE INDEX IF NOT EXISTS idx_lfg_sessions_guild_status '
            'ON lfg_sessions(guild_id, status)'
        )
        c.execute(
            'CREATE INDEX IF NOT EXISTS idx_lfg_sessions_voice '
            'ON lfg_sessions(voice_channel_id, status)'
        )
        # Optional columns added after initial schema
        cols = [r[1] for r in c.execute('PRAGMA table_info(lfg_sessions)')]
        if 'role_id' not in cols:
            c.execute('ALTER TABLE lfg_sessions ADD COLUMN role_id TEXT')
        if 'notify_at' not in cols:
            c.execute('ALTER TABLE lfg_sessions ADD COLUMN notify_at TEXT')
        if 'dm_sent_at' not in cols:
            c.execute('ALTER TABLE lfg_sessions ADD COLUMN dm_sent_at TEXT')
        if 'comment' not in cols:
            c.execute('ALTER TABLE lfg_sessions ADD COLUMN comment TEXT')
        conn.commit()
        conn.close()
        print(f'{LOG_OK} LfgCog: DB tables ready')

    @commands.Cog.listener()
    async def on_ready(self):
        if not self._views_restored:
            self._views_restored = True
            conn = self._conn()
            rows = conn.execute(
                "SELECT id FROM lfg_sessions WHERE status='open'"
            ).fetchall()
            conn.close()
            for (lfg_id,) in rows:
                self.bot.add_view(LfgPanelView(self, lfg_id))
            print(f'{LOG_OK} LfgCog: restored {len(rows)} open LFG view(s)')

        # Guild sync so /lfg option changes (autocomplete, role) show up without waiting
        # for global command propagation on every Discord client.
        if self._commands_synced:
            return
        self._commands_synced = True
        try:
            # Avoid racing RecommenderCog's global tree.sync(); only push to guilds.
            import asyncio
            await asyncio.sleep(2)
            for guild in self.bot.guilds:
                self.bot.tree.copy_global_to(guild=guild)
                synced = await self.bot.tree.sync(guild=guild)
                print(
                    f'{LOG_OK} LfgCog: guild command sync '
                    f'{guild.name}: {len(synced)}'
                )
        except Exception as e:
            print(f'LfgCog: command sync failed: {e}')

    # ----- panel helpers -----

    def _active_count(self, cursor, lfg_id: int) -> int:
        cursor.execute(
            'SELECT COUNT(*) FROM lfg_participants '
            'WHERE lfg_id=? AND left_at IS NULL',
            (lfg_id,),
        )
        return int(cursor.fetchone()[0])

    def _participant_ids(self, cursor, lfg_id: int) -> list[str]:
        cursor.execute(
            'SELECT user_id FROM lfg_participants '
            'WHERE lfg_id=? AND left_at IS NULL ORDER BY joined_at',
            (lfg_id,),
        )
        return [r[0] for r in cursor.fetchall()]

    def _get_session(self, cursor, lfg_id: int) -> Optional[sqlite3.Row]:
        cursor.row_factory = sqlite3.Row
        cursor.execute('SELECT * FROM lfg_sessions WHERE id=?', (lfg_id,))
        return cursor.fetchone()

    def build_panel_embed(
        self,
        *,
        game_name: str,
        host_id: str,
        capacity: int,
        play_at: str,
        participant_ids: list[str],
        voice_channel_id: Optional[str],
        closes_at: Optional[str],
        status: str = 'open',
        guild: Optional[discord.Guild] = None,
        role_id: Optional[str] = None,
        notify_at: Optional[str] = None,
        dm_sent_at: Optional[str] = None,
        comment: Optional[str] = None,
        image_url: Optional[str] = None,
    ) -> discord.Embed:
        joined = len(participant_ids)
        color = discord.Color.green() if status == 'open' else discord.Color.dark_grey()
        desc = f'**{game_name}**'
        store_md = store_link_markdown(game_name)
        if store_md:
            desc += f'\n{store_md}'
        embed = discord.Embed(
            title='メンバー募集',
            description=desc,
            color=color,
        )
        _apply_game_image(embed, game_name, image_url)
        host_label = f'<@{host_id}>'
        lines = [f'{ICON_BULLET}{host_label}（ホスト）']
        for uid in participant_ids:
            name = f'<@{uid}>'
            if guild:
                m = guild.get_member(int(uid))
                if m:
                    name = m.mention
            lines.append(f'{ICON_BULLET}{name}')
        embed.add_field(
            name=f'{ICON_FIELD}参加者 {joined}/{capacity}（ホスト除く）',
            value='\n'.join(lines) if lines else 'なし',
            inline=False,
        )
        if comment:
            embed.add_field(
                name=f'{ICON_FIELD}コメント',
                value=comment,
                inline=False,
            )
        embed.add_field(
            name=f'{ICON_FIELD}予定時刻',
            value=_play_at_display(play_at),
            inline=True,
        )
        if voice_channel_id:
            embed.add_field(
                name=f'{ICON_FIELD}VC',
                value=f'<#{voice_channel_id}>',
                inline=True,
            )
        else:
            embed.add_field(
                name=f'{ICON_FIELD}VC',
                value='未紐付け（手動で終了してください）',
                inline=True,
            )
        if role_id:
            embed.add_field(
                name=f'{ICON_FIELD}通知対象ロール',
                value=f'<@&{role_id}>',
                inline=True,
            )
        if closes_at:
            try:
                c_dt = datetime.fromisoformat(closes_at)
                embed.add_field(
                    name=f'{ICON_FIELD}自動終了',
                    value=c_dt.strftime('%m/%d %H:%M'),
                    inline=True,
                )
            except ValueError:
                pass
        if notify_at and not dm_sent_at:
            try:
                n_dt = datetime.fromisoformat(notify_at)
                embed.add_field(
                    name=f'{ICON_FIELD}DM通知予定',
                    value=n_dt.strftime('%m/%d %H:%M'),
                    inline=True,
                )
            except ValueError:
                pass
        if status != 'open':
            embed.set_footer(text='この募集は終了しました')
        else:
            embed.set_footer(text='参加ボタンで申し込み / ホストは募集終了でクローズ')
        return embed

    async def _refresh_panel(self, lfg_id: int, *, disable: bool = False):
        conn = self._conn()
        cur = conn.cursor()
        row = self._get_session(cur, lfg_id)
        if row is None:
            conn.close()
            return
        pids = self._participant_ids(cur, lfg_id)
        conn.close()

        channel = self.bot.get_channel(int(row['channel_id']))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(row['channel_id']))
            except discord.HTTPException:
                return
        if not row['message_id']:
            return
        try:
            msg = await channel.fetch_message(int(row['message_id']))
        except discord.HTTPException:
            return

        guild = self.bot.get_guild(int(row['guild_id']))
        role_id = None
        notify_at = None
        dm_sent_at = None
        comment = None
        try:
            role_id = row['role_id']
        except (KeyError, IndexError):
            role_id = None
        try:
            notify_at = row['notify_at']
        except (KeyError, IndexError):
            notify_at = None
        try:
            dm_sent_at = row['dm_sent_at']
        except (KeyError, IndexError):
            dm_sent_at = None
        try:
            comment = row['comment']
        except (KeyError, IndexError):
            comment = None
        embed = self.build_panel_embed(
            game_name=row['game_name'],
            host_id=row['host_user_id'],
            capacity=row['capacity'],
            play_at=row['play_at'],
            participant_ids=pids,
            voice_channel_id=row['voice_channel_id'],
            closes_at=row['closes_at'],
            status=row['status'],
            guild=guild,
            role_id=role_id,
            notify_at=notify_at,
            dm_sent_at=dm_sent_at,
            comment=comment,
        )
        view = LfgPanelView(self, lfg_id)
        if disable or row['status'] != 'open':
            for child in view.children:
                child.disabled = True
        elif self._active_count_standalone(lfg_id) >= row['capacity']:
            for child in view.children:
                if getattr(child, 'custom_id', '').startswith('lfg:join:'):
                    child.disabled = True
        try:
            # Mentions in embed are re-parsed on edit unless suppressed
            await msg.edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException as e:
            print(f'LfgCog: panel edit failed id={lfg_id}: {e}')

    def _active_count_standalone(self, lfg_id: int) -> int:
        conn = self._conn()
        n = self._active_count(conn.cursor(), lfg_id)
        conn.close()
        return n

    # ----- targeting -----

    def _compat_map(
        self, host_id: str, member_ids: list[str]
    ) -> dict[str, float]:
        """compat score (similar formula) for host vs each member with history."""
        conn = self._conn()
        cur = conn.cursor()
        user_ids, all_games, game_mat, hour_mat = _build_user_vectors(
            cur, DAYS_WINDOW)
        conn.close()
        if host_id not in user_ids:
            return {uid: 0.0 for uid in member_ids}
        me = user_ids.index(host_id)
        user_embs = [
            _build_user_embedding(game_mat[i], all_games)
            for i in range(len(user_ids))
        ]
        out = {uid: 0.0 for uid in member_ids}
        for i, uid in enumerate(user_ids):
            if uid == host_id or uid not in out:
                continue
            sg = _cosine_similarity(game_mat[me], game_mat[i])
            sh = _cosine_similarity(hour_mat[me], hour_mat[i])
            sc = _cosine_similarity(user_embs[me], user_embs[i])
            out[uid] = sg * 0.3 + sh * 0.2 + sc * 0.5
        return out

    def select_notify_targets(
        self,
        *,
        host_id: str,
        guild_member_ids: list[str],
        game_name: str,
        play_at: datetime,
        capacity: int,
    ) -> list[dict]:
        """Return ranked notify candidates with score/reason/detail."""
        hour = play_at.hour
        # Unplayed / embedding invites only for casual-party LFG titles
        casual_title = _is_casual_or_party_game(game_name)
        close_new_allowed = casual_title
        conn = self._conn()
        cur = conn.cursor()
        voice = _get_voice_co_seconds(cur, host_id)
        compat = self._compat_map(host_id, guild_member_ids)

        def evaluate(uid: str, title: str, sim: float, via_emb: bool) -> Optional[dict]:
            if uid == host_id:
                return None
            # Skill / non-casual titles: never notify via embedding neighbors
            if via_emb and not casual_title:
                return None
            game_sec = _game_duration_seconds(cur, uid, title, DAYS_WINDOW)
            # For exact title, require min play when using game gate; embedding uses neighbor title
            time_count = _hour_band_count(cur, uid, hour, DAYS_WINDOW)
            vc_sec = int(voice.get(uid, 0))
            c = float(compat.get(uid, 0.0))

            if via_emb:
                if game_sec < MIN_GAME_SECONDS:
                    return None
                game_n = _norm_game(game_sec) * sim
            else:
                game_n = _norm_game(game_sec) if game_sec >= MIN_GAME_SECONDS else 0.0

            time_n = _norm_time(time_count)
            friend_n = _norm_friend(vc_sec)

            g_same = game_n > 0 and time_count >= 1 and not via_emb
            # Compat-without-play only for casual titles (skill games need title experience)
            g_compat = (
                casual_title
                and c >= COMPAT_MIN
                and time_count >= 1
                and not via_emb
            )
            g_friend_game = vc_sec >= KNOWN_VC_SECONDS and game_sec >= MIN_GAME_SECONDS
            g_close_new = (
                close_new_allowed
                and vc_sec >= CLOSE_FRIEND_VC_SECONDS
                and game_sec < MIN_GAME_SECONDS
                and time_count >= 1
                and not via_emb
            )
            g_emb = (
                casual_title
                and via_emb
                and game_n > 0
                and (
                    time_count >= 1
                    or vc_sec >= KNOWN_VC_SECONDS
                    or c >= COMPAT_MIN
                )
            )

            if not (g_same or g_compat or g_friend_game or g_close_new or g_emb):
                return None

            # Non-casual: must have played the LFG title (exact path only)
            if not casual_title and not via_emb and game_sec < MIN_GAME_SECONDS:
                return None

            score = (
                W_GAME * game_n
                + W_TIME * time_n
                + W_FRIEND * friend_n
                + W_COMPAT * c
            )
            # Separate floor: unplayed LFG title cannot exceed ~0.65 even if other terms are max
            if via_emb:
                min_score = MIN_NOTIFY_SCORE_UNPLAYED
            elif game_sec >= MIN_GAME_SECONDS:
                min_score = MIN_NOTIFY_SCORE
            else:
                min_score = MIN_NOTIFY_SCORE_UNPLAYED
            if score < min_score:
                return None
            reason = _pick_reason(
                game_sec=game_sec if not via_emb else 0,
                time_count=time_count,
                vc_sec=vc_sec,
                compat=c,
                via_embedding=via_emb,
                close_new_allowed=close_new_allowed,
            )
            if via_emb:
                reason = 'similar_title'
            detail = None
            if via_emb:
                detail = f'{title}|{sim:.3f}'
            return {
                'user_id': uid,
                'score': score,
                'reason': reason,
                'detail': detail,
                'via_embedding': via_emb,
            }

        exact: list[dict] = []
        for uid in guild_member_ids:
            hit = evaluate(uid, game_name, 1.0, False)
            if hit:
                exact.append(hit)
        exact.sort(key=lambda x: x['score'], reverse=True)

        notify_cap = min(NOTIFY_HARD_CAP, max(capacity + NOTIFY_BUFFER, 3))
        selected = exact[:notify_cap]
        selected_ids = {x['user_id'] for x in selected}

        # Weak embedding fill: casual titles only (skill games stay exact-title players)
        if casual_title and len(selected) < capacity:
            for neigh, sim in _neighbor_titles(game_name):
                for uid in guild_member_ids:
                    if uid in selected_ids:
                        continue
                    hit = evaluate(uid, neigh, sim, True)
                    if hit:
                        selected.append(hit)
                        selected_ids.add(uid)
                    if len(selected) >= notify_cap:
                        break
                if len(selected) >= notify_cap:
                    break
            selected.sort(key=lambda x: x['score'], reverse=True)
            selected = selected[:notify_cap]

        conn.close()
        return selected

    async def _resolve_host_label(self, host_id: str) -> str:
        try:
            user = self.bot.get_user(int(host_id)) or await self.bot.fetch_user(int(host_id))
            return user.display_name
        except Exception:
            return f'<@{host_id}>'

    async def _send_target_dms(
        self,
        lfg_id: int,
        game_name: str,
        play_disp: str,
        targets: list[dict],
        panel_message: discord.Message,
        *,
        host_id: str,
        capacity: int,
        joined: int = 0,
        comment: Optional[str] = None,
    ):
        conn = self._conn()
        cur = conn.cursor()
        sent = 0
        jump = panel_message.jump_url
        remaining = max(0, int(capacity) - int(joined))
        host_label = await self._resolve_host_label(host_id)
        # Reason/score stay in lfg_notifications + /lfg_preview only (not in DM).
        dm_embed = build_target_dm_embed(
            game_name=game_name,
            play_disp=play_disp,
            host_label=host_label,
            capacity=int(capacity),
            remaining=remaining,
            comment=comment,
            jump_url=jump,
        )
        for t in targets:
            uid = t['user_id']
            reason = t['reason']
            delivery = 'failed'
            try:
                user = self.bot.get_user(int(uid)) or await self.bot.fetch_user(int(uid))
                await user.send(
                    embed=dm_embed,
                    view=LfgDmInviteView(jump),
                    allowed_mentions=NO_MENTIONS,
                )
                delivery = 'sent'
                sent += 1
            except discord.Forbidden:
                delivery = 'dm_forbidden'
            except Exception as e:
                print(f'LfgCog: DM failed user={uid}: {e}')
                delivery = 'failed'
            try:
                cur.execute(
                    '''
                    INSERT OR IGNORE INTO lfg_notifications
                    (lfg_id, user_id, score, reason, detail, notified_at, delivery)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        lfg_id, uid, float(t['score']), reason,
                        t.get('detail'), _iso(_now()), delivery,
                    ),
                )
            except sqlite3.Error as e:
                print(f'LfgCog: notify log failed: {e}')
        conn.commit()
        conn.close()
        print(f'{LOG_OK} LfgCog: notified {sent}/{len(targets)} for lfg={lfg_id}')
        return sent

    def _mark_dm_sent(self, lfg_id: int) -> bool:
        """Claim DM dispatch for a session. Returns False if already claimed/closed."""
        conn = self._conn()
        cur = conn.cursor()
        cur.execute(
            '''
            UPDATE lfg_sessions
            SET dm_sent_at=?
            WHERE id=? AND status='open' AND dm_sent_at IS NULL
            ''',
            (_iso(_now()), lfg_id),
        )
        claimed = cur.rowcount > 0
        conn.commit()
        conn.close()
        return claimed

    async def _dispatch_scheduled_dms(self, lfg_id: int):
        """Send target DMs for a reserved notify_at (same select_notify_targets)."""
        conn = self._conn()
        cur = conn.cursor()
        row = self._get_session(cur, lfg_id)
        conn.close()
        if row is None or row['status'] != 'open':
            return
        try:
            if row['dm_sent_at']:
                return
        except (KeyError, IndexError):
            pass

        guild = self.bot.get_guild(int(row['guild_id']))
        if guild is None:
            print(f'LfgCog: scheduled DM deferred lfg={lfg_id} (guild missing)')
            return

        role = None
        role_id = None
        try:
            role_id = row['role_id']
        except (KeyError, IndexError):
            role_id = None
        if role_id:
            role = guild.get_role(int(role_id))

        play_dt = _score_dt_from_stored(row['play_at'])
        play_disp = _play_at_display(row['play_at'])
        try:
            comment = row['comment']
        except (KeyError, IndexError):
            comment = None

        channel = self.bot.get_channel(int(row['channel_id']))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(row['channel_id']))
            except discord.HTTPException as e:
                print(f'LfgCog: scheduled DM channel fetch failed lfg={lfg_id}: {e}')
                return
        if not row['message_id']:
            print(f'LfgCog: scheduled DM deferred lfg={lfg_id} (no message_id)')
            return
        try:
            msg = await channel.fetch_message(int(row['message_id']))
        except discord.HTTPException as e:
            print(f'LfgCog: scheduled DM message fetch failed lfg={lfg_id}: {e}')
            return

        # Claim after prep so transient fetch failures can retry next tick.
        if not self._mark_dm_sent(lfg_id):
            return

        host_id = row['host_user_id']
        capacity = int(row['capacity'])
        joined = self._active_count_standalone(lfg_id)
        member_ids = self._collect_guild_member_ids(guild, host_id, role=role)
        targets = self.select_notify_targets(
            host_id=host_id,
            guild_member_ids=member_ids,
            game_name=row['game_name'],
            play_at=play_dt,
            capacity=capacity,
        )
        sent = await self._send_target_dms(
            lfg_id, row['game_name'], play_disp, targets, msg,
            host_id=host_id,
            capacity=capacity,
            joined=joined,
            comment=comment,
        )
        await self._refresh_panel(lfg_id)
        print(
            f'{LOG_OK} LfgCog: scheduled DM dispatched lfg={lfg_id} '
            f'sent={sent}/{len(targets)}'
        )

    # ----- close -----

    async def close_lfg(self, lfg_id: int, reason: str) -> bool:
        conn = self._conn()
        cur = conn.cursor()
        row = self._get_session(cur, lfg_id)
        if row is None or row['status'] != 'open':
            conn.close()
            return False
        cur.execute(
            '''
            UPDATE lfg_sessions
            SET status='closed', closed_at=?, close_reason=?
            WHERE id=?
            ''',
            (_iso(_now()), reason, lfg_id),
        )
        conn.commit()
        conn.close()
        await self._refresh_panel(lfg_id, disable=True)
        print(f'{LOG_OK} LfgCog: closed lfg={lfg_id} reason={reason}')
        return True

    async def handle_join(self, interaction: discord.Interaction, lfg_id: int):
        conn = self._conn()
        cur = conn.cursor()
        row = self._get_session(cur, lfg_id)
        if row is None or row['status'] != 'open':
            conn.close()
            await interaction.response.send_message(
                'この募集は終了しています。', ephemeral=True)
            return
        uid = str(interaction.user.id)
        if uid == row['host_user_id']:
            conn.close()
            await interaction.response.send_message(
                'ホストは参加ボタンを使う必要はありません。', ephemeral=True)
            return
        cur.execute(
            'SELECT id FROM lfg_participants '
            'WHERE lfg_id=? AND user_id=? AND left_at IS NULL',
            (lfg_id, uid),
        )
        if cur.fetchone():
            conn.close()
            await interaction.response.send_message(
                'すでに参加しています。', ephemeral=True)
            return
        if self._active_count(cur, lfg_id) >= row['capacity']:
            conn.close()
            await interaction.response.send_message(
                '定員に達しています。', ephemeral=True)
            return
        cur.execute(
            'INSERT INTO lfg_participants (lfg_id, user_id, joined_at, left_at) '
            'VALUES (?, ?, ?, NULL)',
            (lfg_id, uid, _iso(_now())),
        )
        conn.commit()
        conn.close()
        await interaction.response.send_message('参加しました。', ephemeral=True)
        await self._refresh_panel(lfg_id)

    async def handle_leave(self, interaction: discord.Interaction, lfg_id: int):
        conn = self._conn()
        cur = conn.cursor()
        row = self._get_session(cur, lfg_id)
        if row is None or row['status'] != 'open':
            conn.close()
            await interaction.response.send_message(
                'この募集は終了しています。', ephemeral=True)
            return
        uid = str(interaction.user.id)
        cur.execute(
            'UPDATE lfg_participants SET left_at=? '
            'WHERE lfg_id=? AND user_id=? AND left_at IS NULL',
            (_iso(_now()), lfg_id, uid),
        )
        if cur.rowcount == 0:
            conn.close()
            await interaction.response.send_message(
                '参加していません。', ephemeral=True)
            return
        conn.commit()
        conn.close()
        await interaction.response.send_message('参加を取り消しました。', ephemeral=True)
        await self._refresh_panel(lfg_id)

    async def handle_close_button(
        self, interaction: discord.Interaction, lfg_id: int
    ):
        conn = self._conn()
        cur = conn.cursor()
        row = self._get_session(cur, lfg_id)
        conn.close()
        if row is None:
            await interaction.response.send_message(
                '募集が見つかりません。', ephemeral=True)
            return
        is_host = str(interaction.user.id) == row['host_user_id']
        is_admin = False
        if interaction.guild and isinstance(interaction.user, discord.Member):
            is_admin = interaction.user.guild_permissions.manage_messages
        if not (is_host or is_admin):
            await interaction.response.send_message(
                'ホストまたは管理者のみ終了できます。', ephemeral=True)
            return
        ok = await self.close_lfg(lfg_id, 'manual')
        if ok:
            await interaction.response.send_message(
                '募集を終了しました。', ephemeral=True)
        else:
            await interaction.response.send_message(
                'すでに終了しています。', ephemeral=True)

    # ----- voice / time close -----

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        # Close LFG when linked voice channel becomes empty of humans
        channels = set()
        if before.channel:
            channels.add(before.channel)
        if after.channel:
            channels.add(after.channel)
        for ch in channels:
            humans = [m for m in ch.members if not m.bot]
            if humans:
                continue
            conn = self._conn()
            rows = conn.execute(
                "SELECT id FROM lfg_sessions "
                "WHERE status='open' AND voice_channel_id=?",
                (str(ch.id),),
            ).fetchall()
            conn.close()
            for (lfg_id,) in rows:
                await self.close_lfg(lfg_id, 'voice_empty')
                print(
                    f'{LOG_VC} LfgCog: voice empty -> close lfg={lfg_id} '
                    f'#{ch.name}'
                )

    @tasks.loop(minutes=1)
    async def _close_ticker(self):
        now = _iso(_now())
        conn = self._conn()
        rows = conn.execute(
            "SELECT id FROM lfg_sessions "
            "WHERE status='open' AND closes_at IS NOT NULL "
            "AND datetime(closes_at) <= datetime(?)",
            (now,),
        ).fetchall()
        conn.close()
        for (lfg_id,) in rows:
            await self.close_lfg(lfg_id, 'time')

    @_close_ticker.before_loop
    async def _before_close_ticker(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def _notify_ticker(self):
        now = _iso(_now())
        conn = self._conn()
        rows = conn.execute(
            "SELECT id FROM lfg_sessions "
            "WHERE status='open' AND dm_sent_at IS NULL "
            "AND notify_at IS NOT NULL "
            "AND datetime(notify_at) <= datetime(?)",
            (now,),
        ).fetchall()
        conn.close()
        for (lfg_id,) in rows:
            await self._dispatch_scheduled_dms(lfg_id)

    @_notify_ticker.before_loop
    async def _before_notify_ticker(self):
        await self.bot.wait_until_ready()

    # ----- commands -----

    def _collect_guild_member_ids(
        self,
        guild: discord.Guild,
        host_id: str,
        role: Optional[discord.Role] = None,
    ) -> list[str]:
        """Guild members eligible for notify (optional role filter)."""
        out: list[str] = []
        for m in guild.members:
            if m.bot or str(m.id) == host_id:
                continue
            if role is not None and role not in m.roles:
                continue
            out.append(str(m.id))
        return out

    def _format_targets_preview(
        self,
        guild: discord.Guild,
        targets: list[dict],
        *,
        game: str,
        play_disp: str,
        needed: int,
        role: Optional[discord.Role] = None,
    ) -> discord.Embed:
        role_line = f' / ロール {role.mention}' if role else ''
        embed = discord.Embed(
            title='LFG 通知プレビュー（DMなし）',
            description=(
                f'**{game}** / 予定 {play_disp} / '
                f'必要 {needed}人{role_line}\n'
                f'候補 {len(targets)}人'
                f'（プレイ済≥{MIN_NOTIFY_SCORE}／未プレイ≥{MIN_NOTIFY_SCORE_UNPLAYED}／DMなし）'
            ),
            color=discord.Color.orange(),
        )
        if not targets:
            embed.add_field(
                name=f'{ICON_FIELD}結果',
                value='ゲートを通った候補がいませんでした。',
                inline=False,
            )
            return embed
        lines = []
        for i, t in enumerate(targets, 1):
            uid = t['user_id']
            member = guild.get_member(int(uid))
            name = member.display_name if member else uid
            label = REASON_LABELS.get(t['reason'], t['reason'])
            extra = ''
            if t.get('detail') and t['reason'] == 'similar_title':
                parts = str(t['detail']).split('|')
                if len(parts) == 2:
                    extra = f' / 近いゲーム:{parts[0]} ({float(parts[1])*100:.0f}%)'
            lines.append(
                f'{ICON_BULLET}**{i}.** {name} (`{uid}`)\n'
                f'　score={t["score"]:.3f} / {label}{extra}'
            )
        # Discord field value max 1024
        text = '\n'.join(lines)
        if len(text) > 1000:
            text = text[:1000] + '\n…'
        embed.add_field(name=f'{ICON_FIELD}通知候補', value=text, inline=False)
        return embed

    @app_commands.command(
        name='lfg_preview',
        description='通知候補だけ確認する（パネル作成・DMなし）',
    )
    @app_commands.describe(
        game='募集するゲーム名（入力すると候補がサジェストされます）',
        needed='ホストを除いて欲しい人数',
        play_at='予定（HH:MM / 日付時刻 / 自由文。「なし」で現在+30分）',
        role='通知対象をこのロール所持者に限定（未指定ならサーバー全体）',
    )
    @app_commands.autocomplete(game=_game_autocomplete)
    async def lfg_preview(
        self,
        interaction: discord.Interaction,
        game: str,
        needed: app_commands.Range[int, 1, 20],
        play_at: str,
        role: Optional[discord.Role] = None,
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                'サーバー内でのみ使用できます。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            play_dt, play_stored = _resolve_play_at(play_at)
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        play_disp = _play_at_display(play_stored)

        host_id = str(interaction.user.id)
        member_ids = self._collect_guild_member_ids(
            interaction.guild, host_id, role=role)
        targets = self.select_notify_targets(
            host_id=host_id,
            guild_member_ids=member_ids,
            game_name=game,
            play_at=play_dt,
            capacity=int(needed),
        )
        embed = self._format_targets_preview(
            interaction.guild, targets,
            game=game, play_disp=play_disp, needed=int(needed), role=role,
        )
        print(
            f'{LOG_OK} LfgCog: preview host={host_id} game={game} '
            f'role={role.id if role else None} targets={len(targets)} (no DM)'
        )
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )

    @app_commands.command(name='lfg', description='メンバー募集パネルを作成する')
    @app_commands.describe(
        game='募集するゲーム名（入力すると候補がサジェストされます）',
        needed='ホストを除いて欲しい人数',
        play_at='予定（HH:MM / 日付時刻 / 自由文。「なし」で現在+30分）',
        comment='補足コメント（ランク帯など。「なし」でコメント無し）',
        closes_in_minutes='指定分後に自動終了（未指定なら時刻終了なし）',
        dry_run='True のとき DM 通知だけスキップ（候補は ephemeral で表示）',
        role='通知対象をこのロール所持者に限定（未指定ならサーバー全体）',
        notify_at='DM送信予約時刻 (HH:MM または YYYY-MM-DD HH:MM)。未指定なら即時送信',
    )
    @app_commands.autocomplete(game=_game_autocomplete)
    async def lfg_create(
        self,
        interaction: discord.Interaction,
        game: str,
        needed: app_commands.Range[int, 1, 20],
        play_at: str,
        comment: str,
        closes_in_minutes: Optional[app_commands.Range[int, 5, 1440]] = None,
        dry_run: bool = False,
        role: Optional[discord.Role] = None,
        notify_at: Optional[str] = None,
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                'サーバー内でのみ使用できます。', ephemeral=True)
            return
        await interaction.response.defer()
        try:
            play_dt, play_stored = _resolve_play_at(play_at)
            comment_stored = _normalize_comment(comment)
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        play_disp = _play_at_display(play_stored)

        notify_dt: Optional[datetime] = None
        if notify_at is not None:
            try:
                notify_dt = _parse_play_at(notify_at)
            except ValueError as e:
                await interaction.followup.send(
                    f'notify_at: {e}', ephemeral=True)
                return

        host_id = str(interaction.user.id)
        conn = self._conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM lfg_sessions "
            "WHERE host_user_id=? AND guild_id=? AND status='open'",
            (host_id, str(interaction.guild.id)),
        )
        existing = cur.fetchone()
        if existing:
            conn.close()
            await interaction.followup.send(
                f'すでに募集中です（id={existing[0]}）。'
                '先に「募集終了」するか `/lfg_close` してください。',
                ephemeral=True,
            )
            return

        voice_id = None
        if isinstance(interaction.user, discord.Member):
            if interaction.user.voice and interaction.user.voice.channel:
                voice_id = str(interaction.user.voice.channel.id)

        closes_at = None
        if closes_in_minutes is not None:
            closes_at = _iso(_now() + timedelta(minutes=int(closes_in_minutes)))

        # Future notify_at => reserve; past/now/unspecified => send immediately.
        schedule_notify = bool(notify_dt and notify_dt > _now())
        notify_at_iso = _iso(notify_dt) if schedule_notify else None

        role_id = str(role.id) if role else None
        created = _iso(_now())
        cur.execute(
            '''
            INSERT INTO lfg_sessions (
                guild_id, channel_id, message_id, host_user_id, game_name,
                capacity, status, voice_channel_id, play_at, closes_at,
                closed_at, close_reason, created_at, role_id,
                notify_at, dm_sent_at, comment
            ) VALUES (?, ?, NULL, ?, ?, ?, 'open', ?, ?, ?, NULL, NULL, ?, ?, ?, NULL, ?)
            ''',
            (
                str(interaction.guild.id),
                str(interaction.channel_id),
                host_id,
                game,
                int(needed),
                voice_id,
                play_stored,
                closes_at,
                created,
                role_id,
                notify_at_iso,
                comment_stored,
            ),
        )
        lfg_id = cur.lastrowid
        conn.commit()
        conn.close()

        embed = self.build_panel_embed(
            game_name=game,
            host_id=host_id,
            capacity=int(needed),
            play_at=play_stored,
            participant_ids=[],
            voice_channel_id=voice_id,
            closes_at=closes_at,
            status='open',
            guild=interaction.guild,
            role_id=role_id,
            notify_at=notify_at_iso if schedule_notify else None,
            dm_sent_at=None,
            comment=comment_stored,
        )
        view = LfgPanelView(self, lfg_id)
        msg = await interaction.followup.send(
            embed=embed,
            view=view,
            allowed_mentions=NO_MENTIONS,
        )
        self.bot.add_view(view)

        conn = self._conn()
        conn.execute(
            'UPDATE lfg_sessions SET message_id=? WHERE id=?',
            (str(msg.id), lfg_id),
        )
        conn.commit()
        conn.close()

        member_ids = self._collect_guild_member_ids(
            interaction.guild, host_id, role=role)
        targets = self.select_notify_targets(
            host_id=host_id,
            guild_member_ids=member_ids,
            game_name=game,
            play_at=play_dt,
            capacity=int(needed),
        )
        if dry_run:
            # Skip both immediate and scheduled DMs.
            conn = self._conn()
            conn.execute(
                'UPDATE lfg_sessions SET dm_sent_at=? WHERE id=?',
                (_iso(_now()), lfg_id),
            )
            conn.commit()
            conn.close()
            preview = self._format_targets_preview(
                interaction.guild, targets,
                game=game, play_disp=play_disp, needed=int(needed), role=role,
            )
            print(
                f'{LOG_OK} LfgCog: dry_run lfg={lfg_id} '
                f'role={role_id} targets={len(targets)} (no DM)'
            )
            await interaction.followup.send(
                content=f'募集を作成しました（id={lfg_id}）。dry_run のため DM は送っていません。',
                embed=preview,
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return

        if schedule_notify:
            assert notify_dt is not None
            print(
                f'{LOG_OK} LfgCog: scheduled notify lfg={lfg_id} '
                f'at={_iso(notify_dt)} targets~{len(targets)}'
            )
            await interaction.followup.send(
                f'募集を作成しました（id={lfg_id}）。'
                f'DM通知を {notify_dt.strftime("%m/%d %H:%M")} に予約しました'
                f'（現時点の候補 {len(targets)}人'
                + (f'／ロール: {role.name}' if role else '')
                + '）。',
                ephemeral=True,
            )
            return

        if not self._mark_dm_sent(lfg_id):
            await interaction.followup.send(
                f'募集を作成しました（id={lfg_id}）。DM送信はスキップされました。',
                ephemeral=True,
            )
            return
        sent = await self._send_target_dms(
            lfg_id, game, play_disp, targets, msg,
            host_id=host_id,
            capacity=int(needed),
            joined=0,
            comment=comment_stored,
        )
        await interaction.followup.send(
            f'募集を作成しました（id={lfg_id}）。'
            f'データ駆動の通知: {sent}人にDMを送りました'
            + (f'（ロール: {role.name}）' if role else '')
            + '。',
            ephemeral=True,
        )

    @app_commands.command(name='lfg_close', description='自分の募集を終了する')
    async def lfg_close(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                'サーバー内でのみ使用できます。', ephemeral=True)
            return
        host_id = str(interaction.user.id)
        conn = self._conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM lfg_sessions "
            "WHERE host_user_id=? AND guild_id=? AND status='open' "
            "ORDER BY id DESC LIMIT 1",
            (host_id, str(interaction.guild.id)),
        )
        row = cur.fetchone()
        conn.close()
        if not row:
            await interaction.response.send_message(
                '募集中のパネルがありません。', ephemeral=True)
            return
        await self.close_lfg(row[0], 'host_cancel')
        await interaction.response.send_message(
            '募集を終了しました。', ephemeral=True)

    @commands.command(name='dummy_lfg')
    async def dummy_lfg(self, ctx: commands.Context):
        """[Dummy] LFG panel + target DM (fixed image URLs, no DB targeting)."""
        play_at = _iso(_now() + timedelta(hours=2))
        play_disp = _play_at_display(play_at)
        capacity = 3
        embed = self.build_panel_embed(
            game_name='Counter-Strike 2',
            host_id=str(ctx.author.id),
            capacity=capacity,
            play_at=play_at,
            participant_ids=[],
            voice_channel_id=None,
            closes_at=None,
            status='open',
            guild=ctx.guild,
            comment='ランク一緒にやりましょう',
            image_url=_DUMMY_STEAM_HEADER,
        )
        embed.set_footer(text='ダミー表示（参加ボタンは動作しません）')
        view = discord.ui.View(timeout=60)
        view.add_item(discord.ui.Button(
            label='参加', style=discord.ButtonStyle.success, disabled=True))
        view.add_item(discord.ui.Button(
            label='キャンセル', style=discord.ButtonStyle.secondary, disabled=True))
        view.add_item(discord.ui.Button(
            label='募集終了', style=discord.ButtonStyle.danger, disabled=True))
        panel_msg = await ctx.send(
            content=f'{ICON_FIELD}dummy_lfg: パネル見た目確認用（Steam header）',
            embed=embed,
            view=view,
            allowed_mentions=NO_MENTIONS,
        )
        # DM preview: embed + join link button (no reason/score labels).
        dm_embed = build_target_dm_embed(
            game_name='Counter-Strike 2',
            play_disp=play_disp,
            host_label=ctx.author.display_name,
            capacity=capacity,
            remaining=capacity,
            comment='ランク一緒にやりましょう',
            jump_url=panel_msg.jump_url,
            image_url=_DUMMY_STEAM_HEADER,
        )
        await ctx.send(
            content=(
                f'{ICON_FIELD}dummy_lfg: ターゲットDM確認用'
                f'（理由ラベルは出しません）'
            ),
            embed=dm_embed,
            view=LfgDmInviteView(panel_msg.jump_url),
            allowed_mentions=NO_MENTIONS,
        )
        # Discord icon fallback sample (no Steam header).
        icon_panel = self.build_panel_embed(
            game_name='Example Non-Steam Title',
            host_id=str(ctx.author.id),
            capacity=capacity,
            play_at=play_at,
            participant_ids=[],
            voice_channel_id=None,
            closes_at=None,
            status='open',
            guild=ctx.guild,
            image_url=_DUMMY_DISCORD_ICON,
        )
        icon_panel.set_footer(text='ダミー: Discord icon フォールバック')
        await ctx.send(
            content=f'{ICON_FIELD}dummy_lfg: Discord icon フォールバック確認用',
            embed=icon_panel,
            allowed_mentions=NO_MENTIONS,
        )

