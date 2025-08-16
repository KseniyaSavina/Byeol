"""
Merged Byeol bot
- All original images / items / phrases preserved
- Grouped helper functions and data
- Uses commands.Bot so cogs and slash commands load correctly
- /work command fixed (Bug game + Cup Shuffle)
- DROP_RATE left at 0.90 as requested
- Inline comments throughout explaining sections
"""

# -------------------------
# 1) Imports & Config
# -------------------------
import os
import json
import random
import math
import asyncio
import datetime
from io import BytesIO
import aiohttp
import requests
from PIL import Image

import discord
from discord import app_commands
from discord.ext import commands
from discord.ui import View, Button

# Read token from environment (safer than hardcoding)
TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    print("WARNING: DISCORD_TOKEN not set. Set environment variable before running.")
GUILD_IDS = [
                1402935114148872305, 
                1404512799882874931,
                1078619987536793610
]  # your guild id used for command sync (keeps commands private to that guild)

# Basic constants & files
CAT_ICON = "https://cdn.discordapp.com/attachments/1254104728866918410/1403406709564772513/pic4.png"
CAT_NAME = "Byeol"

XP_FILE = "levels.json"
AFFECTION_FILE = "affection.json"
INVENTORY_FILE = "inventory.json"
ITEMS_FILE = "items.json"

# Game / drop config
DROP_RATE = 0.90  # left at 0.90 per your request
INTERACT_COOLDOWN = 2 * 60  # seconds
# -------------------------
# Concurrency locks to prevent data loss
# -------------------------
xp_lock = asyncio.Lock()
affection_lock = asyncio.Lock()
inventory_lock = asyncio.Lock()

# -------------------------
# Cache for preloaded item images
# -------------------------
image_cache = {}

