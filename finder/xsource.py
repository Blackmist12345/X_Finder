"""X のポストを取りに行く先(2026-12-19 に TwitterAPI.io が終了したので切り替えた)。

- 検索: Redly(GET https://api.redly.dev/v1/x/search/posts)。返事は ID・本文・投稿日時・投稿者の @ID だけ
- 中身(投稿者の ID・フォロワー数・画像・引用元・返信元): SocialData(POST /twitter/tweets-by-ids、100 件ずつ)
- プロフィール: SocialData(GET /twitter/user/{username})

ほかの部品は TwitterAPI.io の形(author.userName・quoted_tweet・inReplyToId など)のポストを読むので、
SocialData の返事はここで同じ形に直してから渡す(to_tio)。
公式の説明: https://redly.dev/twitterapi-io-alternative/SKILL.md 、https://docs.socialdata.tools/
"""
import time

import requests

REDLY_SEARCH_URL = "https://api.redly.dev/v1/x/search/posts"
REDLY_MAX_QUERY = 200          # Redly の q は 200 字まで
# Redly の検索は 1 件 3 クレジット、中身のあるページは最低 3 クレジット、空のページは無料
# (https://redly.dev/twitterapi-io-alternative 「3,000 credits per 1,000 results」・管理画面の記録で確認)。
REDLY_CREDITS_PER_RESULT = 3
REDLY_MIN_CREDITS_PER_PAGE = 3
# 1 クレジットの値段は買うパックで違う。80,000 クレジット $29 を少しずつ買い足す(2026-12-21 決定)。
REDLY_USD_PER_CREDIT = 29 / 80000
SD_BASE = "https://api.socialdata.tools"
SD_MAX_IDS = 100               # tweets-by-ids に一度に送れる ID の上限
SD_USD_PER_ITEM = 0.0002       # ポスト 1 件・ユーザー 1 人 $0.0002(socialdata.tools/pricing)


class SourceError(Exception):
    """設定やキーの誤りなど、時間をおいても直らない失敗。"""


class TransientSourceError(SourceError):
    """混雑・不調など、時間をおけば直ることが多い失敗。"""


