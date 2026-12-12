from datetime import timedelta

CYCLE = timedelta(hours=6)      # a guild boss spawns at 00:00, 06:00, 12:00, 18:00 UTC
LEADS = (timedelta(minutes=10), timedelta(minutes=2))  # ping this long before each boss, earliest first
ATTEND_WINDOW = timedelta(hours=1)  # members log attendance from the boss time until this long after


def next_spawn(now):
    """First spawn time after `now`."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + CYCLE * (now.hour // 6 + 1)


def due_leads(now, spawn):
    """Leads whose ping time has come while the boss at `spawn` has not started, earliest first."""
    return [lead for lead in LEADS if spawn - lead <= now < spawn]


def ping_text(role_mention, t):
    ts = int(t.timestamp())
    return f"{role_mention} Guild boss at <t:{ts}:t> (<t:{ts}:R>). Go to the guild island now."


def attend_state(boss_time, now):
    """'soon' before the boss time, 'open' for ATTEND_WINDOW after it, then 'closed'."""
    if now < boss_time:
        return "soon"
    return "open" if now < boss_time + ATTEND_WINDOW else "closed"


def attend_open_text(role_mention, boss_time):
    close = int((boss_time + ATTEND_WINDOW).timestamp())
    return (f"{role_mention} Guild boss started. Press **I attended** below if you joined. "
            f"Logging closes <t:{close}:t> (<t:{close}:R>).")
