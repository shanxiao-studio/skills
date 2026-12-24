#!/usr/bin/env python3
"""检查工作目录里的人物和关系，打包成线团能导入的 .clew 文件。

用法：
    <python> scripts/build_clew.py <工作目录>
    <python> scripts/build_clew.py <工作目录> --check    只检查，不生成文件

工作目录：
    work.json       {"name": 名称, "summary": 简介, "tags": [标签], "progress": 可选时间线}；id 和 revision 由本脚本写回
    people.txt      名字 | 别名 | 简介 [| 首次出场刻度ID]
    relations.txt   A > B | 大类 | A 是 B 的… / B 是 A 的… [| 生效刻度ID]，或 A = B | 大类 | 称呼 [| 生效刻度ID]
    images/         fetch_images.py 生成的头像（<名字>.png）和封面（_cover.png），可选

输出 <工作目录>/<名称>.clew。每次生成 revision 加 1，线团导入时会认出这是同一份关系图的新版本。
格式见本 skill 的 references/format.md。
"""

import io
import json
import re
import sys
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

CATEGORIES = {
    "亲属": "kin", "親屬": "kin", "kin": "kin", "family": "kin",
    "情感": "romance", "romance": "romance", "love": "romance",
    "敌对": "hostile", "敵對": "hostile", "hostile": "hostile", "enemy": "hostile",
    "从属": "subordinate", "從屬": "subordinate", "subordinate": "subordinate",
    "社交": "social", "social": "social",
    "其他": "other", "other": "other",
}
PROGRESS_KINDS = {
    "chapter": "chapter", "章": "chapter", "章节": "chapter", "章節": "chapter", "回": "chapter",
    "episode": "episode", "集": "episode", "集数": "episode", "集數": "episode",
    "act": "act", "幕": "act",
    "date": "date", "日期": "date",
    "custom": "custom", "自定义": "custom", "自訂": "custom",
}
GROUP_COLORS = {
    "red", "orange", "yellow", "green", "mint", "teal", "cyan",
    "blue", "indigo", "purple", "pink", "brown", "gray",
}
DEFAULT_GROUP_PALETTE = [
    "indigo", "orange", "teal", "pink", "green", "purple",
    "blue", "red", "brown", "cyan", "mint", "yellow", "gray",
]
AVATAR_SIZE = 512
COVER_LONG_EDGE = 1600
COVER_FILE = "_cover.png"
COMFORTABLE_PEOPLE = 500
ALIAS_SEPARATORS = re.compile(r"[,，、]")
CJK_TICK_MAX_CHARS = 10
LATIN_TICK_MAX_CHARS = 24
CJK_LABEL_MAX_CHARS = 8
LATIN_LABEL_MAX_CHARS = 28
TICK_VERBOSE_SEPARATORS = ("·", "：", ":", "—", " – ", " - ")
DIRTY_TITLE_TOKENS = ("全景人物", "全人物", "全五季", "谱系")
SCREEN_TAGS = {
    "剧集", "电视剧", "美剧", "英剧", "韩剧", "日剧", "国产剧", "电影", "动画", "动漫", "番剧",
    "tv", "series", "tv series", "film", "movie", "anime", "drama", "animation",
}
LIT_TAGS = {
    "书", "小说", "名著", "文学", "历史", "武侠", "推理",
    "book", "novel", "literature", "history", "classic",
}

problems = []


def problem(message):
    problems.append(message)


def is_cjk_text(text):
    return any("\u3000" <= ch <= "\u9fff" or "\uac00" <= ch <= "\ud7af" for ch in text)


def check_title_purity(title):
    if any(tok in title for tok in DIRTY_TITLE_TOKENS):
        problem(f"work.json 的 name「{title}」包含非作品名后缀（请精简为纯净作品名）")
    elif is_cjk_text(title) and re.search(r"[（(]\s*[A-Za-z]", title):
        problem(f"work.json 的 name「{title}」包含括号英文（请去掉括号英文，保持标题纯净）")


def check_tick_conciseness(label, tick_id):
    if any(sep in label for sep in TICK_VERBOSE_SEPARATORS):
        problem(f"时间线刻度「{tick_id}: {label}」包含副标题分隔符，请精简为纯刻度（如「第 1 季」「第 1 集」）")
        return
    compact = re.sub(r"\s+", "", label)
    if is_cjk_text(label):
        if len(compact) > CJK_TICK_MAX_CHARS:
            problem(f"时间线刻度「{tick_id}: {label}」过长（{len(compact)} 字，上限 {CJK_TICK_MAX_CHARS} 字）")
    elif len(label) > LATIN_TICK_MAX_CHARS:
        problem(f"时间线刻度「{tick_id}: {label}」过长（{len(label)} 字符，上限 {LATIN_TICK_MAX_CHARS}）")


