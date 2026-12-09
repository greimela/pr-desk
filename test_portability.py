import subprocess
import time
import unittest
from unittest.mock import patch
import server

def seen(n,repo='one/repo',**fields):
 return dict({'id':f'PR_{n}','number':n,'updatedAt':'t1','state':'OPEN','isDraft':False,'repository':{'nameWithOwner':repo},'author':{'__typename':'User'}},**fields)
def detail(node_id,login='bob',reviews=(),more_threads=False):
 n=int(node_id.split('_')[1])
 return {'id':node_id,'number':n,'title':f'PR {n}','repository':{'nameWithOwner':'one/repo'},'author':{'login':login,'__typename':'User'},'reviewDecision':None,
         'reviewRequests':{'nodes':[{'requestedReviewer':{'__typename':'Team','name':'Core','slug':'core'}},{'requestedReviewer':None}]},
         'reviews':{'nodes':list(reviews)},'comments':{'nodes':[]},
         'reviewThreads':{'pageInfo':{'hasNextPage':more_threads},'nodes':[{'isResolved':False,'comments':{'nodes':[{'author':{'login':'cursor','__typename':'Bot'}}]}}]},
         'statusCheckRollup':{'contexts':{'nodes':[{'__typename':'CheckRun','name':'test','status':'COMPLETED','conclusion':'FAILURE','detailsUrl':'https://github.com/one/repo/actions/runs/1/job/2','checkSuite':{'workflowRun':{'workflow':{'name':'CI'}}}}]}}}
def page(nodes): return {'pageInfo':{'hasNextPage':False},'nodes':nodes}

class FakeGitHub:
 """Answers the dashboard's GraphQL queries from a small in-memory state."""
 def __init__(self,mine=(),requested=(),ready=(),reviews=None):
  self.mine,self.requested,self.ready=list(mine),list(requested),list(ready)
  self.reviews=reviews or {}
  self.queries=[];self.loaded=[];self.fail_details=None
 def __call__(self,query,partial=False):
  self.queries.append(query)
  if 'nodes(ids:' in query:
   if self.fail_details: raise RuntimeError(self.fail_details)
   ids=server.json.loads(query.split('nodes(ids:')[1].split(')')[0])
   self.loaded+=ids
   return {'nodes':[detail(i,reviews=self.reviews.get(i,())) for i in ids]}
  data={}
  if 'viewer' in query: data.update(viewer={'login':'alice'},mine=page(self.mine),requested=page(self.requested))
  for j in range(server.SCAN_BATCH):
   if f'r{j}:' in query: data.update({f'r{j}':page(self.ready if 'repo:one/repo' in query.split(f'r{j}:')[1].split(')')[0] else []),f'a{j}':{'defaultBranchRef':None}})
  return (data,{}) if partial else data

