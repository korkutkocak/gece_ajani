import datetime
import html
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
TR_TZ = datetime.timezone(datetime.timedelta(hours=3))
DEFAULT_TIMEOUT = 30
GEMINI_TIMEOUT = 180
MAX_ITEMS = 60
MAX_DESC_LEN = 200
MAX_PAGE_TEXT_LEN = 1500


def log(message: str) -> None:
    print(message, flush=True)


def http_request(
    url: str,
    method: str = "GET",
    headers: dict | None = None,
    data: bytes | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = 2,
    retry_delay: int = 3,
) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(retry_delay)
    raise last_error


def decode_bytes(raw: bytes, url: str = "") -> str:
    if "resmigazete.gov.tr/eskiler/" in url.lower():
        try:
            return raw.decode("windows-1254")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def truncate_text(text: str, limit: int) -> str:
    text = clean_text(text)
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def read_lines_file(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


class FihristParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_item_div = False
        self.div_depth = 0
        self.in_anchor = False
        self.current_href = ""
        self.current_text: list[str] = []
        self.items: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = dict(attrs)
        if tag == "div":
            classes = (attr_dict.get("class") or "").split()
            if not self.in_item_div and "fihrist-item" in classes:
                self.in_item_div = True
                self.div_depth = 1
            elif self.in_item_div:
                self.div_depth += 1
        elif tag == "a" and self.in_item_div:
            self.in_anchor = True
            self.current_href = (attr_dict.get("href") or "").strip()
            self.current_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.in_anchor:
            title = clean_text("".join(self.current_text))
            title = re.sub(r"^[\s–—-]+", "", title).strip()
            if title and self.current_href:
                self.items.append((title, self.current_href))
            self.in_anchor = False
            self.current_href = ""
            self.current_text = []
        elif tag == "div" and self.in_item_div:
            self.div_depth -= 1
            if self.div_depth <= 0:
                self.in_item_div = False
                self.div_depth = 0

    def handle_data(self, data: str) -> None:
        if self.in_anchor:
            self.current_text.append(data)


class PlainTextParser(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self.SKIP_TAGS:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            stripped = data.strip()
            if stripped:
                self.chunks.append(stripped)

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.chunks)).strip()


def fetch_resmi_gazete(today_str: str) -> tuple[list[dict], str]:
    log("Resmî Gazete okunuyor...")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={today_str}"
    try:
        raw = http_request(url)
        page_html = decode_bytes(raw, url)
        parser = FihristParser()
        parser.feed(page_html)
        items = []
        for title, href in parser.items:
            full_link = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            items.append(
                {
                    "title": title,
                    "link": full_link,
                    "date": today_str,
                    "source": "Resmî Gazete",
                    "description": "",
                }
            )
        log(f"Resmî Gazete: {len(items)} madde alındı.")
        return items, f"{len(items)} madde"
    except Exception as exc:
        log(f"Resmî Gazete okunamadı: {exc}")
        return [], f"Hata: {exc}"


def parse_rss_items(xml_bytes: bytes, source_name: str, limit: int) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []

    # RSS 2.0
    rss_nodes = root.findall(".//item")
    if rss_nodes:
        for node in rss_nodes[:limit]:
            title = clean_text(node.findtext("title") or "")
            link = (node.findtext("link") or "").strip()
            pub_date = clean_text(node.findtext("pubDate") or "")
            desc = truncate_text(node.findtext("description") or "", MAX_DESC_LEN)
            if title and link:
                items.append(
                    {
                        "title": title,
                        "link": link,
                        "date": pub_date,
                        "source": source_name,
                        "description": desc,
                    }
                )
        return items

    # Atom fallback
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    atom_entries = root.findall(".//atom:entry", ns) or root.findall(".//entry")
    for entry in atom_entries[:limit]:
        title = clean_text(
            entry.findtext("atom:title", default="", namespaces=ns)
            or entry.findtext("title")
            or ""
        )
        link = ""
        link_el = entry.find("atom:link", ns) or entry.find("link")
        if link_el is not None:
            link = (link_el.attrib.get("href") or link_el.text or "").strip()
        pub_date = clean_text(
            entry.findtext("atom:updated", default="", namespaces=ns)
            or entry.findtext("atom:published", default="", namespaces=ns)
            or entry.findtext("updated")
            or ""
        )
        desc = truncate_text(
            entry.findtext("atom:summary", default="", namespaces=ns)
            or entry.findtext("atom:content", default="", namespaces=ns)
            or entry.findtext("summary")
            or "",
            MAX_DESC_LEN,
        )
        if title and link:
            items.append(
                {
                    "title": title,
                    "link": link,
                    "date": pub_date,
                    "source": source_name,
                    "description": desc,
                }
            )
    return items


