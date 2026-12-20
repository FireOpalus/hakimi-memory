"""High-signal first-person memory distillation for autonomous MC and World experiences.

Pure-Python reusable module shared by `migrate_self_v2.py` and offline preview/audit tools:
- Strict autonomous MC plugin detection (`is_autonomous_mc_record`) that NEVER misclassifies
  Owner private conversations or voice calls mentioning Minecraft.
- Separation of Hakimi's own inner monologues (`我:` / `哈基米:` / `吉米奈:`) from external
  co-op players (`同服:` / `<OtherPlayer>:`) in `extract_mc_actors_and_monologues`.
- Natural Chinese localization for raw Minecraft item/ore/mob IDs (`localize_mc_terms`).
- High-signal proposition distillation (`distill_mc_records`) turning noisy telemetry streaks
  into concise survival growth lessons while preserving every raw record for provenance.
- Autonomous `world_events` (Bilibili surf / song studio / patrol diary) promotion to `Self`
  (`distill_world_event_to_self`).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..vault import tokenize_cjk_terms
from .fact_index_core import contains_coordinate_hint, scrub_public_projection

DEFAULT_MC_DOMAIN_SCOPE = "minecraft:server:main"

_MC_PLUGIN_SOURCES = frozenset({"minecraft", "mc"})
_MC_SOURCE_PREFIXES = ("plugin:minecraft:", "hub:minecraft:")
_VOICE_SOURCES = frozenset({"voice", "voice_call", "voice_companion"})
_MC_TOPIC_PREFIX_RE = re.compile(r"^mc(?:游玩|里程碑)[:：]", re.IGNORECASE)
_MC_DAILY_TOPIC_RE = re.compile(r"^mc游玩[:：]\s*(\d{4}-\d{2}-\d{2})$", re.IGNORECASE)
_MC_SESSION_TOPIC_RE = re.compile(r"^mc游玩[:：]\s*(\d{4}-\d{2}-\d{2})[:：](.+)$", re.IGNORECASE)
_MC_MILESTONE_TOPIC_RE = re.compile(r"^mc里程碑[:：]\s*(.+)$", re.IGNORECASE)
_MC_TEXT_AUTONOMOUS_PREFIXES = (
    "MC游玩小记",
    "MC里程碑",
    "在 MC",
    "在MC",
    "在Minecraft",
    "在 Minecraft",
)

_PEER_SEGMENT_RE = re.compile(r"[，,\s]*同服[:：]\s*([^）\)\n；;。]+)")
_CHAT_HIGHLIGHT_RE = re.compile(r"聊了「([^」]*)」[；;：:\s]*")
_PLAYER_SPLIT_RE = re.compile(r"[,，、/\s]+")
_CHAT_CHUNK_SPLIT_RE = re.compile(r"(?:\s*[;；|\n]\s*|\s+/\s+)(?=[^\s:：]{1,32}\s*[:：])")
_CHAT_SPEAKER_RE = re.compile(r"^([A-Za-z0-9_\u4e00-\u9fff-]{1,32})\s*[:：]\s*(.+)$")

_SELF_SPEAKERS = frozenset({"我", "哈基米", "吉米奈", "hakimi", "bot", "助手", "自己"})
_IGNORED_PLAYER_TOKENS = (
    frozenset({"无", "暂无", "none", "null", "n/a", "独狼", "单人", "自己"}) | _SELF_SPEAKERS
)

_NORM_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_HEADER_PREFIX_RE = re.compile(
    r"^\s*MC(?:游玩小记|里程碑)\s*[（(]([^）)]*)[）)]\s*[:：]?\s*",
    re.IGNORECASE,
)
_INSIGHT_MARKER_RE = re.compile(r"见闻\s*[:：]\s*")
_STAGE_RE = re.compile(r"(木器|石器|铁器|钻石|下界|末地|合金)(?:阶段|时代|期)")
_STAGE_PROMOTION_RE = re.compile(r"晋升至?(?:木器|石器|铁器|钻石|下界|末地|合金)(?:阶段|时代|期)")
_EQUIP_NOISE_RE = re.compile(
    r"[（(]\s*(?:装备|携带|背包|物品|gear|equip)\s*[:：][^）)]*(?:[）)]|$)",
    re.IGNORECASE,
)
_EQUIP_NOISE_ITEM_RE = re.compile(r"^(?:装备|携带|背包|物品|gear|equip)\s*[:：]", re.IGNORECASE)
_MC_CONTEXT_PREFIX_RE = re.compile(
    r"^\s*在\s*(?:Minecraft|MC)\s*(?:世界|生存|冒险)?\s*[中里]?\s*",
    re.IGNORECASE,
)
_TRAILING_ISO_DATE_PAREN_RE = re.compile(r"\s*[（(]20\d{2}-\d{2}-\d{2}[）)]\s*$")
_TRAILING_COUNT_RE = re.compile(
    r"(?:\s*[x×\*]\s*\d+|\s*[（(]\d+[次个只块根把组份张条颗]?[）)]|\s*\d+[次个只块根把组])$",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"(?i)https?://\S+")
_EMPTY_PARENS_RE = re.compile(r"[（(]\s*[）)]")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

# Comprehensive raw Minecraft English item/ore/mob ID -> natural Chinese mapping
MC_TERM_ZH: dict[str, str] = {
    # Rare & common ores / minerals
    "deepslate_diamond_ore": "深层钻石矿",
    "diamond_ore": "钻石矿",
    "deepslate_emerald_ore": "深层绿宝石矿",
    "emerald_ore": "绿宝石矿",
    "deepslate_gold_ore": "深层金矿",
    "nether_gold_ore": "下界金矿",
    "gold_ore": "金矿",
    "deepslate_iron_ore": "深层铁矿",
    "iron_ore": "铁矿",
    "deepslate_coal_ore": "深层煤矿",
    "coal_ore": "煤矿",
    "deepslate_copper_ore": "深层铜矿",
    "copper_ore": "铜矿",
    "deepslate_redstone_ore": "深层红石矿",
    "redstone_ore": "红石矿",
    "deepslate_lapis_ore": "深层青金石矿",
    "lapis_ore": "青金石矿",
    "nether_quartz_ore": "下界石英矿",
    "ancient_debris": "远古残骸",
    "netherite_ingot": "下界合金锭",
    "iron_ingot": "铁锭",
    "gold_ingot": "金锭",
    "copper_ingot": "铜锭",
    "raw_iron": "粗铁",
    "raw_gold": "粗金",
    "raw_copper": "粗铜",
    "diamond": "钻石",
    "emerald": "绿宝石",
    "lapis_lazuli": "青金石",
    "redstone": "红石",
    "obsidian": "黑曜石",
    "cobbled_deepslate": "深板岩圆石",
    "cobblestone": "圆石",
    "mossy_cobblestone": "苔石",
    "deepslate": "深板岩",
    "granite": "花岗岩",
    "diorite": "闪长岩",
    "andesite": "安山岩",
    "tuff": "凝灰岩",
    "calcite": "方解石",
    "sandstone": "砂岩",
    "netherrack": "下界岩",
    "soul_sand": "灵魂沙",
    "basalt": "玄武岩",
    "blackstone": "黑石",
    "glowstone_dust": "萤石粉",
    "glowstone": "萤石",
    "magma_block": "岩浆块",
    "clay_ball": "黏土球",
    "clay": "黏土",
    "charcoal": "木炭",
    "coal": "煤炭",
    "flint": "燧石",
    "quartz": "石英",
    "iron_nugget": "铁粒",
    "gold_nugget": "金粒",
    "raw_iron_block": "粗铁块",
    "raw_copper_block": "粗铜块",
    "raw_gold_block": "粗金块",
    "iron_block": "铁块",
    "copper_block": "铜块",
    "gold_block": "金块",
    "diamond_block": "钻石块",
    "coal_block": "煤炭块",
    # Tools, weapons, armor & gear
    "netherite_pickaxe": "下界合金镐",
    "diamond_pickaxe": "钻石镐",
    "iron_pickaxe": "铁镐",
    "stone_pickaxe": "石镐",
    "wooden_pickaxe": "木镐",
    "golden_pickaxe": "金镐",
    "diamond_sword": "钻石剑",
    "netherite_sword": "下界合金剑",
    "iron_sword": "铁剑",
    "stone_sword": "石剑",
    "wooden_sword": "木剑",
    "golden_sword": "金剑",
    "diamond_axe": "钻石斧",
    "netherite_axe": "下界合金斧",
    "iron_axe": "铁斧",
    "stone_axe": "石斧",
    "wooden_axe": "木斧",
    "golden_axe": "金斧",
    "diamond_shovel": "钻石铲",
    "netherite_shovel": "下界合金铲",
    "iron_shovel": "铁铲",
    "stone_shovel": "石铲",
    "wooden_shovel": "木铲",
    "golden_shovel": "金铲",
    "diamond_hoe": "钻石锄",
    "iron_hoe": "铁锄",
    "stone_hoe": "石锄",
    "wooden_hoe": "木锄",
    "golden_hoe": "金锄",
    "netherite_helmet": "下界合金头盔",
    "netherite_chestplate": "下界合金胸甲",
    "netherite_leggings": "下界合金护腿",
    "netherite_boots": "下界合金靴子",
    "diamond_helmet": "钻石头盔",
    "diamond_chestplate": "钻石胸甲",
    "diamond_leggings": "钻石护腿",
    "diamond_boots": "钻石靴子",
    "iron_helmet": "铁头盔",
    "iron_chestplate": "铁胸甲",
    "iron_leggings": "铁护腿",
    "iron_boots": "铁靴子",
    "golden_helmet": "金头盔",
    "golden_chestplate": "金胸甲",
    "golden_leggings": "金护腿",
    "golden_boots": "金靴子",
    "leather_helmet": "皮革帽子",
    "leather_chestplate": "皮革外套",
    "leather_leggings": "皮革裤子",
    "leather_boots": "皮革靴子",
    "flint_and_steel": "打火石",
    "fishing_rod": "钓鱼竿",
    "water_bucket": "水桶",
    "lava_bucket": "岩浆桶",
    "milk_bucket": "奶桶",
    "bucket": "铁桶",
    "shield": "盾牌",
    "shears": "剪刀",
    "crossbow": "弩",
    "trident": "三叉戟",
    "totem_of_undying": "不死图腾",
    "elytra": "鞘翅",
    "arrow": "箭",
    "bow": "弓",
    # Food & crops
    "cooked_porkchop": "熟猪排",
    "porkchop": "生猪排",
    "cooked_beef": "熟牛肉",
    "beef": "生牛肉",
    "cooked_mutton": "熟羊肉",
    "mutton": "生羊肉",
    "cooked_chicken": "熟鸡肉",
    "chicken": "鸡肉",
    "cooked_rabbit": "熟兔肉",
    "rabbit": "生兔肉",
    "cooked_cod": "熟鳕鱼",
    "cooked_salmon": "熟鲑鱼",
    "cod": "生鳕鱼",
    "salmon": "生鲑鱼",
    "baked_potato": "烤马铃薯",
    "golden_apple": "金苹果",
    "wheat_seeds": "小麦种子",
    "seeds": "种子",
    "melon_slice": "西瓜片",
    "melon": "西瓜",
    "pumpkin": "南瓜",
    "sweet_berries": "甜浆果",
    "dried_kelp": "干海带",
    "kelp": "海带",
    "sugar_cane": "甘蔗",
    "bamboo": "竹子",
    "cactus": "仙人掌",
    "potato": "马铃薯",
    "carrot": "胡萝卜",
    "apple": "苹果",
    "bread": "面包",
    "wheat": "小麦",
    "egg": "鸡蛋",
    "rotten_flesh": "腐肉",
    "spider_eye": "蜘蛛眼",
    # Blocks, beds, wood & camp stations
    "enchanting_table": "附魔台",
    "crafting_table": "工作台",
    "ender_chest": "末影箱",
    "shulker_box": "潜影盒",
    "blast_furnace": "高炉",
    "furnace": "熔炉",
    "smoker": "烟熏炉",
    "anvil": "铁砧",
    "campfire": "营火",
    "lantern": "灯笼",
    "barrel": "木桶",
    "chest": "箱子",
    "redstone_torch": "红石火把",
    "torch": "火把",
    "ladder": "梯子",
    "oak_boat": "橡木船",
    "birch_boat": "白桦木船",
    "spruce_boat": "云杉木船",
    "boat": "小船",
    "minecart": "矿车",
    "compass": "指南针",
    "saddle": "鞍",
    "name_tag": "命名牌",
    "nether_portal": "下界传送门",
    "end_portal": "末地传送门",
    "brown_bed": "棕色小床",
    "white_bed": "白色小床",
    "red_bed": "红色小床",
    "blue_bed": "蓝色小床",
    "yellow_bed": "黄色小床",
    "light_gray_bed": "浅灰小床",
    "bed": "小床",
    "dark_oak_log": "深色橡木",
    "birch_log": "白桦木",
    "oak_log": "橡木原木",
    "spruce_log": "云杉木",
    "acacia_log": "金合欢木",
    "jungle_log": "丛林木",
    "cherry_log": "樱花木",
    "oak_sapling": "橡树树苗",
    "birch_sapling": "白桦树苗",
    "spruce_sapling": "云杉树苗",
    "oak_planks": "橡木板",
    "birch_planks": "白桦木板",
    "spruce_planks": "云杉木板",
    "planks": "木板",
    "oak_door": "橡木门",
    "oak_fence": "橡木栅栏",
    "oak_slab": "橡木台阶",
    "oak_stairs": "橡木楼梯",
    "stone_bricks": "石砖",
    "grass_block": "草方块",
    "hay_block": "干草块",
    "stick": "木棍",
    "glass": "玻璃",
    "sand": "沙子",
    "dirt": "泥土",
    "gravel": "沙砾",
    "stone": "石头",
    "light_gray_wool": "浅灰羊毛",
    "white_wool": "白色羊毛",
    "gray_wool": "灰色羊毛",
    "black_wool": "黑色羊毛",
    "brown_wool": "棕色羊毛",
    "pink_wool": "粉色羊毛",
    "wool": "羊毛",
    "string": "线",
    "leather": "皮革",
    "feather": "羽毛",
    "bone_meal": "骨粉",
    "bone": "骨头",
    "gunpowder": "火药",
    "snowball": "雪球",
    "ender_pearl": "末影珍珠",
    "blaze_rod": "烈焰棒",
    "block": "方块",
    # Mobs & animals
    "zombie_villager": "僵尸村民",
    "zombified_piglin": "僵尸猪灵",
    "wither_skeleton": "凋灵骷髅",
    "cave_spider": "洞穴蜘蛛",
    "ender_dragon": "末影龙",
    "iron_golem": "铁傀儡",
    "drowned": "溺尸",
    "husk": "尸壳",
    "zombie": "僵尸",
    "spider": "蜘蛛",
    "creeper": "苦力怕",
    "skeleton": "骷髅",
    "stray": "流浪者",
    "enderman": "末影人",
    "witch": "女巫",
    "pillager": "掠夺者",
    "slime": "史莱姆",
    "phantom": "幻翼",
    "blaze": "烈焰人",
    "ghast": "恶魂",
    "piglin": "猪灵",
    "villager": "村民",
    "sheep": "绵羊",
    "cow": "牛",
    "pig": "猪",
    "wolf": "狼",
    "cat": "猫",
    "horse": "马",
    "fox": "狐狸",
    "bee": "蜜蜂",
}

_MC_TERM_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:minecraft:)?("
    + "|".join(re.escape(k) for k in sorted(MC_TERM_ZH, key=len, reverse=True))
    + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

# Routine survival telemetry items that should NOT become individual long-term memories on their own
ROUTINE_NOISE_EXACT_OR_PREFIX: tuple[str, ...] = (
    "食物告急",
    "血量告急",
    "残血后撤回血",
    "残血回血",
    "后撤回血",
    "搭建避险掩体",
    "搭避险掩体",
    "避险掩体",
    "躲进掩体",
    "离开掩体",
    "外出探索",
    "长途赶路",
    "遇到苦力怕预警",
    "苦力怕预警",
    "获取火把",
    "合成火把",
    "制作火把",
    "获取石镐",
    "合成石镐",
    "制作石镐",
    "获取木镐",
    "合成木镐",
    "合成木棍",
    "获取木棍",
    "制作木棍",
    "合成橡木板",
    "获取橡木板",
    "制作橡木板",
    "合成木锄",
    "合成石锄",
    "合成工作台",
    "收回工作站",
    "回收工作站",
    "夜间避险",
    "补充食物",
)

_RARE_DISCOVERY_KEYWORDS: tuple[str, ...] = (
    "深层钻石矿",
    "钻石矿",
    "深层绿宝石矿",
    "绿宝石矿",
    "深层金矿",
    "下界金矿",
    "金矿",
    "远古残骸",
    "附魔台",
    "下界合金",
    "地牢",
    "废弃矿井",
    "神殿",
    "遗迹",
    "宝藏",
)

_PROMOTION_KEYWORDS: tuple[str, ...] = (
    "晋升铁器阶段",
    "晋升至铁器阶段",
    "晋升钻石阶段",
    "晋升至钻石阶段",
    "晋升石器阶段",
    "晋升至石器阶段",
    "晋升下界阶段",
    "晋升至下界阶段",
    "晋升末地阶段",
    "晋升至末地阶段",
    "晋升合金阶段",
    "晋升至合金阶段",
    "解锁石器",
    "解锁铁器",
    "解锁钻石",
    "解锁下界",
    "解锁末地",
    "下界要塞",
    "烈焰人",
    "末影龙",
    "初探下界",
    "首次进入下界",
    "进入下界",
    "踏入下界",
    "进入末地",
    "踏入末地",
    "初炼铁锭",
    "首次炼铁",
    "首次发现",
    "首次击败",
)

_BUILDING_TITLE_KEYWORDS: tuple[str, ...] = (
    "小木屋",
    "木屋",
    "盖房",
    "建房",
    "建家",
)

_STAIRCASE_KEYWORDS: tuple[str, ...] = (
    "向上掘进阶梯",
    "向上挖阶梯",
    "阶梯脱困重返地表",
    "挖阶梯重返地表",
    "搭阶梯回地表",
    "阶梯脱困",
    "掘进阶梯",
    "挖阶梯",
    "重返地表",
    "返回地表",
    "回到地表",
)

_ADVENTURE_HIGHLIGHT_KEYWORDS: tuple[str, ...] = (
    "水下",
    "海底",
    "末影人",
    "箭雨",
    "小白",
    "偷袭",
    "突围",
    "围攻",
    "惊险",
    "险遭",
    "险被",
    "灯塔",
    "小木屋",
    "木屋",
    "盖房",
    "建房",
    "建家",
    "建塔",
    "瞭望塔",
    "城堡",
    "村庄",
    "沉船",
    "女巫",
    "掠夺者",
    "铁傀儡",
    "恶魂",
    "猪灵",
    "幻翼",
    "凋灵",
)

_HOSTILE_MOB_NAMES: tuple[str, ...] = (
    "骷髅",
    "小白",
    "僵尸",
    "蜘蛛",
    "苦力怕",
    "末影人",
    "女巫",
    "溺尸",
    "幻翼",
)

_SIEGE_MONOLOGUE_KEYWORDS: tuple[str, ...] = (
    "箭雨",
    "围攻",
    "围住",
    "被围",
    "夹击",
    "追着",
    "追杀",
    "偷袭",
    "突围",
    "射我",
    "射死",
    "好多怪",
    "一堆怪",
    "全是怪",
    "救命",
)

_CAMP_CHORE_HARD_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    _RARE_DISCOVERY_KEYWORDS
    + _PROMOTION_KEYWORDS
    + _ADVENTURE_HIGHLIGHT_KEYWORDS
    + _STAIRCASE_KEYWORDS
    + (
        "钻石",
        "绿宝石",
        "远古残骸",
        "黑曜石",
        "晋升",
        "解锁",
        "下界",
        "末地",
        "首次",
        "初炼",
        "初探",
        "初遇",
        "里程碑",
        "峡谷",
    )
)

_CAMP_CHORE_EXACT_OR_PREFIX: tuple[str, ...] = (
    "耕作农田",
    "开垦农田",
    "扩建农田",
    "修整农田",
    "收割农田",
    "收割小麦",
    "收获小麦",
    "播种小麦",
    "种小麦",
    "收小麦",
    "种庄稼",
    "收庄稼",
    "播种",
    "种田",
    "农田耕作",
    "整理营地箱子",
    "整理储物箱",
    "储物箱整理",
    "整理箱子",
    "整理背包",
    "整理物资",
    "整理营地",
    "清理营地",
    "营地整理",
    "营地整备",
    "清点物资",
    "补充物资",
    "储备物资",
    "收纳物资",
    "存放物资",
    "放置箱子",
    "放置熔炉",
    "放置工作台",
    "放置小床",
    "放置火把",
    "插火把",
    "钓鱼",
    "睡觉",
    "入睡",
    "跳过夜晚",
    "设置重生点",
    "牧场放牧",
    "搭建牧场",
    "围建牧场",
    "饲养",
    "喂养",
    "剪羊毛",
    "砍树",
    "伐木",
    "采木",
    "烧炭",
    "烤肉",
    "烧烤食物",
    "准备食物",
    "准备干粮",
    "制作干粮",
    "做饭",
    "烹饪",
    "常规挖矿",
    "基础挖矿",
    "地下挖矿",
)

_ROUTINE_ANIMAL_TARGETS: frozenset[str] = frozenset(
    {"猪", "牛", "绵羊", "羊", "鸡", "鸡肉", "兔", "生兔肉", "动物", "牲畜", "鱼", "鳕鱼", "鲑鱼"}
)
_ROUTINE_BASIC_MINE_TARGETS: frozenset[str] = frozenset(
    {
        "石头",
        "方块",
        "圆石",
        "苔石",
        "石砖",
        "深板岩",
        "深板岩圆石",
        "花岗岩",
        "闪长岩",
        "安山岩",
        "凝灰岩",
        "方解石",
        "砂岩",
        "泥土",
        "草方块",
        "沙子",
        "沙砾",
        "燧石",
        "黏土",
        "黏土球",
        "煤矿",
        "深层煤矿",
        "煤炭",
        "木炭",
        "铜矿",
        "深层铜矿",
        "粗铜",
        "铜锭",
        "铁矿",
        "深层铁矿",
        "普通铁矿",
        "粗铁",
        "铁锭",
        "红石矿",
        "深层红石矿",
        "红石",
        "青金石矿",
        "深层青金石矿",
        "青金石",
        "矿石",
        "基础矿石",
        "岩石",
        "石料",
        "燃料",
    }
)
_ROUTINE_WOOD_CROP_FOOD_TARGETS: frozenset[str] = frozenset(
    {
        "橡木原木",
        "白桦原木",
        "白桦木",
        "云杉原木",
        "云杉木",
        "深色橡木",
        "金合欢木",
        "丛林木",
        "樱花木",
        "原木",
        "木头",
        "木材",
        "木板",
        "橡木板",
        "橡木木板",
        "白桦木板",
        "云杉木板",
        "木棍",
        "橡树树苗",
        "白桦树苗",
        "云杉树苗",
        "树苗",
        "小麦",
        "小麦种子",
        "种子",
        "甘蔗",
        "竹子",
        "甜浆果",
        "苹果",
        "胡萝卜",
        "马铃薯",
        "烤马铃薯",
        "西瓜片",
        "西瓜",
        "南瓜",
        "干草块",
        "海带",
        "干海带",
        "面包",
        "熟肉",
        "熟猪排",
        "生猪排",
        "熟牛肉",
        "生牛肉",
        "熟羊肉",
        "生羊肉",
        "熟鸡肉",
        "烤鸡",
        "鸡肉",
        "熟兔肉",
        "生兔肉",
        "熟鳕鱼",
        "生鳕鱼",
        "熟鲑鱼",
        "生鲑鱼",
        "肉",
        "鸡蛋",
        "羊毛",
        "白色羊毛",
        "浅灰羊毛",
        "灰色羊毛",
        "黑色羊毛",
        "棕色羊毛",
        "粉色羊毛",
        "皮革",
        "羽毛",
        "线",
        "骨头",
        "骨粉",
        "火药",
        "腐肉",
        "蜘蛛眼",
        "食物",
        "肉食",
        "干粮",
        "作物",
        "农作物",
        "物资",
        "基础物资",
        "材料",
    }
)
_ROUTINE_BASIC_GEAR_STATION_TARGETS: frozenset[str] = frozenset(
    {
        "木镐",
        "石镐",
        "铁镐",
        "木剑",
        "石剑",
        "铁剑",
        "木斧",
        "石斧",
        "铁斧",
        "木铲",
        "石铲",
        "铁铲",
        "木锄",
        "石锄",
        "铁锄",
        "剪刀",
        "盾牌",
        "铁桶",
        "水桶",
        "岩浆桶",
        "奶桶",
        "弓",
        "箭",
        "火把",
        "红石火把",
        "箱子",
        "木桶",
        "熔炉",
        "高炉",
        "烟熏炉",
        "工作台",
        "营火",
        "灯笼",
        "梯子",
        "小船",
        "橡木船",
        "白桦木船",
        "云杉木船",
        "橡木门",
        "橡木栅栏",
        "橡木台阶",
        "橡木楼梯",
        "玻璃",
        "小床",
        "床",
        "棕色小床",
        "白色小床",
        "红色小床",
        "蓝色小床",
        "黄色小床",
        "浅灰小床",
        "铁头盔",
        "铁胸甲",
        "铁护腿",
        "铁靴子",
        "皮革帽子",
        "皮革外套",
        "皮革裤子",
        "皮革靴子",
        "钓鱼竿",
        "铁砧",
    }
)
_ROUTINE_COMMON_MOB_TARGETS: frozenset[str] = frozenset(
    {"僵尸", "蜘蛛", "洞穴蜘蛛", "骷髅", "苦力怕", "溺尸", "尸壳", "僵尸村民", "史莱姆", "流浪者"}
)
_ROUTINE_BASIC_ORE_DISCOVERY_TARGETS: frozenset[str] = frozenset(
    {"煤矿", "深层煤矿", "铜矿", "深层铜矿", "铁矿", "深层铁矿", "普通铁矿"}
)

_ROUTINE_VERB_PARTICLE = (
    r"(?:了|到|出)?\s*(?:一些|一批|若干|很多|不少|大量|普通|一[只个块根把组份张条颗]|"
    r"几[只个块根把组份张条颗])?\s*"
)

_ROUTINE_VERB_TARGETS: tuple[tuple[re.Pattern[str], frozenset[str]], ...] = (
    (
        re.compile(rf"^(?:狩猎|捕猎|猎杀|打猎|宰杀){_ROUTINE_VERB_PARTICLE}(.+)$"),
        _ROUTINE_ANIMAL_TARGETS,
    ),
    (
        re.compile(rf"^(?:采集|砍伐|收集|采伐|采摘|获取|拾取|捡取){_ROUTINE_VERB_PARTICLE}(.+)$"),
        _ROUTINE_BASIC_MINE_TARGETS
        | _ROUTINE_WOOD_CROP_FOOD_TARGETS
        | _ROUTINE_BASIC_GEAR_STATION_TARGETS
        | _ROUTINE_ANIMAL_TARGETS,
    ),
    (
        re.compile(rf"^(?:挖矿|挖掘|开采|挖取|挖){_ROUTINE_VERB_PARTICLE}(.+)$"),
        _ROUTINE_BASIC_MINE_TARGETS,
    ),
    (
        re.compile(rf"^(?:熔炼|烧炼|冶炼|烧制|烤制|烤|烹饪){_ROUTINE_VERB_PARTICLE}(.+)$"),
        _ROUTINE_WOOD_CROP_FOOD_TARGETS | _ROUTINE_BASIC_MINE_TARGETS,
    ),
    (
        re.compile(rf"^(?:合成|制作|打造|锻造|做出|做){_ROUTINE_VERB_PARTICLE}(.+)$"),
        _ROUTINE_WOOD_CROP_FOOD_TARGETS
        | _ROUTINE_BASIC_GEAR_STATION_TARGETS
        | _ROUTINE_BASIC_MINE_TARGETS,
    ),
    (
        re.compile(
            rf"^(?:击败|击杀|击退|打倒|消灭|解决|清理|遭遇|遇到|躲避|躲开|避开){_ROUTINE_VERB_PARTICLE}(.+)$"
        ),
        _ROUTINE_COMMON_MOB_TARGETS,
    ),
    (
        re.compile(rf"^发现{_ROUTINE_VERB_PARTICLE}(.+)$"),
        _ROUTINE_BASIC_ORE_DISCOVERY_TARGETS,
    ),
)
_ALL_ROUTINE_BARE_TARGETS: frozenset[str] = (
    _ROUTINE_ANIMAL_TARGETS
    | _ROUTINE_BASIC_MINE_TARGETS
    | _ROUTINE_WOOD_CROP_FOOD_TARGETS
    | _ROUTINE_BASIC_GEAR_STATION_TARGETS
    | _ROUTINE_COMMON_MOB_TARGETS
)
_TARGET_SPLIT_RE = re.compile(r"[/、和与及,，\s]+")

_CAMP_PREP_KEYWORDS: tuple[str, ...] = (
    "耕作农田",
    "种田",
    "农田",
    "牧场",
    "整理营地箱子",
    "营地箱子",
    "合成小床",
    "棕色小床",
    "白色小床",
    "红色小床",
    "小床",
    "钓鱼",
)

AUTONOMOUS_WORLD_EVENT_SOURCES: frozenset[str] = frozenset(
    {"bilibili_surf", "bilibili", "song_studio", "patrol_diary"}
)
_IGNORED_WORLD_EVENT_TYPES: frozenset[str] = frozenset(
    {"heartbeat", "ping", "status", "healthcheck", "error", "debug"}
)


@dataclass(frozen=True, slots=True)
class MCActorSignals:
    """Separated external co-op actors vs Hakimi's own inner monologues."""

    participants: list[str]
    peer_chats: list[str]
    self_monologues: list[str]


