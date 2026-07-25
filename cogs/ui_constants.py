"""表示用記号・ログタグ定数。

Botの返信・embedで使う記号と、printログ用ブラケットタグをここに集約する。
プレイヤーマッチングの Components V2 レイアウト（バー記号・行フォーマット・
timeout 文言・AllowedMentions）は cogs/player_match_ui.py を単一の変更点とする。
"""

import discord

# ユーザー向け表示（コマンド返信・embed）
# embedタイトルには記号を付けない（カラーで区別する）
ICON_FIELD = "▸ "        # 旧: 👤 / 🎮 / 🏆 等（add_field の name 先頭）
ICON_BULLET = "• "       # 旧: 🎮 等（フィールド内リスト項目）

# Mentions in content/components: use on every send AND edit that keeps <@id>
NO_MENTIONS = discord.AllowedMentions.none()

# ログ出力用（grepしやすいブラケットタグ）
LOG_OK = "[OK]"          # 旧: ✅
LOG_WARN = "[WARN]"      # missing data / degraded mode
LOG_GAME = "[GAME]"      # 旧: 🎮
LOG_VC = "[VC]"          # 旧: 🎙️
LOG_SAVE = "[SAVE]"      # 旧: 💾
LOG_CLEAN = "[CLEAN]"    # 旧: 🧹
LOG_STOP = "[STOP]"      # 旧: 🛑
LOG_MENTION = "[MENTION]"  # 旧: 📢