def fetch_ogm_rss() -> tuple[list[dict], str]:
    log("OGM duyuruları okunuyor...")
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = http_request(url)
        items = parse_rss_items(raw, "MEB OGM", limit=15)
        log(f"MEB OGM: {len(items)} madde alındı.")
        return items, f"{len(items)} madde"
    except Exception as exc:
        log(f"MEB OGM okunamadı: {exc}")
        return [], f"Hata: {exc}"


def fetch_google_news(interests: list[str]) -> tuple[list[dict], list[tuple[str, str]]]:
    log("Google Haberler taranıyor...")
    all_items: list[dict] = []
    statuses: list[tuple[str, str]] = []
    for interest in interests:
        encoded = urllib.parse.quote(interest)
        url = (
            f"https://news.google.com/rss/search?q={encoded}+when:1d"
            "&hl=tr&gl=TR&ceid=TR:tr"
        )
        try:
            raw = http_request(url)
            items = parse_rss_items(raw, f"Google Haberler ({interest})", limit=5)
            all_items.extend(items)
            statuses.append((f"Google Haberler ({interest})", f"{len(items)} madde"))
        except Exception as exc:
            log(f"Google Haberler ({interest}) okunamadı: {exc}")
            statuses.append((f"Google Haberler ({interest})", f"Hata: {exc}"))
    log(f"Google Haberler toplam: {len(all_items)} madde alındı.")
    return all_items, statuses


def fetch_extra_rss(rss_urls: list[str]) -> tuple[list[dict], list[tuple[str, str]]]:
    if not rss_urls:
        return [], []
    log("Ek RSS kaynakları okunuyor...")
    all_items: list[dict] = []
    statuses: list[tuple[str, str]] = []
    for url in rss_urls:
        host = urllib.parse.urlparse(url).netloc or url
        try:
            raw = http_request(url)
            items = parse_rss_items(raw, host, limit=10)
            all_items.extend(items)
            statuses.append((host, f"{len(items)} madde"))
            log(f"{host}: {len(items)} madde alındı.")
        except Exception as exc:
            log(f"{host} okunamadı: {exc}")
            statuses.append((host, f"Hata: {exc}"))
    return all_items, statuses


def fetch_recent_issue_links(repo: str, token: str) -> set[str]:
    if not repo or not token:
        return set()
    log("Önceki bültenlerdeki bağlantılar kontrol ediliyor...")
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = http_request(url, headers=headers)
        issues = json.loads(raw.decode("utf-8"))
        links: set[str] = set()
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                links.add(match.rstrip(".,;:"))
        log(f"Önceki issue'lardan {len(links)} bağlantı bulundu.")
        return links
    except Exception as exc:
        log(f"Önceki issue'lar okunamadı: {exc}")
        return set()


def call_gemini_once(api_key: str, model: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    raw = http_request(
        url,
        method="POST",
        headers=headers,
        data=payload,
        timeout=GEMINI_TIMEOUT,
        retries=0,
    )
    data = json.loads(raw.decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError(f"Gemini boş yanıt döndürdü: {data}")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts).strip()
    if not text:
        raise ValueError("Gemini yanıtında metin alanı bulunamadı.")
    return text


def call_gemini_with_fallback(
    api_key: str,
    primary_model: str,
    fallback_model: str,
    prompt: str,
) -> tuple[str | None, str, str | None]:
    last_error = ""
    for attempt in range(3):
        try:
            text = call_gemini_once(api_key, primary_model, prompt)
            return text, primary_model, None
        except Exception as exc:
            last_error = f"{primary_model} hatası (deneme {attempt + 1}): {exc}"
            log(last_error)
            if attempt < 2:
                log("20 saniye bekleniyor...")
                time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        log(f"Yedek model deneniyor: {fallback_model}...")
        try:
            text = call_gemini_once(api_key, fallback_model, prompt)
            return text, fallback_model, f"Ana model başarısız oldu ({last_error}); yedek model kullanıldı."
        except Exception as exc:
            last_error = f"{last_error} | Yedek model ({fallback_model}) hatası: {exc}"
            log(last_error)

    return None, primary_model, last_error


def extract_json_array(text: str) -> list[dict] | None:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, list):
            return parsed
    except json.JSONDecodeError:
        return None
    return None