class RefreshTests(unittest.TestCase):
 def setUp(self):
  for name,value in {'REPOS':[],'AUTHOR':None,'LAST_FULL':0,'BACKOFF':0,'DETAILS':{},'WATCH_DEPLOYMENTS':{},'WATCH_SCHEDULED_WORKFLOWS':{}}.items():
   p=patch.object(server,name,value);p.start();self.addCleanup(p.stop)
  server.CACHE.update(data=None,error=None,refreshing=False,rateLimitedUntil=None)
 def refresh(self,github,**kwargs):
  with patch.object(server,'graph',side_effect=github):server.refresh(**kwargs)
  return server.CACHE['data']
 def test_polls_the_signed_in_users_pull_requests_and_review_requests_in_one_query(self):
  github=FakeGitHub(mine=[seen(1)],requested=[seen(2,reviews=1),seen(3)],ready=[seen(4),seen(5,author={'__typename':'Bot'}),seen(6,isDraft=True),seen(3)],
                    reviews={'PR_2':[{'author':{'login':'alice'},'state':'COMMENTED'}]})
  data=self.refresh(github)
  self.assertIsNone(server.CACHE['error'])
  self.assertEqual(data['login'],'alice')
  self.assertIn('author:@me',github.queries[0]);self.assertIn('draft:false review-requested:@me',github.queries[0])
  self.assertIn('repo:one/repo',github.queries[1]);self.assertIn('-author:@me -review-requested:@me -review:approved',github.queries[1])
  repo=data['repositories'][0]
  self.assertEqual(repo['name'],'one/repo')
  self.assertEqual([p['number'] for p in repo['prs']],[1])
  self.assertEqual([(p['number'],p['rereview']) for p in repo['reviews']],[(2,True),(3,False)])
  self.assertEqual([p['number'] for p in repo['ready']],[4])
  pr=repo['prs'][0]
  self.assertEqual((pr['repo'],pr['author'],pr['reviewDecision'],pr['reviewLabels']),('one/repo',{'login':'bob','is_bot':False},'',['Core']))
  self.assertEqual((pr['failed'],pr['checks'][0]['workflowName'],pr['checks'][0]['retryJobId']),(1,'CI','2'))
  self.assertEqual(pr['unresolved'][0]['kind'],'bugbot')
  self.assertEqual(len([q for q in github.queries if 'nodes(ids:' in q]),1,'Five pull requests fit in one detail query')
 def test_uses_the_configured_author_and_repositories(self):
  server.AUTHOR='carol';server.REPOS=['one/repo','empty/repo']
  github=FakeGitHub(mine=[seen(1),seen(2,repo='other/repo')])
  data=self.refresh(github)
  self.assertIn('author:carol',github.queries[0])
  self.assertEqual(data['login'],'carol')
  self.assertEqual([(r['name'],len(r['prs'])) for r in data['repositories']],[('one/repo',1),('empty/repo',0)])
 def test_drops_closed_pull_requests_that_search_still_lists(self):
  data=self.refresh(FakeGitHub(mine=[seen(1),seen(2,state='MERGED')],requested=[seen(3,isDraft=True)]))
  self.assertEqual([[p['number'] for p in r['prs']+r['reviews']] for r in data['repositories']],[[1]])
 def test_reloads_details_only_for_changed_pull_requests(self):
  github=FakeGitHub(mine=[seen(1),seen(2)])
  self.refresh(github);github.loaded.clear();github.queries.clear()
  self.refresh(github)
  self.assertEqual(github.loaded,[])
  self.assertEqual(len(github.queries),1,'An unchanged refresh is a single poll')
  github.mine=[seen(1),seen(2,updatedAt='t2')]
  self.refresh(github)
  self.assertEqual(github.loaded,['PR_2'])
  github.loaded.clear();self.refresh(github,full=True)
  self.assertEqual(sorted(github.loaded),['PR_1','PR_2'],'A manual refresh reloads everything')
 def test_failed_details_keep_previous_ones_and_report_missing_ones(self):
  github=FakeGitHub(mine=[seen(1)])
  self.refresh(github)
  github.mine=[seen(1,updatedAt='t2'),seen(2)];github.fail_details='timeout'
  repo=self.refresh(github)['repositories'][0]
  self.assertEqual([p['number'] for p in repo['prs']],[1])
  self.assertEqual(repo['error'],'1 pull request(s) could not be loaded: timeout')
  github.fail_details=None
  repo=self.refresh(github)['repositories'][0]
  self.assertEqual(([p['number'] for p in repo['prs']],repo['error']),([1,2],None))
 def test_slow_parts_are_reused_between_full_refreshes(self):
  github=FakeGitHub(mine=[seen(1)],ready=[seen(4)])
  self.refresh(github);self.refresh(github)
  self.assertEqual(sum('r0:' in q for q in github.queries),1)
  repo=server.CACHE['data']['repositories'][0]
  self.assertEqual(([p['number'] for p in repo['ready']],repo['mainAudit']),([4],{'branch':None,'failures':[]}))
  self.refresh(github,full=True)
  self.assertEqual(sum('r0:' in q for q in github.queries),2)
 def test_reused_ready_list_drops_pull_requests_now_requested(self):
  github=FakeGitHub(mine=[seen(1)],ready=[seen(4)])
  self.refresh(github)
  github.requested=[seen(4)]
  repo=self.refresh(github)['repositories'][0]
  self.assertEqual(([p['number'] for p in repo['reviews']],repo['ready']),([4],[]))
 def test_account_change_does_not_reuse_old_data(self):
  server.CACHE.update(data={'login':'bob','repositories':[{'name':'one/repo','prs':[{'number':4}],'ready':[{'number':5}]}]})
  github=FakeGitHub(mine=[seen(1)])
  self.refresh(github)
  self.assertEqual(sum('r0:' in q for q in github.queries),1,'A new account loads the slow parts')
 def test_poll_failure_keeps_old_data(self):
  old={'login':'alice','repositories':[{'name':'one/repo','prs':[{'number':1}]}]}
  server.CACHE.update(data=old)
  with patch.object(server,'graph',return_value=({},{'mine':'Something went wrong'})):server.refresh()
  self.assertEqual((server.CACHE['data'],server.CACHE['error']),(old,'Something went wrong'))
 def test_rate_limit_pauses_until_reset_and_keeps_old_data(self):
  server.CACHE.update(data={'login':'alice','repositories':[{'name':'one/repo','prs':[{'number':1}],'updatedAt':1,'error':None}]})
  def limited(*args,**kwargs):
   server.note_rate_limit('GraphQL: API rate limit already exceeded for user ID 1.')
   raise RuntimeError('GraphQL: API rate limit already exceeded for user ID 1.')
  reset=time.time()+1200
  with patch.object(server,'graph',side_effect=limited),patch.object(server,'gh',return_value={'resources':{'graphql':{'remaining':0,'reset':reset}}}):
   server.refresh()
  self.assertEqual(server.CACHE['rateLimitedUntil'],reset)
  self.assertEqual(server.CACHE['data']['repositories'][0]['prs'],[{'number':1}])
  self.assertEqual(server.LAST_FULL,0,'A rate-limited refresh must not count as a full refresh')
  self.refresh(FakeGitHub())
  self.assertIsNone(server.CACHE['rateLimitedUntil'])
 def test_backoff_grows_when_github_reports_no_reset(self):
  with patch.object(server,'gh',side_effect=RuntimeError('offline')):
   first=server.rate_limit_until()-time.time();second=server.rate_limit_until()-time.time()
  self.assertAlmostEqual(first,300,delta=5);self.assertAlmostEqual(second,600,delta=5)
 def test_refresh_publishes_watched_workflows_and_keeps_the_last_result_on_errors(self):
  failed={'workflow':'e2e.yml','name':'E2E','failed':True,'branch':'main','url':None,'updatedAt':None}
  server.WATCH_SCHEDULED_WORKFLOWS={'one/repo':['e2e.yml']}
  github=FakeGitHub(mine=[seen(1)])
  with patch.object(server,'scheduled_run',return_value=failed):self.refresh(github)
  self.assertEqual(server.CACHE['data']['repositories'][0]['scheduledRuns'],[failed])
  with patch.object(server,'scheduled_run',side_effect=RuntimeError('offline')):self.refresh(github)
  self.assertEqual(server.CACHE['data']['repositories'][0]['scheduledRuns'],[failed])
 def test_watched_deployments_come_with_the_poll_and_survive_errors(self):
  server.WATCH_DEPLOYMENTS={'one/repo':['prod']}
  github=FakeGitHub(mine=[seen(1)])
  deployed={'commitOid':'abcdef123','createdAt':'c','creator':None,'ref':None,'latestStatus':{'state':'SUCCESS','createdAt':'u'}}
  def with_deployments(query,partial=False):
   data,failed=github(query,partial=True)
   if 'd0:' in query: data['d0']={'e0':{'nodes':[deployed]}}
   return data,failed
  self.refresh(with_deployments)
  self.assertIn('environments:["prod"]',github.queries[0])
  expected=[{'environment':'prod','state':'success','ref':'abcdef1','url':None,'createdAt':'c','actor':None,'updatedAt':'u'}]
  self.assertEqual(server.CACHE['data']['repositories'][0]['deployments'],expected)
  def broken(query,partial=False):
   data,failed=github(query,partial=True)
   return (dict(data,d0=None),{'d0':'No access'}) if 'd0:' in query else (data,failed)
  self.refresh(broken)
  self.assertEqual(server.CACHE['data']['repositories'][0]['deployments'],expected)

