"""公式 recent 一覧から、RSS 履歴との照合候補を抽出する。"""
import re
from html.parser import HTMLParser

from arxiv_sources import SourceError

URL = "https://arxiv.org/list/math/recent"


class Listing(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.totals = set()

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "a" and fields.get("title") == "Abstract":
            link = fields.get("href", "")
            if not link.startswith("/abs/"):
                raise SourceError("想定外の一覧リンク")
            self.ids.append(link[5:])

    def handle_data(self, text):
        for count in re.findall(r"Total of\s+(\d+)\s+entries", text):
            self.totals.add(int(count))


def candidates(client):
    """一覧が途中で変化した兆候があれば、完全な照合として扱わない。"""
    seen = set()
    total = None
    while total is None or len(seen) < total:
        page = Listing()
        page.feed(client.get(URL, dict(skip=len(seen), show=250), as_text=True))
        page.close()
        if len(page.totals) != 1:
            raise SourceError("recent 一覧の総数不明")
        current = page.totals.pop()
        if total is not None and current != total:
            raise SourceError("recent 一覧が取得中に更新")
        total = current
        if len(page.ids) != min(250, total - len(seen)):
            raise SourceError("recent 一覧の件数不一致")
        for identifier in page.ids:
            if identifier in seen:
                raise SourceError("recent 一覧の重複")
            seen.add(identifier)
            yield identifier