def check_label_conciseness(label, location):
    if not label:
        return
    compact = re.sub(r"\s+", "", label)
    if is_cjk_text(label):
        if len(compact) > CJK_LABEL_MAX_CHARS:
            problem(f"{location} 称呼「{label}」过长（{len(compact)} 字，上限 {CJK_LABEL_MAX_CHARS} 字，请精简）")
    elif len(label) > LATIN_LABEL_MAX_CHARS:
        problem(f"{location} 称呼「{label}」过长（{len(label)} 字符，上限 {LATIN_LABEL_MAX_CHARS}，请精简）")


def raw_lines(path):
    if not path.exists():
        sys.exit(f"✗ 没有 {path.name}")
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            yield number, raw, stripped


def read_progress(meta):
    raw = meta.get("progress")
    if raw is None:
        return None, {}
    if not isinstance(raw, dict):
        problem("work.json 的 progress 必须是对象：{\"kind\": \"chapter\", \"ticks\": [...]}")
        return None, {}
    raw_kind = str(raw.get("kind", "")).strip()
    kind = PROGRESS_KINDS.get(raw_kind) or PROGRESS_KINDS.get(raw_kind.lower())
    if not kind:
        problem(f"work.json 的 progress.kind「{raw_kind}」无效，只能是 chapter / episode / act / date / custom")
    raw_ticks = raw.get("ticks")
    if not isinstance(raw_ticks, list) or not raw_ticks:
        problem("work.json 的 progress.ticks 必须是非空数组")
        return None, {}

    ticks = []
    tick_order = {}
    for index, item in enumerate(raw_ticks, 1):
        if not isinstance(item, dict):
            problem(f"work.json 的 progress.ticks 第 {index} 项必须是对象：{{\"id\": ..., \"label\": ...}}")
            continue
        tick_id = str(item.get("id", "")).strip()
        label = str(item.get("label", "")).strip()
        if not tick_id or not label:
            problem(f"work.json 的 progress.ticks 第 {index} 项缺少 id 或 label")
            continue
        if tick_id in tick_order:
            problem(f"work.json 的 progress.ticks 里刻度 id「{tick_id}」重复")
            continue
        check_tick_conciseness(label, tick_id)
        tick_order[tick_id] = len(ticks)
        ticks.append({"id": tick_id, "label": label})

    if not kind or not ticks:
        return None, {}
    return {"kind": kind, "ticks": ticks}, tick_order


def check_tick(tick_id, tick_order, location):
    if not tick_id:
        return None
    if not tick_order:
        problem(f"{location} 写了时间线刻度「{tick_id}」，但 work.json 里没有定义 progress")
        return None
    if tick_id not in tick_order:
        problem(f"{location} 引用了不存在的时间线刻度「{tick_id}」")
        return None
    return tick_id


def sort_segments(segments, tick_order):
    return sorted(segments, key=lambda item: -1 if item.get("from") is None else tick_order[item["from"]])


def read_groups(meta):
    raw = meta.get("groups")
    if raw is None:
        return [], set()
    if not isinstance(raw, list):
        problem("work.json 的 groups 必须是数组：[{\"id\": ..., \"name\": ..., \"color\": ...}]")
        return [], set()
    groups = []
    seen_ids = set()
    seen_names = set()
    used_colors = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            problem(f"work.json 的 groups 第 {index} 项必须是对象")
            continue
        raw_id = item.get("id")
        raw_name = item.get("name")
        gid = str(raw_id).strip() if raw_id is not None else ""
        name = str(raw_name).strip() if raw_name is not None else ""
        if not gid or not name:
            problem(f"work.json 的 groups 第 {index} 项缺少 id 或 name")
            continue
        if gid in seen_ids:
            problem(f"work.json 的 groups 里 id「{gid}」重复")
            continue
        norm_name = name.casefold()
        if norm_name in seen_names:
            problem(f"work.json 的 groups 里名称「{name}」重复")
            continue
        raw_color_val = item.get("color")
        raw_color = str(raw_color_val).strip().lower() if raw_color_val is not None else ""
        if raw_color and raw_color not in GROUP_COLORS:
            problem(f"work.json 的 groups「{name}」颜色「{raw_color}」无效，只能是 13 个系统色名")
            continue
        if not raw_color:
            raw_color = next((c for c in DEFAULT_GROUP_PALETTE if c not in used_colors), DEFAULT_GROUP_PALETTE[len(used_colors) % len(DEFAULT_GROUP_PALETTE)])
        seen_ids.add(gid)
        seen_names.add(norm_name)
        used_colors.append(raw_color)
        groups.append({"id": gid, "name": name, "color": raw_color})
    return groups, seen_ids