@dataclass(slots=True)
class RawMCRecord:
    """Normalized raw MC record from Zone 1 chronicles or Zone 2 semantic_facts."""

    origin_kind: str = "raw"  # "zone1" | "zone2" | "raw"
    origin_scope: str = ""
    origin_id: str = ""
    topic: str = ""
    text: str = ""
    category: str = "experience"
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0
    valid_from: float = 0.0
    valid_until: float | None = None
    heat: int = 1
    source_id: str = ""
    sem_vec: bytes | None = None


@dataclass(slots=True)
class DistilledSelfProposition:
    """Clean, high-signal first-person Self fact + optional curated Zone 0 public summary."""

    canonical_id: str
    dedupe_key: str
    source: str
    category: str
    visibility_tier: str
    domain_scope: str
    topic: str
    text: str
    raw_summary: str
    tags: list[str]
    entities: list[str]
    participants: list[str]
    peer_chats: list[str]
    self_monologues: list[str]
    created_at: float
    updated_at: float
    valid_from: float
    public_summary: str | None
    public_reject_reason: str | None
    public_tags: list[str]
    is_consolidated: bool = False
    raw_records: list[RawMCRecord] = field(default_factory=list)
    zone1_sources: list[dict[str, str]] = field(default_factory=list)
    zone2_fact_ids: list[str] = field(default_factory=list)
    sem_vec: bytes | None = None


