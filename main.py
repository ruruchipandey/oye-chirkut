
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

import aiosqlite
import asyncio
import os
import re

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


# ==================================================
# CONFIGURATION
# ==================================================

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = "reminders.db"

TIMEZONE = ZoneInfo("Asia/Kolkata")
CHECK_INTERVAL = 5
CHECKMARK = "☑️"

DAY_NAMES = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6
}


# ==================================================
# BOT SETUP
# ==================================================

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

worker_task = None
synced = False


# ==================================================
# DATABASE
# ==================================================

async def init_db():

    async with aiosqlite.connect(DB_PATH) as db:

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                creator_id INTEGER,
                channel_id INTEGER NOT NULL,
                next_fire_at REAL NOT NULL,
                snooze_time INTEGER NOT NULL,
                active INTEGER DEFAULT 1,
                reminder_type TEXT DEFAULT 'date',
                reminder_time TEXT,
                days TEXT,
                target_date TEXT,
                latest_message_id INTEGER
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reminder_messages (
                message_id INTEGER PRIMARY KEY,
                reminder_id INTEGER NOT NULL,
                handled INTEGER DEFAULT 0
            )
        """)

        # Migrate older databases

        migrations = {
            "creator_id": "INTEGER",
            "reminder_type": "TEXT DEFAULT 'date'",
            "reminder_time": "TEXT",
            "days": "TEXT",
            "target_date": "TEXT",
            "latest_message_id": "INTEGER"
        }

        cursor = await db.execute(
            "PRAGMA table_info(reminders)"
        )

        existing = {
            row[1] for row in await cursor.fetchall()
        }

        for column, definition in migrations.items():

            if column not in existing:

                await db.execute(
                    f"ALTER TABLE reminders ADD COLUMN "
                    f"{column} {definition}"
                )

        cursor = await db.execute(
            "PRAGMA table_info(reminder_messages)"
        )

        existing = {
            row[1] for row in await cursor.fetchall()
        }

        if "handled" not in existing:

            await db.execute("""
                ALTER TABLE reminder_messages
                ADD COLUMN handled INTEGER DEFAULT 0
            """)

        await db.commit()

    print("Database initialized!")


# ==================================================
# TIME FUNCTIONS
# ==================================================

def parse_time(time_string):

    if not re.fullmatch(r"\d{2}:\d{2}", time_string):
        raise ValueError(
            "Use HH:MM format, for example 15:00."
        )

    try:

        return datetime.strptime(
            time_string,
            "%H:%M"
        ).time()

    except ValueError:

        raise ValueError("Invalid time.")


def parse_days(days):

    if not days:
        raise ValueError(
            "Enter days like monday wednesday friday."
        )

    selected = days.lower().split()

    if any(day not in DAY_NAMES for day in selected):

        raise ValueError(
            "Invalid weekday. Use full names like monday or friday."
        )

    return " ".join(dict.fromkeys(selected))


def get_first_time(
    kind,
    time_string,
    days=None,
    target_date=None
):

    reminder_time = parse_time(time_string)
    now = datetime.now(TIMEZONE)

    # DAILY

    if kind == "daily":

        target = datetime.combine(
            now.date(),
            reminder_time,
            tzinfo=TIMEZONE
        )

        if target <= now:
            target += timedelta(days=1)

        return target.timestamp()

    # WEEKLY

    if kind == "weekly":

        selected_days = [
            DAY_NAMES[day]
            for day in days.split()
        ]

        for offset in range(8):

            candidate_date = now.date() + timedelta(
                days=offset
            )

            if candidate_date.weekday() not in selected_days:
                continue

            target = datetime.combine(
                candidate_date,
                reminder_time,
                tzinfo=TIMEZONE
            )

            if target > now:
                return target.timestamp()

        raise ValueError(
            "Could not calculate reminder time."
        )

    # SPECIFIC DATE

    if kind == "date":

        try:

            date_obj = datetime.strptime(
                target_date,
                "%d-%m-%y"
            ).date()

        except (ValueError, TypeError):

            raise ValueError(
                "Use DD-MM-YY date format, e.g. 13-11-26."
            )

        target = datetime.combine(
            date_obj,
            reminder_time,
            tzinfo=TIMEZONE
        )

        if target <= now:

            raise ValueError(
                "That date and time have already passed."
            )

        return target.timestamp()

    raise ValueError("Invalid reminder type.")


def get_next_occurrence(
    kind,
    time_string,
    days=None
):

    reminder_time = parse_time(time_string)
    now = datetime.now(TIMEZONE)

    if kind == "daily":

        target = datetime.combine(
            now.date(),
            reminder_time,
            tzinfo=TIMEZONE
        )

        if target <= now:
            target += timedelta(days=1)

        return target.timestamp()

    if kind == "weekly":

        selected_days = [
            DAY_NAMES[day]
            for day in days.split()
        ]

        for offset in range(1, 8):

            candidate_date = now.date() + timedelta(
                days=offset
            )

            if candidate_date.weekday() in selected_days:

                target = datetime.combine(
                    candidate_date,
                    reminder_time,
                    tzinfo=TIMEZONE
                )

                return target.timestamp()

    return None


def format_timestamp(timestamp):

    return datetime.fromtimestamp(
        timestamp,
        TIMEZONE
    ).strftime("%d-%m-%Y %I:%M %p")


# ==================================================
# PERMISSION CHECK
# ==================================================

def can_manage_reminder(reminder, user_id):

    assigned_user = reminder[0]
    creator = reminder[1]

    return user_id in (assigned_user, creator)


# ==================================================
# CREATE REMINDER FUNCTION
# ==================================================

async def create_reminder(
    interaction,
    text,
    user,
    time,
    snooze_time,
    kind,
    days=None,
    date=None
):

    if not text.strip() or len(text) > 1800:

        await interaction.response.send_message(
            "Reminder text must be between 1 and 1800 characters.",
            ephemeral=True
        )
        return

    if snooze_time <= 0:

        await interaction.response.send_message(
            "Snooze time must be greater than zero.",
            ephemeral=True
        )
        return

    try:

        next_time = get_first_time(
            kind,
            time,
            days,
            date
        )

    except ValueError as error:

        await interaction.response.send_message(
            str(error),
            ephemeral=True
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            INSERT INTO reminders (
                text,
                user_id,
                creator_id,
                channel_id,
                next_fire_at,
                snooze_time,
                active,
                reminder_type,
                reminder_time,
                days,
                target_date
            )
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
        """, (
            text.strip(),
            user.id,
            interaction.user.id,
            interaction.channel_id,
            next_time,
            snooze_time,
            kind,
            time,
            days,
            date
        ))

        reminder_id = cursor.lastrowid

        await db.commit()

    descriptions = {
        "daily": "Every day",
        "weekly": f"Every {days}",
        "date": f"On {date}"
    }

    await interaction.response.send_message(
        f"**Reminder created!** 💗\n\n"
        f"**ID:** #{reminder_id}\n"
        f"**Task:** {text}\n"
        f"**User:** {user.mention}\n"
        f"**Type:** {descriptions[kind]}\n"
        f"**First alert:** {format_timestamp(next_time)} IST\n"
        f"**Snooze:** Every {snooze_time} seconds\n\n"
        "Ab bhoolna mat. 😭",
        ephemeral=True
    )