def _get_json(http, method, url, *, headers, what, timeout=30, tries=4, **kw):
    """429・5xx・接続の失敗はやり直す。返り値は (HTTP の番号, JSON, 各回の結果)。"""
    log = []
    res = None
    for attempt in range(tries):
        try:
            send = http.post if method == "POST" else http.get
            res = send(url, headers=headers, timeout=timeout, **kw)
        except requests.RequestException as e:
            log.append("タイムアウト" if isinstance(e, requests.Timeout) else "接続できず" if isinstance(e, requests.ConnectionError) else type(e).__name__)
            if attempt == tries - 1:
                raise TransientSourceError(f"{what}: 接続に失敗しました: {e}(各回: {'、'.join(log)})") from e
            time.sleep(2 ** (attempt + 1))
            continue
        log.append(f"HTTP {res.status_code}")
        if res.status_code == 429 or res.status_code >= 500:
            if attempt == tries - 1:
                raise TransientSourceError(f"{what}: 再試行後も取得できませんでした(各回: {'、'.join(log)})")
            try:
                wait = float(res.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                wait = 0
            time.sleep(max(wait, 2 ** (attempt + 1)))
            continue
        break
    try:
        data = res.json() if res.content else None
    except ValueError:
        data = None
    return res.status_code, data, log


# ---- SocialData の返事を TwitterAPI.io の形に直す ----

def to_author(user):
    """SocialData のユーザーを TwitterAPI.io の author の形にする。"""
    if not user:
        return {}
    url = user.get("url")
    return {
        "id": user.get("id_str") or (str(user["id"]) if user.get("id") is not None else None),
        "userName": user.get("screen_name"),
        "name": user.get("name"),
        "followers": user.get("followers_count"),
        "following": user.get("friends_count"),
        "description": user.get("description"),
        "location": user.get("location"),
        "profilePicture": user.get("profile_image_url_https"),
        # プロフィールの URL 欄(store.profile_links が entities.url.urls[].expanded_url を読む)
        "entities": {"url": {"urls": [{"expanded_url": url}]}} if url else {},
    }


def to_tio(t):
    """SocialData のポストを TwitterAPI.io のポストの形にする。"""
    if not t:
        return None
    user = t.get("user") or {}
    tid = t.get("id_str") or (str(t["id"]) if t.get("id") is not None else None)
    handle = user.get("screen_name")
    out = {
        "id": tid,
        "text": t.get("full_text") or t.get("text") or "",
        "url": f"https://x.com/{handle or 'i'}/status/{tid}" if tid else None,
        "createdAt": t.get("tweet_created_at"),
        "author": to_author(user),
        "inReplyToId": t.get("in_reply_to_status_id_str"),
        "inReplyToUserId": t.get("in_reply_to_user_id_str"),
        "inReplyToUsername": t.get("in_reply_to_screen_name"),
        "conversationId": t.get("conversation_id_str"),
        "entities": t.get("entities") or {},
    }
    ext = t.get("extended_entities")
    if ext:
        out["extendedEntities"] = ext
    if t.get("quoted_status"):
        out["quoted_tweet"] = to_tio(t["quoted_status"])
    if t.get("retweeted_status"):
        out["retweeted_tweet"] = to_tio(t["retweeted_status"])
    return out


# ---- SocialData ----

def sd_headers(api_key):
    return {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}


def lookup_tweets(api_key, ids, session=None, empty_guard=True):
    """ids のポストを {id: TwitterAPI.io の形のポスト} で返す(見られないものは入らない)。

    返り値は (tweets, 呼び出し回数, 返ってきた件数)。
    empty_guard: 3 件以上まとめて頼んで 1 件も返らないのは、消えたのではなく向こうの不調のことが多いので失敗にする。
    """
    if not api_key:
        raise SourceError("SOCIALDATA_API_KEY が設定されていません")
    http = session or requests.Session()
    out, calls, returned = {}, 0, 0
    ids = [str(i) for i in ids]
    for i in range(0, len(ids), SD_MAX_IDS):
        part = ids[i:i + SD_MAX_IDS]
        calls += 1
        status, data, log = _get_json(http, "POST", f"{SD_BASE}/twitter/tweets-by-ids", headers=sd_headers(api_key),
                                      json={"ids": part}, what="SocialData(ポストの中身)", timeout=60)
        if status == 402:
            raise SourceError("SocialData の残高がありません。チャージしてください (402)")
        if status != 200:
            raise SourceError(f"SocialData がエラーを返しました ({status}): {str(data)[:200]}")
        tweets = data if isinstance(data, list) else (data or {}).get("tweets") if isinstance(data, dict) else None
        if not isinstance(tweets, list):
            raise SourceError(f"SocialData の答えが読めませんでした: {str(data)[:200]}")
        got = [to_tio(t) for t in tweets if t]
        got = [t for t in got if t and t.get("id")]
        if empty_guard and len(part) >= 3 and not got:
            raise TransientSourceError(f"{len(part)}件まとめて 1 件も返ってきませんでした")
        returned += len(got)
        out.update({t["id"]: t for t in got})
        if i + SD_MAX_IDS < len(ids):
            time.sleep(0.3)
    return out, calls, returned


def lookup_user(api_key, handle, session=None):
    """(result, author, note) を返す。result は ok / not_found / unavailable。調べられなければ SourceError。"""
    if not api_key:
        raise SourceError("SOCIALDATA_API_KEY が設定されていません")
    http = session or requests.Session()
    status, data, _ = _get_json(http, "GET", f"{SD_BASE}/twitter/user/{handle}", headers=sd_headers(api_key),
                                what="SocialData(プロフィール)", tries=3)
    if status == 404:
        return "not_found", None, str((data or {}).get("message") or "user not found")[:200]
    if status == 403:  # 鍵アカウント・凍結など
        return "unavailable", None, str((data or {}).get("message") or "unavailable")[:200]
    if status == 402:
        raise SourceError("SocialData の残高がありません。チャージしてください (402)")
    if status != 200 or not isinstance(data, dict):
        raise SourceError(f"SocialData がエラーを返しました ({status}): {str(data)[:200]}")
    author = to_author(data)
    if not author.get("id") or author.get("followers") is None:
        raise SourceError(f"プロフィールが入っていませんでした: {str(data)[:200]}")
    return "ok", author, None


# ---- Redly ----

def redly_page(api_key, q, cursor=None, session=None):
    """検索を 1 ページ取る。返り値は (posts, next_cursor, 使ったクレジット, HTTP の番号, 各回の結果)。"""
    if not api_key:
        raise SourceError("REDLY_API_KEY が設定されていません")
    if len(q) > REDLY_MAX_QUERY:
        raise SourceError(f"検索式が {len(q)}字です。Redly は {REDLY_MAX_QUERY}字までなので、撮影者語・募集語を減らしてください")
    http = session or requests.Session()
    params = {"q": q, "limit": 100}
    if cursor:
        params["cursor"] = cursor
    status, data, log = _get_json(http, "GET", REDLY_SEARCH_URL, headers={"Authorization": f"Bearer {api_key}",
                                  "Accept": "application/json"}, params=params, what="Redly(検索)")
    if status == 402:
        raise SourceError("Redly の残高がありません。チャージしてください (402)")
    if status != 200 or not isinstance(data, dict):
        err = (data or {}).get("error") if isinstance(data, dict) else None
        raise SourceError(f"Redly がエラーを返しました ({status}): {str(err or data)[:200]}")
    posts = [p for p in data.get("data") or [] if p.get("id")]
    # 返事の usage.cost は管理画面の請求より少なく出るので使わず、料金表どおりに数える
    credits = redly_credits(len(posts))
    nxt = data.get("next_cursor") if data.get("has_more") else None
    return posts, nxt, credits, status, log


def redly_credits(results):
    """1 ページで返ってきた件数に対して請求されるクレジット。"""
    if not results:
        return 0
    return max(REDLY_MIN_CREDITS_PER_PAGE, results * REDLY_CREDITS_PER_RESULT)


def redly_usd(credits):
    return credits * REDLY_USD_PER_CREDIT


def sd_usd(items):
    return items * SD_USD_PER_ITEM