class DeploymentTests(unittest.TestCase):
 def test_combines_the_jobs_of_the_latest_release(self):
  url='https://github.com/o/r/actions/runs/9/job/'
  def deployments(*states):
   nodes=[{'commitOid':'b','ref':{'name':'2026-10-08'},'createdAt':'2026-10-08T12:24:09Z','creator':{'login':'alice'}},{'commitOid':'b'},{'commitOid':'a'}]
   for d,state in zip(nodes,states+('FAILURE',)): d['latestStatus']=state
   return nodes
  status=server.deployment('prod-mainnet',deployments({'state':'SUCCESS','createdAt':'2026-10-08T13:00:00Z','logUrl':url+'1'},{'state':'IN_PROGRESS','createdAt':'2026-10-08T13:01:00Z','logUrl':url+'2'}))
  self.assertEqual(status,{'environment':'prod-mainnet','state':'in_progress','ref':'2026-10-08','url':'https://github.com/o/r/actions/runs/9','createdAt':'2026-10-08T12:24:09Z','actor':'alice','updatedAt':'2026-10-08T13:01:00Z'})
  for states,expected in [(('SUCCESS','FAILURE'),'failed'),(('WAITING','QUEUED'),'waiting'),(('SUCCESS','INACTIVE'),'success'),(('SUCCESS',None),'in_progress')]:
   nodes=deployments(*({'state':s} if s else None for s in states))
   self.assertEqual(server.deployment('prod',nodes)['state'],expected)
 def test_environment_without_deployments(self):
  self.assertIsNone(server.deployment('prod',[]))