# ==================================================
# 1. SET REMINDER COMMAND GROUP
# ==================================================

set_reminder_group = app_commands.Group(
    name="set-reminder",
    description="Create a reminder."
)


# DAILY REMINDER

@set_reminder_group.command(
    name="daily",
    description="Create a daily reminder."
)
@app_commands.guild_only()
async def daily_reminder(
    interaction: discord.Interaction,
    text: str,
    user: discord.Member,
    time: str,
    snooze_time: int
):

    await create_reminder(
        interaction,
        text,
        user,
        time,
        snooze_time,
        "daily"
    )


# WEEKLY REMINDER

@set_reminder_group.command(
    name="weekly",
    description="Create a reminder for selected weekdays."
)
@app_commands.guild_only()
@app_commands.describe(
    days="Space-separated days, e.g. monday friday"
)
async def weekly_reminder(
    interaction: discord.Interaction,
    text: str,
    user: discord.Member,
    time: str,
    snooze_time: int,
    days: str
):

    try:

        days = parse_days(days)

    except ValueError as error:

        await interaction.response.send_message(
            str(error),
            ephemeral=True
        )
        return

    await create_reminder(
        interaction,
        text,
        user,
        time,
        snooze_time,
        "weekly",
        days=days
    )


# SPECIFIC DATE REMINDER

