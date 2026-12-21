"""Rename only recently imported, tagged Product Engine draft images. Dry run by default."""
import argparse
import datetime as dt
import json
import re
import urllib.parse
from collections import Counter
from generate_sitemap import authenticate, graphql, SHOP_PATH

TAG = "edinstvena-engine-image-rename"
SCOPES = """query { currentAppInstallation { accessScopes { handle } } }"""
LIST = """query($after: String) {
 products(first: 25, after: $after, query: "status:draft AND tag:edinstvena-engine-image-rename") {
  pageInfo { hasNextPage endCursor }
  nodes { id handle status tags createdAt }
 }
}"""
MEDIA = """query($id: ID!, $after: String) {
 product(id: $id) { id handle status tags createdAt
  media(first: 50, after: $after) {
   pageInfo { hasNextPage endCursor }
   nodes { __typename ... on MediaImage { id createdAt fileStatus image { url } } }
  }
 }
}"""
RENAME = """mutation($files: [FileUpdateInput!]!) {
 fileUpdate(files: $files) { files { id fileStatus } userErrors { field code } }
}"""
def when(s):
    return dt.datetime.fromisoformat(s.replace("Z","+00:00"))

def eligible(p, now):
    return (p and p["status"]=="DRAFT" and TAG in p["tags"]
            and dt.timedelta(0)<=now-when(p["createdAt"])<=dt.timedelta(days=7)
            and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*",p["handle"]))

def candidate(p, m, position):
    if m.get("__typename")!="MediaImage" or m.get("fileStatus")!="READY" or not m.get("image"):
        return None
    if when(m["createdAt"]) < when(p["createdAt"])-dt.timedelta(minutes=2):
        return None
    u=urllib.parse.urlsplit(m["image"]["url"])
    if u.scheme!="https" or u.hostname!="cdn.shopify.com" or not u.path.startswith(SHOP_PATH):
        return None
    name=urllib.parse.unquote(u.path.rsplit("/",1)[-1])
    match=re.fullmatch(r"(.+)\.(jpe?g|png|webp|gif|avif)",name,re.I)
    if not match:
        return None
    # ID suffix gives unique stable naming even if product is reordered; skip already renamed.
    mid=m["id"].rsplit("/",1)[-1]
    if not mid.isdigit():
        return None
    base=p["handle"][:150].rstrip("-")
    if re.fullmatch(re.escape(base)+r"-\d{2,}-"+mid+r"\."+re.escape(match[2]),name,re.I):
        return None
    # Avoid touching manually renamed or unrelated files. Supplier source filenames include LC/PL codes.
    if not re.match(r"^(?:LC|PL)\d",name,re.I):
        return None
    return {"id":m["id"],"filename":f"{base}-{position:02d}-{mid}.{match[2]}"}

def paginate(call, extract):
    after=None
    while True:
        data=extract(call(after))
        for item in data["nodes"]:
            yield item
        page=data["pageInfo"]
        if not page["hasNextPage"]:
            break
        after=page["endCursor"]

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    host,token=authenticate()
    def g(q,v=None):
        return graphql(host,token,q,v)
    scopes={s["handle"] for s in g(SCOPES)["currentAppInstallation"]["accessScopes"]}
    print("read_products:", "OK" if "read_products" in scopes else "MISSING")
    print("write_files:", "OK" if "write_files" in scopes else "MISSING")
    if args.apply and "write_files" not in scopes:
        raise RuntimeError("Enable write_files before using apply mode")
    now=dt.datetime.now(dt.timezone.utc)
    products=list(paginate(lambda a:g(LIST,{"after":a}),lambda d:d["products"]))
    plans=[]; counts=Counter()
    for p in products:
        if not eligible(p,now):
            continue
        def page(a):
            result=g(MEDIA,{"id":p["id"],"after":a})["product"]
            if not eligible(result,now):
                raise RuntimeError("Draft state changed; stop safely")
            return result
        for position,m in enumerate(paginate(page,lambda d:d["media"]),1):
            if m.get("id"):
                counts[m["id"]]+=1
            plan=candidate(p,m,position)
            if plan:
                plans.append((p["id"],plan))
    plans=[(pid,plan) for pid,plan in plans if counts[plan["id"]]==1]
    print(f"Eligible images: {len(plans)}. Mode: {'APPLY' if args.apply else 'PREVIEW'}")
    if not args.apply:
        return
    done=0
    for pid,plan in plans[:100]:
        latest=g(MEDIA,{"id":pid,"after":None})["product"]
        if not eligible(latest,now):
            continue
        # The API's fileUpdate only updates filename; never touch ALT, product links or binary data.
        result=g(RENAME,{"files":[plan]})["fileUpdate"]
        if result["userErrors"] or not result["files"]:
            raise RuntimeError("Shopify rejected a filename change; stop without retry")
        done+=1
    print(f"Renamed: {done}")
if __name__=="__main__":
    try:
        main()
    except Exception:
        # This repository is public: never expose unpublished product data or API response bodies.
        raise SystemExit("Image rename stopped. Check app permissions and API availability.") from None
