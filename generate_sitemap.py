"""Generate a public image sitemap from Shopify, without modifying Shopify."""
import collections
import datetime as dt
from html.parser import HTMLParser
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SITE = "https://edinstvena.bg"
HOSTS = ("fajkka-eh.myshopify.com", "edinstvena.myshopify.com")
API_VERSION = "2026-10"
SM = "http://www.sitemaps.org/schemas/sitemap/0.9"
IM = "http://www.google.com/schemas/sitemap-image/1.1"
OUT = pathlib.Path("public/image-sitemap.xml")
NEW_OUT = pathlib.Path("public/new-products-sitemap.xml")
NEW_WINDOW_DAYS = 30
PAGES_BASE = "https://sitemap.edinstvena.bg/"
PAGE_SIZE = 1000
SHOP_PATH = "/s/files/1/0996/5610/6330/"
ET.register_namespace("", SM)
ET.register_namespace("image", IM)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def request(url, data=None, headers=None, private=False):
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": "EdinstvenaImageSitemap/1.0", **(headers or {})
    })
    opener = urllib.request.build_opener(NoRedirect()) if private else urllib.request.build_opener()
    for attempt in range(5):
        try:
            return opener.open(req, timeout=90)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == 4:
                raise RuntimeError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).hostname}") from None
        except (urllib.error.URLError, TimeoutError):
            if attempt == 4:
                raise RuntimeError("Network request failed") from None
        time.sleep(2 ** attempt)

def get_xml(url):
    with request(url) as response:
        return ET.fromstring(response.read())

def public_products():
    root = get_xml(SITE + "/sitemap.xml")
    files = [x.text for x in root.findall(f"{{{SM}}}sitemap/{{{SM}}}loc")
             if x.text and urllib.parse.urlsplit(x.text).netloc == "edinstvena.bg"
             and urllib.parse.urlsplit(x.text).path.startswith("/sitemap_products_")]
    if not files:
        raise RuntimeError("No Bulgarian product sitemaps found")
    result = {}
    for url in files:
        for loc in get_xml(url).findall(f"{{{SM}}}url/{{{SM}}}loc"):
            p = urllib.parse.urlsplit(loc.text or "")
            if p.scheme == "https" and p.netloc == "edinstvena.bg" and p.path.startswith("/products/"):
                handle = urllib.parse.unquote(p.path[len("/products/"):]).rstrip("/")
                if handle and "/" not in handle:
                    result[handle] = loc.text
    if not result:
        raise RuntimeError("No public product URLs found")
    print(f"Public Bulgarian product URLs: {len(result)}")
    return result