@set_reminder_group.command(
    name="date",
    description="Create a reminder for a specific date."
)
@app_commands.guild_only()
@app_commands.describe(
    date="Date in DD-MM-YY format, e.g. 13-11-26"
)
async def date_reminder(
    interaction: discord.Interaction,
    text: str,
    user: discord.Member,
    time: str,
    snooze_time: int,
    date: str
):

    await create_reminder(
        interaction,
        text,
        user,
        time,
        snooze_time,
        "date",
        date=date
    )


# Register command group

bot.tree.add_command(set_reminder_group)


# ==================================================
# 2. MY REMINDERS
# ==================================================

@bot.tree.command(
    name="my-reminders",
    description="View your active reminders."
)
@app_commands.guild_only()
async def my_reminders(
    interaction: discord.Interaction
):

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            SELECT id, text, user_id, reminder_type,
                   reminder_time, days, target_date,
                   next_fire_at, snooze_time
            FROM reminders
            WHERE active = 1
            AND (
                user_id = ?
                OR creator_id = ?
            )
            ORDER BY next_fire_at
        """, (
            interaction.user.id,
            interaction.user.id
        ))

        reminders = await cursor.fetchall()

    if not reminders:

        await interaction.response.send_message(
            "You have no active reminders. Enjoy your freedom. 😌",
            ephemeral=True
        )
        return

    embed = discord.Embed(
        title="YOUR REMINDERS 💗",
        description="Here are your active reminders.",
        color=discord.Color.from_rgb(255, 145, 180)
    )

    for reminder in reminders[:15]:

        (
            rid, text, user_id, kind,
            time, days, date, next_fire, snooze
        ) = reminder

        if kind == "daily":
            schedule = "Daily"

        elif kind == "weekly":
            schedule = f"Weekly: {days}"

        else:
            schedule = f"Date: {date}"

        embed.add_field(
            name=f"#{rid} — {text[:200]}",
            value=(
                f"**Assigned to:** <@{user_id}>\n"
                f"**Schedule:** {schedule}\n"
                f"**Time:** {time}\n"
                f"**Next alert:** {format_timestamp(next_fire)} IST\n"
                f"**Snooze:** {snooze} seconds"
            ),
            inline=False
        )

    embed.set_footer(
        text=f"Total active reminders: {len(reminders)}"
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# ==================================================
# 3. DELETE REMINDER
# ==================================================

@bot.tree.command(
    name="delete-reminder",
    description="Delete one of your reminders."
)
@app_commands.describe(
    reminder_id="The reminder ID to delete"
)
@app_commands.guild_only()
async def delete_reminder(
    interaction: discord.Interaction,
    reminder_id: int
):

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            SELECT user_id, creator_id
            FROM reminders
            WHERE id = ? AND active = 1
        """, (reminder_id,))

        reminder = await cursor.fetchone()

        if reminder is None:

            await interaction.response.send_message(
                "Reminder not found or already completed.",
                ephemeral=True
            )
            return

        if not can_manage_reminder(
            reminder,
            interaction.user.id
        ):

            await interaction.response.send_message(
                "You cannot delete someone else's reminder.",
                ephemeral=True
            )
            return

        await db.execute("""
            UPDATE reminders
            SET active = 0,
                latest_message_id = NULL
            WHERE id = ?
        """, (reminder_id,))

        await db.commit()

    await interaction.response.send_message(
        f"Reminder **#{reminder_id}** deleted. Finally, some peace. 😭",
        ephemeral=True
    )


# ==================================================
# 4. EDIT REMINDER
# ==================================================

