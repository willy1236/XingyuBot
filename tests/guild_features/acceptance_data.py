from sqlalchemy import text

GUILD = 9100000000002101
OTHER_GUILD = 9100000000002102
ROLE = 9100000000002201
STRICT_ROLE = 9100000000002202
CHANNEL = 9100000000002301
JAIL_CHANNEL = 9100000000002302
MEMBER = 9100000000002401

ROWS = {
    "keyword_guard": dict(
        guild_id=GUILD,
        pattern="^Normal$",
        strict_pattern="^Strict$",
        warning_text="Fake warning",
        timeout_reason="Fake reason",
    ),
    "keyword_guard_role": dict(guild_id=GUILD, role_id=ROLE, mode="exempt"),
    "nickname_role": dict(guild_id=GUILD, role_id=ROLE, pattern="^Nickname$"),
    "role_divider": dict(guild_id=GUILD, role_id=ROLE),
    "jail_config": dict(guild_id=GUILD, role_id=ROLE, log_channel_id=CHANNEL, jail_channel_id=JAIL_CHANNEL),
    "role_count_default_user": dict(guild_id=GUILD, user_id=MEMBER),
    "birthday_message": dict(
        guild_id=GUILD, channel_id=CHANNEL, month=10, day=16, hour=8, minute=30, message="Fake birthday"
    ),
    "info_vpn": dict(guild_id=GUILD, content="Fake network instructions"),
}


def insert(conn, table, row):
    columns = ", ".join(row)
    parameters = ", ".join(f":{column}" for column in row)
    conn.execute(text(f"INSERT INTO guilds.{table} ({columns}) VALUES ({parameters})"), row)
