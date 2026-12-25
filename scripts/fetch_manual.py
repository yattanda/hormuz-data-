"""
fetch_manual.py
RSSフィードから最新ニュースを取得し、
生成AI（Claude・Claude Code の CLI）で分析して
data/manual-update.json を自動更新し、シナリオ確率を data/scenario-log.jsonl に1行足す。

必要環境変数:
  CLAUDE_CODE_OAUTH_TOKEN : Claude のサブスクの認証
"""

import argparse
import hashlib
import html
import json
import os
import re
import statistics
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

# RSS フィードリスト
RSS_FEEDS = [
    # Google News 検索（ホルムズ・封鎖関連）
    "https://news.google.com/rss/search?q=Hormuz+strait+Iran+blockade+2026&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=Hormuz+oil+flow+tanker+2026&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=Iran+ceasefire+talks+2026&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=Iran+war+oil+price+2026&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=war+risk+insurance+tanker+Hormuz&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=MarineTraffic+Hormuz+ships+2026&hl=en-US&gl=US&ceid=US:en",
    # 一般ニュースRSS
    "https://www.aljazeera.com/xml/rss/all.xml",
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/MiddleEast.xml",
]

# 情報元の版（2026-11-29 運営者。hormuz-ops/drafts/design/news-sources-expansion.md の段1）。
# v1 は上の RSS_FEEDS（2026-10-25〜）。v2 は段1：
#  - 協議の検索「Iran ceasefire talks 2026」は 11/16〜29 の15回で4件・11/29 は 0件だった。入力の見出しは
#    攻撃・軍事 64%・外交・協議 6%に偏っていた。今の報道の語（talks・negotiations・mediation）で引き直す
#  - 「MarineTraffic Hormuz ships 2026」は15回とも 0件。船への攻撃・拿捕・機雷の検索に替える
#  - Google の検索は年の語をやめ、when:7d で直近7日に絞る（MAX_AGE_DAYS と同じ）
#  - 1媒体の上限（SOURCE_CAP）で、同じ媒体が並ぶのを抑える
#  - 選び方を「各検索から1件ずつ順番に」にし、1日（JST）の上限（DAY_CAP）で7日の幅に散らす
# 本番に入れる前に、本番の直後の試し実行で5日並べて比べた（11/30〜12/4・.github/workflows/update_manual.yml の Shadow。2026-12-25 に外した）。
# 5日の平均の差（v2−v1）は A +1・B +5・C −5・D −1。12/3〜4 は C が v1 23→30・v2 15→14 と分かれた
# （v1 は1つの大きな出来事の同じ件の続報で埋まり、v2 は1検索1件ずつの決まりで続報が減り仲介の記事が入る）。
# 当たり具合は判定日まで分からないので、入力の偏り（外交・協議 v1 2〜11%・v2 10〜20%）と
# 候補の余裕（v1 39〜47件・v2 304〜401件。下限は MIN_ITEMS）で v2 を本番にすると決めた（2026-12-04 運営者）。
# 切り替えの後もしばらく v1 を影で回し、大きな出来事への反応が鈍りすぎていないかを見る
# 推計した版は scenario-log.jsonl・scenario-inputs の feeds_version に残し、採点を版で分けられるようにする
FEED_SETS = {
    "v1": RSS_FEEDS,
    "v2": [
        "https://news.google.com/rss/search?q=Hormuz+strait+Iran+blockade+when:7d&hl=en-US&gl=US&ceid=US:en",
        "https://news.google.com/rss/search?q=Hormuz+oil+flow+tanker+when:7d&hl=en-US&gl=US&ceid=US:en",
        "https://news.google.com/rss/search?q=Iran+US+talks+OR+negotiations+OR+mediation+when:7d&hl=en-US&gl=US&ceid=US:en",
        "https://news.google.com/rss/search?q=Iran+war+oil+price+when:7d&hl=en-US&gl=US&ceid=US:en",
        "https://news.google.com/rss/search?q=war+risk+insurance+tanker+Hormuz+when:7d&hl=en-US&gl=US&ceid=US:en",
        "https://news.google.com/rss/search?q=Hormuz+ship+attacked+OR+seized+OR+mine+when:7d&hl=en-US&gl=US&ceid=US:en",
        "https://www.aljazeera.com/xml/rss/all.xml",
        "https://feeds.bbci.co.uk/news/world/rss.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/MiddleEast.xml",
    ],
}
# v3（2026-12-05 運営者「v3 として影で並べる」）：検索と上限は v2 と同じで、各検索の中の並びだけを替える。
# v2 は各検索の結果を日付の新しい順に並べ直してから1件ずつ取るため、出たばかりの転載サイトが勝ち、
# 重い記事が落ちていた（12/4・12/5 の入力にトランプ氏の「合意を求めない」〈12/2〉が無く、
# 封鎖の検索で Google の 17位の Al Jazeera の記事が日付順では 65位・ISW の要約は 3位が 37位）。
# v3 は Google ニュースの返す順（関連度）のまま取る。12/5 の手元の試しで大手の媒体 9 → 16件・
# 古さの中央 1.5 → 2.7日（最大 2.8 → 6.5日）。本番に入れる前に影で v2 と並べる
# 12/6〜12/9 の影で、v3 は大手の媒体が v2 の約2倍（23〜25件・v2 9〜14件）だったが、古さの中央が 2.9〜3.6日
# （v1・v2 は 1.0〜1.5日）、5日より古い記事が 40件中 8〜14件で、前日からの入れ替わりも 11〜18件（v2 27〜30件）。
# 関連度の順のまま7日の幅から取ると、何日も前の大きな記事が毎日残る（2026-12-09 運営者「v3 を直して試す」）。
# そこで v3 は検索を when:4d に、期間を4日（FEED_MAX_AGE）に絞り、1日の上限を 14件にする。
# 12/9 の手元の試し（選びだけ・1〜2回）：古さの中央 1.3日・最大 3.7日・大手 17件・外交・協議 22%
# （同じ時刻の v2 は 1.7日・大手 8件・20%、直す前の v3 は 3.4日・大手 25件・20%）
# 直した v3 の影の5日（12/10〜12/14）で、大手の媒体は v3 17〜21件・v2 10〜16件、5日より古い記事は 0件だった。
# 12/12 に A が v3 25・v2 13 と割れ、v2 は2日かけて 22 まで上がった（v3 26）。12/11 の和平の期待で原油安という
# 報道（BBC・NYT）は、v3 に 12/12、v2 に 12/14 に入った。報道を早く拾う v3 を本番にする（2026-12-14）。
# 切り替えの後に影で並べた v2 は 2026-12-25 に外した（差は日ごとの振れの範囲。比べ直すときは --dry-run --feeds v2）
FEED_SETS["v3"] = [u.replace("when:7d", "when:4d") for u in FEED_SETS["v2"]]
# 版ごとの記事の期間（日）。無い版は MAX_AGE_DAYS
FEED_MAX_AGE = {"v3": 4}
# 各検索の中の並び。"date" は新しい順（v1・v2）、"feed" はフィードの返す順（Google ニュースは関連度）
FEED_ORDER = {"v1": "date", "v2": "date", "v3": "feed"}
# 1媒体あたりの上限（重複を除いた後・新しい順に数える）。None は上限なし（v1 は今までどおり）
SOURCE_CAP = {"v1": None, "v2": 4, "v3": 4}
# 1日（JST）あたりの上限。v2 は when:7d で新しい記事が多く集まり、上限なしだと 40件が直近 0.8日分で
# 埋まった（11/29 の手元の試し。v1 は最大 5.6日）。毎日の入れ替わりが増えないよう、7日の幅に散らす
# （実際は 40件が4日分で埋まり、12/5 は 183件を飛ばしていた。v3 は期間が4日なので 14件。
# 10件のままだと古さの中央 1.7日で、4日目の記事まで同じ数だけ入る）
DAY_CAP = {"v1": None, "v2": 10, "v3": 14}
# v2 で1フィードから候補にする最大件数（Google ニュースの RSS は1回に最大100件）
RR_FEED_POOL = 100
# 本番の版。切り替えはこの値を直す PR で行う（環境変数 SCENARIO_FEEDS か --feeds で上書きできる）
DEFAULT_FEEDS_VERSION = "v3"

