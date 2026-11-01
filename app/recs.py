"""给孩子的选片推荐：按年龄适配度打分，按周稳定出片单。

只做"从现有媒体库里挑"，不联网、不调用 TMDB —— 候选由调用方传入
（青少年模式下已经过滤过的可见条目），这里只负责打分和排序。

面向初中生（12 岁左右，已有独立审美）：偏好有信息量、有表达的作品
（剧情 / 历史 / 纪录片 / 高评分经典），压掉纯爆米花与动画的过量占比。
"""
from __future__ import annotations

import datetime
import json
import random
import threading
from typing import Any, Dict, List, Optional, Tuple

from . import db

# 类型权重：纪录片 / 历史 / 剧情明显靠前，动画与合家欢只保留一点点偏好
GENRE_BONUS = {
    "纪录片": 3.4,
    "历史": 3.0,
    "剧情": 2.2,
    "音乐": 1.2,
    "家庭": 1.0,
    "动画": 1.0,
    "冒险": 1.0,
    "科幻": 1.0,
    "运动": 1.0,
    "奇幻": 0.9,
    "儿童": 0.7,
    "喜剧": 0.4,
}
GENRE_PENALTY = {
    "恐怖": 4.0, "惊悚": 4.0, "悬疑": 1.5,
    "犯罪": 1.2, "爱情": 1.0, "动作": 0.8, "战争": 0.5,
}

# 「爆米花」：动作 / 喜剧 / 冒险撑场面、没有剧情深度、评分也不高
POPCORN_TAGS = {"动作", "喜剧", "冒险"}
DEPTH_TAGS = {"剧情", "历史", "纪录片", "音乐"}

# 分级：优先"适合全家"，其次"12 岁可看"
CERT_FAMILY = {"G", "PG", "TV-Y", "TV-Y7", "TV-G", "TV-PG", "K", "U", "0+"}
CERT_TEEN = {"PG-13", "TV-14", "12", "IIA"}

# 同一系列 / 动画片在片单里的数量上限，避免「换一批」全是哈利波特或全是动画
ANIM_CAP = 2

SEEN_KEY = "kids_seen"
_seen_lock = threading.Lock()


# ---------------------------------------------------------------- 看过的片
def seen_ids() -> set:
    raw = db.get_kv(SEEN_KEY)
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except ValueError:
        return set()
    out = set()
    for i in data or []:
        try:
            out.add(int(i))
        except (TypeError, ValueError):
            pass
    return out


def set_seen(ids: List[int], seen: bool = True) -> int:
    """标记 / 取消标记「看过了」，返回标记总数。"""
    with _seen_lock:
        cur = seen_ids()
        for i in ids:
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if seen:
                cur.add(i)
            else:
                cur.discard(i)
        db.set_kv(SEEN_KEY, json.dumps(sorted(cur)))
        return len(cur)


def clear_seen() -> int:
    with _seen_lock:
        db.set_kv(SEEN_KEY, "[]")
        return 0


# ---------------------------------------------------------------- 打分
def week_label(today: Optional[datetime.date] = None) -> str:
    d = today or datetime.date.today()
    y, w, _ = d.isocalendar()
    return "%d 年第 %d 周" % (y, w)


def _seed_of(seed: Optional[str]) -> str:
    """同一周内默认用同一组抖动，保证片单不会每次刷新都变。"""
    return str(seed) if seed else "w" + week_label().replace(" ", "")


