"""N2 収集: Redly の検索で募集のポストを見つけ、SocialData で中身(投稿者・画像・引用元)を取る。

2026-12-19 に TwitterAPI.io が終了したので切り替えた(取りに行く部分は finder/xsource.py)。
途中で失敗したら CollectError を投げる。呼び出し側は検索時間枠を進めない。
"""
import time
from collections import namedtuple

import requests

from finder import filters, xsource

# Redly の検索式は 200 字まで。時間の指定(" since_time:… until_time:…" 約44字)を足しても収まる長さにする。
# 入りきらない除外語は収集後に取り除く。
MAX_QUERY_LENGTH = 150
# 検索式に入れる除外語の数の上限(TwitterAPI.io のとき、多いと0件になったため。Redly でも同じ上限にしておく)
MAX_QUERY_EXCLUDES = 10
MAX_PAGES = 50
BACKFILL_MAX_PAGES = 150  # 取り直しは時間枠が長いので多めに

Keys = namedtuple("Keys", ["redly", "socialdata"])


class CollectError(Exception):
    pass


class TransientCollectError(CollectError):
    """検索先が遅い・混んでいる・不調(タイムアウト、429、5xx)で取れなかった。

    設定やキーの誤りではなく、時間をおけば直ることが多い失敗。呼び出し側は、続いた時間を見てから知らせる。
    """


def cost_usd(tweets_returned, calls=0):
    """ID でポストを取ったときの費用(SocialData: 返ってきたポスト 1 件 $0.0002)。calls は昔の形に合わせた引数で使わない。"""
    return xsource.sd_usd(tweets_returned)


def base_query(group_a, group_b):
    """除外語を入れる前の (撮影者語 OR ...) (募集語 OR ...)。"""
    return "((" + " OR ".join(f'"{w}"' for w in group_a) + ") (" + " OR ".join(f'"{w}"' for w in group_b) + "))"


def build_query(group_a, group_b, search_excludes, max_length=MAX_QUERY_LENGTH, max_excludes=None):
    """(撮影者語 OR ...) (募集語 OR ...) -"除外語" ... を組み立てる。

    除外語は観測スコアの高い順に、文字数の上限と語数の上限(max_excludes、省略時は MAX_QUERY_EXCLUDES)まで入れる。
    入りきらなかった語は返り値の overflow に入れ、収集後に同じ基準で取り除く。
    """
    limit = MAX_QUERY_EXCLUDES if max_excludes is None else max_excludes
    base = base_query(group_a, group_b)
    query, used, overflow = base, [], []
    for item in sorted(search_excludes, key=lambda e: e.get("score", 0), reverse=True):
        candidate = f'{query} -"{item["word"]}"'
        if len(used) < limit and len(candidate) <= max_length:
            query = candidate
            used.append(item["word"])
        else:
            overflow.append(item["word"])
    return query, used, overflow


def fetch(keys, query, since_ts, until_ts, session=None, diag=None, max_pages=MAX_PAGES,
          pre_excludes=None, pre_skipped=None):
    """時間枠 [since_ts, until_ts) のポストをすべて取る。返り値は (tweets, calls, costs)。

    tweets は TwitterAPI.io の形のポスト(xsource.to_tio)。costs は {サービス名: (件数, ドル)}。
    diag にリストを渡すと、各ページの返事の要約(HTTP 状態・件数)を 1 行ずつ足す。
    pre_excludes(除外語のリスト)を渡すと、Redly の本文で除外語に当たったポストは SocialData に
    中身を取りに行かない(費用の節約。保存もしない)。pre_skipped にリストを渡すと (ID, 当たった語) を足す。
    """
    if not keys or not keys.redly:
        raise CollectError("REDLY_API_KEY が設定されていません")
    if not keys.socialdata:
        raise CollectError("SOCIALDATA_API_KEY が設定されていません")
    http = session or requests.Session()
    full_query = f"{query} since_time:{int(since_ts)} until_time:{int(until_ts)}"
    ids, seen, cursor, calls, credits = [], set(), None, 0, 0
    try:
        for page in range(1, max_pages + 1):
            posts, cursor, used, status, log = xsource.redly_page(keys.redly, full_query, cursor, http)
            calls += 1
            credits += used
            if diag is not None:
                diag.append(f"{page}ページ目: HTTP {status}・{len(posts)}件・次のページ {'あり' if cursor else 'なし'}"
                            + (f"(各回: {'、'.join(log)})" if len(log) > 1 else ""))
            for p in posts:
                pid = str(p["id"])
                if pid in seen:
                    continue
                seen.add(pid)
                hits = filters.find_words(p.get("text") or "", pre_excludes or [])
                if hits:
                    if pre_skipped is not None:
                        pre_skipped.append((pid, hits))
                    continue
                ids.append(pid)
            if not cursor or not posts:
                break
            time.sleep(0.3)
        else:
            raise CollectError(f"{max_pages}ページを超えました。時間枠を短くして再実行してください")
        details, sd_calls, returned = xsource.lookup_tweets(keys.socialdata, ids, http) if ids else ({}, 0, 0)
    except xsource.TransientSourceError as e:
        raise TransientCollectError(str(e)) from e
    except xsource.SourceError as e:
        raise CollectError(str(e)) from e
    # 見つけてから中身を取るまでの間に消えたポストは入らない
    tweets = [details[i] for i in ids if i in details]
    costs = {"redly": (len(seen), xsource.redly_usd(credits)), "socialdata": (returned, xsource.sd_usd(returned))}
    return tweets, calls + sd_calls, costs
