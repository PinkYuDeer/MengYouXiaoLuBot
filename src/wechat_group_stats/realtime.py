"""Durable near-real-time publishing for the official points workbooks."""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import signal
import sqlite3
import sys
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from openpyxl import load_workbook

from . import captain_points, doubles_points, online_points
from .linux_config import (
    DEFAULT_CONFIG,
    ROOT,
    load_runtime_environment,
    load_settings,
    notification_target,
    write_json,
)
from .linux_bot import (
    NATIVE_RELAY_LOCAL_TYPE,
    native_session_search_target,
    native_session_uses_ui_remark,
    parse_native_relay_template,
)
from .linux_pipeline import publishing_lock, require_live_collector
from .notifications import (
    mcp_call,
    notify_anomalies,
)
from .online_config import load_scheduled_extra_rooms
from .points import (
    ANALYSIS_SCHEMA_VERSION,
    CAPTAIN_CONFIRMATIONS,
    MENTION_RE,
    SCORE_CONFIRMATIONS,
    SCORE_INVALIDATIONS,
    SCORE_MENTION_PROMPT,
    WEEKEND_RANK_INSTRUCTION,
    AliasRow,
    AliasTable,
    MemberIndex,
    _identity_lookup_key,
    _source_text,
    extract_battle_id,
    is_scoring_candidate_text,
    load_aliases,
    normalize_identifier,
    parse_rules_update,
    read_csv_text,
    room_id,
    write_aliases,
)
from .rooms import RoomRow, load_room_table
from .workbook_cli import assert_analysis_contract
from .wal_wakeup import InotifyDirectoryWakeup, sqlite_database_wal_event

DEFAULT_ONLINE_CONFIG = ROOT / "config/在线积分表.json"
DEFAULT_DATABASE = ROOT / "data/wechat-ai/group_stats/group_stats.db"
DEFAULT_STATE = ROOT / "data/linux/realtime-state.json"
DEFAULT_PINNED_OVERRIDE = ROOT / "data/linux/realtime-pinned-content.json"
DEFAULT_RULES_PATH = ROOT / "data/linux/realtime-room-rules.json"
DEFAULT_RANDOM_POOL_OVERRIDES = ROOT / "data/linux/realtime-random-pools.json"
NOTICE_STATE = ROOT / "data/linux/realtime-notification-attempts.json"
SNAPSHOT_DIRECTORY = ROOT / "data/linux/realtime-snapshots"
RPA_RECOVERY_REQUEST = Path(
    os.environ.get(
        "WECHAT_RPA_RECOVERY_REQUEST",
        str(ROOT / "data/linux/rpa-recovery-requested"),
    )
)
STATE_SCHEMA_VERSION = 2
SNAPSHOT_SCHEMA_VERSION = 1
PINNED_SCHEDULE_ID = "pinned_links"
FEEDBACK_DELIVERY_VERIFY_DELAY_SECONDS = 20
FEEDBACK_DELIVERY_VERIFY_TIMEOUT_SECONDS = 40
FEEDBACK_DELIVERY_CLOCK_SKEW_SECONDS = 2
FEEDBACK_DELIVERY_LATE_VERIFY_SECONDS = 15 * 60
FEEDBACK_QUEUE_RECHECK_SECONDS = 5
FEEDBACK_HISTORY_LIMIT = 5000
DEFAULT_PUBLISH_INTERVAL_SECONDS = 6 * 60
PUBLISH_FAILURE_MAX_ATTEMPTS = 3
PUBLISH_FAILURE_RECOVERY_SECONDS = 15 * 60
# A full MCP mirror comparison queries recent source messages for every managed
# group. It is valuable after startup/recovery, but repeating it before every
# coalesced realtime upload makes a no-op update wait on five independent UI
# calls. Every publish still performs a local fail-closed heartbeat check.
DEEP_MIRROR_VERIFY_INTERVAL_SECONDS = 300
# Each entry remembers both its monotonic verification time and the collector
# restart epoch observed during that verification.  A fresh bot/plugin must
# pass source-to-SQLite comparison even if it restarts within five minutes.
_DEEP_MIRROR_CHECKS: dict[tuple[str, tuple[str, ...]], tuple[float, tuple[str, ...]]] = {}
# The realtime loop checks configuration every second. Several inputs include
# historical workbooks; memoize their digest until the filesystem metadata says
# they changed instead of hashing the same multi-megabyte file on every poll.
_INPUT_FILE_DIGESTS: dict[str, tuple[tuple[int | str, ...], str]] = {}
_CAPTAIN_LEADERBOARD_CACHE: dict[
    tuple[str, str], tuple[tuple[int | str, ...], dict[str, int], int]
] = {}
UPDATE_PINNED_RE = re.compile(
    r"^[^\S\r\n]*@\s*萌友小鹿机器人\s+更新(?:公告|置[顶頂])[^\S\r\n]*$"
)
UPDATE_RANDOM_POOL_RE = re.compile(
    r"^[^\S\r\n]*@\s*萌友小鹿机器人\s+更新[随隨]机池\s+"
    r"(?P<pool_id>\d{1,2})[^\S\r\n]*$"
)
BOT_COMMAND_TOKEN_PATTERN = (
    r"展示[别別]名|[删刪]除[别別]名|[别別]名|"
    r"查[询詢][积積]分|查[询詢][场場]次|查[询詢][车車]夫|查[询詢]成[员員]|"
    r"[随隨][机機][发發][车車]|[随隨][机機]8|[发發][车車]接[龙龍]|"
    r"[计計记記积積]分板|[计計积積]分表|[记記]分[牌版器饭飯]|[计計]分|接[龙龍]|"
    r"[帮幫]忙叫人|[帮幫]忙拉人|喊人|[规規][则則]|"
    r"[发發][个個][车車]|"
    r"[发發][车車](?:[咯囉啦了])?|出[发發](?:[咯囉啦了])?|"
    r"[开開]一[车車]|[车車][来來]|[帮幫]助|查[询詢]|[夸誇]我|[夸誇][夸誇]|哄我|[骂罵]我|"
    r"公告|[随隨]机池"
)
BOT_COMMAND_RE = re.compile(
    r"^[^\S\r\n]*@\s*(?:萌友小鹿机器人|小鹿萌友机器人)\s+"
    rf"(?P<command>{BOT_COMMAND_TOKEN_PATTERN})"
    r"(?:(?:[^\S\r\n]+|(?=@))(?P<argument>[^\r\n]*\S))?[^\S\r\n]*$"
)
BOT_DIRECT_MENTION_RE = re.compile(
    r"@\s*(?:萌友小鹿机器人|小鹿萌友机器人)(?=$|[\s@,，。!！:：;；])"
)
BOT_QUERY_EVENT_KINDS = frozenset({
    "bot_help", "bot_points", "bot_games", "bot_captain", "bot_summary", "bot_praise",
    "bot_scold", "bot_car_invite", "bot_car_depart", "bot_announcement",
    "bot_random_pool", "bot_doubles_random_car", "bot_random_eight",
    "bot_alias", "bot_alias_list", "bot_alias_delete",
    "bot_call_people", "bot_rules",
})
BOT_CAR_EVENT_KINDS = frozenset({
    "bot_car_invite", "bot_car_depart", "bot_doubles_random_car",
})
BOT_NOTICE_ADMIN_EVENT_KINDS = frozenset({
    "bot_random_pool",
    "bot_alias", "bot_alias_list", "bot_alias_delete",
})
BOT_COMMAND_KINDS = {
    "别名": "bot_alias",
    "展示别名": "bot_alias_list",
    "删除别名": "bot_alias_delete",
    "帮助": "bot_help",
    "查询积分": "bot_points",
    "查询场次": "bot_games",
    "查询车夫": "bot_captain",
    "查询": "bot_summary",
    "夸我": "bot_praise",
    "夸夸": "bot_praise",
    "哄我": "bot_praise",
    "骂我": "bot_scold",
    "公告": "bot_announcement",
    "随机池": "bot_random_pool",
    "随机发车": "bot_doubles_random_car",
    "随机8": "bot_random_eight",
    "发车接龙": "bot_car_invite",
    "记分板": "bot_car_depart",
    "计分板": "bot_car_depart",
    "积分板": "bot_car_depart",
    "计分表": "bot_car_depart",
    "积分表": "bot_car_depart",
    "记分牌": "bot_car_depart",
    "记分版": "bot_car_depart",
    "记分器": "bot_car_depart",
    "记分饭": "bot_car_depart",
    "计分": "bot_car_depart",
    "接龙": "bot_car_depart",
    "喊人": "bot_call_people",
    "帮忙叫人": "bot_call_people",
    "帮忙拉人": "bot_call_people",
    "规则": "bot_rules",
    "发个车": "bot_car_invite",
    "开一车": "bot_car_invite",
    "车来": "bot_car_invite",
    "发车": "bot_car_invite",
    "发车咯": "bot_car_invite",
    "发车啦": "bot_car_invite",
    "发车了": "bot_car_invite",
    "出发咯": "bot_car_depart",
    "出发": "bot_car_depart",
    "出发啦": "bot_car_depart",
    "出发了": "bot_car_depart",
    # The collector plugin owns this command.  Keeping it in the parser also
    # prevents its @ mention from becoming a score report in the realtime loop.
    "查询成员": "collector_member_query",
}
BOT_COMMAND_TRADITIONAL_TRANSLATION = str.maketrans({
    "詢": "询", "積": "积", "場": "场", "車": "车", "員": "员",
    "發": "发", "個": "个", "開": "开", "誇": "夸", "罵": "骂",
    "幫": "帮", "頂": "顶", "來": "来", "囉": "咯", "隨": "随", "機": "机",
    "記": "记", "龍": "龙", "別": "别", "刪": "删",
    "計": "计", "飯": "饭", "規": "规", "則": "则",
})
CAR_INVITE_CONTEXT_SECONDS = 12 * 60 * 60
CAR_NOTE_MAX_LENGTH = 80
RELAY_ENTRY_RE = re.compile(r"^\s*([1-8])\s*[.．、]\s*(.+?)\s*$")
RELAY_CAPTAIN_RE = re.compile(r"^\s*队长\s*[:：]?\s*(.+?)\s*$")
RELAY_CONFIRMED_LABEL_METHODS = frozenset({
    "room_id_exact",
    "room_nickname_exact",
    "cross_room_id_exact",
    "cross_room_nickname_exact",
    "confirmed_alias",
})
CAR_INVITE_POOL = (
    "收到啦！小鹿这就来把牌桌和名册准备好~",
    "好耶，又要开一桌啦！小鹿正在整理接龙，马上就能招呼大家入座喵。",
    "来啦来啦！小鹿先把这一车的接龙铺好，朋友们准备上车啦。",
    "新的战局要开张啦！小鹿正在把接龙牌摆整齐，很快就可以叫大家上桌啦。",
    "听见招呼啦！小鹿这就准备这一车的接龙名册，炉火旁先给你留个位置喵。",
)
CAR_DEPART_POOL = (
    "人齐啦？那就出发！祝各位打得漂亮，指挥官们。",
    "好啦，牌桌已经坐满！这场战斗正式开始喵。",
    "各位都准备好了吧？小鹿宣布——开战啦！",
    "看来大家都已经摩拳擦掌啦。那就上场，让小鹿看看谁能笑到最后喵。",
    "炉火烧旺，牌也发好啦。祝各位好运，等你们凯旋归来！",
)
HELP_INTRO_POOL = (
    "需要小鹿帮忙吗？没问题！能做的事情都写在这里啦喵。",
    "欢迎回来，朋友！想看看小鹿今天能帮你做些什么吗？",
    "当然可以！小鹿的本事可不止算积分，来挑一个试试吧喵。",
    "在找小鹿吗？嘿嘿，功能菜单这就为你端上来啦。",
    "有什么需要尽管开口！先看看这张小鹿的酒馆菜单吧喵。",
)
QUERY_INTRO_POOL = (
    "找到了！你想知道的应该就是这个喵。",
    "让我翻翻……有啦！给你放在这里了。",
    "嗯哼，小鹿替你查到了，来看看是不是你要找的。",
    "这可难不倒小鹿！喏，你要的东西在这里喵。",
    "稍微翻了翻小鹿的小本本……找到了，就是这个！",
)
HIGH_AVERAGE_EASTER_EGG_POOL = (
    "哇哦……这可不是一般的好成绩。干得漂亮，指挥官！",
    "等等，这个场均……你该不会偷偷把鲍勃收买了吧喵？",
    "真是了不起！照这样打下去，小鹿都快没什么能教你的啦。",
    "嗯……小鹿确认了两遍。没算错，你是真的很厉害喵。",
    "这样的成绩可不常见！今晚炉边最好的位置归你啦。",
)
LOW_GAMES_EASTER_EGG_POOL = (
    "唔……样本好像有点少。再来几场，小鹿才看得更准喵。",
    "才打了这么几场？看来你的冒险才刚刚开始呢！",
    "小鹿刚把算盘拿出来，结果已经算完了……要不要再玩几场喵？",
    "目前看起来不错！不过鲍勃大概会说，再打一局看看。",
    "记录还不算多呢，朋友。等你的故事再长一点，小鹿再帮你好好瞧瞧！",
)
HIGH_POINTS_EASTER_EGG_POOL = (
    "哦？原来是酒馆里的老熟人。你的名字可一直挂在前面呢喵。",
    "真是了不起！能走到这里的人可不多，指挥官。",
    "小鹿翻了翻记录……嗯，你已经是这里数得上名字的人物啦喵。",
    "等等，这个总积分……看来炉边的好位置得一直给你留着了。",
    "欢迎回来！像你这样的常客，小鹿当然记得喵。",
)
HIGH_CAPTAIN_EASTER_EGG_POOL = (
    "老队长你来啦？看来大家已经习惯跟着你上场了，指挥官。",
    "小鹿查了查记录……你发起的战斗可真不少，酒馆里都快认识你的声音啦喵。",
    "一声招呼就能拉起一队人开战，这可不是谁都做得到的喵。",
    "哦？原来是老队长来了。小鹿是不是该提前把战场收拾出来啦？",
    "这么多场都是你领着大家出发的？真是个让人放心的指挥官喵。",
)
PRAISE_GENERAL_POOL = (
    "想让小鹿夸你呀？嘿嘿，那可找对人啦。一路打到现在，已经很值得夸夸了喵。",
    "让我看看……嗯！有认真打牌，有好好记分，还有一位来找小鹿领取夸奖的朋友喵。",
    "干得不错，朋友！今天这句漂亮，小鹿可得认真送给你。",
    "嘿，抬起头来！能一路留下这么多记录，本身就很了不起喵。",
    "今天的小鹿夸夸时间到！你的表现真的很不错喵。",
)
PRAISE_HIGH_AVERAGE_POOL = (
    "等等，让小鹿再确认一下……这个场均是真的？干得漂亮，指挥官！",
    "这样的成绩，小鹿可得认真夸一句——真厉害喵！",
    "嗯……稳定、漂亮，而且相当亮眼。看来你是真的很会赢。",
    "看到这个场均，小鹿一下就精神起来啦。这个成绩值得好好夸夸喵。",
    "我觉得这把你能赢……等等，你好像真的经常赢。",
)
PRAISE_HIGH_POINTS_POOL = (
    "欢迎回来，老朋友。你的名字一直稳稳留在前面，小鹿当然记得喵。",
    "这么多积分可不是一两场运气攒出来的。真是了不起，朋友。",
    "小鹿翻了翻记录……嗯，你已经是酒馆里数得上名字的人物啦喵。",
    "看来炉边最好的位置，得继续给你留着啦。这样的成绩值得一张专座喵。",
    "一场又一场走到这里，小鹿当然要好好夸你一句——干得漂亮！",
)
PRAISE_HIGH_CAPTAIN_POOL = (
    "又是你带队！看来只要你一招呼，大家就知道该准备开战啦喵。",
    "能把这么多人一次次叫上牌桌，可比自己打得好更难。干得漂亮，指挥官！",
    "小鹿查了查记录……你带大家打过的仗可真不少。真可靠呀，老队长喵。",
    "一声招呼就能拉起一支队伍，这份号召力可不是积分能算出来的。",
    "看来下次听见你喊开车，小鹿都知道又有一场热闹的战斗要开始啦喵。",
)
PRAISE_DOUBLE_POOL = (
    "等等……一个彩蛋之后居然还有一个？小鹿今天可算发现宝藏啦喵。",
    "小鹿越翻记录越惊喜……原来你厉害的地方还不止一个。",
    "会赢已经很厉害了，其他记录居然也这么亮眼。指挥官，真有你的喵。",
    "嗯？这里有你，那里也有你……看来酒馆里到处都留下了你的名字喵。",
    "看来普通的一句干得不错已经不够啦。今天得认真夸你一次！",
)
PRAISE_TRIPLE_POOL = (
    "……等等。场均、总积分、带队记录，全都有你的名字？小鹿今天算是见到真正的酒馆老将啦喵！",
    "小鹿把记录认真看了三遍。能打、能赢、还能带着大家一起打……这次真的要叫你指挥官了。",
    "朋友，小鹿今天可得郑重一点。这样的记录，真的非常非常了不起喵。",
    "三项记录全都这么亮眼？鲍勃看了都得给你留一张专座喵。",
    "原来酒馆里的传奇常客就在这里呀。这样的成绩，小鹿当然要好好夸你喵！",
)
PRAISE_LOW_GAMES_POOL = (
    "冒险才刚刚开始呢。等你再多打几场，小鹿一定能发现更多值得夸你的地方喵。",
    "记录还不算多，不过每个老练的指挥官，都有第一次坐进酒馆的时候。",
    "小鹿现在看到的故事还不长，那就先祝你接下来的每一场都玩得开心喵。",
    "算盘才刚拿出来就算完啦！再多留下一点故事，下次小鹿一定有更多夸你的理由。",
    "现在只是故事的开头。慢慢来，朋友，小鹿等着看你后面的精彩表现喵。",
)
SCOLD_POOL = (
    "小鹿本来准备夸你的，结果你自己要求换个项目……坏蛋……真拿你没办法喵。",
    "嗯……上一局的操作……小鹿就不提了，给你留点体面喵。",
    "上一局打完以后，小鹿想了很久，最后决定还是先请你坐下来烤烤火吧。",
    "小鹿见过很多奇奇怪怪的客人。你嘛……算比较有特色的那个喵。",
    "朋友，你放心，小鹿嘴下留情的本事，和你上一局的运气差不多稳定喵。",
    "哦？主动来找小鹿挨骂？看来你对自己的定位还挺清楚喵。",
    "朋友，你身上有一种很特别的自信。至于从哪来的，小鹿还在研究喵。",
    "小鹿翻了翻你的记录……嗯，很有个人特色，非常难模仿。",
    "上一局确实让人印象深刻，主要是想忘也需要一点时间喵。",
    "你这种客人小鹿见得不多，毕竟大部分人还是比较爱惜自己的面子喵。",
    "嗯哼，又是你。小鹿一看到你，就知道今天酒馆不会太无聊。",
    "朋友，你最大的天赋，大概就是总能给小鹿一点意料之外的东西。",
    "上一局之后，小鹿对精彩这两个字有了新的理解喵。",
    "小鹿一直觉得每个人都有自己的长处。你的嘛……藏得比较有耐心喵。",
    "朋友，你确实很有自己的风格，而且目前还没有发现模仿者。",
    "小鹿认真想了想，你最稳定的表现，大概就是总能让人记住你喵。",
    "上一局很有故事性。至于是什么类型的故事，小鹿建议先别细问喵。",
    "你来让小鹿骂你，小鹿倒有点为难了……毕竟素材实在有点丰富喵。",
    "朋友，有的人靠实力出名，有的人靠运气出名。你比较有自己的路线喵。",
    "小鹿看了你一会儿，突然觉得酒馆有你在，节目效果确实不用愁喵。",
)
VOID_RECEIPT_POOL = (
    "收到啦！小鹿已经把这张记分单从酒馆账本里划掉了喵。将重新计算 {日期} 的积分。",
    "好的，这份战报已经作废，小鹿这就重新核对 {日期} 的账本喵。",
    "记分有误？交给小鹿吧！这条记录已作废，{日期} 的积分将重新计算。",
    "小鹿已经把这张旧账单撤下啦。稍后会重新结算 {日期} 的积分，请放心喵。",
    "明白！这份积分记录不再计入账本，小鹿将重新清点 {日期} 的积分。",
)

# Stable operator-facing IDs.  They deliberately do not expose Python symbol
# names: administrators can inspect and update wording without knowing the
# implementation, while the IDs remain valid across code refactors.
STATIC_RANDOM_POOLS: dict[str, tuple[str, Sequence[str]]] = {
    "01": ("发车接龙提示", CAR_INVITE_POOL),
    "02": ("记分板提示", CAR_DEPART_POOL),
    "03": ("帮助开场", HELP_INTRO_POOL),
    "04": ("查询开场", QUERY_INTRO_POOL),
    "05": ("查询·高场均彩蛋", HIGH_AVERAGE_EASTER_EGG_POOL),
    "06": ("查询·场次不足彩蛋", LOW_GAMES_EASTER_EGG_POOL),
    "07": ("查询·高总分彩蛋", HIGH_POINTS_EASTER_EGG_POOL),
    "08": ("查询·高车夫彩蛋", HIGH_CAPTAIN_EASTER_EGG_POOL),
    "09": ("夸我·常规", PRAISE_GENERAL_POOL),
    "10": ("夸我·高场均", PRAISE_HIGH_AVERAGE_POOL),
    "11": ("夸我·高总分", PRAISE_HIGH_POINTS_POOL),
    "12": ("夸我·高车夫", PRAISE_HIGH_CAPTAIN_POOL),
    "13": ("夸我·双彩蛋", PRAISE_DOUBLE_POOL),
    "14": ("夸我·三彩蛋", PRAISE_TRIPLE_POOL),
    "15": ("夸我·场次不足", PRAISE_LOW_GAMES_POOL),
    "16": ("骂我", SCOLD_POOL),
    "21": ("作废回执", VOID_RECEIPT_POOL),
}
CONFIG_RANDOM_POOLS: dict[str, tuple[str, str]] = {
    "17": ("收到报分提示", "received_pool"),
    "18": ("完成记分提示", "completed_pool"),
    "19": ("撤回提示", "recall_pool"),
    "20": ("公告开场", "pinned_links"),
}
ALL_RANDOM_POOL_IDS = frozenset({*STATIC_RANDOM_POOLS, *CONFIG_RANDOM_POOLS})
RANDOM_POOL_TREE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("开车", ("01", "02")),
    ("帮助", ("03",)),
    ("查询", ("04", "05", "06", "07", "08")),
    ("夸我", ("09", "10", "11", "12", "13", "14", "15")),
    ("互动", ("16",)),
    ("积分播报", ("17", "18", "19", "21")),
    ("公告", ("20",)),
)