def _score(it: Dict[str, Any], seed: str) -> Optional[Tuple[float, List[str]]]:
    """算适配度；不可推荐的（合集、没文件、纯爆米花）返回 None。"""
    if it.get("kind") == "collection":
        return None
    if not it.get("file_count"):
        return None

    genres = [str(g) for g in (it.get("genres") or []) if g]
    tags = set(genres)
    rating = it.get("rating") or 0

    # 纯爆米花：动作/喜剧/冒险撑场面、无剧情深度、评分又不高，直接不推荐
    if (tags & POPCORN_TAGS) and not (tags & DEPTH_TAGS) and rating and rating < 7.2:
        return None

    s = 0.0
    reasons: List[str] = []

    bonus = sum(GENRE_BONUS.get(g, 0) for g in genres)
    penalty = sum(GENRE_PENALTY.get(g, 0) for g in genres)
    s += min(bonus, 5.5) - min(penalty, 3.0)
    best = sorted((g for g in genres if GENRE_BONUS.get(g)), key=lambda g: -GENRE_BONUS[g])[:2]
    if best:
        reasons.append("、".join(best))

    # 有表达、有信息量的片子再加一档，让它们压过合家欢与冒险片
    if tags & DEPTH_TAGS:
        s += 0.8

    # 评分不高、只靠动作/喜剧/冒险撑场面的，降权
    if (tags & POPCORN_TAGS) and not (tags & DEPTH_TAGS) and rating and rating < 8.5:
        s -= 0.8

    if rating >= 9:
        s += 3.4
    elif rating >= 8.5:
        s += 2.9
    elif rating >= 8:
        s += 2.4
    elif rating >= 7.5:
        s += 2.0
    elif rating >= 7:
        s += 1.5
    elif rating >= 6:
        s += 0.8
    elif rating > 0:
        s -= 1.0
    if rating:
        reasons.append("评分 %.1f" % rating)

    cert = (it.get("certification") or "").upper()
    if cert in CERT_FAMILY:
        s += 1.2
        reasons.append("分级 %s" % cert)
    elif cert in CERT_TEEN:
        s += 0.3

    # 一周一部，两小时左右最合适：100–135 分钟最加分，超过 2.5 小时的降权
    runtime = it.get("runtime") or 0
    if runtime and it.get("kind") == "movie":
        if 100 <= runtime <= 135:
            s += 1.0
            reasons.append("%d 分钟" % runtime)
        elif 85 <= runtime < 100 or 135 < runtime <= 150:
            s += 0.5
            reasons.append("%d 分钟" % runtime)
        elif 150 < runtime <= 165:
            s -= 0.7
        elif runtime > 165:
            s -= 2.4

    if it.get("kind") == "movie":
        s += 0.8
    else:
        # 每周一部电影，剧集降权；超长剧集再降
        s -= 1.0
        if (it.get("ep_count") or 0) > 12:
            s -= 0.6

    # 稳定但每周不同的抖动：同一周内片单固定，换一周自然轮换
    s += random.Random("%s:%s" % (seed, it["id"])).random() * 1.0
    return s, reasons


def pick(items: List[Dict[str, Any]], n: int = 4, seed: Optional[str] = None,
         seen: Optional[set] = None) -> List[Dict[str, Any]]:
    """从候选里挑 n 部，返回前端直接可用的简要结构。"""
    seed_s = _seed_of(seed)
    seen = set(seen or ())
    # 看过的条目跳过；同系列 / 同合集只要有成员看过，整个系列一起跳过
    seen_groups = set()
    for it in items:
        if it["id"] in seen:
            g = it.get("franchise_id") or it.get("collection_id")
            if g:
                seen_groups.add(g)

    scored: List[Tuple[float, Dict[str, Any], List[str]]] = []
    for it in items:
        if it["id"] in seen:
            continue
        r = _score(it, seed_s)
        if r:
            scored.append((r[0], it, r[1]))
    scored.sort(key=lambda x: (-x[0], x[1]["id"]))

    out: List[Dict[str, Any]] = []
    seen_title: set = set()
    seen_group: set = set()
    anim_count = 0
    genre_count: Dict[str, int] = {}
    genre_cap = 2 if n <= 4 else 3
    leftovers: List[Tuple[Dict[str, Any], List[str]]] = []

    def primary(it: Dict[str, Any]) -> str:
        g = [x for x in (it.get("genres") or []) if GENRE_BONUS.get(x)]
        return max(g, key=lambda x: GENRE_BONUS[x]) if g else ""

    def add(it: Dict[str, Any], reasons: List[str]) -> None:
        nonlocal anim_count
        seen_title.add((it.get("title") or "").strip().lower())
        grp = it.get("franchise_id") or it.get("collection_id")
        if grp:
            seen_group.add(grp)
        if "动画" in (it.get("genres") or []):
            anim_count += 1
        pg = primary(it)
        if pg:
            genre_count[pg] = genre_count.get(pg, 0) + 1
        out.append({
            "id": it["id"],
            "title": it.get("title") or "",
            "year": it.get("year"),
            "kind": it.get("kind"),
            "poster": it.get("poster"),
            "rating": it.get("rating"),
            "runtime": it.get("runtime"),
            "genres": (it.get("genres") or [])[:3],
            "reasons": reasons,
        })

    # 第一轮：同系列只取一部、动画和同一主类型都有上限，避免片单同质化
    for _, it, reasons in scored:
        key = (it.get("title") or "").strip().lower()
        if key in seen_title:
            continue
        grp = it.get("franchise_id") or it.get("collection_id")
        if grp and (grp in seen_groups or grp in seen_group):
            leftovers.append((it, reasons))
            continue
        if "动画" in (it.get("genres") or []) and anim_count >= ANIM_CAP:
            leftovers.append((it, reasons))
            continue
        pg = primary(it)
        if pg and genre_count.get(pg, 0) >= genre_cap:
            leftovers.append((it, reasons))
            continue
        add(it, reasons)
        if len(out) >= n:
            return out

    # 第二轮：候选不够时才放宽（补同系列、超额动画或超额主类型）
    for it, reasons in leftovers:
        key = (it.get("title") or "").strip().lower()
        if key in seen_title:
            continue
        add(it, reasons)
        if len(out) >= n:
            break
    return out