def fetch_page_text(url: str) -> str:
    try:
        raw = http_request(url, timeout=DEFAULT_TIMEOUT, retries=2)
        page_html = decode_bytes(raw, url)
        parser = PlainTextParser()
        parser.feed(page_html)
        text = parser.get_text()
        return text[:MAX_PAGE_TEXT_LEN]
    except Exception as exc:
        log(f"Sayfa açılamadı ({url}): {exc}")
        return ""


def build_source_status_section(
    statuses: list[tuple[str, str]],
    model_used: str,
    gemini_note: str | None,
) -> str:
    lines = ["", "---", "", "## Kaynak durumu", ""]
    for name, status in statuses:
        lines.append(f"- **{name}:** {status}")
    lines.append(f"- **Kullanılan Gemini modeli:** {model_used}")
    if gemini_note:
        lines.append(f"- **Gemini notu:** {gemini_note}")
    return "\n".join(lines)


def open_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    if not repo or not token:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik; issue açılamadı.")
        return ""
    log("GitHub issue açılıyor...")
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload_dict: dict = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]
    payload = json.dumps(payload_dict).encode("utf-8")
    raw = http_request(url, method="POST", headers=headers, data=payload)
    data = json.loads(raw.decode("utf-8"))
    issue_url = data.get("html_url", "")
    log(f"Issue açıldı: {issue_url}")
    return issue_url


def markdown_to_simple_html(md_text: str) -> str:
    lines = md_text.splitlines()
    html_lines = [
        "<html><body style='font-family: Arial, sans-serif; line-height: 1.5; color: #222;'>"
    ]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            html_lines.append("<br>")
            continue
        escaped = html.escape(stripped)
        # **[Başlık](link)**
        escaped = re.sub(
            r"\*\*\[([^\]]+)\]\((https?://[^\)]+)\)\*\*",
            r'<strong><a href="\2" target="_blank">\1</a></strong>',
            escaped,
        )
        # [Başlık](link)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\)]+)\)",
            r'<a href="\2" target="_blank">\1</a>',
            escaped,
        )
        # **bold**
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)

        if stripped.startswith("### "):
            html_lines.append(f"<h3>{escaped[4:]}</h3>")
        elif stripped.startswith("## "):
            html_lines.append(f"<h2>{escaped[3:]}</h2>")
        elif stripped.startswith("# "):
            html_lines.append(f"<h1>{escaped[2:]}</h1>")
        elif stripped == "---":
            html_lines.append("<hr>")
        elif stripped.startswith("- "):
            html_lines.append(f"<p style='margin: 6px 0 6px 14px;'>• {escaped[2:]}</p>")
        else:
            html_lines.append(f"<p style='margin: 6px 0;'>{escaped}</p>")
    html_lines.append("</body></html>")
    return "\n".join(html_lines)