def _unescape_html(text: str) -> str:
    return html.unescape(str(text or ""))


def _norm_text(text: str) -> str:
    return _NORM_STRIP_RE.sub("", _unescape_html(text).casefold())


def _extract_iso_dates(text: str) -> frozenset[str]:
    return frozenset(_ISO_DATE_RE.findall(str(text or "")))


def _token_jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return 0.0 if inter == 0 else inter / float(len(a | b))


def _stable_digest(namespace: str, value: str) -> str:
    return hashlib.sha256(f"{namespace}:{value}".encode()).hexdigest()[:24]


def _format_short_cn_date(date_str: str | None, fallback_ts: float = 0.0) -> str:
    if date_str:
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", date_str.strip())
        if m:
            return f"{int(m.group(2))}月{int(m.group(3))}日"
    if fallback_ts > 0:
        dt = _dt.datetime.fromtimestamp(fallback_ts, tz=_dt.UTC)
        return f"{dt.month}月{dt.day}日"
    return ""


def _trim_sentence(text: str, max_chars: int) -> str:
    s = _MULTI_SPACE_RE.sub(" ", str(text or "").strip())
    if len(s) <= max_chars:
        return s
    cut = s[: max_chars - 1].rstrip("，,、；;：: ")
    for sep in ("。", "！", "？", "；", "，"):
        idx = cut.rfind(sep)
        if idx >= int(max_chars * 0.55):
            return cut[: idx + 1]
    return cut + "…"


# ---------------------------------------------------------------------------
# 1. Strict Autonomous MC Plugin Detection
# ---------------------------------------------------------------------------


def is_autonomous_mc_record(
    record: Mapping[str, Any] | None = None,
    *,
    source: str | None = None,
    source_id: str | None = None,
    topic: str | None = None,
    text: str | None = None,
    tags: Sequence[str] | None = None,
    evidence_seqs: Sequence[int] | None = None,
) -> bool:
    """Strictly identify autonomous Minecraft plugin records.

    CRITICAL SAFETY RULE: Human private conversations or voice calls mentioning MC
    (e.g., `约定一起玩MC`, `语音伴随:Minecraft:2026-11-21`, `source="voice"`, or any
    non-plugin chronicle with human chat `evidence_seqs`) MUST return `False` so they
    stay 100% in Zone 2 Owner Private Memory and NEVER leak into `Self` or `Zone 0`.
    """
    if record is not None:
        if source is None:
            source = str(record.get("source") or "")
        if source_id is None:
            source_id = str(record.get("source_id") or "")
        if topic is None:
            topic = str(record.get("topic") or "")
        if text is None:
            text = str(record.get("text") or record.get("summary") or "")
        if tags is None:
            raw_tags = record.get("tags")
            tags = (
                list(raw_tags)
                if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, str)
                else ()
            )
        if evidence_seqs is None:
            raw_ev = record.get("evidence_seqs")
            evidence_seqs = (
                list(raw_ev) if isinstance(raw_ev, Sequence) and not isinstance(raw_ev, str) else ()
            )

    src_low = str(source or "").strip().lower()
    sid_low = str(source_id or "").strip().lower()
    topic_clean = str(topic or "").strip()
    text_clean = str(text or "").strip()
    has_evidence = bool(evidence_seqs)
    _ = tags  # Deliberately NEVER classify on tags alone!

    # Hard safety reject: voice companion calls or voice transcripts NEVER enter Self/Zone 0
    if (
        src_low in _VOICE_SOURCES
        or src_low.startswith("voice:")
        or sid_low in _VOICE_SOURCES
        or sid_low.startswith("voice:")
        or topic_clean.startswith(("语音伴随:", "语音伴随："))
    ):
        return False

    # Explicit MC plugin source / source_id
    is_explicit_plugin = (
        src_low in _MC_PLUGIN_SOURCES
        or any(src_low.startswith(pref) for pref in _MC_SOURCE_PREFIXES)
        or sid_low in _MC_PLUGIN_SOURCES
        or any(sid_low.startswith(pref) for pref in _MC_SOURCE_PREFIXES)
    )
    if is_explicit_plugin:
        return True

    # Non-plugin records linked to human chat turns belong strictly to Zone 2
    if has_evidence:
        return False

    # Legacy autonomous MC chronicle without explicit source_id
    if _MC_TOPIC_PREFIX_RE.match(topic_clean):
        if text_clean.startswith(_MC_TEXT_AUTONOMOUS_PREFIXES):
            return True
        if src_low in {"", "session", "chronicle"}:
            return True
    return False


# ---------------------------------------------------------------------------
# 2. Self-Monologue vs External Player Detection
# ---------------------------------------------------------------------------


def extract_mc_actors_and_monologues(text: str) -> MCActorSignals:
    """Separate external co-op players/chats from Hakimi's own inner monologues."""
    raw = _unescape_html(text)
    participants: list[str] = []
    seen_p: set[str] = set()
    peer_chats: list[str] = []
    seen_peer: set[str] = set()
    self_monologues: list[str] = []
    seen_mono: set[str] = set()

    def _add_participant(name: str) -> None:
        clean = name.strip(" \t\r\n,，、;；:：()（）[]【】")
        cf = clean.casefold()
        if len(clean) < 2 or cf in _IGNORED_PLAYER_TOKENS:
            return
        if cf not in seen_p:
            seen_p.add(cf)
            participants.append(clean)

    for m in _PEER_SEGMENT_RE.finditer(raw):
        for tok in _PLAYER_SPLIT_RE.split(m.group(1)):
            _add_participant(tok)

    for m in _CHAT_HIGHLIGHT_RE.finditer(raw):
        block = m.group(1).strip()
        if not block:
            continue
        chunks = [c.strip() for c in _CHAT_CHUNK_SPLIT_RE.split(block) if c.strip()]
        for chunk in chunks:
            sm = _CHAT_SPEAKER_RE.match(chunk)
            if sm:
                speaker = sm.group(1).strip()
                utterance = sm.group(2).strip(" \t\r\n「」\"'")
                if speaker.casefold() in _SELF_SPEAKERS:
                    if utterance and utterance not in seen_mono:
                        seen_mono.add(utterance)
                        self_monologues.append(utterance)
                    continue
                _add_participant(speaker)
                if chunk not in seen_peer:
                    seen_peer.add(chunk)
                    peer_chats.append(chunk)
            else:
                # Fail-closed: unattributed chat quotes stay in peer_chats so they never leak
                if chunk not in seen_peer:
                    seen_peer.add(chunk)
                    peer_chats.append(chunk)

    return MCActorSignals(
        participants=participants,
        peer_chats=peer_chats,
        self_monologues=self_monologues,
    )


def strip_mc_social_spans(text: str) -> str:
    """Deterministically strip `同服:...` and `聊了「...」` segments."""
    s = _unescape_html(text)
    s = _PEER_SEGMENT_RE.sub("", s)
    s = _CHAT_HIGHLIGHT_RE.sub("", s)
    s = re.sub(r"([（(])\s*[,，]\s*", r"\1", s)
    s = re.sub(r"\s*[,，]\s*([）)])", r"\1", s)
    s = re.sub(r"([:：])\s*[;；]+\s*", r"\1", s)
    s = _MULTI_SPACE_RE.sub(" ", s)
    return s.strip()


# ---------------------------------------------------------------------------
# 3. MC Item / Ore / Mob Localization
# ---------------------------------------------------------------------------


def localize_mc_terms(text: str) -> str:
    """Replace common raw Minecraft English item/ore/mob IDs with natural Chinese."""
    raw = _unescape_html(text)
    if not raw:
        return ""

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1).lower()
        return MC_TERM_ZH.get(key, match.group(0))

    return _MC_TERM_PATTERN.sub(_repl, raw)


# ---------------------------------------------------------------------------
# 4. High-Signal Proposition Distillation (`distill_mc_records`)
# ---------------------------------------------------------------------------