# 報道値（reported_figures）用に足していた検索3本（FIGURE_FEEDS・2026-10-26）は 2026-11-14 に外した。
# 11/9〜11/14 の6回とも採用 0件で（Google ニュースの RSS は説明文が空で、数字の入った見出しがほぼ無い）、
# しかも足した最大12件がシナリオ確率の入力にも入っていた（#22 の後、入力 52件のうち約2割）。
# 報道値の欄（保険料率・追跡できない割合を含む）は、上の9本の記事から拾う形で残す
# （docs/data-sources-redesign.md §5-2・§0）。


KEYWORDS = ["Hormuz", "Iran", "blockade", "oil", "tanker", "ceasefire", "strait", "封鎖", "ホルムズ", "イラン"]

# 入力に使う記事の条件。2026-10-25 までは先頭のフィードだけで上限の40件に達し、
# 残り8本は読まれていなかった。並びも関連度順で、中央値18日・最大102日前の
# 見出しが入っていた（10/25 の実測）。フィードごとに上限を設けて全フィードから取り、
# 期間で絞ってから新しい順に並べる。
MAX_AGE_DAYS = 7
PER_FEED_MAX = 12
MAX_ITEMS = 40
# これより少ないときは推計しない（前回の値を残す）。2026-11-29 09:32 JST の回は
# Google ニュースの検索6本がすべて HTTP 503 で、入力が 10件（いつもは 32〜40件・
# 古さの中央値 3.5日）のまま公開された。本番（09:30）で止まれば、数時間遅れて動く GitHub の予約実行
# （予備・--skip-if-updated-today）が取り直す
MIN_ITEMS = 25

# 媒体名を持たないフィード（<source> が無い）の表示名
FEED_LABELS = {
    "www.aljazeera.com": "Al Jazeera",
    "feeds.bbci.co.uk": "BBC",
    "rss.nytimes.com": "New York Times",
}


def parse_pub_date(raw):
    """RSS の pubDate を UTC の datetime にする。読めない場合は None。"""
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clean_text(raw):
    """HTML のタグと実体参照を取り除き、空白を1つにまとめる。"""
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def title_key(title):
    """重複判定用の見出し。Google ニュースが末尾に付ける「 - 媒体名」を除く。"""
    base = re.sub(r"\s+-\s+[^-]+$", "", title or "")
    return re.sub(r"\W+", "", base).lower()


# Google ニュースは短い間に続けて引くと 429・503 を返す（11/29：本番の6本すべて 503・試し実行で1本 429）。
# 同じホストへは間をあけ、429・503 は1回だけ取り直す
FEED_INTERVAL_SEC = 2
FEED_RETRY_WAIT_SEC = 15
_last_fetch = {}


def parse_feed_xml(url):
    """フィードを取って XML の根を返す。同じホストへは FEED_INTERVAL_SEC あけ、429・503 は1回だけ取り直す。"""
    host = urllib.parse.urlparse(url).hostname or ""
    for attempt in range(2):
        wait = FEED_INTERVAL_SEC - (time.monotonic() - _last_fetch.get(host, -1e9))
        if wait > 0:
            time.sleep(wait)
        _last_fetch[host] = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return ET.parse(response).getroot()
        except urllib.error.HTTPError as e:
            if attempt == 0 and e.code in (429, 503):
                print(f"[RSS] HTTP {e.code}・{FEED_RETRY_WAIT_SEC} 秒後に取り直す: {url[:70]}", file=sys.stderr)
                time.sleep(FEED_RETRY_WAIT_SEC)
                continue
            raise


def fetch_feed(url, now, max_age_days, order="date"):
    """1本のフィードから、期間内でキーワードに合う記事を返す。

    order が "date" なら新しい順、"feed" ならフィードの返す順（Google ニュースの検索は関連度の順）。
    """
    root = parse_feed_xml(url)
    host = urllib.parse.urlparse(url).hostname or ""
    items = []
    for item in root.iter("item"):
        title = clean_text(item.findtext("title", ""))
        desc = clean_text(item.findtext("description", ""))
        published = parse_pub_date(item.findtext("pubDate", ""))
        # 日付の無い記事は新しさを確かめられないので使わない
        if not title or published is None:
            continue
        if (now - published) > timedelta(days=max_age_days):
            continue
        if not any(kw.lower() in f"{title} {desc}".lower() for kw in KEYWORDS):
            continue
        # Google ニュースの description は見出しとリンクの繰り返しで、中身が無い
        if title_key(desc).startswith(title_key(title)):
            desc = ""
        source = clean_text(item.findtext("source", "")) or FEED_LABELS.get(host, host)
        # 媒体のドメイン。Google ニュースは <source url="https://www.reuters.com"> で元の媒体を示す。
        # 報道値の許可リスト（REPORTED_SOURCE_DOMAINS）の照合に使う
        source_el = item.find("source")
        source_url = source_el.get("url", "") if source_el is not None else ""
        items.append({
            "title": title,
            "description": desc[:200],
            "source": source,
            "domain": (urllib.parse.urlparse(source_url).hostname or host).lower(),
            "link": (item.findtext("link", "") or "").strip(),
            "published": published,
        })
    if order == "date":
        items.sort(key=lambda x: x["published"], reverse=True)
    return items


def fetch_rss_news(max_items=40, max_age_days=MAX_AGE_DAYS, per_feed_max=PER_FEED_MAX, feeds_version="v1"):
    """全フィードからホルムズ関連の記事を集め、重複を除いて返す。

    v1：各フィードの新しい順 per_feed_max 件を合わせ、全体を新しい順に max_items 件（2026-10-25〜）。
    v2：各フィードから新しい順に1件ずつ順番に取る（話題＝検索ごとの釣り合いを保つ）。そのとき
        1媒体 SOURCE_CAP 件・1日（JST）DAY_CAP 件を超える記事は飛ばす。並びは最後に新しい順にする。
    v3：v2 と同じだが、各フィードの中はフィードの返す順（関連度）のまま取る（FEED_ORDER）。
        期間は FEED_MAX_AGE（4日）・1日の上限は 14件。
    """
    now = datetime.now(timezone.utc)
    max_age_days = min(max_age_days, FEED_MAX_AGE.get(feeds_version, max_age_days))
    round_robin = feeds_version != "v1"
    source_cap = SOURCE_CAP.get(feeds_version)
    day_cap = DAY_CAP.get(feeds_version)
    order = FEED_ORDER.get(feeds_version, "date")
    # v2 は各フィードの全部（最大 RR_FEED_POOL 件）を候補にし、選ぶときに上限で絞る
    take = RR_FEED_POOL if round_robin else per_feed_max
    per_feed = []
    collected = 0
    for url in FEED_SETS[feeds_version]:
        try:
            items = fetch_feed(url, now, max_age_days, order)
        except Exception as e:
            print(f"[RSS] Error fetching {url}: {e}", file=sys.stderr)
            continue
        print(f"[RSS] {len(items):3d} 件（期間内・該当）: {url[:70]}")
        for item in items[:take]:
            item["feed"] = url
        per_feed.append(items[:take])
        collected += len(items[:take])

    seen = set()
    per_source = {}
    per_day = {}
    skipped = {"source": 0, "day": 0}

    def accept(item):
        key = title_key(item["title"])
        if key in seen:
            return False
        src = (item.get("source") or item.get("domain") or "").strip().lower()
        if source_cap is not None and per_source.get(src, 0) >= source_cap:
            skipped["source"] += 1
            return False
        day = jst_date(item["published"])
        if day_cap is not None and per_day.get(day, 0) >= day_cap:
            skipped["day"] += 1
            return False
        seen.add(key)
        per_source[src] = per_source.get(src, 0) + 1
        per_day[day] = per_day.get(day, 0) + 1
        return True

    news = []
    if round_robin:
        queues = [list(items) for items in per_feed]
        while len(news) < max_items and any(queues):
            for q in queues:
                while q:
                    item = q.pop(0)
                    if accept(item):
                        news.append(item)
                        break
                if len(news) >= max_items:
                    break
        news.sort(key=lambda x: x["published"], reverse=True)
    else:
        merged = [item for items in per_feed for item in items]
        for item in sorted(merged, key=lambda x: x["published"], reverse=True):
            if accept(item):
                news.append(item)
        news = news[:max_items]

    if skipped["source"] or skipped["day"]:
        print(f"[RSS] 上限で飛ばした：1媒体 {source_cap} 件で {skipped['source']} 件・"
              f"1日 {day_cap} 件で {skipped['day']} 件（版 {feeds_version}）")
    if news:
        ages = sorted((now - n["published"]).total_seconds() / 86400 for n in news)
        print(f"[RSS] 採用 {len(news)} 件（候補 {collected} 件） / 古さ 中央値 {ages[len(ages) // 2]:.1f} 日"
              f"・最大 {ages[-1]:.1f} 日")
    return news