class GraphTests(unittest.TestCase):
 def result(self,stdout,code=0,stderr=''):
  return patch.object(server.subprocess,'run',return_value=subprocess.CompletedProcess([],code,stdout,stderr))
 def test_partial_results_name_the_failed_fields(self):
  body='{"data":{"a":{"x":1},"b":null},"errors":[{"path":["b"],"message":"Could not resolve"}]}'
  with self.result(body,1):
   self.assertEqual(server.graph('query',partial=True),({'a':{'x':1},'b':None},{'b':'Could not resolve'}))
   with self.assertRaises(RuntimeError):server.graph('query')
 def test_failures_without_data_raise(self):
  with self.result('',1,'HTTP 502'),self.assertRaisesRegex(RuntimeError,'HTTP 502'):server.graph('query',partial=True)

class RestTests(unittest.TestCase):
 def test_repeats_send_the_etag_and_reuse_the_body_when_not_modified(self):
  responses=[subprocess.CompletedProcess([],0,'HTTP/2.0 200 OK\r\nEtag: W/"v1"\r\n\r\n{"ok":1}',''),
             subprocess.CompletedProcess([],1,'HTTP/2.0 304 Not Modified\r\nEtag: "v1"\r\n\r\n','gh: HTTP 304')]
  with patch.object(server,'ETAGS',{}),patch.object(server.subprocess,'run',side_effect=responses) as run:
   self.assertEqual(server.rest('repos/o/r/x'),{'ok':1})
   self.assertEqual(server.rest('repos/o/r/x'),{'ok':1})
  self.assertEqual(run.call_args_list[1].args[0],['gh','api','--include','repos/o/r/x','-H','If-None-Match: W/"v1"'])
 def test_errors_raise(self):
  with patch.object(server,'ETAGS',{}),patch.object(server.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'HTTP/2.0 404 Not Found\n\n{}','gh: Not Found (HTTP 404)')):
   with self.assertRaisesRegex(RuntimeError,'Not Found'):server.rest('repos/o/r/x')

