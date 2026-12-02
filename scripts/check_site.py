#!/usr/bin/env python3
"""Check a built Hugo site without networking or third-party dependencies.

Run after Hugo, for example:
  python3 scripts/check_site.py --public-dir public --base-url https://galenwrightlab.com/

Checks generated HTML references, canonical/sitemap URLs and publication citation
metadata. It does not verify external URLs, fragment IDs, JavaScript-generated
links, bibliographic accuracy, or PDF redistribution rights. Output-path collisions
must be detected during the Hugo build with --printPathWarnings --panicOnWarning.
"""

import argparse
from collections import defaultdict
from datetime import date
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urljoin, urlsplit
import xml.etree.ElementTree as ET


CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE)
DOI = re.compile(r"10\.\d{4,9}/[^\s]+", re.IGNORECASE)


def text(value):
    return " ".join(unescape(str(value)).split())


def date_parts(value):
    """Allow the year/month/day precision intentionally used by this site."""
    if not re.fullmatch(r"\d{4}(?:[-/]\d{2}(?:[-/]\d{2})?)?", value):
        return None
    if "-" in value and "/" in value:
        return None
    parts = tuple(int(part) for part in re.split(r"[-/]", value))
    try:
        date(parts[0], parts[1] if len(parts) > 1 else 1,
             parts[2] if len(parts) > 2 else 1)
    except ValueError:
        return None
    return parts


class Page(HTMLParser):
    def __init__(self, path):
        super().__init__(convert_charrefs=True)
        self.path = path
        self.meta = defaultdict(list)
        self.canonicals = []
        self.references = set()
        self.base = None
        self.redirect = None
        self.json_ld = []
        self._capture = None
        self._chunks = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "base":
            self.base = attrs.get("href")
        elif tag == "meta":
            key = attrs.get("name", attrs.get("property", "")).lower()
            self.meta[key].append(attrs.get("content", ""))
            if key in {"citation_pdf_url", "og:image", "twitter:image"}:
                self.references.add((key, attrs.get("content", "")))
            if attrs.get("http-equiv", "").lower() == "refresh":
                match = re.search(r"(?:^|;)\s*url\s*=\s*(.+)",
                                  attrs.get("content", ""), re.IGNORECASE)
                if match:
                    self.redirect = match.group(1).strip().strip("'\"")
                    self.references.add(("redirect", self.redirect))
        elif tag == "link" and "canonical" in attrs.get("rel", "").lower().split():
            self.canonicals.append(attrs.get("href", ""))
        if tag in {"script", "style"}:
            if tag == "style" or attrs.get("type", "").lower() == "application/ld+json":
                self._capture = tag
                self._chunks = []
        for attr in ("href", "src", "poster", "data-src"):
            if attrs.get(attr) and not (tag == "base" and attr == "href"):
                self.references.add((attr, attrs[attr]))
        if "srcset" in attrs:
            # Hugo emits comma-separated URL/width pairs. Data URLs are inline.
            for candidate in attrs["srcset"].split(","):
                fields = candidate.strip().split()
                if fields and not attrs["srcset"].lstrip().startswith("data:"):
                    self.references.add(("srcset", fields[0]))
        for match in CSS_URL.finditer(attrs.get("style", "")):
            self.references.add(("style", match.group(2)))

    def handle_data(self, data):
        if self._capture:
            self._chunks.append(data)

    def handle_endtag(self, tag):
        if tag != self._capture:
            return
        content = "".join(self._chunks)
        if tag == "script":
            self.json_ld.append(content)
        else:
            for match in CSS_URL.finditer(content):
                self.references.add(("style", match.group(2)))
        self._capture = None
        self._chunks = []