def format_news_line(item, number):
    """プロンプトに入れる1行。番号・日付・媒体を先に置く。

    番号は reported_figures・note_sentences が根拠の記事を指すのに使う（1 始まり）。
    """
    date = jst_date(item["published"])
    body = f": {item['description']}" if item["description"] else ""
    return f"[{number}] [{date}・{item['source']}] {item['title']}{body}"


def jst_date(dt):
    return dt.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")

def load_context(path="data/context.json"):
    """プロンプトに注入する前提を data/context.json から読み込む。

    前提をコードに直書きすると、状況が変わっても誰かがコードを編集するまで
    出力が追随しない。実際 2026-04-17 から 2026-09-04 まで 141 日間、
    失効した停戦期限がプロンプトに残り続けた。前提はデータとして外に置く。
    """
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# 手動でしか確認できない項目。推計（AI）には生成させない。
# build_manual_json は毎回ファイルを作り直すため、明示的に引き継がないと
# 手動で入れた値が翌日の自動更新で消える。実際 2026-05-15 に保険料率を
# 「手動確認のみ」へ設計変更した後、3フィールドともファイルから失われ、
# 表示は「手動確認時のみ更新 ／ （AIの実行時刻）」のまま空欄になっていた。
MANUAL_ONLY_DEFAULTS = {
    "war_risk_premium_manual": None,
    "war_risk_premium_verified": False,
    "war_risk_premium_source": None,
}


def load_existing_manual(path="data/manual-update.json"):
    """既存の manual-update.json を読む。無い・壊れている場合は空 dict を返す。"""
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[Manual] 既存ファイルを読めませんでした（手動項目は既定値になります）: {e}",
              file=sys.stderr)
        return {}
    return loaded if isinstance(loaded, dict) else {}


def context_age_days(context):
    """前提の基準日からの経過日数。基準日が読めない場合は None を返す。"""
    raw = str(context.get("context_updated") or "")
    try:
        basis = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None
    jst = timezone(timedelta(hours=9))
    return (datetime.now(jst).date() - basis).days


def timeline_latest_date(context):
    """timeline に登録された事実のうち最も新しい日付。読めなければ None。"""
    dates = []
    for item in context.get("timeline", []):
        try:
            dates.append(datetime.strptime(str(item.get("date", "")), "%Y-%m-%d").date())
        except ValueError:
            continue
    return max(dates) if dates else None


def timeline_age_days(context):
    """timeline の最新エントリからの経過日数。

    context_updated は前提値（流量・隻数・係数）を変えたときに更新するもので、
    timeline に事実を足さなくても新しいままになりうる。timeline は推計の
    現況認識そのものを与えるため、鮮度を別に測る。
    """
    latest = timeline_latest_date(context)
    if latest is None:
        return None
    jst = timezone(timedelta(hours=9))
    return (datetime.now(jst).date() - latest).days


def timeline_is_stale(context):
    """timeline が閾値を超えて古いか。判定できない場合は False。"""
    age = timeline_age_days(context)
    limit = context.get("timeline_stale_after_days")
    return age is not None and limit is not None and age > limit


def build_timeline_text(context):
    """timeline を「- 日付: 事実（出典）」の行に整形する。"""
    lines = []
    for item in context.get("timeline", []):
        date = item.get("date", "")
        fact = item.get("fact", "")
        source = item.get("source", "")
        suffix = f"（出典: {source}）" if source else ""
        lines.append(f"- {date}: {fact}{suffix}")
    return "\n".join(lines) if lines else "- （前提となる事実が登録されていません）"


def scenario_judgment_date(context):
    """シナリオの判定日（今日 JST から scenario_horizon_days 日後）。期間が無ければ None。"""
    days = context.get("scenario_horizon_days")
    if not isinstance(days, int) or days <= 0:
        return None
    jst = timezone(timedelta(hours=9))
    return datetime.now(jst).date() + timedelta(days=days)


def build_scenario_text(context):
    """シナリオ定義を、判定日・判定の順と「キー: 説明」の行に整形する。"""
    defs = context.get("scenario_definitions", {})
    lines = []
    judgment = scenario_judgment_date(context)
    if judgment is not None:
        lines.append(
            f"- 判定日：{judgment.isoformat()}（今日から{context['scenario_horizon_days']}日後）。"
            "各シナリオの確率は「判定日にそのシナリオに当たる確率」として答えること"
        )
    rule = context.get("scenario_rule")
    if rule:
        lines.append(f"- 判定の順：{rule}")
    for key, desc in defs.items():
        if key.startswith("_"):
            continue
        lines.append(f"- {key}: {desc}")
    return "\n".join(lines)