class MainBranchAuditTests(unittest.TestCase):
 def page(self,nodes,more):
  return {'defaultBranchRef':{'name':'main','target':{'statusCheckRollup':{'contexts':{'pageInfo':{'hasNextPage':more,'endCursor':'c1'},'nodes':nodes}}}}}
 def test_reports_failed_audit_checks_across_pages(self):
  first=self.page([{'name':'test','status':'COMPLETED','conclusion':'FAILURE'}],True)
  rest={'repository':self.page([{'name':'Check npm audit (macos)','status':'COMPLETED','conclusion':'FAILURE','detailsUrl':'https://x','checkSuite':{'workflowRun':{'workflow':{'name':'Check npm audit'}}}}],False)}
  with patch.object(server,'graph',return_value=rest) as graph:
   self.assertEqual(server.main_branch_audit('o/r',first),{'branch':'main','failures':[{'name':'Check npm audit (macos)','url':'https://x'}]})
  self.assertIn('after:"c1"',graph.call_args.args[0])
 def test_repository_without_checks_has_no_failures(self):
  self.assertEqual(server.main_branch_audit('o/r',{'defaultBranchRef':None}),{'branch':None,'failures':[]})
 def test_failed_audit_is_reported_per_repository(self):
  with patch.object(server,'graph',return_value=({'r0':page([]),'a0':None},{'a0':'No access'})):
   ready,audits=server.scan(['o/r'],'@me')
  self.assertEqual((ready,audits),({'o/r':[]},{'o/r':{'branch':None,'failures':[],'error':'No access'}}))

class ScheduledRunTests(unittest.TestCase):
 def test_reports_the_latest_finished_scheduled_run(self):
  run={'name':'App E2E Blockchain','conclusion':'failure','head_branch':'main','html_url':'https://x','updated_at':'2026-10-13T08:01:12Z'}
  with patch.object(server,'rest',return_value={'workflow_runs':[run]}) as rest:
   self.assertEqual(server.scheduled_run('o/r','e2e.yml'),{'workflow':'e2e.yml','name':'App E2E Blockchain','failed':True,'branch':'main','url':'https://x','updatedAt':'2026-10-13T08:01:12Z'})
  rest.assert_called_once_with('repos/o/r/actions/workflows/e2e.yml/runs?event=schedule&status=completed&per_page=1')
  for conclusion,failed in [('success',False),('cancelled',False),('timed_out',True)]:
   with patch.object(server,'rest',return_value={'workflow_runs':[dict(run,conclusion=conclusion)]}):
    self.assertEqual(server.scheduled_run('o/r','e2e.yml')['failed'],failed)
 def test_workflow_without_scheduled_runs(self):
  with patch.object(server,'rest',return_value={'workflow_runs':[]}):
   self.assertIsNone(server.scheduled_run('o/r','e2e.yml'))

class ThreadTests(unittest.TestCase):
 def test_loads_remaining_threads_only_when_the_first_page_is_full(self):
  with patch.object(server,'discussion',return_value=['all']) as discussion:
   self.assertEqual(len(server.pull_request(detail('PR_1'))['threads']),1)
   self.assertEqual(server.pull_request(detail('PR_2',more_threads=True))['threads'],['all'])
  discussion.assert_called_once_with('one/repo',2)
 def test_failed_thread_page_marks_threads_incomplete(self):
  with patch.object(server,'discussion',side_effect=RuntimeError('boom')):
   self.assertEqual(server.pull_request(detail('PR_2',more_threads=True))['discussionError'],'boom')

if __name__=='__main__':unittest.main()