def send_gmail(subject: str, md_body: str, issue_url: str) -> None:
    gmail_address = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    gmail_password = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not gmail_address or not gmail_password:
        log("Gmail bilgileri tanımlı değil; e-posta atlandı.")
        return

    log("E-posta gönderiliyor...")
    plain_body = md_body
    if issue_url:
        plain_body += f"\n\nGitHub Issue bağlantısı: {issue_url}"
    html_body = markdown_to_simple_html(plain_body)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = gmail_address
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=DEFAULT_TIMEOUT) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, [gmail_address], msg.as_string())
        log("E-posta başarıyla gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main() -> None:
    now_tr = datetime.datetime.now(TR_TZ)
    today_iso = now_tr.strftime("%Y-%m-%d")
    today_tr = now_tr.strftime("%d.%m.%Y")

    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    github_owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

    log("İlgi alanları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    if not interests:
        log("ilgi_alanlari.txt boş veya bulunamadı.")
        return

    extra_rss_urls = read_lines_file("kaynaklar.txt")

    source_statuses: list[tuple[str, str]] = []
    collected: list[dict] = []

    rg_items, rg_status = fetch_resmi_gazete(today_iso)
    collected.extend(rg_items)
    source_statuses.append(("Resmî Gazete", rg_status))

    ogm_items, ogm_status = fetch_ogm_rss()
    collected.extend(ogm_items)
    source_statuses.append(("MEB OGM", ogm_status))

    gnews_items, gnews_statuses = fetch_google_news(interests)
    collected.extend(gnews_items)
    source_statuses.extend(gnews_statuses)

    extra_items, extra_statuses = fetch_extra_rss(extra_rss_urls)
    collected.extend(extra_items)
    source_statuses.extend(extra_statuses)

    previous_links = fetch_recent_issue_links(github_repo, github_token)

    seen_links: set[str] = set()
    filtered_items: list[dict] = []
    for item in collected:
        link = item["link"].strip()
        if not link or link in seen_links or link in previous_links:
            continue
        seen_links.add(link)
        item["description"] = truncate_text(item.get("description", ""), MAX_DESC_LEN)
        filtered_items.append(item)
        if len(filtered_items) >= MAX_ITEMS:
            break

    log(f"Tekilleştirme sonrası {len(filtered_items)} madde kaldı.")

    if not filtered_items:
        body = (
            "Bugün yeni bir madde bulunamadı.\n"
            + build_source_status_section(source_statuses, "Çağrı yapılmadı", None)
        )
        title = f"Günlük bülten - {today_tr}"
        issue_url = open_github_issue(github_repo, github_token, github_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    if not gemini_api_key:
        err_msg = "GEMINI_API_KEY ortam değişkeni tanımlı değil."
        log(err_msg)
        flat_list = "\n".join(
            f"- [{it['title']}]({it['link']}) ({it['source']})" for it in filtered_items[:20]
        )
        body = (
            f"**Hata:** {err_msg}\n\n### Toplanan başlıklar (ilk 20)\n\n{flat_list}\n"
            + build_source_status_section(source_statuses, primary_model, err_msg)
        )
        title = f"Gemini'ye ulaşılamadı - {today_tr}"
        issue_url = open_github_issue(github_repo, github_token, github_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    # 1. Gemini çağrısı: Seçim
    log("Gemini seçim yapıyor...")
    numbered_list = []
    for idx, item in enumerate(filtered_items, start=1):
        entry = f"{idx}. Başlık: {item['title']} | Kaynak: {item['source']} | Tarih: {item['date']}"
        if item["description"]:
            entry += f" | Açıklama: {item['description']}"
        numbered_list.append(entry)

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre haber/duyuru listesinden en ilgili maddeleri seç.\n"
        "Kurallar:\n"
        "- Her ilgi alanı için en ilgili en fazla 3 madde seç.\n"
        "- Toplamda en fazla 10 farklı madde seç.\n"
        "- Listede olmayan madde numarası uydurma.\n"
        "- İlgili madde yoksa o ilgi alanı için boş liste [] döndür.\n"
        "- Cevabı YALNIZCA geçerli bir JSON dizisi olarak ver, başka hiçbir metin ekleme:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        "İlgi alanları:\n"
        + "\n".join(f"- {x}" for x in interests)
        + "\n\nMadde listesi:\n"
        + "\n".join(numbered_list)
    )

    sel_text, model_used, gemini_note = call_gemini_with_fallback(
        gemini_api_key, primary_model, fallback_model, selection_prompt
    )
    selected_groups = extract_json_array(sel_text) if sel_text else None

    if selected_groups is None:
        err_detail = gemini_note or "Gemini yanıtı geçerli JSON olarak ayrıştırılamadı."
        log(f"Seçim başarısız: {err_detail}")
        flat_list = "\n".join(
            f"- [{it['title']}]({it['link']}) ({it['source']})" for it in filtered_items[:20]
        )
        body = (
            f"**Hata:** {err_detail}\n\n### Toplanan başlıklar (ilk 20)\n\n{flat_list}\n"
            + build_source_status_section(source_statuses, model_used, err_detail)
        )
        title = f"Gemini'ye ulaşılamadı - {today_tr}"
        issue_url = open_github_issue(github_repo, github_token, github_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    # Seçilen maddeleri doğrula (en fazla 10 benzersiz madde)
    valid_selection: list[dict] = []
    chosen_indices: list[int] = []
    for group in selected_groups:
        interest_name = str(group.get("ilgi_alani") or "").strip()
        raw_nums = group.get("maddeler") or []
        group_nums: list[int] = []
        if isinstance(raw_nums, list):
            for n in raw_nums:
                if isinstance(n, int) and 1 <= n <= len(filtered_items):
                    if n not in group_nums and len(group_nums) < 3:
                        if n in chosen_indices or len(chosen_indices) < 10:
                            group_nums.append(n)
                            if n not in chosen_indices:
                                chosen_indices.append(n)
        if interest_name:
            valid_selection.append({"ilgi_alani": interest_name, "maddeler": group_nums})

    if not chosen_indices:
        log("Gemini hiçbir madde seçmedi; 2. çağrı yapılmayacak.")
        empty_sections = "\n\n".join(f"### {i}\n\nBugün yeni bir şey yok." for i in interests)
        body = empty_sections + build_source_status_section(source_statuses, model_used, gemini_note)
        title = f"Günlük bülten - {today_tr}"
        issue_url = open_github_issue(github_repo, github_token, github_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    log(f"Gemini {len(chosen_indices)} madde seçti. 5 saniye bekleniyor...")
    time.sleep(5)

    # Seçilen maddelerin içeriğini getir
    log("Seçilen maddelerin içerikleri getiriliyor...")
    item_contents: dict[int, str] = {}
    for idx in chosen_indices:
        item = filtered_items[idx - 1]
        page_text = fetch_page_text(item["link"])
        if not page_text:
            page_text = f"{item['title']}. {item['description']}".strip()
        item_contents[idx] = page_text

    # 2. Gemini çağrısı: Özet
    log("Gemini bülteni yazıyor...")
    summary_blocks = []
    for group in valid_selection:
        block = [f"İlgi alanı: {group['ilgi_alani']}"]
        if not group["maddeler"]:
            block.append("  (Bu ilgi alanı için madde yok)")
        else:
            for idx in group["maddeler"]:
                it = filtered_items[idx - 1]
                block.append(
                    f"  - Başlık: {it['title']}\n"
                    f"    Bağlantı: {it['link']}\n"
                    f"    Kaynak: {it['source']}\n"
                    f"    Tarih: {it['date']}\n"
                    f"    Metin: {item_contents[idx]}"
                )
        summary_blocks.append("\n".join(block))

    summary_prompt = (
        "Aşağıdaki seçilmiş maddeleri kullanarak Türkçe bir günlük bülten (Markdown) yaz.\n"
        "Kurallar:\n"
        "- Her ilgi alanı bir ara başlık olsun: ### İlgi Alanı Adı\n"
        "- Her madde tam olarak şu biçimde olsun:\n"
        "  **[Başlık](bağlantı)** [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için yalnızca 'Bugün yeni bir şey yok.' yaz.\n"
        "- Yalnızca verilen metinlere dayan, kesinlikle bilgi uydurma.\n"
        "- Başlıkları ve bağlantıları aynen koru.\n"
        "- Yabancı dildeki haberleri Türkçe özetle.\n"
        "- Giriş veya kapanış sohbeti ekleme, doğrudan bülteni yaz.\n\n"
        + "\n\n".join(summary_blocks)
    )

    bulletin_md, model_used_2, gemini_note_2 = call_gemini_with_fallback(
        gemini_api_key, primary_model, fallback_model, summary_prompt
    )
    final_model = model_used_2 or model_used
    combined_note = " | ".join(x for x in [gemini_note, gemini_note_2] if x) or None

    if not bulletin_md:
        err_detail = combined_note or "Gemini özet oluşturamadı."
        log(f"Özet başarısız: {err_detail}")
        flat_list = "\n".join(
            f"- [{filtered_items[i - 1]['title']}]({filtered_items[i - 1]['link']}) ({filtered_items[i - 1]['source']})"
            for i in chosen_indices
        )
        body = (
            f"**Hata:** {err_detail}\n\n### Seçilen başlıklar\n\n{flat_list}\n"
            + build_source_status_section(source_statuses, final_model, err_detail)
        )
        title = f"Gemini'ye ulaşılamadı - {today_tr}"
        issue_url = open_github_issue(github_repo, github_token, github_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    full_body = bulletin_md + build_source_status_section(source_statuses, final_model, combined_note)
    issue_title = f"Günlük bülten - {today_tr}"
    issue_url = open_github_issue(github_repo, github_token, github_owner, issue_title, full_body)
    send_gmail(issue_title, full_body, issue_url)
    log("Gece ajanı tamamlandı.")


if __name__ == "__main__":
    main()
