"""Read-time evidence, independent of immutable intake statistics."""

from datetime import datetime, timedelta

from app.core.time import as_utc
from app.modules.catalog.title_identity import normalize_identity_text as key


def classify(event, author, meta, member, earlier, same_title):
    uploaded = None
    try:
        uploaded = as_utc(datetime.fromisoformat(str(meta.get("uploaded_at"))))
    except (TypeError, ValueError):
        pass
    names = {key(name) for name in [author.name, *author.aliases, *author.circle_names]}
    names.discard("")
    artists = meta.get("artists")
    credits = (
        {key(a) for a in artists if isinstance(a, str)} if isinstance(artists, list) else set()
    )
    credits.discard("")
    signed = (
        event.provider == "wnacg"
        and meta.get("author_match") == "creator_credit_exact"
        and key(str(meta.get("author_query") or "")) in names
    ) or (event.provider == "nhentai" and bool(names & credits))
    if not member or not signed:
        label = "待核实 · 作者或来源证据不足"
    elif earlier or event.event_type == "edition_discovered":
        label = "已有作品 · 新版本"
    elif same_title:
        label = "同作者同名 · 待排重"
    elif len(credits) > 1:
        label = "多人署名 · 待核实收录内容"
    elif not uploaded or uploaded > as_utc(event.created_at) + timedelta(days=1):
        label = "首次收录 · 发布时间待核实"
    elif as_utc(event.created_at) - uploaded > timedelta(days=30):
        label = "历史上传 · 首次收录"
    else:
        label = "近期上传 · 作者署名匹配"
    return label, uploaded