def _coerce_raw_mc_record(rec: RawMCRecord | Mapping[str, Any]) -> RawMCRecord:
    if isinstance(rec, RawMCRecord):
        unesc_topic = _unescape_html(rec.topic).strip()
        unesc_text = _unescape_html(rec.text).strip()
        unesc_tags = [_unescape_html(t).strip() for t in rec.tags if str(t).strip()]
        unesc_ents = [_unescape_html(e).strip() for e in rec.entities if str(e).strip()]
        if (
            unesc_topic == rec.topic
            and unesc_text == rec.text
            and unesc_tags == rec.tags
            and unesc_ents == rec.entities
        ):
            return rec
        return RawMCRecord(
            origin_kind=rec.origin_kind,
            origin_scope=rec.origin_scope,
            origin_id=rec.origin_id,
            topic=unesc_topic,
            text=unesc_text,
            category=rec.category,
            tags=unesc_tags,
            entities=unesc_ents,
            created_at=rec.created_at,
            updated_at=rec.updated_at,
            valid_from=rec.valid_from,
            valid_until=rec.valid_until,
            heat=rec.heat,
            source_id=rec.source_id,
            sem_vec=rec.sem_vec,
        )
    created = float(rec.get("created_at") or rec.get("created") or 0.0)
    updated = float(rec.get("updated_at") or rec.get("updated") or created)
    valid_from = float(rec.get("valid_from") or created)
    v_until = rec.get("valid_until")
    return RawMCRecord(
        origin_kind=str(rec.get("origin_kind") or "raw"),
        origin_scope=str(rec.get("origin_scope") or ""),
        origin_id=str(rec.get("origin_id") or rec.get("id") or ""),
        topic=_unescape_html(str(rec.get("topic") or "")).strip(),
        text=_unescape_html(str(rec.get("text") or rec.get("summary") or "")).strip(),
        category=str(rec.get("category") or "experience").strip() or "experience",
        tags=[_unescape_html(str(t)).strip() for t in (rec.get("tags") or ()) if str(t).strip()],
        entities=[
            _unescape_html(str(e)).strip() for e in (rec.get("entities") or ()) if str(e).strip()
        ],
        created_at=created,
        updated_at=updated,
        valid_from=valid_from,
        valid_until=float(v_until) if v_until is not None else None,
        heat=max(1, int(rec.get("heat") or 1)),
        source_id=str(rec.get("source_id") or rec.get("source") or ""),
        sem_vec=rec.get("sem_vec"),
    )


def _mc_dedupe_key(topic: str) -> str | None:
    t = str(topic or "").strip()
    m_day = _MC_DAILY_TOPIC_RE.match(t)
    if m_day:
        return f"mc-daily:{m_day.group(1)}"
    m_sess = _MC_SESSION_TOPIC_RE.match(t)
    if m_sess:
        return f"mc-session:{m_sess.group(1)}:{_norm_text(m_sess.group(2))[:32]}"
    m_ms = _MC_MILESTONE_TOPIC_RE.match(t)
    if m_ms:
        return f"mc-milestone:{_norm_text(m_ms.group(1))}"
    return None


def _clean_mc_phrase(text: str) -> str:
    """Strip raw equipment lists, redundant MC prefixes, and noisy edge punctuation."""
    s = _unescape_html(text)
    s = _EQUIP_NOISE_RE.sub("", s)
    s = _TRAILING_ISO_DATE_PAREN_RE.sub("", s)
    stripped = _MC_CONTEXT_PREFIX_RE.sub("", s).strip()
    if stripped:
        s = stripped
    s = _EMPTY_PARENS_RE.sub("", s)
    s = _MULTI_SPACE_RE.sub(" ", s)
    return s.strip(" ：:;；。·-!！?？")


def _extract_mc_body_items(text: str) -> tuple[str, list[str]]:
    """Extract stage label and localized 见闻 items from raw MC recap text."""
    stripped = strip_mc_social_spans(text)
    stage = ""
    hm = _HEADER_PREFIX_RE.match(stripped)
    header = hm.group(1) if hm else ""
    body = stripped[hm.end() :] if hm else stripped
    sm = _STAGE_RE.search(header) or _STAGE_RE.search(stripped)
    if sm:
        stage = f"{sm.group(1)}阶段"

    body = _INSIGHT_MARKER_RE.sub("", body).strip(" ：:;；。")
    body = _EQUIP_NOISE_RE.sub("", body)
    body_zh = localize_mc_terms(body)
    if not body_zh:
        return stage, []
    raw_items = re.split(r"[、，,；;\n]+", body_zh)
    items: list[str] = []
    seen: set[str] = set()
    for it in raw_items:
        raw_clean = it.strip(" ：:;；。·-")
        if not raw_clean or _EQUIP_NOISE_ITEM_RE.match(raw_clean):
            continue
        clean = _clean_mc_phrase(raw_clean)
        if not clean:
            continue
        cf = clean.casefold()
        if cf not in seen:
            seen.add(cf)
            items.append(clean)
    return stage, items


def _is_routine_noise_item(item: str) -> bool:
    clean = str(item or "").strip()
    if not clean:
        return True
    if clean == "意外阵亡" or clean.startswith("意外阵亡"):
        return True
    base = _TRAILING_COUNT_RE.sub("", clean).strip()
    for pat in ROUTINE_NOISE_EXACT_OR_PREFIX:
        if base == pat or base.startswith(pat):
            return True
    return False


def _is_staircase_escape_item(item: str) -> bool:
    clean = str(item or "").strip()
    if not clean:
        return False
    if _has_any(clean, _RARE_DISCOVERY_KEYWORDS) or _has_any(clean, _PROMOTION_KEYWORDS):
        return False
    return _has_any(clean, _STAIRCASE_KEYWORDS)


def _is_routine_camp_chore_item(item: str) -> bool:
    clean = str(item or "").strip()
    if not clean:
        return False
    if _has_any(clean, _CAMP_CHORE_HARD_EXCLUDE_KEYWORDS):
        return False
    base = _TRAILING_COUNT_RE.sub("", clean).strip()
    if base in _ALL_ROUTINE_BARE_TARGETS:
        return True
    bare_parts = [p.strip() for p in _TARGET_SPLIT_RE.split(base) if p.strip()]
    if bare_parts and all(p in _ALL_ROUTINE_BARE_TARGETS for p in bare_parts):
        return True
    for pat in _CAMP_CHORE_EXACT_OR_PREFIX:
        if base == pat or base.startswith(pat):
            return True
    for rx, allowed_targets in _ROUTINE_VERB_TARGETS:
        m = rx.match(base)
        if not m:
            continue
        rhs = m.group(1).strip()
        if not rhs:
            continue
        parts = [p.strip() for p in _TARGET_SPLIT_RE.split(rhs) if p.strip()]
        if parts and all(p in allowed_targets for p in parts):
            return True
    return False


def _has_multi_mob_siege_monologue(self_monologues: Sequence[str]) -> bool:
    if not self_monologues:
        return False
    joined = " ".join(self_monologues)
    mob_hits = sum(1 for mob in _HOSTILE_MOB_NAMES if mob in joined)
    if mob_hits >= 2:
        return True
    if mob_hits >= 1 and _has_any(joined, _SIEGE_MONOLOGUE_KEYWORDS):
        return True
    return False


_FEATURED_MONO_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("深层钻石矿", 7),
    ("钻石矿", 6),
    ("钻石", 5),
    ("深层绿宝石矿", 7),
    ("绿宝石矿", 6),
    ("绿宝石", 5),
    ("远古残骸", 7),
    ("深层金矿", 6),
    ("下界金矿", 6),
    ("金矿", 5),
    ("附魔台", 6),
    ("下界合金", 6),
    ("末影龙", 7),
    ("下界要塞", 6),
    ("烈焰人", 6),
    ("末影人", 6),
    ("骷髅箭雨", 6),
    ("箭雨", 5),
    ("小白", 5),
    ("骷髅", 5),
    ("小木屋", 5),
    ("木屋", 4),
    ("瞭望塔", 5),
    ("灯塔", 5),
    ("城堡", 5),
    ("下界", 4),
    ("末地", 4),
    ("铁器阶段", 5),
    ("钻石阶段", 5),
    ("石器阶段", 4),
    ("铁锭", 4),
    ("女巫", 5),
    ("掠夺者", 5),
    ("苦力怕", 4),
    ("僵尸", 4),
    ("蜘蛛", 4),
    ("水下", 4),
    ("海底", 4),
    ("阶梯脱困", 4),
    ("重返地表", 4),
    ("阶梯", 3),
    ("偷袭", 4),
    ("突围", 4),
)

_GENERIC_TOPIC_TOKENS: frozenset[str] = frozenset(
    {
        "探险",
        "冒险",
        "时刻",
        "经历",
        "见闻",
        "日常",
        "世界",
        "方块",
        "野外",
        "矿洞",
        "发现",
        "初遇",
        "夜遇",
        "探索",
        "惊险",
        "随记",
        "阶段",
    }
)


def _select_featured_monologue(
    *,
    topic: str,
    non_routine_items: Sequence[str],
    self_monologues: Sequence[str],
) -> str:
    """Pick the monologue best matching the title / highlight keywords (fallback: first)."""
    if not self_monologues:
        return ""
    if len(self_monologues) == 1:
        return self_monologues[0]

    item_blob = " ".join(non_routine_items)
    topic_tokens = [
        tok
        for tok in tokenize_cjk_terms(topic)
        if len(tok) >= 2 and tok not in _GENERIC_TOPIC_TOKENS
    ]

    best_idx = 0
    best_score = -1
    for idx, mono in enumerate(self_monologues):
        score = 0
        for kw, weight in _FEATURED_MONO_KEYWORDS:
            if kw in mono:
                if kw in topic:
                    score += weight * 2
                elif kw in item_blob:
                    score += weight
        for tok in topic_tokens:
            if tok in mono:
                score += 2
        if score > best_score:
            best_score = score
            best_idx = idx
    return self_monologues[best_idx]


def _has_any(text: str, keywords: Sequence[str]) -> bool:
    return any(kw in text for kw in keywords)


def _stage_bucket(stage: str) -> tuple[str, str]:
    if "钻石" in stage or "下界" in stage or "末地" in stage or "合金" in stage:
        return ("diamond", "钻石与高阶阶段")
    if "铁器" in stage:
        return ("iron", "铁器阶段")
    return ("stone", "石器开荒期")


def _cluster_mc_duplicates(
    raw_records: list[RawMCRecord],
) -> list[tuple[str | None, list[RawMCRecord]]]:
    clusters: list[list[RawMCRecord]] = []
    cluster_keys: list[str | None] = []
    cluster_dates: list[frozenset[str]] = []
    cluster_norms: list[str] = []
    cluster_terms: list[set[str]] = []

    ordered = sorted(
        raw_records,
        key=lambda r: (r.created_at, 0 if r.origin_kind == "zone1" else 1, r.origin_id),
    )
    for rec in ordered:
        ckey = _mc_dedupe_key(rec.topic)
        rdates = _extract_iso_dates(f"{rec.topic} {rec.text}")
        rnorm = _norm_text(rec.text)
        rterms = set(tokenize_cjk_terms(f"{rec.topic} {rec.text}"))

        matched_idx: int | None = None
        for idx, members in enumerate(clusters):
            if rdates and cluster_dates[idx] and rdates != cluster_dates[idx]:
                continue
            cnorm = cluster_norms[idx]
            if ckey is not None and cluster_keys[idx] is not None:
                if cluster_keys[idx] == ckey:
                    matched_idx = idx
                    break
                if rnorm and cnorm and rnorm == cnorm:
                    matched_idx = idx
                    break
                continue
            if rnorm and cnorm:
                if rnorm == cnorm:
                    matched_idx = idx
                    break
                shorter, longer = (rnorm, cnorm) if len(rnorm) <= len(cnorm) else (cnorm, rnorm)
                if shorter in longer and len(shorter) / max(1, len(longer)) >= 0.75:
                    matched_idx = idx
                    break
            if (
                _token_jaccard(rterms, cluster_terms[idx]) >= 0.82
                and abs(rec.created_at - members[0].created_at) <= 7 * 86400.0
            ):
                matched_idx = idx
                break

        if matched_idx is not None:
            clusters[matched_idx].append(rec)
            if cluster_keys[matched_idx] is None and ckey is not None:
                cluster_keys[matched_idx] = ckey
            if rdates and not cluster_dates[matched_idx]:
                cluster_dates[matched_idx] = rdates
            if len(rnorm) > len(cluster_norms[matched_idx]):
                cluster_norms[matched_idx] = rnorm
            cluster_terms[matched_idx].update(rterms)
        else:
            clusters.append([rec])
            cluster_keys.append(ckey)
            cluster_dates.append(rdates)
            cluster_norms.append(rnorm)
            cluster_terms.append(rterms)

    return list(zip(cluster_keys, clusters, strict=True))


