"""MinerU batch adapter for the intake queue. Never extract remote filenames to disk."""
from collections import Counter
from html import unescape
import json
from pathlib import Path
import re
import time
import unicodedata
from zipfile import ZipFile

import httpx
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class MinerUSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / ".env.mineru",
                                      env_prefix="MINERU_", extra="ignore")
    api_token: str = Field(default="", repr=False)
    api_base_url: str = "https://mineru.net"
    model_version: str = "vlm"

    @property
    def ready(self):
        return bool(self.api_token.strip()) and self.api_base_url.rstrip("/") == "https://mineru.net"


class ParseError(Exception):
    """Only messages safe to expose to the curator."""


def api_data(response):
    if response.status_code == 200:
        body = response.json()
        if body.get("code") == 0:
            return body["data"]
    raise ParseError("MinerU 未接受请求，请检查解析令牌、额度和服务状态。")


def signed_url(url):
    if httpx.URL(url).scheme != "https":
        raise ParseError("MinerU 文件地址无效。")
    return url


def fetch_archive(settings, folder, batch_id, save_batch):
    """Resume an uploaded batch on transient failure without resending the paper."""
    headers = {"Authorization": "Bearer " + settings.api_token.strip()}
    base = "https://mineru.net/api/v4/"
    with httpx.Client(timeout=httpx.Timeout(120, connect=15), trust_env=False) as client:
        if not batch_id:
            request = dict(files=[dict(name="paper.pdf", data_id="fiberscope-" + folder.name[:24],
                                       is_ocr=False)], model_version=settings.model_version,
                           enable_table=True, enable_formula=True)
            batch = api_data(client.post(base + "file-urls/batch", json=request, headers=headers))
            with (folder / "paper.pdf").open("rb") as stream:
                client.put(signed_url(batch["file_urls"][0]), content=stream).raise_for_status()
            batch_id = batch["batch_id"]
            save_batch(batch_id)
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            response = client.get(base + "extract-results/batch/" + batch_id, headers=headers)
            # Only the batch endpoint can invalidate the batch. A signed download
            # URL can expire independently; never resend the PDF automatically.
            if response.status_code in (404, 410):
                save_batch(None)
                raise ParseError("MinerU 批次不存在或已过期。重试将重新上传 PDF，可能消耗额度。")
            data = api_data(response)
            items = data["extract_result"]
            if items and items[0]["state"] == "failed":
                save_batch(None)
                raise ParseError("MinerU 未能解析这份文件，请检查 PDF 后重试。")
            if items and items[0]["state"] == "done":
                url = signed_url(items[0]["full_zip_url"])
                break
            time.sleep(5)
        else:
            raise ParseError("等待 MinerU 超时，可重试以继续获取结果。")
        tmp = folder / "result.part"
        with client.stream("GET", url) as response, tmp.open("wb") as output:
            response.raise_for_status()
            for chunk in response.iter_bytes(65536):
                if output.tell() + len(chunk) > 100_000_000:
                    raise ParseError("解析结果超过 100 MB，无法导入。")
                output.write(chunk)
        tmp.replace(folder / "mineru-result.zip")


def clean(text):
    text = unescape(re.sub(r"<[^>]+>", "", text))
    return " ".join(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).split())


def publication_year(header, text):
    # Citation and journal issue take precedence over online publication/copyright.
    criteria = [
        (text, r"to cite this article:.*?\(((?:19|20)\d\d)\)"),
        (header, r"\(((?:19|20)\d\d)\)\s*(?:\d+:|e\d+)"),
        (header, r"((?:19|20)\d\d)\s*年第\s*\d+\s*卷"),
        (text, r"((?:19|20)\d\d),\s*vol\."),
        (text, r"(?:©\s*(?:the author\(s\)\s*)?|published(?: online)?[: ]+[^\n]{0,32}?)((?:19|20)\d\d)"),
    ]
    for source, pattern in criteria:
        if match := re.search(pattern, source, re.I):
            return int(match[1])
    return None


def read_blocks(archive, pages):
    with ZipFile(archive) as z:
        members = z.infolist()
        files = [f for f in members if f.filename.endswith("_content_list.json")]
        if (len(members) > 10000 or sum(f.file_size for f in members) > 500_000_000
                or len(files) != 1 or files[0].file_size > 20_000_000):
            raise ParseError("解析包缺少唯一的内容清单或超出大小限制。")
        blocks = json.loads(z.read(files[0]))
    if not isinstance(blocks, list) or not blocks or not all(
        isinstance(b, dict) and isinstance(b.get("page_idx"), int) and 0 <= b["page_idx"] < pages
        for b in blocks
    ):
        raise ParseError("内容清单为空或页码超出 PDF 范围，请检查解析结果。")
    return blocks


def propose(archive, pages):
    blocks = read_blocks(archive, pages)
    counts = Counter(b.get("type") for b in blocks)
    front = [b for b in blocks if b["page_idx"] < 2 and b.get("type") == "text" and b.get("text")]
    text = [clean(b["text"]) for b in front]
    title_index = next((i for i, b in enumerate(front) if b.get("text_level") == 1), None)
    title = text[title_index] if title_index is not None else ""
    authors = []
    if title_index is not None:
        for b in front[title_index + 1:title_index + 4]:
            if b.get("text_level"):
                break
            # Some PDF ligatures are mislabelled as superscript affiliations.
            byline = re.sub(r"<sup>(f[ifl]|ff[il])</sup>", r"\1", b["text"])
            line = clean(re.sub(r"<sup>.*?</sup>", " · ", byline)).split("（")[0]
            line = unicodedata.normalize("NFC", line.replace("´", "\u0301"))
            if len(line) > 500 or re.search(r"\d{4}|https?://|abstract|university|received", line, re.I):
                continue
            if re.fullmatch(r"[\u4e00-\u9fff ·]+", line):
                line = re.sub(r"(?<=[\u4e00-\u9fff]{2}) (?=[\u4e00-\u9fff]{2})", "·", line).replace(" ", "")
            authors = [s.strip() for s in re.split(r"[,;，、；·&]|\s+and\s+", line) if s.strip()]
            break
    journal = "\n".join(clean(b["text"]) for b in blocks if b["page_idx"] == 0
                        and b.get("type") in {"header", "footer"} and b.get("text"))
    header = "\n".join(text[:16])
    year = publication_year(journal, header)
    doi = re.search(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", journal + "\n" + header, re.I)
    abstract = ""
    for i, line in enumerate(text):
        match = re.match(r"^(?:abstract\b|摘\s*要)\s*[:：]?\s*(.*)", line, re.I)
        if match:
            abstract = match[1] or (text[i + 1] if i + 1 < len(text) else "")
            break
    return dict(title=title[:1000], authors=authors, year=year,
                doi=doi[0].rstrip(".,;") if doi else "", abstract=abstract[:8000],
                preview="\n\n".join([journal, *text]).strip()[:5000], text_blocks=counts["text"],
                tables=counts["table"], images=counts["image"])