class Checker:
    def __init__(self, public_dir, base_url):
        self.root = public_dir.resolve()
        self.base_url = base_url.rstrip("/") + "/"
        self.base = urlsplit(self.base_url)
        self.prefix = self.base.path.rstrip("/")
        host = self.base.hostname or ""
        # The www hostname may legitimately redirect to the preferred hostname.
        self.local_hosts = {host, host[4:] if host.startswith("www.") else "www." + host}
        self.issues = defaultdict(set)
        self.redirects = {}
        self._resolved = {}
        self.page_count = 0
        self.publication_count = 0
        self.reference_count = 0
        self.read_redirects()

    def issue(self, message, source):
        self.issues[message].add(str(source))

    def page_url(self, relative):
        path = relative.as_posix()
        if path == "index.html":
            path = ""
        elif path.endswith("/index.html"):
            path = path[:-len("index.html")]
        return urljoin(self.base_url, path)

    def read_redirects(self):
        file = self.root / "_redirects"
        if not file.exists():
            return
        for line_number, raw in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 2:
                self.issue("Malformed Netlify redirect", f"_redirects:{line_number}")
                continue
            source, target = parts[:2]
            status = parts[2].rstrip("!") if len(parts) > 2 else "301"
            # This site uses unconditional exact-path aliases. Do not silently
            # treat a wildcard or conditional redirect as an existing target.
            if (not source.startswith("/") or "*" in source or ":" in source
                    or len(parts) > 3 or status not in {"200", "301", "302", "303", "307", "308"}):
                self.issue("Unsupported redirect rule; review checker before relying on it",
                           f"_redirects:{line_number}: {line}")
                continue
            self.redirects[source] = target

    def local_path(self, url):
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in self.local_hosts:
            return None
        path = unquote(parsed.path)
        if self.prefix and not (path == self.prefix or path.startswith(self.prefix + "/")):
            return None
        return path[len(self.prefix):] or "/"

    def resolve(self, path, trail=()):
        """Resolve files, pretty URLs and the site's explicit Netlify aliases."""
        if path in trail:
            return False
        if path in self._resolved:
            return self._resolved[path]
        target = self.root / path.lstrip("/")
        if not target.resolve().is_relative_to(self.root):
            return False
        candidates = [target, target / "index.html"]
        if not Path(path).suffix and not path.endswith("/"):
            candidates.append(target.with_suffix(".html"))
        exists = any(candidate.is_file() for candidate in candidates)
        if not exists:
            redirect = self.redirects.get(path)
            if redirect is None and not path.endswith("/"):
                redirect = self.redirects.get(path + "/")
            if redirect is not None:
                redirected_path = self.local_path(urljoin(self.base_url, redirect))
                # An explicit external redirect is a legitimate route, but its
                # remote destination is outside this offline check's scope.
                exists = (redirected_path is None or
                          self.resolve(redirected_path, trail + (path,)))
        self._resolved[path] = exists
        return exists

    def check_reference(self, value, origin, source):
        value = unescape(value).strip()
        if not value or value.startswith("#"):
            return
        self.reference_count += 1
        try:
            path = self.local_path(urljoin(origin, value))
        except ValueError:
            self.issue(f"Malformed URL: {value}", source)
            return
        if path is not None and not self.resolve(path):
            self.issue(f"Missing local target: {path}", source)

    def check_absolute(self, value, source, kind):
        try:
            parsed = urlsplit(value)
            valid = (parsed.scheme == self.base.scheme and parsed.netloc == self.base.netloc
                     and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            self.issue(f"{kind} must use {self.base.scheme}://{self.base.netloc}: {value}", source)
        self.check_reference(value, self.base_url, source)

    def check_page(self, path):
        relative = path.relative_to(self.root)
        source = relative.as_posix()
        page = Page(path)
        try:
            page.feed(path.read_text(encoding="utf-8"))
        except (UnicodeError, ValueError) as exc:
            self.issue(f"Cannot parse HTML: {exc}", source)
            return
        self.page_count += 1
        origin = self.page_url(relative)
        if page.base:
            origin = urljoin(origin, page.base)
        for attr, value in page.references:
            self.check_reference(value, origin, f"{source} ({attr})")
        generated = any("hugo" in generator.lower() for generator in page.meta.get("generator", []))
        if generated and len(page.canonicals) != 1:
            self.issue(f"Expected one canonical URL, found {len(page.canonicals)}", source)
        for canonical in page.canonicals:
            self.check_absolute(canonical, source, "Canonical URL")
        # Publication bundles live at publication/<slug>/index.html. The
        # listing and pagination are not individual papers, nor are aliases.
        parts = relative.parts
        publication = (len(parts) == 3 and parts[0] == "publication" and
                       parts[-1] == "index.html" and parts[1] != "page")
        if publication and not page.redirect:
            self.check_publication(page, source)

    def check_publication(self, page, source):
        self.publication_count += 1
        meta = page.meta
        for key in ("citation_title", "citation_publication_date"):
            if len(meta.get(key, [])) != 1 or not text(meta[key][0]):
                self.issue(f"Publication needs one non-empty {key}", source)
        authors = meta.get("citation_author", [])
        if not authors or any(not text(author) for author in authors):
            self.issue("Publication needs non-empty citation_author entries", source)
        published = meta.get("citation_publication_date", [""])[0]
        precision = date_parts(published)
        if precision is None:
            self.issue(f"Invalid citation_publication_date: {published!r}", source)
        dois = meta.get("citation_doi", [])
        if len(dois) > 1:
            self.issue("Publication has multiple citation_doi entries", source)
        for doi in dois:
            if not DOI.fullmatch(doi):
                self.issue(f"Invalid bare citation_doi: {doi!r}", source)
        if len(meta.get("citation_pdf_url", [])) > 1:
            self.issue("Publication has multiple citation_pdf_url entries", source)
        for pdf in meta.get("citation_pdf_url", []):
            try:
                parsed = urlsplit(pdf)
                valid = parsed.scheme in {"http", "https"} and bool(parsed.netloc)
            except ValueError:
                valid = False
            if not valid:
                self.issue(f"citation_pdf_url must be an absolute URL: {pdf}", source)
        records = []
        for raw in page.json_ld:
            try:
                record = json.loads(raw)
            except json.JSONDecodeError as exc:
                self.issue(f"Invalid publication JSON-LD: {exc.msg}", source)
                continue
            if isinstance(record, dict):
                graph = record.get("@graph", [record])
                if not isinstance(graph, list):
                    self.issue("Publication JSON-LD @graph must be a list", source)
                    continue
                records.extend(graph)
            elif isinstance(record, list):
                records.extend(record)
        papers = [record for record in records if isinstance(record, dict)
                  and record.get("@type") in ("ScholarlyArticle", "Chapter")]
        if len(papers) != 1:
            self.issue(f"Expected one publication JSON-LD record, found {len(papers)}", source)
            return
        paper = papers[0]
        if text(paper.get("headline", "")) != text(meta.get("citation_title", [""])[0]):
            self.issue("Publication title differs between citation metadata and JSON-LD", source)
        structured_authors = paper.get("author", [])
        if isinstance(structured_authors, dict):
            structured_authors = [structured_authors]
        if not isinstance(structured_authors, list):
            self.issue("Publication JSON-LD author must be an object or list", source)
            structured_authors = []
        names = [text(author.get("name", "")) if isinstance(author, dict) else text(author)
                 for author in structured_authors]
        if names != [text(author) for author in authors]:
            self.issue("Publication authors differ between citation metadata and JSON-LD", source)
        if "datePublished" in paper:
            structured_date = date_parts(str(paper["datePublished"]))
            if (structured_date is None or precision is None
                    or structured_date[:len(precision)] != precision):
                self.issue("Publication date differs between citation metadata and JSON-LD", source)
        if dois:
            expected = "https://doi.org/" + dois[0]
            if str(paper.get("identifier", "")).lower() != expected.lower():
                self.issue("Publication DOI differs between citation metadata and JSON-LD", source)
        if page.canonicals and paper.get("url") != page.canonicals[0]:
            self.issue("Publication JSON-LD URL differs from its canonical URL", source)

    def check_sitemaps(self):
        pending = [self.root / "sitemap.xml"]
        visited = set()
        while pending:
            file = pending.pop()
            if file in visited:
                continue
            visited.add(file)
            source = str(file.relative_to(self.root))
            try:
                tree = ET.parse(file)
            except (OSError, ET.ParseError) as exc:
                self.issue(f"Cannot read sitemap: {exc}", source)
                continue
            kind = tree.getroot().tag.rsplit("}", 1)[-1]
            if kind not in {"urlset", "sitemapindex"}:
                self.issue(f"Unexpected sitemap root element: {kind}", source)
                continue
            for element in tree.iter():
                if element.tag.rsplit("}", 1)[-1] != "loc":
                    continue
                value = (element.text or "").strip()
                self.check_absolute(value, source, "Sitemap URL")
                if kind == "sitemapindex":
                    local = self.local_path(value)
                    if local is not None:
                        target = self.root / local.lstrip("/")
                        if target.resolve().is_relative_to(self.root):
                            pending.append(target)
        robots = self.root / "robots.txt"
        if robots.exists():
            for line in robots.read_text(encoding="utf-8").splitlines():
                if line.lower().startswith("sitemap:"):
                    self.check_absolute(line.split(":", 1)[1].strip(), "robots.txt", "Robots sitemap URL")

    def run(self):
        if not (self.root / "index.html").is_file():
            self.issue("Built homepage is missing; run Hugo before this checker", "index.html")
            return
        for file in sorted(self.root.rglob("*.html")):
            self.check_page(file)
        for file in sorted(self.root.rglob("*.css")):
            origin = self.page_url(file.relative_to(self.root))
            for match in CSS_URL.finditer(file.read_text(encoding="utf-8")):
                self.check_reference(match.group(2), origin, str(file.relative_to(self.root)))
        for source, target in self.redirects.items():
            self.check_reference(target, self.base_url, f"_redirects ({source})")
        self.check_sitemaps()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--public-dir", type=Path, default=Path("public"))
    parser.add_argument("--base-url", default="https://galenwrightlab.com/")
    parser.add_argument("--report", type=Path, help="Optional complete JSON report")
    args = parser.parse_args()
    parsed = urlsplit(args.base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment:
        parser.error("--base-url must be an absolute HTTP(S) URL without a query or fragment")
    checker = Checker(args.public_dir, args.base_url)
    checker.run()
    issues = [{"message": message, "sources": sorted(sources)}
              for message, sources in sorted(checker.issues.items())]
    report = {"html_pages": checker.page_count, "publications": checker.publication_count,
              "references_checked": checker.reference_count, "issues": issues}
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for issue in issues[:40]:
        sources = issue["sources"]
        print("ERROR: " + issue["message"])
        for source in sources[:3]:
            print("  " + source)
        if len(sources) > 3:
            print(f"  ... and {len(sources) - 3} more locations")
    if len(issues) > 40:
        print(f"... {len(issues) - 40} more issues; use --report to save the complete list")
    print(f"Checked {checker.page_count} HTML pages, {checker.publication_count} publications "
          f"and {checker.reference_count} references: {len(issues)} issue(s).")
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
