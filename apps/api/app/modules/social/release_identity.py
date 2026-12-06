"""Evidence that can establish a work rather than another post about it."""

import re
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import parse_qs, unquote, urlsplit

from app.db.models import ReleaseSignal, SocialPost
from app.modules.catalog.title_identity import normalize_identity_text

_MERCHANDISE = re.compile(
    r"抱き枕|アクスタ|アクリル|アクキー|キーホルダー|タペストリー|トレカ|フィギュア|"
    r"グッズ|ポストカード|周边|手办|\b(?:figure|keychain|merchandise)\b",
    re.I,
)
_ADAPTATION = re.compile(
    r"ボイスコミック|音声作品|ドラマcd|実写作品|実写化|/mono/dvd/|\blive.action\b", re.I
)
_BOOK = re.compile(r"新刊|新作同人誌|漫画|マンガ|同人誌|掲載|\bmanga\b", re.I)
_RELEASE = re.compile(
    r"新刊|新作|発売|配信開始|販売開始|予約|頒布|掲載|委託|刊行|\b(?:release|preorder)\b", re.I
)
_ACTUAL_LISTING = re.compile(
    r"通販(?:お知らせ|おしらせ)|予約(?:中|開始|受付)|販売開始|配信開始|"
    r"発売(?:日|予定|しました)|頒布(?:予定|開始)|\bpreorder\b", re.I
)
_SAMPLE = re.compile(
    r"サンプル|試し読み|本文見本|表紙|タイムラプス|\b(?:sample|preview|cover)\b", re.I
)
_LABEL = re.compile(
    r"^(?:c\d{2,3}|\d+[/月]\d+.*|\d+日目.*|.*(?:限定セット|専売セット|まとめ発送予約|同人誌ベスト\s*\d+))$",
    re.I,
)
_START_KINDS = {"new_release", "preorder", "on_sale", "release_preview", "cover_reveal"}


def title_key(title: str | None) -> str:
    return normalize_identity_text(title or "")


def contains_title(text: str, title: str) -> bool:
    if len(title) < 3:
        return False
    return re.search(rf"{re.escape(title)}(?!\d)", title_key(text)) is not None


def usable_title(title: str | None, post: SocialPost) -> bool:
    if not title:
        return False
    value = unicodedata.normalize("NFKC", title).strip()
    if len(title_key(value)) < 2 or _LABEL.fullmatch(value) or _MERCHANDISE.search(value):
        return False
    # A circle's name in the placement notice is often the first quoted string.
    return not re.search(
        rf"サークル\s*[「『【]\s*{re.escape(value)}\s*[」』】]",
        unicodedata.normalize("NFKC", post.text or ""),
        re.I,
    )


def book_context(signal: ReleaseSignal, post: SocialPost, thread_text: str = "") -> bool:
    body = unicodedata.normalize("NFKC", post.text or "")
    urls = " ".join(unquote(url) for url in signal.store_urls)
    headline = re.split(r"[。！!\n]", body.strip(), maxsplit=1)[0]
    if _ADAPTATION.search(f"{headline} {urls} {thread_text}"):
        return False
    if _ADAPTATION.search(body) and not (
        contains_title(headline, title_key(signal.title)) and _ACTUAL_LISTING.search(headline)
    ):
        return False
    return not _MERCHANDISE.search(body) or bool(
        usable_title(signal.title, post)
        and (contains_title(body, title_key(signal.title))
            or contains_title(post.ocr_text or "", title_key(signal.title)))
        and _BOOK.search(body)
    )


def listing_keys(urls: list[str]) -> set[str]:
    keys = set()
    for url in urls:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower().removeprefix("www.")
        except ValueError:
            continue
        path = parts.path
        if host == "melonbooks.co.jp":
            product = parse_qs(parts.query).get("product_id", [""])[0]
            if product.isdecimal() and path.endswith("/detail.php"):
                keys.add(f"melon:{product}")
        elif host == "dlsite.com":
            product = re.search(r"/(?:announce|work)/=/product_id/([a-z]+\d+)\.html", path, re.I)
            if product:
                keys.add(f"dlsite:{product[1].lower()}")
        elif host == "booth.pm" or host.endswith(".booth.pm"):
            product = re.fullmatch(r"(?:/[a-z-]+)?/items/(\d+)/?", path)
            if product:
                keys.add(f"booth:{product[1]}")
        elif host == "ec.toranoana.jp":
            product = re.fullmatch(r"/tora_r/ec/item/(\d+)/?", path)
            if product:
                keys.add(f"tora:{product[1]}")
        elif host in {"dmm.co.jp", "fanza.co.jp"}:
            product = re.search(r"/dc/doujin/-/detail/=/cid=([a-z0-9_]+)", path, re.I)
            if product:
                keys.add(f"fanza:{product[1].lower()}")
    return keys


def establishes_work(
    signal: ReleaseSignal, post: SocialPost, has_new_work: bool | None, thread_text: str = ""
) -> bool:
    if (
        signal.kind not in _START_KINDS
        or has_new_work is False
        or not usable_title(signal.title, post)
        or not book_context(signal, post, thread_text)
    ):
        return False
    body = unicodedata.normalize("NFKC", post.text or "")
    title = title_key(signal.title)
    # Storefront landing pages, Pixiv, and Fanbox posts do not identify a product.
    own_listing = listing_keys(post.links)
    announces = contains_title(body, title) and bool(_RELEASE.search(body))
    if signal.kind in {"release_preview", "cover_reveal"} or _SAMPLE.search(body):
        return bool(
            (announces and (_ACTUAL_LISTING.search(body) or own_listing))
            or (signal.kind == "release_preview" and own_listing and has_new_work)
        )
    return announces or bool(own_listing and has_new_work and post.post_type != "reply")


def possible_ocr_typo(left: str, right: str) -> bool:
    if min(len(left), len(right)) < 5 or re.findall(r"\d+", left) != re.findall(r"\d+", right):
        return False
    differences = [
        op for op in SequenceMatcher(None, left, right).get_opcodes() if op[0] != "equal"
    ]
    return len(differences) == 1 and max(
        differences[0][2] - differences[0][1], differences[0][4] - differences[0][3]
    ) == 1
