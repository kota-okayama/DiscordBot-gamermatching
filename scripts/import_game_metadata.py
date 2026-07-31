"""
Import filtered_games_data_final.json into SQLite game_metadata.

Also registers bilingual title sides into game_name_aliases (source=auto_bilingual).

Usage (from repo root):
  python3 scripts/import_game_metadata.py
  python3 scripts/import_game_metadata.py --db data/game_history.db --smoke

If data/game_history.db is root-owned (Swarm volume), run via the bot image:
  docker run --rm -v "$(pwd)/data:/app/data" -v "$(pwd):/app" -w /app \\
    matching-bot:latest python3 scripts/import_game_metadata.py --smoke

Re-running UPSERTs by steam_appid so metadata stays current.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cogs.game_metadata import (  # noqa: E402
    BILINGUAL_SEP,
    DB_PATH,
    bilingual_sides,
    ensure_game_metadata_table,
    lookup_game_metadata,
    normalize_game_name,
)
from cogs.steam_game_meta import load_steam_games_json  # noqa: E402

LOG_OK = '[OK]'
LOG_WARN = '[WARN]'

UPSERT_SQL = '''
INSERT INTO game_metadata (
    steam_appid, game_name, game_name_normalized,
    header_image, genres, categories, description, price
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(steam_appid) DO UPDATE SET
    game_name = excluded.game_name,
    game_name_normalized = excluded.game_name_normalized,
    header_image = excluded.header_image,
    genres = excluded.genres,
    categories = excluded.categories,
    description = excluded.description,
    price = excluded.price
'''

# Manual Discord-activity → steam_appid seeds (normalized at insert time).
# Prefer auto_bilingual from titles; add only stubborn mismatches here.
MANUAL_ALIASES: dict[str, str] = {
    # 'discord activity name': 'steam_appid',
}

UPSERT_ALIAS_SQL = '''
INSERT INTO game_name_aliases (
    alias_normalized, steam_appid, source, created_at
) VALUES (?, ?, ?, ?)
ON CONFLICT(alias_normalized) DO UPDATE SET
    steam_appid = excluded.steam_appid,
    source = excluded.source
WHERE game_name_aliases.source IS NULL
   OR game_name_aliases.source != 'manual'
   OR excluded.source = 'manual'
'''


def _json_dumps(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _row_from_entry(entry: dict[str, Any]) -> Optional[tuple]:
    appid = entry.get('steam_appid')
    title = entry.get('title')
    if appid is None or not title:
        return None
    appid_str = str(appid).strip()
    game_name = str(title).strip()
    if not appid_str or not game_name:
        return None
    return (
        appid_str,
        game_name,
        normalize_game_name(game_name),
        entry.get('header_image'),
        _json_dumps(entry.get('genres') or []),
        _json_dumps(entry.get('categories') or []),
        entry.get('description'),
        _json_dumps(entry.get('price')),
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _collect_auto_bilingual_aliases(rows: list[tuple]) -> list[tuple]:
    """Build (alias_normalized, steam_appid, source, created_at) from bilingual titles."""
    created = _now_iso()
    aliases: dict[str, str] = {}
    for row in rows:
        appid_str, game_name = row[0], row[1]
        if BILINGUAL_SEP not in game_name:
            continue
        for side in bilingual_sides(game_name):
            alias_norm = normalize_game_name(side)
            if not alias_norm:
                continue
            # First writer wins within this import batch (stable by row order).
            aliases.setdefault(alias_norm, appid_str)
    return [
        (alias_norm, appid, 'auto_bilingual', created)
        for alias_norm, appid in aliases.items()
    ]


def _collect_manual_aliases() -> list[tuple]:
    created = _now_iso()
    out: list[tuple] = []
    for raw_name, appid in MANUAL_ALIASES.items():
        alias_norm = normalize_game_name(str(raw_name))
        appid_str = str(appid).strip()
        if not alias_norm or not appid_str:
            continue
        out.append((alias_norm, appid_str, 'manual', created))
    return out


def import_game_metadata(db_path: str = DB_PATH) -> int:
    """Load Steam JSON and upsert into game_metadata (+ aliases). Returns row count."""
    games = load_steam_games_json(log_prefix='ImportGameMeta')
    if games is None:
        print(f'{LOG_WARN} ImportGameMeta: abort (JSON not loaded)')
        return 0

    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    rows: list[tuple] = []
    skipped = 0
    for entry in games:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        row = _row_from_entry(entry)
        if row is None:
            skipped += 1
            continue
        rows.append(row)

    alias_rows = _collect_auto_bilingual_aliases(rows) + _collect_manual_aliases()

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        ensure_game_metadata_table(conn)
        conn.executemany(UPSERT_SQL, rows)
        if alias_rows:
            conn.executemany(UPSERT_ALIAS_SQL, alias_rows)
        conn.commit()
        count = conn.execute('SELECT COUNT(*) FROM game_metadata').fetchone()[0]
        alias_count = conn.execute(
            'SELECT COUNT(*) FROM game_name_aliases'
        ).fetchone()[0]
    finally:
        conn.close()

    print(
        f'{LOG_OK} ImportGameMeta: upserted {len(rows)} rows '
        f'(skipped {skipped}) into {db_path}; '
        f'game_metadata count={count}; '
        f'aliases upserted={len(alias_rows)} total={alias_count}'
    )
    return int(count)


def _smoke_lookup(db_path: str) -> None:
    samples = [
        'Counter-Strike 2',
        'EA SPORTS FC™ 26',
        'ea sports fc 26',  # normalized match
        'サイバーパンク2077',
        'Palworld',  # bilingual / unique substring / alias
        'War',  # ambiguous substring → should miss
    ]
    for name in samples:
        meta = lookup_game_metadata(name, db_path=db_path)
        if meta is None:
            print(f'{LOG_WARN} ImportGameMeta: lookup miss for {name!r}')
            continue
        print(
            f'{LOG_OK} ImportGameMeta: lookup {name!r} -> '
            f'{meta["game_name"]!r} appid={meta["steam_appid"]}'
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Import Steam game metadata JSON into SQLite game_metadata',
    )
    parser.add_argument(
        '--db',
        default=DB_PATH,
        help=f'SQLite path (default: {DB_PATH})',
    )
    parser.add_argument(
        '--smoke',
        action='store_true',
        help='After import, resolve a few representative titles',
    )
    args = parser.parse_args()

    count = import_game_metadata(db_path=args.db)
    if count <= 0:
        return 1
    if args.smoke:
        _smoke_lookup(args.db)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
