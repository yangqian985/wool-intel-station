#!/usr/bin/env python3
"""
云端/本地通用实时羊毛数据生成器 (scripts/update_live_deals.py)
- 零第三方依赖（仅 Python 3.10+ 标准库）
- 适配 GitHub Actions 每 30 分钟自动更新 & 本机手动/定时调用
- 生成与 yangqian.cv (index.html) RAW_SOURCES_POOL 结构完全兼容的 live-deals.json
- 自动去重、过滤过期与推广、精准识别 Free S&H 与真实标价、严格包含 5 项必填信息
"""

import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "live-deals.json"
TZ_CN = dt.timezone(dt.timedelta(hours=8))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

SPAM_KEYWORDS = [
    "抽奖", "助力", "砍一刀", "拼团", "拉新", "拉人", "返利", "代充", "代下",
    "收一个", "求购", "出一台", "出个", "出一个", "【出】", "[出]", "明盘", "溢价", "闲鱼", "转出", "出租",
    "合租", "拼车", "发车", "开车", "求推荐", "求免费", "求问", "求解", "求个", "问一下", "请问", "求助",
    "解答", "怎么选", "靠谱吗", "合适吗", "要等多久", "翻车", "避雷", "人机验证",
    "有大佬", "怎么回事", "为什么", "挂了吗", "无法使用", "aff", "邀请返佣",
    "sweepstakes", "raffle", "giveaway entry", "enter to win", "win a ",
]

RESALE_TITLE_RE = re.compile(
    r"^\s*[\[\【\(]?出[\]\】\)\s]|(\d+\s*出一个)|(\d+\s*[rR元刀]\s*出)|(出\s*[\d.]+\s*[rR元刀])",
    re.I,
)

CARD_WARNING_KEYWORDS = [
    "绑卡", "信用卡", "credit card", "visa", "mastercard", "自动续费", "auto-renew",
    "首月", "试用后扣费", "需充值", "需开通会员",
]


def fix_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def now_cn() -> dt.datetime:
    return dt.datetime.now(TZ_CN)


def fmt_cn(d: Optional[dt.datetime]) -> str:
    if not d:
        return "以官方页面为准"
    return d.astimezone(TZ_CN).strftime("%Y-%m-%d %H:%M (UTC+8)")


def parse_dt(value: Optional[str]) -> Optional[dt.datetime]:
    if not value or value in ("N/A", "null", "None"):
        return None
    s = value.strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(TZ_CN)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc).astimezone(TZ_CN)
        except Exception:
            continue
    try:
        d = email.utils.parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(TZ_CN)
    except Exception:
        return None


def strip_html(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"<[^>]+>", " ", text)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def norm_key(title: str) -> str:
    s = title.lower()
    s = re.sub(r"\((epic games|steam|gog|xbox|pc|playstation|switch|free|giveaway)\)", " ", s)
    s = re.sub(r"\b(giveaway|free|limited time|100% off|promo)\b", " ", s)
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)
    return s[:64]


def strip_shipping(text: str) -> str:
    return re.sub(
        r"\b(free\s+(s&h|s\s*&\s*h|shipping|delivery|returns|pickup|trial|gift\s+with\s+purchase))\b",
        " ",
        text,
        flags=re.I,
    )


def extract_nonzero_price(title: str) -> Optional[str]:
    for m in re.finditer(r"(?:\$|USD\s*|¥|￥)\s*(\d+(?:\.\d{1,2})?)|(\d+(?:\.\d{1,2})?)\s*元", title, re.I):
        raw = m.group(0).strip()
        num_str = m.group(1) or m.group(2)
        try:
            if float(num_str) > 0:
                return raw
        except ValueError:
            pass
    return None


def is_spam(text: str, title: str = "") -> bool:
    t = text.lower()
    if any(k.lower() in t for k in SPAM_KEYWORDS):
        return True
    if title and RESALE_TITLE_RE.search(title):
        return True
    return False


def fmt_short_cn(d: Optional[dt.datetime]) -> str:
    if not d:
        return ""
    return d.astimezone(TZ_CN).strftime("%m-%d %H:%M")