def read_people(path, tick_order, group_ids):
    people = []
    for number, _, line in raw_lines(path):
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 1 or len(parts) > 5 or not parts[0]:
            problem(f"{path.name}:{number} 应该是「名字 | 别名 | 简介 [| 首次出场刻度ID [| 分组ID]]」（简介里不能有「|」）")
            continue
        parts += [""] * (5 - len(parts))
        name, raw_aliases, bio_text, raw_first, raw_group = parts
        if any(ch in name for ch in "()（）"):
            problem(f"{path.name}:{number} 人物主名「{name}」含括号，请把别名移到第 2 列 aliases")
        aliases = [alias.strip() for alias in ALIAS_SEPARATORS.split(raw_aliases) if alias.strip()]
        first_appears = check_tick(raw_first, tick_order, f"{path.name}:{number}")
        group_id = None
        if raw_group:
            if not group_ids:
                problem(f"{path.name}:{number} 写了分组「{raw_group}」，但 work.json 里没有定义 groups")
            elif raw_group not in group_ids:
                problem(f"{path.name}:{number} 引用了不存在的分组「{raw_group}」")
            else:
                group_id = raw_group
        bio = [{"text": bio_text}] if bio_text else []
        people.append({"name": name, "aliases": aliases, "firstAppears": first_appears, "group": group_id, "bio": bio})

    names = [person["name"] for person in people]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        problem(f"人物重名（同名的两个人要用不同的主名区分，比如加上身份）：{'、'.join(duplicates)}")
    return people


def read_relations(path, names, tick_order):
    grouped = {}
    order = []
    for number, _, line in raw_lines(path):
        parts = [part.strip() for part in line.split("|")]
        if len(parts) == 2:
            parts.append("")
        if len(parts) < 3 or len(parts) > 4:
            problem(f"{path.name}:{number} 应该是「A > B | 大类 | 称呼」或「A > B | 大类 | 称呼 | 生效刻度ID」")
            continue
        if len(parts) == 3:
            parts.append("")
        ends, category, labels, raw_tick = parts
        symmetric = "=" in ends
        a, _, b = (end.strip() for end in ends.partition("=" if symmetric else ">"))
        if not symmetric and ">" not in ends:
            problem(f"{path.name}:{number} 两端之间要用「>」或「=」")
            continue
        missing = [name for name in (a, b) if name not in names]
        if missing:
            problem(f"{path.name}:{number} people.txt 里没有这个人物：{'、'.join(missing)}")
            continue
        if a == b:
            problem(f"{path.name}:{number} 两端是同一个人")
            continue
        if category not in CATEGORIES:
            problem(f"{path.name}:{number} 不认识的大类「{category}」，只能是 亲属 / 情感 / 敌对 / 从属 / 社交 / 其他")
            continue
        tick_id = check_tick(raw_tick, tick_order, f"{path.name}:{number}")
        if raw_tick and tick_id is None:
            continue

        label, _, reverse = (text.strip() for text in labels.partition("/"))
        label = label or None
        reverse = None if symmetric else (reverse or None)
        if not label:
            problem(f"{path.name}:{number} 缺少称呼")
        if not symmetric and not reverse:
            problem(f"{path.name}:{number} 非对称关系「{a} > {b}」缺少反向称呼（请用「正向 / 反向」写全，或对称关系改用 =）")
        check_label_conciseness(label, f"{path.name}:{number}")
        if reverse:
            check_label_conciseness(reverse, f"{path.name}:{number}")

        pair = frozenset((a, b))
        entry = {
            "line": number,
            "a": a,
            "b": b,
            "category": CATEGORIES[category],
            "symmetric": symmetric,
            "label": label,
            "reverse": reverse,
            "from": tick_id,
        }
        if pair not in grouped:
            grouped[pair] = [entry]
            order.append(pair)
        else:
            if not tick_order:
                first_line = grouped[pair][0]["line"]
                problem(f"{path.name}:{number} {a} 和 {b} 之间已经有一根线了（第 {first_line} 行），多层关系用「 · 」写在同一行")
                continue
            existing_same = next((item for item in grouped[pair] if item["from"] == tick_id), None)
            if existing_same:
                tick_desc = f"刻度「{tick_id}」" if tick_id else "最开始"
                problem(f"{path.name}:{number} {a} 和 {b} 在{tick_desc}已经写过关系（第 {existing_same['line']} 行）")
                continue
            grouped[pair].append(entry)

    relations = []
    for pair in order:
        items = grouped[pair]
        if tick_order:
            items = sort_segments(items, tick_order)
        all_symmetric = all(item["symmetric"] for item in items)
        # 基准方向：优先取第一条有方向记录的 (from=b, to=a)，否则取第一条的 (a, b)。
        directed = next((item for item in items if not item["symmetric"]), None)
        if all_symmetric:
            base_from, base_to = items[0]["a"], items[0]["b"]
        else:
            base_from, base_to = directed["b"], directed["a"]

        segments = []
        for item in items:
            seg = {"category": item["category"]}
            if item["from"] is not None:
                seg["from"] = item["from"]
            if all_symmetric:
                if item["label"]:
                    seg["label"] = item["label"]
            elif item["symmetric"]:
                # 关系整体不对称，但当前分段对称：两方向写相同称呼。
                if item["label"]:
                    seg["label"] = item["label"]
                    seg["reverseLabel"] = item["label"]
            else:
                # 「A 是 B 的 X / B 是 A 的 Y」对应 from=B → to=A。
                if item["b"] == base_from and item["a"] == base_to:
                    if item["label"]:
                        seg["label"] = item["label"]
                    if item["reverse"]:
                        seg["reverseLabel"] = item["reverse"]
                else:
                    if item["reverse"]:
                        seg["label"] = item["reverse"]
                    if item["label"]:
                        seg["reverseLabel"] = item["label"]
            segments.append(seg)

        relations.append({
            "from": base_from,
            "to": base_to,
            "symmetric": all_symmetric,
            "segments": segments,
        })
    return relations