# -------------------------
# 2) Data helper functions
#    (JSON load/save, migrations)
# -------------------------
def load_json(file, default):
    """Load JSON, create + write default if missing or corrupted."""
    if os.path.exists(file):
        with open(file, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                # Overwrite corrupted file with default
                with open(file, "w", encoding="utf-8") as f2:
                    json.dump(default, f2, ensure_ascii=False, indent=2)
                return default.copy()
    else:
        with open(file, "w", encoding="utf-8") as f:
            json.dump(default, f, ensure_ascii=False, indent=2)
        return default.copy()

def save_json(file, data):
    """Write JSON file with indentation."""
    with open(file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        
# Add near the top with other caches
cup_frame_cache = {}

# Modify preload_cup_frames to store globally
async def preload_cup_frames():
    global cup_frame_cache
    cup_img = await get_image(CUP_IMAGE)
    cup_treat_img = await get_image(CUP_WITH_COOKIE_IMAGE)
    emoji_size = (64, 64)
    cup_img = cup_img.resize(emoji_size, Image.LANCZOS)
    cup_treat_img = cup_treat_img.resize(emoji_size, Image.LANCZOS)

    width, height = emoji_size
    total_width = width * 3 + 40
    start_x = (total_width - (width * 3)) // 2

    def make_frame(treat_index=None, reveal=False):
        combined = Image.new("RGBA", (total_width, height), (255, 255, 255, 0))
        for i in range(3):
            x = start_x + (i * width)
            if reveal and i == treat_index:
                combined.paste(cup_treat_img, (x, 0), cup_treat_img)
            else:
                combined.paste(cup_img, (x, 0), cup_img)
        buffer = BytesIO()
        combined.save(buffer, format="PNG")
        buffer.seek(0)
        return buffer

    cup_frame_cache = {("hidden", None): make_frame(None, reveal=False)}
    for i in range(3):
        cup_frame_cache[("reveal", i)] = make_frame(i, reveal=True)
    print("✅ Preloaded cup shuffle frames.")

# Load items data (default small example) — keep exact original icons/data
items_data = load_json(ITEMS_FILE, {
    "toys": [
        {"name": "Plush Mouse", "icon": "https://cdn.discordapp.com/attachments/1254104728866918410/1403733601979338762/mouse_toy.png", "icon_gray": "https://cdn.discordapp.com/attachments/1254104728866918410/1403733602247643177/mouse_toy_grey.png"}
    ],
    "treats": [
        {"name": "Strawberry Cake", "icon": "https://cdn.discordapp.com/attachments/1254104728866918410/1403733602537181205/srawberry_cake.png", "icon_gray": "https://cdn.discordapp.com/attachments/1254104728866918410/1403733602839302164/srawberry_cake_grey.png"}
    ]
})

# Load other persistent files (will auto-create if missing)
xp_data = load_json(XP_FILE, {})         # {user_id: {"xp": total_xp}}
affection_data = load_json(AFFECTION_FILE, {})  # {user_id: {"affection": total_affection}}
inventory_data = load_json(INVENTORY_FILE, {})

def migrate_saved_data():
    """Migrate older saved-file shapes into current canonical shape (idempotent)."""
    changed = False
    # xp_data migration
    for uid, data in list(xp_data.items()):
        if isinstance(data, dict):
            if "xp" not in data:
                # if they stored something weird, reset xp
                xp_data[uid] = {"xp": 0}
                changed = True
            else:
                # remove legacy 'level' if present
                if "level" in data:
                    del data["level"]
                    xp_data[uid] = {"xp": data.get("xp", 0)}
                    changed = True
    # affection_data migration
    for uid, data in list(affection_data.items()):
        if isinstance(data, dict):
            if "affection" not in data and ("level" in data or "affection_level" in data):
                # can't reconstruct points, set to 0
                affection_data[uid] = {"affection": 0}
                changed = True
            else:
                # normalise shape
                affection_data[uid] = {"affection": data.get("affection", 0)}
    if changed:
        save_json(XP_FILE, xp_data)
        save_json(AFFECTION_FILE, affection_data)

migrate_saved_data()

# -------------------------
# 3) Inventory helpers
# -------------------------
async def add_item_to_inventory(user_id, item_name, amount=1):
    key = str(user_id)
    async with inventory_lock:
        if key not in inventory_data:
            inventory_data[key] = {}
        inv = inventory_data[key]
        inv[item_name] = inv.get(item_name, 0) + amount
        save_json(INVENTORY_FILE, inventory_data)

def get_inventory(user_id):
    return inventory_data.get(str(user_id), {})

# Drop mechanic (returns None or {"item": item_dict, "category": ...})
async def maybe_drop_item(user_id):
    if random.random() <= DROP_RATE:
        category = random.choice(["treats", "toys"])
        if not items_data.get(category):
            return None
        item = random.choice(items_data[category])
        await add_item_to_inventory(user_id, item["name"], 1)
        return {"item": item, "category": category}
    return None


# -------------------------
# 4) XP / Affection math
# -------------------------
# These replicate your previous functional formulas.

def xp_required_for_level(level: int) -> int:
    """Return cumulative total XP required to reach given level."""
    if level <= 1:
        return 0
    xp = 0
    cost = 100
    increment = 150
    for _ in range(1, level):
        xp += cost
        cost += increment
        increment += 100
    return xp

def affection_required_for_level(level: int) -> int:
    """Return cumulative total affection required to reach given affection level."""
    if level <= 1:
        return 0
    aff = 0
    cost = 50
    increment = 75
    for _ in range(1, level):
        aff += cost
        cost += increment
        increment += 25
    return aff

def level_from_points(points: int, requirement_fn) -> int:
    level = 1
    # iterate until next level requirement exceeds current points
    while points >= requirement_fn(level + 1):
        level += 1
        # safety cap
        if level > 10000:
            break
    return level

def level_from_xp(xp: int) -> int:
    return level_from_points(xp, xp_required_for_level)

def level_from_affection(affection: int) -> int:
    return level_from_points(affection, affection_required_for_level)

# Award functions: return (amount_added_or_zero, leveled_up)
MAX_LEVEL = 100
async def add_xp(user_id, amount):
    key = str(user_id)
    async with xp_lock:
        if key not in xp_data:
            xp_data[key] = {"xp": 0}
        user = xp_data[key]
        prev_xp = user.get("xp", 0)
        prev_level = level_from_xp(prev_xp)
        if prev_level >= MAX_LEVEL:
            return 0, False
        user["xp"] = prev_xp + amount
        new_level = level_from_xp(user["xp"])
        leveled_up = new_level > prev_level
        save_json(XP_FILE, xp_data)
        return amount, leveled_up

async def add_affection(user_id, amount):
    key = str(user_id)
    async with affection_lock:
        if key not in affection_data:
            affection_data[key] = {"affection": 0}
        user = affection_data[key]
        prev_aff = user.get("affection", 0)
        prev_level = level_from_affection(prev_aff)
        user["affection"] = prev_aff + amount
        new_level = level_from_affection(user["affection"])
        leveled_up = new_level > prev_level
        save_json(AFFECTION_FILE, affection_data)
        return amount, leveled_up

# -------------------------
# 5) Cooldown helpers
# -------------------------
interact_cooldowns = {}  # user_id -> datetime in UTC

def is_on_cooldown(user_id):
    now = datetime.datetime.now(datetime.timezone.utc)
    last_used = interact_cooldowns.get(str(user_id))
    return bool(last_used and (now - last_used).total_seconds() < INTERACT_COOLDOWN)

def get_cooldown_remaining(user_id):
    now = datetime.datetime.now(datetime.timezone.utc)
    last_used = interact_cooldowns.get(str(user_id), now)
    remaining = INTERACT_COOLDOWN - (now - last_used).total_seconds()
    return max(0, int(remaining))

def format_cooldown(seconds):
    minutes = seconds // 60
    seconds = seconds % 60
    return f"{minutes} minutes and {seconds} seconds"

# Separate cooldown for /work command (15 minutes)
WORK_COOLDOWN = 2 * 60  # seconds
work_cooldowns = {}  # user_id -> datetime in UTC

def is_work_on_cooldown(user_id):
    now = datetime.datetime.now(datetime.timezone.utc)
    last_used = work_cooldowns.get(str(user_id))
    return bool(last_used and (now - last_used).total_seconds() < WORK_COOLDOWN)

def get_work_cooldown_remaining(user_id):
    now = datetime.datetime.now(datetime.timezone.utc)
    last_used = work_cooldowns.get(str(user_id), now)
    remaining = WORK_COOLDOWN - (now - last_used).total_seconds()
    return max(0, int(remaining))
# -------------------------
# 6) Level bar utility (10 blocks)
# -------------------------
def level_bar(points_val, lvl, requirement_fn):
    """Generic progress bar for current level (10 blocks)."""
    this_req = requirement_fn(lvl)
    next_req = requirement_fn(lvl + 1)
    in_level = max(0, points_val - this_req)
    needed = max(1, next_req - this_req)
    filled = int((in_level / needed) * 10)
    filled = max(0, min(10, filled))
    return "🟦" * filled + "⬜" * (10 - filled)

# -------------------------
# 7) All phrases & image lists
#    (kept exactly as in original file)
# -------------------------
cat_pet_images = [
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167467475144764/pet1.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167467768615063/pet2.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167468007821443/pet3.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404171169695010856/pet4.png"
]

cat_feed_images = [
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167466694869034/feed1.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167467051253790/feed2.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404171169489223820/feed3.png"
]

cat_photo_images = [
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167468271931474/photo1.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167468511133847/photo2.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404171169913110538/photo3.png"
]

cat_play_images = [
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404156916040728587/pic5.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167468712329317/play1.png",
    "https://cdn.discordapp.com/attachments/1254104728866918410/1404167468930437202/play2.png",
    "https://media.discordapp.net/attachments/1254104728866918410/1404171169250283550/play3.png"
]

byeol_moods = [
    "(=^･ω･^=)", "(｀･ω･´)", "(｡•́‿•̀｡)", "(=；ェ；=)", "(ꈍᴗꈍ)",
    "(¬‿¬ )", "(*≧ω≦)", "(=ＴェＴ=)", "(=^-ω-^=)", "(ΦωΦ)"
]

xp_phrases = [
    "🌟 Byeol got {xp} exp! Soon she'll be the best employee ever!",
    "⭐ {xp} exp gained! Byeol is working hard~",
    "🌟 Another {xp} exp! She’s aiming for the top!",
    "⭐ {xp} exp collected! Byeol is unstoppable!"
]
affection_closer_phrases = [
    "❤️ Byeol feels closer to you! (+{gained} affection)",
    "💕 Byeol purrs happily at your presence! (+{gained} affection)",
    "💖 Byeol curls up next to you, feeling safe. (+{gained} affection)",
    "💗 Byeol nuzzles your hand affectionately. (+{gained} affection)"
]
pet_phrases = [
    "*Byeol purrs softly as you pet her*~",
    "*Byeol nuzzles into your hand...* ✨",
    "*You pet Byeol. Byeol approves — this time.*",
    "'Mmm… more chin scritches please~ 🐾'",
    "*Byeol leans into your touch, eyes half-closed in bliss.*",
    "*She gently kneads your lap, purring contentedly.*",
    "'Oh, that spot right behind my ears... yes, yes!' 🐱",
    "*Byeol rolls over, exposing her belly for more pets.*",
    "*A soft trill escapes Byeol as you stroke her fur.*",
    "*Byeol’s tail flicks happily with each gentle pat.*",
    "'Don't stop now, human! More pets, please!' 🐾",
    "*Byeol rubs her cheek against your hand affectionately.*",
    "*She purrs louder, clearly enjoying your attention.*",
    "*Byeol’s whiskers twitch with delight as you pet her.*",
    "*She softly nuzzles your fingers, begging for more pets.*"
]
feed_phrases = [
    "*Byeol devours the treat and licks her lips~* 🍣",
    "'Tuna?! Is it really for me?! 🎉'",
    "*crunch crunch* ‘You’ve pleased me greatly, servant~’ 😼",
    "*Byeol happily munches away, purring with delight.* 🐟",
    "'More treats, please! I’m barely full!' 🍪",
    "*She eyes the treat suspiciously... then devours it instantly!* 😺",
    "*Licks her paws clean after finishing the snack.* 🍰",
    "'You’re the best human ever for this!' 🥰",
    "*Byeol tries to hide the last crumb like a treasure.* 🥧",
    "'Nom nom nom… this is delicious!' 🍩",
    "*Byeol delicately nibbles the treat, savoring every bite.* 🍪",
    "'Is this the gourmet snack I've been waiting for? Yum!' 😽",
    "*Purrs loudly while munching happily.* 🥓",
    "'You spoil me with these delicious treats!' 💖",
    "*Her whiskers twitch as she devours the snack.* 🐟",
    "'Best. Treat. Ever. You’re my favorite human!' 😻",
    "*Leaves a tiny crumb trail, just in case you want more.* 🍰",
    "'Mmm… that hit the spot!' 🥧",
    "*Licks her lips and looks at you expectantly.* 🍩",
    "'Feed me again, and maybe I’ll purr extra loud!' 🐾"
]

photo_phrases = [
    "*Byeol poses like a fluffy influencer* ✨📸",
    "'You better have captured my best angle~ 😼'",
    "*click* 'W-wait! I blinked! 🙀'",
    "*Byeol sits perfectly still, purring for the camera.* 🐾",
    "'If this gets many likes, I’ll consider more photos!' 📱",
    "*Strikes a dramatic pose, tail flicking elegantly.* 🎬",
    "'Don’t post that one, I look sleepy!' 😹",
    "*Tilts head cutely and waits for the flash.* 🌟",
    "'Is it over yet? I want a treat now!' 🍣",
    "*She blinks slowly, approving your photography skills.* 📷",
    "*Tilts head cutely and waits for the flash.* 🌟",
    "'Make sure you get my good side!' 😽",
    "*Fluffs up her tail dramatically for the perfect shot.* 💫",
    "'You’re lucky I’m so photogenic!' 😼",
    "*Squints at the camera and blinks slowly.* 🌟",
    "'This better be Insta-worthy!' 📸",
    "*Pauses mid-pounce just for the perfect capture.* 🎯",
    "'I demand treats for posing so cutely!' 🧁",
    "*Gives a sly smile before the flash.* 😺",
    "'If you post this, I get the credit, okay?' 🐾"
]

play_phr = [
    "Byeol bats at a toy and looks at you happily~ 🐾",
    "You toss a treat and Byeol zooms after it! 🐱💨",
    "Byeol hides behind a chair, ready to pounce! 😼",
    "Byeol rolls over, kicking at a plush mouse with all four paws! 🐭✨",
    "A crinkle ball catches Byeol’s eye and she’s off in a flash! 🎯",
    "Byeol wiggles her tail, then springs at the feather wand! 🪶",
    "She darts under the couch, then peeks out with curious eyes. 👀",
    "Byeol hops sideways with a playful chirp, pretending to be fierce! 🐈‍⬛",
    "The sunlight hits the floor and she chases the moving patch of light. ☀️",
    "Byeol purrs loudly, pawing at your shoelaces as if they’re prey. 👟",
    "She scampers after a rolling ball, skidding to a dramatic stop! 🎾",
    "Byeol flops on her side, batting lazily at a ribbon you dangle. 🎀",
    "Byeol stalks the toy mouse with exaggerated, slow-motion steps… then pounces! 🐾",
    "She chases her own tail in frantic little circles, then topples over. 🔄",
    "Byeol darts across the room, ears flat and tail high! 🚀",
    "She paws at a cardboard box, convinced there’s treasure inside. 📦",
    "Byeol leaps onto the couch arm to swat at your hand playfully. ✋",
    "She freezes mid-step when the toy squeaks, then attacks with a chirp. 🐥",
    "Byeol skids across the floor chasing a stray bottle cap. 🧢",
    "She bats a crumpled piece of paper like it’s the most exciting thing in the world. 📄",
    "Byeol wiggles her backside before launching herself at a dangling string. 🎯",
    "She hides behind a curtain, tail sticking out for everyone to see. 🪟",
    "Byeol bunny-kicks a stuffed animal with fierce determination. 🐇",
    "She sits inside a paper bag, peeking out like a stealthy hunter. 🛍️",
    "Byeol jumps straight up to swat at an invisible bug in the air. 🦟"
]

treat_drop_phrases = [
    "🍣 *Byeol nudges something edible towards you...* It's **{item}**!",
    "🐟 'Mmm, snacks! You can have this one — **{item}**'",
    "🍪 *Byeol drops a crumb-covered bag on your lap.* Inside: **{item}**",
    "💖 'Sharing is caring~ Here’s a **{item}** just for you!'",
    "🥐 She delicately places **{item}** beside you, as if it’s fine dining.",
    "🍕 *Byeol bats a slightly squished **{item}** your way.*",
    "🥞 She sits proudly, watching you discover **{item}** in front of you.",
    "🍩 'Don’t ask where I got it, just eat.' — she pushes over **{item}**",
    "🥗 Byeol drags over a tiny plate, on it sits **{item}**.",
    "🍫 *Byeol nibbled one corner... but most of the **{item}** is intact.*",
    "🧁 She hops onto the table, carefully balancing **{item}** before setting it down.",
    "🥪 'I made this! ...Sort of.' — she presents you **{item}** with pride.",
    "🥟 Byeol drops **{item}** and sits like she’s expecting a Michelin star review.",
    "☕ She slides **{item}** toward you, purring like a little barista.",
    "🥧 'Eat this before someone else does!' — she nudges **{item}** closer."
]

toy_drop_phrases = [
    "🐾 *Byeol pounces into your lap and drops **{item}**!*",
    "🎯 She drags **{item}** over — clearly proud of herself.",
    "✨ 'Playtime! I brought you **{item}**!'",
    "🎲 Byeol bats **{item}** towards you and waits expectantly.",
    "🎁 She deposits **{item}** at your feet, tail flicking with satisfaction.",
    "🐈 Byeol trots over, **{item}** clamped in her mouth.",
    "🐾 She drops **{item}** on the table and stares until you pick it up.",
    "💨 Byeol sprints in and skids to a stop, releasing **{item}** like a trophy.",
    "😸 'For you!' she seems to say, nudging **{item}** closer.",
    "🎯 She tosses **{item}** into your lap with pinpoint accuracy.",
    "🎁Byeol pretends to ignore you, but casually leaves **{item}** nearby.",
    "🐾 She proudly struts in and drops **{item}** in the center of the room.",
    "🐈‍ She gives you the slow blink of approval before placing **{item}** beside you.",
    "🌀 Byeol does a victory lap before delivering **{item}**.",
    "💝 She gently sets **{item}** in front of you like the most precious gift."
]

# -------------------------
# 8) Embed helpers (small visual helpers)
# -------------------------
def make_embed(title, image_url):
    embed = discord.Embed(title=title, color=discord.Color.orange())
    embed.set_author(name=CAT_NAME, icon_url=CAT_ICON)
    embed.set_image(url=image_url)
    return embed

def xp_embed(gained, leveled_up):
    phrase = random.choice(xp_phrases).format(xp=gained)
    if leveled_up:
        phrase = f"✨ Level UP! {phrase}"
    embed = discord.Embed(description=phrase, color=discord.Color.gold())
    embed.set_author(name=CAT_NAME, icon_url=CAT_ICON)
    return embed

def affection_embed(gained, leveled_up):
    if leveled_up:
        phrase = "❤️ Byeol absolutely adores you now! Affection level up! 🎉"
        color = discord.Color.red()
    else:
        phrase = random.choice(affection_closer_phrases).format(gained=gained)
        color = discord.Color.magenta()
    embed = discord.Embed(description=phrase, color=color)
    embed.set_author(name=CAT_NAME, icon_url=CAT_ICON)
    return embed

# -------------------------
# 9) Interaction core shared function
#    (used by /pet, /feed, /takephoto, /play)
# -------------------------
async def interaction_with_cat(interaction, title, images):
    """Central interaction handler: cooldown, xp/affection awarding, possible item drop, and respond."""
    user_key = str(interaction.user.id)

    # cooldown
    if is_on_cooldown(user_key):
        remaining = get_cooldown_remaining(user_key)
        cooldown_msg = random.choice([
            "😾 Byeol is taking a nap. Try again later.",
            "😿 Byeol is busy grooming herself.",
            "🐾 Byeol wandered off to chase something.",
            "🛏️ Byeol is curled up and doesn't want to be disturbed.",
            "🍣 Byeol spotted someone with sushi and is negotiating a trade.",
            "📦 Byeol found a cardboard box and refuses to leave it.",
            "🌙 Byeol is watching the moon from the café window.",
            "🪴 Byeol is hiding behind the potted plant, waiting to pounce."
        ])
        await interaction.response.send_message(
            f"{cooldown_msg}\n⏳ Please wait **{format_cooldown(remaining)}** before trying again.",
            ephemeral=True
        )
        return

    # set cooldown time
    interact_cooldowns[user_key] = datetime.datetime.now(datetime.timezone.utc)

    # main embeds and rewards
    embed_cat = make_embed(title, random.choice(images))
    gained_xp_amount, xp_leveled = await add_xp(interaction.user.id, random.randint(5, 15))
    embed_xp = xp_embed(gained_xp_amount, xp_leveled)
    gained_aff_amount, aff_leveled = await add_affection(interaction.user.id, random.randint(3, 8))
    embed_aff = affection_embed(gained_aff_amount, aff_leveled)

    # maybe drop an item
    drop_result = await maybe_drop_item(interaction.user.id)
    if drop_result:
        item = drop_result["item"]
        category = drop_result["category"]
        if category == "treats":
            phrase = random.choice(treat_drop_phrases).format(item=item["name"])
        else:
            phrase = random.choice(toy_drop_phrases).format(item=item["name"])

        description_text = item.get("description", "No description available.")
        full_text = f"{phrase}\n{description_text}"
        drop_embed = discord.Embed(description=full_text, color=discord.Color.green())
        drop_embed.set_thumbnail(url=item.get("icon"))
        await interaction.response.send_message(embeds=[embed_cat, embed_xp, embed_aff, drop_embed])
    else:
        await interaction.response.send_message(embeds=[embed_cat, embed_xp, embed_aff])

# -------------------------
# 10) Bot class (commands.Bot)
#     - Use setup_hook to register cog + sync guild commands
# -------------------------

async def preload_item_images():
    async with aiohttp.ClientSession() as session:
        for category, items in items_data.items():
            for item in items:
                for key in ("icon", "icon_gray"):
                    url = item.get(key)
                    if url and url not in image_cache:
                        try:
                            async with session.get(url) as resp:
                                if resp.status == 200:
                                    data = await resp.read()
                                    image_cache[url] = Image.open(BytesIO(data)).convert("RGBA")
                                    print(f"✅ Cached: {url}")
                        except Exception as e:
                            print(f"⚠️ Failed to preload {url}: {e}")
                            
                            
class CatBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        # 🔹 PRELOAD ITEM IMAGES FIRST
        print("🔄 Preloading item images...")
        await preload_item_images()
        print("✅ Preloading done.")
        print("🔄 Preloading item images...")
        await preload_item_images()
        print("🔄 Preloading cup shuffle frames...")
        await preload_cup_frames()
        print("✅ All preloading done.")
        print("🔧 setup_hook running. discord.py version:", getattr(discord, "__version__", "unknown"))

        # Load all Cogs dynamically
        cog_classes = []
        for obj in globals().values():
            if isinstance(obj, type):
                try:
                    if issubclass(obj, commands.Cog) and obj is not commands.Cog:
                        cog_classes.append(obj)
                except TypeError:
                    pass

        print("Found Cog classes to load:", [c.__name__ for c in cog_classes])

        for cog_cls in cog_classes:
            try:
                await self.add_cog(cog_cls(self))
                print(f"✅ Loaded cog: {cog_cls.__name__}")
            except Exception as e:
                print(f"❌ Failed to load cog {cog_cls.__name__}: {type(e).__name__}: {e}")

        # 🔹 Sync commands to all allowed guilds instantly
        for gid in GUILD_IDS:
            try:
                guild_obj = discord.Object(id=gid)
                await self.tree.sync(guild=guild_obj)
                print(f"📌 Commands synced to guild {gid} (instant).")
            except Exception as e:
                print(f"⚠️ Guild {gid} sync failed: {type(e).__name__}: {e}")

        print("Setup complete.")

    async def on_ready(self):
        print(f"✅ Bot ready as {self.user} (id={self.user.id})")
        try:
            cmds = list(self.tree.get_commands())
            print(f"📋 Registered application commands: {len(cmds)}")
        except Exception:
            pass



bot = CatBot()
# -------------------------
# 11) Slash commands: pet / feed / takephoto / play
# -------------------------
@bot.tree.command(name="pet", description="Pet kitty")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def pet_command(interaction: discord.Interaction):
    await interaction_with_cat(interaction, random.choice(pet_phrases), cat_pet_images)

@bot.tree.command(name="feed", description="Feed kitty")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def feed_command(interaction: discord.Interaction):
    await interaction_with_cat(interaction, random.choice(feed_phrases), cat_feed_images)

@bot.tree.command(name="takephoto", description="Take a picture of kitty")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def photo_command(interaction: discord.Interaction):
    await interaction_with_cat(interaction, random.choice(photo_phrases), cat_photo_images)

@bot.tree.command(name="play", description="Play with Byeol")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def play_command(interaction: discord.Interaction):
    await interaction_with_cat(interaction, random.choice(play_phr), cat_play_images)

# -------------------------
# 12) Inventory command + InventoryView (paged)
# -------------------------
class InventoryView(View):
    def __init__(self, user_id, display_name, items_per_page=10):
        super().__init__(timeout=None)
        self.user_id = user_id
        self.display_name = display_name
        self.page = 0
        self.items_per_page = items_per_page
        self.inventory = get_inventory(user_id)
        self.total_pages = max(1, (len(self.inventory) - 1) // self.items_per_page + 1)

    def get_page_items(self):
        items_list = list(self.inventory.items())
        start = self.page * self.items_per_page
        end = start + self.items_per_page
        return items_list[start:end]

    def make_embed(self):
        lines = [f"{name} × {amount}" for name, amount in self.get_page_items()]
        embed = discord.Embed(
            title=f"{self.display_name}'s Inventory",
            description="\n".join(lines) if lines else "📦 Your inventory is empty.",
            color=discord.Color.blue()
        )
        embed.set_author(name=CAT_NAME, icon_url=CAT_ICON)
        embed.set_footer(text=f"Page {self.page + 1}/{self.total_pages}")
        return embed

    async def update_message(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.primary)
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        else:
            self.page = self.total_pages - 1  # wrap-around
        await self.update_message(interaction)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self.total_pages - 1:
            self.page += 1
        else:
            self.page = 0  # wrap-around
        await self.update_message(interaction)

@bot.tree.command(name="inventory", description="Check your inventory")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def inventory_command(interaction: discord.Interaction):
    inv = get_inventory(interaction.user.id)
    if not inv:
        await interaction.response.send_message("📦 Your inventory is empty.", ephemeral=True)
        return
    view = InventoryView(interaction.user.id, interaction.user.display_name)
    await interaction.response.send_message(embed=view.make_embed(), view=view)

# -------------------------
# 13) Collection view: visual grid of items (uses PIL + requests)
# -------------------------
class CollectionView(View):
    def __init__(self, inventory):
        super().__init__(timeout=None)
        self.inventory = inventory
        self.category = "treats"  # default starting category
        self.page = 0
        self.items_per_page = 9
        self.items = items_data.get(self.category, [])

    def get_page_items(self):
        start = self.page * self.items_per_page
        end = start + self.items_per_page
        return self.items[start:end]

    def make_embed(self):
        # Create a 3x3 grid image with icons (size/padding chosen to match earlier code)
        cols, rows = 3, 3
        size = 32
        padding = 10
        grid_width = cols * size + (cols - 1) * padding
        grid_height = rows * size + (rows - 1) * padding

        grid_img = Image.new("RGBA", (grid_width, grid_height), (255, 255, 255, 0))
        for idx, item in enumerate(self.get_page_items()):
            x = (idx % cols) * (size + padding)
            y = (idx // cols) * (size + padding)
            # Use grayscale icon if user doesn't own the item
            icon_url = item.get("icon") if self.inventory.get(item["name"], 0) > 0 else item.get("icon_gray", item.get("icon"))
            icon_img = image_cache.get(icon_url)
            if icon_img:
                icon = icon_img.resize((size, size), Image.NEAREST)
                grid_img.paste(icon, (x, y), icon)
            else:
                placeholder = Image.new("RGBA", (size, size), (200, 200, 200, 128))
                grid_img.paste(placeholder, (x, y))

        buffer = BytesIO()
        grid_img.save(buffer, format="PNG")
        buffer.seek(0)

        file = discord.File(fp=buffer, filename="collection.png")

        # 🔹 Progress calculation
        total_items = len(self.items)
        owned_count = sum(1 for item in self.items if self.inventory.get(item["name"], 0) > 0)
        progress_percent = round((owned_count / total_items) * 100) if total_items > 0 else 0

        total_pages = max(1, (len(self.items) - 1) // self.items_per_page + 1)
        embed = discord.Embed(
            title=f"{self.category.capitalize()} Collection",
            description=(
                f"Page {self.page + 1}/{total_pages}\n"
                f"**Progress:** {progress_percent}% ({owned_count}/{total_items} items)"
            ),
            color=discord.Color.blue()
        )
        embed.set_image(url="attachment://collection.png")
        return embed, file

    async def update_message(self, interaction: discord.Interaction):
        self.items = items_data.get(self.category, [])
        embed, file = self.make_embed()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.primary)
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        await self.update_message(interaction)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if (self.page + 1) * self.items_per_page < len(self.items):
            self.page += 1
        await self.update_message(interaction)

    @discord.ui.button(label="Toggle Category", style=discord.ButtonStyle.secondary)
    async def toggle_category(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = 0
        self.category = "toys" if self.category == "treats" else "treats"
        await self.update_message(interaction)

@bot.tree.command(name="collection", description="View your full item collection")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def collection_command(interaction: discord.Interaction):
    inventory = get_inventory(interaction.user.id)
    view = CollectionView(inventory)
    embed, file = view.make_embed()
    await interaction.response.send_message(embed=embed, file=file, view=view)

# -------------------------
# 14) Profile & Affection commands
# -------------------------

affection_phrases = {
    1: [
        "Hmm... you're alright, I guess. 🐾",
        "Meh... I suppose you’re not *too* bad.",
        "I don’t trust you yet, hooman... but you smell okay."
    ],
    2: [
        "Oh, it's you! I like seeing you around. 💖",
        "You’re kinda growing on me... like a comfy blanket.",
        "I might share my nap spot with you... maybe."
    ],
    3: [
        "Yay! You’re one of my favorite humans now! 🐱",
        "You always bring me the best vibes. 💗",
        "I purr when I see you now. That’s serious business."
    ],
    4: [
        "You're my best friend now! 😻",
        "I’ll even let you boop my nose. That’s rare.",
        "I saved you a seat in my sunbeam."
    ],
    5: [
        "I love you more than catnip! 💞",
        "You’re my human. Forever. 🐾",
        "If I could bake you cookies, I would."
    ]
}
@bot.tree.command(name="profile", description="View Byeol's profile with level and affection")
@app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
async def profile_command(interaction: discord.Interaction):
    user = interaction.user
    user_id = str(user.id)

    # ----- XP / Level -----
    user_data = xp_data.get(user_id, {"xp": 0})
    xp = user_data.get("xp", 0)
    level = level_from_xp(xp)

    xp_for_this_level = xp_required_for_level(level)
    xp_for_next_level = xp_required_for_level(level + 1)
    xp_in_level = max(0, xp - xp_for_this_level)
    xp_needed = max(1, xp_for_next_level - xp_for_this_level)
    level_bar_display = level_bar(xp, level, xp_required_for_level)

    level_phrase = random.choice([
        f"You've reached level {level}! You're growing fast~ 🌱",
        f"Whoa! Level {level}? You're amazing~"
    ])

    # ----- Affection -----
    aff_data = affection_data.get(user_id, {"affection": 0})
    affection = aff_data.get("affection", 0)
    aff_level = level_from_affection(affection)

    aff_for_this_level = affection_required_for_level(aff_level)
    aff_for_next_level = affection_required_for_level(aff_level + 1)
    aff_in_level = max(0, affection - aff_for_this_level)
    aff_needed = max(1, aff_for_next_level - aff_for_this_level)
    affection_bar_display = level_bar(affection, aff_level, affection_required_for_level)\
        .replace("🟦", "💖").replace("⬜", "🤍")

    affection_phrase = random.choice(
        affection_phrases.get(aff_level, ["Byeol stares at you with deep admiration. 💗"])
    )

    # ----- Mood -----
    moods = ["sleepy", "curious", "hungry", "clingy"]
    mood_emojis = {"sleepy": "😴", "curious": "😺", "hungry": "🍖", "clingy": "🐾"}
    mood_phrases = {
        "sleepy": ["I'm just a lil' sleepy bean...", "Yaaaawn... can we nap together?"],
        "curious": ["So many things to discover! 🧭", "What’s this? What’s that?"],
        "hungry": ["Did someone say snacks?!", "Feed me mojos or affection!"],
        "clingy": ["Don’t leave me alone... ever 🥺", "I'll follow you everywhere~"]
    }
    mood = random.choice(moods)
    mood_emoji = mood_emojis[mood]
    mood_phrase = random.choice(mood_phrases[mood])

    # ----- Embed -----
    embed = discord.Embed(
        title=f"🌟 Byeol's Profile for {user.display_name}",
        description=f"{mood_emoji} {mood_phrase}",
        color=discord.Color.purple()
    )
    embed.set_thumbnail(url=CAT_ICON)

    # Level section
    embed.add_field(
        name="✨ Level",
        value=f"{level_phrase}\n🌱 `{xp_in_level} / {xp_needed}`\n{level_bar_display}",
        inline=False
    )

    # Affection section
    embed.add_field(
        name="💗 Affection",
        value=f"Level {aff_level}\n*{affection_phrase}*\n🐾 `{aff_in_level} / {aff_needed}`\n{affection_bar_display}",
        inline=False
    )

    await interaction.response.send_message(embed=embed)

# -------------------------
# 15) Mini-games: BugGame (fixed) + Cup Shuffle
#     - BugGameView stores message properly so it can edit
# -------------------------
# Reward phrases per game
bug_reward_phrases = [
    "💰 Byeol paws over your bug-catching bounty.",
    "😸 'You trapped it! Here's your shiny reward!'",
    "🐾 Byeol buries the bug under coins for you to find.",
    "✨ 'Consider this your hunter’s bounty!'",
    "😼 Byeol flicks a coin into your palm like a mob boss.",
    "🐱 'You caught it! You’re my favorite human today.'",
    "💖 Byeol purrs loudly and drops a pile of coins in your lap.",
    "🐟 'No bug escapes us! Here’s your payment.'"
]

cup_reward_phrases = [
    "🍪 Byeol slides the cookie your way with a smile.",
    "😺 'You found it! Well played!'",
    "🐾 Byeol gives you a proud nod — you kept your eyes sharp.",
    "✨ 'A sweet reward for a sharp mind!'",
    "💖 Byeol purrs as she hands over the coins.",
    "🍪 'One cookie, plus some shiny coins for you!'",
    "🐱 Byeol twitches her tail happily — a perfect guess!"
]

memory_reward_phrases = [
    "🐱 'You remembered everything! Amazing!'",
    "🐾 Byeol gives you an approving slow blink.",
    "✨ 'A purrfect memory deserves a purrfect reward!'",
    "😺 'I knew you had it in you!'",
    "💖 Byeol rubs her head against you in delight."
]


CAT_COIN_ICON = "https://cdn.discordapp.com/attachments/1225789085763764224/1404831254041595935/coin.png?ex=689c9e8f&is=689b4d0f&hm=7441d9aee0b5b87d3ffb29a823dc3d8722b028722068e5d69e4bd1d90d38612e&"
CAT_COIN_NAME = "Cat Coin"

# Cup game images
CUP_IMAGE = "https://raw.githubusercontent.com/KseniyaSavina/byeol-assets/refs/heads/main/cup.png"
CUP_WITH_COOKIE_IMAGE = "https://raw.githubusercontent.com/KseniyaSavina/byeol-assets/refs/heads/main/cup_with_cookie.png"
TREAT_IMAGE = "https://raw.githubusercontent.com/KseniyaSavina/byeol-assets/refs/heads/main/treat.png"

# -------------------------
# Bug catcher game view
# -------------------------
class BugGameView(View):
    def __init__(self, player):
        super().__init__(timeout=20)
        self.player = player
        self.grid_size = 5
        self.net_row = self.grid_size - 1
        self.net_col = self.grid_size // 2
        self.bug_row = 0
        self.bug_col = random.randint(0, self.grid_size - 1)
        self.message = None
        self.bug_task = asyncio.create_task(self.move_bug_auto())

    def make_grid(self):
        grid = [["⬛"] * self.grid_size for _ in range(self.grid_size)]
        grid[self.bug_row][self.bug_col] = "🪳"
        grid[self.net_row][self.net_col] = "🪤"
        return "\n".join("".join(row) for row in grid)

    def make_embed(self):
        embed = discord.Embed(
            title="🪳 Catch the Cockroach!",
            description=self.make_grid(),
            color=discord.Color.orange()
        )
        embed.set_footer(text="Move the trap with ⬅️ ➡️ to catch the bug!")
        return embed

    async def move_bug_auto(self):
        try:
            while True:
                await asyncio.sleep(2)
                if self.bug_row < self.grid_size - 1:
                    if random.random() < 0.4:
                        self.bug_col = max(0, min(self.grid_size - 1, self.bug_col + random.choice([-1, 1])))
                    self.bug_row += 1
                    await self.update_board()
                else:
                    await self.end_game(win=False)
                    break
        except asyncio.CancelledError:
            pass

    async def update_board(self):
        if self.bug_row == self.grid_size - 1 and self.net_col == self.bug_col:
            await self.end_game(win=True)
            return
        if self.message:
            try:
                await self.message.edit(embed=self.make_embed(), view=self)
            except Exception:
                pass

    async def end_game(self, win):
        try:
            self.clear_items()
        except Exception:
            pass
        if not self.bug_task.cancelled():
            self.bug_task.cancel()
        if win:
            coins_won = random.randint(5, 15)
            await add_item_to_inventory(self.player.id, CAT_COIN_NAME, coins_won)
            phrase = random.choice(bug_reward_phrases)
            embed = discord.Embed(
                title="🎉 You caught the bug!",
                description=f"{phrase}\n\n**+{coins_won} Cat Coins** 💰",
                color=discord.Color.gold()
            )
            embed.set_thumbnail(url=CAT_COIN_ICON)
        else:
            embed = discord.Embed(
                title="🪳 The bug escaped...",
                description="Byeol looks disappointed... maybe next time.",
                color=discord.Color.red()
            )
        if self.message:
            try:
                await self.message.edit(embed=embed, view=None)
            except Exception:
                pass

    @discord.ui.button(label="⬅️", style=discord.ButtonStyle.secondary)
    async def move_left(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.player:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return
        self.net_col = max(0, self.net_col - 1)
        await self.update_board()
        await interaction.response.defer()

    @discord.ui.button(label="➡️", style=discord.ButtonStyle.secondary)
    async def move_right(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.player:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return
        self.net_col = min(self.grid_size - 1, self.net_col + 1)
        await self.update_board()
        await interaction.response.defer()

# -------------------------
# Cup shuffle game view
# -------------------------
# --- Helper to load images from URL ---
async def get_image(url):
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            data = await resp.read()
            return Image.open(BytesIO(data)).convert("RGBA")

# --- Combine 3 cups into one image ---
# --- Combine 3 cups into one image (smaller + centered) ---
async def make_cup_row(treat_index=None, reveal=False):
    cup_img = await get_image(CUP_IMAGE)
    cup_treat_img = await get_image(CUP_WITH_COOKIE_IMAGE)

    # 🔹 Resize cups to emoji size
    emoji_size = (64, 64)
    cup_img = cup_img.resize(emoji_size, Image.LANCZOS)
    cup_treat_img = cup_treat_img.resize(emoji_size, Image.LANCZOS)

    width, height = emoji_size

    # 🔹 Create a wider canvas so cups appear centered
    total_width = width * 3 + 40  # 40px extra padding for centering space
    combined = Image.new("RGBA", (total_width, height), (255, 255, 255, 0))

    # 🔹 Calculate starting x to center cups
    start_x = (total_width - (width * 3)) // 2

    for i in range(3):
        x = start_x + (i * width)
        if reveal and i == treat_index:
            combined.paste(cup_treat_img, (x, 0), cup_treat_img)
        else:
            combined.paste(cup_img, (x, 0), cup_img)

    buffer = BytesIO()
    combined.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer

# --- Cup Shuffle Game View ---
class CupGameView(View):
    def __init__(self, player):
        super().__init__(timeout=15)
        self.player = player
        self.treat_position = random.randint(0, 2)
        self.frames = cup_frame_cache 

    async def start_game(self, interaction):
        pos = self.treat_position

        # Initial memorization display (reveal treat)
        buffer = await make_cup_row(pos, reveal=True)
        file = discord.File(fp=buffer, filename="cups.png")
        embed = discord.Embed(
            title="🐾 Cup Shuffle Game",
            description="Memorize where the treat is!",
            color=0xffc0cb
        )
        embed.set_image(url="attachment://cups.png")
        await interaction.response.send_message(embed=embed, file=file)
        msg = await interaction.original_response()

        await asyncio.sleep(2)

        # Shuffle animation
        shuffle_times = random.randint(6, 8)
        for _ in range(shuffle_times):
            await asyncio.sleep(1)
            swap_a, swap_b = random.sample(range(3), 2)
            if pos == swap_a:
                pos = swap_b
            elif pos == swap_b:
                pos = swap_a

            buffer = await make_cup_row(pos, reveal=True)
            file = discord.File(fp=buffer, filename="cups.png")
            anim_embed = discord.Embed(
                title="🐾 Cup Shuffle Game",
                description=random.choice([
                    "Byeol watches intently... 👀",
                    "Byeol's tail twitches with excitement! 🐾",
                    "Her ears perk up at every move. 😺",
                    "She leans closer, eyes locked on the cups. 🐱",
                    "A little paw taps the table impatiently. 🐾"
                ]),
                color=0xffc0cb
            )
            anim_embed.set_image(url="attachment://cups.png")
            await msg.edit(embed=anim_embed, attachments=[file])

        self.treat_position = pos

        # Hide treat before guess
        buffer = await make_cup_row(None, reveal=False)
        file = discord.File(fp=buffer, filename="cups.png")
        hide_final_embed = discord.Embed(
            title="🐾 Cup Shuffle Game",
            description="The treat is hidden... now guess!",
            color=0xffc0cb
        )
        hide_final_embed.set_image(url="attachment://cups.png")
        await msg.edit(embed=hide_final_embed, attachments=[file])

        # Guess phase
        guess_embed = discord.Embed(
            title="🐾 Which cup has the treat?",
            description="Pick a cup below to see if you’re right!",
            color=0xffc0cb
        )
        view = CupGuessView(self.player, self.treat_position)
        await interaction.followup.send(embed=guess_embed, view=view)

# --- Guess View ---
class CupGuessView(View):
    def __init__(self, player, treat_position):
        super().__init__(timeout=10)
        self.player = player
        self.treat_position = treat_position
        for i in range(3):
            self.add_item(CupButton(i, self.treat_position, self.player))

# --- Guess Buttons ---
class CupButton(discord.ui.Button):
    def __init__(self, index, treat_position, player):
        super().__init__(label=f"Cup {index+1}", style=discord.ButtonStyle.primary)
        self.index = index
        self.treat_position = treat_position
        self.player = player

    async def callback(self, interaction: discord.Interaction):
        if interaction.user != self.player:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return

        # Always show 3 cups with treat revealed in final result
        buffer = await make_cup_row(self.treat_position, reveal=True)
        file = discord.File(fp=buffer, filename="cups.png")

        if self.index == self.treat_position:
            coins = random.randint(5, 15)
            await add_item_to_inventory(self.player.id, CAT_COIN_NAME, coins)
            phrase = random.choice(cup_reward_phrases)
            embed = discord.Embed(
                title="🎉 You found the treat!",
                description=f"{phrase}\n\n**+{coins} Cat Coins** 💰",
                color=discord.Color.gold()
            )
            embed.set_thumbnail(url=CAT_COIN_ICON)
        else:
            embed = discord.Embed(
                title="❌ Wrong Cup!",
                description=f"Byeol tilts her head... the treat was under Cup {self.treat_position + 1}.",
                color=discord.Color.red()
            )

        embed.set_image(url="attachment://cups.png")
        await interaction.response.edit_message(embed=embed, attachments=[file], view=None)
        
        
#Memory Gamee

class MemoryGameView(View):
    def __init__(self, player):
        super().__init__(timeout=150)  # 2.5 minutes to complete
        self.player = player
        self.emojis = ["🐾", "🐱", "🐟", "🧶", "🐭", "💤", "🍣", "🐈"] * 2
        random.shuffle(self.emojis)
        self.revealed = [False] * 16
        self.temp_reveal = []
        self.locked = False  # prevents clicks while two cards are up
        self.start_time = datetime.datetime.now(datetime.timezone.utc)
        self.message = None
        self.timer_task = asyncio.create_task(self.update_timer())
        self.update_buttons()

    def update_buttons(self, reveal_all=False):
        """Update the board buttons. If reveal_all=True, show all emojis."""
        self.clear_items()
        for i in range(16):
            if reveal_all:
                label = self.emojis[i]
            else:
                label = self.emojis[i] if self.revealed[i] or i in self.temp_reveal else "⬜"
            row = i // 4
            self.add_item(MemoryCardButton(i, label, self, row=row))

    def get_time_left(self):
        elapsed = (datetime.datetime.now(datetime.timezone.utc) - self.start_time).total_seconds()
        return max(0, 150 - int(elapsed))

    async def update_timer(self):
        """Update the timer in the embed every second, end game if time is up."""
        while True:
            await asyncio.sleep(1)
            time_left = self.get_time_left()
            if time_left <= 0:
                await self.end_game(win=False, reason="⏳ Time's up! You ran out of time.", reveal_all=True)
                break
            if self.message:
                try:
                    embed = self.make_embed()
                    await self.message.edit(embed=embed, view=self)
                except Exception:
                    pass

    def make_embed(self):
        time_left = self.get_time_left()
        mins = time_left // 60
        secs = time_left % 60
        timer_text = f"⏳ Time left: {mins:02}:{secs:02}"

        # Change color if less than or equal to 30 seconds
        color = discord.Color.purple() if time_left > 30 else discord.Color.red()

        return discord.Embed(
            title="🧶 Memory Match Game",
            description=(
                f"```Match all the cute cat-themed cards before time runs out!\n"
                f"Click two cards to flip them. If they match, they stay revealed!```\n{timer_text}"
            ),
            color=color
        )

    async def flip_card(self, index, interaction):
        if self.locked or index in self.temp_reveal or self.revealed[index]:
            await interaction.response.defer()
            return

        self.temp_reveal.append(index)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

        if len(self.temp_reveal) == 2:
            self.locked = True
            await asyncio.sleep(0.5)
            first, second = self.temp_reveal
            if self.emojis[first] == self.emojis[second]:
                self.revealed[first] = True
                self.revealed[second] = True
            self.temp_reveal.clear()
            self.update_buttons()
            await self.message.edit(embed=self.make_embed(), view=self)
            self.locked = False

            if all(self.revealed):
                await self.end_game(win=True)

    async def end_game(self, win, reason=None, reveal_all=False):
        self.clear_items()
        if not self.timer_task.cancelled():
            self.timer_task.cancel()
        if reveal_all:
            self.update_buttons(reveal_all=True)
        if win:
            coins_won = random.randint(15, 30)
            await add_item_to_inventory(self.player.id, CAT_COIN_NAME, coins_won)
            phrase = random.choice(memory_reward_phrases)
            embed = discord.Embed(
                title="🎉 You matched all the cards!",
                description=f"{phrase}\n\n**+{coins_won} Cat Coins** 💰",
                color=discord.Color.gold()
            )
            embed.set_thumbnail(url=CAT_COIN_ICON)
        else:
            embed = discord.Embed(
                title="❌ Game Over",
                description=reason or "Better luck next time!",
                color=discord.Color.red()
            )
        if self.message:
            try:
                await self.message.edit(embed=embed, view=self)
            except Exception:
                pass

class MemoryCardButton(discord.ui.Button):
    def __init__(self, index, label, game_view, row):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=row)
        self.index = index
        self.game_view = game_view

    async def callback(self, interaction: discord.Interaction):
        if interaction.user != self.game_view.player:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return
        await self.game_view.flip_card(self.index, interaction)

# -------------------------
# 16) WorkGames Cog: registers /work command
#     - placed in a Cog so it loads cleanly in setup_hook
# -------------------------
class WorkGames(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # app_commands.command inside Cog will be registered when the cog is added
    @app_commands.command(name="work", description="Do some work to earn coins!")
    @app_commands.guilds(*(discord.Object(id=g) for g in GUILD_IDS))
    async def work_command(self, interaction: discord.Interaction):
        user_key = str(interaction.user.id)

        # Check cooldown
        if is_work_on_cooldown(user_key):
            remaining = get_work_cooldown_remaining(user_key)
            await interaction.response.send_message(
                f"⏳ You need to rest before working again!\nPlease wait **{format_cooldown(remaining)}**.",
                ephemeral=True
            )
            return

        # Set cooldown
        work_cooldowns[user_key] = datetime.datetime.now(datetime.timezone.utc)

        # Choose game
        game_choice = random.choice(["bug", "cup", "memory"])

        if game_choice == "bug":
            view = BugGameView(interaction.user)
            await interaction.response.send_message(embed=view.make_embed(), view=view)
            try:
                view.message = await interaction.original_response()
            except Exception:
                view.message = None

        elif game_choice == "cup":
            cup_game = CupGameView(interaction.user)
            await cup_game.start_game(interaction)

        elif game_choice == "memory":
            view = MemoryGameView(interaction.user)
            embed = discord.Embed(
                title="🧶 Memory Match Game",
                description=(
                    "```Match all the cards before time runs out!\n"
                    "Click two cards to flip them. If they match, they stay revealed!```"
                ),
                color=discord.Color.purple()
            )
            await interaction.response.send_message(embed=embed, view=view)
            try:
                view.message = await interaction.original_response()
            except Exception:
                view.message = None

# -------------------------
# 17) Run the bot
# -------------------------
if __name__ == "__main__":
    # final reminder for token
    if not TOKEN:
        print("Error: DISCORD_TOKEN environment variable not found. Exiting.")
    else:
        bot.run(TOKEN)