def fmt_iso_utc(d: Optional[dt.datetime]) -> str:
    target = d or now_cn()
    return target.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def map_site_category(title: str, content: str, default_cat: str) -> Tuple[str, str]:
    """Return (site_category, source_channel) matching index.html CATEGORIES & SCAN_CHANNELS."""
    def _match(t: str) -> Optional[Tuple[str, str]]:
        if any(k in t for k in ["话费", "流量", "联通", "移动", "电信", "充话费"]):
            return ("话费充值", "银行支付线报")
        if any(k in t for k in ["立减金", "银联", "云闪付", "建行", "工行", "农行", "招行", "中行", "支付宝红包", "微信立减金"]):
            return ("银行支付", "银行支付线报")
        if any(k in t for k in ["token", "api", "openai", "claude", "gemini", "deepseek", "openrouter", "llm", "大模型", "ai会员", "chatgpt", "免费模型"]):
            return ("AI工具", "开源羊毛榜")
        if any(k in t for k in ["域名", "domain", "免费域名", "域名注册", "域名续费", "tld", "namesilo", "porkbun", "registrar", "dns"]):
            return ("域名优惠", "出海基建监控")
        if any(k in t for k in ["vps", "云服务器", "oracle", "cloudflare", "aws", "gcp", "azure", "服务器", "hosting", "serverless", "数据库", "小鸡"]):
            return ("VPS服务器", "出海基建监控")
        if any(k in t for k in ["steam", "epic", "gog", "xbox", "itch.io", "游戏", "dlc", "giveaway"]):
            return ("游戏限免", "游戏商店监控")
        if any(k in t for k in ["限免", "软件", "网盘", "会员", "兑换码", "激活码", "license", "macos", "windows"]):
            return ("会员免费", "官网直连")
        if any(k in t for k in ["iphone", "ipad", "laptop", "power bank", "camera", "ssd", "gpu", "switch", "耳机", "手机", "充电宝"]):
            return ("数码家电", "国内大促监控")
        if any(k in t for k in ["京东", "淘宝", "天猫", "拼多多", "amazon", "walmart", "ebay", "优惠券", "神价", "满减", "off"]):
            return ("电商大促", "国内大促监控")
        return None

    return _match(title.lower()) or _match(content.lower()) or (default_cat, "官网直连")


