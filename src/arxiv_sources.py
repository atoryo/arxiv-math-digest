"""arXiv 公式 RSS と Atom API の読み取り。"""
from collections import Counter
from hashlib import sha256
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from xml.etree import ElementTree as ET

import requests

RSS = "https://rss.arxiv.org/rss/"
API = "https://export.arxiv.org/api/query"
A = "{http://www.w3.org/2005/Atom}"
X = "{http://arxiv.org/schemas/atom}"
MATH = "AC AG AP AT CA CO CT CV DG DS FA GM GN GR GT HO IT KT LO MG MP NA NT OA OC PR QA RA RT SG SP ST".split()


class SourceError(ValueError):
    """取得結果の欠落や不整合。"""


class Client:
    """全リクエストを直列化し、一時障害だけを再試行する。"""

    def __init__(self):
        self.last = 0

    def get(self, url, params=None, *, diagnostic=None, raw_path=None, as_text=False):
        for attempt in range(3):
            time.sleep(max(0, self.last + 3.1 - time.monotonic()))
            self.last = time.monotonic()
            try:
                response = requests.get(url, params=params, timeout=(10, 45), allow_redirects=False)
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise SourceError("通信失敗") from None
                time.sleep(3 * 2**attempt)
                continue
            if diagnostic is not None:
                diagnostic["http_status"] = response.status_code
                diagnostic["observed_at"] = datetime.now(UTC).isoformat()
            if response.status_code == 200:
                if raw_path is not None:
                    raw_path.write_bytes(response.content)
                    diagnostic["xml_file"] = raw_path.name
                return response.text if as_text else ET.fromstring(response.content)
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise SourceError(f"HTTP {response.status_code}")
            delay = response.headers.get("Retry-After", "0")
            seconds = int(delay) if delay.isdigit() else (
                parsedate_to_datetime(delay) - datetime.now(UTC)
            ).total_seconds()
            if seconds > 120:
                raise SourceError("再試行待ち時間が上限を超過")
            time.sleep(max(seconds, 3 * 2**attempt))


def field(node, tag):
    value = node.findtext(tag)
    if not value or not value.strip():
        raise SourceError(f"要素がありません: {tag}")
    return value.strip()


def feed(client, category, diagnostics, xml_dir):
    diagnostic = dict(url=RSS + category, http_status=None, observed_at=None)
    diagnostics.append(diagnostic)
    raw_path = xml_dir / f"{category}.xml" if xml_dir else None
    channel = client.get(RSS + category, diagnostic=diagnostic, raw_path=raw_path).find("channel")
    if channel is not None:
        items = channel.findall("item")
        signatures = sorted(ET.tostring(item, encoding="utf-8") for item in items)
        diagnostic["items_sha256"] = sha256(b"\0".join(signatures)).hexdigest()
        diagnostic.update(title=channel.findtext("title"), link=channel.findtext("link"),
                          description=channel.findtext("description"), pub_date=channel.findtext("pubDate"),
                          last_build_date=channel.findtext("lastBuildDate"), item_count=len(items),
                          announcement_counts=dict(Counter(i.findtext(X + "announce_type") or "unknown"
                                                           for i in items)))
    if channel is None or field(channel, "title") != f"{category} updates on arXiv.org":
        raise SourceError("想定外の RSS チャンネル")
    stamp = parsedate_to_datetime(field(channel, "pubDate"))
    if stamp.tzinfo is None:
        raise SourceError("RSS の時差が不明")
    diagnostic["announcement_date"] = stamp.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    return stamp, items, diagnostic


def parse_item(item):
    match = re.fullmatch(r"oai:arXiv.org:((?:[0-9]{4}\.[0-9]{4,5}|[a-zA-Z.-]+/[0-9]{7}))v([1-9][0-9]*)", field(item, "guid"))
    if not match:
        raise SourceError("不正な arXiv ID")
    paper_id, version = match.groups()
    kind = field(item, X + "announce_type")
    if kind not in {"new", "cross", "replace", "replace-cross"}:
        raise SourceError("不明な告知種別")
    cats = [c.text for c in item.findall("category") if c.text]
    if not cats:
        raise SourceError("カテゴリがありません")
    abstract = field(item, "description").partition("Abstract:")[2].strip()
    return dict(arxiv_id=paper_id, version=int(version), announcement_type=kind,
                title=field(item, "title"), abstract=abstract or None, categories=cats,
                rss_creator=item.findtext("{http://purl.org/dc/elements/1.1/}creator"),
                rss_item_pub_date=item.findtext("pubDate"), scheduled_public_at=None,
                authors=None, primary_category=None, submitted_at=None, updated_at=None,
                public_at=None, html_url=None, abstract_url=f"https://arxiv.org/abs/{paper_id}v{version}",
                pdf_url=f"https://arxiv.org/pdf/{paper_id}v{version}")


def enrich(client, records, *, fill_abstract=False):
    """既知の版付き ID を分割し、短いページでも受領件数だけ進める。"""
    by_id = {f"{p['arxiv_id']}v{p['version']}": p for p in records}
    ids = list(by_id)
    for offset in range(0, len(ids), 50):
        group = ids[offset:offset + 50]
        seen = set()
        while len(seen) < len(group):
            root = client.get(API, dict(id_list=",".join(group), start=len(seen), max_results=len(group)-len(seen)))
            entries = root.findall(A + "entry")
            if not entries:
                raise SourceError("API ページに未取得 ID が残っています")
            for entry in entries:
                key = field(entry, A + "id").partition("/abs/")[2]
                if key not in group or key in seen:
                    raise SourceError("API の版付き ID が不一致または重複")
                primary = entry.find(X + "primary_category")
                categories = [c.get("term") for c in entry.findall(A + "category") if c.get("term")]
                paper = by_id[key]
                paper.update(
                    authors=[field(a, A + "name") for a in entry.findall(A + "author")] or None,
                    primary_category=primary.get("term") if primary is not None else None,
                    categories=list(dict.fromkeys(paper["categories"] + categories)),
                    submitted_at=field(entry, A + "published"), updated_at=field(entry, A + "updated"))
                if fill_abstract and not paper["abstract"]:
                    paper["abstract"] = (entry.findtext(A + "summary") or "").strip() or None
                seen.add(key)


def verification_paper(identifier, client=None):
    """入力された ID と版に一致する公式 Atom エントリを1件だけ読み取る。"""
    pattern = r"(\d{4}\.\d{4,5}|[A-Za-z.-]+/\d{7})(?:v([1-9]\d*))?"
    requested = re.fullmatch(pattern, identifier)
    if not requested:
        raise SourceError("不正な arXiv ID")
    entries = (client or Client()).get(API, {"id_list": identifier, "max_results": 1}).findall(A + "entry")
    if len(entries) != 1:
        raise SourceError("指定論文を確認できません")
    entry = entries[0]
    actual = re.fullmatch(pattern, field(entry,A+"id").partition("/abs/")[2])
    if not actual or not actual[2] or actual[1]!=requested[1] or requested[2] not in (None, actual[2]):
        raise SourceError("指定 ID と Atom 応答が不一致")
    cats = [node.get("term","") for node in entry.findall(A+"category")]
    if not any(c.startswith("math.") for c in cats):
        raise SourceError("数学カテゴリ外")
    primary = entry.find(X+"primary_category")
    return dict(arxiv_id=actual[1], version=int(actual[2]), title=field(entry,A+"title"),
                abstract=field(entry,A+"summary"), categories=cats,
                primary_category=primary.get("term") if primary is not None else None,
                authors=[field(a,A+"name") for a in entry.findall(A+"author")])
