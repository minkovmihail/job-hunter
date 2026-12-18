import json, tempfile, unittest, sys
from datetime import datetime, timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/'src'))
from remotejobdaily.pipeline import evaluate,ingest,export_shortlist
class PipelineTests(unittest.TestCase):
 def setUp(self):
  self.now=datetime(2026,12,17,12,tzinfo=timezone.utc)
  self.job={'source':'remotejobdaily','source_id':None,'title':'Python Engineer','company':'Example Co','url':'https://example.com/job/1','location':'Remote - Europe','regions':['Europe'],'category':'Engineering','contract':'Full-time','seniority':'Mid-level','salary_value':70000,'posted_at':'2026-12-17T05:33'}
  self.cfg={'include_keywords':['python'],'exclude_keywords':['intern'],'locations':['europe'],'regions':['Europe'],'categories':[],'contract_types':['Full-time'],'seniority':[],'minimum_salary_value':50000,'exclude_companies':[],'posted_within_days':7}
 def test_filters(self):
  self.assertEqual(evaluate(self.job,self.cfg,self.now),[])
  self.assertIn('excluded_keyword:intern',evaluate(dict(self.job,title='Python Intern'),self.cfg,self.now))
 def test_keyword_does_not_match_location_or_category_only(self):
  cfg=dict(self.cfg,include_keywords=['react'])
  job=dict(self.job,title='Software Engineer',company='Example Co',location='React remote - Europe',category='React development')
  self.assertIn('no_include_keyword_match',evaluate(job,cfg,self.now))
  job2=dict(job,title='React Developer')
  self.assertNotIn('no_include_keyword_match',evaluate(job2,cfg,self.now))

 def test_search_index_match_satisfies_include_keyword(self):
  cfg=dict(self.cfg,include_keywords=['angular'])
  job=dict(self.job,source_id='2147',title='Software Engineer',company='Example Co')
  self.assertIn('no_include_keyword_match',evaluate(job,cfg,self.now))
  self.assertEqual(evaluate(job,cfg,self.now,index_match_ids={'2147'}),[])
 def test_search_index_url_match_handles_missing_posting_id(self):
  cfg=dict(self.cfg,include_keywords=['angular'])
  job=dict(self.job,source_id=None,url='https://example.com/angular-role',title='Software Engineer')
  self.assertIn('no_include_keyword_match',evaluate(job,cfg,self.now))
  self.assertEqual(evaluate(job,cfg,self.now,index_match_urls={'https://example.com/angular-role'}),[])

 def test_upsert_and_export(self):
  with tempfile.TemporaryDirectory() as t:
   db=Path(t)/'db.sqlite'; out=Path(t)/'short.json'
   self.assertEqual(ingest([self.job],self.cfg,db,self.now)['inserted'],1)
   self.assertEqual(ingest([self.job],self.cfg,db,self.now)['updated'],1)
   self.assertEqual(export_shortlist(db,out),1); self.assertEqual(json.loads(out.read_text())[0]['title'],'Python Engineer')
if __name__=='__main__': unittest.main()