def heic(path, size, square):
    """PNG/JPEG → HEIC 字节。头像正方形 512，封面长边 1600。"""
    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()
    image = Image.open(path).convert("RGB")
    if square:
        side = min(image.size)
        left, top = (image.width - side) // 2, (image.height - side) // 2
        image = image.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)
    else:
        image.thumbnail((size, size), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="HEIF", quality=80)
    return buffer.getvalue()


def file_name(name):
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "未命名"


def main():
    args = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
    check_only = "--check" in sys.argv
    if len(args) != 1:
        sys.exit("用法：build_clew.py <工作目录> [--check]")
    work = Path(args[0]).expanduser().resolve()
    work_file = work / "work.json"
    if not work_file.exists():
        sys.exit(f"✗ 没有 {work_file}")
    meta = json.loads(work_file.read_text(encoding="utf-8"))
    if not meta.get("name"):
        problem("work.json 缺少 name")
    else:
        check_title_purity(str(meta["name"]).strip())

    progress, tick_order = read_progress(meta)
    groups, group_ids = read_groups(meta)
    people = read_people(work / "people.txt", tick_order, group_ids)
    names = {person["name"] for person in people}
    relations = read_relations(work / "relations.txt", names, tick_order)

    # 精品质量门禁：时间线有效性、别名、影视头像覆盖率
    if progress:
        fa_distinct = len({p["firstAppears"] for p in people if p["firstAppears"]})
        if len(people) >= 10 and fa_distinct <= 1:
            problem("开启了时间线，但所有人物都在同一刻度出场（空壳时间线）；纯静态谱系请去掉 progress")
        multi_seg = sum(1 for r in relations if len(r["segments"]) > 1)
        if multi_seg == 0:
            problem("开启了时间线，但没有任何关系演变分段；纯静态谱系请去掉 progress，剧情类请补充关键关系演变")
    if len(people) >= 15 and not any(p["aliases"] for p in people):
        problem("所有人物均未填写别名（aliases），请为重要人物补全常见别名方便搜索")

    images = work / "images"
    known_images = {path.stem for path in images.glob("*.png")} if images.exists() else set()
    strays = sorted(known_images - names - {Path(COVER_FILE).stem})
    if strays:
        problem(f"images/ 里这些图片对不上人物（改名后记得改图片名或 images.tsv）：{'、'.join(strays)}")

    tags_lower = {str(t).strip().lower() for t in (meta.get("tags") or [])}
    is_screen_only = bool(tags_lower & SCREEN_TAGS) and not bool(tags_lower & LIT_TAGS)
    if is_screen_only:
        missing_av = [p["name"] for p in people if p["name"] not in known_images]
        if missing_av:
            sample = "、".join(missing_av[:8])
            suffix = f" 等 {len(missing_av)} 人" if len(missing_av) > 8 else ""
            problem(f"影视/动画作品必须 100% 配齐剧照头像，当前缺少：{sample}{suffix}")

    if problems:
        print(f"✗ 有 {len(problems)} 处要改：")
        for line in problems:
            print(f"  {line}")
        sys.exit(1)

    connected = {name for relation in relations for name in (relation["from"], relation["to"])}
    isolated = [person["name"] for person in people if person["name"] not in connected]
    without_avatar = [person["name"] for person in people if person["name"] not in known_images]
    progress_summary = f"，{len(progress['ticks'])} 个时间线刻度" if progress else ""

    if check_only:
        print(f"✓ 检查通过：{len(people)} 个人物，{len(relations)} 根线{progress_summary}，{len(people) - len(without_avatar)} 个有头像")
        if isolated:
            print(f"! 没有任何关系的人物：{'、'.join(isolated)}")
        return

    if not meta.get("id"):
        meta["id"] = str(uuid.uuid4()).upper()
    meta["revision"] = int(meta.get("revision", 0)) + 1
    namespace = uuid.UUID(meta["id"])
    ids = {person["name"]: str(uuid.uuid5(namespace, "person:" + person["name"])).upper() for person in people}

    files = {}
    people_json = []
    for person in people:
        entry = {"id": ids[person["name"]], "name": person["name"]}
        if person["aliases"]:
            entry["aliases"] = person["aliases"]
        if person["name"] in known_images:
            entry["avatar"] = f"images/{entry['id']}.heic"
            files[entry["avatar"]] = heic(images / f"{person['name']}.png", AVATAR_SIZE, square=True)
        if person["firstAppears"]:
            entry["firstAppears"] = person["firstAppears"]
        if person["group"]:
            entry["group"] = person["group"]
        if person["bio"]:
            entry["bio"] = person["bio"]
        people_json.append(entry)

    relations_json = []
    for relation in relations:
        source, target = ids[relation["from"]], ids[relation["to"]]
        key = "relation:" + "|".join(sorted((relation["from"], relation["to"])))
        relations_json.append({
            "id": str(uuid.uuid5(namespace, key)).upper(),
            "from": source,
            "to": target,
            "symmetric": relation["symmetric"],
            "segments": relation["segments"],
        })

    clew = {"id": str(uuid.uuid5(namespace, "clew")).upper(), "name": meta["name"]}
    if meta.get("summary"):
        clew["summary"] = meta["summary"]
    if meta.get("tags"):
        clew["tags"] = meta["tags"]
    if (images / COVER_FILE).exists():
        clew["cover"] = "images/cover.heic"
        files["images/cover.heic"] = heic(images / COVER_FILE, COVER_LONG_EDGE, square=False)
    if progress:
        clew["progress"] = progress
    if groups:
        clew["groups"] = groups
    clew["people"] = people_json
    clew["relations"] = relations_json

    manifest = {"format": "clew", "version": 1,
                "exportedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "origin": {"clewId": meta["id"], "revision": meta["revision"], "author": ""}}

    out = work / f"{file_name(meta['name'])}.clew"
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2), zipfile.ZIP_DEFLATED)
        archive.writestr("clew.json", json.dumps(clew, ensure_ascii=False, indent=2), zipfile.ZIP_DEFLATED)
        for path, data in sorted(files.items()):
            archive.writestr(path, data, zipfile.ZIP_STORED)
    work_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"✓ {out}")
    print(f"  {len(people_json)} 个人物，{len(relations_json)} 根线{progress_summary}，"
          f"{len(people_json) - len(without_avatar)} 个有头像，第 {meta['revision']} 版，{out.stat().st_size // 1024} KB")
    if without_avatar:
        print(f"! 没有头像（显示名字首字）：{'、'.join(without_avatar)}")
    if isolated:
        print(f"! 没有任何关系的人物：{'、'.join(isolated)}")
    if len(people_json) > COMFORTABLE_PEOPLE:
        print(f"! 人物超过 {COMFORTABLE_PEOPLE} 个，在较旧的手机上全景可能会卡")


if __name__ == "__main__":
    main()