@bot.tree.command(
    name="edit-reminder",
    description="Edit an existing reminder."
)
@app_commands.describe(
    reminder_id="Reminder ID",
    text="New reminder text",
    time="New time in HH:MM format",
    snooze_time="New snooze interval in seconds"
)
@app_commands.guild_only()
async def edit_reminder(
    interaction: discord.Interaction,
    reminder_id: int,
    text: str = None,
    time: str = None,
    snooze_time: int = None
):

    if text is None and time is None and snooze_time is None:

        await interaction.response.send_message(
            "Provide at least one field to edit.",
            ephemeral=True
        )
        return

    if text is not None and (
        not text.strip() or len(text) > 1800
    ):

        await interaction.response.send_message(
            "Text must be between 1 and 1800 characters.",
            ephemeral=True
        )
        return

    if snooze_time is not None and snooze_time <= 0:

        await interaction.response.send_message(
            "Snooze time must be greater than zero.",
            ephemeral=True
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            SELECT user_id, creator_id, text,
                   reminder_type, reminder_time,
                   days, target_date, snooze_time
            FROM reminders
            WHERE id = ? AND active = 1
        """, (reminder_id,))

        reminder = await cursor.fetchone()

        if reminder is None:

            await interaction.response.send_message(
                "Reminder not found or already completed.",
                ephemeral=True
            )
            return

        (
            user_id, creator_id, old_text,
            kind, old_time, days, target_date,
            old_snooze
        ) = reminder

        if not can_manage_reminder(
            (user_id, creator_id),
            interaction.user.id
        ):

            await interaction.response.send_message(
                "You cannot edit someone else's reminder.",
                ephemeral=True
            )
            return

        new_time = time if time is not None else old_time

        new_text = (
            text.strip() if text is not None else old_text
        )

        new_snooze = (
            snooze_time if snooze_time is not None
            else old_snooze
        )

        try:

            parse_time(new_time)

            if time is not None:

                new_next = get_first_time(
                    kind,
                    new_time,
                    days,
                    target_date
                )

            else:
                new_next = None

        except ValueError as error:

            await interaction.response.send_message(
                str(error),
                ephemeral=True
            )
            return

        if time is not None:

            await db.execute("""
                UPDATE reminders
                SET text = ?,
                    reminder_time = ?,
                    snooze_time = ?,
                    next_fire_at = ?,
                    latest_message_id = NULL
                WHERE id = ?
            """, (
                new_text,
                new_time,
                new_snooze,
                new_next,
                reminder_id
            ))

        else:

            await db.execute("""
                UPDATE reminders
                SET text = ?,
                    snooze_time = ?
                WHERE id = ?
            """, (
                new_text,
                new_snooze,
                reminder_id
            ))

        await db.commit()

    await interaction.response.send_message(
        f"Reminder **#{reminder_id}** updated! ✏️",
        ephemeral=True
    )


# ==================================================
# 5. HELP COMMAND
# ==================================================

@bot.tree.command(
    name="help",
    description="See all Oye Chirkut commands."
)
async def help_command(
    interaction: discord.Interaction
):

    embed = discord.Embed(
        title="OYE CHIRKUT 💗",
        description=(
            "Arre! Need help? 🙄\n"
            "Here is everything you can do with me."
        ),
        color=discord.Color.from_rgb(255, 145, 180)
    )

    embed.add_field(
        name="⏰ /set-reminder daily",
        value=(
            "Create a reminder that repeats every day.\n"
            "Fields: text, user, time, snooze_time."
        ),
        inline=False
    )

    embed.add_field(
        name="📅 /set-reminder weekly",
        value=(
            "Create a reminder for selected weekdays.\n"
            "Fields: text, user, time, snooze_time, days."
        ),
        inline=False
    )

    embed.add_field(
        name="🗓️ /set-reminder date",
        value=(
            "Create a reminder for a specific date.\n"
            "Fields: text, user, time, snooze_time, date."
        ),
        inline=False
    )

    embed.add_field(
        name="📋 /my-reminders",
        value="View reminders assigned to you or created by you.",
        inline=False
    )

    embed.add_field(
        name="🗑️ /delete-reminder",
        value="Delete a reminder using its ID.",
        inline=False
    )

    embed.add_field(
        name="✏️ /edit-reminder",
        value="Change reminder text, time or snooze interval.",
        inline=False
    )

    embed.add_field(
        name="☑️ HOW TO COMPLETE",
        value=(
            "React to a reminder with ☑️.\n"
            "If you don't react, I'll keep reminding you "
            "after the snooze interval."
        ),
        inline=False
    )

    embed.add_field(
        name="💡 TIME FORMAT",
        value=(
            "Time: HH:MM (24-hour format)\n"
            "Date: DD-MM-YY\n"
            "Timezone: IST"
        ),
        inline=False
    )

    embed.set_footer(
        text="Oye Chirkut | Ab yaad rakhna mera kaam hai 😭"
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# ==================================================
# REMINDER WORKER
# ==================================================

async def reminder_worker():

    await bot.wait_until_ready()

    print("Reminder system started!")

    while not bot.is_closed():

        try:

            now = datetime.now(TIMEZONE).timestamp()

            async with aiosqlite.connect(DB_PATH) as db:

                cursor = await db.execute("""
                    SELECT id, text, user_id, channel_id,
                           snooze_time
                    FROM reminders
                    WHERE active = 1
                    AND next_fire_at <= ?
                    ORDER BY next_fire_at
                """, (now,))

                due_reminders = await cursor.fetchall()

            for reminder in due_reminders:

                rid, text, user_id, channel_id, snooze = reminder

                try:

                    channel = bot.get_channel(channel_id)

                    if channel is None:
                        channel = await bot.fetch_channel(channel_id)

                    allowed = discord.AllowedMentions(
                        users=[discord.Object(id=user_id)]
                    )

                    message = await channel.send(
                        f"<@{user_id}> {text}",
                        allowed_mentions=allowed
                    )

                    async with aiosqlite.connect(DB_PATH) as db:

                        await db.execute("""
                            INSERT OR REPLACE INTO reminder_messages
                            (message_id, reminder_id, handled)
                            VALUES (?, ?, 0)
                        """, (message.id, rid))

                        await db.execute("""
                            UPDATE reminders
                            SET next_fire_at = ?,
                                latest_message_id = ?
                            WHERE id = ? AND active = 1
                        """, (
                            now + snooze,
                            message.id,
                            rid
                        ))

                        await db.commit()

                    await message.add_reaction(CHECKMARK)

                    print(f"Reminder #{rid} sent.")

                except discord.Forbidden:

                    print(
                        f"Missing permissions for reminder #{rid}."
                    )

                    async with aiosqlite.connect(DB_PATH) as db:

                        await db.execute("""
                            UPDATE reminders
                            SET next_fire_at = ?
                            WHERE id = ?
                        """, (now + 60, rid))

                        await db.commit()

                except discord.HTTPException as error:

                    print(f"Discord error: {error}")

                    async with aiosqlite.connect(DB_PATH) as db:

                        await db.execute("""
                            UPDATE reminders
                            SET next_fire_at = ?
                            WHERE id = ?
                        """, (now + 60, rid))

                        await db.commit()

        except Exception as error:

            print(f"Worker error: {error}")

        await asyncio.sleep(CHECK_INTERVAL)


# ==================================================
# REACTION HANDLER
# ==================================================

@bot.event
async def on_raw_reaction_add(payload):

    if bot.user is None or payload.user_id == bot.user.id:
        return

    if str(payload.emoji) != CHECKMARK:
        return

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            SELECT r.id, r.user_id, r.reminder_type,
                   r.reminder_time, r.days,
                   r.latest_message_id
            FROM reminders r
            JOIN reminder_messages m
            ON r.id = m.reminder_id
            WHERE m.message_id = ?
            AND m.handled = 0
            AND r.active = 1
        """, (payload.message_id,))

        result = await cursor.fetchone()

        if result is None:
            return

        (
            rid, user_id, kind,
            time, days, latest_id
        ) = result

        # Only assigned user can complete

        if payload.user_id != user_id:
            return

        # Ignore older reminder messages

        if payload.message_id != latest_id:
            return

        if kind == "date":

            await db.execute("""
                UPDATE reminders
                SET active = 0,
                    latest_message_id = NULL
                WHERE id = ?
            """, (rid,))

            print(
                f"Reminder #{rid} completed permanently."
            )

        else:

            next_time = get_next_occurrence(
                kind,
                time,
                days
            )

            await db.execute("""
                UPDATE reminders
                SET next_fire_at = ?,
                    latest_message_id = NULL
                WHERE id = ?
            """, (next_time, rid))

            print(
                f"Reminder #{rid} completed. "
                "Next occurrence scheduled."
            )

        await db.execute("""
            UPDATE reminder_messages
            SET handled = 1
            WHERE message_id = ?
        """, (payload.message_id,))

        await db.commit()


# ==================================================
# BOT STARTUP
# ==================================================

@bot.event
async def on_ready():

    global worker_task, synced

    print("--------------------------------")
    print(" OYE CHIRKUT IS ONLINE!")
    print("--------------------------------")
    print(f"Logged in as: {bot.user}")

    await init_db()

    if not synced:

        await bot.tree.sync()

        synced = True

        print("Slash commands synced!")

    if worker_task is None or worker_task.done():

        worker_task = asyncio.create_task(
            reminder_worker()
        )


# ==================================================
# RUN BOT
# ==================================================

if not TOKEN:

    raise ValueError(
        "DISCORD_TOKEN missing from .env file!"
    )

bot.run(TOKEN)