def _compose_highlight_topic(
    *,
    raw_topic: str,
    body_zh: str,
    non_routine_items: list[str],
    participants: list[str],
    self_monologues: list[str],
    has_coords: bool,
    is_milestone: bool,
) -> str:
    combined = " ".join([body_zh, *self_monologues])

    if participants:
        peers = "、".join(participants[:2]) + ("等" if len(participants) > 2 else "")
        if _has_any(combined, ("建塔", "瞭望塔", "盖房", "木屋", "修建", "修好", "基地", "城堡")):
            return f"与{peers}的联机建造协作"
        if _has_any(combined, ("钻石", "绿宝石", "矿洞", "下矿", "峡谷", "铁矿", "挖矿")):
            return f"与{peers}的联机探险下矿"
        return f"与{peers}的联机探险"

    if has_coords:
        return "标记秘密据点与探索路线"

    # Rare ore discoveries
    if _has_any(combined, ("深层钻石矿", "钻石矿")):
        if _has_any(combined, ("水下", "海底", "溺尸")) and _has_any(
            combined, ("阶梯脱困", "重返地表")
        ):
            return "水下初遇钻石矿与阶梯脱困"
        if _has_any(combined, ("水下", "海底", "溺尸")):
            return "水下探险初遇钻石矿"
        if _has_any(combined, ("阶梯脱困", "重返地表")):
            return "深洞发现钻石矿与阶梯脱困"
        if "深层钻石矿" in combined:
            return "深层矿洞发现钻石矿脉"
        return "矿洞探险发现钻石矿脉"
    if _has_any(combined, ("深层绿宝石矿", "绿宝石矿")):
        return "矿洞探索发现绿宝石矿脉"
    if "远古残骸" in combined:
        return "下界寻获远古残骸"
    if _has_any(combined, ("深层金矿", "金矿", "下界金矿")):
        return "矿洞探索发现金矿脉"

    # Progression & dimension milestones
    if _has_any(combined, ("下界要塞", "烈焰人")):
        return "初探下界要塞与烈焰人之战"
    if _has_any(combined, ("末影龙", "末地", "晋升末地阶段", "晋升至末地阶段")):
        return "踏入末地迎接终局挑战"
    if _has_any(combined, ("下界", "地狱", "晋升下界阶段", "晋升至下界阶段")):
        return "首次踏入下界开启新冒险"
    if _has_any(combined, ("晋升钻石阶段", "晋升至钻石阶段", "解锁钻石")):
        return "解锁钻石装备晋升钻石阶段"
    if _has_any(combined, ("晋升铁器阶段", "晋升至铁器阶段", "解锁铁器", "初炼铁锭", "首次炼铁")):
        return (
            "初炼铁锭晋升铁器阶段" if _has_any(combined, ("铁锭", "炼铁")) else "顺利晋升铁器阶段"
        )
    if _has_any(combined, ("晋升石器阶段", "晋升至石器阶段", "解锁石器")):
        return "制作石器工具迈入石器阶段"
    ms_match = _MC_MILESTONE_TOPIC_RE.match(raw_topic.strip())
    if is_milestone and ms_match:
        clean_ms = _clean_mc_phrase(localize_mc_terms(ms_match.group(1).strip()))
        return f"方块世界里程碑：{clean_ms}"[:48]

    # Notable mob encounters & adventures (strict keyword guards)
    has_skeleton_siege = ("骷髅" in combined or "小白" in combined) and (
        _has_any(combined, ("箭雨", "小白")) or _has_multi_mob_siege_monologue(self_monologues)
    )
    if "末影人" in combined and has_skeleton_siege:
        return "夜遇末影人与骷髅箭雨突围"
    if has_skeleton_siege:
        return "暗夜遭遇骷髅箭雨惊险突围"
    if "末影人" in combined:
        return "野外夜遇末影人的惊险时刻"
    if _has_any(combined, _BUILDING_TITLE_KEYWORDS) and _has_any(
        combined, ("僵尸", "蜘蛛", "偷袭", "险遭", "险被", "苦力怕")
    ):
        return "盖小木屋时险遭僵尸偷袭" if "僵尸" in combined else "盖小木屋时险遭怪物偷袭"
    if _has_any(combined, _STAIRCASE_KEYWORDS):
        return "地下矿洞挖阶梯脱困重返地表"

    # Preserve non-robotic custom titles if present
    if raw_topic and not _MC_TOPIC_PREFIX_RE.match(raw_topic):
        return _clean_mc_phrase(localize_mc_terms(raw_topic))[:48]

    # Vivid monologue or distinct non-routine item fallback
    if non_routine_items:
        preview = "与".join(non_routine_items[:2])
        return _trim_sentence(preview, 36)
    if self_monologues:
        return f"MC探险随记：{_trim_sentence(self_monologues[0], 22)}"
    return "方块世界探险见闻"


def _compose_highlight_text(
    *,
    topic: str,
    stage: str,
    date_label: str,
    raw_text: str,
    non_routine_items: list[str],
    all_items: list[str],
    participants: list[str],
    peer_chats: list[str],
    self_monologues: list[str],
    has_coords: bool,
    is_milestone: bool = False,
) -> str:
    chosen_items = non_routine_items if non_routine_items else all_items
    detail_preview = "、".join(chosen_items[:5]) if chosen_items else ""

    opener = f"{date_label}在 MC " if date_label else "在 MC "
    if stage and not (is_milestone and stage in detail_preview):
        opener += f"{stage}"
    opener += "探险时"

    parts: list[str] = []
    if participants:
        peers = "、".join(participants[:4])
        parts.append(f"{opener}，和{peers}同服一起游玩")
    else:
        parts.append(f"{opener}")

    # Pick high-signal localized items (excluding pure routine spam when highlights exist)
    if chosen_items:
        detail = detail_preview
        if participants:
            parts[-1] += f"，经历了{detail}。"
        else:
            parts[-1] += f"，{detail}。"
    else:
        raw_clean = localize_mc_terms(strip_mc_social_spans(raw_text))
        raw_clean = _HEADER_PREFIX_RE.sub("", raw_clean).strip(" ：:;；")
        raw_clean = _INSIGHT_MARKER_RE.sub("", raw_clean).strip()
        raw_clean = _clean_mc_phrase(raw_clean)
        if raw_clean:
            parts[-1] += f"，{raw_clean}。"
        else:
            parts[-1] += "，留下了一段难忘的冒险回忆。"

    if self_monologues:
        featured_mono = _select_featured_monologue(
            topic=topic,
            non_routine_items=non_routine_items,
            self_monologues=self_monologues,
        )
        mono = localize_mc_terms(featured_mono)
        parts.append(f"当时还忍不住感叹「{_trim_sentence(mono, 64)}」。")

    if peer_chats:
        chat_snippet = localize_mc_terms(peer_chats[0])
        parts.append(f"同伴互动记录：「{_trim_sentence(chat_snippet, 64)}」。")

    # Preserve coordinate hint inside Self text if it was in original text so SelfStore clamp holds
    result = "".join(parts)
    if has_coords and not contains_coordinate_hint(result):
        coord_m = re.search(
            r"(?i)(?:x\s*[:=：]\s*-?\d+(?:\s*[,，\s]+\s*[yz]\s*[:=：]\s*-?\d+){0,2}|"
            r"(?:坐标|coords?|xyz|pos)\s*[:=：]?\s*-?\d+(?:\s*[,，\s/]+\s*-?\d+){1,2})",
            raw_text,
        )
        if coord_m:
            result = f"{result}（记录位置 {coord_m.group(0)}）"

    return _trim_sentence(result, 240)


def _compose_curated_public_summary(
    *,
    topic: str,
    body_zh: str,
    non_routine_items: list[str],
    self_monologues: list[str],
    participants: list[str],
    peer_chats: list[str],
    has_coords: bool,
    is_milestone: bool,
    secrets: Sequence[str],
) -> tuple[str | None, str | None]:
    """Selectively generate & fail-closed validate a lively Zone 0 public summary."""
    # Strict privacy boundary: NEVER project self_social, co-op, or coordinate memories to Zone 0
    if has_coords:
        return (None, "coordinate_detected")
    if participants or peer_chats:
        return (None, "self_social_private")

    combined = " ".join([topic, body_zh, *non_routine_items, *self_monologues])
    has_rare = _has_any(combined, _RARE_DISCOVERY_KEYWORDS)
    has_promo = is_milestone or _has_any(combined, _PROMOTION_KEYWORDS)
    has_skeleton_siege = ("骷髅" in combined or "小白" in combined) and (
        _has_any(combined, ("箭雨", "小白")) or _has_multi_mob_siege_monologue(self_monologues)
    )
    has_building_ambush = _has_any(combined, _BUILDING_TITLE_KEYWORDS) and _has_any(
        combined, ("僵尸", "蜘蛛", "偷袭", "险遭", "险被", "苦力怕")
    )
    has_vivid_adventure = (
        bool(self_monologues)
        or has_skeleton_siege
        or has_building_ambush
        or _has_any(
            combined,
            (
                "末影人",
                "箭雨",
                "突围",
                "灯塔",
                "城堡",
                "下界要塞",
                "烈焰人",
                "末影龙",
                "僵尸偷袭",
                "险遭僵尸",
            ),
        )
    )

    if not (has_rare or has_promo or has_vivid_adventure):
        return (None, "not_public_highlight")

    # Craft a natural, lively first-person public sentence (NEVER robotic MC游玩小记(...))
    if _has_any(combined, ("深层钻石矿", "钻石矿")) and _has_any(combined, ("水下", "海底")):
        ore_name = "深层钻石矿" if "深层钻石矿" in combined else "钻石矿"
        if _has_any(combined, _STAIRCASE_KEYWORDS):
            cand = f"在 MC 探险时在水下发现了{ore_name}，还顺着地下挖阶梯成功重返地表啦~"
        else:
            cand = f"在 MC 探险时居然在水下发现了{ore_name}，超惊喜的~"
    elif _has_any(combined, ("深层钻石矿", "钻石矿")):
        ore_name = "深层钻石矿" if "深层钻石矿" in combined else "钻石矿"
        if _has_any(combined, _STAIRCASE_KEYWORDS):
            cand = f"在 MC 深洞探险时挖到了{ore_name}，还一路挖阶梯顺利重返地表啦~"
        else:
            cand = f"在 MC 矿洞探险时发现了{ore_name}，运气太好啦~"
    elif _has_any(combined, ("深层绿宝石矿", "绿宝石矿")):
        cand = "在 MC 探险时意外发现了稀有的绿宝石矿脉，好开心~"
    elif "远古残骸" in combined:
        cand = "在 MC 下界探险时寻获了珍贵的远古残骸啦~"
    elif _has_any(combined, ("深层金矿", "金矿", "下界金矿")):
        cand = "在 MC 矿洞探索时挖到了闪闪发光的金矿脉~"
    elif _has_any(combined, ("下界要塞", "烈焰人")):
        cand = "在 MC 生存冒险里首次找到下界要塞还成功击败了烈焰人~"
    elif _has_any(combined, ("末影龙", "末地", "晋升末地阶段", "晋升至末地阶段")):
        cand = "在 MC 冒险里踏入末地迎接终局挑战啦~"
    elif _has_any(
        combined,
        ("晋升下界阶段", "晋升至下界阶段", "解锁下界", "初探下界", "进入下界", "踏入下界"),
    ):
        cand = "在 MC 冒险里首次踏入下界开启新旅程啦~"
    elif _has_any(combined, ("晋升铁器阶段", "晋升至铁器阶段", "解锁铁器", "初炼铁锭", "首次炼铁")):
        if _has_any(combined, ("铁锭", "炼铁")):
            cand = "在 MC 里顺利炼出铁锭晋升铁器阶段啦，挖矿干活顺手多了~"
        else:
            cand = "在 MC 里顺利晋升铁器阶段啦，挖矿干活顺手多了~"
    elif _has_any(combined, ("晋升钻石阶段", "晋升至钻石阶段", "解锁钻石")):
        cand = "在 MC 里终于解锁钻石阶段啦，冒险装备全面升级~"
    elif _has_any(combined, ("晋升石器阶段", "晋升至石器阶段", "解锁石器")):
        cand = "在 MC 里迈入石器阶段啦，开荒效率提升了不少~"
    elif "末影人" in combined and has_skeleton_siege:
        cand = "在 MC 夜里冒险时碰上了末影人和骷髅箭雨，惊险突围成功啦~"
    elif has_skeleton_siege:
        cand = "在 MC 暗夜探险时遭遇骷髅箭雨，惊险突围成功啦~"
    elif has_building_ambush:
        if "僵尸" in combined:
            cand = "在 MC 盖小木屋的时候险些被僵尸偷袭，还好及时反应过来啦~"
        else:
            cand = "在 MC 盖小木屋的时候险些被怪物偷袭，还好及时反应过来啦~"
    elif self_monologues:
        featured_mono = _select_featured_monologue(
            topic=topic,
            non_routine_items=non_routine_items,
            self_monologues=self_monologues,
        )
        mono_short = _trim_sentence(localize_mc_terms(featured_mono), 36)
        if non_routine_items:
            snippet = _clean_mc_phrase("、".join(non_routine_items[:2]))
            if snippet.startswith(("遭遇", "遇到", "发现", "挖到", "找到", "击败", "战胜")):
                cand = f"在 MC 探险时{snippet}，当时还忍不住念叨「{mono_short}」~"
            else:
                cand = f"在 MC 探险时经历了{snippet}，当时还忍不住念叨「{mono_short}」~"
        else:
            cand = f"在 MC 探险时忍不住念叨「{mono_short}」~"
    elif "末影人" in combined:
        cand = "在 MC 野外夜探时撞见了神秘的末影人，心跳都加速啦~"
    elif _has_any(combined, _STAIRCASE_KEYWORDS):
        cand = "在 MC 地下矿洞被困时冷静挖阶梯一步步重返地表啦~"
    else:
        raw_snippet = "、".join(non_routine_items[:3]) if non_routine_items else topic
        snippet = _clean_mc_phrase(localize_mc_terms(raw_snippet)) or _clean_mc_phrase(topic)
        if snippet.startswith(
            ("遭遇", "遇到", "发现", "击败", "战胜", "探索", "修建", "搭建", "盖")
        ):
            cand = f"在 MC 冒险里{snippet}，留下了难忘的回忆~"
        else:
            cand = f"在 MC 冒险里达成了{snippet}的新经历~"

    clean_pub, rej = scrub_public_projection(
        cand,
        forbidden_names=participants,
        tainted_by_owner=False,
        secrets=secrets,
        max_chars=200,
    )
    if clean_pub is None:
        return (None, rej or "scrub_rejected")
    clean_topic, topic_rej = scrub_public_projection(
        topic,
        forbidden_names=participants,
        tainted_by_owner=False,
        secrets=secrets,
        max_chars=120,
    )
    if clean_topic is None:
        return (None, topic_rej or "topic_scrub_rejected")
    return (clean_pub, None)


