import argparse, json, sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from jobhunter.remotejobdaily.pipeline import ingest, export_shortlist, evaluate
from jobhunter.remotejobdaily.search_index import matching_job_keys
from jobhunter.root import RootError, require_root

try:
    ROOT = require_root()
except RootError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    raise SystemExit(1)

p=argparse.ArgumentParser(description='Apply deterministic filters and store jobs in SQLite')
p.add_argument('--jobs',type=Path,default=ROOT/'data/processed/jobs.json')
p.add_argument('--filters',type=Path,default=ROOT/'config/filters.json')
p.add_argument('--db',type=Path,default=ROOT/'data/jobs.sqlite3')
p.add_argument('--shortlist',type=Path,default=ROOT/'data/processed/shortlist.json')
p.add_argument('--shards',type=Path,default=ROOT/'data/raw/remotejobdaily/shards')
a=p.parse_args(); payload=json.loads(a.jobs.read_text(encoding='utf-8')); cfg=json.loads(a.filters.read_text(encoding='utf-8'))
include=[str(x).strip() for x in cfg.get('include_keywords',[]) if str(x).strip()]
index_ids,index_urls=matching_job_keys(payload['jobs'],include,a.shards) if include else (set(),set())
now=datetime.now(timezone.utc)
keyword_rejections=Counter()
keyword_passed=0
for job in payload['jobs']:
    sid=job.get('source_id')
    url=str(job.get('url') or '').strip().rstrip('/')
    is_keyword_match=(sid is not None and str(sid) in index_ids) or (bool(url) and url in index_urls)
    if is_keyword_match:
        reasons=evaluate(job,cfg,now,index_ids,index_urls)
        if reasons:
            keyword_rejections.update(reasons)
        else:
            keyword_passed+=1
stats=ingest(payload['jobs'],cfg,a.db,now,index_ids,index_urls); count=export_shortlist(a.db,a.shortlist)
print(json.dumps({**stats,'keyword_matched_jobs':len(index_urls),'keyword_matched_posting_ids':len(index_ids),'keyword_matches_passing_all_filters':keyword_passed,'keyword_match_rejection_reasons':dict(keyword_rejections),'shortlist_total_in_database':count,'database':str(a.db),'shortlist':str(a.shortlist)},indent=2))