def _normalize_random_pool_id(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    return text.zfill(2) if text.isdigit() and 1 <= int(text) <= 99 else ""


def _load_random_pool_overrides(
    path: Path | None = None,
) -> dict[str, list[str]]:
    source = path or DEFAULT_RANDOM_POOL_OVERRIDES
    if not source.is_file():
        return {}
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("随机池覆盖文件损坏")
    pools = payload.get("pools")
    if not isinstance(pools, dict):
        raise ValueError("随机池覆盖文件缺少 pools")
    normalized: dict[str, list[str]] = {}
    for raw_id, value in pools.items():
        pool_id = _normalize_random_pool_id(raw_id)
        if pool_id not in ALL_RANDOM_POOL_IDS:
            raise ValueError(f"随机池覆盖文件包含未知编号：{raw_id}")
        if (
            not isinstance(value, list)
            or not 1 <= len(value) <= 50
            or any(
                not isinstance(item, str)
                or not item.strip()
                or "\n" in item
                or len(item) > 300
                for item in value
            )
        ):
            raise ValueError(f"随机池 {pool_id} 覆盖内容无效")
        normalized[pool_id] = list(dict.fromkeys(item.strip() for item in value))
    return normalized


def _random_pool(
    pool_id: str,
    default: Sequence[str],
    *,
    overrides_path: Path | None = None,
) -> Sequence[str]:
    return _load_random_pool_overrides(overrides_path).get(pool_id, list(default))


def update_random_pool(
    pool_id: str,
    messages: Sequence[str],
    *,
    path: Path | None = None,
) -> list[str]:
    normalized_id = _normalize_random_pool_id(pool_id)
    if normalized_id not in ALL_RANDOM_POOL_IDS:
        raise ValueError(f"不存在随机池编号 {pool_id}")
    values = [str(item).strip() for item in messages if str(item).strip()]
    values = list(dict.fromkeys(values))
    if (
        not 1 <= len(values) <= 50
        or any("\n" in item or len(item) > 300 for item in values)
    ):
        raise ValueError("随机池须包含 1..50 条单行文案，每条不超过 300 字")
    target = path or DEFAULT_RANDOM_POOL_OVERRIDES
    pools = _load_random_pool_overrides(target)
    pools[normalized_id] = values
    write_json(target, {"schema_version": 1, "pools": pools})
    return values


class PublishBusy(RuntimeError):
    """The nightly/interactive publisher currently owns the shared workbook lock."""


@dataclass(frozen=True)
class PublishArtifacts:
    """Results of the serialized workbook build before state notifications."""

    published: Mapping[str, Any]
    captains: Mapping[str, Any]
    results: tuple[Mapping[str, Any], ...]
    leaderboards: Mapping[str, Any]
    snapshot_path: Path
    snapshot: Mapping[str, Any]
    cloud_deferred_until: int = 0


def _mirror_check_key(database: Path, room_usernames: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    return str(database.resolve()), tuple(sorted(set(room_usernames)))


def _needs_deep_mirror_check(
    database: Path,
    room_usernames: Sequence[str],
    *,
    epoch: Sequence[str] | None = None,
    now: float | None = None,
) -> bool:
    """Return true for startup/recovery and at a bounded verification cadence."""
    entry = _DEEP_MIRROR_CHECKS.get(_mirror_check_key(database, room_usernames))
    current = time.monotonic() if now is None else now
    normalized_epoch = tuple(epoch) if epoch else None
    if entry is None or normalized_epoch is None:
        # If a runtime does not expose a durable restart marker, retain the
        # conservative pre-cache behavior instead of assuming continuity.
        return True
    checked_at, checked_epoch = entry
    return (
        checked_epoch != normalized_epoch
        or current - checked_at >= DEEP_MIRROR_VERIFY_INTERVAL_SECONDS
    )


def _record_deep_mirror_check(
    database: Path,
    room_usernames: Sequence[str],
    *,
    epoch: Sequence[str] | None = None,
    now: float | None = None,
) -> None:
    if not epoch:
        return
    _DEEP_MIRROR_CHECKS[_mirror_check_key(database, room_usernames)] = (
        time.monotonic() if now is None else now,
        tuple(epoch),
    )


@dataclass(frozen=True)
class RealtimeEvent:
    kind: str
    room_username: str
    message_key: str
    created_at: int
    content: str = ""
    # Populated only after the sender has been checked against the current,
    # active room roster. This is deliberately a display name rather than a
    # wxid: the native WeChat UI can only select an @ candidate by its visible
    # room nickname.
    sender_mention_name: str = ""
    # Retain the stable sender wxid for exact BattleTag lookup.  These fields
    # are optional so pending state written by an older service still loads.
    sender_username: str = ""
    sender_room_nickname: str = ""

    @property
    def day(self) -> str:
        return datetime.fromtimestamp(self.created_at, online_points.TIMEZONE).date().isoformat()


@dataclass(frozen=True)
class PublishRequest:
    """A durable snapshot of the events covered by one publisher job."""

    token: str
    day: str
    batch_keys: tuple[str, ...]
    events: tuple[RealtimeEvent, ...]
    started_at: int

    @property
    def event_ids(self) -> frozenset[tuple[str, str, str]]:
        return frozenset(_event_identity(event) for event in self.events)


def _event_identity(event: RealtimeEvent | Mapping[str, Any]) -> tuple[str, str, str]:
    if isinstance(event, RealtimeEvent):
        return event.kind, event.room_username, event.message_key
    return (
        str(event.get("kind") or ""),
        str(event.get("room_username") or ""),
        str(event.get("message_key") or ""),
    )


def _new_state(message_rowid: int = 0, recall_rowid: int = 0) -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "message_rowid": message_rowid,
        "recall_rowid": recall_rowid,
        "pending": {},
        "publish_failures": {},
        "last_published_at": 0,
        "ack_attempts": {},
        "feedback_attempts": {},
        "feedback_delivery": {},
        "feedback_classifications": {},
        # One checkpoint per schedule and target group.  Unlike the generic
        # feedback history, this is retained so the activity gate survives a
        # realtime-service restart.
        "scheduled_announcements": {},
        # Last selected wording per random pool.  It is durable so a service
        # restart cannot immediately repeat the last visible reply.
        "feedback_pool_choices": {},
        "scoreboard_sequences": {},
        "processed_messages": {},
        "leaderboard_snapshots": {},
        "reported_anomalies": {},
        "day_snapshots": {},
        # One durable marker per season prevents the midnight rollover refresh
        # from being enqueued again after a service restart.
        "season_cutovers": {},
        "input_digest": "",
        # A KDocs daily-quota response includes its next recovery time. While
        # this timestamp is in the future, realtime builds locally and keeps
        # just one coalesced upload request per affected day.
        "kdocs_retry_at": 0,
        "kdocs_pending_days": {},
        # Events remain in pending while a worker runs. This marker makes an
        # interrupted upload recoverable without silently dropping them.
        "inflight": None,
    }


def _ensure_configured_leaderboard_snapshots(
    state: dict[str, Any],
    *,
    seasons_path: Path = online_points.DEFAULT_SEASONS,
) -> tuple[str, ...]:
    """Predeclare empty single/doubles boards for clean season cutovers.

    A configured future season must not be visible in the published workbook,
    but its in-memory query namespace needs to exist at midnight before the
    first car is scored. Existing (including invalid) snapshots are never
    overwritten, so normal validation still fails closed on corrupt data.
    """
    snapshots = state.setdefault("leaderboard_snapshots", {})
    if not isinstance(snapshots, dict):
        raise RuntimeError("实时状态字段损坏：leaderboard_snapshots")
    added: list[str] = []
    for season in online_points.load_seasons(seasons_path):
        for key in (season.name, f"doubles:{season.name}"):
            if key not in snapshots:
                snapshots[key] = {}
                added.append(key)
    return tuple(added)


def _pending_batch_key(day: str, room_username: str) -> str:
    """A stable state key; NUL cannot occur in a WeChat room username."""
    return f"{day}\0{room_username}"


def _new_pending_batch(day: str, room_username: str, due_at: int) -> dict[str, Any]:
    return {
        "day": day,
        "room_username": room_username,
        "due_at": due_at,
        "rooms": [room_username] if room_username else [],
        "events": [],
        "attempts": 0,
    }


def _merge_batch_events(batch: dict[str, Any], rows: Sequence[Mapping[str, Any]]) -> None:
    keyed = {
        (
            str(row.get("kind") or ""),
            str(row.get("room_username") or ""),
            str(row.get("message_key") or ""),
        ): dict(row)
        for row in batch.get("events", [])
        if isinstance(row, Mapping)
    }
    for row in rows:
        key = (
            str(row.get("kind") or ""),
            str(row.get("room_username") or ""),
            str(row.get("message_key") or ""),
        )
        keyed[key] = dict(row)
    # Keep every unfinished identity.  The score analysis reads the collector
    # database, but this set is also needed to recognize a later recall after
    # WeChat overwrites its original text.  Batches disappear on success, so
    # normal operation cannot accumulate unbounded historical events.
    batch["events"] = list(keyed.values())


def _migrate_pending_v1(pending: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Split legacy date-wide batches without losing a queued score or retry."""
    migrated: dict[str, dict[str, Any]] = {}
    for fallback_day, legacy in pending.items():
        if not isinstance(fallback_day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fallback_day):
            raise RuntimeError("实时状态字段损坏：pending 日期")
        if not isinstance(legacy, Mapping):
            raise RuntimeError("实时状态字段损坏：pending 批次")
        due_at = legacy.get("due_at")
        attempts = legacy.get("attempts", 0)
        if type(due_at) is not int or due_at < 0 or type(attempts) is not int or attempts < 0:
            raise RuntimeError("实时状态字段损坏：pending 重试信息")
        events = legacy.get("events", [])
        if not isinstance(events, list):
            raise RuntimeError("实时状态字段损坏：pending 事件")
        grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for event in events:
            if not isinstance(event, Mapping):
                raise RuntimeError("实时状态字段损坏：pending 事件项")
            room = str(event.get("room_username") or "")
            grouped[room].append(event)
        # A legacy empty batch still represents a scheduled reanalysis.
        if not grouped:
            grouped[""] = []
        for room, rows in grouped.items():
            key = _pending_batch_key(fallback_day, room)
            batch = migrated.setdefault(key, _new_pending_batch(fallback_day, room, due_at))
            batch["due_at"] = min(int(batch["due_at"]), due_at)
            batch["attempts"] = max(int(batch["attempts"]), attempts)
            _merge_batch_events(batch, rows)
    return migrated


def _validate_pending_v2(pending: Mapping[str, Any]) -> None:
    for key, batch in pending.items():
        if not isinstance(key, str) or not isinstance(batch, Mapping):
            raise RuntimeError("实时状态字段损坏：pending")
        day = batch.get("day")
        room = batch.get("room_username")
        if (
            not isinstance(day, str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
            or not isinstance(room, str)
            or key != _pending_batch_key(day, room)
        ):
            raise RuntimeError("实时状态字段损坏：pending 批次标识")
        if type(batch.get("due_at")) is not int or int(batch["due_at"]) < 0:
            raise RuntimeError("实时状态字段损坏：pending 到期时间")
        if type(batch.get("attempts", 0)) is not int or int(batch.get("attempts", 0)) < 0:
            raise RuntimeError("实时状态字段损坏：pending 重试次数")
        if not isinstance(batch.get("events"), list):
            raise RuntimeError("实时状态字段损坏：pending 事件")


def _validate_scheduled_announcements(payload: Mapping[str, Any]) -> None:
    """Validate persistent per-group scheduled-announcement checkpoints."""
    for key, checkpoint in payload.items():
        if (
            not isinstance(key, str)
            or key.count("\0") != 1
            or not all(key.split("\0", 1))
            or not isinstance(checkpoint, Mapping)
            or type(checkpoint.get("sent_at")) is not int
            or int(checkpoint["sent_at"]) < 0
        ):
            raise RuntimeError("实时状态字段损坏：定时公告水位")
        watermark = checkpoint.get("message_rowid")
        if type(watermark) is not int or int(watermark) < 0:
            raise RuntimeError("实时状态字段损坏：定时公告消息位置")
        digest = checkpoint.get("content_sha256")
        if digest is not None and (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise RuntimeError("实时状态字段损坏：定时公告内容摘要")


def _validate_inflight(payload: Any) -> None:
    if payload is None:
        return
    if not isinstance(payload, Mapping):
        raise RuntimeError("实时状态字段损坏：inflight")
    if not isinstance(payload.get("token"), str) or not re.fullmatch(
        r"[0-9a-f]{32}", str(payload["token"])
    ):
        raise RuntimeError("实时状态字段损坏：inflight token")
    if not isinstance(payload.get("day"), str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}", str(payload["day"])
    ):
        raise RuntimeError("实时状态字段损坏：inflight 日期")
    if type(payload.get("started_at")) is not int or int(payload["started_at"]) < 0:
        raise RuntimeError("实时状态字段损坏：inflight 时间")
    batch_keys = payload.get("batch_keys")
    if (
        not isinstance(batch_keys, list)
        or not batch_keys
        or any(not isinstance(key, str) or not key for key in batch_keys)
        or len(set(batch_keys)) != len(batch_keys)
    ):
        raise RuntimeError("实时状态字段损坏：inflight 批次")
    event_ids = payload.get("event_ids")
    if (
        not isinstance(event_ids, list)
        or any(
            not isinstance(row, list)
            or len(row) != 3
            or any(not isinstance(value, str) for value in row)
            for row in event_ids
        )
    ):
        raise RuntimeError("实时状态字段损坏：inflight 事件")


def _recover_inflight(state: dict[str, Any], *, now: int) -> tuple[str, ...]:
    payload = state.get("inflight")
    if payload is None:
        return ()
    _validate_inflight(payload)
    batch_keys = tuple(str(key) for key in payload["batch_keys"])
    for key in batch_keys:
        batch = state["pending"].get(key)
        if isinstance(batch, dict):
            batch["due_at"] = min(int(batch.get("due_at") or now), now)
    state["inflight"] = None
    return batch_keys


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise RuntimeError("实时状态尚未初始化；请先运行 realtime bootstrap")
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise RuntimeError("实时状态版本不兼容；请先停止服务并重新 bootstrap")
    version = state.get("schema_version")
    if version not in (1, STATE_SCHEMA_VERSION):
        raise RuntimeError("实时状态版本不兼容；请先停止服务并重新 bootstrap")
    for key in ("message_rowid", "recall_rowid", "last_published_at"):
        if type(state.get(key)) is not int or state[key] < 0:
            raise RuntimeError(f"实时状态字段损坏：{key}")
    if not isinstance(state.get("pending"), dict):
        raise RuntimeError("实时状态字段损坏：pending")
    scheduled_announcements_missing = "scheduled_announcements" not in state
    season_cutovers_missing = "season_cutovers" not in state
    for key in (
        "ack_attempts", "feedback_attempts", "feedback_delivery", "feedback_classifications",
        "feedback_pool_choices", "processed_messages", "leaderboard_snapshots", "reported_anomalies",
        "day_snapshots", "scheduled_announcements", "season_cutovers", "publish_failures",
        "scoreboard_sequences",
    ):
        state.setdefault(key, {})
        if not isinstance(state[key], dict):
            raise RuntimeError(f"实时状态字段损坏：{key}")
    state.setdefault("input_digest", "")
    if not isinstance(state["input_digest"], str):
        raise RuntimeError("实时状态字段损坏：input_digest")
    retry_missing = "kdocs_retry_at" not in state
    pending_days_missing = "kdocs_pending_days" not in state
    state.setdefault("kdocs_retry_at", 0)
    state.setdefault("kdocs_pending_days", {})
    if type(state["kdocs_retry_at"]) is not int or state["kdocs_retry_at"] < 0:
        raise RuntimeError("实时状态字段损坏：kdocs_retry_at")
    if not isinstance(state["kdocs_pending_days"], dict) or any(
        not isinstance(day, str)
        or re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) is None
        or type(retry_at) is not int
        or retry_at < 0
        for day, retry_at in state["kdocs_pending_days"].items()
    ):
        raise RuntimeError("实时状态字段损坏：kdocs_pending_days")
    changed = (
        retry_missing
        or pending_days_missing
        or scheduled_announcements_missing
        or season_cutovers_missing
    )
    if version == 1:
        state["pending"] = _migrate_pending_v1(state["pending"])
        state["schema_version"] = STATE_SCHEMA_VERSION
        changed = True
    if "inflight" not in state:
        state["inflight"] = None
        changed = True
    _validate_pending_v2(state["pending"])
    _validate_publish_failures(state["publish_failures"])
    _validate_scheduled_announcements(state["scheduled_announcements"])
    _validate_inflight(state["inflight"])
    if _recover_inflight(state, now=int(time.time())):
        changed = True
    if changed:
        write_json(path, state)
    return state


def load_realtime_messages(
    path: Path = DEFAULT_ONLINE_CONFIG,
    *,
    pinned_override_path: Path | None = DEFAULT_PINNED_OVERRIDE,
) -> dict[str, Any]:
    payload = _online_payload(path)
    config = payload.get("realtime_messages")
    if not isinstance(config, dict):
        raise ValueError("在线积分表.json 缺少 realtime_messages 配置")
    def normalize_pool(value: Any, label: str) -> list[str]:
        if not isinstance(value, list) or not value or len(value) > 50:
            raise ValueError(f"{label} 必须是含 1..50 条消息的数组")
        if any(not isinstance(item, str) or not item.strip() or len(item) > 1800 for item in value):
            raise ValueError(f"{label} 包含无效消息")
        return list(dict.fromkeys(item.strip() for item in value))

    pools = {
        key: normalize_pool(config.get(key), f"realtime_messages.{key}")
        for key in ("received_pool", "completed_pool", "recall_pool")
    }
    for key in ("feedback_destination", "scheduled_destination"):
        allowed = {
            "notice_room", "source_room", "source_and_notice", "preview_and_notice",
        } if key == "feedback_destination" else {
            "notice_room", "managed_rooms",
        }
        if config.get(key) not in allowed:
            raise ValueError(f"realtime_messages.{key} 配置无效")
    scheduled = config.get("scheduled")
    if not isinstance(scheduled, list):
        raise ValueError("realtime_messages.scheduled 必须是数组")
    if pinned_override_path is not None and pinned_override_path.is_file():
        override = json.loads(pinned_override_path.read_text(encoding="utf-8"))
        if not isinstance(override, dict) or override.get("schedule_id") != PINNED_SCHEDULE_ID:
            raise ValueError("实时置顶覆盖文件损坏")
        override_content = override.get("content")
        if not isinstance(override_content, str) or not override_content.strip() or len(override_content) > 1600:
            raise ValueError("实时置顶覆盖内容无效")
        matches = [row for row in scheduled if isinstance(row, dict) and row.get("id") == PINNED_SCHEDULE_ID]
        if len(matches) != 1:
            raise ValueError(f"scheduled 中须唯一配置 {PINNED_SCHEDULE_ID}")
        matches[0]["content"] = override_content.strip()
    normalized: list[dict[str, Any]] = []
    schedule_ids: set[str] = set()
    for index, row in enumerate(scheduled):
        if not isinstance(row, dict) or not isinstance(row.get("content"), str) or not row["content"].strip():
            raise ValueError(f"realtime_messages.scheduled[{index}] 缺少消息内容")
        times = row.get("times")
        if not isinstance(times, list) or not times or any(
            not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)
            for value in times
        ):
            raise ValueError(f"realtime_messages.scheduled[{index}].times 必须是 HH:MM 数组")
        schedule_id = row.get("id")
        if not isinstance(schedule_id, str) or not re.fullmatch(r"[a-z0-9_-]{1,40}", schedule_id):
            raise ValueError(f"realtime_messages.scheduled[{index}].id 配置无效")
        if schedule_id in schedule_ids:
            raise ValueError(f"realtime_messages.scheduled 存在重复 id：{schedule_id}")
        schedule_ids.add(schedule_id)
        normalized.append({
            "id": schedule_id,
            "times": list(dict.fromkeys(times)),
            "intro_pool": normalize_pool(
                row.get("intro_pool"),
                f"realtime_messages.scheduled[{index}].intro_pool",
            ),
            "content": row["content"].strip(),
        })
    return {
        **config,
        **pools,
        "scheduled": normalized,
        # These rooms receive scheduled announcements and may expose a fixed
        # bot reply.  Keeping the parsed list here makes the sender and native
        # collector share one contract without adding them to score rooms.
        "scheduled_extra_rooms": load_scheduled_extra_rooms(path),
    }


def connect_database(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise RuntimeError(f"实时数据库不存在：{path}")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def cursor_snapshot(connection: sqlite3.Connection) -> tuple[int, int]:
    messages = int(connection.execute("select coalesce(max(rowid), 0) from messages").fetchone()[0])
    recalls = int(connection.execute("select coalesce(max(rowid), 0) from recall_events").fetchone()[0])
    return messages, recalls


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return "missing"
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _input_file_signature(path: Path) -> tuple[int | str, ...]:
    try:
        info = path.stat()
    except OSError:
        return ("missing",)
    return (
        int(info.st_size),
        int(getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
        int(getattr(info, "st_ctime_ns", int(info.st_ctime * 1_000_000_000))),
        int(getattr(info, "st_ino", 0)),
    )


def _input_file_sha256(path: Path) -> str:
    """Hash an input again only after an atomic replacement or content change."""
    resolved = str(path.resolve())
    signature = _input_file_signature(path)
    cached = _INPUT_FILE_DIGESTS.get(resolved)
    if cached is not None and cached[0] == signature:
        return cached[1]
    digest = _file_sha256(path)
    _INPUT_FILE_DIGESTS[resolved] = (signature, digest)
    return digest


def scoring_input_paths() -> tuple[Path, ...]:
    return (
        online_points.DEFAULT_ROOMS,
        online_points.DEFAULT_ALIASES,
        online_points.DEFAULT_SEASONS,
        online_points.DEFAULT_GAME_ADJUSTMENTS,
        online_points.DEFAULT_HISTORY_CONFIRMATIONS,
        online_points.DEFAULT_HISTORICAL_BASELINE,
        SCORE_CONFIRMATIONS,
        SCORE_INVALIDATIONS,
        CAPTAIN_CONFIRMATIONS,
    )


def input_fingerprint(paths: Sequence[Path] | None = None) -> tuple[str, dict[str, str]]:
    rows: dict[str, str] = {}
    for path in paths or scoring_input_paths():
        resolved = path.resolve()
        try:
            label = str(resolved.relative_to(ROOT))
        except ValueError:
            label = str(resolved)
        rows[label] = _input_file_sha256(path)
    digest = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return digest, rows


def write_day_snapshot(
    day: str,
    results: Sequence[Mapping[str, Any]],
    *,
    trust: bool,
    database: Path,
    directory: Path = SNAPSHOT_DIRECTORY,
) -> tuple[Path, dict[str, Any]]:
    checked = [dict(assert_analysis_contract(result)) for result in results]
    connection = connect_database(database)
    try:
        message_rowid, recall_rowid = cursor_snapshot(connection)
        heartbeat = connection.execute(
            "select value from collector_meta where key='collector_heartbeat_at'"
        ).fetchone()
    finally:
        connection.close()
    config_digest, input_files = input_fingerprint()
    canonical_results = json.dumps(
        checked, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    payload = {
        "snapshot_schema_version": SNAPSHOT_SCHEMA_VERSION,
        "analysis_schema_version": ANALYSIS_SCHEMA_VERSION,
        "day": day,
        "created_at": datetime.now(online_points.TIMEZONE).isoformat(),
        "trust": trust,
        "rooms": [str(result.get("room_username") or "") for result in checked],
        "input_watermark": {
            "message_rowid": message_rowid,
            "recall_rowid": recall_rowid,
            "collector_heartbeat_at": str(heartbeat[0]) if heartbeat else "",
        },
        "input_digest": config_digest,
        "input_files": input_files,
        "result_digest": hashlib.sha256(canonical_results.encode("utf-8")).hexdigest(),
        "results": checked,
    }
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{day}.json"
    write_json(target, payload)
    return target.resolve(), payload


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    """Return a mirror table's columns without assuming a collector version."""
    return {
        str(row["name"])
        for row in connection.execute(f"pragma table_info({table})").fetchall()
    }


def _column_or_default(columns: set[str], name: str, default_sql: str) -> str:
    return name if name in columns else f"{default_sql} as {name}"


def _safe_sender_mention_name(
    connection: sqlite3.Connection,
    room_username: str,
    original: sqlite3.Row,
    member_columns: set[str],
) -> str:
    """Return an exact, unambiguous native @ target for a score sender.

    The upstream UI ranks fuzzy OCR matches.  Sending an @ based on a global
    nickname or a duplicate room nickname could therefore select somebody
    else. A normal receipt or recall notice still sends when this check cannot
    prove the target.
    """
    required_columns = {
        "room_username", "member_username", "room_nickname", "active",
    }
    if not required_columns <= member_columns:
        return ""
    if bool(original["is_self_sent"]) or not bool(
        original["sender_room_nickname_is_explicit"]
    ):
        return ""
    sender_username = str(original["sender_username"] or "")
    raw_name = str(original["sender_room_nickname"] or "")
    name = raw_name.strip()
    # ``mention_user`` normalizes whitespace and strips a leading @.  Reject
    # values it would transform, rather than risking a different candidate.
    if (
        not sender_username
        or not name
        or raw_name != name
        or name.startswith("@")
        or any(character.isspace() for character in name)
        or any(character in name for character in ("\r", "\n", "\x00"))
    ):
        return ""
    members = {
        str(row["member_username"] or "")
        for row in connection.execute(
            """
            select member_username
            from group_members
            where room_username = ? and room_nickname = ? and active = 1
            """,
            (room_username, raw_name),
        ).fetchall()
    }
    return name if members == {sender_username} else ""


QUOTED_VOID_COMMANDS = frozenset({"作废", "废除", "取消"})


@dataclass(frozen=True)
class QuotedVoidReference:
    server_id: str
    room_username: str
    content: str
    created_at: int


def _parse_quoted_void_reference(raw_content: str) -> QuotedVoidReference | None:
    """Return the exact target for a quoted “作废/废除/取消” reply.

    Linux WeChat stores quoted replies as app-message XML (type 57), not as
    ordinary text.  The target server ID is authoritative. Complete quoted
    content and time are retained only for the strict local-ID fallback used by
    self-sent messages captured before WeChat assigns their server ID.
    """
    source = str(raw_content or "")
    # Most rows are ordinary text, images or relay XML. Avoid building an XML
    # tree for every captured message in a busy group.
    if (
        len(source) > 131072
        or "<refermsg" not in source
        or not any(command in source for command in QUOTED_VOID_COMMANDS)
    ):
        return None
    xml_start = source.find("<?xml")
    if xml_start < 0:
        xml_start = source.find("<msg")
    if xml_start < 0:
        return None
    try:
        root = ET.fromstring(source[xml_start:])
    except ET.ParseError:
        return None
    appmsg = root.find("./appmsg")
    if appmsg is None or str(appmsg.findtext("type") or "").strip() != "57":
        return None
    title = unicodedata.normalize("NFKC", str(appmsg.findtext("title") or "")).strip()
    if title not in QUOTED_VOID_COMMANDS:
        return None
    refermsg = appmsg.find("refermsg")
    if refermsg is None:
        return None
    server_id = str(refermsg.findtext("svrid") or "").strip()
    # Desktop quotes may put the original author's wxid in fromusr, with an
    # empty chatusr. Only an explicit @chatroom is a room constraint; the
    # authoritative target lookup below is always scoped to the receiving room.
    quoted_rooms = {
        value.strip()
        for value in (refermsg.findtext("fromusr") or "", refermsg.findtext("chatusr") or "")
        if value.strip().endswith("@chatroom")
    }
    if len(quoted_rooms) > 1:
        return None
    quoted_room = next(iter(quoted_rooms), "")
    if not re.fullmatch(r"[1-9]\d{5,24}", server_id):
        return None
    quoted_content = str(refermsg.findtext("content") or "")
    quoted_created_at = str(refermsg.findtext("createtime") or "").strip()
    created_at = int(quoted_created_at) if quoted_created_at.isdigit() else 0
    return QuotedVoidReference(
        server_id=server_id,
        room_username=quoted_room,
        content=quoted_content,
        created_at=created_at,
    )


def parse_quoted_void_target(raw_content: str) -> tuple[str, str] | None:
    """Return the server ID and room recorded by a quoted void command."""
    reference = _parse_quoted_void_reference(raw_content)
    if reference is None:
        return None
    return reference.server_id, reference.room_username


def _quoted_body_key(value: str) -> str:
    return (
        unicodedata.normalize("NFKC", str(value or ""))
        .replace("\r\n", "\n")
        .strip()
    )


def read_new_events(
    connection: sqlite3.Connection,
    state: Mapping[str, Any],
    room_usernames: Sequence[str],
    *,
    command_room_username: str = "",
    bot_room_usernames: Sequence[str] = (),
) -> tuple[list[RealtimeEvent], int, int]:
    rooms = set(room_usernames)
    extra_bot_rooms = set(bot_room_usernames) - rooms
    bot_rooms = rooms | extra_bot_rooms
    if command_room_username:
        bot_rooms.add(command_room_username)
    message_columns = _table_columns(connection, "messages")
    member_columns = _table_columns(connection, "group_members")
    sender_columns = ",\n               ".join(
        _column_or_default(message_columns, name, default_sql)
        for name, default_sql in (
            ("sender_username", "''"),
            ("sender_room_nickname", "''"),
            ("sender_room_nickname_is_explicit", "0"),
            ("is_self_sent", "0"),
        )
    )
    known_score_keys = set(state.get("processed_messages") or {})
    for batch in (state.get("pending") or {}).values():
        for event in batch.get("events") or []:
            if event.get("kind") == "message":
                known_score_keys.add(_message_state_key(
                    str(event.get("room_username") or ""),
                    str(event.get("message_key") or ""),
                ))
    message_cursor = int(state["message_rowid"])
    recall_cursor = int(state["recall_rowid"])
    message_rows = connection.execute(
        f"""
        select rowid, room_username, message_key, created_at, local_type,
               content, raw_content,
               {sender_columns}
        from messages where rowid > ? order by rowid
        """,
        (message_cursor,),
    ).fetchall()
    recall_rows = connection.execute(
        """
        select rowid, room_username, matched_message_key, occurred_at
        from recall_events where rowid > ? order by rowid
        """,
        (recall_cursor,),
    ).fetchall()
    events: list[RealtimeEvent] = []
    for row in message_rows:
        room = str(row["room_username"])
        original_content = str(row["content"] or "")
        original_raw_content = str(row["raw_content"] or "")
        # A pasted XML fragment in an ordinary text message is not a WeChat
        # quote and must never gain permission to invalidate another message.
        quoted_void = (
            _parse_quoted_void_reference(original_raw_content)
            if int(row["local_type"]) not in (1, 2)
            else None
        )
        if (
            quoted_void is not None
            and room in rooms
            and not bool(row["is_self_sent"])
            and (not quoted_void.room_username or quoted_void.room_username == room)
        ):
            target_server_id = quoted_void.server_id
            server_id_clause = (
                " or server_id = ?" if "server_id" in message_columns else ""
            )
            parameters: tuple[Any, ...] = (
                (room, target_server_id, target_server_id)
                if server_id_clause else (room, target_server_id)
            )
            target = connection.execute(
                f"""
                select message_key, created_at, local_type, content, raw_content,
                       {sender_columns}
                from messages
                where room_username = ?
                  and (message_key = ?{server_id_clause})
                order by rowid desc
                limit 1
                """ if server_id_clause else f"""
                select message_key, created_at, local_type, content, raw_content,
                       {sender_columns}
                from messages
                where room_username = ? and message_key = ?
                limit 1
                """,
                parameters,
            ).fetchone()
            # A message sent by this bot can be captured before WeChat assigns
            # its server ID, leaving only a local:* message key in the collector.
            # The quote later contains the assigned svrid, so that identifier
            # cannot resolve the original row.  Fall back only when the quoted
            # room, timestamp and complete body select exactly one self-sent
            # row; ambiguity deliberately fails closed.
            if (
                target is None
                and "is_self_sent" in message_columns
                and quoted_void.created_at > 0
                and _quoted_body_key(quoted_void.content)
            ):
                candidates = connection.execute(
                    f"""
                    select message_key, created_at, local_type, content, raw_content,
                           {sender_columns}
                    from messages
                    where room_username = ? and is_self_sent = 1
                      and created_at between ? and ?
                    order by rowid desc
                    """,
                    (room, quoted_void.created_at - 2, quoted_void.created_at + 2),
                ).fetchall()
                quoted_key = _quoted_body_key(quoted_void.content)
                matches = [
                    candidate for candidate in candidates
                    if quoted_key in {
                        _quoted_body_key(candidate["content"]),
                        _quoted_body_key(candidate["raw_content"]),
                    }
                ]
                if len(matches) == 1:
                    target = matches[0]
            if target is not None:
                target_raw = str(target["raw_content"] or "")
                target_content = str(target["content"] or "")
                target_text = unicodedata.normalize(
                    "NFKC", f"{target_content}\n{target_raw}"
                )
                if (
                    int(target["local_type"]) in (1, 2)
                    and MENTION_RE.search(target_text)
                    and is_scoring_candidate_text(target_raw, target_content)
                ):
                    events.append(RealtimeEvent(
                        "manual_void",
                        room,
                        str(target["message_key"]),
                        int(target["created_at"]),
                        content=str(row["message_key"]),
                        sender_mention_name=_safe_sender_mention_name(
                            connection, room, row, member_columns,
                        ),
                        sender_username=str(row["sender_username"] or ""),
                        sender_room_nickname=str(row["sender_room_nickname"] or ""),
                    ))
            continue
        if int(row["local_type"]) not in (1, 2):
            continue
        content = unicodedata.normalize("NFKC", original_content)
        raw_content = unicodedata.normalize("NFKC", original_raw_content)
        # Administrative bodies are display text. Parse them from the exact
        # stored strings before NFKC can fold ①/Ａ and similar characters.
        rules_content = parse_rules_update(original_content, original_raw_content)
        if rules_content is not None:
            if is_rules_room(room) and not bool(row["is_self_sent"]):
                events.append(RealtimeEvent(
                    "update_rules", room, str(row["message_key"]),
                    int(row["created_at"]), rules_content,
                ))
            # Even an unauthorized/empty update must not become a score report.
            continue
        command_content = parse_pinned_update(original_content, original_raw_content)
        if command_content is not None:
            if room == command_room_username:
                events.append(RealtimeEvent(
                    "update_pinned", room, str(row["message_key"]),
                    int(row["created_at"]), command_content,
                ))
            # The command is never a scoring candidate, including in managed
            # rooms where members are not authorized to update it.
            continue
        random_pool_update = parse_random_pool_update(
            original_content, original_raw_content,
        )
        if random_pool_update is not None:
            if room == command_room_username and not bool(row["is_self_sent"]):
                pool_id, messages = random_pool_update
                events.append(RealtimeEvent(
                    "update_random_pool", room, str(row["message_key"]),
                    int(row["created_at"]),
                    content="\n".join((pool_id, *messages)),
                    sender_mention_name=_safe_sender_mention_name(
                        connection, room, row, member_columns,
                    ),
                    sender_username=str(row["sender_username"] or ""),
                    sender_room_nickname=str(row["sender_room_nickname"] or ""),
                ))
            continue
        bot_request = parse_bot_command_request(original_content, original_raw_content)
        if bot_request is not None:
            bot_command, argument = bot_request
            # Never answer the bot's own stored messages and never feed a bot
            # command into score parsing.  ``查询成员`` is handled by the
            # collector plugin because it needs its live contact snapshot.
            if (
                room in bot_rooms
                and not bool(row["is_self_sent"])
                and bot_command in BOT_QUERY_EVENT_KINDS
                and (bot_command != "bot_rules" or is_rules_room(room))
                and (
                    bot_command not in BOT_NOTICE_ADMIN_EVENT_KINDS
                    or room == command_room_username
                )
            ):
                events.append(RealtimeEvent(
                    bot_command,
                    room,
                    str(row["message_key"]),
                    int(row["created_at"]),
                    content=argument,
                    sender_mention_name=_safe_sender_mention_name(
                        connection, room, row, member_columns,
                    ),
                    sender_username=str(row["sender_username"] or ""),
                    sender_room_nickname=str(row["sender_room_nickname"] or ""),
                ))
            continue
        if (
            room in extra_bot_rooms
            and not bool(row["is_self_sent"])
            and BOT_DIRECT_MENTION_RE.search(f"{content}\n{raw_content}")
        ):
            # Announcement-only rooms can expose one fixed compatibility
            # response without becoming score rooms.  Reuse ``bot_help`` as a
            # normal query event; the configured response override is applied
            # before any leaderboard or template work.
            events.append(RealtimeEvent(
                "bot_help",
                room,
                str(row["message_key"]),
                int(row["created_at"]),
                sender_mention_name=_safe_sender_mention_name(
                    connection, room, row, member_columns,
                ),
                sender_username=str(row["sender_username"] or ""),
                sender_room_nickname=str(row["sender_room_nickname"] or ""),
            ))
            continue
        if room not in rooms:
            continue
        text = f"{content}\n{raw_content}"
        # Outbound replies can quote the original score message verbatim (for
        # example an insider-group review notice).  They may therefore look
        # exactly like a score candidate.  The collector marks RPA sends with
        # ``is_self_sent``; never let those rows enter the score/recompute
        # pipeline or a review notice can recursively review itself.
        if (
            not bool(row["is_self_sent"])
            and MENTION_RE.search(text)
            and is_scoring_candidate_text(
                raw_content, content,
            )
        ):
            events.append(
                RealtimeEvent(
                    "message", room, str(row["message_key"]),
                    int(row["created_at"]),
                    sender_mention_name=_safe_sender_mention_name(
                        connection, room, row, member_columns,
                    ),
                    sender_username=str(row["sender_username"] or ""),
                    sender_room_nickname=str(row["sender_room_nickname"] or ""),
                )
            )
    for row in recall_rows:
        room = str(row["room_username"])
        message_key = str(row["matched_message_key"] or "")
        if room not in rooms or not message_key:
            continue
        original = connection.execute(
            f"""
            select created_at, local_type, content, raw_content
                   , {sender_columns}
            from messages where room_username = ? and message_key = ?
            """,
            (room, message_key),
        ).fetchone()
        if original is None or int(original["local_type"]) not in (1, 2):
            continue
        text = unicodedata.normalize(
            "NFKC", f"{original['content'] or ''}\n{original['raw_content'] or ''}"
        )
        if (
            not bool(original["is_self_sent"])
            and (
                MENTION_RE.search(text)
                and is_scoring_candidate_text(
                    str(original["raw_content"] or ""),
                    str(original["content"] or ""),
                )
                or _message_state_key(room, message_key) in known_score_keys
            )
        ):
            events.append(
                RealtimeEvent(
                    "recall",
                    room,
                    message_key,
                    int(original["created_at"]),
                    sender_mention_name=_safe_sender_mention_name(
                        connection, room, original, member_columns,
                    ),
                    sender_username=str(original["sender_username"] or ""),
                    sender_room_nickname=str(original["sender_room_nickname"] or ""),
                )
            )
    return (
        events,
        int(message_rows[-1]["rowid"]) if message_rows else message_cursor,
        int(recall_rows[-1]["rowid"]) if recall_rows else recall_cursor,
    )


def is_rules_room(room_username: str) -> bool:
    """Resolve the rules scope by exact configured shorthand, never group text."""
    matches = [
        row for row in load_room_table(online_points.DEFAULT_ROOMS)
        if row.short_name == "7"
    ]
    return len(matches) == 1 and matches[0].room_username == room_username


def parse_pinned_update(content: str, raw_content: str = "") -> str | None:
    for source in (content, raw_content):
        # Normalize only the command header. NFKC intentionally folds visual
        # variants such as full-width spaces, but it also turns announcement
        # characters such as ``①`` into ordinary ``1``. The pinned body is
        # user-authored display text and must be returned byte-for-character.
        header, separator, body = str(source or "").partition("\n")
        if not separator:
            continue
        normalized_header = unicodedata.normalize("NFKC", header.rstrip("\r")).translate({
            ord("\u200b"): None,
            ord("\u200c"): None,
            ord("\u200d"): None,
            ord("\ufeff"): None,
        })
        if not UPDATE_PINNED_RE.match(normalized_header):
            continue
        body = body.strip()
        if not body or len(body) > 1600:
            return None
        return body
    return None


def parse_random_pool_update(
    content: str, raw_content: str = "",
) -> tuple[str, tuple[str, ...]] | None:
    """Parse an insider-only pool replacement while preserving its wording."""
    parsed: list[tuple[str, tuple[str, ...]]] = []
    for source in (content, raw_content):
        first_line, separator, body = str(source or "").partition("\n")
        # Native raw_content can prefix the sender wxid on its own line.
        if separator and first_line.rstrip().endswith((":", "：")):
            first_line, separator, body = body.partition("\n")
        normalized_header = unicodedata.normalize(
            "NFKC", first_line.rstrip("\r"),
        ).translate({
            ord("\u200b"): None,
            ord("\u200c"): None,
            ord("\u200d"): None,
            ord("\ufeff"): None,
        })
        match = UPDATE_RANDOM_POOL_RE.match(normalized_header)
        if not match:
            continue
        pool_id = _normalize_random_pool_id(match.group("pool_id"))
        messages = tuple(
            line.strip()
            for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            if line.strip()
        )
        parsed.append((pool_id, messages))
    if not parsed:
        return None
    # Prefer the complete native raw body. Conflicting IDs fail closed.
    if len({pool_id for pool_id, _messages in parsed}) != 1:
        return None
    return max(parsed, key=lambda item: len(item[1]))


def parse_bot_command_request(
    content: str, raw_content: str = "",
) -> tuple[str, str] | None:
    """Return an exact one-line command and its optional query argument."""
    parsed: list[tuple[str, str]] = []
    for source in (content, raw_content):
        normalized = unicodedata.normalize("NFKC", source or "")
        # Some WeChat text payloads retain zero-width formatting characters
        # around an @ mention. They are visual formatting, not command text.
        normalized = normalized.translate({
            ord("\u200b"): None,
            ord("\u200c"): None,
            ord("\u200d"): None,
            ord("\ufeff"): None,
        })
        candidates = [normalized]
        # The native Linux message database keeps the sender account on a
        # separate first line in ``raw_content``.  The rendered ``content``
        # field can lag behind and lose trailing characters (notably the last
        # digits of a BattleTag), so also parse the raw body after that prefix.
        first_line, separator, body = normalized.partition("\n")
        if separator and first_line.rstrip().endswith((":", "：")):
            candidates.append(body)
        for candidate in candidates:
            match = BOT_COMMAND_RE.match(candidate)
            if not match:
                continue
            command = match.group("command").translate(BOT_COMMAND_TRADITIONAL_TRANSLATION)
            argument = str(match.group("argument") or "").strip()
            kind = BOT_COMMAND_KINDS[command]
            if argument and kind in {
                "bot_help", "collector_member_query", "bot_praise", "bot_scold",
                "bot_call_people", "bot_rules",
            }:
                continue
            parsed.append((kind, argument))

    if not parsed:
        return None
    kinds = {kind for kind, _argument in parsed}
    # Conflicting decoded bodies are not safe to execute. This should only be
    # reachable for a corrupt row; normal content/raw pairs describe one
    # command, with the raw body occasionally being more complete.
    if len(kinds) != 1:
        return None
    kind = next(iter(kinds))
    return kind, max(
        (argument for parsed_kind, argument in parsed if parsed_kind == kind),
        key=lambda argument: (bool(extract_battle_id(argument)), len(argument)),
    )


def parse_bot_command(content: str, raw_content: str = "") -> str | None:
    """Compatibility helper returning only the parsed internal command kind."""
    parsed = parse_bot_command_request(content, raw_content)
    return parsed[0] if parsed else None


def enqueue_events(
    state: dict[str, Any], events: Sequence[RealtimeEvent], *, now: int, settle_seconds: int
) -> None:
    pending = state["pending"]
    if not events:
        return
    # There is one daily workbook shared by every managed group. A new score
    # or revoke from any of them restarts that day's quiet window, so the one
    # upload contains every correction that arrived in the same burst.
    grouped: dict[str, list[RealtimeEvent]] = defaultdict(list)
    for event in events:
        grouped[event.day].append(event)
    for day, day_events in grouped.items():
        due_at = now + settle_seconds
        for batch in pending.values():
            if str(batch.get("day") or "") == day:
                batch["due_at"] = due_at
        for event in day_events:
            key = _pending_batch_key(day, event.room_username)
            batch = pending.setdefault(
                key,
                _new_pending_batch(day, event.room_username, due_at),
            )
            batch["due_at"] = due_at
            batch["rooms"] = sorted({
                *batch.get("rooms", []),
                *([event.room_username] if event.room_username else []),
            })
            _merge_batch_events(batch, [asdict(event)])


KDOCS_DAILY_QUOTA_RE = re.compile(
    r"今日调用次数已达上限.*?(?P<reset>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*恢复"
)
KDOCS_AUTH_FAILURE_RE = re.compile(r"\bHTTP\s*401\b|\bUnauthorized\b|[\"']?code[\"']?\s*:\s*401\b", re.I)
KDOCS_AUTH_RETRY_SECONDS = 600


def _kdocs_quota_retry_at(error: BaseException) -> int:
    """Return the advertised KDocs recovery instant for daily quota errors."""
    if not isinstance(error, online_points.KdocsError):
        return 0
    match = KDOCS_DAILY_QUOTA_RE.search(str(error))
    if match is None:
        return 0
    try:
        reset = datetime.strptime(match.group("reset"), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0
    # The gateway prints China-local wall time. A small margin prevents a
    # boundary request from racing its quota-counter reset.
    return int(reset.replace(tzinfo=online_points.TIMEZONE).timestamp()) + 5


def _kdocs_auth_retry_at(error: BaseException, *, now: int | None = None) -> int:
    """Back off expired authorization while retaining local scoring and cloud work."""
    if not isinstance(error, online_points.KdocsError):
        return 0
    if KDOCS_AUTH_FAILURE_RE.search(str(error)) is None:
        return 0
    return (int(time.time()) if now is None else now) + KDOCS_AUTH_RETRY_SECONDS


def _queue_due_cloud_uploads(
    state: dict[str, Any], *, now: int, settle_seconds: int
) -> tuple[str, ...]:
    """Merge deferred uploads into the next batch without losing a profile."""
    queued: list[str] = []
    pending_days = state["kdocs_pending_days"]
    pending = state["pending"]
    for day, retry_at in sorted(pending_days.items()):
        if int(retry_at) > now:
            continue
        midday = datetime.strptime(day, "%Y-%m-%d").replace(
            hour=12,
            tzinfo=online_points.TIMEZONE,
        )
        event = RealtimeEvent("config", "", f"kdocs-upload:{day}", int(midday.timestamp()))
        identity = _event_identity(event)
        day_batches = [
            batch for batch in pending.values()
            if str(batch.get("day") or "") == day
        ]
        inflight = state.get("inflight") or {}
        if any(
            _event_identity(row) == identity
            for batch in day_batches for row in batch.get("events", [])
        ) or (
            inflight.get("day") == day
            and list(identity) in inflight.get("event_ids", [])
        ):
            continue
        if day_batches:
            # A room-specific score can otherwise publish only single or
            # doubles and clear the whole day's deferred-upload marker.
            # The config event makes the shared request include both; adding
            # it must not reset the existing message-settle deadline.
            _merge_batch_events(day_batches[0], [asdict(event)])
        else:
            enqueue_events(
                state, [event], now=now, settle_seconds=settle_seconds,
            )
        queued.append(day)
    return tuple(queued)


def _collector_backfill_complete(database: Path) -> bool:
    """Return whether this collector process finished its database catch-up.

    A realtime restart can happen while the bot is logged out. Advancing its
    own cursor before the collector has replayed the native WeChat gap turns
    stale commands into a burst of live replies. The collector writes both
    lifecycle markers durably, so require the completion marker to belong to
    the current collector lifecycle before resuming business processing.
    """
    connection = connect_database(database)
    try:
        rows = connection.execute(
            "select key, value from collector_meta where key in "
            "('collector_started_at', 'collector_database_ready', 'backfill_completed_at')"
        ).fetchall()
    finally:
        connection.close()
    values = {str(row[0]): str(row[1]) for row in rows}
    try:
        started_at = int(values.get("collector_started_at") or 0)
        completed_at = int(values.get("backfill_completed_at") or 0)
    except ValueError:
        return False
    return (
        values.get("collector_database_ready") == "1"
        and started_at > 0
        and completed_at >= started_at
    )


def _expire_nonresumable_feedback(state: dict[str, Any], *, now: int) -> int:
    """Prevent old interactive replies from retrying after a restart.

    Score-result deliveries opt into resume verification. Queries, help, car
    templates and immediate acknowledgements are useful only near their source
    message, so an uncertain old send must never reappear after catch-up.
    """
    deliveries = state.setdefault("feedback_delivery", {})
    attempts = state.setdefault("feedback_attempts", {})
    expired = 0
    for key, value in list(deliveries.items()):
        if (
            not isinstance(value, Mapping)
            or value.get("status") not in {"pending", "retry_ready"}
            or bool(value.get("resume_after_restart"))
        ):
            continue
        deliveries[key] = {
            **value,
            "status": "expired_on_resume",
            "verified_at": now,
        }
        if key in attempts and isinstance(attempts[key], Mapping):
            attempts[key] = {**attempts[key], "status": "expired_on_resume"}
        expired += 1
    return expired


def _resume_from_collector_snapshot(
    state: dict[str, Any],
    events: Sequence[RealtimeEvent],
    *,
    message_cursor: int,
    recall_cursor: int,
    now: int,
    settle_seconds: int,
) -> dict[str, int]:
    """Advance a recovered cursor while replaying score outcomes only."""
    scoring = [event for event in events if event.kind in {"message", "recall", "manual_void"}]
    enqueue_events(state, scoring, now=now, settle_seconds=settle_seconds)
    state["message_rowid"] = int(message_cursor)
    state["recall_rowid"] = int(recall_cursor)
    return {
        "observed": len(events),
        "scoring": len(scoring),
        "expired_commands": len(events) - len(scoring),
        "expired_deliveries": _expire_nonresumable_feedback(state, now=now),
    }


def _enqueue_due_season_cutover(
    state: dict[str, Any],
    now_at: datetime,
    *,
    settle_seconds: int,
    seasons_path: Path = online_points.DEFAULT_SEASONS,
) -> str | None:
    """Queue the preceding day once when Beijing time enters a new season."""
    today = now_at.astimezone(online_points.TIMEZONE).date()
    season = next(
        (
            item for item in online_points.load_seasons(seasons_path)
            if item.start == today
        ),
        None,
    )
    if season is None:
        return None
    checkpoints = state.setdefault("season_cutovers", {})
    if not isinstance(checkpoints, dict):
        raise RuntimeError("实时状态字段损坏：season_cutovers")
    if season.name in checkpoints:
        return None
    boundary = datetime(
        today.year, today.month, today.day,
        tzinfo=online_points.TIMEZONE,
    )
    event = RealtimeEvent(
        "config",
        "",
        f"season-cutover:{season.name}",
        int(boundary.timestamp()) - 1,
    )
    now = int(now_at.timestamp())
    enqueue_events(
        state,
        [event],
        now=now,
        settle_seconds=settle_seconds,
    )
    checkpoints[season.name] = {
        "scheduled_at": now,
        "source_day": event.day,
    }
    return season.name


def _due_batches(state: Mapping[str, Any], now: int) -> list[tuple[str, Mapping[str, Any]]]:
    failures = state.get("publish_failures", {})

    def due_at(batch: Mapping[str, Any]) -> int:
        failure = failures.get(str(batch.get("day") or ""), {})
        return int(failure.get("retry_at") or batch.get("due_at") or 0)

    return sorted(
        (
            (key, batch)
            for key, batch in state["pending"].items()
            if due_at(batch) <= now
        ),
        key=lambda item: (
            due_at(item[1]),
            str(item[1].get("day") or ""),
            str(item[1].get("room_username") or ""),
        ),
    )


def _new_publish_request(state: Mapping[str, Any], day: str, *, now: int) -> PublishRequest:
    """Snapshot every eligible batch without removing it before publication."""
    batch_keys = tuple(sorted(
        key for key, batch in state["pending"].items()
        if str(batch.get("day") or "") == day
    ))
    if not batch_keys:
        raise RuntimeError("实时发布请求缺少待处理批次")
    merged: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for key in batch_keys:
        for row in state["pending"][key].get("events", []):
            if isinstance(row, Mapping):
                merged[_event_identity(row)] = row
    return PublishRequest(
        token=uuid.uuid4().hex,
        day=day,
        batch_keys=batch_keys,
        events=tuple(RealtimeEvent(**dict(row)) for row in merged.values()),
        started_at=now,
    )


def _inflight_payload(request: PublishRequest) -> dict[str, Any]:
    return {
        "token": request.token,
        "day": request.day,
        "batch_keys": list(request.batch_keys),
        "event_ids": [list(identity) for identity in sorted(request.event_ids)],
        "started_at": request.started_at,
    }


def _mark_inflight(state: dict[str, Any], request: PublishRequest) -> None:
    if state.get("inflight") is not None:
        raise RuntimeError("已有实时发布任务正在执行")
    state["inflight"] = _inflight_payload(request)


def _finish_request_events(
    state: dict[str, Any], request: PublishRequest, *, now: int, settle_seconds: int
) -> None:
    """Drop only events captured by this job; later arrivals remain pending."""
    handled = request.event_ids
    for key in request.batch_keys:
        batch = state["pending"].get(key)
        if not isinstance(batch, dict):
            continue
        retained = [
            row for row in batch.get("events", [])
            if isinstance(row, Mapping) and _event_identity(row) not in handled
        ]
        if retained:
            batch["events"] = retained
            batch["due_at"] = now + settle_seconds
            batch["attempts"] = 0
        else:
            state["pending"].pop(key, None)
    state["inflight"] = None


def _retry_request_events(
    state: dict[str, Any],
    request: PublishRequest,
    *,
    now: int,
    retry_seconds: int,
    settle_seconds: int,
) -> None:
    """Retain failed work; new events wait only for the normal settle period."""
    captured = request.event_ids
    for key in request.batch_keys:
        batch = state["pending"].get(key)
        if not isinstance(batch, dict):
            continue
        current = {
            _event_identity(row)
            for row in batch.get("events", [])
            if isinstance(row, Mapping)
        }
        if current - captured:
            batch["due_at"] = now + settle_seconds
        else:
            batch["attempts"] = int(batch.get("attempts") or 0) + 1
            batch["due_at"] = now + retry_seconds
    state["inflight"] = None


def _validate_publish_failures(failures: Mapping[str, Any]) -> None:
    for day, row in failures.items():
        if (
            not isinstance(day, str)
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) is None
            or not isinstance(row, dict)
            or any(type(row.get(key)) is not int or row[key] < 0
                   for key in ("attempts", "first_failed_at", "retry_at"))
            or type(row.get("exhausted")) is not bool
            or type(row.get("notified")) is not bool
            or (row.get("anomaly") is not None and not isinstance(row["anomaly"], dict))
            or (isinstance(row.get("anomaly"), dict) and any(
                not isinstance(row["anomaly"].get(key), str)
                for key in ("type", "location", "detail")
            ))
            or type(row.get("notice_retry_at", 0)) is not int
        ):
            raise RuntimeError("实时状态字段损坏：publish_failures")


def _record_publish_failure(
    state: dict[str, Any], request: PublishRequest, error: Exception,
    *, now: int, retry_seconds: int,
) -> dict[str, Any]:
    """One failure count per day; new messages cannot reset the retry budget."""
    failures = state.setdefault("publish_failures", {})
    row = failures.setdefault(request.day, {
        "attempts": 0, "first_failed_at": now, "retry_at": now,
        "exhausted": False, "notified": False, "anomaly": None,
    })
    row["attempts"] += 1
    row["exhausted"] = row["attempts"] >= PUBLISH_FAILURE_MAX_ATTEMPTS
    row["retry_at"] = now + (
        max(retry_seconds, PUBLISH_FAILURE_RECOVERY_SECONDS)
        if row["exhausted"] else retry_seconds
    )
    if row["exhausted"] and row["anomaly"] is None:
        anomaly = _error_anomaly(request.day, request.events, "实时发布", error)
        anomaly["location"] += " / 故障始于 " + datetime.fromtimestamp(
            row["first_failed_at"], online_points.TIMEZONE,
        ).strftime("%H:%M:%S")
        anomaly["detail"] += (
            f"；连续 {PUBLISH_FAILURE_MAX_ATTEMPTS} 轮自动尝试已耗尽。"
            "本地文件与待处理任务已保留，转为每 15 分钟检查恢复。"
        )
        row["anomaly"] = anomaly
    return row


async def _send_exhausted_publish_notices(
    state: dict[str, Any], state_path: Path, settings: Mapping[str, Any], *, now: int,
) -> bool:
    changed = False
    for day, failure in state.get("publish_failures", {}).items():
        if (not failure["exhausted"] or failure["notified"]
                or not failure.get("anomaly") or int(failure.get("notice_retry_at") or 0) > now):
            continue
        try:
            status = await _send_anomalies(day, [failure["anomaly"]], settings, state, state_path)
        except Exception as error:
            failure["notice_retry_at"] = now + 60
            print(f"发布最终失败通知暂未完成：{type(error).__name__}；通知将在稍后重试。", flush=True)
        else:
            failure["notified"] = status == "sent" or status == "none" or status.startswith("already-attempted:")
        changed = True
    if changed:
        write_json(state_path, state)
    return changed


def _complete_publish_failure_cycle(
    state: dict[str, Any], day: str, *, cloud_deferred_until: int,
) -> None:
    failures = state.setdefault("publish_failures", {})
    if cloud_deferred_until <= 0:
        failures.pop(day, None)
    elif (failure := failures.get(day)) is not None:
        # Quota/auth recovery is scheduled by kdocs_pending_days. New scores
        # must still be calculated locally after the normal quiet window.
        failure["retry_at"] = 0


def _online_payload(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"在线积分表配置不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("在线积分表配置必须是 JSON 对象")
    return payload


def realtime_target(path: Path = DEFAULT_ONLINE_CONFIG) -> tuple[str, Path]:
    payload = _online_payload(path)
    url = str(payload.get("realtime_url") or payload.get("url") or "").strip()
    output = Path(str(
        payload.get("realtime_output")
        or payload.get("output")
        or "outputs/online/炉石萌友小酒馆积分表-发布源.xlsx"
    ).strip())
    if not output.is_absolute():
        output = path.resolve().parents[1] / output
    return url, output.resolve()


def save_realtime_target(path: Path, url: str, name: str) -> None:
    payload = _online_payload(path)
    payload["realtime_url"] = url
    payload["realtime_name"] = name
    payload.setdefault(
        "realtime_output",
        payload.get("output") or "outputs/online/炉石萌友小酒馆积分表-发布源.xlsx",
    )
    write_json(path, payload)


def update_pinned_content(
    path: Path,
    content: str,
    *,
    pinned_override_path: Path | None = DEFAULT_PINNED_OVERRIDE,
) -> dict[str, Any]:
    body = content.strip()
    if not body or len(body) > 1600:
        raise ValueError("置顶内容须为 1..1600 个字符")
    payload = _online_payload(path)
    realtime_messages = payload.get("realtime_messages")
    if not isinstance(realtime_messages, dict):
        raise ValueError("在线积分表.json 缺少 realtime_messages 配置")
    scheduled = realtime_messages.get("scheduled")
    if not isinstance(scheduled, list):
        raise ValueError("在线积分表.json 的 scheduled 配置无效")
    matches = [row for row in scheduled if isinstance(row, dict) and row.get("id") == PINNED_SCHEDULE_ID]
    if len(matches) != 1:
        raise ValueError(f"scheduled 中须唯一配置 {PINNED_SCHEDULE_ID}")
    matches[0]["content"] = body
    write_json(path, payload)
    if pinned_override_path is not None:
        write_json(pinned_override_path, {
            "schedule_id": PINNED_SCHEDULE_ID,
            "content": body,
            "updated_at": datetime.now(online_points.TIMEZONE).isoformat(),
        })
    return load_realtime_messages(path, pinned_override_path=pinned_override_path)


def _realtime_name(official_name: str) -> str:
    name = official_name.strip() or "炉石萌友小酒馆【内战积分表】.xlsx"
    stem = name[:-5] if name.casefold().endswith(".xlsx") else name
    suffix = "（内测实时）"
    if not stem.endswith(suffix):
        stem += suffix
    return stem + ".xlsx"


def initialize_document(path: Path = DEFAULT_ONLINE_CONFIG) -> tuple[str, Path, bool]:
    official_url, official_output = online_points._load_online_config(path)
    realtime_url, realtime_output = realtime_target(path)
    client = online_points.KdocsClient()
    if realtime_url:
        client.file_info(realtime_url)
        if not realtime_output.is_file():
            if not official_output.is_file():
                raise RuntimeError("实时本地缓存和正式积分本地缓存都不存在")
            realtime_output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(official_output, realtime_output)
        return realtime_url, realtime_output, False

    official_info = client.file_info(official_url)
    if not official_output.is_file():
        raise RuntimeError("正式积分本地缓存不存在，不能创建实时快照")
    payload = official_output.read_bytes()
    local_digest = hashlib.sha1(payload).hexdigest()
    remote_digest = str((official_info.get("hash") or {}).get("sum") or "").casefold()
    if (len(remote_digest) == 40 and remote_digest != local_digest
            and not online_points._cloud_baseline_is_current(
                official_output, official_url, remote_digest,
            )):
        raise RuntimeError("正式积分本地缓存与云端版本不一致；先完成一次正式发布再建立实时快照")
    realtime_output.parent.mkdir(parents=True, exist_ok=True)
    temporary = realtime_output.with_name(f".{realtime_output.name}.snapshot")
    try:
        temporary.write_bytes(payload)
        os.replace(temporary, realtime_output)
    finally:
        temporary.unlink(missing_ok=True)
    name = _realtime_name(str(official_info.get("name") or official_output.name))
    seasons = online_points.load_seasons(online_points.DEFAULT_SEASONS)
    baseline = online_points._read_legacy_state(online_points._legacy_state_path(official_output))
    cloud_path = online_points._cloud_publication_path(
        realtime_output, seasons, legacy_groups=baseline.get("legacy_groups"),
    )
    created = client.upload_new(cloud_path, name=name)
    realtime_url = str(created["link_url"])
    save_realtime_target(path, realtime_url, name)
    online_points._record_cloud_baseline(
        realtime_output, realtime_url, hashlib.sha1(cloud_path.read_bytes()).hexdigest(),
        published_path=cloud_path,
    )
    return realtime_url, realtime_output, True


def publish_day(
    day: str,
    *,
    trust: bool,
    online_config: Path,
    database: Path,
    realtime_url: str,
    realtime_output: Path,
    profiles: Sequence[str] = ("single",),
    local_only: bool = False,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    list[Mapping[str, Any]],
    dict[str, dict[str, dict[str, Any]]],
    Path,
    dict[str, Any],
]:
    captured: dict[str, list[Mapping[str, Any]]] = {}
    leaderboards: dict[str, dict[str, dict[str, Any]]] = {}
    performances: dict[str, Mapping[str, online_points.SeasonPerformance]] = {}

    def capture(refresh_day: date, results: Sequence[Mapping[str, Any]]) -> None:
        if refresh_day.isoformat() == day:
            captured.setdefault(day, []).extend(results)

    def capture_leaderboard(
        season: online_points.Season,
        totals: Mapping[str, online_points.PointTotals],
    ) -> None:
        leaderboards[season.name] = {
            battle_id: {
                "points": value.points,
                "games": value.games,
                "average_points": value.average_points,
                "average_games": value.average_games,
            }
            for battle_id, value in totals.items()
        }

    def capture_doubles_leaderboard(
        season: online_points.Season,
        totals: Mapping[str, online_points.PointTotals],
    ) -> None:
        leaderboards[f"doubles:{season.name}"] = {
            battle_id: {
                "points": value.points,
                "games": value.games,
                "average_points": value.average_points,
                "average_games": value.average_games,
            }
            for battle_id, value in totals.items()
        }

    def capture_performance(
        season: online_points.Season,
        values: Mapping[str, online_points.SeasonPerformance],
    ) -> None:
        performances[season.name] = values

    def capture_doubles_performance(
        season: online_points.Season,
        values: Mapping[str, online_points.SeasonPerformance],
    ) -> None:
        performances[f"doubles:{season.name}"] = values

    arguments = [
        "--date", day,
        "--database", str(database),
        "--online-config", str(online_config),
        "--url", realtime_url,
        "--output", str(realtime_output),
        "--local-authoritative",
    ]
    if trust:
        arguments.append("--trust")
    if local_only:
        arguments.append("--local-only")
    published_profiles: dict[str, Mapping[str, Any]] = {}
    if "single" in profiles:
        result = online_points.run(
            online_points.parser().parse_args(arguments),
            day_result_callback=capture,
            leaderboard_result_callback=capture_leaderboard,
            performance_result_callback=capture_performance,
        )
        published_profiles["single"] = result

    if "doubles" in profiles:
        doubles_arguments = [
            "--date", day,
            "--database", str(database),
            "--online-config", str(online_config),
        ]
        if trust:
            doubles_arguments.append("--trust")
        if local_only:
            doubles_arguments.append("--local-only")
        doubles_result = doubles_points.run(
            doubles_points.parser().parse_args(doubles_arguments),
            day_result_callback=capture,
            leaderboard_result_callback=capture_doubles_leaderboard,
            performance_result_callback=capture_doubles_performance,
        )
        published_profiles["doubles"] = doubles_result
    if day not in captured:
        raise RuntimeError("实时发布没有返回目标日期的分析快照")
    season = str(next(iter(published_profiles.values())).get("season") or "")
    if not leaderboards:
        raise RuntimeError("实时发布没有返回赛季排行榜快照")
    # Reuse the exact placement analysis used by the workbook. Queries read
    # this completed snapshot without rescanning messages or opening Excel.
    for key, board in leaderboards.items():
        for battle_id, value in performances.get(key, {}).items():
            if battle_id in board:
                board[battle_id]["performance"] = asdict(value)
    snapshot_path, snapshot = write_day_snapshot(
        day,
        captured[day],
        trust=trust,
        database=database,
    )

    captain_result: dict[str, Any] = {}
    if profiles:
        captain_url, captain_output = online_points._load_captain_config(online_config)
        captain_arguments = [
            "--date", day,
            "--database", str(database),
            "--online-config", str(online_config),
            "--url", captain_url,
            "--output", str(captain_output),
            "--no-startup-summary",
            "--local-authoritative",
        ]
        if trust:
            captain_arguments.append("--trust")
        if local_only:
            captain_arguments.append("--local-only")
        # The captain workbook aggregates both formats.  A mode-specific
        # realtime event only captured one side of the board, so reuse the
        # snapshot only when every configured scoring mode was published in
        # this pass.  Otherwise let captain_points reanalyse all rooms rather
        # than overwriting a daily sheet with a partial result.
        configured_modes = {
            row.mode for row in load_room_table(online_points.DEFAULT_ROOMS)
        }
        captain_results = (
            captured[day]
            if configured_modes.issubset(set(profiles))
            else None
        )
        captain_result = captain_points.run(
            captain_points.parser().parse_args(captain_arguments),
            precomputed_day_results=captain_results,
            reconcile=False,
        )
    published = (
        dict(published_profiles["single"])
        if tuple(profiles) == ("single",)
        else {
            "date": day,
            "season": season,
            "profiles": published_profiles,
        }
    )
    return published, captain_result, captured[day], leaderboards, snapshot_path, snapshot


def _event_anomalies(
    results: Sequence[Mapping[str, Any]], events: Sequence[RealtimeEvent], day: date
) -> list[dict[str, str]]:
    if events and all(event.kind in {"recall", "manual_void"} for event in events):
        return []
    if events and all(event.kind == "config" for event in events):
        return []
    message_events = {
        (event.room_username, event.message_key.removeprefix("msg-"))
        for event in events if event.kind == "message"
    }
    # A configuration refresh may share a batch with a genuinely new score.
    # It must not broaden that batch into a replay of every old rejection.
    # Bootstrap (no events) still performs the deliberate full audit.
    scan_all = not events
    anomalies: list[dict[str, str]] = []
    for result in results:
        room = str(result.get("room_username") or "")
        label = str(result.get("room_short_name") or result.get("room_display_name") or room)
        for car in result.get("car_table") or []:
            messages = [car.get("final_message"), *(car.get("score_messages") or [])]
            keys = {
                str(message.get("message_key") or "").removeprefix("msg-")
                for message in messages if isinstance(message, Mapping)
            }
            if not scan_all and not any((room, key) in message_events for key in keys):
                continue
            car_label = str(car.get("car_column") or car.get("car_number") or "未知车次")
            final_key = str((car.get("final_message") or {}).get("message_key") or "")
            location = (
                f"{day.isoformat()} / {label} / {car_label} / "
                f"msg-{final_key.removeprefix('msg-') or 'unknown'}"
            )
            status = str(car.get("scoring_status") or "")
            pending_ids = [str(value) for value in car.get("pending_ids") or [] if str(value)]
            captain_id = str(car.get("captain_id") or "").strip()
            captain_battle_id = str(car.get("captain_battle_id") or "").strip()
            if status.startswith("待确认") or car.get("scoring_hold_reason"):
                hold_reason = str(car.get("scoring_hold_reason") or "").strip()
                if hold_reason:
                    detail = f"暂停计分：{hold_reason}"
                elif pending_ids:
                    detail = f"本车有 {len(pending_ids)} 人次未登记：{'、'.join(pending_ids)}"
                else:
                    detail = status or "身份或模板结构待确认"
                anomalies.append({
                    "type": "报分对象异常" if car.get("scoring_hold_reason") else "待确认车",
                    "location": location,
                    "detail": detail,
                })
            if not captain_id:
                anomalies.append({
                    "type": "队长为空",
                    "location": location,
                    "detail": "没有可用的队长信号",
                })
            elif not captain_battle_id:
                anomalies.append({
                    "type": "队长待确认",
                    "location": location,
                    "detail": (
                        f"识别到昵称 {captain_id}，但没有唯一战网ID"
                    ),
                })

        for rejected in result.get("rejected_messages") or []:
            key = str(rejected.get("message_key") or "").removeprefix("msg-")
            reason = str(rejected.get("reason") or "unknown")
            if reason.casefold().startswith("message_invalid:"):
                continue
            if scan_all or (room, key) in message_events:
                anomalies.append({
                    "type": "报分未形成车次",
                    "location": f"{day.isoformat()} / {label} / msg-{key.removeprefix('msg-')}",
                    "detail": "\n".join((
                        _human_parse_failure_reason(reason, rejected.get("details")),
                        f"发送人（群昵称）：{_notice_sender_name(rejected.get('sender_room_nickname'))}",
                        f"发送原文：{_safe_notice_source(rejected.get('source_text'))}",
                    )),
                })

        duplicate_rows = [
            row for row in captain_points._collect_anomalies([result], day)
            if row.get("type") == "重复列"
        ]
        for row in duplicate_rows:
            detail = str(row.get("detail") or "")
            if scan_all or any(
                event_room == room and f"msg-{message_key}" in detail
                for event_room, message_key in message_events
            ):
                anomalies.append(dict(row))
    return list({(row["type"], row["location"], row["detail"]): row for row in anomalies}.values())


def _human_parse_failure_reason(reason: str, details: Any) -> str:
    """Translate parser codes into a short operator-facing explanation."""
    normalized = str(reason or "").strip().casefold()
    if normalized in {"participant_count_not_8", "entry_count_not_8"}:
        count = _parse_failure_count(details)
        if count is not None:
            return f"名单人数不是 8 人（当前识别到 {count} 人）"
        return "名单人数不是 8 人"
    if match := re.fullmatch(r"entry_count:(\d+)", normalized):
        return f"名单人数不是 8 人（当前识别到 {match.group(1)} 人）"
    if normalized == "duplicate_participant":
        duplicate_rows: list[str] = []
        if isinstance(details, Sequence) and not isinstance(details, (str, bytes)):
            for item in details:
                if not isinstance(item, Mapping):
                    continue
                input_ids = [str(value) for value in item.get("input_ids") or [] if str(value)]
                ranks = [str(value) for value in item.get("ranks") or [] if str(value)]
                if input_ids and ranks:
                    duplicate_rows.append(
                        f"{'／'.join(input_ids)}（第{'、'.join(ranks)}名）"
                    )
        return (
            f"名单中有重复玩家：{'；'.join(duplicate_rows)}"
            if duplicate_rows else "名单中有重复玩家"
        )
    descriptions = {
        "missing_required_mention": "未找到指定的报分 @",
        "no_known_participants": "未识别到有效玩家 ID",
        "ranks_not_1_to_8": "名次不是完整的第 1 至第 8 名",
        "invalid_pair_lines": "双人积分行格式不完整",
        "scores_not_1_to_8": "积分数字不是完整的 1 至 8",
        "cannot_split_pair": "双人积分行无法分成两名玩家",
        "ambiguous_pair_split": "双人积分行的玩家划分不唯一",
    }
    if normalized in descriptions:
        return descriptions[normalized]
    if normalized.startswith("message_invalid:"):
        return "消息已失效，无法登记"
    return "报分格式不完整，无法登记"


def _parse_failure_count(details: Any) -> int | None:
    if not isinstance(details, Sequence) or isinstance(details, (str, bytes)):
        return None
    for item in details:
        if not isinstance(item, Mapping):
            continue
        value = item.get("count")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _notice_sender_name(value: Any) -> str:
    sender = " ".join(_safe_notice_source(value, limit=80).split())
    return sender if sender and sender != "（无可显示原文）" else "未知"


def _safe_notice_source(value: Any, *, limit: int = 260) -> str:
    """Render untrusted chat text safely and compactly in an internal notice."""
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    # Preserve useful line breaks, while dropping control characters which can
    # make a notification misleading or unusable in the chat UI.
    cleaned = "".join(
        character
        for character in raw
        if character == "\n" or not unicodedata.category(character).startswith("C")
    )
    lines = [" ".join(line.split()) for line in cleaned.split("\n")]
    text = "\n".join(line for line in lines if line).strip()
    if not text:
        return "（无可显示原文）"
    if len(text) > limit:
        return f"{text[:max(0, limit - 1)]}…"
    return text


def _realtime_anomaly_text(
    day: str,
    anomalies: Sequence[Mapping[str, str]],
    max_items: int,
) -> str:
    counts = Counter(str(row["type"]) for row in anomalies)
    summary = "、".join(f"{kind} {count}" for kind, count in sorted(counts.items()))
    lines = [f"【萌友积分核查】{day}", f"本次发现：{summary or '无'}"]
    # A rejected report includes its original text.  Keep fewer individual
    # records than the scheduled summary so that the useful context is never
    # sliced away by the 1,800-character WeChat send limit.  The source body
    # itself is already capped to 260 characters in _safe_notice_source.
    limit = min(max(0, max_items), 3)
    selected = sorted(
        anomalies,
        key=lambda item: (str(item["location"]), str(item["type"]), str(item["detail"])),
    )[:limit]
    for index, row in enumerate(selected, start=1):
        lines.extend([
            "",
            f"{index}. [{row['type']}]",
            f"位置：{str(row['location'])[:120]}",
            f"问题：{str(row['detail'])[:420]}",
        ])
    if len(anomalies) > limit:
        lines.extend(["", f"另有 {len(anomalies) - limit} 项未展开。"])
    types = set(counts)
    if types & {"待确认车", "报分对象异常", "报分未形成车次", "队长为空", "队长待确认", "重复列"}:
        lines.extend(["", "处理：请按消息 ID 或原文在对应群核对。"])
    if "实时分析失败" in types:
        exhausted = any("自动尝试已耗尽" in str(row["detail"]) for row in anomalies)
        lines.extend(["", (
            "处理：快速自动重试已耗尽；任务已保留并延长间隔检查恢复。请检查服务日志及在线文档更新时间。"
            if exhausted else "处理：发布任务会自动重试；请检查服务日志及在线文档更新时间。"
        )])
    return "\n".join(lines)[:1800]


def _anomaly_key(row: Mapping[str, str]) -> str:
    return hashlib.sha256(
        json.dumps([row["type"], row["location"], row["detail"]], ensure_ascii=False).encode()
    ).hexdigest()


async def send_room_ack(
    room_username: str,
    text: str,
    state: dict[str, Any],
    state_path: Path,
    *,
    call: Any = mcp_call,
) -> str:
    key = hashlib.sha256(f"{room_username}\0{text}".encode()).hexdigest()
    attempts = state["ack_attempts"]
    if key in attempts:
        return f"already-attempted:{attempts[key]['status']}"
    args = {"recipient_name": room_username, "message": text[:1800], "wait_seconds": 30}
    preview = await call("send_text_msg", {**args, "dry_run": True})
    resolved = preview.get("resolved") or {}
    if (
        preview.get("status") != "dry_run"
        or resolved.get("username") != room_username
        or resolved.get("is_chatroom") is not True
    ):
        raise RuntimeError("实时报分回执预检目标不一致")
    attempts[key] = {"status": "uncertain", "attempted_at": int(time.time())}
    write_json(state_path, state)
    result = await call("send_text_msg", {**args, "dry_run": False})
    if not (
        result.get("status") == "executed"
        and result.get("completed")
        and (result.get("result") or {}).get("ok")
    ):
        raise RuntimeError("实时报分回执未得到明确成功回执")
    attempts[key]["status"] = "sent"
    write_json(state_path, state)
    return "sent"


def _message_state_key(room_username: str, message_key: str) -> str:
    return f"{room_username}\0{message_key.removeprefix('msg-')}"


def _feedback_key(stage: str, event: RealtimeEvent) -> str:
    return hashlib.sha256(
        f"{stage}\0{event.room_username}\0{event.message_key}".encode()
    ).hexdigest()


def _stable_pool_choice(pool: Sequence[str], seed: str) -> str:
    digest = hashlib.sha256(seed.encode()).digest()
    return pool[int.from_bytes(digest[:8], "big") % len(pool)]


def _nonrepeating_pool_choice(
    pool: Sequence[str],
    seed: str,
    state: dict[str, Any],
    pool_id: str,
) -> str:
    """Choose deterministic wording without repeating this pool's last text."""
    choice = _stable_pool_choice(pool, seed)
    previous = str(state.setdefault("feedback_pool_choices", {}).get(pool_id) or "")
    if len(pool) > 1 and choice == previous:
        alternatives = [item for item in pool if item != previous]
        if alternatives:
            choice = _stable_pool_choice(alternatives, f"{seed}\0after:{previous}")
    state["feedback_pool_choices"][pool_id] = choice
    return choice


def _current_season_for_event(event: RealtimeEvent) -> online_points.Season | None:
    event_day = datetime.fromtimestamp(event.created_at, online_points.TIMEZONE).date()
    return next(
        (
            season
            for season in online_points.load_seasons(online_points.DEFAULT_SEASONS)
            if season.start <= event_day <= season.end
        ),
        None,
    )


def _competition_rank(value: int | float, values: Sequence[int | float]) -> int:
    return 1 + sum(1 for other in values if other > value)


def _is_top_five_percent(
    value: int | float,
    values: Sequence[int | float],
) -> bool:
    if not values:
        return False
    return _competition_rank(value, values) <= max(1, math.ceil(len(values) * 0.05))


def _coalesce_leaderboard(
    leaderboard: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Combine old nickname spellings before queries, ranks and receipts."""
    result: dict[str, dict[str, Any]] = {}
    identities: dict[str, str] = {}
    for battle_id, row in leaderboard.items():
        identity = identities.setdefault(_identity_lookup_key(battle_id), battle_id)
        if identity in result:
            for field in _FEEDBACK_TOTAL_FIELDS:
                result[identity][field] = (
                    int(result[identity].get(field) or 0) + int(row.get(field) or 0)
                )
            # Old snapshots can contain several spellings of one player.
            # Streaks cannot be reconstructed without chronological game cells;
            # the next publication rebuilds performance from those cells.
            result[identity].pop("performance", None)
            continue
        result[identity] = dict(row)
    return result


def _validated_leaderboard(
    state: Mapping[str, Any], season_name: str,
) -> dict[str, dict[str, Any]] | None:
    snapshots = state.get("leaderboard_snapshots")
    if not isinstance(snapshots, Mapping):
        return None
    raw = snapshots.get(season_name)
    if not isinstance(raw, Mapping):
        return None
    for battle_id, row in raw.items():
        if not isinstance(battle_id, str) or not isinstance(row, Mapping):
            return None
        if any(type(row.get(field)) is not int for field in _FEEDBACK_TOTAL_FIELDS):
            return None
    return _coalesce_leaderboard(raw)


def _query_performance_lines(totals: Mapping[str, Any]) -> list[str]:
    raw = totals.get("performance")
    counts = (
        "games", "ranked_games", "wins", "championships", "longest_win_streak",
        "longest_championship_streak", "longest_eighth_streak",
    )
    if not isinstance(raw, Mapping) or type(raw.get("complete")) is not bool:
        return []
    if any(type(raw.get(key)) is not int or raw[key] < 0 for key in counts):
        return []
    if (not raw["championships"] <= raw["wins"] <= raw["ranked_games"] <= raw["games"]
            or any(raw[key] > raw["ranked_games"] for key in counts[4:])
            or (raw["complete"] and raw["ranked_games"] != raw["games"])
            or raw["games"] < totals["average_games"]
            or (raw["complete"] and raw["games"] != totals["average_games"])):
        return []
    performance = online_points.SeasonPerformance(
        **{key: raw[key] for key in (*counts, "complete")},
    )
    win_rate, _crowns, crown_rate, win_streak, crown_streak, eighth_streak = (
        performance.leaderboard_values()
    )
    rows = [
        f"{label}：{rate:.1%}"
        for label, rate in (("胜率", win_rate), ("夺冠率", crown_rate))
        if rate is not None
    ]
    achievements = [
        f"{count}{label}"
        for count, label in ((win_streak, "连胜"), (crown_streak, "连冠"), (eighth_streak, "连八"))
        if count is not None
    ]
    if achievements:
        rows.append("成就：" + " · ".join(achievements))
    return rows


def _query_battle_id(
    connection: sqlite3.Connection,
    event: RealtimeEvent,
    *,
    aliases_path: Path = online_points.DEFAULT_ALIASES,
) -> tuple[str, str]:
    aliases = load_aliases(aliases_path)
    if event.sender_username:
        index = MemberIndex.from_database(
            connection,
            event.room_username,
            aliases,
        )
        member = index.member_for_username(event.sender_username)
        if member and member.battle_id:
            return member.battle_id, ""

        # 0群 administrators may intentionally have no room nickname there.
        # The wxid is stable across rooms, so look for the same exact account
        # in every other collected group before giving up. Never fuzzy-match a
        # requester, and refuse conflicting BattleTags instead of guessing.
        other_rooms = [
            str(row[0])
            for row in connection.execute(
                """
                select distinct room_username
                from group_members
                where member_username = ? and room_username <> ?
                order by room_username
                """,
                (event.sender_username, event.room_username),
            ).fetchall()
        ]
        candidates: dict[str, str] = {}
        for room_username in other_rooms:
            other_index = MemberIndex.from_database(connection, room_username, aliases)
            other_member = other_index.member_for_username(event.sender_username)
            if other_member and other_member.battle_id:
                candidates[_identity_lookup_key(other_member.battle_id)] = other_member.battle_id
        if len(candidates) == 1:
            return next(iter(candidates.values())), ""
        if len(candidates) > 1:
            return "", "你的微信身份在其它群对应多个战网ID，请联系管理员核对别名。"
    direct = extract_battle_id(event.sender_room_nickname)
    if direct:
        return direct, ""
    return "", "没有找到你的战网ID绑定。请把群昵称改为“战网ID#数字”，或联系管理员补充别名。"


def _exact_query_battle_id(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").strip()
    normalized = normalized.removeprefix("@").strip()
    if "@" in normalized:
        return ""
    if not re.fullmatch(r"[^#\r\n]+\s*#\s*\d+", normalized):
        return ""
    return extract_battle_id(normalized)


def _query_usage(kind: str) -> str:
    commands = {
        "bot_points": "查询积分",
        "bot_games": "查询场次",
        "bot_captain": "查询车夫",
        "bot_summary": "查询",
    }
    command = commands[kind]
    return (
        "用法：\n"
        f"@萌友小鹿机器人 {command}\n"
        f"@萌友小鹿机器人 {command} 战网ID#数字\n"
        f"@萌友小鹿机器人 {command}@某玩家（也可在查询后加空格）"
    )


def _normalize_car_note(value: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", value or "")
    if any(character in normalized for character in ("\r", "\n", "\x00")):
        return None
    note = " ".join(normalized.split()).strip()
    return note if len(note) <= CAR_NOTE_MAX_LENGTH else None


def _car_invite_usage() -> str:
    return (
        "用法：\n"
        "@萌友小鹿机器人 发车接龙\n"
        f"@萌友小鹿机器人 发车接龙 附言（最多{CAR_NOTE_MAX_LENGTH}字）"
    )


def _car_depart_usage() -> str:
    return (
        "用法：\n"
        "@萌友小鹿机器人 记分板\n"
        f"@萌友小鹿机器人 记分板 附言（最多{CAR_NOTE_MAX_LENGTH}字）"
    )


def _latest_car_invite_note(
    connection: sqlite3.Connection,
    event: RealtimeEvent,
) -> str:
    """Return this captain's latest same-room invitation note.

    Reading the source command from SQLite keeps the association durable over
    service restarts and naturally separates simultaneous cars by sender wxid.
    """
    if not event.sender_username:
        return ""
    current = connection.execute(
        "select rowid from messages where room_username = ? and message_key = ?",
        (event.room_username, event.message_key),
    ).fetchone()
    if current is None:
        return ""
    rows = connection.execute(
        """
        select content, raw_content
        from messages
        where room_username = ?
          and sender_username = ?
          and rowid < ?
          and created_at >= ?
          and local_type in (1, 2)
          and is_valid = 1
          and is_self_sent = 0
        order by rowid desc
        limit 200
        """,
        (
            event.room_username,
            event.sender_username,
            int(current["rowid"]),
            event.created_at - CAR_INVITE_CONTEXT_SECONDS,
        ),
    ).fetchall()
    for row in rows:
        parsed = parse_bot_command_request(
            str(row["content"] or ""), str(row["raw_content"] or ""),
        )
        if parsed is None or parsed[0] != "bot_car_invite":
            continue
        return _normalize_car_note(parsed[1]) or ""
    return ""


def _is_sunday(event: RealtimeEvent) -> bool:
    """Use the message's China-local calendar day, never the server clock."""
    return datetime.fromtimestamp(event.created_at, online_points.TIMEZONE).weekday() == 6


def _full_relay_entries(source: str) -> tuple[str, ...] | None:
    """Extract a complete, non-ambiguous numbered relay roster."""
    source = unicodedata.normalize("NFKC", source or "")
    if "#接龙" not in source:
        return None
    seats: dict[int, str] = {}
    for line in source.splitlines():
        match = RELAY_ENTRY_RE.match(line)
        if not match:
            continue
        seat = int(match.group(1))
        value = match.group(2).strip()
        # Multiple spellings of the same seat in one snapshot make the roster
        # ambiguous.  Do not silently use a stale variant.
        if not value or seat in seats:
            return None
        seats[seat] = value
    if set(seats) != set(range(1, 9)):
        return None
    entries = tuple(seats[index] for index in range(1, 9))
    identities = [_relay_identity_key(entry) for entry in entries]
    if not all(identities) or len(set(identities)) != len(identities):
        return None
    return entries


def _relay_identity_key(entry: str) -> str:
    """Preserve distinct BattleTags even when their display names coincide."""
    return normalize_identifier(extract_battle_id(entry) or room_id(entry))


def _relay_captain_id(source: str, entries: Sequence[str]) -> str:
    for line in unicodedata.normalize("NFKC", source or "").splitlines():
        match = RELAY_CAPTAIN_RE.match(line)
        if match:
            return match.group(1).strip()
    return entries[0] if entries else ""


def _relay_belongs_to_departing_captain(
    captain: str,
    relay_captain: str,
    event: RealtimeEvent,
    member_index: MemberIndex,
) -> bool:
    """Prove that a completed relay belongs to the command sender.

    A formal BattleTag is authoritative. A bare relay nickname can be used
    only if its exact member resolution points back to the wxid that sent
    出发咯; partial/fuzzy text must not borrow another captain's roster.
    """
    captain_battle_id = extract_battle_id(captain)
    relay_battle_id = extract_battle_id(relay_captain)
    if captain_battle_id and relay_battle_id:
        return normalize_identifier(captain_battle_id) == normalize_identifier(relay_battle_id)
    if relay_battle_id or not event.sender_username:
        return False
    relay_match = member_index.resolve(relay_captain)
    member = relay_match.member
    if (
        member is None
        or member.username != event.sender_username
        or relay_match.confidence < 0.96
    ):
        return False
    member_battle_id = extract_battle_id(member.battle_id)
    return bool(
        member_battle_id
        and captain_battle_id
        and normalize_identifier(member_battle_id) == normalize_identifier(captain_battle_id)
    )


def _looks_like_ambiguous_same_captain(captain: str, relay_captain: str) -> bool:
    """Do not search older relays after an unsafe same-name collision."""
    captain_id = normalize_identifier(room_id(captain))
    return bool(
        extract_battle_id(captain)
        and not extract_battle_id(relay_captain)
        and captain_id
        and captain_id == normalize_identifier(room_id(relay_captain))
    )


def _weekend_template_label(entry: str, member_index: MemberIndex) -> str:
    """Upgrade only confirmed relay labels; preserve low-confidence text."""
    direct_battle_id = extract_battle_id(entry)
    if direct_battle_id:
        return direct_battle_id
    match = member_index.resolve(entry)
    member = match.member
    label = (
        extract_battle_id(member.battle_id)
        if member and match.method in RELAY_CONFIRMED_LABEL_METHODS
        else entry
    )
    return " ".join(label.split())


def _latest_complete_relay_roster(
    connection: sqlite3.Connection,
    event: RealtimeEvent,
    captain: str,
    *,
    aliases_path: Path,
) -> tuple[str, ...] | None:
    """Find this captain's latest completed same-room relay above ``出发咯``.

    Native relay snapshots are normally sent by the most recent participant,
    not by the captain. Match the explicit ``队长`` line (or seat one when it
    is absent) and only consider snapshots already collected before this
    command. That keeps simultaneous cars from borrowing each other's roster.
    """
    current = connection.execute(
        "select rowid from messages where room_username = ? and message_key = ?",
        (event.room_username, event.message_key),
    ).fetchone()
    if current is None:
        return None
    aliases = load_aliases(aliases_path)
    member_index = MemberIndex.from_database(connection, event.room_username, aliases)
    rows = connection.execute(
        """
        select content, raw_content
        from messages
        where room_username = ?
          and rowid < ?
          and created_at >= ?
          and is_valid = 1
          and (instr(content, '#接龙') > 0 or instr(raw_content, '#接龙') > 0)
        order by rowid desc
        limit 500
        """,
        (
            event.room_username,
            int(current["rowid"]),
            event.created_at - CAR_INVITE_CONTEXT_SECONDS,
        ),
    ).fetchall()
    for row in rows:
        source = _source_text(str(row["raw_content"] or ""), str(row["content"] or ""))
        entries = _full_relay_entries(source)
        if entries is None:
            continue
        relay_captain = _relay_captain_id(source, entries)
        if not _relay_belongs_to_departing_captain(
            captain, relay_captain, event, member_index,
        ):
            if _looks_like_ambiguous_same_captain(captain, relay_captain):
                return None
            continue
        labels = tuple(_weekend_template_label(entry, member_index) for entry in entries)
        normalized = [_relay_identity_key(label) for label in labels]
        if not all(normalized) or len(set(normalized)) != len(normalized):
            return None
        return labels
    return None


def _weekend_departure_error() -> str:
    return (
        "周日叠加模板需要使用本群同一队长最近接满 8 人的接龙。"
        "请待接龙满 8 人后再发送“记分板”。"
    )


def _scoreboard_header(event: RealtimeEvent, state: dict[str, Any], note: str) -> str:
    """Allocate a durable per-room/day board number, idempotent on retries."""
    local_time = datetime.fromtimestamp(event.created_at, online_points.TIMEZONE)
    day = local_time.date().isoformat()
    sequences = state.setdefault("scoreboard_sequences", {})
    scope = f"{day}/{event.room_username}"
    issued = sequences.setdefault(scope, {})
    if event.message_key not in issued:
        issued[event.message_key] = max(issued.values(), default=0) + 1
    number = issued[event.message_key]
    # Expired interactive commands are never replayed. Retain a week of IDs
    # to keep retries stable without accumulating the full message history.
    cutoff = (local_time.date() - timedelta(days=7)).isoformat()
    for key in list(sequences):
        if key.split("/", 1)[0] < cutoff:
            del sequences[key]
    if note:
        return f"八排内战  {note}"
    return f"八排内战 {local_time:%m-%d_%H:%M}_车{number:02d}"


def _build_car_command_messages(
    event: RealtimeEvent,
    state: dict[str, Any],
    connection: sqlite3.Connection,
    *,
    aliases_path: Path = online_points.DEFAULT_ALIASES,
) -> tuple[str, str]:
    is_doubles = _room_mode(event.room_username) == "doubles"
    direct_note = _normalize_car_note(event.content)
    if direct_note is None:
        usage = (
            "用法：@萌友小鹿机器人 随机发车"
            if event.kind == "bot_doubles_random_car"
            else _car_invite_usage()
            if event.kind == "bot_car_invite"
            else _car_depart_usage()
        )
        return usage, ""
    if event.kind == "bot_doubles_random_car" and direct_note:
        return "用法：@萌友小鹿机器人 随机发车", ""
    note = direct_note
    if event.kind == "bot_car_depart" and not note:
        note = _latest_car_invite_note(connection, event)
    captain, identity_error = _query_battle_id(
        connection, event, aliases_path=aliases_path,
    )
    if not captain:
        return identity_error, ""

    header = f"八排内战  {note}" if note else "八排内战"
    seed = f"{event.room_username}\0{event.message_key}\0{event.kind}"
    if event.kind == "bot_doubles_random_car":
        if not is_doubles:
            return "“随机发车”仅在双打群开放。", ""
        roster = _latest_complete_relay_roster(
            connection, event, captain, aliases_path=aliases_path,
        )
        if roster is None:
            return "随机发车需要本群同一队长最近接满 8 人的接龙。", ""
        shuffled = list(roster)
        random.Random(seed).shuffle(shuffled)
        pairing = _format_pairing_message(shuffled)
        ranks = "\n".join(
            f"第{rank}名:\n第{rank}名:" for rank in "一二三四"
        )
        board_header = _scoreboard_header(event, state, note)
        return pairing, f"{board_header}\n队长：{captain}\n{ranks}\n{SCORE_MENTION_PROMPT}"
    if event.kind == "bot_car_invite":
        intro = _nonrepeating_pool_choice(
            _random_pool("01", CAR_INVITE_POOL), seed, state, "bot-car-invite-intro",
        )
        template = f"#接龙\n{header}\n队长 {captain}\n\n1.{captain}"
        return intro, template
    if event.kind == "bot_car_depart":
        intro = _nonrepeating_pool_choice(
            _random_pool("02", CAR_DEPART_POOL), seed, state, "bot-car-depart-intro",
        )
        # Doubles use four shared placements every day.  In particular, do
        # not let a Sunday route fall through to the single-mode overlay
        # template: it would award pair sums instead of 8/6/4/2 per player.
        if is_doubles:
            board_header = _scoreboard_header(event, state, note)
            ranks = "\n".join(
                f"第{rank}名:\n第{rank}名:" for rank in "一二三四"
            )
            return intro, f"{board_header}\n队长：{captain}\n{ranks}\n{SCORE_MENTION_PROMPT}"
        if _is_sunday(event):
            roster = _latest_complete_relay_roster(
                connection, event, captain, aliases_path=aliases_path,
            )
            if roster is None:
                return _weekend_departure_error(), ""
            shuffled = list(roster)
            random.Random(seed).shuffle(shuffled)
            pairs = "\n\n".join(
                f"{shuffled[index]}:\n{shuffled[index + 1]}:"
                for index in range(0, 8, 2)
            )
            weekend_note = f" {note}" if note else ""
            board_header = _scoreboard_header(event, state, note)
            template = (
                f"{board_header}\n积分叠加日模板{weekend_note} 队长 {captain}\n"
                f"{WEEKEND_RANK_INSTRUCTION}\n\n{pairs}\n\n{SCORE_MENTION_PROMPT}"
            )
            return intro, template
        ranks = "\n".join(f"第{rank}名:" for rank in "一二三四五六七八")
        board_header = _scoreboard_header(event, state, note)
        template = f"{board_header}\n队长 {captain}\n{ranks}\n{SCORE_MENTION_PROMPT}"
        return intro, template
    raise ValueError(f"不支持的开车命令事件：{event.kind}")


def _room_mode(room_username: str) -> str:
    match = next(
        (
            row for row in load_room_table(online_points.DEFAULT_ROOMS)
            if row.room_username == room_username
        ),
        None,
    )
    return match.mode if match else "single"


def _format_pairing_message(values: Sequence[str]) -> str:
    if len(values) != 8:
        raise ValueError("随机分组必须恰好包含 8 个成员")
    return "\n".join((
        "双打随机分组：",
        *(f"第{index // 2 + 1}组：{values[index]} + {values[index + 1]}" for index in range(0, 8, 2)),
    ))


def _random_eight_message(event: RealtimeEvent) -> str:
    if event.content.strip():
        return "用法：@萌友小鹿机器人 随机8"
    values = [str(value) for value in range(1, 9)]
    random.Random(f"{event.room_username}\0{event.message_key}\0random-eight").shuffle(values)
    return _format_pairing_message(values)


def _help_menu(*, privileged: bool, doubles: bool = False) -> str:
    rows = [
        "可用指令：",
        "• @萌友小鹿机器人 查询 / 查询积分 / 查询场次 / 查询车夫 [战网ID]：查看本赛季对应统计",
        "• @萌友小鹿机器人 夸我：按本赛季表现领取一句夸奖",
        "• @萌友小鹿机器人 发车接龙 [附言]：发起接龙并登记自己为队长",
        "• @萌友小鹿机器人 记分板 [附言]：生成报分模板；周日按接满 8 人的接龙生成叠加模板",
        "• @萌友小鹿机器人 公告：查看当前公告",
    ]
    if doubles:
        rows.extend([
            "• @萌友小鹿机器人 随机发车：按本群最近接满的 8 人接龙随机分组并生成双打报分模板",
            "• @萌友小鹿机器人 随机8：把数字 1 至 8 随机分为四组",
        ])
    rows.extend([
        "• @萌友小鹿机器人 帮助：查看本菜单",
        "",
        "报分模板完整 @萌友小鹿机器人 后会自动登记；撤回报分或引用报分回复“作废”会重新计算。",
    ])
    if privileged:
        rows.extend([
            "",
            "0群管理功能：",
            "• @萌友小鹿机器人 查询成员：生成成员进退群核查表",
            "• @萌友小鹿机器人 随机池 [编号]：查看随机池目录或内容",
            "• @萌友小鹿机器人 更新随机池 [编号]：下一行起每行填写一条新文案",
            "• @萌友小鹿机器人 更新公告：下一行填写新的公告内容",
            "• @萌友小鹿机器人 别名 [别名] [战网ID]：登记唯一别名；只填别名可查询",
            "• @萌友小鹿机器人 展示别名 [页数]：每页查看 20 个",
            "• @萌友小鹿机器人 删除别名 [别名]：删除对应别名",
            "• 自动接收待确认、重复车和队长未识别等异常及核查文件",
        ])
    return "\n".join(rows)


def _pending_season_update(state: Mapping[str, Any], season: online_points.Season) -> bool:
    return bool(_pending_season_batches(state, season))


def _pending_season_batches(
    state: Mapping[str, Any], season: online_points.Season,
) -> tuple[Mapping[str, Any], ...]:
    pending = state.get("pending")
    if not isinstance(pending, Mapping):
        return ()
    matches: list[Mapping[str, Any]] = []
    for batch in pending.values():
        if not isinstance(batch, Mapping):
            continue
        try:
            day = date.fromisoformat(str(batch.get("day") or ""))
        except ValueError:
            continue
        if season.start <= day <= season.end:
            matches.append(batch)
    return tuple(matches)


def _query_sync_status_lines(
    state: Mapping[str, Any],
    season: online_points.Season,
    *,
    query_at: int,
    publish_interval_seconds: int = DEFAULT_PUBLISH_INTERVAL_SECONDS,
) -> tuple[str, ...]:
    """Describe local/cloud lag without implying that stale data is current."""
    pending_batches = _pending_season_batches(state, season)
    cloud_days = state.get("kdocs_pending_days")
    cloud_retries: list[int] = []
    if isinstance(cloud_days, Mapping):
        for day_value, retry_value in cloud_days.items():
            try:
                day = date.fromisoformat(str(day_value))
            except ValueError:
                continue
            if (
                season.start <= day <= season.end
                and type(retry_value) is int
                and retry_value > 0
            ):
                cloud_retries.append(retry_value)
    if not pending_batches and not cloud_retries:
        return ()

    if pending_batches:
        lines = ["同步状态：有数据尚未发布，以上为最近一次已完成统计。"]
    else:
        lines = ["同步状态：本地统计已更新，云文档尚未上传。"]

    global_retry = int(state.get("kdocs_retry_at") or 0)
    quota_retry = max([global_retry, *cloud_retries], default=0)
    inflight = state.get("inflight")
    inflight_for_season = False
    if isinstance(inflight, Mapping):
        try:
            inflight_day = date.fromisoformat(str(inflight.get("day") or ""))
        except ValueError:
            pass
        else:
            inflight_for_season = season.start <= inflight_day <= season.end
    if inflight_for_season and quota_retry <= query_at:
        lines.append("预计上传云文档：正在生成，完成后立即上传。")
        return tuple(lines)

    candidate_times = [query_at]
    if pending_batches:
        due_times = [
            int(batch.get("due_at") or query_at)
            for batch in pending_batches
            if type(batch.get("due_at") or query_at) is int
        ]
        if due_times:
            candidate_times.append(min(due_times))
        last_published_at = int(state.get("last_published_at") or 0)
        if last_published_at > 0:
            candidate_times.append(last_published_at + publish_interval_seconds)
    if quota_retry > 0:
        candidate_times.append(quota_retry)
    estimate = datetime.fromtimestamp(max(candidate_times), online_points.TIMEZONE)
    lines.append(f"预计上传云文档：{estimate:%m-%d %H:%M} 后。")
    return tuple(lines)


def _captain_output_path(online_config: Path) -> Path:
    payload = _online_payload(online_config)
    output = Path(str(
        payload.get("captain_output")
        or "outputs/online/炉石萌友小酒馆队长开车统计-发布源.xlsx"
    ).strip())
    if not output.is_absolute():
        output = online_config.resolve().parents[1] / output
    return output.resolve()


def _load_captain_leaderboard(
    season_name: str,
    *,
    online_config: Path = DEFAULT_ONLINE_CONFIG,
) -> tuple[dict[str, int], int] | None:
    """Read one tiny ranking sheet, caching it until the workbook changes."""
    output = _captain_output_path(online_config)
    if not output.is_file():
        return None
    signature = _input_file_signature(output)
    key = (str(output), season_name)
    cached = _CAPTAIN_LEADERBOARD_CACHE.get(key)
    if cached is not None and cached[0] == signature:
        return dict(cached[1]), cached[2]
    workbook = load_workbook(output, read_only=True, data_only=True)
    try:
        sheet_name = f"{season_name}排行榜"
        if sheet_name not in workbook.sheetnames:
            return None
        counts: dict[str, int] = {}
        for _rank, battle_id, count in workbook[sheet_name].iter_rows(
            min_row=3, max_col=3, values_only=True,
        ):
            identity = str(battle_id or "").strip()
            if (
                not extract_battle_id(identity)
                or not isinstance(count, (int, float))
                or isinstance(count, bool)
            ):
                continue
            counts[identity] = int(count)
    finally:
        workbook.close()
    if not counts:
        return None
    updated_at = int(output.stat().st_mtime)
    _CAPTAIN_LEADERBOARD_CACHE[key] = (signature, dict(counts), updated_at)
    return counts, updated_at


def _matching_captain_record(
    snapshot: tuple[dict[str, int], int] | None,
    normalized_battle_id: str,
) -> tuple[str, int, int, bool, int] | None:
    if snapshot is None:
        return None
    board, updated_at = snapshot
    match = next(
        (
            (candidate, count)
            for candidate, count in board.items()
            if _identity_lookup_key(candidate) == normalized_battle_id
        ),
        None,
    )
    if match is None:
        return None
    battle_id, car_count = match
    rank = _competition_rank(car_count, list(board.values()))
    is_high_captain = car_count >= 10 and _is_top_five_percent(
        car_count, list(board.values()),
    )
    return battle_id, car_count, rank, is_high_captain, updated_at


def _random_pool_catalog(
    message_config: Mapping[str, Any],
    *,
    overrides_path: Path | None = None,
) -> dict[str, tuple[str, Sequence[str]]]:
    catalog = {
        pool_id: (description, _random_pool(
            pool_id, default, overrides_path=overrides_path,
        ))
        for pool_id, (description, default) in STATIC_RANDOM_POOLS.items()
    }
    for pool_id, (description, source_key) in CONFIG_RANDOM_POOLS.items():
        if source_key == PINNED_SCHEDULE_ID:
            row = next(
                (
                    item for item in message_config.get("scheduled", [])
                    if isinstance(item, Mapping) and item.get("id") == source_key
                ),
                None,
            )
            default = list(row.get("intro_pool") or []) if row else []
        else:
            default = list(message_config.get(source_key) or [])
        if not default:
            raise ValueError(f"随机池 {pool_id} 的默认内容不存在")
        catalog[pool_id] = (
            description,
            _random_pool(pool_id, default, overrides_path=overrides_path),
        )
    return catalog


def _random_pool_tree(catalog: Mapping[str, tuple[str, Sequence[str]]]) -> str:
    rows = ["随机池"]
    grouped_ids = [pool_id for _name, pool_ids in RANDOM_POOL_TREE_GROUPS for pool_id in pool_ids]
    if set(grouped_ids) != set(catalog) or len(grouped_ids) != len(set(grouped_ids)):
        raise ValueError("随机池目录分组与随机池定义不一致")
    for group_index, (group_name, pool_ids) in enumerate(RANDOM_POOL_TREE_GROUPS):
        group_last = group_index == len(RANDOM_POOL_TREE_GROUPS) - 1
        rows.append(f"{'└─' if group_last else '├─'}{group_name}")
        continuation = "   " if group_last else "│  "
        for pool_index, pool_id in enumerate(pool_ids):
            description, _messages = catalog[pool_id]
            branch = "└─" if pool_index == len(pool_ids) - 1 else "├─"
            rows.append(f"{continuation}{branch}{pool_id}-{description}")
    rows.extend([
        "",
        "查看：@萌友小鹿机器人 随机池 01",
        "更新：@萌友小鹿机器人 更新随机池 01",
        "下一行起每行填写一条新文案；本次内容会整体替换该池。",
    ])
    return "\n".join(rows)


def _current_announcement(message_config: Mapping[str, Any]) -> str:
    matches = [
        row for row in message_config.get("scheduled", [])
        if isinstance(row, Mapping) and row.get("id") == PINNED_SCHEDULE_ID
    ]
    if len(matches) != 1:
        raise ValueError("当前公告配置不唯一")
    content = str(matches[0].get("content") or "").strip()
    if not content:
        raise ValueError("当前公告为空")
    return content


def _alias_catalog(aliases: AliasTable) -> dict[str, tuple[str, str]]:
    """Return normalized alias -> (display alias, BattleTag), rejecting conflicts."""
    catalog: dict[str, tuple[str, str]] = {}
    for row in aliases.rows:
        for alias in (row.template_id, row.room_nickname_id):
            display = str(alias or "").strip()
            key = normalize_identifier(display)
            if not key:
                continue
            previous = catalog.get(key)
            if previous and normalize_identifier(previous[1]) != normalize_identifier(row.battle_id):
                raise ValueError(
                    f"别名“{display}”已同时对应 {previous[1]} 和 {row.battle_id}，请先修复冲突。"
                )
            catalog.setdefault(key, (display, row.battle_id))
    return catalog


def _exact_battle_id_input(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").strip()
    match = re.fullmatch(r"(.{1,64}?)\s*#\s*(\d{3,12})", normalized)
    if not match or not match.group(1).strip():
        return ""
    return f"{match.group(1).strip()}#{match.group(2)}"


def alias_command_response(
    event: RealtimeEvent,
    *,
    aliases_path: Path = online_points.DEFAULT_ALIASES,
) -> str:
    aliases = load_aliases(aliases_path)
    catalog = _alias_catalog(aliases)
    argument = unicodedata.normalize("NFKC", event.content or "").strip()

    if event.kind == "bot_alias_list":
        if argument and not re.fullmatch(r"\d+", argument):
            return "用法：@萌友小鹿机器人 展示别名 [页数]"
        page = int(argument or "1")
        entries = sorted(
            aliases.rows,
            key=lambda row: (
                normalize_identifier(row.template_id),
                normalize_identifier(row.room_nickname_id),
                normalize_identifier(row.battle_id),
            ),
        )
        pages = max(1, math.ceil(len(entries) / 20))
        if page < 1 or page > pages:
            return f"页数超出范围：共 {pages} 页，每页 20 条。"
        selected = entries[(page - 1) * 20:page * 20]
        rows = [
            f"别名列表（第 {page}/{pages} 页，共 {len(entries)} 条）",
            "模板中ID｜群昵称ID｜战网ID",
        ]
        rows.extend(
            f"{row.template_id or '—'}｜{row.room_nickname_id or '—'}｜{row.battle_id}"
            for row in selected
        )
        if not selected:
            rows.append("暂无别名记录。")
        return "\n".join(rows)

    if event.kind == "bot_alias_delete":
        if not argument:
            return "用法：@萌友小鹿机器人 删除别名 [别名]"
        key = normalize_identifier(argument)
        existing = catalog.get(key)
        if not existing:
            return f"没有找到别名“{argument}”。"
        rows: list[AliasRow] = []
        for row in aliases.rows:
            template_id = "" if normalize_identifier(row.template_id) == key else row.template_id
            room_nickname_id = (
                "" if normalize_identifier(row.room_nickname_id) == key else row.room_nickname_id
            )
            if template_id or room_nickname_id:
                rows.append(AliasRow(template_id, room_nickname_id, row.battle_id))
        write_aliases(aliases_path, AliasTable(tuple(rows)))
        return f"已删除别名“{existing[0]}”（原对应 {existing[1]}）。"

    if event.kind != "bot_alias":
        raise ValueError(f"不支持的别名命令：{event.kind}")
    if not argument:
        return (
            "用法：\n"
            "@萌友小鹿机器人 别名 [别名] [战网ID#数字]\n"
            "@萌友小鹿机器人 别名 [别名]"
        )

    registration = re.fullmatch(r"(.+?)\s+(\S+\s*[#＃]\s*\d+)\s*", argument)
    if registration:
        alias = registration.group(1).strip()
        battle_id = _exact_battle_id_input(registration.group(2))
        if not alias or len(alias) > 80 or not battle_id:
            return "战网ID须为完整的“名字#数字”，别名不能为空。"
        key = normalize_identifier(alias)
        existing = catalog.get(key)
        if existing:
            if normalize_identifier(existing[1]) == normalize_identifier(battle_id):
                return f"别名“{existing[0]}”已对应 {existing[1]}，无需重复登记。"
            return (
                f"登记被拒绝：别名“{existing[0]}”已对应 {existing[1]}，"
                f"不能再对应 {battle_id}。"
            )
        write_aliases(
            aliases_path,
            AliasTable((*aliases.rows, AliasRow(alias, "", battle_id))),
        )
        return f"别名已登记：{alias} → {battle_id}。"

    existing = catalog.get(normalize_identifier(argument))
    if not existing:
        return f"没有找到别名“{argument}”。"
    return f"别名“{existing[0]}”对应：{existing[1]}"


def build_bot_response(
    event: RealtimeEvent,
    state: dict[str, Any],
    connection: sqlite3.Connection,
    *,
    command_room_username: str,
    aliases_path: Path = online_points.DEFAULT_ALIASES,
    online_config: Path = DEFAULT_ONLINE_CONFIG,
    pinned_override_path: Path | None = DEFAULT_PINNED_OVERRIDE,
    rules_path: Path = DEFAULT_RULES_PATH,
    publish_interval_seconds: int = DEFAULT_PUBLISH_INTERVAL_SECONDS,
) -> str:
    """Build a short, exact-identity response from the last completed snapshot."""
    seed = f"{event.room_username}\0{event.message_key}\0{event.kind}"
    if event.kind == "bot_call_people":
        return "需要根据群名联系管理员，小鹿暂时不可以打扰大家喵~"
    if event.kind == "bot_rules":
        if not is_rules_room(event.room_username):
            return "规则功能仅在7群开放。"
        if rules_path.is_file():
            payload = json.loads(rules_path.read_text(encoding="utf-8"))
            if payload.get("room_username") == event.room_username and payload.get("content"):
                return "当前规则：\n\n" + str(payload["content"])
        return "7群尚未设置规则。\n更新方式：\n@萌友小鹿机器人 更新规则\n规则正文"
    if event.kind == "bot_announcement":
        return "当前公告：\n\n" + _current_announcement(
            load_realtime_messages(
                online_config, pinned_override_path=pinned_override_path,
            ),
        )
    if event.kind == "bot_random_pool":
        if event.room_username != command_room_username:
            return "随机池管理仅在0群开放。"
        catalog = _random_pool_catalog(load_realtime_messages(
            online_config, pinned_override_path=pinned_override_path,
        ))
        if not event.content.strip():
            return _random_pool_tree(catalog)
        pool_id = _normalize_random_pool_id(event.content)
        if pool_id not in catalog:
            return "没有这个随机池编号。发送“@萌友小鹿机器人 随机池”查看目录。"
        description, messages = catalog[pool_id]
        lines = [f"随机池 {pool_id}-{description}（{len(messages)}条）"]
        lines.extend(f"{index}. {message}" for index, message in enumerate(messages, 1))
        return "\n".join(lines)
    if event.kind == "bot_help":
        intro = _nonrepeating_pool_choice(
            _random_pool("03", HELP_INTRO_POOL), seed, state, "bot-help-intro",
        )
        return f"{intro}\n\n{_help_menu(privileged=event.room_username == command_room_username, doubles=_room_mode(event.room_username) == 'doubles')}"
    if event.kind == "bot_scold":
        return _nonrepeating_pool_choice(
            _random_pool("16", SCOLD_POOL), seed, state, "bot-scold",
        )
    if event.kind == "bot_random_eight":
        return _random_eight_message(event)
    if event.kind in BOT_CAR_EVENT_KINDS:
        intro, template = _build_car_command_messages(
            event, state, connection, aliases_path=aliases_path,
        )
        return f"{intro}\n\n{template}" if template else intro
    if event.kind not in BOT_QUERY_EVENT_KINDS:
        raise ValueError(f"不支持的机器人查询事件：{event.kind}")

    season = _current_season_for_event(event)
    if season is None:
        return "当前日期不在已配置赛季中。"
    sync_status_lines = _query_sync_status_lines(
        state,
        season,
        query_at=event.created_at,
        publish_interval_seconds=publish_interval_seconds,
    )
    if event.content:
        battle_id = _exact_query_battle_id(event.content)
        argument = unicodedata.normalize("NFKC", event.content).strip()
        if not battle_id and argument.startswith("@"):
            name = argument[1:].strip()
            if name.casefold() in {"所有人", "all"} or "@" in name or not name:
                return _query_usage(event.kind)
            members = connection.execute(
                "select member_username, room_nickname, global_nickname "
                "from group_members where room_username = ? and active = 1",
                (event.room_username,),
            ).fetchall()
            matches = {
                str(member["member_username"]): member
                for member in members
                if unicodedata.normalize("NFKC", str(
                    member["room_nickname"] or member["global_nickname"] or ""
                )).strip() == name
            }
            if len(matches) != 1:
                return "未能唯一确定被@的玩家，请使用完整战网ID#数字查询。"
            username, member = next(iter(matches.items()))
            battle_id, identity_error = _query_battle_id(
                connection,
                RealtimeEvent(
                    event.kind, event.room_username, event.message_key, event.created_at,
                    sender_username=username,
                    sender_room_nickname=str(member["room_nickname"] or ""),
                ),
                aliases_path=aliases_path,
            )
            if not battle_id:
                return "被@的玩家尚未绑定唯一战网ID，请联系管理员核对别名。"
        if not battle_id:
            return _query_usage(event.kind)
        identity_error = ""
    else:
        battle_id, identity_error = _query_battle_id(
            connection, event, aliases_path=aliases_path,
        )
    if not battle_id:
        return identity_error
    normalized = _identity_lookup_key(battle_id)
    doubles = _room_mode(event.room_username) == "doubles"

    if event.kind == "bot_captain":
        captain_snapshot = _load_captain_leaderboard(
            season.name, online_config=online_config,
        )
        if captain_snapshot is None:
            return f"{season.name} 车夫排行榜正在初始化，请稍后再查。"
        captain_record = _matching_captain_record(captain_snapshot, normalized)
        if captain_record is None:
            return "\n".join((
                f"{season.name} 中没有找到 {battle_id} 的开车记录。",
                *sync_status_lines,
            ))
        battle_id, car_count, captain_rank, high_captain, captain_updated_at = captain_record
        intro = _nonrepeating_pool_choice(
            _random_pool("04", QUERY_INTRO_POOL), seed, state, "bot-query-intro",
        )
        season_label = (
            f"{season.name}（仅统计9.4后）"
            if season.name.casefold() == "s3"
            else season.name
        )
        result_rows = [
            f"{season_label}｜{battle_id}",
            f"开车次数：{car_count} 次",
            f"车夫排名：第 {captain_rank} 名",
        ]
        if captain_updated_at > 0:
            updated = datetime.fromtimestamp(captain_updated_at, online_points.TIMEZONE)
            result_rows.append(f"数据截至：{updated:%m-%d %H:%M}")
        result_rows.extend(sync_status_lines)
        if high_captain:
            result_rows.extend([
                "",
                _nonrepeating_pool_choice(
                    _random_pool("08", HIGH_CAPTAIN_EASTER_EGG_POOL),
                    seed,
                    state,
                    "bot-high-captain-easter-egg",
                ),
            ])
        return f"{intro}\n\n" + "\n".join(result_rows)

    leaderboard_key = f"doubles:{season.name}" if doubles else season.name
    leaderboard = _validated_leaderboard(state, leaderboard_key)
    if leaderboard is None:
        return f"{season.name} 排行榜正在初始化，请稍后再查。"
    match = next(
        (
            (candidate, totals)
            for candidate, totals in leaderboard.items()
            if _identity_lookup_key(candidate) == normalized
        ),
        None,
    )
    if match is None:
        # In doubles a player who has not yet scored is still a valid target
        # for the encouragement command.  Treat it as zero recorded games
        # instead of reporting an identity/lookup error.
        if doubles and event.kind == "bot_praise":
            return _nonrepeating_pool_choice(
                _random_pool("15", PRAISE_LOW_GAMES_POOL),
                seed,
                state,
                "bot-praise-low-games",
            )
        return "\n".join((
            f"{season.name} 中没有找到 {battle_id} 的积分记录。",
            *sync_status_lines,
        ))
    battle_id, totals = match
    points = totals["points"]
    games = totals["games"]
    actual_games = totals["average_games"]
    average = (
        totals["average_points"] / actual_games
        if actual_games > 0
        else 0.0
    )
    points_rank = _competition_rank(points, [row["points"] for row in leaderboard.values()])
    games_rank = _competition_rank(games, [row["games"] for row in leaderboard.values()])

    participating = [row for row in leaderboard.values() if row["average_games"] > 0]
    high_points = actual_games > 0 and _is_top_five_percent(
        points, [row["points"] for row in participating],
    )
    eligible_averages = [
        row["average_points"] / row["average_games"]
        for row in leaderboard.values()
        if row["average_games"] > 10
    ]
    high_average = actual_games > 10 and _is_top_five_percent(
        average, eligible_averages,
    )
    captain_record = None
    if event.kind in {"bot_summary", "bot_praise"}:
        captain_record = _matching_captain_record(
            _load_captain_leaderboard(season.name, online_config=online_config),
            normalized,
        )
    high_captain = bool(captain_record and captain_record[3])

    if event.kind == "bot_praise":
        high_categories: list[tuple[str, Sequence[str]]] = []
        if high_average:
            high_categories.append(("high-average", _random_pool("10", PRAISE_HIGH_AVERAGE_POOL)))
        if high_points:
            high_categories.append(("high-points", _random_pool("11", PRAISE_HIGH_POINTS_POOL)))
        if high_captain:
            high_categories.append(("high-captain", _random_pool("12", PRAISE_HIGH_CAPTAIN_POOL)))
        if len(high_categories) == 3:
            praise_id, praise_pool = "triple", _random_pool("14", PRAISE_TRIPLE_POOL)
        elif len(high_categories) == 2:
            praise_id, praise_pool = "double", _random_pool("13", PRAISE_DOUBLE_POOL)
        elif len(high_categories) == 1:
            praise_id, praise_pool = high_categories[0]
        elif actual_games < 10:
            praise_id, praise_pool = "low-games", _random_pool("15", PRAISE_LOW_GAMES_POOL)
        else:
            praise_id, praise_pool = "general", _random_pool("09", PRAISE_GENERAL_POOL)
        return _nonrepeating_pool_choice(
            praise_pool,
            seed,
            state,
            f"bot-praise-{praise_id}",
        )

    intro = _nonrepeating_pool_choice(
        _random_pool("04", QUERY_INTRO_POOL), seed, state, "bot-query-intro",
    )

    if event.kind == "bot_points":
        result_rows = [f"{season.name}｜{battle_id}", f"已有积分：{points} 分"]
    elif event.kind == "bot_games":
        result_rows = [f"{season.name}｜{battle_id}", f"本赛季场次：{games} 场"]
    else:
        result_rows = [
            f"{season.name}｜{battle_id}",
            f"积分：{points} 分",
            f"积分排名：第 {points_rank} 名",
            f"场次：{games} 场",
            f"场次排名：第 {games_rank} 名",
            f"场均分：{average:.2f}",
            *_query_performance_lines(totals),
        ]
        if captain_record is not None and captain_record[1] > 0:
            captain_text = f"开车次数：{captain_record[1]} 次"
            if season.name.casefold() == "s3":
                captain_text += "（仅统计9.4后）"
            result_rows.append(captain_text)

    published_at = int(state.get("last_published_at") or 0)
    if published_at > 0:
        updated = datetime.fromtimestamp(published_at, online_points.TIMEZONE)
        result_rows.append(f"数据截至：{updated:%m-%d %H:%M}")
    result_rows.extend(sync_status_lines)

    easter_egg_options: list[tuple[str, Sequence[str]]] = []
    if high_points:
        easter_egg_options.append(("high-points", _random_pool("07", HIGH_POINTS_EASTER_EGG_POOL)))
    if high_average:
        easter_egg_options.append(("high-average", _random_pool("05", HIGH_AVERAGE_EASTER_EGG_POOL)))
    if event.kind == "bot_summary" and high_captain:
        easter_egg_options.append(("high-captain", _random_pool("08", HIGH_CAPTAIN_EASTER_EGG_POOL)))
    if 0 < actual_games < 10:
        easter_egg_options.append(("low-games", _random_pool("06", LOW_GAMES_EASTER_EGG_POOL)))
    body = "\n".join(result_rows)
    if easter_egg_options:
        selected_id = _nonrepeating_pool_choice(
            tuple(option_id for option_id, _pool in easter_egg_options),
            f"{seed}\0easter-egg-category",
            state,
            "bot-query-easter-egg-category",
        )
        selected_pool = next(
            pool for option_id, pool in easter_egg_options if option_id == selected_id
        )
        body += "\n\n" + _nonrepeating_pool_choice(
            selected_pool,
            seed,
            state,
            f"bot-{selected_id}-easter-egg",
        )
    return f"{intro}\n\n{body}"


async def handle_bot_query(
    event: RealtimeEvent,
    command_room_username: str,
    state: dict[str, Any],
    state_path: Path,
    *,
    database: Path,
    online_config: Path = DEFAULT_ONLINE_CONFIG,
    call: Any = mcp_call,
    response_override: str = "",
    publish_interval_seconds: int = DEFAULT_PUBLISH_INTERVAL_SECONDS,
    aliases_path: Path = online_points.DEFAULT_ALIASES,
) -> str:
    text = str(response_override or "").strip()
    template = ""
    if not text:
        if event.kind in {"bot_alias", "bot_alias_list", "bot_alias_delete"}:
            if event.room_username != command_room_username:
                text = "别名管理仅在0群开放。"
            else:
                try:
                    if event.kind in {"bot_alias", "bot_alias_delete"}:
                        with publishing_lock():
                            text = alias_command_response(event, aliases_path=aliases_path)
                    else:
                        text = alias_command_response(event, aliases_path=aliases_path)
                except RuntimeError as error:
                    text = f"别名表正在被统计任务使用，请稍后重试。（{error}）"
                except ValueError as error:
                    text = str(error)
        else:
            connection = connect_database(database)
            try:
                if event.kind in BOT_CAR_EVENT_KINDS:
                    text, template = _build_car_command_messages(
                        event, state, connection, aliases_path=aliases_path,
                    )
                else:
                    text = build_bot_response(
                        event,
                        state,
                        connection,
                        command_room_username=command_room_username,
                        aliases_path=aliases_path,
                        online_config=online_config,
                        publish_interval_seconds=publish_interval_seconds,
                    )
            finally:
                connection.close()
    if template:
        intro_status = await _send_text_attempt(
            event.room_username,
            text,
            _feedback_key(f"bot-command:{event.kind}:intro", event),
            state,
            state_path,
            database=database,
            call=call,
            at_user_name=event.sender_mention_name,
        )
        template_status = await _send_text_attempt(
            event.room_username,
            template,
            _feedback_key(f"bot-command:{event.kind}:template", event),
            state,
            state_path,
            database=database,
            call=call,
        )
        return f"{intro_status},{template_status}"
    return await _send_text_attempt(
        event.room_username,
        text,
        _feedback_key(f"bot-command:{event.kind}", event),
        state,
        state_path,
        database=database,
        call=call,
        at_user_name=event.sender_mention_name,
    )


def _room_source_label(room_username: str, room_rows: Sequence[RoomRow]) -> str:
    match = next((row for row in room_rows if row.room_username == room_username), None)
    return match.label if match else room_username


def _feedback_text_digest(text: str) -> str:
    """Hash collector text, allowing native relay formatting whitespace."""
    normalized = str(text).replace("\r\n", "\n").replace("\r", "\n")
    if parse_native_relay_template(normalized) is not None:
        # WeChat renders the native card with spaces after its numbered entry
        # and may collapse empty lines from the submitted editor template.
        normalized = "".join(normalized.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _feedback_text_digests(text: str, at_user_name: str = "") -> set[str]:
    """Return every exact mirror form expected from a native @ send.

    WeChat commonly records a native mention as ``@昵称\u2005正文``.  Depending on
    the client/database path it can instead use an ordinary space or omit the
    textual prefix entirely.  Keep exact hashes rather than doing a suffix
    match, so another short canned reply cannot confirm a misrouted send.
    """
    digests = {_feedback_text_digest(text)}
    name = str(at_user_name or "").strip()
    if not name:
        return digests
    for separator in ("", " ", "\u00a0", "\u2005", "\u2009", "\u3000", "\n"):
        digests.add(_feedback_text_digest(f"@{name}{separator}{text}"))
    return digests


def _collector_message_watermark(database: Path | None) -> int | None:
    """Capture the last mirrored message before asking RPA to send text.

    It is only an optional safety watermark: unit tests and non-native callers
    do not have a live collector database, while the production service does.
    """
    if database is None:
        return None
    connection = connect_database(database)
    try:
        return int(connection.execute("select coalesce(max(rowid), 0) from messages").fetchone()[0])
    finally:
        connection.close()


async def _preflight_stable_room_search(
    recipient: str,
    resolved: Mapping[str, Any],
    *,
    call: Any,
) -> None:
    """Prove the shortened room search term maps to exactly this room.

    Native RPA has to search by a visible name, while the MCP contact lookup
    returns a stable internal room ID.  Group titles can have a mutable suffix
    after ``|``; before native RPA strips that suffix, reject a search term that
    would match more than the intended chatroom.
    """
    display_name = str(resolved.get("display_name") or resolved.get("target") or "").strip()
    search_target = native_session_search_target(display_name)
    if not display_name or search_target == display_name:
        return
    # WeChat 4.1.13 stores group remarks only in the desktop UI. The legacy
    # contact database cannot search them, so database preflight would reject
    # a valid unique remark. RPA still fails closed by OCR-verifying the chat
    # header after selecting the search result.
    if native_session_uses_ui_remark(display_name):
        return
    searched = await call(
        "search_contacts",
        {"query": search_target, "limit": 100, "include_chatrooms": True},
    )
    if searched.get("status") != "ok" or len(searched.get("contacts") or []) >= 100:
        raise RuntimeError("实时消息稳定群名预检不可用")
    candidates = {
        str(row.get("username") or "")
        for row in searched.get("contacts") or []
        if row.get("is_chatroom") is True
        and native_session_search_target(
            str(row.get("display_name") or row.get("username") or "")
        ) == search_target
    }
    if candidates != {recipient}:
        raise RuntimeError("实时消息稳定群名预检不唯一")


def verify_feedback_deliveries(
    connection: sqlite3.Connection,
    state: dict[str, Any],
    state_path: Path,
    *,
    now: int | None = None,
    rpa_queue_empty: bool | None = None,
) -> list[dict[str, Any]]:
    """Reconcile RPA's optimistic success signal with collector evidence.

    RPA can report a completed action even when a failed chat search leaves the
    previous conversation selected. Text and native relay sends are confirmed
    from mirrored content and room IDs. After 40 seconds, a text retry becomes
    eligible only when RPA and collector processing are proven idle. Native
    relay submissions can commit before the editor closes, so missing evidence
    only produces an alert.
    """
    now = int(time.time()) if now is None else int(now)
    deliveries = state.setdefault("feedback_delivery", {})
    attempts = state.setdefault("feedback_attempts", {})
    pending: list[tuple[str, Mapping[str, Any]]] = []
    for key, value in deliveries.items():
        if not isinstance(value, Mapping) or value.get("status") not in {"pending", "unverified"}:
            continue
        attempted_at = int(value.get("completed_at") or value.get("attempted_at") or 0)
        if (
            value.get("status") == "unverified"
            and now - attempted_at > FEEDBACK_DELIVERY_LATE_VERIFY_SECONDS
        ):
            # Bound late reconciliation so old alerts never force every poll
            # to scan the collector from a historical message watermark.
            continue
        digest = str(value.get("text_digest") or "")
        queue_check_after = int(value.get("queue_check_after") or 0)
        if (
            attempted_at > 0
            and digest
            and now >= queue_check_after
            and now - attempted_at >= FEEDBACK_DELIVERY_VERIFY_DELAY_SECONDS
        ):
            pending.append((str(key), value))
    if not pending:
        return []

    watermarks = [
        int(value.get("message_rowid"))
        for _key, value in pending
        if isinstance(value.get("message_rowid"), int) and int(value["message_rowid"]) >= 0
    ]
    minimum_rowid = min(watermarks) if watermarks else 0
    columns = _table_columns(connection, "messages")
    # A collector upgrade adds this field before the service restarts.  On an
    # older mirror, fail safe as unverified instead of crashing the realtime
    # loop or treating arbitrary matching text as an outgoing bot message.
    self_column = "is_self_sent" if "is_self_sent" in columns else "0"
    time_column = "created_at" if "created_at" in columns else "null"
    rows = connection.execute(
        f"""
        select rowid, room_username, local_type, content, raw_content,
               {self_column} as is_self_sent, {time_column} as created_at
        from messages
        where rowid > ? and local_type in (1, 2, ?)
        order by rowid
        """,
        (minimum_rowid, NATIVE_RELAY_LOCAL_TYPE),
    ).fetchall()
    by_digest: dict[str, set[tuple[int, str, int | None, int]]] = defaultdict(set)
    for row in rows:
        if not bool(row["is_self_sent"]):
            continue
        for content in (str(row["content"] or ""), str(row["raw_content"] or "")):
            if content:
                by_digest[_feedback_text_digest(content)].add((
                    int(row["rowid"]), str(row["room_username"]), row["created_at"],
                    int(row["local_type"]),
                ))

    anomalies: list[dict[str, Any]] = []
    changed = False
    for key, value in pending:
        attempted_at = int(value.get("completed_at") or value["attempted_at"])
        sent_after = int(value.get("attempted_at") or attempted_at)
        watermark = int(value.get("message_rowid") or 0)
        is_native_relay = (
            value.get("message_kind") == "原生接龙"
            or parse_native_relay_template(str(value.get("message") or "")) is not None
        )
        expected = str(value.get("recipient") or "")
        expected_display = str(value.get("recipient_display") or expected)
        expected_label = (
            f"{expected_display}（{expected}）"
            if expected_display and expected_display != expected
            else expected
        )
        message_summary = _safe_notice_source(
            value.get("message_preview") or value.get("message") or "",
            limit=320,
        )
        accepted_digests = {str(value.get("text_digest") or "")}
        if is_native_relay:
            # Older pending records hashed the editor's original whitespace.
            accepted_digests.add(_feedback_text_digest(str(value.get("message") or "")))
        extra_digests = value.get("accepted_text_digests")
        if isinstance(extra_digests, list):
            accepted_digests.update(
                str(digest) for digest in extra_digests if isinstance(digest, str) and digest
            )
        observed = sorted({
            room
            for digest in accepted_digests
            for rowid, room, created_at, local_type in by_digest.get(digest, set())
            if rowid > watermark
            # Native timestamps may trail the host clock by a few seconds.
            # Keep the rowid watermark and reject genuinely old backfills.
            and (
                created_at is None
                or int(created_at) >= sent_after - FEEDBACK_DELIVERY_CLOCK_SKEW_SECONDS
            )
            and (not is_native_relay or local_type == NATIVE_RELAY_LOCAL_TYPE)
        })
        if expected in observed:
            deliveries[key] = {**value, "status": "confirmed", "verified_at": now, "observed_rooms": observed}
            changed = True
            continue
        if observed:
            deliveries[key] = {**value, "status": "misrouted", "verified_at": now, "observed_rooms": observed}
            if key in attempts:
                attempts[key]["status"] = "misrouted"
            if value.get("status") != "unverified":
                anomalies.append({
                    "type": "实时回复落点错误",
                    "location": f"{expected_display} / 回执 {key[:12]}",
                    "detail": (
                        f"目标群：{expected_label}\n"
                        f"消息内容：{message_summary}\n"
                        f"实际采集于：{'、'.join(observed)}。落点错误不自动重发，请人工核对。"
                    ),
                })
            changed = True
        elif value.get("status") == "unverified":
            # Collector decoding can lag well beyond the delivery deadline.
            # Reconcile late evidence after one alert, without another resend.
            continue
        elif now - attempted_at >= FEEDBACK_DELIVERY_VERIFY_TIMEOUT_SECONDS:
            if rpa_queue_empty is False:
                deliveries[key] = {
                    **value,
                    "queue_check_after": now + FEEDBACK_QUEUE_RECHECK_SECONDS,
                }
                changed = True
                continue
            retry_count = int(value.get("retry_count") or 0)
            queue_known = rpa_queue_empty is not None
            retry_ready = (
                not is_native_relay
                and queue_known
                and rpa_queue_empty
                and retry_count == 0
                and bool(str(value.get("message") or ""))
            )
            status = "retry_ready" if retry_ready else "unverified"
            deliveries[key] = {
                **value,
                "status": status,
                "verified_at": now,
                "observed_rooms": [],
                "rpa_queue_empty": rpa_queue_empty,
            }
            if key in attempts:
                attempts[key]["status"] = status
            if retry_ready:
                outcome = "发送与采集任务均已完成；已向 0 群告警，随后将只重发 1 次。"
            elif is_native_relay:
                outcome = "原生接龙可能已经提交；未采集到卡片，停止自动重发，请人工核对。"
            elif retry_count >= 1:
                outcome = "这已经是唯一一次重发，仍未采集到；停止重发，请人工核对。"
            elif not queue_known:
                outcome = "无法核实 RPA 发送队列状态；为避免重复消息，不自动重发。"
            else:
                outcome = "缺少可重发的原始正文；不自动重发。"
            anomalies.append({
                "type": "实时回复未核实",
                "location": f"{expected_display} / 回执 {key[:12]}",
                "detail": (
                    f"目标群：{expected_label}\n"
                    f"消息内容：{message_summary}\n"
                    f"{'发送完成' if value.get('completed_at') else '发送请求提交'}后 "
                    f"{FEEDBACK_DELIVERY_VERIFY_TIMEOUT_SECONDS} 秒内未采集到。{outcome}"
                ),
                "_delivery_key": key,
                "_retry": "1" if retry_ready else "0",
            })
            changed = True
    if changed:
        state["feedback_delivery"] = dict(sorted(
            deliveries.items(),
            key=lambda item: int(item[1].get("attempted_at") or 0),
            reverse=True,
        )[:FEEDBACK_HISTORY_LIMIT])
        write_json(state_path, state)
    return anomalies


def _feedback_queue_probe_due(
    state: Mapping[str, Any],
    *,
    now: int | None = None,
) -> bool:
    """Return whether an overdue text receipt needs one live queue check."""
    now = int(time.time()) if now is None else int(now)
    deliveries = state.get("feedback_delivery")
    if not isinstance(deliveries, Mapping):
        return False
    for value in deliveries.values():
        if not isinstance(value, Mapping) or value.get("status") != "pending":
            continue
        completed_at = int(value.get("completed_at") or value.get("attempted_at") or 0)
        queue_check_after = int(value.get("queue_check_after") or 0)
        if (
            completed_at > 0
            and now >= queue_check_after
            and now - completed_at >= FEEDBACK_DELIVERY_VERIFY_TIMEOUT_SECONDS
        ):
            return True
    return False


def _request_rpa_recovery(path: Path = RPA_RECOVERY_REQUEST) -> None:
    """Signal one UI cleanup after collector proof of a failed delivery."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(str(int(time.time())), encoding="ascii")
    os.replace(temporary, path)


async def _rpa_queue_empty(*, call: Any = mcp_call) -> bool | None:
    """Prove that both sending and collector work have drained.

    Queue.empty() excludes work already taken by a worker. The native adapter
    exposes Queue.unfinished_tasks for RPA and incoming messages, including
    actions being executed and incoming messages awaiting session dispatch.
    Processor.pending_messages also covers per-session and submitted async
    plugin work. A send cannot be retried while its receipt may still arrive.
    """
    status = await call("get_runtime_status", {})
    queues = status.get("queues")
    queues = queues if isinstance(queues, Mapping) else {}
    idle: list[bool | None] = []
    for name in ("rpa_task_queue", "message_queue"):
        queue = queues.get(name)
        queue = queue if isinstance(queue, Mapping) else {}
        unfinished = queue.get("unfinished")
        if type(unfinished) is not int or unfinished < 0:
            idle.append(None)
            continue
        empty = queue.get("empty")
        size = queue.get("size")
        valid_size = type(size) is int and size >= 0
        if unfinished or empty is False or (valid_size and size > 0):
            idle.append(False)
        elif empty is True or (valid_size and size == 0):
            idle.append(True)
        else:
            idle.append(None)
    services = status.get("services")
    services = services if isinstance(services, Mapping) else {}
    processor = services.get("processor")
    processor = processor if isinstance(processor, Mapping) else {}
    pending = processor.get("pending_messages")
    running = processor.get("is_running")
    if running is False:
        idle.append(False)
    elif running is not True:
        idle.append(None)
    else:
        idle.append(pending == 0 if type(pending) is int and pending >= 0 else None)
    if False in idle:
        return False
    return None if None in idle else True


async def _retry_unverified_feedback(
    anomalies: Sequence[Mapping[str, Any]],
    state: dict[str, Any],
    state_path: Path,
    *,
    database: Path | None = None,
    call: Any = mcp_call,
) -> list[str]:
    """Retry each explicitly eligible delivery once after its insider alert."""
    statuses: list[str] = []
    deliveries = state.setdefault("feedback_delivery", {})
    for anomaly in anomalies:
        if anomaly.get("_retry") != "1":
            continue
        original_key = str(anomaly.get("_delivery_key") or "")
        original = deliveries.get(original_key)
        if not original_key or not isinstance(original, Mapping):
            continue
        if original.get("status") != "retry_ready":
            continue
        message = str(original.get("message") or "")
        recipient = str(original.get("recipient") or "")
        if not message or not recipient:
            continue
        retry_key = hashlib.sha256(f"delivery-retry-1\0{original_key}".encode()).hexdigest()
        try:
            status = await _send_text_attempt(
                recipient,
                message,
                retry_key,
                state,
                state_path,
                database=database,
                call=call,
                at_user_name=str(original.get("at_user_name") or ""),
                retry_count=1,
                retry_of=original_key,
                resume_after_restart=bool(original.get("resume_after_restart")),
                delivery_kind=str(original.get("delivery_kind") or "interactive"),
            )
        except Exception as error:
            current_deliveries = state.setdefault("feedback_delivery", {})
            current_original = current_deliveries.get(original_key, original)
            current_deliveries[original_key] = {
                **current_original,
                "status": "retry_failed",
                "retry_attempt_key": retry_key,
                "retry_failed_at": int(time.time()),
                "retry_error": type(error).__name__,
            }
            write_json(state_path, state)
            statuses.append(f"{original_key[:12]}:failed:{type(error).__name__}")
            continue
        current_deliveries = state.setdefault("feedback_delivery", {})
        current_original = current_deliveries.get(original_key, original)
        current_deliveries[original_key] = {
            **current_original,
            "status": "retried",
            "retry_attempt_key": retry_key,
            "retried_at": int(time.time()),
        }
        write_json(state_path, state)
        statuses.append(f"{original_key[:12]}:{status}")
    return statuses


async def _send_text_attempt(
    recipient: str,
    text: str,
    attempt_key: str,
    state: dict[str, Any],
    state_path: Path,
    *,
    database: Path | None = None,
    call: Any = mcp_call,
    at_user_name: str = "",
    retry_count: int = 0,
    retry_of: str = "",
    resume_after_restart: bool = False,
    delivery_kind: str = "interactive",
) -> str:
    attempts = state["feedback_attempts"]
    if attempt_key in attempts:
        return f"already-attempted:{attempts[attempt_key]['status']}"
    message = text[:1800]
    at_user_name = str(at_user_name or "").strip()
    args = {"recipient_name": recipient, "message": message, "wait_seconds": 30}
    if at_user_name:
        args["at_user_name"] = at_user_name
    preview = await call("send_text_msg", {**args, "dry_run": True})
    resolved = preview.get("resolved") or {}
    if (
        preview.get("status") != "dry_run"
        or resolved.get("username") != recipient
        or resolved.get("is_chatroom") is not True
    ):
        raise RuntimeError("实时消息发送预检目标不一致")
    await _preflight_stable_room_search(recipient, resolved, call=call)
    watermark = _collector_message_watermark(database)
    attempted_at = int(time.time())
    recipient_display = str(
        resolved.get("display_name") or resolved.get("target") or recipient
    )
    is_native_relay = parse_native_relay_template(message) is not None
    attempts[attempt_key] = {
        "status": "uncertain",
        "recipient": recipient,
        "recipient_display": recipient_display,
        "attempted_at": attempted_at,
        "retry_count": int(retry_count),
        "retry_of": str(retry_of or ""),
        "resume_after_restart": bool(resume_after_restart),
        "delivery_kind": str(delivery_kind or "interactive"),
    }
    delivery = {
        "status": "pending",
        "recipient": recipient,
        "recipient_display": recipient_display,
        "attempted_at": attempted_at,
        "message_rowid": watermark,
        "text_digest": _feedback_text_digest(message),
        "accepted_text_digests": sorted(_feedback_text_digests(message, at_user_name)),
        "at_user_name": at_user_name,
        "message": message,
        "message_preview": _safe_notice_source(message, limit=320),
        "message_kind": "原生接龙" if is_native_relay else "文本",
        "retry_count": int(retry_count),
        "retry_of": str(retry_of or ""),
        "resume_after_restart": bool(resume_after_restart),
        "delivery_kind": str(delivery_kind or "interactive"),
        "dispatch_status": "dispatching",
        "dispatch_completed": False,
    }
    # Every send needs collector verification even when RPA times out or
    # rejects it. Persist before dispatch, while resume_after_restart still
    # limits recovery across service restarts to score results.
    state.setdefault("feedback_delivery", {})[attempt_key] = delivery
    write_json(state_path, state)
    try:
        result = await call("send_text_msg", {**args, "dry_run": False})
        delivery["dispatch_status"] = str(result.get("status") or "unknown")
        delivery["dispatch_completed"] = bool(result.get("completed"))
        delivery["dispatch_ok"] = bool((result.get("result") or {}).get("ok"))
        if not (
            result.get("status") == "executed"
            and delivery["dispatch_completed"]
            and delivery["dispatch_ok"]
        ):
            raise RuntimeError("实时消息未得到明确成功回执")
    except Exception as error:
        if delivery["dispatch_status"] == "dispatching":
            delivery["dispatch_status"] = "error"
        delivery["dispatch_error"] = type(error).__name__
        delivery["dispatch_failed_at"] = int(time.time())
        write_json(state_path, state)
        raise
    completed_at = int(time.time())
    offline_native_ack = is_native_relay and database is None
    attempts[attempt_key]["status"] = "sent"
    attempts[attempt_key]["completed_at"] = completed_at
    state.setdefault("feedback_delivery", {})[attempt_key] = {
        **delivery,
        # Production verifies native card content and room IDs in the collector.
        # Retain the UI-only acknowledgement for offline callers without a DB.
        "status": "confirmed_native" if offline_native_ack else "pending",
        "completed_at": completed_at,
        "dispatch_status": str(result.get("status") or ""),
        "dispatch_completed": bool(result.get("completed")),
        **({"verified_at": completed_at} if offline_native_ack else {}),
    }
    if len(attempts) > FEEDBACK_HISTORY_LIMIT:
        state["feedback_attempts"] = dict(sorted(
            attempts.items(),
            key=lambda item: int(item[1].get("attempted_at") or 0),
            reverse=True,
        )[:FEEDBACK_HISTORY_LIMIT])
    if len(state["feedback_delivery"]) > FEEDBACK_HISTORY_LIMIT:
        state["feedback_delivery"] = dict(sorted(
            state["feedback_delivery"].items(),
            key=lambda item: int(item[1].get("attempted_at") or 0),
            reverse=True,
        )[:FEEDBACK_HISTORY_LIMIT])
    write_json(state_path, state)
    return "sent"


async def _send_configured_text(
    text: str,
    base_key: str,
    destination: str,
    *,
    source_room: str,
    room_rows: Sequence[RoomRow],
    notice_settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
    call: Any = mcp_call,
    database: Path | None = None,
    at_user_name: str = "",
    resume_after_restart: bool = False,
    delivery_kind: str = "interactive",
) -> list[str]:
    if destination == "notice_room":
        recipient, is_chatroom = notification_target(notice_settings)
        if not is_chatroom:
            raise ValueError("实时测试消息只能发送到固定通知群")
        recipients = [(recipient, True)]
    elif destination == "recall_notice":
        recipient, is_chatroom = notification_target(notice_settings)
        if not is_chatroom:
            raise ValueError("撤回提示只能发送到固定通知群")
        recipients = [(recipient, "recall")]
    elif destination == "recall_source_and_notice":
        if not source_room:
            raise ValueError("撤回提示缺少源群 ID")
        recipient, is_chatroom = notification_target(notice_settings)
        if not is_chatroom:
            raise ValueError("撤回提示要求固定通知群")
        # If the source already is the insider group, one source-room message
        # is sufficient; sending a second mirrored copy there is just noise.
        recipients = (
            [(source_room, False)]
            if recipient == source_room
            else [(source_room, False), (recipient, "recall")]
        )
    elif destination == "source_room":
        if not source_room:
            raise ValueError("源群反馈缺少群 ID")
        recipients = [(source_room, False)]
    elif destination == "source_and_notice":
        if not source_room:
            raise ValueError("源群反馈缺少群 ID")
        recipient, is_chatroom = notification_target(notice_settings)
        if not is_chatroom:
            raise ValueError("内幕群副本要求固定通知群")
        recipients = [(source_room, False), (recipient, True)]
    elif destination == "preview_and_notice":
        if not source_room:
            raise ValueError("正式群发送预览缺少源群 ID")
        recipient, is_chatroom = notification_target(notice_settings)
        if not is_chatroom:
            raise ValueError("正式群发送预览要求固定通知群")
        recipients = [(recipient, "preview")]
    elif destination == "managed_rooms":
        recipients = [(row.room_username, False) for row in room_rows]
    else:
        raise ValueError(f"不支持的实时消息目标：{destination}")
    statuses = []
    for recipient, annotation in dict.fromkeys(recipients):
        rendered_text = text
        if annotation is True:
            source_label = _room_source_label(source_room, room_rows) if source_room else "定时任务"
            rendered_text = f"【来源：{source_label}】\n{text}"
        elif annotation == "recall":
            source_label = _room_source_label(source_room, room_rows)
            rendered_text = f"【{source_label}有撤回】\n{text}"
        elif annotation == "preview":
            source_label = _room_source_label(source_room, room_rows)
            rendered_text = f"【正式群发送预览：{source_label}】\n{text}"
        key = hashlib.sha256(f"{base_key}\0{recipient}".encode()).hexdigest()
        statuses.append(await _send_text_attempt(
            recipient, rendered_text, key, state, state_path,
            database=database,
            call=call,
            at_user_name=(
                at_user_name
                if annotation is False and recipient == source_room
                else ""
            ),
            resume_after_restart=resume_after_restart,
            delivery_kind=delivery_kind,
        ))
    return statuses


async def handle_rules_update(
    event: RealtimeEvent,
    state: dict[str, Any],
    state_path: Path,
    *,
    rules_path: Path = DEFAULT_RULES_PATH,
    call: Any = mcp_call,
    database: Path | None = None,
) -> str:
    if not is_rules_room(event.room_username):
        raise RuntimeError("更新规则命令只能来自7群")
    body = event.content.strip()
    if not body or len(body) > 1600:
        confirmation = (
            "规则内容须为 1..1600 个字符。\n用法：\n"
            "@萌友小鹿机器人 更新规则\n规则正文"
        )
    else:
        write_json(rules_path, {
            "room_username": event.room_username,
            "content": body,
            "updated_at": datetime.now(online_points.TIMEZONE).isoformat(),
        })
        confirmation = f"7群规则已更新，共 {len(body)} 个字符。"
    return await _send_text_attempt(
        event.room_username,
        confirmation,
        _feedback_key("update-rules", event),
        state,
        state_path,
        database=database,
        call=call,
    )


async def handle_pinned_update(
    event: RealtimeEvent,
    online_config: Path,
    notice_settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
    *,
    call: Any = mcp_call,
    database: Path | None = None,
) -> dict[str, Any]:
    recipient, is_chatroom = notification_target(notice_settings)
    if not is_chatroom or event.room_username != recipient:
        raise RuntimeError("更新公告命令只能来自固定内幕群")
    message_config = update_pinned_content(online_config, event.content)
    confirmation = f"公告已更新，共 {len(event.content)} 个字符。"
    await _send_text_attempt(
        recipient,
        confirmation,
        _feedback_key("update-pinned", event),
        state,
        state_path,
        database=database,
        call=call,
    )
    return message_config


async def handle_random_pool_update(
    event: RealtimeEvent,
    notice_settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
    *,
    overrides_path: Path | None = None,
    call: Any = mcp_call,
    database: Path | None = None,
) -> str:
    recipient, is_chatroom = notification_target(notice_settings)
    if not is_chatroom or event.room_username != recipient:
        raise RuntimeError("更新随机池命令只能来自固定内幕群")
    pool_id, separator, body = event.content.partition("\n")
    messages = tuple(line.strip() for line in body.splitlines() if line.strip())
    if not separator or not messages:
        text = (
            "用法：\n@萌友小鹿机器人 更新随机池 01\n"
            "第一条新文案\n第二条新文案\n\n"
            "下一行起每行一条，本次内容会整体替换该随机池。"
        )
    else:
        try:
            values = update_random_pool(pool_id, messages, path=overrides_path)
        except ValueError as error:
            text = str(error)
        else:
            normalized_id = _normalize_random_pool_id(pool_id)
            description = (
                STATIC_RANDOM_POOLS.get(normalized_id)
                or CONFIG_RANDOM_POOLS.get(normalized_id)
            )[0]
            text = f"随机池 {normalized_id}-{description} 已更新，共 {len(values)} 条。"
    return await _send_text_attempt(
        recipient,
        text,
        _feedback_key("update-random-pool", event),
        state,
        state_path,
        database=database,
        call=call,
        at_user_name=event.sender_mention_name,
    )


SCORE_INVALIDATION_COLUMNS = ("群ID", "消息ID", "作废", "作废时间", "操作消息ID")


def record_score_invalidation(
    room_username: str,
    message_key: str,
    command_message_key: str,
    *,
    path: Path = SCORE_INVALIDATIONS,
) -> bool:
    """Persist one exact invalidation; return ``False`` when already present."""
    room_username = room_username.strip()
    message_key = message_key.strip().removeprefix("msg-")
    command_message_key = command_message_key.strip().removeprefix("msg-")
    if not room_username or not message_key:
        raise ValueError("作废记录缺少群ID或消息ID")
    rows: list[dict[str, str]] = []
    if path.is_file():
        reader = csv.DictReader(io.StringIO(read_csv_text(path)))
        if not {"群ID", "消息ID", "作废"}.issubset(reader.fieldnames or []):
            raise ValueError("报分消息作废表必须包含 群ID、消息ID、作废")
        for source in reader:
            rows.append({column: str(source.get(column) or "") for column in SCORE_INVALIDATION_COLUMNS})
    existing = {
        (str(row["群ID"]).strip(), str(row["消息ID"]).strip().removeprefix("msg-"))
        for row in rows
        if str(row["作废"]).strip().casefold() in {"是", "作废", "确认", "true", "1"}
    }
    if (room_username, message_key) in existing:
        return False
    rows.append({
        "群ID": room_username,
        "消息ID": f"msg-{message_key}",
        "作废": "是",
        "作废时间": datetime.now(online_points.TIMEZONE).isoformat(timespec="seconds"),
        "操作消息ID": f"msg-{command_message_key}" if command_message_key else "",
    })
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SCORE_INVALIDATION_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)
    return True


async def handle_manual_void(
    event: RealtimeEvent,
    state: dict[str, Any],
    state_path: Path,
    *,
    database: Path,
    invalidations_path: Path = SCORE_INVALIDATIONS,
    call: Any = mcp_call,
    send_ack: bool = True,
) -> RealtimeEvent:
    record_score_invalidation(
        event.room_username,
        event.message_key,
        event.content,
        path=invalidations_path,
    )
    day = event.day
    template = _nonrepeating_pool_choice(
        _random_pool("21", VOID_RECEIPT_POOL),
        _feedback_key("manual-void-wording", event),
        state,
        "manual-void-receipt",
    )
    text = template.replace("{日期}", day)
    if "{日期}" not in template and day not in text:
        text = f"{text}\n重算日期：{day}"
    if send_ack:
        await _send_text_attempt(
            event.room_username,
            text,
            _feedback_key("manual-void", event),
            state,
            state_path,
            database=database,
            call=call,
            at_user_name=event.sender_mention_name,
        )
    return event


async def apply_manual_voids(
    events: Sequence[RealtimeEvent],
    state: dict[str, Any],
    state_path: Path,
    *,
    database: Path,
    send_ack: bool,
    invalidations_path: Path = SCORE_INVALIDATIONS,
    call: Any = mcp_call,
) -> bool:
    """Persist every quoted void; return ``False`` only if one was not saved.

    The durable CSV row is the score correction and must be written before the
    collector cursor advances. The receipt is best-effort feedback: an RPA or
    MCP outage must not hold every later score, query and publish behind it.
    """
    persisted = True
    for event in events:
        try:
            record_score_invalidation(
                event.room_username,
                event.message_key,
                event.content,
                path=invalidations_path,
            )
        except Exception as error:
            persisted = False
            print(
                f"引用报分作废失败，将重试：{event.room_username} / "
                f"msg-{event.message_key} / {type(error).__name__}",
                flush=True,
            )
            continue
        print(
            f"引用报分已作废：{event.room_username} / msg-{event.message_key}",
            flush=True,
        )
        try:
            await handle_manual_void(
                event,
                state,
                state_path,
                database=database,
                invalidations_path=invalidations_path,
                call=call,
                send_ack=send_ack,
            )
        except Exception as error:
            print(
                f"引用报分作废回执未发送（作废已保存）：{event.room_username} / "
                f"msg-{event.message_key} / {type(error).__name__}",
                flush=True,
            )
    return persisted


def _recall_template_key(event: RealtimeEvent, state: Mapping[str, Any]) -> str:
    outcome = state["processed_messages"].get(
        _message_state_key(event.room_username, event.message_key), {}
    )
    if outcome.get("status") == "scored":
        return "recall_after_scoring"
    if outcome.get("status") == "not_scored":
        return "recall_before_scoring"
    return (
        "recall_after_scoring"
        if event.created_at <= int(state["last_published_at"])
        else "recall_before_scoring"
    )


async def send_immediate_feedback(
    events: Sequence[RealtimeEvent],
    message_config: Mapping[str, Any],
    room_rows: Sequence[RoomRow],
    notice_settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
    *,
    call: Any = mcp_call,
    database: Path | None = None,
) -> None:
    destination = str(message_config["feedback_destination"])
    notice_recipient, notice_is_chatroom = notification_target(notice_settings)
    for event in events:
        template_key = "received" if event.kind == "message" else _recall_template_key(event, state)
        feedback_key = _feedback_key(f"immediate:{template_key}", event)
        state["feedback_classifications"][
            _feedback_key("classification", event)
        ] = template_key
        if (
            event.kind == "message"
            and notice_is_chatroom
            and event.room_username == notice_recipient
        ):
            # This is the insider group itself. Its later detailed report is
            # useful; an extra immediate "received" bubble is not.
            state["feedback_classifications"][
                _feedback_key("classification", event)
            ] = "received_suppressed_in_notice"
            continue
        pool_key = "received_pool" if event.kind == "message" else "recall_pool"
        pool_id = "17" if event.kind == "message" else "19"
        text = _nonrepeating_pool_choice(
            _random_pool(pool_id, message_config[pool_key]),
            f"{template_key}\0{event.room_username}\0{event.message_key}",
            state,
            f"immediate:{pool_key}",
        )
        await _send_configured_text(
            text,
            feedback_key,
            (
                "recall_source_and_notice"
                if event.kind == "recall"
                # The production source-and-notice mode mirrors the detailed
                # completion report to insiders, not the low-value receipt.
                else "source_room"
                if destination == "source_and_notice"
                else destination
            ),
            source_room=event.room_username,
            room_rows=room_rows,
            notice_settings=notice_settings,
            state=state,
            state_path=state_path,
            database=database,
            call=call,
            # Only immediate, source-room feedback @'s the sender. Completion
            # reports intentionally remain unmentioned so they do not ping the
            # same player twice.
            at_user_name=event.sender_mention_name,
        )


def _record_processing_outcomes(
    results: Sequence[Mapping[str, Any]], state: dict[str, Any]
) -> None:
    outcomes = state["processed_messages"]
    updated_at = int(time.time())
    for result in results:
        room = str(result.get("room_username") or "")
        cars_by_message: dict[str, Mapping[str, Any]] = {}
        for car in result.get("car_table") or []:
            messages = [car.get("final_message"), *(car.get("score_messages") or [])]
            for message in messages:
                if isinstance(message, Mapping) and message.get("message_key"):
                    cars_by_message[str(message["message_key"]).removeprefix("msg-")] = car
        for collection in ("pending_messages", "deduplicated_messages", "rejected_messages"):
            for record in result.get(collection) or []:
                key = str(record.get("message_key") or "")
                if key:
                    outcomes[_message_state_key(room, key)] = {
                        "status": "not_scored", "updated_at": updated_at,
                    }
        trust_context = bool(result.get("trust_context"))
        scored_records = [
            (record, False) for record in result.get("valid_messages") or []
        ]
        scored_records.extend(
            (record, True)
            for record in result.get("pending_messages") or []
            # Mention-cutover holds deliberately pause the entire report.
            # They are not ordinary identity-pending cars and must not receive
            # a partial-scoring receipt.
            if not record.get("scoring_hold_reason")
        )
        for record, record_is_pending in scored_records:
            key = str(record.get("message_key") or "")
            if key:
                car = cars_by_message.get(key.removeprefix("msg-"), {})
                participants: list[dict[str, Any]] = []
                seen: set[str] = set()
                for participant in record.get("participants") or []:
                    battle_id = extract_battle_id(str(participant.get("room_nickname") or ""))
                    accepted = bool(battle_id) and (
                        bool(participant.get("is_confirmed"))
                        or (
                            trust_context
                            and float(participant.get("match_confidence") or 0) >= 0.75
                        )
                    )
                    if accepted and battle_id in seen:
                        continue
                    if accepted:
                        seen.add(battle_id)
                    participants.append({
                        "battle_id": battle_id if accepted else "",
                        "input_id": str(participant.get("input_id") or "").strip(),
                        "pending_reason": str(
                            participant.get("pending_reason") or ""
                        ).strip(),
                        "pending": not accepted,
                        "points": int(participant.get("points") or 0),
                        "average_points": (
                            int(participant["personal_points"])
                            if participant.get("personal_points") is not None
                            else 9 - int(participant.get("rank") or 0)
                            if record.get("template_type") == "weekend_overlay"
                            else int(participant.get("points") or 0)
                        ),
                        "rank": int(participant.get("rank") or 0),
                    })
                participants.sort(key=lambda item: (
                    item["rank"], item["battle_id"], item["input_id"],
                ))
                accepted_participants = [
                    participant for participant in participants
                    if not participant["pending"]
                ]
                if not accepted_participants:
                    continue
                outcomes[_message_state_key(room, key)] = {
                    "status": "partially_scored" if record_is_pending else "scored",
                    "updated_at": updated_at,
                    # A shorthand captain name is useful for operator review,
                    # but the public receipt must not present it as confirmed.
                    "captain": str(car.get("captain_battle_id") or ""),
                    "participants": participants,
                }
    if len(outcomes) > 5000:
        state["processed_messages"] = dict(sorted(
            outcomes.items(),
            key=lambda item: int(item[1].get("updated_at") or 0),
            reverse=True,
        )[:5000])


def _totals_for_battle_id(
    leaderboard: Mapping[str, Mapping[str, Any]], battle_id: str
) -> Mapping[str, Any]:
    normalized = _identity_lookup_key(battle_id)
    matches = _coalesce_leaderboard({
        key: value for key, value in leaderboard.items()
        if _identity_lookup_key(key) == normalized
    })
    return next(iter(matches.values()), {})


def _signed_number(value: float | int, *, decimals: int = 0) -> str:
    if decimals:
        rounded = round(float(value), decimals)
        if abs(rounded) < 0.5 * 10 ** (-decimals):
            rounded = 0.0
        return f"{rounded:+.{decimals}f}"
    return f"{int(value):+d}"


def _average(totals: Mapping[str, Any]) -> float:
    games = int(totals.get("average_games") or 0)
    return float(totals.get("average_points") or 0) / games if games else 0.0


def _right_align(value: str, width: int) -> str:
    # U+2007 is a digit-width space, so numeric columns stay aligned in the
    # proportional font used by WeChat message bubbles.
    return "\u2007" * max(0, width - len(value)) + value


_FEEDBACK_TOTAL_FIELDS = ("points", "games", "average_points", "average_games")


def _feedback_delta(
    event: RealtimeEvent,
    outcome: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Return this event's signed contribution, keyed by normalized BattleTag."""
    direction = -1 if event.kind == "recall" else 1
    result: dict[str, dict[str, Any]] = {}
    for participant in outcome.get("participants") or []:
        battle_id = str(participant.get("battle_id") or "")
        identity = _identity_lookup_key(battle_id)
        if not identity:
            continue
        row = result.setdefault(
            identity,
            {"battle_id": battle_id, **{field: 0 for field in _FEEDBACK_TOTAL_FIELDS}},
        )
        row["points"] += direction * int(participant.get("points") or 0)
        row["games"] += direction
        row["average_points"] += direction * int(
            participant.get("average_points") or 0
        )
        row["average_games"] += direction
    return result


def _merge_feedback_deltas(
    target: dict[str, dict[str, Any]],
    delta: Mapping[str, Mapping[str, Any]],
    *,
    factor: int = 1,
) -> None:
    for identity, source in delta.items():
        row = target.setdefault(
            identity,
            {
                "battle_id": str(source.get("battle_id") or ""),
                **{field: 0 for field in _FEEDBACK_TOTAL_FIELDS},
            },
        )
        for field in _FEEDBACK_TOTAL_FIELDS:
            row[field] += factor * int(source.get(field) or 0)


def _leaderboards_before_feedback_deltas(
    current_leaderboards: Mapping[str, Mapping[str, Mapping[str, Any]]],
    season: str,
    later_deltas: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Mapping[str, Mapping[str, Any]]]:
    """Rewind later events from the final snapshot for one sequential receipt."""
    if not later_deltas:
        return current_leaderboards
    current_season = _coalesce_leaderboard(current_leaderboards.get(season, {}))
    adjusted_season = dict(current_season)
    keys = {
        _identity_lookup_key(battle_id): battle_id
        for battle_id in current_season
    }
    for identity, delta in later_deltas.items():
        battle_id = keys.get(identity) or str(delta.get("battle_id") or identity)
        totals = dict(current_season.get(battle_id, {}))
        for field in _FEEDBACK_TOTAL_FIELDS:
            totals[field] = int(totals.get(field) or 0) - int(delta.get(field) or 0)
        adjusted_season[battle_id] = totals
    adjusted = dict(current_leaderboards)
    adjusted[season] = adjusted_season
    return adjusted


def completion_message(
    event: RealtimeEvent,
    base_text: str,
    state: Mapping[str, Any],
    *,
    season: str,
    previous_leaderboards: Mapping[str, Mapping[str, Mapping[str, Any]]],
    current_leaderboards: Mapping[str, Mapping[str, Mapping[str, Any]]],
    include_average: bool,
    outcome_override: Mapping[str, Any] | None = None,
) -> str:
    outcome = outcome_override or state["processed_messages"].get(
        _message_state_key(event.room_username, event.message_key), {}
    )
    participants = outcome.get("participants") or []
    if not participants:
        return base_text
    previous = previous_leaderboards.get(season, {})
    current = current_leaderboards.get(season, {})
    direction = -1 if event.kind == "recall" else 1
    score_rows: list[tuple[str, str, str]] = []
    for participant in participants:
        if participant.get("pending"):
            pending_id = str(
                participant.get("pending_reason")
                or participant.get("input_id")
                or ""
            ).strip()
            pending_label = f"待确认（{pending_id}）" if pending_id else "待确认"
            score_rows.append((
                f"待确认({_signed_number(int(participant.get('points') or 0))})",
                "待确认",
                pending_label,
            ))
            continue
        battle_id = str(participant["battle_id"])
        after = _totals_for_battle_id(current, battle_id)
        before = _totals_for_battle_id(previous, battle_id)
        points = int(after.get("points") or 0)
        points_delta = direction * int(participant.get("points") or 0)
        after_average = _average(after)
        if before:
            before_average = _average(before)
        else:
            # A service restart may leave no immediately preceding snapshot.
            # Reconstruct this car's before-state from the current aggregate.
            average_points = int(after.get("average_points") or 0)
            average_games = int(after.get("average_games") or 0)
            contribution = int(participant.get("average_points") or 0)
            before_totals = {
                "average_points": average_points - direction * contribution,
                "average_games": average_games - direction,
            }
            before_average = _average(before_totals)
        score_rows.append((
            f"{points}({_signed_number(points_delta)})",
            f"{after_average:.2f}({_signed_number(after_average - before_average, decimals=2)})",
            battle_id,
        ))
    points_width = max(len("积分(变化)"), *(len(row[0]) for row in score_rows))
    lines = [
        base_text,
        "本次统计：",
        f"队长：{outcome.get('captain') or '待确认'}",
    ]
    if include_average:
        average_width = max(len("场均分(变化)"), *(len(row[1]) for row in score_rows))
        lines.append("积分(变化) 场均分(变化) 指挥官")
        lines.extend(
            f"{_right_align(points, points_width)}  "
            f"{_right_align(average, average_width)}  {battle_id}"
            for points, average, battle_id in score_rows
        )
    else:
        lines.append("积分(变化) 指挥官")
        lines.extend(
            f"{_right_align(points, points_width)}  {battle_id}"
            for points, _average_text, battle_id in score_rows
        )
    return "\n".join(lines)


async def send_completion_feedback(
    events: Sequence[RealtimeEvent],
    message_config: Mapping[str, Any],
    room_rows: Sequence[RoomRow],
    notice_settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
    *,
    season: str,
    previous_leaderboards: Mapping[str, Mapping[str, Mapping[str, Any]]],
    current_leaderboards: Mapping[str, Mapping[str, Mapping[str, Any]]],
    prior_outcomes: Mapping[str, Mapping[str, Any]] | None = None,
    cloud_deferred_until: int = 0,
    call: Any = mcp_call,
    database: Path | None = None,
) -> None:
    destination = str(message_config["feedback_destination"])
    prior_outcomes = prior_outcomes or {}
    notice_recipient, notice_is_chatroom = notification_target(notice_settings)
    feedback_items: list[tuple[int, RealtimeEvent, Mapping[str, Any]]] = []
    for position, event in enumerate(events):
        message_state_key = _message_state_key(event.room_username, event.message_key)
        processed = (
            prior_outcomes.get(message_state_key, {})
            if event.kind == "recall"
            else state["processed_messages"].get(message_state_key, {})
        )
        if (
            event.kind not in {"message", "recall"}
            or processed.get("status") not in {"scored", "partially_scored"}
        ):
            continue
        feedback_items.append((position, event, processed))

    # One publication can cover several score reports. The workbook snapshot
    # is the state after all of them; rewind later contributions so each reply
    # shows the cumulative total immediately after its own game.
    feedback_items.sort(key=lambda item: (item[1].created_at, item[0]))
    sequential = len(feedback_items) > 1
    remaining_deltas_by_season: dict[str, dict[str, dict[str, Any]]] = {}
    if sequential:
        for _position, event, processed in feedback_items:
            event_season = (
                f"doubles:{season}"
                if _room_mode(event.room_username) == "doubles"
                else season
            )
            _merge_feedback_deltas(
                remaining_deltas_by_season.setdefault(event_season, {}),
                _feedback_delta(event, processed),
            )

    for _position, event, processed in feedback_items:
        event_season = (
            f"doubles:{season}"
            if _room_mode(event.room_username) == "doubles"
            else season
        )
        remaining_deltas = remaining_deltas_by_season.setdefault(event_season, {})
        if sequential:
            event_previous_leaderboards = _leaderboards_before_feedback_deltas(
                current_leaderboards,
                event_season,
                remaining_deltas,
            )
            _merge_feedback_deltas(
                remaining_deltas,
                _feedback_delta(event, processed),
                factor=-1,
            )
            event_current_leaderboards = _leaderboards_before_feedback_deltas(
                current_leaderboards,
                event_season,
                remaining_deltas,
            )
        else:
            event_previous_leaderboards = previous_leaderboards
            event_current_leaderboards = current_leaderboards
        partially_scored = processed.get("status") == "partially_scored"
        if cloud_deferred_until > 0:
            deferred_text = (
                "撤回后的积分和队长统计已完成本地重算；"
                "在线文档尚未同步。"
                if event.kind == "recall"
                else (
                    "本车有效积分已完成本地登记，待确认项暂未计入；"
                    "在线文档尚未同步。"
                    if partially_scored else
                    "本车已完成本地登记；在线文档尚未同步。"
                )
            )
            deferred_at = datetime.fromtimestamp(
                cloud_deferred_until,
                online_points.TIMEZONE,
            )
            text = (
                f"{deferred_text}\n"
                f"预计上传云文档：{deferred_at:%m-%d %H:%M} 后。"
            )
        elif partially_scored:
            text = "本车有效积分已经登记，待确认项将在确认后补记。"
        else:
            text = (
                "撤回后的积分和队长统计已经重新计算完成。"
                if event.kind == "recall"
                else _nonrepeating_pool_choice(
                    _random_pool("18", message_config["completed_pool"]),
                    f"completed\0{event.room_username}\0{event.message_key}",
                    state,
                    "completed_pool",
                )
            )
        compact_text = completion_message(
            event,
            text,
            state,
            season=event_season,
            previous_leaderboards=event_previous_leaderboards,
            current_leaderboards=event_current_leaderboards,
            include_average=False,
            outcome_override=processed,
        )
        detailed_text = completion_message(
            event,
            text,
            state,
            season=event_season,
            previous_leaderboards=event_previous_leaderboards,
            current_leaderboards=event_current_leaderboards,
            include_average=True,
            outcome_override=processed,
        )
        deliveries = (
            # 0群 remains the anomaly/administration room, but no longer
            # receives average-bearing score broadcasts. A score originating
            # there still gets the same compact source-room acknowledgement.
            ((compact_text, "source", "source_room"),)
            if notice_is_chatroom and event.room_username == notice_recipient else
            ((compact_text, "preview", "preview_and_notice"),)
            if destination == "preview_and_notice" else
            ((compact_text, "source", "source_room"),)
            if destination == "source_and_notice" else
            ((compact_text, "source", "source_room"),)
            if destination == "source_room" else
            ((compact_text, "notice", "notice_room"),)
        )
        for rendered_text, variant, rendered_destination in deliveries:
            await _send_configured_text(
                rendered_text,
                _feedback_key(f"completed:{variant}", event),
                rendered_destination,
                source_room=event.room_username,
                room_rows=room_rows,
                notice_settings=notice_settings,
                state=state,
                state_path=state_path,
                database=database,
                call=call,
                resume_after_restart=True,
                delivery_kind="score_result",
            )


def due_scheduled_messages(
    now: datetime,
    message_config: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    selection_state: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    due: list[tuple[str, str]] = []
    for row in message_config["scheduled"]:
        for value in row["times"]:
            hour, minute = map(int, value.split(":"))
            scheduled_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            base_key = f"scheduled:{now.date().isoformat()}:{row['id']}:{value}"
            # The real attempt key also includes its recipient. The stable base
            # classification below lets callers check completion without
            # weakening exact-recipient deduplication.
            marker = hashlib.sha256(f"marker\0{base_key}".encode()).hexdigest()
            if marker in state["feedback_classifications"]:
                continue
            if scheduled_at <= now < scheduled_at + timedelta(minutes=5):
                intro = (
                    _nonrepeating_pool_choice(
                        _random_pool("20", row["intro_pool"])
                        if row["id"] == PINNED_SCHEDULE_ID
                        else row["intro_pool"],
                        base_key,
                        selection_state,
                        f"scheduled:{row['id']}",
                    )
                    if selection_state is not None
                    else _stable_pool_choice(
                        _random_pool("20", row["intro_pool"])
                        if row["id"] == PINNED_SCHEDULE_ID
                        else row["intro_pool"],
                        base_key,
                    )
                )
                due.append((base_key, f"{intro}\n{row['content']}"))
    return due


SCHEDULED_RECENT_MESSAGE_LIMIT = 30


def scheduled_recipient_rows(
    room_rows: Sequence[RoomRow], message_config: Mapping[str, Any],
) -> tuple[RoomRow, ...]:
    """Return score rooms plus announcement-only rooms, de-duplicated by ID.

    ``scheduled_extra_rooms`` intentionally lives outside the score-room CSV:
    a community group may receive the pinned links without becoming part of
    points analysis.  The configuration loader validates the objects; the
    defensive checks here keep direct callers and old configuration snapshots
    harmless.
    """
    recipients: dict[str, RoomRow] = {}
    for row in room_rows:
        if row.room_username:
            recipients.setdefault(row.room_username, row)
    extra_rows = message_config.get("scheduled_extra_rooms", [])
    if isinstance(extra_rows, Sequence) and not isinstance(extra_rows, (str, bytes)):
        for value in extra_rows:
            if not isinstance(value, Mapping):
                continue
            room_username = str(value.get("room_username") or "").strip()
            display_name = str(value.get("display_name") or "").strip()
            if room_username and display_name:
                recipients.setdefault(
                    room_username,
                    RoomRow(display_name, display_name, room_username),
                )
    return tuple(recipients.values())


def _scheduled_announcement_key(schedule_id: str, room_username: str) -> str:
    return f"{schedule_id}\0{room_username}"


def _scheduled_marker(base_key: str) -> str:
    return hashlib.sha256(f"marker\0{base_key}".encode()).hexdigest()


def _normalize_announcement_body(content: str) -> str:
    """Compare announcement bodies independent of line endings and trailing blanks."""
    text = str(content).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _announcement_body_digest(content: str) -> str:
    return hashlib.sha256(_normalize_announcement_body(content).encode("utf-8")).hexdigest()


def _scheduled_announcement_body(message_config: Mapping[str, Any], schedule_id: str) -> str:
    """Return the configured announcement body for one schedule id."""
    rows = message_config.get("scheduled", ())
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return ""
    for row in rows:
        if isinstance(row, Mapping) and str(row.get("id") or "") == schedule_id:
            return str(row.get("content") or "")
    return ""


def _landed_announcement_matches(
    connection: sqlite3.Connection, room_username: str, message_rowid: int, body: str,
) -> bool | None:
    """Compare the recorded announcement row against ``body``.

    ``None`` means the comparison is not provable, which keeps the previous
    skip behaviour instead of risking a duplicate broadcast.  Checkpoints
    written before ``content_sha256`` existed fall back to this lookup: the
    recorded watermark row is the announcement this service sent, so a foreign
    or non-self-sent row is treated as unknowable rather than as a change.
    """
    columns = _table_columns(connection, "messages")
    if not {"room_username", "content"} <= columns:
        return None
    current = _normalize_announcement_body(body)
    if not current:
        return None
    select = "select content, is_self_sent from messages where room_username = ? and rowid = ?" \
        if "is_self_sent" in columns else \
        "select content, 1 from messages where room_username = ? and rowid = ?"
    row = connection.execute(select, (room_username, message_rowid)).fetchone()
    if not row or row[0] is None:
        return None
    if "is_self_sent" in columns and not int(row[1] or 0):
        return None
    return _normalize_announcement_body(str(row[0])).endswith(current)


def _scheduled_body_changed(
    connection: sqlite3.Connection,
    checkpoint: Mapping[str, Any],
    row: RoomRow,
    body: str,
) -> bool:
    """True only when the announcement body provably changed since the checkpoint.

    The stored digest covers checkpoints written by the current code.  A random
    intro changes on every send, so only the configured body is compared; the
    durable digest keeps that comparison exact and prevents repeat broadcasts.
    """
    if not _normalize_announcement_body(body):
        return False
    stored = checkpoint.get("content_sha256")
    if isinstance(stored, str) and stored:
        return stored != _announcement_body_digest(body)
    return _landed_announcement_matches(
        connection, row.room_username, int(checkpoint["message_rowid"]), body,
    ) is False


def _scheduled_message_count_since(
    connection: sqlite3.Connection, room_username: str, sent_at: int, message_rowid: int,
) -> int | None:
    """Count distinct chat messages newer than a successful announcement.

    ``created_at`` is the primary boundary: a newly enabled group can backfill
    old history after a service restart, and those rows must never look like
    new activity merely because they have fresh SQLite rowids.  Every message
    kind counts, including system and bot messages.  ``local_id`` collapses the
    common local-key to server-key identity upgrade into one visible message.
    """
    columns = _table_columns(connection, "messages")
    required = {"room_username", "created_at"}
    if not required <= columns:
        return None
    identity_cases: list[str] = []
    if "local_id" in columns:
        identity_cases.append(
            "when local_id is not null and local_id <> 0 "
            "then 'local:' || cast(local_id as text)"
        )
    if "server_id" in columns:
        identity_cases.append(
            "when server_id is not null and cast(server_id as text) not in ('', '0') "
            "then 'server:' || cast(server_id as text)"
        )
    if "message_key" in columns:
        identity_cases.append(
            "when message_key is not null and message_key <> '' then 'key:' || message_key"
        )
    identity = "case " + " ".join(identity_cases) + " else 'row:' || rowid end"
    return int(connection.execute(
        f"""
        select count(*) from (
            select {identity} as identity
            from messages
            where room_username = ?
              and (created_at > ? or (created_at = ? and rowid > ?))
            group by identity
            limit ?
        )
        """,
        (
            room_username, sent_at, sent_at, message_rowid,
            SCHEDULED_RECENT_MESSAGE_LIMIT,
        ),
    ).fetchone()[0])


def _scheduled_activity_rows(
    connection: sqlite3.Connection,
    state: dict[str, Any],
    schedule_id: str,
    recipients: Sequence[RoomRow],
    *,
    now: int,
    body: str = "",
) -> tuple[tuple[RoomRow, ...], list[str], tuple[RoomRow, ...]]:
    """Skip a room while its previous announcement remains in the latest 30.

    The durable successful-send checkpoint is authoritative even if the
    announcement body or its random intro changes later.  Old backfill rows do
    not push an announcement out of the visible window because their
    ``created_at`` remains before the checkpoint.

    A room still inside the window is sent to anyway when the configured body
    differs from the announcement recorded in its checkpoint: an edited
    announcement must not wait for thirty unrelated messages.  Only a provable
    difference re-sends, so the random intro alone never causes a duplicate.
    """
    checkpoints = state["scheduled_announcements"]
    eligible: list[RoomRow] = []
    updated: list[RoomRow] = []
    notes: list[str] = []
    for row in recipients:
        key = _scheduled_announcement_key(schedule_id, row.room_username)
        checkpoint = checkpoints.get(key)
        if not isinstance(checkpoint, Mapping):
            eligible.append(row)
            continue
        sent_at = int(checkpoint["sent_at"])
        message_rowid = int(checkpoint["message_rowid"])
        count = _scheduled_message_count_since(
            connection, row.room_username, sent_at, message_rowid,
        )
        if count is None:
            notes.append(f"{row.label} 消息表缺少时间字段，无法核对最近公告")
            continue
        if count >= SCHEDULED_RECENT_MESSAGE_LIMIT:
            eligible.append(row)
            continue
        if _scheduled_body_changed(connection, checkpoint, row, body):
            eligible.append(row)
            updated.append(row)
            continue
        notes.append(
            f"{row.label} 最近 {SCHEDULED_RECENT_MESSAGE_LIMIT} 条内已有公告"
            f"（公告后 {count}/{SCHEDULED_RECENT_MESSAGE_LIMIT} 条消息）"
        )
    return tuple(eligible), notes, tuple(updated)


def _record_scheduled_announcement(
    state: dict[str, Any], schedule_id: str, room_username: str, database: Path | None,
    *, body: str = "",
) -> None:
    # Record completion time after RPA reports success, not the preflight time.
    # The strict created_at comparison above is therefore immune to historical
    # rows arriving later during a collector backfill.
    watermark = _collector_message_watermark(database)
    checkpoint: dict[str, Any] = {
        "sent_at": int(time.time()),
        # The live path has a readable database; retain a valid conservative
        # value if it disappears immediately after RPA reports success.
        "message_rowid": watermark if isinstance(watermark, int) and watermark >= 0 else 0,
    }
    normalized = _normalize_announcement_body(body)
    if normalized:
        # Remember which body was actually broadcast so a later configuration
        # edit can re-send even while this announcement is still in the window.
        checkpoint["content_sha256"] = _announcement_body_digest(normalized)
    state["scheduled_announcements"][
        _scheduled_announcement_key(schedule_id, room_username)
    ] = checkpoint


async def send_due_scheduled_messages(
    now: datetime,
    message_config: Mapping[str, Any],
    room_rows: Sequence[RoomRow],
    notice_settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
    *,
    call: Any = mcp_call,
    database: Path | None = None,
) -> None:
    due = due_scheduled_messages(now, message_config, state, selection_state=state)
    if not due:
        return
    destination = str(message_config["scheduled_destination"])
    # The activity rule is meaningful only when an announcement is broadcast
    # to group rooms.  Keep the legacy fixed-notice destination behavior for
    # development configurations that deliberately target a single notice room.
    if destination != "managed_rooms":
        notice_recipient, notice_is_chatroom = notification_target(notice_settings)
        if destination == "notice_room" and notice_is_chatroom:
            for base_key, _content in due:
                state["feedback_classifications"][_scheduled_marker(base_key)] = (
                    "skipped_notice_room"
                )
            write_json(state_path, state)
            print("定时公告已跳过0群；可在0群使用“@萌友小鹿机器人 公告”查看。", flush=True)
            return
        for base_key, content in due:
            await _send_configured_text(
                content, base_key, destination,
                source_room="", room_rows=room_rows, notice_settings=notice_settings,
                state=state, state_path=state_path, database=database, call=call,
            )
            state["feedback_classifications"][_scheduled_marker(base_key)] = "sent"
            write_json(state_path, state)
        return

    notice_recipient, notice_is_chatroom = notification_target(notice_settings)
    recipients = tuple(
        row for row in scheduled_recipient_rows(room_rows, message_config)
        if not (notice_is_chatroom and row.room_username == notice_recipient)
    )
    if database is None or not database.is_file():
        for base_key, _content in due:
            state["feedback_classifications"][_scheduled_marker(base_key)] = "skipped_activity_unavailable"
        write_json(state_path, state)
        print("定时公告已跳过：无法读取消息数据库，不能验证十条消息门槛。", flush=True)
        return

    connection = connect_database(database)
    try:
        for base_key, content in due:
            # ``id`` cannot contain ':', validated by load_realtime_messages.
            schedule_id = base_key.split(":", 3)[2]
            body = _scheduled_announcement_body(message_config, schedule_id)
            eligible, notes, updated = _scheduled_activity_rows(
                connection, state, schedule_id, recipients, now=int(now.timestamp()),
                body=body,
            )
            if notes:
                print(f"定时公告 {schedule_id}：{'；'.join(notes)}，本次跳过对应群。", flush=True)
            if updated:
                print(
                    f"定时公告 {schedule_id}："
                    f"{'、'.join(row.label for row in updated)} 公告内容已更新，"
                    f"虽在最近 {SCHEDULED_RECENT_MESSAGE_LIMIT} 条内仍发送。",
                    flush=True,
                )
            sent = 0
            for row in eligible:
                # Send one recipient at a time so each successful group gets a
                # precise durable checkpoint even if a later group fails RPA.
                statuses = await _send_configured_text(
                    content, base_key, destination,
                    source_room="", room_rows=(row,), notice_settings=notice_settings,
                    state=state, state_path=state_path, database=database, call=call,
                )
                if statuses and statuses[0] in {"sent", "already-attempted:sent", "already-attempted:confirmed"}:
                    _record_scheduled_announcement(
                        state, schedule_id, row.room_username, database, body=body,
                    )
                    sent += 1
            state["feedback_classifications"][_scheduled_marker(base_key)] = (
                "sent" if sent else "skipped_activity"
            )
            write_json(state_path, state)
    finally:
        connection.close()


def _room_acks(
    results: Sequence[Mapping[str, Any]],
    events: Sequence[RealtimeEvent],
    realtime_url: str,
) -> list[tuple[str, str]]:
    grouped: dict[str, list[RealtimeEvent]] = defaultdict(list)
    for event in events:
        grouped[event.room_username].append(event)
    by_room = {str(result.get("room_username") or ""): result for result in results}
    messages: list[tuple[str, str]] = []
    for room, room_events in grouped.items():
        result = by_room.get(room)
        if result is None:
            continue
        keys = {event.message_key for event in room_events}
        label = str(result.get("room_short_name") or result.get("room_display_name") or room)
        label = f"{label}群" if label.isdigit() else label
        if any(event.kind == "recall" for event in room_events):
            messages.append((room, f"【内测实时】{label}：报分撤回已重新计算。\n积分榜：{realtime_url}"))
            continue
        cars = [
            car for car in result.get("car_table") or []
            if str((car.get("final_message") or {}).get("message_key") or "") in keys
            or any(str(message.get("message_key") or "") in keys for message in car.get("score_messages") or [])
        ]
        if cars:
            car = cars[-1]
            car_label = str(car.get("car_column") or car.get("car_number") or "本车")
            status = str(car.get("scoring_status") or "")
            messages.append((
                room,
                f"【内测实时】{label}-{car_label}：{status}。\n积分榜：{realtime_url}",
            ))
            continue
        duplicate = next(
            (
                record for record in result.get("deduplicated_messages") or []
                if str(record.get("message_key") or "") in keys
            ),
            None,
        )
        if duplicate is not None:
            messages.append((room, f"【内测实时】{label}：本次报分判定为重复，未重复计分。\n积分榜：{realtime_url}"))
            continue
        if any(
            str(row.get("message_key") or "") in keys
            for row in result.get("rejected_messages") or []
        ):
            messages.append((room, f"【内测实时】{label}：本次报分未形成完整车次，已发送内幕群核查。"))
    return messages


async def _send_anomalies(
    day: str,
    anomalies: Sequence[Mapping[str, str]],
    settings: Mapping[str, Any],
    state: dict[str, Any],
    state_path: Path,
) -> str:
    fresh = [row for row in anomalies if _anomaly_key(row) not in state["reported_anomalies"]]
    if not fresh:
        return "none"
    status = await notify_anomalies(
        day,
        fresh,
        settings,
        NOTICE_STATE,
        execute=True,
        text_override=_realtime_anomaly_text(day, fresh, int(settings["max_items"])),
    )
    if status == "sent" or status.startswith("already-attempted:"):
        for row in fresh:
            state["reported_anomalies"][_anomaly_key(row)] = {
                "reported_at": int(time.time()), "status": status,
            }
        if len(state["reported_anomalies"]) > 1000:
            state["reported_anomalies"] = dict(sorted(
                state["reported_anomalies"].items(),
                key=lambda item: int(item[1].get("reported_at") or 0),
                reverse=True,
            )[:1000])
        write_json(state_path, state)
    return status


def _publish_phase(
    day: str,
    events: Sequence[RealtimeEvent] = (),
    *,
    trust: bool,
    online_config: Path,
    database: Path,
    local_only: bool = False,
    cloud_deferred_until: int = 0,
) -> PublishArtifacts:
    """Do the expensive, single-worker publication without touching state."""
    realtime_url, realtime_output = realtime_target(online_config)
    if not realtime_url:
        raise RuntimeError("实时在线文档尚未建立")
    try:
        with publishing_lock():
            room_rows = load_room_table(online_points.DEFAULT_ROOMS)
            room_usernames = [room.room_username for room in room_rows]
            modes_by_room = {room.room_username: room.mode for room in room_rows}
            event_modes = {
                modes_by_room.get(event.room_username, "")
                for event in events
                if event.room_username
            }
            profiles = (
                ("single", "doubles")
                if not events or "" in event_modes or any(not event.room_username for event in events)
                else tuple(mode for mode in ("single", "doubles") if mode in event_modes)
            )
            if not profiles:
                profiles = ("single", "doubles")
            try:
                # Every batch performs the lightweight bot/database/heartbeat
                # check first and captures a stable collector restart epoch.
                # That lets a restart invalidate the 5-minute deep-check TTL
                # instead of publishing from a newly started, not-yet-proven
                # mirror.
                collector_epoch = asyncio.run(require_live_collector(
                    room_usernames=room_usernames,
                    database_path=database,
                    verify_mirror=False,
                ))
                deep_mirror_check = _needs_deep_mirror_check(
                    database, room_usernames, epoch=collector_epoch,
                )
                if deep_mirror_check:
                    verified_epoch = asyncio.run(require_live_collector(
                        room_usernames=room_usernames,
                        database_path=database,
                        verify_mirror=True,
                    ))
                    # Prefer the epoch sampled after the full comparison in
                    # case the bot restarted during that comparison.
                    collector_epoch = verified_epoch or collector_epoch
            except Exception:
                # A recovering collector must pass a fresh source-to-mirror
                # comparison before the next publication can proceed.
                _DEEP_MIRROR_CHECKS.pop(_mirror_check_key(database, room_usernames), None)
                raise
            if deep_mirror_check:
                _record_deep_mirror_check(
                    database, room_usernames, epoch=collector_epoch,
                )
                print("实时采集镜像全量核对通过。", flush=True)
            else:
                print("实时采集心跳核对通过（全量镜像核对仍在有效期内）。", flush=True)
            try:
                publish_result = publish_day(
                    day,
                    trust=trust,
                    online_config=online_config,
                    database=database,
                    realtime_url=realtime_url,
                    realtime_output=realtime_output,
                    profiles=profiles,
                    local_only=local_only,
                )
            except online_points.KdocsError as error:
                quota_retry_at = _kdocs_quota_retry_at(error)
                auth_retry_at = _kdocs_auth_retry_at(error)
                retry_at = quota_retry_at or auth_retry_at
                if local_only or not retry_at:
                    raise
                cloud_deferred_until = retry_at
                reset_label = datetime.fromtimestamp(
                    retry_at, online_points.TIMEZONE,
                ).strftime("%Y-%m-%d %H:%M:%S")
                if auth_retry_at:
                    print(
                        "金山授权失效；本轮改为本地重算，"
                        f"云端上传暂停至 {reset_label} 后重试。请重新授权金山文档。",
                        flush=True,
                    )
                else:
                    print(
                        f"金山接口日配额已满；云端上传熔断至 {reset_label}，"
                        "本轮改为本地重算。",
                        flush=True,
                    )
                publish_result = publish_day(
                    day,
                    trust=trust,
                    online_config=online_config,
                    database=database,
                    realtime_url=realtime_url,
                    realtime_output=realtime_output,
                    profiles=profiles,
                    local_only=True,
                )
            (
                published,
                captain_published,
                results,
                leaderboards,
                snapshot_path,
                snapshot,
            ) = publish_result
    except RuntimeError as error:
        if str(error) == "已有统计/发布正在运行，本次不并发执行":
            raise PublishBusy(str(error)) from error
        raise

    return PublishArtifacts(
        published=published,
        captains=captain_published,
        results=tuple(results),
        leaderboards=leaderboards,
        snapshot_path=snapshot_path,
        snapshot=snapshot,
        cloud_deferred_until=cloud_deferred_until,
    )


def _finalize_phase(
    day: str,
    events: Sequence[RealtimeEvent],
    artifacts: PublishArtifacts,
    *,
    send_ack: bool,
    settings: Mapping[str, Any],
    online_config: Path,
    database: Path,
    state: dict[str, Any],
    state_path: Path,
) -> dict[str, Any]:
    """Apply one finished publication on the main state-owning thread."""
    published = artifacts.published
    captain_published = artifacts.captains
    results = artifacts.results
    leaderboards = artifacts.leaderboards
    snapshot_path = artifacts.snapshot_path
    snapshot = artifacts.snapshot

    previous_leaderboards = state["leaderboard_snapshots"]
    prior_outcomes = {
        _message_state_key(event.room_username, event.message_key): dict(
            state["processed_messages"].get(
                _message_state_key(event.room_username, event.message_key), {}
            )
        )
        for event in events
        if event.kind == "recall"
    }
    anomalies = _event_anomalies(
        results, events, datetime.strptime(day, "%Y-%m-%d").date()
    )
    _record_processing_outcomes(results, state)
    merged_leaderboards = dict(previous_leaderboards)
    merged_leaderboards.update(leaderboards)
    state["leaderboard_snapshots"] = merged_leaderboards
    state["input_digest"] = str(snapshot["input_digest"])
    state["day_snapshots"][day] = {
        "path": str(snapshot_path),
        "result_digest": str(snapshot["result_digest"]),
        "message_rowid": int(snapshot["input_watermark"]["message_rowid"]),
        "recall_rowid": int(snapshot["input_watermark"]["recall_rowid"]),
        "created_at": str(snapshot["created_at"]),
    }
    pending_cloud_days = state["kdocs_pending_days"]
    if artifacts.cloud_deferred_until > 0:
        pending_cloud_days[day] = max(
            int(pending_cloud_days.get(day) or 0),
            artifacts.cloud_deferred_until,
        )
    else:
        pending_cloud_days.pop(day, None)
    state["kdocs_retry_at"] = max(
        (int(value) for value in pending_cloud_days.values()),
        default=0,
    )
    if len(state["day_snapshots"]) > 120:
        state["day_snapshots"] = dict(sorted(
            state["day_snapshots"].items(), reverse=True
        )[:120])
    write_json(state_path, state)
    if send_ack and events:
        try:
            asyncio.run(send_completion_feedback(
                events,
                load_realtime_messages(online_config),
                load_room_table(online_points.DEFAULT_ROOMS),
                settings["notifications"],
                state,
                state_path,
                season=str(published.get("season") or ""),
                previous_leaderboards=previous_leaderboards,
                current_leaderboards=merged_leaderboards,
                prior_outcomes=prior_outcomes,
                cloud_deferred_until=artifacts.cloud_deferred_until,
                database=database,
            ))
        except Exception as error:
            anomalies.append({
                "type": "实时回执失败",
                "location": f"{day} / 计算完成反馈",
                "detail": f"微信回执失败（{type(error).__name__}），积分文档已完成更新",
            })
    try:
        notification = asyncio.run(
            _send_anomalies(
                day, anomalies, settings["notifications"], state, state_path,
            )
        )
    except Exception as error:
        # The documents and local snapshots are already committed. A failed
        # WeChat notice must never turn that success into another publication.
        notification = "failed"
        print(f"积分已完成登记，核查通知未发送：{type(error).__name__}；不重复计算或上传。", flush=True)
    return {
        "published": published,
        "captains": captain_published,
        "snapshot": str(snapshot_path),
        "anomalies": anomalies,
        "notification": notification,
    }


def process_day(
    day: str,
    events: Sequence[RealtimeEvent],
    *,
    trust: bool,
    send_ack: bool,
    settings: Mapping[str, Any],
    online_config: Path,
    database: Path,
    state: dict[str, Any],
    state_path: Path,
) -> dict[str, Any]:
    """The synchronous API used by bootstrap and focused unit callers."""
    artifacts = _publish_phase(
        day,
        events,
        trust=trust,
        online_config=online_config,
        database=database,
    )
    return _finalize_phase(
        day,
        events,
        artifacts,
        send_ack=send_ack,
        settings=settings,
        online_config=online_config,
        database=database,
        state=state,
        state_path=state_path,
    )


def _error_anomaly(day: str, events: Sequence[RealtimeEvent], stage: str, error: Exception) -> dict[str, str]:
    try:
        labels = {row.room_username: row.label for row in load_room_table(online_points.DEFAULT_ROOMS)}
    except (OSError, ValueError):
        labels = {}
    references = "、".join(dict.fromkeys(
        (
            f"{labels.get(event.room_username, event.room_username)}/msg-{event.message_key.removeprefix('msg-')}"
            if event.kind in {"message", "recall", "manual_void"}
            else "云端补传" if event.message_key.startswith("kdocs-upload:")
            else "积分配置刷新" if event.kind == "config"
            else "定时重算"
        ) for event in events[:6]
    )) or "启动/当前快照"
    if online_points._is_transient_kdocs_error(error):
        detail = "金山云端接口超时或暂时不可用；云端结果尚待核验，积分消息仍保留"
    elif isinstance(error, online_points.KdocsError):
        detail = "金山云端发布失败；请检查授权、配额和在线文档权限"
    else:
        detail = f"{stage}失败（{type(error).__name__}）；请检查实时服务日志"
    return {
        "type": "实时分析失败",
        "location": f"{day} / {references}",
        "detail": detail,
    }


def bootstrap(
    settings: Mapping[str, Any],
    *,
    online_config: Path = DEFAULT_ONLINE_CONFIG,
    database: Path = DEFAULT_DATABASE,
    state_path: Path = DEFAULT_STATE,
) -> dict[str, Any]:
    realtime = settings["realtime"]
    realtime_url, realtime_output, created = initialize_document(online_config)
    connection = connect_database(database)
    try:
        message_cursor, recall_cursor = cursor_snapshot(connection)
    finally:
        connection.close()
    state = _new_state(message_cursor, recall_cursor)
    _ensure_configured_leaderboard_snapshots(state)
    write_json(state_path, state)
    day = datetime.now(online_points.TIMEZONE).date().isoformat()
    try:
        report = process_day(
            day,
            [],
            trust=bool(realtime["trust"]),
            send_ack=False,
            settings=settings,
            online_config=online_config,
            database=database,
            state=state,
            state_path=state_path,
        )
    except Exception as error:
        anomaly = _error_anomaly(day, [], "实时快照初始化", error)
        try:
            asyncio.run(_send_anomalies(
                day, [anomaly], settings["notifications"], state, state_path,
            ))
        finally:
            raise
    state["last_published_at"] = int(time.time())
    write_json(state_path, state)
    print(f"实时正式文档：{realtime_url}", flush=True)
    print(f"当前日期、队长统计和分析快照已更新：{day}；文档：{'已新建' if created else '已存在'}", flush=True)
    return {"url": realtime_url, "output": str(realtime_output), "created": created, **report}


def serve(
    settings: Mapping[str, Any],
    *,
    online_config: Path = DEFAULT_ONLINE_CONFIG,
    database: Path = DEFAULT_DATABASE,
    state_path: Path = DEFAULT_STATE,
) -> None:
    """Continuously coalesce all managed groups into their shared daily workbook."""
    realtime = settings["realtime"]
    if not realtime["enabled"]:
        print("实时分析未启用。", flush=True)
        return
    realtime_url, _ = realtime_target(online_config)
    if not realtime_url:
        raise RuntimeError("实时在线文档尚未建立；请先运行 realtime bootstrap")
    state = load_state(state_path)
    initialized_boards = _ensure_configured_leaderboard_snapshots(state)
    if initialized_boards:
        write_json(state_path, state)
        print(
            "已预置赛季查询快照：" + "、".join(initialized_boards),
            flush=True,
        )
    room_rows = load_room_table(online_points.DEFAULT_ROOMS)
    room_usernames = [room.room_username for room in room_rows]
    if not room_usernames:
        raise RuntimeError("群组简称表中没有群")
    stopping = False
    # Workbook generation and KDocs upload can take minutes on the 2-core
    # production host.  They must never stop the collector cursor or bot
    # command loop.  The worker only builds immutable artifacts; all durable
    # state changes and WeChat feedback stay on this main thread.
    publish_executor = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="realtime-publisher",
    )
    publish_future: Future[PublishArtifacts] | None = None
    publish_request: PublishRequest | None = None

    def stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    message_config = load_realtime_messages(online_config)
    message_config_digest = _file_sha256(online_config)
    observed_input_digest, _ = input_fingerprint()
    command_room, command_is_chatroom = notification_target(settings["notifications"])
    if not command_is_chatroom:
        raise RuntimeError("更新公告命令要求固定内幕群配置")
    if state.get("input_digest") != observed_input_digest:
        enqueue_events(
            state,
            [RealtimeEvent("config", "", observed_input_digest, int(time.time()))],
            now=int(time.time()),
            settle_seconds=int(realtime["settle_seconds"]),
        )
        write_json(state_path, state)
        print("检测到积分配置变化，已安排实时重算。", flush=True)
    collector_wakeup = InotifyDirectoryWakeup(
        sqlite_database_wal_event(database.name)
    )
    collector_wakeup.update_directories([database.parent])
    print(f"实时正式文档已启动：{realtime_url}", flush=True)
    wakeup_mode = "WAL inotify" if collector_wakeup.available else "定时轮询"
    print(
        f"采集库唤醒模式：{wakeup_mode}（{realtime['poll_seconds']} 秒兜底轮询）",
        flush=True,
    )

    # Do not interpret rows restored by the collector's native-database
    # backfill as fresh commands.  First wait for the current collector
    # lifecycle to finish, then require one full source-to-collector check and
    # take a durable cursor snapshot.  Only score/recall events survive this
    # boundary; help/query/car/admin commands have already lost their useful
    # response window and must not flood rooms after a restart.
    recovery_error = ""
    while not stopping:
        try:
            if not _collector_backfill_complete(database):
                raise RuntimeError("采集器正在补齐微信数据库")
            asyncio.run(require_live_collector(
                room_usernames=room_usernames,
                database_path=database,
                verify_mirror=True,
            ))
        except Exception as error:
            detail = f"{type(error).__name__}: {' '.join(str(error).split())[:200]}"
            if detail != recovery_error:
                print(f"断点续传等待：{detail}", flush=True)
                recovery_error = detail
            collector_wakeup.update_directories([database.parent])
            collector_wakeup.wait(max(1.0, float(realtime["poll_seconds"])))
            continue
        break
    if stopping:
        collector_wakeup.close()
        print("实时分析已停止。", flush=True)
        return

    score_rooms = set(room_usernames)
    recovery_extra_bot_replies = {
        str(row.get("room_username") or ""): str(row.get("bot_reply") or "").strip()
        for row in message_config.get("scheduled_extra_rooms", [])
        if (
            isinstance(row, Mapping)
            and str(row.get("room_username") or "") not in score_rooms
            and str(row.get("bot_reply") or "").strip()
        )
    }
    connection = connect_database(database)
    try:
        recovery_events, recovery_message_cursor, recovery_recall_cursor = read_new_events(
            connection,
            state,
            room_usernames,
            command_room_username=command_room,
            bot_room_usernames=tuple(recovery_extra_bot_replies),
        )
    finally:
        connection.close()
    # Administrative score invalidations are durable score corrections, not
    # time-sensitive chat commands. Replay them before advancing the recovered
    # cursor so a service outage cannot resurrect a voided score.
    for event in recovery_events:
        if event.kind == "manual_void":
            record_score_invalidation(
                event.room_username, event.message_key, event.content,
            )
    recovery = _resume_from_collector_snapshot(
        state,
        recovery_events,
        message_cursor=recovery_message_cursor,
        recall_cursor=recovery_recall_cursor,
        now=int(time.time()),
        settle_seconds=int(realtime["settle_seconds"]),
    )
    write_json(state_path, state)
    print(
        "断点续传完成：微信数据库与采集库已追平；"
        f"扫描 {recovery['observed']} 个积压事件，"
        f"保留 {recovery['scoring']} 个报分/撤回，"
        f"跳过 {recovery['expired_commands']} 个过期交互，"
        f"终止 {recovery['expired_deliveries']} 个旧回复重发。",
        flush=True,
    )
    while not stopping:
        now = int(time.time())
        cutover = _enqueue_due_season_cutover(
            state,
            datetime.fromtimestamp(now, online_points.TIMEZONE),
            settle_seconds=int(realtime["settle_seconds"]),
        )
        if cutover:
            write_json(state_path, state)
            print(
                f"检测到 {cutover} 赛季零点切换，已安排排行榜换季。",
                flush=True,
            )
        queued_cloud_days = _queue_due_cloud_uploads(
            state,
            now=now,
            settle_seconds=int(realtime["settle_seconds"]),
        )
        if queued_cloud_days:
            write_json(state_path, state)
            print(
                "金山配额已恢复，已安排合并补传："
                + "、".join(queued_cloud_days),
                flush=True,
            )
        current_message_digest = _file_sha256(online_config)
        if current_message_digest != message_config_digest:
            message_config = load_realtime_messages(online_config)
            message_config_digest = current_message_digest
            print("实时消息配置已重新载入。", flush=True)
        current_input_digest, _ = input_fingerprint()
        if current_input_digest != observed_input_digest:
            room_rows = load_room_table(online_points.DEFAULT_ROOMS)
            room_usernames = [room.room_username for room in room_rows]
            if not room_usernames:
                raise RuntimeError("群组简称表中没有群")
            _ensure_configured_leaderboard_snapshots(state)
            observed_input_digest = current_input_digest
            enqueue_events(
                state,
                [RealtimeEvent("config", "", current_input_digest, now)],
                now=now,
                settle_seconds=int(realtime["settle_seconds"]),
            )
            write_json(state_path, state)
            print("检测到别名/确认/群组/赛季配置变化，已安排实时重算。", flush=True)
        rpa_queue_empty: bool | None = None
        if _feedback_queue_probe_due(state, now=now):
            try:
                rpa_queue_empty = asyncio.run(_rpa_queue_empty())
            except Exception as error:
                print(
                    f"实时发送队列核验失败：{type(error).__name__}；本轮不自动重发。",
                    flush=True,
                )
        connection = connect_database(database)
        try:
            score_rooms = set(room_usernames)
            extra_bot_replies = {
                str(row.get("room_username") or ""): str(row.get("bot_reply") or "").strip()
                for row in message_config.get("scheduled_extra_rooms", [])
                if (
                    isinstance(row, Mapping)
                    and str(row.get("room_username") or "") not in score_rooms
                    and str(row.get("bot_reply") or "").strip()
                )
            }
            events, message_cursor, recall_cursor = read_new_events(
                connection,
                state,
                room_usernames,
                command_room_username=command_room,
                bot_room_usernames=tuple(extra_bot_replies),
            )
            delivery_anomalies = verify_feedback_deliveries(
                connection,
                state,
                state_path,
                now=now,
                rpa_queue_empty=rpa_queue_empty,
            )
        finally:
            connection.close()
        manual_void_events = [event for event in events if event.kind == "manual_void"]
        manual_voids_persisted = not manual_void_events or asyncio.run(apply_manual_voids(
            manual_void_events,
            state,
            state_path,
            database=database,
            send_ack=bool(realtime["send_ack"]),
        ))
        if not manual_voids_persisted:
            collector_wakeup.wait(max(1.0, float(realtime["poll_seconds"])))
            continue
        cursor_changed = (
            message_cursor != int(state["message_rowid"])
            or recall_cursor != int(state["recall_rowid"])
        )
        state["message_rowid"] = message_cursor
        state["recall_rowid"] = recall_cursor
        if delivery_anomalies:
            if any(anomaly.get("_retry") == "1" for anomaly in delivery_anomalies):
                try:
                    _request_rpa_recovery()
                except OSError as error:
                    print(f"实时回复恢复标记写入失败：{type(error).__name__}", flush=True)
            try:
                asyncio.run(_send_anomalies(
                    datetime.now(online_points.TIMEZONE).date().isoformat(),
                    delivery_anomalies,
                    settings["notifications"],
                    state,
                    state_path,
                ))
            except Exception as error:
                print(f"实时发送落点核验通知失败：{type(error).__name__}", flush=True)
            try:
                retry_statuses = asyncio.run(_retry_unverified_feedback(
                    delivery_anomalies,
                    state,
                    state_path,
                    database=database,
                ))
                for retry_status in retry_statuses:
                    print(f"实时回复自动重发：{retry_status}", flush=True)
            except Exception as error:
                print(f"实时回复自动重发失败：{type(error).__name__}", flush=True)
        command_events = [event for event in events if event.kind == "update_pinned"]
        rules_update_events = [event for event in events if event.kind == "update_rules"]
        random_pool_update_events = [
            event for event in events if event.kind == "update_random_pool"
        ]
        query_events = [event for event in events if event.kind in BOT_QUERY_EVENT_KINDS]
        scoring_events = [
            event for event in events if event.kind in {"message", "recall", "manual_void"}
        ]
        for command_event in command_events:
            try:
                message_config = asyncio.run(handle_pinned_update(
                    command_event,
                    online_config,
                    settings["notifications"],
                    state,
                    state_path,
                    database=database,
                ))
                message_config_digest = _file_sha256(online_config)
                print("内幕群公告内容已更新。", flush=True)
            except Exception as error:
                print(f"内幕群公告更新失败：{type(error).__name__}", flush=True)
        for command_event in random_pool_update_events:
            try:
                status = asyncio.run(handle_random_pool_update(
                    command_event,
                    settings["notifications"],
                    state,
                    state_path,
                    database=database,
                ))
                print(f"内幕群随机池更新处理完成：{status}", flush=True)
            except Exception as error:
                print(f"内幕群随机池更新失败：{type(error).__name__}", flush=True)
        for command_event in rules_update_events:
            try:
                status = asyncio.run(handle_rules_update(
                    command_event, state, state_path, database=database,
                ))
                print(f"7群规则更新处理完成：{status}", flush=True)
            except Exception as error:
                print(f"7群规则更新失败：{type(error).__name__}", flush=True)
        enqueue_events(
            state,
            scoring_events,
            now=now,
            settle_seconds=int(realtime["settle_seconds"]),
        )
        if query_events and bool(realtime["send_ack"]):
            for query_event in query_events:
                try:
                    asyncio.run(handle_bot_query(
                        query_event,
                        command_room,
                        state,
                        state_path,
                        database=database,
                        online_config=online_config,
                        response_override=extra_bot_replies.get(query_event.room_username, ""),
                        publish_interval_seconds=int(
                            realtime["minimum_publish_interval_seconds"]
                        ),
                    ))
                    print(
                        f"机器人查询已提交发送（待落库核验）："
                        f"{query_event.room_username} / {query_event.kind}",
                        flush=True,
                    )
                except Exception as error:
                    print(
                        f"机器人查询回复失败：{query_event.room_username} / "
                        f"{query_event.kind} / {type(error).__name__}",
                        flush=True,
                    )
        if scoring_events:
            print(f"捕获 {len(scoring_events)} 个报分/撤回事件，等待消息稳定。", flush=True)
            if bool(realtime["send_ack"]):
                try:
                    asyncio.run(send_immediate_feedback(
                        [event for event in scoring_events if event.kind != "manual_void"],
                        message_config,
                        room_rows,
                        settings["notifications"],
                        state,
                        state_path,
                        database=database,
                    ))
                except Exception as error:
                    print(f"实时即时反馈失败：{type(error).__name__}", flush=True)
        if cursor_changed:
            write_json(state_path, state)

        if bool(realtime["send_ack"]):
            try:
                asyncio.run(send_due_scheduled_messages(
                    datetime.now(online_points.TIMEZONE),
                    message_config,
                    room_rows,
                    settings["notifications"],
                    state,
                    state_path,
                    database=database,
                ))
            except Exception as error:
                print(f"实时定时消息失败：{type(error).__name__}", flush=True)

        if publish_future is not None and publish_request is not None and publish_future.done():
            request = publish_request
            try:
                artifacts = publish_future.result()
                _finalize_phase(
                    request.day,
                    request.events,
                    artifacts,
                    send_ack=bool(realtime["send_ack"]),
                    settings=settings,
                    online_config=online_config,
                    database=database,
                    state=state,
                    state_path=state_path,
                )
            except PublishBusy:
                _retry_request_events(
                    state,
                    request,
                    now=now,
                    retry_seconds=int(realtime["retry_seconds"]),
                    settle_seconds=int(realtime["settle_seconds"]),
                )
                failure = state.setdefault("publish_failures", {}).get(request.day)
                if failure is not None:
                    failure["retry_at"] = max(
                        int(failure["retry_at"]), now + int(realtime["retry_seconds"]),
                    )
                print("正式发布正在运行，实时重算已顺延。", flush=True)
            except Exception as error:
                _retry_request_events(
                    state,
                    request,
                    now=now,
                    retry_seconds=int(realtime["retry_seconds"]),
                    settle_seconds=int(realtime["settle_seconds"]),
                )
                failure = _record_publish_failure(
                    state, request, error, now=int(time.time()),
                    retry_seconds=int(realtime["retry_seconds"]),
                )
                detail = " ".join(str(error).split())[:300] or "未提供错误详情"
                print(
                    f"实时重算失败：{type(error).__name__}：{detail}；"
                    f"连续失败 {failure['attempts']} 轮；已保留任务，"
                    + ("快速重试已耗尽，转为间隔恢复。" if failure["exhausted"] else "排队重试，暂不通知群。"),
                    flush=True,
                )
            else:
                _finish_request_events(
                    state,
                    request,
                    now=now,
                    settle_seconds=int(realtime["settle_seconds"]),
                )
                _complete_publish_failure_cycle(
                    state, request.day,
                    cloud_deferred_until=artifacts.cloud_deferred_until,
                )
                state["last_published_at"] = int(time.time())
                observed_input_digest = str(
                    state.get("input_digest") or observed_input_digest
                )
                if artifacts.cloud_deferred_until > 0:
                    reset_label = datetime.fromtimestamp(
                        artifacts.cloud_deferred_until,
                        online_points.TIMEZONE,
                    ).strftime("%Y-%m-%d %H:%M:%S")
                    print(
                        f"实时本地重算完成：{request.day}；"
                        f"云端已合并排队，将于 {reset_label} 后补传。",
                        flush=True,
                    )
                else:
                    print(f"实时重算及云端同步完成：{request.day}", flush=True)
            finally:
                publish_future = None
                publish_request = None
                write_json(state_path, state)

        if state.get("publish_failures"):
            asyncio.run(_send_exhausted_publish_notices(
                state, state_path, settings["notifications"], now=now,
            ))
        due_batches = _due_batches(state, now)
        minimum = int(realtime["minimum_publish_interval_seconds"])
        if (
            publish_future is None
            and due_batches
            and now - int(state["last_published_at"]) >= minimum
        ):
            _first_key, first_batch = due_batches[0]
            day = str(first_batch["day"])
            request = _new_publish_request(state, day, now=now)
            _mark_inflight(state, request)
            write_json(state_path, state)
            print(
                f"实时重算已交给后台：{day} / {len(request.events)} 个事件 / "
                f"{len(request.batch_keys)} 个独立批次；消息接收与查询继续运行。",
                flush=True,
            )
            try:
                quota_retry_at = int(state.get("kdocs_retry_at") or 0)
                cloud_deferred_until = quota_retry_at if quota_retry_at > now else 0
                publish_future = publish_executor.submit(
                    _publish_phase,
                    request.day,
                    request.events,
                    trust=bool(realtime["trust"]),
                    online_config=online_config,
                    database=database,
                    local_only=cloud_deferred_until > 0,
                    cloud_deferred_until=cloud_deferred_until,
                )
            except Exception as error:
                _retry_request_events(
                    state,
                    request,
                    now=now,
                    retry_seconds=int(realtime["retry_seconds"]),
                    settle_seconds=int(realtime["settle_seconds"]),
                )
                write_json(state_path, state)
                publish_request = None
                raise RuntimeError("无法启动实时发布工作线程") from error
            publish_request = request
        collector_wakeup.update_directories([database.parent])
        if collector_wakeup.wait(float(realtime["poll_seconds"])):
            # inotify can observe an early WAL frame just before its commit
            # marker. A tiny debounce keeps the next read deterministic; the
            # ordinary timeout remains a fail-safe for coalesced/missed events.
            time.sleep(0.02)
    # systemd normally stops between batches.  Do not abandon a KDocs upload
    # halfway through a workbook write; the durable inflight marker makes a
    # forced timeout recoverable on the next start.
    publish_executor.shutdown(wait=True, cancel_futures=False)
    collector_wakeup.close()
    print("实时分析已停止。", flush=True)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("command", choices=["bootstrap", "serve", "status"])
    root.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    root.add_argument("--online-config", type=Path, default=DEFAULT_ONLINE_CONFIG)
    root.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    root.add_argument("--state", type=Path, default=DEFAULT_STATE)
    return root


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    os.chdir(ROOT)
    load_runtime_environment()
    settings = load_settings(args.config)
    try:
        if args.command == "bootstrap":
            bootstrap(
                settings,
                online_config=args.online_config,
                database=args.database,
                state_path=args.state,
            )
        elif args.command == "serve":
            serve(
                settings,
                online_config=args.online_config,
                database=args.database,
                state_path=args.state,
            )
        else:
            url, output = realtime_target(args.online_config)
            state = load_state(args.state)
            print(f"实时文档：{url or '未建立'}")
            print(f"本地文件：{output}")
            print(f"待处理日期：{'、'.join(sorted(state['pending'])) or '无'}")
            retry_at = int(state.get("kdocs_retry_at") or 0)
            if retry_at:
                retry_label = datetime.fromtimestamp(
                    retry_at, online_points.TIMEZONE,
                ).strftime("%Y-%m-%d %H:%M:%S")
                print(
                    "金山云端补传："
                    f"{retry_label} 后 / "
                    f"{'、'.join(sorted(state.get('kdocs_pending_days', {}))) or '无'}"
                )
            else:
                print("金山云端补传：无")
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as error:
        print(f"Realtime service failed: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
