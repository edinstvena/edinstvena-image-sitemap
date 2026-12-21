"""Rename only recently imported, tagged Product Engine draft images. Dry run by default."""
import argparse
import datetime as dt
import json
import re
import urllib.parse
import urllib.request
import time
from collections import Counter
from generate_sitemap import authenticate, graphql, SHOP_PATH, API_VERSION, NoRedirect

TAG = "edinstvena-engine-image-rename"
SCOPES = """query { currentAppInstallation { accessScopes { handle } } }"""
LIST = """query($after: String) {
 products(first: 25, after: $after, query: "status:draft") {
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

def candidate(p, m, position, reasons=None):
    def skip(reason):
        if reasons is not None:
            reasons[reason]+=1
        return None
    if m.get("__typename")!="MediaImage" or m.get("fileStatus")!="READY" or not m.get("image"):
        return skip("not_ready_or_not_image")
    if when(m["createdAt"]) < when(p["createdAt"])-dt.timedelta(minutes=2):
        return skip("older_than_product")
    u=urllib.parse.urlsplit(m["image"]["url"])
    if u.scheme!="https" or u.hostname!="cdn.shopify.com" or not u.path.startswith(SHOP_PATH):
        return skip("unrecognized_cdn")
    name=urllib.parse.unquote(u.path.rsplit("/",1)[-1])
    match=re.fullmatch(r"(.+)\.(jpe?g|png|webp|gif|avif)",name,re.I)
    if not match:
        return skip("unrecognized_extension")
    # ID suffix gives unique stable naming even if product is reordered; skip already renamed.
    mid=m["id"].rsplit("/",1)[-1]
    if not mid.isdigit():
        return skip("invalid_id")
    base=p["handle"][:150].rstrip("-")
    if re.search(r"-\d{2,}-"+mid+r"\."+re.escape(match[2])+r"$",name,re.I):
        return skip("already_renamed")
    # Imported filenames need not start with the supplier SKU. Only recently created
    # files on explicitly tagged drafts pass the other guards above.
    if when(m["createdAt"]) > when(p["createdAt"])+dt.timedelta(hours=2):
        return skip("not_created_with_import")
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
    parser.add_argument("--test-nine",action="store_true")
    args=parser.parse_args()
    if args.test_nine:
        args.apply=True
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
    plans=[]; counts=Counter(); reasons=Counter()
    print(f"Draft products: {len(products)}")
    print(f"Tagged drafts: {sum(TAG in p['tags'] for p in products)}")
    print(f"Eligible tagged drafts: {sum(bool(eligible(p,now)) for p in products)}")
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
            plan=candidate(p,m,position,reasons)
            if plan:
                plans.append((p["id"],plan))
    plans=[(pid,plan) for pid,plan in plans if counts[plan["id"]]==1]
    print(f"Media checked: {sum(counts.values())}")
    for key,count in sorted(reasons.items()):
        print(f"Skipped {key}: {count}")
    print(f"Eligible images: {len(plans)}. Mode: {'APPLY' if args.apply else 'PREVIEW'}")
    if not args.apply:
        return
    if args.test_nine and (len(plans)!=9 or len({pid for pid,_ in plans})!=1 or sum(bool(eligible(p,now)) for p in products)!=1 or sum(counts.values())!=9):
        raise RuntimeError("Single draft with exactly nine eligible images required")
    done=0
    changed=[]
    for pid,plan in plans[:100]:
        latest=g(MEDIA,{"id":pid,"after":None})["product"]
        if not eligible(latest,now):
            if args.test_nine:
                raise RuntimeError("Draft state changed")
            continue
        current=next((m for m in latest["media"]["nodes"] if m.get("id")==plan["id"]),None)
        if not current or candidate(latest,current,1) is None:
            if args.test_nine:
                raise RuntimeError("Image state changed")
            continue
        # The API's fileUpdate only updates filename; never touch ALT, product links or binary data.
        # Do not retry a mutation after an uncertain network response.
        req=urllib.request.Request(f"https://{host}/admin/api/{API_VERSION}/graphql.json",data=json.dumps({"query":RENAME,"variables":{"files":[plan]}}).encode(),headers={"Content-Type":"application/json","X-Shopify-Access-Token":token})
        with urllib.request.build_opener(NoRedirect()).open(req,timeout=90) as response:
            payload=json.load(response)
        if payload.get("errors"):
            raise RuntimeError("Shopify rejected image update")
        result=payload["data"]["fileUpdate"]
        if result["userErrors"] or not result["files"]:
            raise RuntimeError("Shopify rejected a filename change; stop without retry")
        done+=1
        changed.append((pid,plan))
        print(f"Accepted image updates: {done}",flush=True)
    print(f"Renamed: {done}")
    if args.test_nine:
        verified=0
        for attempt in range(6):
            latest=g(MEDIA,{"id":changed[0][0],"after":None})["product"]
            if not latest or latest["status"]!="DRAFT":
                raise RuntimeError("Draft changed during verification")
            actual={m.get("id"):urllib.parse.unquote(urllib.parse.urlsplit((m.get("image") or {}).get("url","")).path.rsplit("/",1)[-1]) for m in latest["media"]["nodes"]}
            verified=sum(actual.get(plan["id"])==plan["filename"] for _,plan in changed)
            if verified==9:
                break
            time.sleep(5)
        print(f"Verified filenames: {verified}/9")
        if verified!=9:
            raise RuntimeError("Not all filenames verified")
if __name__=="__main__":
    try:
        main()
    except Exception:
        # This repository is public: never expose unpublished product data or API response bodies.
        raise SystemExit("Image rename stopped. Check app permissions and API availability.") from None