def build_prompt(news_items, context):
    """推計に渡すプロンプトを組み立てる。

    数値レンジの誘導と「封鎖中」という状態の断定は置かない。現況は
    【確定した経緯】と【最新ニュース】から読ませる。2026-09-05 以前は
    「封鎖中は2〜10程度」「8〜24隻が目安」「根拠がなければ5〜15」等の
    目安を与えており、同一入力の比較で推計隻数が実測 5 倍ぶん下振れして
    いたため撤去した。

    通航隻数と流量は 2026-10 の見直しで AI に推計させるのをやめた（IMF PortWatch で測る。
    docs/data-sources-redesign.md）。代わりに、記事に書かれた数字を原文の引用つきで
    抜き出させる（reported_figures）。抜き出した値は verify_reported_figures で確かめる。
    """
    # 見出しには経緯の最新日を出す。context_updated は前提値（流量・隻数・係数）の
    # 基準日で、経緯を足さなくても新しいままになるため、経緯の鮮度を誤認させる
    # （2026-09-20 修正。以前は「基準日 2026-09-05」と出る一方で中身の最新は 9/3 だった）。
    latest = timeline_latest_date(context)
    timeline_latest = latest.isoformat() if latest else "不明"
    timeline_text = build_timeline_text(context)
    scenario_text = build_scenario_text(context)
    jst = timezone(timedelta(hours=9))
    today = datetime.now(jst).date().isoformat()

    news_text = "\n".join(format_news_line(item, i) for i, item in enumerate(news_items, 1))
    metrics_text = "\n".join(f"  - {k}: {v['desc']}（単位: {v['unit']}）" for k, v in REPORTED_METRICS.items())

    return f"""
あなたはホルムズ海峡・イラン情勢の専門アナリストです。
以下の最新ニュースを分析して、JSON形式で回答してください。
必ずJSON形式のみで返答し、説明文は不要です。

【確定した経緯】（最新の事実 {timeline_latest} まで・data/context.json より）
{timeline_text}

【最新ニュース】（{len(news_items)}件。先頭の [番号] が記事番号）
{news_text}

【出力形式】
{{
  "scenario": {{
    "A_diplomacy_pct": <0-100の整数>,
    "B_partial_blockade_pct": <0-100の整数>,
    "C_full_blockade_pct": <0-100の整数>,
    "D_escalation_pct": <0-100の整数>
  }},
  "reported_figures": [
    {{"metric": "<下の4種類のどれか>", "value": <数>, "quote": "<その数字を含む部分を、記事の見出しか説明文から一字一句そのまま>", "item": <記事番号>}}
  ],
  "note_sentences": [
    {{"text": "<最新状況メモの1文。日本語>", "items": [<その文の根拠の記事番号>]}}
  ],
  "status_quo": {{"scenario": "<今日 {today} に判定したら当たるシナリオのキー1つ（A_diplomacy_pct など）>", "items": [<根拠の記事番号>], "reason": "<理由。日本語で60字以内>"}}
}}

【シナリオの定義】（表示側のカード見出しと一致させてある。この定義と判定の順に沿って確率を割り当てること。
現状がどのシナリオに近いかではなく、判定日にどれに当たるかを見積もること）
{scenario_text}

【reported_figures の種類】
{metrics_text}

【注意事項】
- シナリオ確率の合計は必ず100になること
- reported_figures には、最新ニュースの見出しか説明文に数字として書かれているものだけを入れる。
  推計・換算・外挿・背景知識による補完はしない。該当が無ければ空の配列 [] にする
- quote は原文のまま（英語なら英語のまま）。翻訳・要約・言い換えをしない。省略記号も入れない
- value は quote の中の数字と同じ値にする。flow_mbpd だけは百万バレル/日に直してよい（例：800,000 barrels → 0.8）
- ホルムズ海峡（とその周辺の湾岸の航路）についての数字だけを入れる。他の海峡・世界全体・イランの輸出量などは入れない
- note_sentences はホルムズ・イラン情勢の最新動向を、合計100文字以内・1〜3文で書く
- note_sentences の各文には、その内容が書かれている記事の番号を items に必ず入れる。
  記事に書かれていない内容（【確定した経緯】だけにある事実・推測・背景知識）は書かない
- status_quo は確率とは別の問い。判定日ではなく「今日 {today} を判定日としたら、どのシナリオに当たるか」を
  シナリオの定義と判定の順で1つ選ぶ。D の「判定日までに」は「今日までの90日に」と読む。
  items には、そう判断した根拠の記事番号を必ず入れる
"""


# reported_figures の種類。プロンプトの説明と、表示側の単位の正本。
REPORTED_METRICS = {
    "flow_mbpd": {"desc": "ホルムズ海峡を通る石油の量", "unit": "百万バレル/日"},
    "transits_per_day": {"desc": "ホルムズ海峡を1日に通航する船の数", "unit": "隻/日"},
    "untracked_share_pct": {"desc": "ホルムズ周辺で AIS を切っている・追跡できない船の割合", "unit": "%"},
    "war_risk_premium_pct": {"desc": "ホルムズ・湾岸向けの戦争リスク保険料率（船価に対する割合）", "unit": "%"},
}
MAX_REPORTED_FIGURES = 10

# 報道値として採る媒体（ドメイン → 表示名）。運営者が 2026-10-26 に決めた（8媒体・のちに14媒体を追加）。
# 引用が記事にあることはコードで確かめられるが、媒体の信頼性は確かめられないため、名の通った
# 報道機関・海運専門紙に限る。Google ニュースの検索結果には出所のはっきりしないサイトも入る。
# サブドメイン（www.・uk. など）も含めて照合する。足すときは docs/data-sources-redesign.md §5-2 にも書く。
REPORTED_SOURCE_DOMAINS = {
    "reuters.com": "Reuters",
    "bloomberg.com": "Bloomberg",
    "lloydslist.com": "Lloyd's List",
    "lloydslistintelligence.com": "Lloyd's List Intelligence",
    "aljazeera.com": "Al Jazeera",
    "bbc.com": "BBC",
    "bbc.co.uk": "BBC",
    "ft.com": "Financial Times",
    "nytimes.com": "New York Times",
    "apnews.com": "AP",
    # 2026-10-26 に足した（運営者）。大手の報道機関
    "wsj.com": "Wall Street Journal",
    "washingtonpost.com": "Washington Post",
    "theguardian.com": "The Guardian",
    "cnbc.com": "CNBC",
    # 海運の専門紙・海事の報道
    "gcaptain.com": "gCaptain",
    "tradewindsnews.com": "TradeWinds",
    "splash247.com": "Splash247",
    "usni.org": "USNI News",
    # 石油の価格・流量の専門機関と、船の追跡会社
    "spglobal.com": "S&P Global",
    "argusmedia.com": "Argus",
    "kpler.com": "Kpler",
    "vortexa.com": "Vortexa",
    # 公的機関
    "eia.gov": "EIA",
    "iea.org": "IEA",
}


def allowed_source(item):
    """記事の媒体が許可リストにあるか。"""
    domain = (item.get("domain") or "").lower()
    return any(domain == d or domain.endswith("." + d) for d in REPORTED_SOURCE_DOMAINS)