def _consolidate_routine_buckets(
    routine_clusters: list[dict[str, Any]],
    *,
    mc_domain_scope: str,
) -> list[DistilledSelfProposition]:
    """Consolidate routine-only survival telemetry clusters into 1-3 growth lesson Self facts."""
    if not routine_clusters:
        return []

    buckets: dict[str, list[dict[str, Any]]] = {}
    bucket_labels: dict[str, str] = {}
    for entry in routine_clusters:
        bkey, blabel = _stage_bucket(entry["stage"])
        buckets.setdefault(bkey, []).append(entry)
        bucket_labels[bkey] = blabel

    order_map = {"stone": 0, "iron": 1, "diamond": 2}
    lessons: list[DistilledSelfProposition] = []

    for bkey in sorted(buckets, key=lambda k: order_map.get(k, 99)):
        entries = buckets[bkey]
        blabel = bucket_labels[bkey]
        all_raw: list[RawMCRecord] = []
        z1_sources: list[dict[str, str]] = []
        z2_fids: list[str] = []
        all_items: list[str] = []
        all_tags: list[str] = ["minecraft", "生存心得"]
        seen_tags = {"minecraft", "生存心得"}

        for ent in entries:
            all_raw.extend(ent["raw_records"])
            z1_sources.extend(ent["zone1_sources"])
            z2_fids.extend(ent["zone2_fact_ids"])
            all_items.extend(ent["all_items"])
            for tg in ent["tags"]:
                if tg.casefold() not in seen_tags and len(all_tags) < 12:
                    seen_tags.add(tg.casefold())
                    all_tags.append(tg)

        earliest_created = min(r.created_at for r in all_raw)
        earliest_valid = min(r.valid_from for r in all_raw)
        latest_updated = max(r.updated_at for r in all_raw)
        item_blob = " ".join(all_items)

        has_shelter = _has_any(item_blob, ("掩体", "避险"))
        has_creeper = "苦力怕" in item_blob
        has_food_hp = _has_any(item_blob, ("食物告急", "血量告急", "回血", "补充食物"))
        has_explore = _has_any(item_blob, ("外出探索", "长途赶路"))
        has_death = "意外阵亡" in item_blob

        if bkey == "stone":
            if has_shelter and has_creeper:
                topic = "石器开荒期的夜间掩体与苦力怕避险经验"
            elif has_shelter:
                topic = "石器开荒期的夜间掩体与补给求生经验"
            else:
                topic = "石器开荒期的野外补给与生存磨炼经验"
        elif bkey == "iron":
            if has_explore or has_food_hp:
                topic = "铁器阶段的野外探索与回血求生心得"
            else:
                topic = "铁器阶段的避险撤退与日常生存心得"
        else:
            topic = f"{blabel}的深洞补给与险境撤离经验"

        learned_bits: list[str] = []
        if has_food_hp:
            learned_bits.append("食物告急与残血后撤回血")
        if has_shelter:
            learned_bits.append("天黑前及时搭建避险掩体")
        if has_creeper:
            learned_bits.append("遇到苦力怕预警立刻拉距躲避")
        if has_explore:
            learned_bits.append("外出探索和长途赶路前的物资准备")
        if has_death:
            learned_bits.append("几次意外阵亡后的止损教训")
        if not learned_bits:
            learned_bits.append("日常采备火把石镐与野外避险")

        count_sessions = len(entries)
        text = _trim_sentence(
            f"在 MC {blabel}的 {count_sessions} 次日常探险磨炼中，反复经历了"
            f"{'、'.join(learned_bits[:4])}，慢慢总结出了随身备足干粮和火把、"
            f"状态不佳就果断后撤修整的求生节奏。",
            240,
        )
        raw_summary = _trim_sentence(
            f"合并自 {len(all_raw)} 条{blabel}常规生存记录（{count_sessions} 个片段）",
            400,
        )
        canon_id = _stable_digest(
            "mc-distill:lesson", f"{bkey}:{len(all_raw)}:{int(earliest_created)}"
        )
        lessons.append(
            DistilledSelfProposition(
                canonical_id=canon_id,
                dedupe_key=f"migrate-self-v2:mc:lesson:{bkey}",
                source="minecraft",
                category="skill",
                visibility_tier="self_personal",
                domain_scope=mc_domain_scope,
                topic=topic,
                text=text,
                raw_summary=raw_summary,
                tags=all_tags[:12],
                entities=[blabel],
                participants=[],
                peer_chats=[],
                self_monologues=[],
                created_at=earliest_created,
                updated_at=latest_updated,
                valid_from=earliest_valid,
                public_summary=None,
                public_reject_reason="routine_survival_lesson",
                public_tags=[],
                is_consolidated=True,
                raw_records=all_raw,
                zone1_sources=z1_sources,
                zone2_fact_ids=list(dict.fromkeys(z2_fids)),
                sem_vec=None,
            )
        )
    return lessons


def _consolidate_staircase_bucket(
    staircase_clusters: list[dict[str, Any]],
    *,
    mc_domain_scope: str,
) -> list[DistilledSelfProposition]:
    """Consolidate standalone routine staircase dig-out days into 1 skill proposition."""
    if not staircase_clusters:
        return []

    all_raw: list[RawMCRecord] = []
    z1_sources: list[dict[str, str]] = []
    z2_fids: list[str] = []
    all_tags: list[str] = ["minecraft", "生存心得", "矿洞脱困"]
    seen_tags = {t.casefold() for t in all_tags}

    for ent in staircase_clusters:
        all_raw.extend(ent["raw_records"])
        z1_sources.extend(ent["zone1_sources"])
        z2_fids.extend(ent["zone2_fact_ids"])
        for tg in ent["tags"]:
            if tg.casefold() not in seen_tags and len(all_tags) < 12:
                seen_tags.add(tg.casefold())
                all_tags.append(tg)

    earliest_created = min(r.created_at for r in all_raw)
    earliest_valid = min(r.valid_from for r in all_raw)
    latest_updated = max(r.updated_at for r in all_raw)
    count_sessions = len(staircase_clusters)

    if count_sessions > 1:
        text = _trim_sentence(
            f"在 MC 地下矿洞探险的 {count_sessions} 次深层作业中，反复运用向上掘进阶梯的技巧"
            f"稳步脱困重返地表，养成了随身带足火把与镐子、沿阶梯安全撤离矿洞的习惯。",
            240,
        )
    else:
        text = _trim_sentence(
            "在 MC 地下矿洞探险时，通过向上掘进阶梯顺利脱困重返地表，"
            "积累了随身带足火把与镐子、沿阶梯安全撤离矿洞的经验。",
            240,
        )

    raw_summary = _trim_sentence(
        f"合并自 {len(all_raw)} 条地下矿洞阶梯脱困记录（{count_sessions} 个片段）",
        400,
    )
    canon_id = _stable_digest("mc-distill:staircase", f"{len(all_raw)}:{int(earliest_created)}")
    return [
        DistilledSelfProposition(
            canonical_id=canon_id,
            dedupe_key="migrate-self-v2:mc:skill:staircase",
            source="minecraft",
            category="skill",
            visibility_tier="self_personal",
            domain_scope=mc_domain_scope,
            topic="地下矿洞阶梯掘进与脱困经验",
            text=text,
            raw_summary=raw_summary,
            tags=all_tags[:12],
            entities=["地下矿洞", "阶梯脱困"],
            participants=[],
            peer_chats=[],
            self_monologues=[],
            created_at=earliest_created,
            updated_at=latest_updated,
            valid_from=earliest_valid,
            public_summary=None,
            public_reject_reason="routine_staircase_skill",
            public_tags=[],
            is_consolidated=True,
            raw_records=all_raw,
            zone1_sources=z1_sources,
            zone2_fact_ids=list(dict.fromkeys(z2_fids)),
            sem_vec=None,
        )
    ]


_HOMESTEAD_SIGNAL_KEYWORDS: tuple[str, ...] = (
    "农田",
    "种田",
    "小麦",
    "种子",
    "牧场",
    "狩猎",
    "捕猎",
    "猎杀",
    "猪",
    "牛",
    "羊",
    "鸡",
    "面包",
    "熟猪排",
    "熟牛肉",
    "熟羊肉",
    "熟鸡肉",
    "烤鸡",
    "熟肉",
    "钓鱼",
    "营地",
    "箱子",
    "小床",
    "棕色小床",
    "白色小床",
    "红色小床",
    "蓝色小床",
    "黄色小床",
    "浅灰小床",
    "橡木",
    "白桦",
    "云杉",
    "砍树",
    "伐木",
    "熔炉",
    "工作台",
    "木锄",
    "石锄",
    "铁锄",
)

_BED_NAMES: tuple[str, ...] = (
    "棕色小床",
    "白色小床",
    "红色小床",
    "蓝色小床",
    "黄色小床",
    "浅灰小床",
    "小床",
)


def _consolidate_camp_chore_buckets(
    camp_chore_clusters: list[dict[str, Any]],
    *,
    mc_domain_scope: str,
) -> list[DistilledSelfProposition]:
    """Consolidate routine camp chores & basic mining/mobs into 1-2 lifestyle memories."""
    if not camp_chore_clusters:
        return []

    homestead_entries: list[dict[str, Any]] = []
    mining_patrol_entries: list[dict[str, Any]] = []

    for ent in camp_chore_clusters:
        blob = " ".join(ent["all_items"])
        if _has_any(blob, _HOMESTEAD_SIGNAL_KEYWORDS):
            homestead_entries.append(ent)
        else:
            mining_patrol_entries.append(ent)

    # Keep small mixed pools in a single crisp lifestyle memory
    if homestead_entries and mining_patrol_entries and len(camp_chore_clusters) <= 2:
        homestead_entries.extend(mining_patrol_entries)
        mining_patrol_entries = []

    grouped: list[tuple[str, list[dict[str, Any]]]] = []
    if homestead_entries:
        grouped.append(("homestead", homestead_entries))
    if mining_patrol_entries:
        grouped.append(("mining_patrol", mining_patrol_entries))

    out: list[DistilledSelfProposition] = []
    for gkey, entries in grouped:
        all_raw: list[RawMCRecord] = []
        z1_sources: list[dict[str, str]] = []
        z2_fids: list[str] = []
        all_items: list[str] = []
        all_tags: list[str] = ["minecraft", "营地日常"]
        seen_tags = {t.casefold() for t in all_tags}

        for ent in entries:
            all_raw.extend(ent["raw_records"])
            z1_sources.extend(ent["zone1_sources"])
            z2_fids.extend(ent["zone2_fact_ids"])
            all_items.extend(ent["all_items"])
            for tg in ent["tags"]:
                if tg.casefold() not in seen_tags and len(all_tags) < 12:
                    seen_tags.add(tg.casefold())
                    all_tags.append(tg)

        earliest_created = min(r.created_at for r in all_raw)
        earliest_valid = min(r.valid_from for r in all_raw)
        latest_updated = max(r.updated_at for r in all_raw)
        item_blob = " ".join(all_items)
        count_sessions = len(entries)

        if gkey == "homestead":
            topic = "营地农耕牧场与日常物资筹备"
            bits: list[str] = []
            if _has_any(item_blob, ("农田", "种田", "小麦", "种子")):
                bits.append("耕作农田与播种收割")
            if _has_any(item_blob, ("狩猎", "捕猎", "猪", "牛", "羊", "鸡")):
                bits.append("狩猎猪牛羊鸡储备肉食")
            if _has_any(item_blob, ("橡木", "白桦", "云杉", "砍树", "伐木")):
                bits.append("采伐橡木白桦筹备木材")
            if _has_any(
                item_blob, ("熟肉", "熟猪排", "熟牛肉", "熟羊肉", "熟鸡肉", "烤鸡", "面包", "烤肉")
            ):
                bits.append("熔炼熟肉与筹备面包干粮")
            if _has_any(item_blob, ("箱子", "熔炉", "工作台", "石锄", "木锄", "营地")):
                bits.append("整理营地箱子与合成常用器物")
            bed_found = next((b for b in _BED_NAMES if b in item_blob), "")
            if bed_found:
                bits.append(f"合成{bed_found}安顿营地")
            if _has_any(item_blob, ("挖矿", "铁矿", "煤矿", "石头", "方块", "铁锭")):
                bits.append("基础采矿与熔炼铁锭")
            if _has_any(item_blob, ("僵尸", "蜘蛛", "骷髅")):
                bits.append("日常清理周边僵尸蜘蛛与骷髅")
            if not bits:
                bits.append("营地物资整理与日常补给")

            if count_sessions > 1:
                text = _trim_sentence(
                    f"在 MC 日常生存的 {count_sessions} 次营地整备中，陆续进行了"
                    f"{'、'.join(bits[:5])}，把农耕牧场与基础物资打理得井井有条。",
                    240,
                )
            else:
                text = _trim_sentence(
                    f"在 MC 营地日常中，进行了{'、'.join(bits[:5])}，"
                    f"把营地起居与基础物资打理得井井有条。",
                    240,
                )
            entities = ["营地", "农耕牧场"]
        else:
            topic = "常规采矿冶炼与夜间清怪日常"
            bits = []
            if _has_any(
                item_blob,
                ("挖矿", "石头", "方块", "圆石", "深板岩", "花岗岩", "煤矿", "铁矿", "铜矿"),
            ):
                bits.append("基础采掘石头煤矿与普通铁矿")
            if _has_any(item_blob, ("熔炼", "铁锭", "粗铁", "铜锭")):
                bits.append("熔炼铁锭补充常规装备")
            if _has_any(item_blob, ("僵尸", "蜘蛛", "骷髅", "苦力怕", "溺尸")):
                bits.append("日常应对夜间出没的僵尸蜘蛛与骷髅")
            if not bits:
                bits.append("常规下矿采备与野外清怪")

            if count_sessions > 1:
                text = _trim_sentence(
                    f"在 MC 的 {count_sessions} 次常规下矿与野外巡护中，陆续完成了"
                    f"{'、'.join(bits[:4])}，稳步积攒了基础矿石与实战手感。",
                    240,
                )
            else:
                text = _trim_sentence(
                    f"在 MC 常规下矿与野外巡护中，完成了{'、'.join(bits[:4])}，"
                    f"稳步积攒了基础矿石与实战手感。",
                    240,
                )
            entities = ["基础采矿", "常规清怪"]

        raw_summary = _trim_sentence(
            f"合并自 {len(all_raw)} 条 MC 日常营地与物资记录（{count_sessions} 个片段）",
            400,
        )
        canon_id = _stable_digest(
            "mc-distill:camp", f"{gkey}:{len(all_raw)}:{int(earliest_created)}"
        )
        out.append(
            DistilledSelfProposition(
                canonical_id=canon_id,
                dedupe_key=f"migrate-self-v2:mc:camp:{gkey}",
                source="minecraft",
                category="experience",
                visibility_tier="self_personal",
                domain_scope=mc_domain_scope,
                topic=topic,
                text=text,
                raw_summary=raw_summary,
                tags=all_tags[:12],
                entities=entities,
                participants=[],
                peer_chats=[],
                self_monologues=[],
                created_at=earliest_created,
                updated_at=latest_updated,
                valid_from=earliest_valid,
                public_summary=None,
                public_reject_reason="routine_camp_lifestyle",
                public_tags=[],
                is_consolidated=True,
                raw_records=all_raw,
                zone1_sources=z1_sources,
                zone2_fact_ids=list(dict.fromkeys(z2_fids)),
                sem_vec=None,
            )
        )
    return out