def http_get(url: str, timeout: int = 15, extra_headers: Optional[Dict[str, str]] = None) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def parse_rss(xml_text: str) -> List[Dict[str, Any]]:
    root = ET.fromstring(xml_text)
    out = []
    for item in root.findall(".//item"):
        out.append({
            "title": (item.findtext("title") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "desc": strip_html(item.findtext("description") or ""),
            "pub": parse_dt(item.findtext("pubDate")),
        })
    if not out:
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall(".//a:entry", ns):
            link_el = entry.find("a:link", ns)
            out.append({
                "title": (entry.findtext("a:title", default="", namespaces=ns) or "").strip(),
                "link": (link_el.attrib.get("href", "") if link_el is not None else "").strip(),
                "desc": strip_html(entry.findtext("a:summary", default="", namespaces=ns) or ""),
                "pub": parse_dt(entry.findtext("a:updated", default="", namespaces=ns)),
            })
    return out


def make_web_item(
    *,
    item_id: str,
    dedupe_key: str,
    source_id: str,
    source_channel: str,
    platform: str,
    category: str,
    trust_level: str,
    heat: int,
    title: str,
    summary: str,
    claim_conditions: str,
    deadline_iso: Optional[str],
    deadline_label: str,
    url: str,
    potential_cost: str,
    zero_cost: bool,
    no_card: bool,
    savings_display: str,
    original_price: str = "以官方页面为准",
    region: str = "以活动页面说明为准",
    published_dt: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    pub = published_dt or now_cn()
    return {
        "id": item_id,
        "dedupeKey": dedupe_key,
        "sourceId": source_id,
        "sourceChannel": source_channel,
        "platform": platform,
        "category": category,
        "trustLevel": trust_level,
        "mergedSources": 1,
        "heat": max(60, min(99, heat)),
        "title": title,
        "savingsDisplay": savings_display,
        "savingsRmb": 0,
        "savingsUncertain": True,
        "code": None,
        "inviteMeta": None,
        "isLiveFeed": True,
        "publishedAt": fmt_iso_utc(pub),
        "publishedAtCn": fmt_short_cn(pub),
        "firstSeenAt": fmt_iso_utc(now_cn()),
        "restrictions": {
            "region": region,
            "student": "无需学生资格（以活动说明为准）",
            "card": "免绑卡" if no_card else "可能涉及绑卡/支付方式验证，请核实",
            "autoRenew": "无自动续费（涉及登录/付款须本人确认）" if zero_cost else "请核对最终结算金额与续费条款",
            "watermark": "无",
            "commercial": "以官方条款为准",
            "originalPrice": original_price,
        },
        "steps": [
            f"活动内容：{summary}",
            f"领取条件：{claim_conditions}",
            f"截止时间：{deadline_label}",
        ],
        "pitfall": f"潜在费用：{potential_cost}。安全提示：涉及账号登录、付款和个人信息时必须由本人确认。",
        "expiresAt": deadline_iso,
        "longTermLabel": deadline_label,
        "url": url,
    }


def collect_epic() -> List[Dict[str, Any]]:
    body = http_get(
        "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions?locale=zh-CN&country=CN&allowCountries=CN"
    )
    elements = json.loads(body).get("data", {}).get("Catalog", {}).get("searchStore", {}).get("elements", [])
    now = now_cn()
    items = []
    for el in elements:
        title = (el.get("title") or "").strip()
        if not title:
            continue
        slug = el.get("productSlug") or ""
        if not slug or slug == "[]":
            maps = (el.get("catalogNs") or {}).get("mappings") or []
            if maps and isinstance(maps[0], dict):
                slug = maps[0].get("pageSlug") or ""
        url = f"https://store.epicgames.com/zh-CN/p/{slug.split('/')[0]}" if (slug and slug != "[]") else "https://store.epicgames.com/zh-CN/free-games"
        promos = el.get("promotions") or {}

        for grp in promos.get("promotionalOffers") or []:
            for offer in grp.get("promotionalOffers", []):
                if (offer.get("discountSetting") or {}).get("discountPercentage") != 0:
                    continue
                end_dt = parse_dt(offer.get("endDate"))
                start_dt = parse_dt(offer.get("startDate"))
                if end_dt and end_dt <= now:
                    continue
                dk = f"live-game-{norm_key(title)}"
                items.append(make_web_item(
                    item_id=f"live-epic-{hashlib.md5(dk.encode()).hexdigest()[:10]}",
                    dedupe_key=dk,
                    source_id="epic",
                    source_channel="游戏商店监控",
                    platform="Epic Games",
                    category="游戏限免",
                    trust_level="官网权威",
                    heat=97,
                    title=f"【实时喜加一】Epic 免费领《{title}》（永久入库）",
                    summary=f"Epic Games 官方商店当前 100% 限免游戏《{title}》，0 元领取永久入库。",
                    claim_conditions="登录个人 Epic Games 账号，点击「获取」完成 0 元订单即可（涉及登录须本人确认）。",
                    deadline_iso=end_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if end_dt else None,
                    deadline_label=fmt_cn(end_dt),
                    url=url,
                    potential_cost="0 元（零成本、免绑卡、永久入库）",
                    zero_cost=True,
                    no_card=True,
                    savings_display="0 元永久入库",
                    original_price="限免期间 ¥0",
                    region="国区/全球支持",
                    published_dt=start_dt or now,
                ))

        for grp in promos.get("upcomingPromotionalOffers") or []:
            for offer in grp.get("promotionalOffers", []):
                if (offer.get("discountSetting") or {}).get("discountPercentage") != 0:
                    continue
                start_dt = parse_dt(offer.get("startDate"))
                end_dt = parse_dt(offer.get("endDate"))
                if not start_dt or (start_dt - now).total_seconds() > 48 * 3600:
                    continue
                dk = f"live-epic-up-{norm_key(title)}"
                items.append(make_web_item(
                    item_id=f"live-epicup-{hashlib.md5(dk.encode()).hexdigest()[:10]}",
                    dedupe_key=dk,
                    source_id="epic",
                    source_channel="游戏商店监控",
                    platform="Epic Games",
                    category="游戏限免",
                    trust_level="官网权威",
                    heat=89,
                    title=f"【即将限免】Epic 神秘游戏预告：{title}",
                    summary=f"Epic Games 将于 {fmt_cn(start_dt)} 解锁下一款限免游戏：{title}。",
                    claim_conditions=f"在 {fmt_cn(start_dt)} 后登录个人 Epic 账号免费领取。",
                    deadline_iso=end_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if end_dt else None,
                    deadline_label=f"开放：{fmt_cn(start_dt)} ｜ 截止：{fmt_cn(end_dt)}",
                    url=url,
                    potential_cost="0 元（免绑卡）",
                    zero_cost=True,
                    no_card=True,
                    savings_display="即将 0 元领",
                    original_price="限免 ¥0",
                    region="国区/全球支持",
                    published_dt=(start_dt - dt.timedelta(hours=24)) if start_dt else now,
                ))
    return items


def _is_truly_free_or_model(m: Dict[str, Any]) -> bool:
    mid = m.get("id") or ""
    pricing = m.get("pricing") or {}
    for f in ("prompt", "completion", "request", "image", "audio", "web_search", "internal_reasoning"):
        v = pricing.get(f)
        if v is not None and str(v).strip() != "":
            try:
                if float(v) > 0:
                    return False
            except ValueError:
                return False
    return mid.endswith(":free") or (
        pricing.get("prompt") is not None and float(pricing.get("prompt", 1)) == 0
        and pricing.get("completion") is not None and float(pricing.get("completion", 1)) == 0
    )


def collect_openrouter() -> List[Dict[str, Any]]:
    data = json.loads(http_get("https://openrouter.ai/api/v1/models")).get("data", [])
    free_models = [m for m in data if _is_truly_free_or_model(m)]
    free_models.sort(key=lambda x: x.get("created") or 0, reverse=True)
    total_free = len(free_models)
    items = []
    for idx, m in enumerate(free_models[:8]):
        mid = m["id"]
        name = m.get("name") or mid
        ctx = m.get("context_length") or 0
        created_ts = m.get("created")
        created_dt = dt.datetime.fromtimestamp(float(created_ts), tz=dt.timezone.utc).astimezone(TZ_CN) if created_ts else now_cn()
        dk = f"live-or-{norm_key(mid)}"
        items.append(make_web_item(
            item_id=f"live-or-{hashlib.md5(dk.encode()).hexdigest()[:10]}",
            dedupe_key=dk,
            source_id="openrouter",
            source_channel="官网直连",
            platform="OpenRouter",
            category="AI工具",
            trust_level="官网权威",
            heat=95 - min(idx, 6),
            title=f"【实时免费 API】OpenRouter：{name}（全字段 $0）",
            summary=f"模型 `{mid}`，上下文 {ctx:,} tokens，输入/输出/请求费率全部实测为 $0（当前在架共 {total_free} 个零费率模型）。",
            claim_conditions="登录个人 OpenRouter 账号创建 API Key 后调用（免绑卡；遵守免费层速率限制）。",
            deadline_iso=None,
            deadline_label="长期有效（平台可能动态调整免费模型名单）",
            url=f"https://openrouter.ai/{mid.replace(':free', '')}",
            potential_cost="0 元（零成本、免绑卡）",
            zero_cost=True,
            no_card=True,
            savings_display="API 0 费率",
            original_price="$0 / 1M tokens",
            region="需海外网络环境",
            published_dt=created_dt,
        ))
    return items


def collect_free_for_dev() -> List[Dict[str, Any]]:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    commits = []
    if token:
        body = http_get(
            "https://api.github.com/repos/ripienaar/free-for-dev/commits?per_page=8",
            extra_headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        commits = json.loads(body)
    else:
        proc = subprocess.run(
            ["gh", "api", "repos/ripienaar/free-for-dev/commits?per_page=8"],
            capture_output=True,
            timeout=20,
        )
        if proc.returncode == 0:
            commits = json.loads(proc.stdout.decode("utf-8", "replace"))
        else:
            body = http_get(
                "https://api.github.com/repos/ripienaar/free-for-dev/commits?per_page=8",
                extra_headers={"Accept": "application/vnd.github+json"},
            )
            commits = json.loads(body)

    now = now_cn()
    items = []
    for c in commits:
        msg = (c.get("commit", {}).get("message") or "").strip()
        first = msg.splitlines()[0].strip() if msg else ""
        if not first or any(k in first.lower() for k in ("typo", "broken link", "remove ", "delete ", "dead link", "alphabetical")):
            continue
        cdt = parse_dt(c.get("commit", {}).get("author", {}).get("date"))
        if cdt and (now - cdt).total_seconds() > 14 * 86400:
            continue
        cat, ch = map_site_category(first, msg, "VPS服务器")
        if cat not in ("AI工具", "VPS服务器", "域名优惠", "海外工具"):
            cat, ch = "VPS服务器", "出海基建监控"
        dk = f"live-ffd-{norm_key(first)}"
        items.append(make_web_item(
            item_id=f"live-ffd-{hashlib.md5(dk.encode()).hexdigest()[:10]}",
            dedupe_key=dk,
            source_id="free_for_dev",
            source_channel=ch,
            platform="Free-for-Dev",
            category=cat,
            trust_level="多源互证",
            heat=84,
            title=f"【Free-for-Dev 上新】{first[:80]}",
            summary=f"开源开发者免费云/基础设施清单 ripienaar/free-for-dev 最新合并变更：{first}。",
            claim_conditions="点开 GitHub Commit 详情查看服务官网与免费层条款，再按需注册。",
            deadline_iso=None,
            deadline_label="长期 Free Tier（以服务商官网为准）",
            url=c.get("html_url") or "https://github.com/ripienaar/free-for-dev",
            potential_cost="0 元免费层（部分海外云厂商注册时可能需要验证手机或信用卡，使用前请核实）",
            zero_cost=True,
            no_card=True,
            savings_display="免费层上新",
            original_price="Free Tier $0",
            region="全球/海外为主",
            published_dt=cdt or now,
        ))
    return items[:6]


def collect_gamerpower() -> List[Dict[str, Any]]:
    data = json.loads(http_get("https://www.gamerpower.com/api/giveaways?sort-by=date"))
    if not isinstance(data, list):
        return []
    now = now_cn()
    items = []
    for g in data[:20]:
        if g.get("status") != "Active":
            continue
        if (g.get("type") or "") not in ("Game", "Early Access"):
            continue
        title = (g.get("title") or "").strip()
        end_dt = parse_dt(g.get("end_date"))
        pub_dt = parse_dt(g.get("published_date"))
        if end_dt and end_dt <= now:
            continue
        worth = (g.get("worth") or "N/A").strip()
        platforms = (g.get("platforms") or "").strip()
        dk = f"live-game-{norm_key(title)}"
        instr = strip_html(g.get("instructions") or "打开官方商店页面登录账号免费领取。")
        items.append(make_web_item(
            item_id=f"live-gp-{g.get('id')}",
            dedupe_key=dk,
            source_id="gamerpower",
            source_channel="游戏商店监控",
            platform=platforms.split(",")[0].strip() or "GamerPower",
            category="游戏限免",
            trust_level="知名媒体",
            heat=91 if end_dt else 84,
            title=f"【实时限免】{title}" + (f"（原价 {worth}）" if worth != "N/A" else ""),
            summary=f"{platforms} 平台 100% 限免游戏：{title}。",
            claim_conditions=f"{instr[:140]}（涉及登录账号须本人确认）。",
            deadline_iso=end_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if end_dt else None,
            deadline_label=fmt_cn(end_dt) if end_dt else "随时结束（以商店页面为准）",
            url=g.get("open_giveaway_url") or "https://www.gamerpower.com/",
            potential_cost="0 元（免绑卡、100% 限免）",
            zero_cost=True,
            no_card=True,
            savings_display=f"省 {worth}" if worth != "N/A" else "0 元免费领",
            original_price=worth if worth != "N/A" else "限免 ¥0",
            region="全球支持",
            published_dt=pub_dt or now,
        ))
    return items[:12]


def collect_v2ex() -> List[Dict[str, Any]]:
    now = now_cn()
    max_age = 14 * 86400
    items = []
    for node in ("deals", "free"):
        topics = json.loads(http_get(f"https://www.v2ex.com/api/topics/show.json?node_name={node}"))
        for t in topics[:20]:
            title = (t.get("title") or "").strip()
            content = strip_html(t.get("content") or "")
            created = float(t.get("created") or now.timestamp())
            if (now.timestamp() - created) > max_age:
                continue
            combined = f"{title} {content}"
            if is_spam(combined, title):
                continue
            if not any(k in combined.lower() for k in ("免费", "0元", "0 元", "白嫖", "限免", "送", "立减", "话费", "流量", "额度", "优惠", "领")):
                continue
            cat, ch = map_site_category(title, content, "会员免费" if node == "free" else "电商大促")
            price = extract_nonzero_price(strip_shipping(title))
            zero_cost = (price is None) and any(k in title.lower() for k in ("免费", "0元", "0 元", "白嫖", "限免", "白送", "送"))
            no_card = not any(w in combined.lower() for w in ("绑卡", "信用卡", "credit card"))
            cost_desc = "0 元（零成本免绑卡；请核对官方路径）" if (zero_cost and no_card) else (
                f"参考标价 {price}（非零成本，下单前请核对）" if price else "以官方活动说明为准"
            )
            created_dt = dt.datetime.fromtimestamp(created, tz=dt.timezone.utc).astimezone(TZ_CN)
            dk = f"live-v2ex-{norm_key(title)}"
            items.append(make_web_item(
                item_id=f"live-v2ex-{t.get('id')}",
                dedupe_key=dk,
                source_id="v2ex",
                source_channel=ch,
                platform=f"V2EX /{node}",
                category=cat,
                trust_level="线报未验证",
                heat=88 if zero_cost else 78,
                title=f"【社区实时】{title}",
                summary=(content[:120] + "…") if len(content) > 120 else (content or title),
                claim_conditions="打开 V2EX 原帖核对官方活动入口后再自行参与，切勿向第三方泄露个人敏感信息。",
                deadline_iso=None,
                deadline_label="社区爆料时效性强，以官方页面为准",
                url=t.get("url") or f"https://www.v2ex.com/t/{t.get('id')}",
                potential_cost=cost_desc,
                zero_cost=zero_cost,
                no_card=no_card,
                savings_display="0 元免费领" if zero_cost else (f"参考价 {price}" if price else "社区优惠"),
                original_price=price or "0 元 / 见原帖",
                region="中国大陆/见原帖",
                published_dt=created_dt,
            ))
        time.sleep(0.4)
    return items[:12]


def collect_rss_source(source_id: str, url: str, platform: str, default_cat: str, must_kw: List[str], max_items: int = 8) -> List[Dict[str, Any]]:
    entries = parse_rss(http_get(url))
    now = now_cn()
    items = []
    for e in entries[:30]:
        title, link, desc = e["title"], e["link"], e["desc"]
        if not title or not link:
            continue
        pub = e["pub"] or now
        if (now - pub).total_seconds() > 72 * 3600:
            continue
        combined = f"{title} {desc}"
        if is_spam(combined, title):
            continue
        if must_kw and not any(k.lower() in combined.lower() for k in must_kw):
            continue
        cat, ch = map_site_category(title, desc, default_cat)
        cleaned_title = strip_shipping(title)
        price = extract_nonzero_price(cleaned_title)
        zero_cost = (price is None) and (
            any(k in cleaned_title.lower() for k in ("免费", "0元", "限免", "白嫖", "$0", "100% off"))
            or bool(re.search(r"\bfree\b", cleaned_title.lower()))
        )
        no_card = not any(w in combined.lower() for w in ("绑卡", "信用卡", "credit card"))
        cost_desc = "0 元（零成本免绑卡）" if (zero_cost and no_card) else (
            f"非零成本（参考标价 {price}，属于特价/折扣，下单付款须本人核实）" if price else "以官方页面为准"
        )
        dk = f"live-rss-{norm_key(title)}"
        items.append(make_web_item(
            item_id=f"live-rss-{hashlib.md5(link.encode()).hexdigest()[:10]}",
            dedupe_key=dk,
            source_id=source_id,
            source_channel=ch,
            platform=platform,
            category=cat,
            trust_level="知名媒体" if platform in ("小众软件", "Slickdeals", "LowEndBox") else "线报未验证",
            heat=90 if zero_cost else 76,
            title=f"【{platform}】{title}",
            summary=(desc[:120] + "…") if len(desc) > 120 else (desc or title),
            claim_conditions="点开来源页核实官方领取路径与规则后再操作。",
            deadline_iso=None,
            deadline_label="以官方页面为准（限时活动随时结束）",
            url=link,
            potential_cost=cost_desc,
            zero_cost=zero_cost,
            no_card=no_card,
            savings_display="0 元限免" if zero_cost else (f"特价 {price}" if price else "优惠情报"),
            original_price=price or "限免 / 见详情",
            region="以官方说明为准",
            published_dt=pub,
        ))
        if len(items) >= max_items:
            break
    return items


def collect_xianbao_optional() -> List[Dict[str, Any]]:
    for url in ("https://new.xianbao.fun/api/v1/rank", "https://new.xianbao.fun/api/v1/feed"):
        body = http_get(url, timeout=8)
        payload = json.loads(body)
        records = payload if isinstance(payload, list) else (payload.get("data") or payload.get("items") or [])
        items = []
        for rec in records[:15]:
            if not isinstance(rec, dict):
                continue
            title = (rec.get("title") or rec.get("name") or "").strip()
            link = (rec.get("url") or rec.get("link") or "https://new.xianbao.fun/").strip()
            if not title:
                continue
            desc = strip_html(str(rec.get("content") or rec.get("desc") or title))
            if is_spam(f"{title} {desc}", title):
                continue
            cat, ch = map_site_category(title, desc, "银行支付")
            price = extract_nonzero_price(strip_shipping(title))
            zero_cost = (price is None) and any(k in title.lower() for k in ("免费", "0元", "0 元", "白嫖", "立减金", "限免"))
            pub_dt = parse_dt(str(rec.get("datetime") or rec.get("created_at") or rec.get("time") or "")) or now_cn()
            dk = f"live-xb-{norm_key(title)}"
            items.append(make_web_item(
                item_id=f"live-xb-{hashlib.md5(dk.encode()).hexdigest()[:10]}",
                dedupe_key=dk,
                source_id="xianbao",
                source_channel=ch,
                platform="线报酷",
                category=cat,
                trust_level="多源互证",
                heat=92 if zero_cost else 82,
                title=f"【线报酷】{title}",
                summary=desc[:120],
                claim_conditions="打开线报酷条目跳转官方活动页面参与（登录/领券/支付须本人确认）。",
                deadline_iso=None,
                deadline_label="线报时效短，以活动官方页面为准",
                url=link,
                potential_cost="0 元（免绑卡）" if zero_cost else (f"参考价 {price}" if price else "以官方页面为准"),
                zero_cost=zero_cost,
                no_card=True,
                savings_display="0 元免费领" if zero_cost else (f"特价 {price}" if price else "线报优惠"),
                original_price=price or "见官方页",
                region="中国大陆",
                published_dt=pub_dt,
            ))
        return items
    return []


def load_previous_items() -> List[Dict[str, Any]]:
    if not OUT_PATH.exists():
        return []
    try:
        data = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        items = data.get("items")
        return items if isinstance(items, list) else []
    except Exception:
        return []


def build_payload() -> Dict[str, Any]:
    now = now_cn()
    prev_items = load_previous_items()
    prev_first_seen: Dict[str, str] = {}
    for pit in prev_items:
        dk = pit.get("dedupeKey")
        if dk and pit.get("firstSeenAt"):
            prev_first_seen[dk] = pit["firstSeenAt"]

    collectors = [
        ("epic", "Epic 官方免费游戏", collect_epic),
        ("openrouter", "OpenRouter 免费模型", collect_openrouter),
        ("free_for_dev", "Free for Dev (GitHub)", collect_free_for_dev),
        ("gamerpower", "GamerPower 全平台限免", collect_gamerpower),
        ("v2ex", "V2EX 优惠与免费", collect_v2ex),
        ("appinn", "小众软件限免", lambda: collect_rss_source(
            "appinn", "https://www.appinn.com/feed/", "小众软件", "会员免费", ["限免", "免费", "开源", "赠送", "兑换码", "ai"], 8
        )),
        ("nodeseek", "NodeSeek VPS/云", lambda: collect_rss_source(
            "nodeseek", "https://rss.nodeseek.com/", "NodeSeek", "VPS服务器", ["免费", "白嫖", "限免", "补货", "优惠码", "0元", "域名", "vps", "api", "token"], 10
        )),
        ("lowendbox", "LowEndBox VPS", lambda: collect_rss_source(
            "lowendbox", "https://lowendbox.com/feed/", "LowEndBox", "VPS服务器", ["free", "vps", "cloud", "deal", "promo", "coupon"], 6
        )),
        ("slickdeals", "Slickdeals 海外神价", lambda: collect_rss_source(
            "slickdeals",
            "https://slickdeals.net/newsearch.php?mode=frontpage&searcharea=deals&searchin=first&rss=1",
            "Slickdeals", "电商大促", ["free", "$0", "100% off", "coupon", "credit", "software", "game"], 12
        )),
        ("xianbao", "线报酷公开接口", collect_xianbao_optional),
    ]

    all_items: List[Dict[str, Any]] = []
    source_health: List[Dict[str, Any]] = []
    ok_sources = set()

    for sid, name, fn in collectors:
        try:
            got = fn()
            all_items.extend(got)
            ok_sources.add(sid)
            source_health.append({"id": sid, "name": name, "status": "ok", "count": len(got)})
        except Exception as exc:
            source_health.append({"id": sid, "name": name, "status": "unreachable", "count": 0, "note": f"{type(exc).__name__}"})
        time.sleep(0.3)

    source_health.append({
        "id": "linux_do",
        "name": "LINUX DO 福利区",
        "status": "manual_only",
        "count": 0,
        "note": "Cloudflare 质询保护，遵守站点规则仅人工登录查看",
    })

    # Preserve earlier firstSeenAt for items seen before
    for it in all_items:
        dk = it["dedupeKey"]
        if dk in prev_first_seen:
            it["firstSeenAt"] = prev_first_seen[dk]

    # Rolling 48h retention for feed-based sources (so good deals aren't wiped by next 30m poll)
    # Also retain snapshot sources (epic/openrouter/gamerpower/free_for_dev) if they temporarily failed
    snapshot_sources = {"epic", "openrouter", "gamerpower", "free_for_dev"}
    max_rolling_age = 48 * 3600
    for pit in prev_items:
        if not isinstance(pit, dict) or not pit.get("dedupeKey"):
            continue
        raw_title = pit.get("title") or ""
        stripped_title = re.sub(r"^【[^】]+】", "", raw_title).strip()
        if is_spam(f"{raw_title} {' '.join(pit.get('steps') or [])}", stripped_title):
            continue
        exp_dt = parse_dt(pit.get("expiresAt"))
        if exp_dt and exp_dt <= now:
            continue
        psid = pit.get("sourceId") or ""
        if psid in snapshot_sources and psid in ok_sources:
            continue
        ref_dt = parse_dt(pit.get("publishedAt")) or parse_dt(pit.get("firstSeenAt"))
        if not ref_dt or (now - ref_dt).total_seconds() > max_rolling_age:
            continue
        all_items.append(pit)

    # Dedupe preferring higher trust, fresher timestamp & heat
    trust_rank = {"官网权威": 4, "多源互证": 3, "知名媒体": 2, "线报未验证": 1}
    by_key: Dict[str, Dict[str, Any]] = {}
    for it in all_items:
        dk = it["dedupeKey"]
        if dk not in by_key:
            by_key[dk] = it
        else:
            prev = by_key[dk]
            # Keep earliest firstSeenAt across merges
            fs_a = prev.get("firstSeenAt") or ""
            fs_b = it.get("firstSeenAt") or ""
            earliest_fs = min([x for x in (fs_a, fs_b) if x]) if (fs_a or fs_b) else fmt_iso_utc(now)
            if (trust_rank.get(it["trustLevel"], 0), it["heat"]) > (trust_rank.get(prev["trustLevel"], 0), prev["heat"]):
                it["mergedSources"] = max(prev.get("mergedSources", 1), it.get("mergedSources", 1))
                it["firstSeenAt"] = earliest_fs
                by_key[dk] = it
            else:
                prev["firstSeenAt"] = earliest_fs

    def _sort_ts(x: Dict[str, Any]) -> float:
        d = parse_dt(x.get("publishedAt")) or parse_dt(x.get("firstSeenAt"))
        return d.timestamp() if d else 0.0

    deduped = sorted(
        by_key.values(),
        key=lambda x: (
            -_sort_ts(x),
            0 if ("0 元" in x["savingsDisplay"] or "0 费率" in x["savingsDisplay"] or "免费" in x["savingsDisplay"]) else 1,
            -x["heat"],
            x["title"],
        ),
    )[:120]

    items_hash = hashlib.sha256(
        json.dumps([{"k": i["dedupeKey"], "t": i["title"], "e": i["expiresAt"], "u": i["url"]} for i in deduped], ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "schemaVersion": 1,
        "generatedAt": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generatedAtCn": now.strftime("%Y-%m-%d %H:%M (UTC+8)"),
        "generator": "github-actions" if os.environ.get("GITHUB_ACTIONS") else "local-wool-automation",
        "itemsHash": items_hash,
        "totalLiveItems": len(deduped),
        "sourceHealth": source_health,
        "items": deduped,
    }


def main() -> None:
    fix_stdio()
    payload = build_payload()

    old_hash = None
    if OUT_PATH.exists():
        try:
            old_hash = json.loads(OUT_PATH.read_text(encoding="utf-8")).get("itemsHash")
        except Exception:
            old_hash = None

    changed = (old_hash != payload["itemsHash"])
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "out": str(OUT_PATH),
        "generatedAtCn": payload["generatedAtCn"],
        "totalLiveItems": payload["totalLiveItems"],
        "itemsHash": payload["itemsHash"],
        "contentChanged": changed,
        "healthySources": sum(1 for s in payload["sourceHealth"] if s["status"] == "ok"),
        "totalSources": len(payload["sourceHealth"]),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
