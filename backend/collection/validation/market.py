"""Read price indices as separate evaluation evidence, never as listings."""

import re
from urllib.parse import urlsplit

from backend.app.config.source_registry import SourceRegistry


def inspect_url(source, url, when):
    spec = SourceRegistry.load().require_local(source, when)
    parts = urlsplit(url)
    if (
        spec.family != "group58"
        or parts.scheme != "https"
        or parts.netloc != urlsplit(spec.acquisition_url).netloc
        or not re.fullmatch(r"/zujin/[a-z0-9_-]+/", parts.path)
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Not a registered aggregate market report")
    return spec.family


def rank_rows(strings, area, *, tabs=2):
    """Parse a five-tab report in the site's explicit 1,2,3,4,4+ order."""
    heading = re.compile(re.escape(area) + r"租金(最高|最低|上涨(?:最多)?|下跌(?:最多)?)的小区")
    kinds = ("high", "low", "up", "down")
    parts = heading.split(" ".join(strings))
    if tabs not in (2, 5) or len(parts) < 8 * tabs + 1:
        raise ValueError("Missing ranking sections")
    out = []
    for i in range(4 * tabs):
        label, text = parts[1 + i * 2 : 3 + i * 2]
        if label[:2] != ("最高", "最低", "上涨", "下跌")[i % 4]:
            raise ValueError("Rank order changed")
        names = re.findall(r"(?:^|\s)([^\s%↑↓]{2,65}?)\s+([0-9]+(?:[.][0-9]+)?)\s*元/月", text)
        if len(names) > 5 or (not names and "暂无数据" not in text):
            raise ValueError("Unexpected report structure")
        layout = 1 + i // 4 if i < 16 else "over4"
        out.extend([layout, kinds[i % 4], a, float(b)] for a, b in names)
    if not out:
        raise ValueError("Empty report")
    return out


def sections(soup, source, area):
    selector = {"anjuke": "li.price-most-mod", "wuba": "div.rank-item"}[source]
    boxes = [
        n
        for n in soup.select(selector)
        if re.search(re.escape(area) + "租金(?:最高|最低|上涨|下跌).*?的小区", n.get_text(strip=True))
    ]
    if not boxes:
        raise ValueError("Rank table not available")
    labels = ("一室", "二室", "三室", "四室", "四室以上")
    first = boxes[0]
    # Confirm the tabs associated with the community rank widget, not district price tabs.
    parents = [node for node in list(first.parents)[:5] if node.name not in ("html", "body", "[document]")]
    if not any(tuple(x for x in node.stripped_strings if x in labels)[:5] == labels for node in parents):
        raise ValueError("Unverified layout order")
    return [s for box in boxes for s in box.stripped_strings]