def normalize_text(text):
    """引用の照合用。全角半角・空白・引用符・大文字小文字の違いを吸収する。"""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = text.translate(str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'}))
    return re.sub(r"\s+", " ", text).strip().lower()


def numbers_in(text):
    """文字列に現れる数を返す（3桁区切りのカンマは外す）。"""
    nums = []
    for raw in re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", unicodedata.normalize("NFKC", str(text or ""))):
        try:
            nums.append(float(raw.replace(",", "")))
        except ValueError:
            continue
    return nums


def value_in_quote(value, quote, metric):
    """value が quote の中の数と一致するか。flow_mbpd は千・百万の位取りの違いを許す。"""
    scales = (1, 1e3, 1e6) if metric == "flow_mbpd" else (1,)
    for n in numbers_in(quote):
        for k in scales:
            target = value * k
            if abs(n - target) <= 1e-6 * max(1.0, abs(target)):
                return True
    return False


def article_ref(item):
    """表示と記録に使う記事の情報。"""
    return {
        "source": item["source"],
        "domain": item.get("domain") or None,
        "title": item["title"],
        "link": item.get("link") or None,
        "published": jst_date(item["published"]),
    }


def verify_reported_figures(samples, news_items):
    """全回の reported_figures を集め、コードで確かめて通ったものだけを返す。

    確かめること（docs/data-sources-redesign.md §5-2）：
    - metric が決めた種類のどれか・value が数である
    - item が入力記事の番号の範囲内にある
    - quote がその記事の見出しか説明文にそのまま含まれる
    - value の数字が quote の中にある
    - 記事の媒体が許可リスト（REPORTED_SOURCE_DOMAINS）にある
    引用が原文にあることは確かめられるが、数字の意味（何の量か）が metric と合っているかは
    確かめられない。表示側では引用文もあわせて出す。
    """
    found, dropped, off_list = {}, 0, set()
    for sample in samples:
        figs = sample.get("reported_figures") if isinstance(sample, dict) else None
        for f in figs if isinstance(figs, list) else []:
            try:
                metric = f["metric"]
                value = float(f["value"])
                quote = str(f["quote"]).strip()
                number = int(f["item"])
            except (KeyError, TypeError, ValueError):
                dropped += 1
                continue
            if metric not in REPORTED_METRICS or not quote or not 1 <= number <= len(news_items):
                dropped += 1
                continue
            item = news_items[number - 1]
            if not allowed_source(item):
                off_list.add(item.get("domain") or item["source"])
                dropped += 1
                continue
            haystacks = (normalize_text(item["title"]), normalize_text(item["description"]))
            if not any(normalize_text(quote) in h for h in haystacks) or not value_in_quote(value, quote, metric):
                dropped += 1
                continue
            key = (metric, value, number)
            if key not in found:
                found[key] = {"metric": metric, "value": value, "unit": REPORTED_METRICS[metric]["unit"],
                              "quote": quote, **article_ref(item)}
    figures = sorted(found.values(), key=lambda x: x["published"], reverse=True)[:MAX_REPORTED_FIGURES]
    print(f"[Reported] 採用 {len(figures)} 件・不採用 {dropped} 件（{len(samples)} 回分）")
    if off_list:
        print(f"[Reported] 許可リストに無い媒体のため捨てた: {', '.join(sorted(off_list))}")
    return figures


# 現状の見立ての根拠として残す記事の上限
MAX_STATUS_SOURCES = 5


def verify_status_quo(samples, news_items):
    """各回の status_quo（今日判定したら当たるシナリオ）を確かめ、多数決で1つにまとめる
    （docs/data-sources-redesign.md §5-4）。

    - scenario が SCENARIO_KEYS のどれでもない回・items が無いか範囲外の番号を含む回は数えない
    - 数えた回が MIN_SAMPLES に満たないか、最多が同数で並んだら scenario は None（不定）。
      判定の順（D → A → C → B）で決めると、割れた日ほど D に寄るため使わない
    採点の正解には使わない（AI の予想を AI の答えで採点しないため）。見張り
    （scripts/watch_status_quo.py）が、記録済みの現状との食い違いを知らせるのに使う。
    """
    votes, valid = {}, []
    for sample in samples:
        sq = sample.get("status_quo") if isinstance(sample, dict) else None
        if not isinstance(sq, dict) or sq.get("scenario") not in SCENARIO_KEYS:
            continue
        try:
            numbers = sorted({int(n) for n in sq.get("items") or []})
        except (TypeError, ValueError):
            continue
        if not numbers or not all(1 <= n <= len(news_items) for n in numbers):
            continue
        votes[sq["scenario"]] = votes.get(sq["scenario"], 0) + 1
        valid.append((sq["scenario"], numbers, str(sq.get("reason") or "").strip()))
    top = max(votes.values()) if votes else 0
    leaders = [k for k, n in votes.items() if n == top]
    winner = leaders[0] if len(leaders) == 1 and len(valid) >= MIN_SAMPLES else None
    chosen = [v for v in valid if v[0] == winner]
    numbers = sorted({n for _, nums, _ in chosen for n in nums})[:MAX_STATUS_SOURCES]
    result = {
        "scenario": winner,
        "votes": {k: votes[k] for k in SCENARIO_KEYS if k in votes},
        "valid_samples": len(valid),
        "reason": chosen[0][2] if chosen else None,
        "sources": [article_ref(news_items[n - 1]) for n in numbers],
    }
    print(f"[StatusQuo] 見立て: {winner or '不定'}（{result['votes']}・数えた回 {len(valid)}/{len(samples)}）")
    return result


NOTE_MAX_CHARS = 100
# 状況メモの価格の検査で許す EIA の週次価格との差（±10%）。EIA は週次なので急変した週は外れうる。
NOTE_PRICE_TOLERANCE = 0.10


def load_reference_prices(path="data/eia-weekly.json"):
    """状況メモの価格の検査に使う EIA の最新の WTI・Brent。読めなければ空。"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    return [v for v in (d.get("wti_price_usd"), d.get("brent_price_usd")) if isinstance(v, (int, float)) and v > 0]


def prices_in_note(text):
    """文中の「○ドル」「○〜○ドル」の数。「○万ドル」などの金額は拾わない。"""
    prices = []
    for a, b in re.findall(r"(\d+(?:\.\d+)?)(?:\s*[〜~～\-–]\s*(\d+(?:\.\d+)?))?\s*ドル", unicodedata.normalize("NFKC", text)):
        prices.extend(float(x) for x in (a, b) if x)
    return prices


def verify_note_sentences(sample, news_items, reference_prices, price_warnings=None):
    """状況メモの文を確かめ、通った文だけを根拠の記事つきで返す（docs/data-sources-redesign.md §5-3）。

    - items が無い文・範囲外の番号を含む文は捨てる
    - 「○ドル」が EIA の最新の WTI・Brent のどちらからも ±10% を超えて離れていたら、その文を捨てて WARN
      （price_warnings にリストを渡すと、捨てた文を足す。scripts/check_consistency.py が要約に出す）
    - 合計 NOTE_MAX_CHARS 字を超える分の文は捨てる
    """
    raw = sample.get("note_sentences") if isinstance(sample, dict) else None
    kept, total = [], 0
    for s in raw if isinstance(raw, list) else []:
        text = str(s.get("text") or "").strip() if isinstance(s, dict) else ""
        items = s.get("items") if isinstance(s, dict) else None
        if not text or not isinstance(items, list) or not items:
            print(f"[Note] 根拠の記事番号が無い文を捨てました: {text[:40]}", file=sys.stderr)
            continue
        try:
            numbers = sorted({int(n) for n in items})
        except (TypeError, ValueError):
            numbers = [0]
        if not all(1 <= n <= len(news_items) for n in numbers):
            print(f"[Note] 範囲外の記事番号を含む文を捨てました: {text[:40]}", file=sys.stderr)
            continue
        off = [p for p in prices_in_note(text)
               if reference_prices and all(abs(p - r) / r > NOTE_PRICE_TOLERANCE for r in reference_prices)]
        if off:
            print(f"[Note] WARN: 価格 {off} が EIA の {reference_prices} から ±{NOTE_PRICE_TOLERANCE:.0%} を超えるため文を捨てました: {text[:40]}",
                  file=sys.stderr)
            if price_warnings is not None:
                price_warnings.append({"text": text, "prices": off, "reference_prices": reference_prices})
            continue
        if total + len(text) > NOTE_MAX_CHARS:
            continue
        total += len(text)
        kept.append({"text": text, "items": numbers,
                     "sources": [article_ref(news_items[n - 1]) for n in numbers]})
    return kept


class QuotaExhausted(Exception):
    """推計に使う API・サブスクの利用枠を使い切った。"""


def parse_json_text(text):
    """モデルの返答から JSON を取り出す（コードフェンスで囲まれていても読む）。"""
    text = (text or "").strip()
    if "```json" in text:
        text = text.split("```json")[1].split("```")[0].strip()
    elif "```" in text:
        text = text.split("```")[1].split("```")[0].strip()
    return json.loads(text)


def with_retries(label, call):
    """call() を最大3回試す。利用枠切れは再試行せずに QuotaExhausted を投げる。"""
    for attempt in range(3):
        try:
            return call()
        except QuotaExhausted:
            raise
        except Exception as e:
            print(f"[{label}] Attempt {attempt+1} failed: {e}", file=sys.stderr)
            if attempt < 2:
                wait = (attempt + 1) * 30  # 30秒→60秒待機
                print(f"[{label}] Waiting {wait}s before retry...", file=sys.stderr)
                time.sleep(wait)
    print(f"[{label}] All retries failed.", file=sys.stderr)
    return None


# Claude は Claude Code の CLI を、サブスクの認証（CLAUDE_CODE_OAUTH_TOKEN）で呼ぶ。
# ツールは使わせず（--tools ""）、プロンプトに入れた材料だけで答えさせる。
# モデルは別名（opus）でなくモデル ID で固定する。別名のままだと新しい版が出た日に黙って替わり、
# 確率が情勢と関係なく動く（2026-12-22 に 5.5 → 5.6 で B が 49 → 67。docs/data-sources-redesign.md §5-4）。
# 替えるときは、同じ入力で新旧を比べ（tools/diag_scenario_noise.py）、更新履歴に書いてから替える。
# このモデルが使えなくなった日は推計が失敗し、前回の値が残る
CLAUDE_MODEL = os.environ.get("SCENARIO_CLAUDE_MODEL") or "claude-opus-5-6"
CLAUDE_SYSTEM = "あなたは中東情勢と海上輸送の専門アナリストです。指示された JSON だけを返し、説明文やコードフェンスは書きません。"
CLAUDE_TIMEOUT_SEC = 600


def analyze_with_claude(prompt, model=CLAUDE_MODEL):
    """Claude（Claude Code の CLI）でニュースを分析してJSONを生成（1回分）"""
    cmd = ["claude", "-p", "--tools", "", "--model", model, "--output-format", "json",
           "--no-session-persistence", "--system-prompt", CLAUDE_SYSTEM]

    # 登録した値に改行が混じることがある（2026-10-25：setup-token の出力の折り返しごと
    # 貼られ、"Not logged in" になった）。トークンに空白は含まれないので取り除いて渡す
    token = re.sub(r"\s+", "", os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", ""))
    env = dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN=token)

    def call():
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                           encoding="utf-8", timeout=CLAUDE_TIMEOUT_SEC, env=env)
        try:
            out = json.loads(r.stdout)
        except json.JSONDecodeError:
            raise RuntimeError(f"exit {r.returncode}: {(r.stderr or r.stdout)[:300]}")
        if out.get("is_error"):
            msg = str(out.get("result") or out.get("subtype"))
            # 利用上限とログインの失敗は、再試行しても直らない
            if any(w in msg.lower() for w in ("limit", "not logged in", "authenticate")):
                raise QuotaExhausted(msg)
            raise RuntimeError(msg)
        data = parse_json_text(out.get("result"))
        if isinstance(data, dict):
            # 別名（opus など）が指した実際のモデル ID。予測の記録に残す（採点の系列が
            # モデルの入れ替わりで混ざらないように）。aggregate_samples は決めたキーしか
            # 返さないので、この欄は manual-update.json には載らない
            data["_model_ids"] = model_ids_in(out)
        return data

    return with_retries("Claude", call)


def model_ids_in(out):
    """CLI の出力 JSON の modelUsage から、出力トークンの多い順にモデル ID を返す。無ければ空。"""
    usage = out.get("modelUsage") if isinstance(out, dict) else None
    if not isinstance(usage, dict):
        return []
    def tokens(k):
        v = usage[k]
        return v.get("outputTokens", 0) if isinstance(v, dict) else 0
    return sorted(usage, key=tokens, reverse=True)


def sample_model_id(samples):
    """各回でいちばん多く出力したモデル ID のうち、回数の多いもの。取れなければ None。"""
    ids = [s["_model_ids"][0] for s in samples if isinstance(s, dict) and s.get("_model_ids")]
    return max(set(ids), key=ids.count) if ids else None


# 推計に使うモデル。表示側の出典はここから作る。
# 2026-10-25 に Gemini から Claude（opus）へ切り替えた。同じ入力で1回ずつ5回答えさせた幅が
# Gemini は最大60ポイント、Claude は最大7ポイントだった（tools/diag_scenario_noise.py）。
# Gemini の経路は 2026-10-26 に外した（docs/data-sources-redesign.md Q8）。
# Claude が失敗した日は更新しない（前回の値を残す）
def model_label(model):
    """表示用の名前。claude-opus-5-6 → Claude（Opus 5.6）。形が違えばそのまま入れる。"""
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d{1,2})", model)
    return f"Claude（{m[1].capitalize()} {m[2]}.{m[3]}）" if m else f"Claude（{model}）"


CLAUDE_LABEL = model_label(CLAUDE_MODEL)


def source_text():
    """出典表示の文字列。1件だけ読んでも供給元・モデル・入力が分かる形にする。"""
    return (f"{CLAUDE_LABEL} による推計"
            "（入力: Google ニュース検索・BBC・Al Jazeera・New York Times の公開RSS）")


def make_estimator(model=CLAUDE_MODEL):
    """1回分の推計関数 prompt -> dict|None を返す。model は Claude のモデル名（opus・sonnet など）。"""
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        raise SystemExit("[Manual] ERROR: CLAUDE_CODE_OAUTH_TOKEN not set.")
    return lambda prompt: analyze_with_claude(prompt, model=model)


SCENARIO_KEYS = ("A_diplomacy_pct", "B_partial_blockade_pct", "C_full_blockade_pct", "D_escalation_pct")

# 1回の推計は乱数の影響が大きい。9/7〜10/25 の98回では、B が1回ごとに中央値で
# 20ポイント動いていた（同じ日の朝と昼でも同じ幅）。同じ入力で複数回答えさせ、
# 中央値を採る。値を出す最低の回数に満たないときは更新しない（前回の値を残す）。
SAMPLES = 5
MIN_SAMPLES = 3
SAMPLE_INTERVAL_SEC = 5


def round_to_total(values, total=100):
    """合計が total になるよう整数に丸める（最大剰余法）。"""
    s = sum(values)
    if s <= 0:
        return [0] * len(values)
    scaled = [v * total / s for v in values]
    floors = [int(x) for x in scaled]
    order = sorted(range(len(values)), key=lambda i: scaled[i] - floors[i], reverse=True)
    for i in order[: total - sum(floors)]:
        floors[i] += 1
    return floors


def sample_scenario(sample):
    """1回分の出力からシナリオ確率を取り出し、合計100に揃える。不正なら None。"""
    sc = sample.get("scenario") if isinstance(sample, dict) else None
    if not isinstance(sc, dict):
        return None
    try:
        values = [float(sc[k]) for k in SCENARIO_KEYS]
    except (KeyError, TypeError, ValueError):
        return None
    if any(v < 0 for v in values) or sum(values) <= 0:
        return None
    return round_to_total(values)


def collect_samples(estimate, news_items, context, n=SAMPLES):
    """同じプロンプトで n 回答えさせ、確率が読めた回だけ返す。estimate は make_estimator の戻り値。"""
    prompt = build_prompt(news_items, context)
    samples = []
    for i in range(n):
        if i:
            time.sleep(SAMPLE_INTERVAL_SEC)
        try:
            data = estimate(prompt)
        except QuotaExhausted:
            print(f"[Estimate] 回 {i + 1}: 利用枠を使い切ったため、残りの回は行いません", file=sys.stderr)
            break
        if data is None or sample_scenario(data) is None:
            print(f"[Estimate] 回 {i + 1}: 確率が読めないため除外", file=sys.stderr)
            continue
        samples.append(data)
        print(f"[Estimate] 回 {i + 1}: {dict(zip('ABCD', sample_scenario(data)))}")
    return samples


def median_number(samples, key, cast=float):
    vals = []
    for s in samples:
        try:
            vals.append(cast(s[key]))
        except (KeyError, TypeError, ValueError):
            continue
    return statistics.median(vals) if vals else None


def nearest_sample(samples):
    """確率が中央値にいちばん近い回の番号。文章（状況メモ）はこの回のものを使う。"""
    vectors = [sample_scenario(s) for s in samples]
    medians = [statistics.median(v[i] for v in vectors) for i in range(len(SCENARIO_KEYS))]
    return min(range(len(samples)),
               key=lambda j: sum(abs(a - b) for a, b in zip(vectors[j], medians)))


def aggregate_samples(samples, context):
    """複数回の出力からシナリオ確率をまとめる（回ごとの中央値・幅・回数）。

    文章と報道値はここでは扱わない（verify_note_sentences・verify_reported_figures が
    入力記事と照らして確かめてから足す）。モデルの出力をそのまま載せないため、
    返す dict はここで決めたキーだけにする。
    """
    vectors = [sample_scenario(s) for s in samples]
    medians = [statistics.median(v[i] for v in vectors) for i in range(len(SCENARIO_KEYS))]
    # 回ごとに別のシナリオへ寄せた答えが並ぶと、中央値がすべて 0 になりうる
    # （例：A 100%・A 100%・B 100%・B 100%・C 100%）。確率として成り立たないので出さない
    if sum(medians) <= 0:
        return None
    return {
        "scenario": dict(zip(SCENARIO_KEYS, round_to_total(medians))),
        "scenario_range": {
            k: [min(v[i] for v in vectors), max(v[i] for v in vectors)]
            for i, k in enumerate(SCENARIO_KEYS)
        },
        "scenario_samples": len(samples),
    }


# 予備の回（GitHub の予約実行）は 09:30 JST の予定から十数時間遅れることがある。日付をまたいで
# 本番（09:30 JST の起動）の前に動いたときは、前日の枠の予備として扱う（2026-12-02 01:19・12-03 06:46 に
# 予備が新しい日の推計を出し、同じ日に本番と2行になった）。
BACKUP_SLOT_START = (9, 30)  # 本番の起動（cron-job.org・09:30 JST）と同じ


def backup_slot_date(now):
    """予備の回が受け持つ日（JST）。本番の前の時間なら前日の枠。"""
    jst = timezone(timedelta(hours=9))
    now = now.astimezone(jst)
    if (now.hour, now.minute) < BACKUP_SLOT_START:
        return now.date() - timedelta(days=1)
    return now.date()


def updated_today(path="data/manual-update.json", now=None):
    """既存ファイルが予備の回の受け持つ日（JST・backup_slot_date）にすでに更新されているか。"""
    prev = load_existing_manual(path)
    raw = str(prev.get("updated_at") or "")
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return False
    jst = timezone(timedelta(hours=9))
    now = now or datetime.now(jst)
    return at.astimezone(jst).date() >= backup_slot_date(now)

def build_manual_json(data, context, previous=None):
    """manual-update.json の形式に変換。

    前提の基準日と経過日数を出力に含める。表示側はこれを見て
    「前提が古い」ことを読者に伝えられる。含めなければ、前提の陳腐化は
    誰にも気付かれないまま出力に効き続ける。

    previous には既存ファイルの内容を渡す。手動確認でしか埋まらない項目
    （MANUAL_ONLY_DEFAULTS）はここから引き継ぐ。
    """
    jst = timezone(timedelta(hours=9))
    now = datetime.now(jst).isoformat(timespec="seconds")
    age = context_age_days(context)
    stale_after = context.get("stale_after_days")
    tl_latest = timeline_latest_date(context)
    prev = previous or {}
    carried = {k: prev.get(k, v) for k, v in MANUAL_ONLY_DEFAULTS.items()}
    return {
        "updated_at": now,
        "auto_generated": True,
        "source": source_text(),
        "context": {
            "updated": context.get("context_updated"),
            "age_days": age,
            "stale_after_days": stale_after,
            "stale": (age is not None and stale_after is not None and age > stale_after),
            "timeline_updated": (
                tl_latest.isoformat() if tl_latest is not None else None
            ),
            "timeline_age_days": timeline_age_days(context),
            "timeline_stale_after_days": context.get("timeline_stale_after_days"),
            "timeline_stale": timeline_is_stale(context),
            "note": "この推計に与えた前提の基準日。data/context.json で管理している。",
        },
        # 確率が「いつの時点の話か」。表示側はこれで判定日を出す
        "scenario_horizon": {
            "days": context.get("scenario_horizon_days"),
            "judgment_date": (
                scenario_judgment_date(context).isoformat()
                if scenario_judgment_date(context) is not None else None
            ),
        },
        # 手動項目を data より先に置く。推計の出力がこれらを上書きしないようにする
        **carried,
        **data
    }

def write_json(data, path):
    """一時ファイルに書いてから置き換える。

    open(path, "w") は開いた時点で原本を空にするため、書き込み中に例外が出ると
    原本を失う。エンコードの検証も書き込み前に済ませる。
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    body = json.dumps(data, ensure_ascii=False, indent=2)
    body.encode("utf-8")  # 書き込む前にエンコード可能なことを確かめる

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(tmp, path)


def save_manual(data, path="data/manual-update.json"):
    """JSONファイルに保存"""
    write_json(data, path)
    print(f"[Manual] Saved to {path}")


SCENARIO_LOG_PATH = "data/scenario-log.jsonl"
SCENARIO_INPUTS_DIR = "data/scenario-inputs"


def scenario_inputs_path(at, base=SCENARIO_INPUTS_DIR):
    """推計の入力の記録のパス。updated_at（JST）の日時で1回ごとに1ファイル（例 2026-11-14_0931.json）。"""
    return f"{base}/{at[:10]}_{at[11:13]}{at[14:16]}.json"


def scenario_inputs_record(at, news_items, context_path="data/context.json", feeds_version=None):
    """推計に渡した見出しの記録（docs/data-sources-redesign.md §5-4。2026-11-14 運営者）。

    確率が動いたとき、揺れか入力の変化かを後から見分けるために残す。リポジトリは公開なので、
    見出し・媒体・リンク・日時だけを持ち、説明文と本文は入れない。番号はプロンプトの番号（1 始まり）。
    context.json は中身のハッシュで持つ（同じハッシュなら前提と経緯は同じ）。
    """
    try:
        with open(context_path, "rb") as f:
            context_sha256 = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        context_sha256 = None
    return {
        "at": at,
        "context_sha256": context_sha256,
        "feeds_version": feeds_version,
        "items": [
            {
                "n": i,
                "title": item["title"],
                "source": item.get("source"),
                "domain": item.get("domain"),
                "link": item.get("link"),
                "published": item["published"].isoformat() if hasattr(item["published"], "isoformat")
                else item["published"],
                "feed": item.get("feed"),
            }
            for i, item in enumerate(news_items, 1)
        ],
    }


def scenario_log_entry(manual, news_count, model_id=None, status_quo_ai=None, inputs=None, feeds_version=None):
    """予測の記録の1行（docs/data-sources-redesign.md §5-4）。

    採点（scripts/score_scenarios.py）は judgment_date ごとに、判定日に当たったシナリオと
    照らす。git の履歴からも復元できるが、採点に使いやすい形で持つ。
    model は CLI が返した実際のモデル ID（取れなかった日は None）、model_requested は指定したモデル（2026-12-23 までは別名 opus）。
    status_quo_ai は AI の「今日判定したら当たるシナリオ」の見立て（verify_status_quo）。採点の正解には使わない。
    inputs はその回に推計へ渡した見出しの記録のパス（scenario_inputs_path）。
    context_updated は前提（シナリオの定義を含む）の基準日。定義を直した日の前後を採点で分けるため
    （2026-11-15 に D の定義を直した）。
    """
    return {
        "at": manual["updated_at"],
        "judgment_date": manual["scenario_horizon"]["judgment_date"],
        "horizon_days": manual["scenario_horizon"]["days"],
        "scenario": manual["scenario"],
        "scenario_range": manual["scenario_range"],
        "samples": manual["scenario_samples"],
        "news_items": news_count,
        "model": model_id,
        "model_requested": CLAUDE_MODEL,
        "status_quo_ai": status_quo_ai,
        "inputs": inputs,
        "context_updated": (manual.get("context") or {}).get("updated"),
        # 入力の情報元の版（FEED_SETS）。採点を版で分けるため（2026-11-29）。それより前の行には無い（v1）
        "feeds_version": feeds_version,
    }


def append_scenario_log(entry, path=SCENARIO_LOG_PATH):
    """予測の記録に1行足す。1行ずつ足すだけなので、既存の行は書き換えない。"""
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    line.encode("utf-8")  # 書き込む前にエンコード可能なことを確かめる
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
    print(f"[Manual] {path} に1行足しました（判定日 {entry['judgment_date']}）")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--skip-if-updated-today", action="store_true",
                   help="今日（JST）すでに更新済みなら何もしない（GitHub の予約実行＝予備の回で使う）")
    p.add_argument("--dry-run", action="store_true",
                   help="ファイルを書かず、結果を表示するだけ")
    p.add_argument("--dry-run-entry", metavar="PATH",
                   help="--dry-run のとき、予測の記録に足すはずだった1行を PATH に書く（見張りの試し実行用）")
    p.add_argument("--feeds", choices=sorted(FEED_SETS), default=None,
                   help=f"入力の情報元の版（既定は環境変数 SCENARIO_FEEDS、無ければ {DEFAULT_FEEDS_VERSION}）")
    p.add_argument("--dry-run-inputs", metavar="PATH",
                   help="--dry-run のとき、推計に渡した見出しの記録を PATH に書く（本番との比べ用）")
    p.add_argument("--samples", type=int, default=SAMPLES,
                   help=f"同じ入力で答えさせる回数（既定 {SAMPLES}）")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    # 09:30 の cron-job.org の起動が本番、遅れて動く GitHub の予約実行は予備。
    # 予備の回が毎日上書きすると、昼に確率が入れ替わる（2026-10-25 まで）。
    if args.skip_if_updated_today and updated_today():
        print("[Manual] 今日はすでに更新済みのため、予備の実行は何もしません。")
        sys.exit(0)

    estimate = make_estimator()

    print("[Manual] Fetching RSS news...")
    feeds_version = args.feeds or os.environ.get("SCENARIO_FEEDS") or DEFAULT_FEEDS_VERSION
    if feeds_version not in FEED_SETS:
        print(f"[Manual] 情報元の版 {feeds_version} がありません（{sorted(FEED_SETS)}）。", file=sys.stderr)
        sys.exit(1)
    print(f"[Manual] 情報元の版: {feeds_version}")
    news_items = fetch_rss_news(max_items=MAX_ITEMS, feeds_version=feeds_version)
    print(f"[Manual] Found {len(news_items)} relevant articles.")

    if not news_items:
        print("[Manual] No news found. Skipping update.", file=sys.stderr)
        sys.exit(0)
    if len(news_items) < MIN_ITEMS:
        # ::warning:: は Actions の実行の画面に注記として出る
        print(f"::warning::推計の入力が {len(news_items)} 件で、下限の {MIN_ITEMS} 件に足りません。"
              "フィードの取得の失敗とみて今回は更新せず、前回の値を残します"
              "（予備の実行が取り直します）。", file=sys.stderr)
        sys.exit(0)

    context = load_context()
    age = context_age_days(context)
    stale_after = context.get("stale_after_days")
    print(f"[Context] 前提の基準日: {context.get('context_updated')}（{age}日経過）")
    if age is not None and stale_after is not None and age > stale_after:
        print(
            f"[Context] WARNING: 前提が {stale_after} 日を超えて更新されていません。"
            "data/context.json を見直してください。",
            file=sys.stderr,
        )

    tl_age = timeline_age_days(context)
    tl_limit = context.get("timeline_stale_after_days")
    tl_latest = timeline_latest_date(context)
    print(
        f"[Context] 経緯の最新: {tl_latest}"
        f"（{tl_age}日経過 / 閾値 {tl_limit}日）"
    )
    if timeline_is_stale(context):
        print(
            f"[Context] WARNING: 経緯（timeline）が {tl_limit} 日を超えて追記されていません。"
            "推計は古い現況認識のまま出力されます。data/context.json の timeline に"
            "直近の事実を追記してください。",
            file=sys.stderr,
        )

    print(f"[Manual] Analyzing with {CLAUDE_LABEL}（{args.samples} 回）...")
    samples = collect_samples(estimate, news_items, context, n=args.samples)
    need = min(MIN_SAMPLES, args.samples)
    if len(samples) < need:
        print(f"[Manual] 確率が読めた回が {len(samples)} 回で、{need} 回に足りません。"
              "更新しません（前回の値を残します）。", file=sys.stderr)
        sys.exit(1)

    data = aggregate_samples(samples, context)
    if data is None:
        print("[Manual] 回ごとの答えが割れ、中央値の合計が 0 になりました。更新しません（前回の値を残します）。",
              file=sys.stderr)
        sys.exit(1)
    model_id = sample_model_id(samples)
    print(f"[Manual] 中央値: {data['scenario']} / 幅: {data['scenario_range']} / モデル: {model_id or '不明'}")
    if CLAUDE_MODEL.startswith("claude-") and model_id != CLAUDE_MODEL:
        print(f"::warning::指定したモデル {CLAUDE_MODEL} と、答えたモデル {model_id or '不明'} が違います。"
              "確率の系列が切れていないか確かめてください。", file=sys.stderr)

    data["reported_figures"] = verify_reported_figures(samples, news_items)
    price_warnings = []
    sentences = verify_note_sentences(samples[nearest_sample(samples)], news_items, load_reference_prices(),
                                      price_warnings)
    data["note_sentences"] = sentences
    # 価格が EIA と食い違って捨てた文。表示には使わず、scripts/check_consistency.py が WARN に出す
    data["note_price_warnings"] = price_warnings
    # 互換のため、確かめた文をつないだものを今までどおり持つ（どこにも表示していない。2026-10-26 確認）
    data["last_manual_note"] = "".join(s["text"] for s in sentences)

    status_quo_ai = verify_status_quo(samples, news_items)

    manual = build_manual_json(data, context, load_existing_manual())
    inputs_path = scenario_inputs_path(manual["updated_at"])
    entry = scenario_log_entry(manual, len(news_items), model_id, status_quo_ai, inputs_path, feeds_version)

    if args.dry_run:
        print("[Manual] --dry-run のため書き込みません。")
        print(json.dumps(data, ensure_ascii=False, indent=2))
        if args.dry_run_entry:
            # リポジトリの外（Actions の RUNNER_TEMP など）に置き、見張りの試し実行が読む
            write_json(entry, args.dry_run_entry)
            print(f"[Manual] 予測の記録に足すはずだった1行を {args.dry_run_entry} に書きました")
        if args.dry_run_inputs:
            write_json(scenario_inputs_record(manual["updated_at"], news_items, feeds_version=feeds_version),
                       args.dry_run_inputs)
            print(f"[Manual] 推計に渡した見出し {len(news_items)} 件を {args.dry_run_inputs} に書きました")
        return

    save_manual(manual)
    os.makedirs(SCENARIO_INPUTS_DIR, exist_ok=True)
    write_json(scenario_inputs_record(manual["updated_at"], news_items, feeds_version=feeds_version), inputs_path)
    print(f"[Manual] 推計に渡した見出し {len(news_items)} 件を {inputs_path} に書きました")
    append_scenario_log(entry)

    # 隻数の AI 推計（data/ais-estimate.json）は 2026-10 の見直しで書かなくなった。
    # 通航数は IMF PortWatch で測る（scripts/fetch_portwatch.py）。ファイルは記録として残す

    print("[Manual] Done.")
    print(f"  シナリオA: {data['scenario']['A_diplomacy_pct']}%")
    print(f"  報道値: {len(data['reported_figures'])} 件")
    print(f"  状況メモ: {data['last_manual_note'] or '—'}")

if __name__ == "__main__":
    main()
