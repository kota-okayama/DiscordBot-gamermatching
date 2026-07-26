"""SQLite game_metadata lookup helpers (Steam JSON ingest).

Matching order:
1. Exact match on game_name
2. Normalized match (strip ™®©, collapse whitespace, casefold)
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Optional

DB_PATH = 'data/game_history.db'

_TRADEMARK_RE = re.compile(r'[™®©]')
_WS_RE = re.compile(r'\s+')

CREATE_GAME_METADATA_SQL = '''
CREATE TABLE IF NOT EXISTS game_metadata (
    steam_appid TEXT PRIMARY KEY,
    game_name TEXT NOT NULL,
    game_name_normalized TEXT NOT NULL,
    header_image TEXT,
    genres TEXT,
    categories TEXT,
    description TEXT,
    price TEXT
)
'''

CREATE_INDEXES_SQL = (
    'CREATE INDEX IF NOT EXISTS idx_game_metadata_name '
    'ON game_metadata(game_name)',
    'CREATE INDEX IF NOT EXISTS idx_game_metadata_name_norm '
    'ON game_metadata(game_name_normalized)',
)


def normalize_game_name(name: str) -> str:
    """Normalize a game title for fuzzy matching."""
    if not name:
        return ''
    text = _TRADEMARK_RE.sub('', name.strip())
    text = _WS_RE.sub(' ', text)
    return text.casefold()


def ensure_game_metadata_table(conn: sqlite3.Connection) -> None:
    """Create game_metadata and indexes if missing."""
    conn.execute(CREATE_GAME_METADATA_SQL)
    for sql in CREATE_INDEXES_SQL:
        conn.execute(sql)
    conn.commit()


def _parse_json_list(value: Optional[str]) -> list[Any]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _parse_price(value: Optional[str]) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value


def row_to_metadata(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a game_metadata row into a plain dict."""
    return {
        'steam_appid': row['steam_appid'],
        'game_name': row['game_name'],
        'game_name_normalized': row['game_name_normalized'],
        'header_image': row['header_image'],
        'genres': _parse_json_list(row['genres']),
        'categories': _parse_json_list(row['categories']),
        'description': row['description'],
        'price': _parse_price(row['price']),
    }


def lookup_game_metadata(
    game_name: str,
    db_path: str = DB_PATH,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict[str, Any]]:
    """Resolve game metadata by exact then normalized name match."""
    if not game_name or not str(game_name).strip():
        return None

    own_conn = conn is None
    if own_conn:
        conn = sqlite3.connect(db_path, timeout=10)
    assert conn is not None
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        ensure_game_metadata_table(conn)

        cursor.execute(
            'SELECT * FROM game_metadata WHERE game_name = ? LIMIT 1',
            (game_name,),
        )
        row = cursor.fetchone()
        if row is not None:
            return row_to_metadata(row)

        normalized = normalize_game_name(game_name)
        if not normalized:
            return None
        cursor.execute(
            'SELECT * FROM game_metadata '
            'WHERE game_name_normalized = ? '
            'ORDER BY steam_appid ASC LIMIT 1',
            (normalized,),
        )
        row = cursor.fetchone()
        if row is not None:
            return row_to_metadata(row)
        return None
    finally:
        if own_conn:
            conn.close()


def steam_store_url(steam_appid: str) -> str:
    """Build a Steam store page URL from an appid."""
    return f'https://store.steampowered.com/app/{steam_appid}'


def format_price(price: Any) -> str:
    """Human-readable price from game_metadata.price (JSON dict or string)."""
    if price is None:
        return '不明'
    if isinstance(price, dict):
        final = price.get('final')
        if final is None or final == '':
            return '不明'
        text = str(final).strip()
        if not text or text == '価格情報なし':
            return '価格情報なし'
        return text
    text = str(price).strip()
    return text if text else '不明'


def format_genres(genres: Any) -> str:
    """Join genre list for display."""
    if not genres:
        return '不明'
    if isinstance(genres, list):
        names = [str(g).strip() for g in genres if g]
        return ', '.join(names) if names else '不明'
    return str(genres)


def truncate_text(text: Optional[str], max_len: int = 500) -> str:
    """Truncate description for embed fields."""
    if not text:
        return '説明なし'
    text = str(text).strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + '…'


def store_link_markdown(
    game_name: str,
    meta: Optional[dict[str, Any]] = None,
    *,
    db_path: str = DB_PATH,
    label: str = 'Steamストア',
) -> Optional[str]:
    """Return Markdown store link, or None if appid is unknown.

    When meta is omitted, looks up game_metadata by name.
    """
    if meta is None:
        meta = lookup_game_metadata(game_name, db_path=db_path)
    if not meta:
        return None
    appid = meta.get('steam_appid')
    if not appid:
        return None
    return f'[{label}]({steam_store_url(str(appid))})'


def linkify_game_names(
    games_csv: str,
    *,
    db_path: str = DB_PATH,
) -> str:
    """Link each comma-separated title when Steam appid is known.

    Example: 'Apex Legends, Minecraft' -> '[Apex Legends](url), Minecraft'
    """
    if not games_csv:
        return games_csv
    text = str(games_csv).strip()
    if not text or text == 'なし':
        return text
    parts = [p.strip() for p in text.split(',') if p.strip()]
    linked: list[str] = []
    for name in parts:
        md = store_link_markdown(name, db_path=db_path, label=name)
        linked.append(md if md else name)
    return ', '.join(linked)