def authenticate():
    client_id = os.environ.get("SHOPIFY_CLIENT_ID")
    client_secret = os.environ.get("SHOPIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError("Required GitHub secrets are missing")
    data = urllib.parse.urlencode({"grant_type": "client_credentials",
                                  "client_id": client_id, "client_secret": client_secret}).encode()
    for host in HOSTS:
        try:
            with request(f"https://{host}/admin/oauth/access_token", data,
                         {"Content-Type": "application/x-www-form-urlencoded"}, private=True) as response:
                auth = json.load(response)
            token = auth.get("access_token")
            if not token or "read_products" not in auth.get("scope", "").split(","):
                raise RuntimeError("Token missing or read_products not granted")
            print(f"Authenticated to {host}")
            return host, token
        except RuntimeError as err:
            print(f"Authentication unsuccessful on {host}: {err}")
    raise RuntimeError("Could not authenticate to either configured Shopify domain")

def graphql(host, token, query, variables=None):
    data = json.dumps({"query": query, "variables": variables or {}}).encode()
    with request(f"https://{host}/admin/api/{API_VERSION}/graphql.json", data,
                 {"Content-Type": "application/json", "X-Shopify-Access-Token": token},
                 private=True) as response:
        payload = json.load(response)
    if payload.get("errors"):
        # Never log complete response bodies or credentials.
        raise RuntimeError("GraphQL errors: " + "; ".join(
            str(e.get("message", "Unknown error"))[:300] for e in payload["errors"]))
    return payload["data"]

BULK_QUERY = """
{
  products {
    edges { node {
      id handle status onlineStoreUrl publishedAt
      seoHidden: metafield(namespace: "seo", key: "hidden") { value }
      media { edges { node {
        id
        __typename
        ... on MediaImage { status image { url } }
      } } }
    } }
  }
}
"""

def bulk_export(host, token):
    result = graphql(host, token, """
      mutation Run($query: String!) {
        bulkOperationRunQuery(query: $query) {
          bulkOperation { id status }
          userErrors { message }
        }
      }""", {"query": BULK_QUERY})["bulkOperationRunQuery"]
    if result["userErrors"]:
        raise RuntimeError("Bulk query rejected: " + "; ".join(e["message"] for e in result["userErrors"]))
    job = result["bulkOperation"]["id"]
    deadline = time.monotonic() + 50 * 60
    while time.monotonic() < deadline:
        status = graphql(host, token, """
          query Poll($id: ID!) {
            bulkOperation(id: $id) { status errorCode objectCount url }
          }""", {"id": job})["bulkOperation"]
        state = status["status"]
        if state == "COMPLETED":
            if not status["url"]:
                raise RuntimeError("Completed bulk export has no result file")
            print(f"Bulk export complete: {status['objectCount']} objects")
            # Signed URL is never printed; Shopify access token is NOT sent to it.
            with request(status["url"]) as response:
                for line in response:
                    if line.strip():
                        yield json.loads(line)
            return
        if state not in ("CREATED", "RUNNING", "CANCELING"):
            raise RuntimeError(f"Bulk operation ended: {state}, {status.get('errorCode')}")
        time.sleep(15)
    raise RuntimeError("Bulk operation timed out")

def image_url(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https":
        raise RuntimeError("Unexpected non-HTTPS image URL")
    if p.netloc == "edinstvena.bg" and p.path.startswith("/cdn/shop/"):
        return url
    if p.netloc == "cdn.shopify.com" and p.path.startswith(SHOP_PATH):
        path = p.path[len(SHOP_PATH):]
        if path.startswith(("files/", "products/")):
            return urllib.parse.urlunsplit(("https", "edinstvena.bg", "/cdn/shop/" + path, p.query, ""))
    raise RuntimeError("Unexpected Shopify image URL format; refusing to publish an unverified URL")

def select_images(records, public):
    products = {}
    media = collections.defaultdict(list)
    for row in records:
        if row.get("__parentId"):
            if row.get("__typename") == "MediaImage" and row.get("status") == "READY" and (row.get("image") or {}).get("url"):
                media[row["__parentId"]].append(row["image"]["url"])
        elif row.get("id") and row.get("handle"):
            products[row["id"]] = row
    final = {}
    matched = 0
    for pid, row in products.items():
        handle = urllib.parse.unquote(row["handle"])
        if row.get("status") != "ACTIVE" or not row.get("onlineStoreUrl") or handle not in public:
            continue
        matched += 1
        images = list(dict.fromkeys(image_url(u) for u in media[pid]))
        if len(images) > 1000:
            raise RuntimeError("A product exceeds the Google image sitemap limit")
        if images:
            final[public[handle]] = images
    if matched < len(public) * 0.9 or not final:
        raise RuntimeError(f"Unexpected catalog coverage: {matched}/{len(public)} public URLs. No deployment.")
    print(f"Matched active published products: {matched}; with images: {len(final)}; without ready images: {matched-len(final)}")
    return final

class ProductHead(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.canonicals = []
        self.noindex = False
        self.closed = False

    def handle_starttag(self, tag, attrs):
        if self.closed:
            return
        a = dict(attrs)
        if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            self.canonicals.append(a.get("href") or "")
        if tag == "meta" and (a.get("name") or "").lower() in ("robots", "googlebot"):
            value = (a.get("content") or "").lower()
            self.noindex |= "noindex" in value or "none" in value

    def handle_endtag(self, tag):
        if tag == "head":
            self.closed = True

def verify_live_product(url):
    """Safely include a published product before Shopify's sitemap catches up."""
    try:
        # No redirections; a canonical product must answer directly.
        with request(url, private=True) as response:
            if response.status != 200 or "text/html" not in response.headers.get("Content-Type", "").lower():
                return False
            robots = response.headers.get("X-Robots-Tag", "").lower()
            if "noindex" in robots or "none" in robots:
                return False
            parser = ProductHead()
            parser.feed(response.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))
        return (parser.closed and not parser.noindex and
                len(parser.canonicals) == 1 and
                urllib.parse.unquote(parser.canonicals[0]) == urllib.parse.unquote(url))
    except (RuntimeError, ValueError, OSError):
        return False

def select_recent_products(records, public, now=None, verify_missing=None):
    """Only recently published, currently public Bulgarian product URLs.
    A stock or metadata update does not make an older product new.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=NEW_WINDOW_DAYS)
    final = {}
    fallback_count = 0
    excluded_count = 0
    for row in records:
        if row.get("__parentId") or row.get("status") != "ACTIVE" or not row.get("onlineStoreUrl"):
            continue
        if str((row.get("seoHidden") or {}).get("value", "")).lower() in ("1", "true"):
            continue
        handle = urllib.parse.unquote(row.get("handle") or "")
        if not handle or "/" in handle or not row.get("publishedAt"):
            continue
        published = dt.datetime.fromisoformat(row["publishedAt"].replace("Z", "+00:00"))
        if not cutoff <= published <= now:
            continue
        if handle in public:
            final[public[handle]] = []
        elif verify_missing:
            candidate = SITE + "/products/" + urllib.parse.quote(handle, safe="-._~")
            if urllib.parse.unquote(row["onlineStoreUrl"]) == urllib.parse.unquote(candidate) and verify_missing(candidate):
                final[candidate] = []
                fallback_count += 1
            else:
                excluded_count += 1
    print(f"New products published in last {NEW_WINDOW_DAYS} days: {len(final)}")
    print(f"New verified live URLs not yet in Shopify sitemap: {fallback_count}; not verified: {excluded_count}")
    return final

def write_sitemap(products, output):
    if len(products) > 50000:
        raise RuntimeError("Sitemap exceeds 50,000 URLs; split before publishing")
    root = ET.Element(f"{{{SM}}}urlset")
    for url, images in sorted(products.items()):
        entry = ET.SubElement(root, f"{{{SM}}}url")
        ET.SubElement(entry, f"{{{SM}}}loc").text = url
        for image in images:
            child = ET.SubElement(entry, f"{{{IM}}}image")
            ET.SubElement(child, f"{{{IM}}}loc").text = image
    ET.indent(root, space="  ")
    content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if len(content) > 50 * 1024 * 1024:
        raise RuntimeError("Sitemap exceeds 50 MiB; split before publishing")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(content)
    ET.parse(output)
    print(f"Validated XML: {len(products)} product URLs, {sum(map(len, products.values()))} images, {len(content)} bytes")

def write_sitemap_index(products, output, page_size=PAGE_SIZE):
    if not products or not 1 <= page_size <= PAGE_SIZE:
        raise RuntimeError("Invalid sitemap index size or empty catalog")
    ordered = sorted(products.items())
    root = ET.Element(f"{{{SM}}}sitemapindex")
    children = set()
    for start in range(0, len(ordered), page_size):
        number = start // page_size + 1
        child = output.with_name(f"{output.stem}-{number:04d}.xml")
        write_sitemap(dict(ordered[start:start + page_size]), child)
        children.add(child)
        entry = ET.SubElement(root, f"{{{SM}}}sitemap")
        ET.SubElement(entry, f"{{{SM}}}loc").text = PAGES_BASE + child.name
    if len(children) > 50000:
        raise RuntimeError("Sitemap index exceeds 50,000 entries")
    ET.indent(root, space="  ")
    content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if len(content) > 50 * 1024 * 1024:
        raise RuntimeError("Sitemap index exceeds 50 MiB")
    output.write_bytes(content)
    ET.parse(output)
    for old in output.parent.glob(output.stem + "-[0-9][0-9][0-9][0-9].xml"):
        if old not in children:
            old.unlink()
    print(f"Validated sitemap index: {len(children)} child files, {len(products)} product URLs, {sum(map(len, products.values()))} images")

def verify_image_samples(products):
    urls = list(dict.fromkeys(image for images in products.values() for image in images))
    samples = [urls[i] for i in sorted({0, len(urls)//4, len(urls)//2, 3*len(urls)//4, len(urls)-1})]
    for url in samples:
        with request(url, headers={"Range": "bytes=0-1023"}) as response:
            if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                raise RuntimeError("Sample image is not served as an image")
            response.read(1024)
    print(f"Verified {len(samples)} image URLs on the public store")

def main():
    public = public_products()
    host, token = authenticate()
    records = list(bulk_export(host, token))
    products = select_images(records, public)
    recent = select_recent_products(records, public, verify_missing=verify_live_product)
    verify_image_samples(products)
    write_sitemap_index(products, OUT)
    # Omit lastmod: Shopify updatedAt can reflect inventory-only changes.
    write_sitemap(recent, NEW_OUT)

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Only known sanitized RuntimeError strings are printed; unexpected
        # exceptions may contain a private signed download URL.
        print(f"ERROR: {exc if isinstance(exc, RuntimeError) else type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
