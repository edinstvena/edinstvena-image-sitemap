import pathlib
import datetime as dt
import tempfile
import unittest
import xml.etree.ElementTree as ET
from generate_sitemap import SITE, SM, IM, image_url, select_images, write_sitemap, write_sitemap_index, PAGES_BASE, select_recent_products, ProductHead

def product(id, handle, status="ACTIVE", published=True):
    return {"id": id, "handle": handle, "status": status, "onlineStoreUrl": SITE + "/products/" + handle if published else None}

def media(parent, url, kind="MediaImage", status="READY"):
    return {"__parentId": parent, "__typename": kind, "status": status, "image": {"url": url}}

class SitemapTests(unittest.TestCase):
    def test_public_filter_and_all_ready_images(self):
        a = "https://cdn.shopify.com/s/files/1/0996/5610/6330/files/a.jpg?v=1&width=1000"
        b = SITE + "/cdn/shop/files/b.png?v=2"
        rows = [media("p1", a), product("p1", "public"), media("p1", b),
                media("p1", a), media("p1", b, "Video"),
                media("p1", b, status="PROCESSING"), product("p2", "hidden"), media("p2", a),
                product("p3", "draft", "DRAFT"), media("p3", a),
                product("p4", "unpublished", published=False), media("p4", a)]
        public = {"public": SITE + "/products/public"}
        selected = select_images(rows, public)
        self.assertEqual(selected, {public["public"]: [image_url(a), b]})
        with tempfile.TemporaryDirectory() as d:
            output = pathlib.Path(d) / "sitemap.xml"
            write_sitemap(selected, output)
            root = ET.parse(output).getroot()
            self.assertEqual(len(root.findall(f"{{{SM}}}url")), 1)
            self.assertEqual([x.text for x in root.findall(f"{{{SM}}}url/{{{IM}}}image/{{{IM}}}loc")], [image_url(a), b])
            self.assertIn(b"&amp;", output.read_bytes())
    def test_new_products_filter_and_xml(self):
        now = dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc)
        public = {h: SITE + "/products/" + h for h in
                  ("new", "old", "boundary", "draft", "unpublished", "future", "missing")}
        rows = [
            dict(product("p1", "new"), publishedAt="2026-12-28T12:00:00Z"),
            dict(product("p2", "old"), publishedAt="2026-11-01T12:00:00Z", updatedAt="2026-12-29T11:00:00Z"),
            dict(product("p3", "boundary"), publishedAt="2026-11-29T12:00:00Z"),
            dict(product("p4", "draft", "DRAFT"), publishedAt="2026-12-28T12:00:00Z"),
            dict(product("p5", "unpublished", published=False), publishedAt="2026-12-28T12:00:00Z"),
            dict(product("p6", "future"), publishedAt="2026-12-30T12:00:00Z"),
            product("p7", "missing"),
            dict(product("p8", "hidden"), publishedAt="2026-12-28T12:00:00Z"),
            media("p1", SITE + "/cdn/shop/files/a.jpg"),
        ]
        selected = select_recent_products(rows, public, now)
        self.assertEqual(selected, {public["new"]: [], public["boundary"]: []})
        with tempfile.TemporaryDirectory() as d:
            output = pathlib.Path(d) / "new-products-sitemap.xml"
            write_sitemap(selected, output)
            root = ET.parse(output).getroot()
            self.assertEqual(root.tag, f"{{{SM}}}urlset")
            self.assertEqual({x.text for x in root.findall(f"{{{SM}}}url/{{{SM}}}loc")}, set(selected))
            self.assertFalse(root.findall(f"{{{SM}}}url/{{{SM}}}lastmod"))
            self.assertFalse(root.findall(f"{{{SM}}}url/{{{IM}}}image"))
    def test_new_products_missing_from_native_sitemap(self):
        now = dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc)
        rows = [dict(product("p1", "new"), publishedAt="2026-12-28T12:00:00Z"),
                dict(product("p2", "hidden"), publishedAt="2026-12-28T12:00:00Z", seoHidden={"value": "1"}),
                dict(product("p3", "bad"), publishedAt="2026-12-28T12:00:00Z"),
                dict(product("p4", "wrong"), publishedAt="2026-12-28T12:00:00Z", onlineStoreUrl="https://example.com/products/wrong")]
        expected = SITE + "/products/new"
        self.assertEqual(select_recent_products(rows, {}, now, lambda url: url == expected), {expected: []})
    def test_product_head(self):
        parser = ProductHead()
        parser.feed('<head><link rel="canonical" href="https://edinstvena.bg/products/test"><meta name="googlebot" content="noindex"></head>')
        self.assertTrue(parser.closed)
        self.assertTrue(parser.noindex)
        self.assertEqual(parser.canonicals, [SITE + "/products/test"])
    def test_invalid_image_host(self):
        with self.assertRaises(RuntimeError):
            image_url("https://example.com/image.jpg")
    def test_incomplete_catalog_fails(self):
        with self.assertRaises(RuntimeError):
            select_images([], {"public": SITE + "/products/public"})
    def test_cyrillic_handle(self):
        url = SITE + "/products/%d1%80%d0%be%d0%ba%d0%bb%d1%8f"
        rows = [product("p1", "рокля"), media("p1", SITE + "/cdn/shop/files/a.jpg")]
        self.assertIn(url, select_images(rows, {"рокля": url}))
    def test_index_preserves_all_products_and_images(self):
        products = {SITE + f"/products/product-{i:04d}": [
            SITE + f"/cdn/shop/files/{i}.jpg?v=1&width=1000",
            SITE + f"/cdn/shop/files/{i}-2.jpg"] for i in range(2001)}
        with tempfile.TemporaryDirectory() as d:
            output = pathlib.Path(d) / "image-sitemap.xml"
            stale = output.with_name("image-sitemap-9999.xml")
            stale.write_text("stale")
            write_sitemap_index(products, output)
            root = ET.parse(output).getroot()
            self.assertEqual(root.tag, f"{{{SM}}}sitemapindex")
            links = [x.text for x in root.findall(f"{{{SM}}}sitemap/{{{SM}}}loc")]
            self.assertEqual(links, [PAGES_BASE + f"image-sitemap-{i:04d}.xml" for i in range(1, 4)])
            restored = {}
            sizes = []
            for link in links:
                child = ET.parse(output.parent / link.rsplit("/", 1)[-1]).getroot()
                entries = child.findall(f"{{{SM}}}url")
                sizes.append(len(entries))
                for entry in entries:
                    loc = entry.find(f"{{{SM}}}loc").text
                    self.assertNotIn(loc, restored)
                    restored[loc] = [x.text for x in entry.findall(f"{{{IM}}}image/{{{IM}}}loc")]
            self.assertEqual(sizes, [1000, 1000, 1])
            self.assertEqual(restored, products)
            self.assertFalse(stale.exists())
    def test_index_rejects_empty_or_invalid_size(self):
        with tempfile.TemporaryDirectory() as d:
            output = pathlib.Path(d) / "image-sitemap.xml"
            with self.assertRaises(RuntimeError):
                write_sitemap_index({}, output)
            with self.assertRaises(RuntimeError):
                write_sitemap_index({"example": ["image"]}, output, 1001)
            self.assertFalse(output.exists())
if __name__ == "__main__":
    unittest.main()