def _stage_rank(stage: str) -> int:
    if "合金" in stage or "末地" in stage:
        return 5
    if "下界" in stage:
        return 4
    if "钻石" in stage:
        return 3
    if "铁器" in stage:
        return 2
    if "石器" in stage:
        return 1
    if "木器" in stage:
        return 0
    return -1


def _aggregate_same_day_solo_monologues(
    highlights_meta: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge multiple same-day solo survival monologue fragments into 1 daily entry."""
    day_groups: dict[str, list[int]] = {}
    for idx, hm in enumerate(highlights_meta):
        if hm["has_social"] or hm["is_milestone"] or not hm["self_monologues"]:
            continue
        day_key = hm["date_str"]
        if not day_key and hm["earliest_created"] > 0:
            day_key = _dt.datetime.fromtimestamp(hm["earliest_created"], tz=_dt.UTC).strftime(
                "%Y-%m-%d"
            )
        if day_key:
            day_groups.setdefault(day_key, []).append(idx)

    merged_indices: set[int] = set()
    first_to_merged: dict[int, dict[str, Any]] = {}

    for day_key, idxs in day_groups.items():
        if len(idxs) < 2:
            continue
        group = sorted(
            (highlights_meta[i] for i in idxs),
            key=lambda h: (h["earliest_created"], h["richest"].origin_id),
        )
        all_cluster: list[RawMCRecord] = []
        all_items: list[str] = []
        seen_items: set[str] = set()
        non_routine_items: list[str] = []
        seen_non_routine: set[str] = set()
        all_tags: list[str] = []
        seen_tags: set[str] = set()
        all_entities: list[str] = []
        seen_ents: set[str] = set()
        all_monologues: list[str] = []
        seen_monos: set[str] = set()
        z1_sources: list[dict[str, str]] = []
        z2_fact_ids: list[str] = []
        best_stage = ""

        for ent in group:
            all_cluster.extend(ent["cluster"])
            if _stage_rank(ent["stage"]) > _stage_rank(best_stage):
                best_stage = ent["stage"]
            for it in ent["all_items"]:
                if it.casefold() not in seen_items:
                    seen_items.add(it.casefold())
                    all_items.append(it)
            for it in ent["non_routine_items"]:
                if it.casefold() not in seen_non_routine:
                    seen_non_routine.add(it.casefold())
                    non_routine_items.append(it)
            for tg in ent["all_tags"]:
                if tg.casefold() not in seen_tags:
                    seen_tags.add(tg.casefold())
                    all_tags.append(tg)
            for e in ent["all_entities"]:
                if e.casefold() not in seen_ents:
                    seen_ents.add(e.casefold())
                    all_entities.append(e)
            for m in ent["self_monologues"]:
                if m not in seen_monos:
                    seen_monos.add(m)
                    all_monologues.append(m)
            z1_sources.extend(ent["z1_sources"])
            z2_fact_ids.extend(ent["z2_fact_ids"])

        richest = max(
            all_cluster,
            key=lambda r: (
                len(r.text),
                r.updated_at,
                1 if r.origin_kind == "zone2" else 0,
            ),
        )
        earliest_created = min(ent["earliest_created"] for ent in group)
        earliest_valid = min(ent["earliest_valid"] for ent in group)
        latest_updated = max(ent["latest_updated"] for ent in group)
        date_label = _format_short_cn_date(day_key, earliest_created)
        body_zh = "、".join(all_items)
        base_topic = _compose_highlight_topic(
            raw_topic=richest.topic,
            body_zh=body_zh,
            non_routine_items=non_routine_items,
            participants=[],
            self_monologues=all_monologues,
            has_coords=False,
            is_milestone=False,
        )

        merged_indices.update(idxs)
        first_to_merged[idxs[0]] = {
            "ckey": f"mc-solo-day:{day_key}",
            "cluster": all_cluster,
            "richest": richest,
            "earliest_created": earliest_created,
            "earliest_valid": earliest_valid,
            "latest_updated": latest_updated,
            "stage": best_stage,
            "date_str": day_key,
            "date_label": date_label,
            "all_items": all_items,
            "non_routine_items": non_routine_items,
            "body_zh": body_zh,
            "base_topic": base_topic,
            "all_tags": all_tags,
            "all_entities": all_entities,
            "participants": [],
            "peer_chats": [],
            "self_monologues": all_monologues,
            "has_coords": False,
            "has_social": False,
            "is_milestone": False,
            "z1_sources": z1_sources,
            "z2_fact_ids": list(dict.fromkeys(z2_fact_ids)),
        }

    if not merged_indices:
        return highlights_meta

    result: list[dict[str, Any]] = []
    for idx, hm in enumerate(highlights_meta):
        if idx in first_to_merged:
            result.append(first_to_merged[idx])
        elif idx not in merged_indices:
            result.append(hm)
    return result


def _proposition_salience_score(prop: DistilledSelfProposition) -> int:
    score = 0
    if prop.category == "milestone":
        score += 10
    if not prop.is_consolidated:
        score += 5
    blob = f"{prop.topic} {prop.text}"
    if _has_any(blob, _RARE_DISCOVERY_KEYWORDS):
        score += 4
    if _has_any(blob, _PROMOTION_KEYWORDS):
        score += 4
    if prop.self_monologues:
        score += 3
    if len(prop.raw_records) > 1:
        score += min(3, len(prop.raw_records) - 1)
    max_heat = max((r.heat for r in prop.raw_records), default=1)
    if max_heat > 1:
        score += min(3, max_heat - 1)
    return score


def _dedupe_public_summaries(propositions: list[DistilledSelfProposition]) -> None:
    """Keep each normalized `public_summary` only on the highest-salience (tie: latest) item."""
    groups: dict[str, list[int]] = {}
    for idx, prop in enumerate(propositions):
        if not prop.public_summary:
            continue
        key = _norm_text(prop.public_summary)
        if not key:
            prop.public_summary = None
            prop.public_reject_reason = "empty_public_summary"
            continue
        groups.setdefault(key, []).append(idx)

    for idxs in groups.values():
        if len(idxs) <= 1:
            continue
        winner_idx = max(
            idxs,
            key=lambda i: (
                _proposition_salience_score(propositions[i]),
                max(propositions[i].updated_at, propositions[i].created_at),
                propositions[i].created_at,
                propositions[i].canonical_id,
            ),
        )
        for i in idxs:
            if i != winner_idx:
                propositions[i].public_summary = None
                propositions[i].public_reject_reason = "duplicate_public_summary"


def distill_mc_records(
    records: Sequence[RawMCRecord | Mapping[str, Any]],
    *,
    mc_domain_scope: str = DEFAULT_MC_DOMAIN_SCOPE,
    secrets: Sequence[str] = (),
) -> list[DistilledSelfProposition]:
    """Deduplicate and distill raw MC records into high-signal personal propositions.

    - Deduplicates overlapping Zone 1 / Zone 2 copies while preserving earliest `created_at`
      and ALL raw source provenance records.
    - Separates Hakimi's inner monologues (`我:` / `哈基米:` / `吉米奈:`) from external players.
    - Localizes raw English Minecraft item/ore/mob IDs into natural Chinese and unescapes HTML.
    - Aggregates same-day solo survival monologue fragments into 1 coherent daily entry.
    - Consolidates routine survival telemetry, routine camp chores, and standalone staircase
      escapes into crisp skill/experience memories (`public_summary=None`).
    - Selectively generates lively, fail-closed scrubbed, globally deduplicated `public_summary`
      ONLY for curated, share-worthy solo highlights (`participants == []`).
    """
    coerced = [_coerce_raw_mc_record(r) for r in records]
    if not coerced:
        return []

    clustered = _cluster_mc_duplicates(coerced)
    highlights_meta: list[dict[str, Any]] = []
    routine_clusters: list[dict[str, Any]] = []
    staircase_clusters: list[dict[str, Any]] = []
    camp_chore_clusters: list[dict[str, Any]] = []

    for ckey, cluster in clustered:
        richest = max(
            cluster,
            key=lambda r: (
                len(r.text),
                r.updated_at,
                1 if r.origin_kind == "zone2" else 0,
            ),
        )
        earliest_created = min(r.created_at for r in cluster)
        earliest_valid = min(r.valid_from for r in cluster)
        latest_updated = max(r.updated_at for r in cluster)

        all_tags: list[str] = []
        seen_tags: set[str] = set()
        all_entities: list[str] = []
        seen_ents: set[str] = set()
        all_participants: list[str] = []
        seen_parts: set[str] = set()
        all_peer_chats: list[str] = []
        seen_peers: set[str] = set()
        all_monologues: list[str] = []
        seen_monos: set[str] = set()
        z1_sources: list[dict[str, str]] = []
        z2_fact_ids: list[str] = []
        is_milestone = False

        for item in cluster:
            if (
                item.category == "milestone"
                or _MC_MILESTONE_TOPIC_RE.match(item.topic) is not None
                or _STAGE_PROMOTION_RE.search(item.text) is not None
                or any("里程碑" in t for t in item.tags)
            ):
                is_milestone = True
            for t in item.tags:
                if t.casefold() not in seen_tags:
                    seen_tags.add(t.casefold())
                    all_tags.append(t)
            for e in item.entities:
                e_zh = localize_mc_terms(e)
                if e_zh.casefold() not in seen_ents:
                    seen_ents.add(e_zh.casefold())
                    all_entities.append(e_zh)
            sig = extract_mc_actors_and_monologues(item.text)
            for p in sig.participants:
                if p.casefold() not in seen_parts:
                    seen_parts.add(p.casefold())
                    all_participants.append(p)
            for c in sig.peer_chats:
                c_clean = _unescape_html(c)
                if c_clean not in seen_peers:
                    seen_peers.add(c_clean)
                    all_peer_chats.append(c_clean)
            for m in sig.self_monologues:
                m_zh = localize_mc_terms(_unescape_html(m))
                if m_zh and m_zh not in seen_monos:
                    seen_monos.add(m_zh)
                    all_monologues.append(m_zh)
            if item.origin_kind == "zone1":
                z1_sources.append({"scope": item.origin_scope, "chronicle_id": item.origin_id})
            elif item.origin_kind == "zone2":
                z2_fact_ids.append(item.origin_id)

        stage, all_items = _extract_mc_body_items(richest.text)
        pure_highlight_items: list[str] = []
        display_items: list[str] = []
        has_staircase_item = False
        has_camp_chore_item = False

        for it in all_items:
            if _is_routine_noise_item(it):
                continue
            if _is_staircase_escape_item(it):
                has_staircase_item = True
                display_items.append(it)
                continue
            if _is_routine_camp_chore_item(it):
                has_camp_chore_item = True
                continue
            pure_highlight_items.append(it)
            display_items.append(it)

        body_zh = "、".join(all_items)
        has_coords = contains_coordinate_hint(f"{richest.topic} {richest.text}")
        dates = sorted(_extract_iso_dates(f"{richest.topic} {richest.text}"))
        date_str = dates[0] if dates else None
        date_label = _format_short_cn_date(date_str, earliest_created)

        combined_signal = " ".join([body_zh, *all_monologues])
        has_rare = _has_any(combined_signal, _RARE_DISCOVERY_KEYWORDS)
        has_promo = is_milestone or _has_any(combined_signal, _PROMOTION_KEYWORDS)
        has_social = bool(all_participants) or bool(all_peer_chats) or has_coords
        has_vivid_mono = any(len(m.strip()) >= 3 for m in all_monologues)
        has_notable_adventure = _has_any(combined_signal, _ADVENTURE_HIGHLIGHT_KEYWORDS)
        has_other_non_routine = bool(pure_highlight_items)

        is_high_signal = (
            has_rare
            or has_promo
            or has_social
            or has_vivid_mono
            or has_notable_adventure
            or has_other_non_routine
        )

        if not is_high_signal:
            bucket_payload = {
                "stage": stage,
                "all_items": all_items,
                "tags": all_tags,
                "raw_records": cluster,
                "zone1_sources": z1_sources,
                "zone2_fact_ids": z2_fact_ids,
            }
            if has_staircase_item:
                staircase_clusters.append(bucket_payload)
            elif has_camp_chore_item:
                camp_chore_clusters.append(bucket_payload)
            else:
                routine_clusters.append(bucket_payload)
            continue

        base_topic = _compose_highlight_topic(
            raw_topic=richest.topic,
            body_zh=body_zh,
            non_routine_items=display_items,
            participants=all_participants,
            self_monologues=all_monologues,
            has_coords=has_coords,
            is_milestone=is_milestone,
        )
        highlights_meta.append(
            {
                "ckey": ckey,
                "cluster": cluster,
                "richest": richest,
                "earliest_created": earliest_created,
                "earliest_valid": earliest_valid,
                "latest_updated": latest_updated,
                "stage": stage,
                "date_str": date_str,
                "date_label": date_label,
                "all_items": all_items,
                "non_routine_items": display_items,
                "body_zh": body_zh,
                "base_topic": base_topic,
                "all_tags": all_tags,
                "all_entities": all_entities,
                "participants": all_participants,
                "peer_chats": all_peer_chats,
                "self_monologues": all_monologues,
                "has_coords": has_coords,
                "has_social": has_social,
                "is_milestone": is_milestone,
                "z1_sources": z1_sources,
                "z2_fact_ids": list(dict.fromkeys(z2_fact_ids)),
            }
        )

    highlights_meta = _aggregate_same_day_solo_monologues(highlights_meta)

    # Disambiguate identical highlight titles across distinct dates/sessions
    topic_counts: dict[str, int] = {}
    for hm in highlights_meta:
        topic_counts[hm["base_topic"]] = topic_counts.get(hm["base_topic"], 0) + 1

    seen_final_topics: dict[str, int] = {}
    propositions: list[DistilledSelfProposition] = []

    for hm in highlights_meta:
        topic = hm["base_topic"]
        if topic_counts[topic] > 1:
            d_label = hm["date_label"]
            cand_topic = f"{topic}（{d_label}）" if d_label else topic
            seq_idx = seen_final_topics.get(cand_topic, 0) + 1
            seen_final_topics[cand_topic] = seq_idx
            topic = (
                cand_topic
                if seq_idx == 1
                else f"{cand_topic[:-1]}·{seq_idx}）"
                if cand_topic.endswith("）")
                else f"{cand_topic}（{seq_idx}）"
            )

        text = _compose_highlight_text(
            topic=topic,
            stage=hm["stage"],
            date_label=hm["date_label"],
            raw_text=hm["richest"].text,
            non_routine_items=hm["non_routine_items"],
            all_items=hm["all_items"],
            participants=hm["participants"],
            peer_chats=hm["peer_chats"],
            self_monologues=hm["self_monologues"],
            has_coords=hm["has_coords"],
            is_milestone=hm["is_milestone"],
        )
        eff_tier = "self_social" if hm["has_social"] else "self_personal"
        eff_cat = "milestone" if hm["is_milestone"] else "experience"

        pub_summary, pub_rej = _compose_curated_public_summary(
            topic=topic,
            body_zh=hm["body_zh"],
            non_routine_items=hm["non_routine_items"],
            self_monologues=hm["self_monologues"],
            participants=hm["participants"],
            peer_chats=hm["peer_chats"],
            has_coords=hm["has_coords"],
            is_milestone=hm["is_milestone"],
            secrets=secrets,
        )

        part_cf = {p.casefold() for p in hm["participants"]}
        pub_tags = [t for t in hm["all_tags"] if t.casefold() not in part_cf][:12]
        t_norm = _norm_text(hm["richest"].topic)[:40]
        b_norm = _norm_text(hm["richest"].text)[:64]
        ckey = hm["ckey"] or f"mc-text:{t_norm}:{b_norm}"
        canon_digest = _stable_digest("migrate-self-v2:mc", ckey)
        propositions.append(
            DistilledSelfProposition(
                canonical_id=canon_digest,
                dedupe_key=f"migrate-self-v2:mc:{canon_digest}",
                source="minecraft",
                category=eff_cat,
                visibility_tier=eff_tier,
                domain_scope=mc_domain_scope,
                topic=topic[:120],
                text=text,
                raw_summary=hm["richest"].text[:1000],
                tags=hm["all_tags"][:16],
                entities=hm["all_entities"][:24],
                participants=hm["participants"][:32],
                peer_chats=hm["peer_chats"][:32],
                self_monologues=hm["self_monologues"][:16],
                created_at=hm["earliest_created"],
                updated_at=hm["latest_updated"],
                valid_from=hm["earliest_valid"],
                public_summary=pub_summary,
                public_reject_reason=pub_rej,
                public_tags=pub_tags,
                is_consolidated=False,
                raw_records=hm["cluster"],
                zone1_sources=hm["z1_sources"],
                zone2_fact_ids=hm["z2_fact_ids"],
                sem_vec=None,
            )
        )

    propositions.extend(
        _consolidate_staircase_bucket(staircase_clusters, mc_domain_scope=mc_domain_scope)
    )
    propositions.extend(
        _consolidate_camp_chore_buckets(camp_chore_clusters, mc_domain_scope=mc_domain_scope)
    )
    propositions.extend(
        _consolidate_routine_buckets(routine_clusters, mc_domain_scope=mc_domain_scope)
    )
    _dedupe_public_summaries(propositions)
    propositions.sort(key=lambda p: (p.created_at, p.canonical_id))
    return propositions


# ---------------------------------------------------------------------------
# 5. Autonomous `world_events` -> Self Distiller (Bilibili / Song Studio / Diary)
# ---------------------------------------------------------------------------


def _clean_world_text(text: str) -> str:
    s = _URL_RE.sub("", _unescape_html(text))
    s = _EMPTY_PARENS_RE.sub("", s)
    s = re.sub(r"\s+([，。！？；：、])", r"\1", s)
    s = _MULTI_SPACE_RE.sub(" ", s)
    return s.strip(" \t\r\n·-—:：;；")


def distill_world_event_to_self(
    event: Mapping[str, Any],
    *,
    secrets: Sequence[str] = (),
) -> DistilledSelfProposition | None:
    """Promote an autonomous `world_events` item (Bilibili/song_studio/patrol_diary) into Self."""
    raw_source = str(event.get("source") or "").strip()
    source_low = raw_source.lower()
    if source_low not in AUTONOMOUS_WORLD_EVENT_SOURCES:
        return None

    ev_type = str(event.get("event_type") or "").strip().lower()
    if ev_type in _IGNORED_WORLD_EVENT_TYPES:
        return None

    raw_topic = str(event.get("topic") or "").strip()
    raw_summary = str(event.get("summary") or event.get("text") or "").strip()
    if not raw_summary and not raw_topic:
        return None

    clean_topic_body = _clean_world_text(raw_topic)
    clean_topic_body = re.sub(
        r"^(?:\[?B站(?:冲浪|看片|视频)\]?|bilibili_surf|bilibili|song_studio|patrol_diary)\s*[:：\-]?\s*",
        "",
        clean_topic_body,
        flags=re.IGNORECASE,
    ).strip()
    clean_summary_body = _clean_world_text(raw_summary)
    if not clean_summary_body:
        clean_summary_body = clean_topic_body
    if not clean_summary_body:
        return None

    if source_low == "song_studio":
        category = "creative"
        if clean_topic_body:
            if any(kw in clean_topic_body for kw in ("翻唱", "学歌", "唱")):
                topic = _trim_sentence(clean_topic_body, 80)
            else:
                topic = f"学会翻唱《{_trim_sentence(clean_topic_body, 60)}》"
        else:
            topic = f"唱见工坊创作：{_trim_sentence(clean_summary_body, 32)}"
        text = _trim_sentence(clean_summary_body, 320)
        pub_cand = _trim_sentence(
            clean_summary_body
            if len(clean_summary_body) <= 120
            else f"刚在唱见工坊完成了《{clean_topic_body or '新歌'}》的翻唱尝试，很开心~",
            160,
        )
        default_tag = "唱见工坊"
    elif source_low == "patrol_diary":
        category = "experience"
        topic = (
            _trim_sentence(clean_topic_body, 80)
            if clean_topic_body
            else f"漫游日记：{_trim_sentence(clean_summary_body, 32)}"
        )
        text = _trim_sentence(clean_summary_body, 320)
        pub_cand = _trim_sentence(clean_summary_body, 160)
        default_tag = "漫游日记"
    else:
        # bilibili_surf / bilibili
        category = "experience"
        if clean_topic_body:
            topic = (
                _trim_sentence(clean_topic_body, 80)
                if clean_topic_body.startswith(("B站", "在B站", "刷到"))
                else _trim_sentence(f"B站看片：{clean_topic_body}", 80)
            )
        else:
            topic = _trim_sentence(f"B站冲浪见闻：{_trim_sentence(clean_summary_body, 28)}", 80)
        text = _trim_sentence(
            clean_summary_body
            if clean_summary_body.startswith(("在B站", "在 B站", "今天在B站", "刷到", "看了"))
            else f"在B站冲浪时看了「{clean_topic_body}」：{clean_summary_body}"
            if clean_topic_body and clean_topic_body not in clean_summary_body
            else clean_summary_body,
            320,
        )
        pub_cand = _trim_sentence(
            f"在B站刷到「{clean_topic_body}」，{clean_summary_body}"
            if clean_topic_body and clean_topic_body not in clean_summary_body
            else clean_summary_body,
            160,
        )
        default_tag = "B站冲浪"

    created_at = float(event.get("created_at") or 0.0)
    raw_tags = [str(t).strip() for t in (event.get("tags") or ()) if str(t).strip()]
    tags = list(dict.fromkeys([default_tag, source_low, *raw_tags]))[:12]
    entities = [str(e).strip() for e in (event.get("entities") or ()) if str(e).strip()][:16]

    has_coords = contains_coordinate_hint(f"{topic} {text}")
    vis_tier = "self_social" if has_coords else "self_personal"

    if has_coords:
        pub_clean, pub_rej = (None, "coordinate_detected")
    else:
        pub_clean, pub_rej = scrub_public_projection(
            pub_cand,
            tainted_by_owner=False,
            secrets=secrets,
            max_chars=200,
        )
        if pub_clean is not None:
            t_clean, t_rej = scrub_public_projection(
                topic,
                tainted_by_owner=False,
                secrets=secrets,
                max_chars=120,
            )
            if t_clean is None:
                pub_clean, pub_rej = (None, t_rej or "topic_scrub_rejected")

    ev_id = str(event.get("id") or "").strip()
    dk_seed = (
        str(event.get("dedupe_key") or "").strip() or ev_id or f"{topic}:{_norm_text(text)[:64]}"
    )
    canon_id = _stable_digest(f"migrate-self-v2:we:{source_low}", dk_seed)

    raw_rec = RawMCRecord(
        origin_kind="world_event",
        origin_scope="world",
        origin_id=ev_id,
        topic=raw_topic,
        text=raw_summary,
        category=category,
        tags=raw_tags,
        entities=entities,
        created_at=created_at,
        updated_at=created_at,
        valid_from=created_at,
        source_id=raw_source,
    )

    return DistilledSelfProposition(
        canonical_id=canon_id,
        dedupe_key=f"migrate-self-v2:we:{source_low}:{canon_id}",
        source=raw_source,
        category=category,
        visibility_tier=vis_tier,
        domain_scope=source_low,
        topic=topic,
        text=text,
        raw_summary=raw_summary[:1000],
        tags=tags,
        entities=entities,
        participants=[],
        peer_chats=[],
        self_monologues=[],
        created_at=created_at,
        updated_at=created_at,
        valid_from=created_at,
        public_summary=pub_clean,
        public_reject_reason=pub_rej,
        public_tags=tags[:8],
        is_consolidated=False,
        raw_records=[raw_rec],
        zone1_sources=[],
        zone2_fact_ids=[],
        sem_vec=None,
    )
