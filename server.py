#!/usr/bin/env python3
"""Loopback PR dashboard. Python 3 + authenticated gh CLI."""
import argparse, concurrent.futures, json, mimetypes, os, pathlib, re, subprocess, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
ROOT=pathlib.Path(__file__).parent
REPOS=[]
AUTHOR=None
INTERVAL=60
REVIEW_LABELS={}
WATCH_DEPLOYMENTS={}
WATCH_SCHEDULED_WORKFLOWS={}
def configure():
 global REPOS, AUTHOR, PORT, INTERVAL, REVIEW_LABELS, WATCH_DEPLOYMENTS, WATCH_SCHEDULED_WORKFLOWS
 parser=argparse.ArgumentParser(description='Local GitHub PR dashboard. Requires gh auth login.')
 parser.add_argument('--repo',action='append',help='owner/repository; repeat to restrict auto-discovery')
 parser.add_argument('--author',help='GitHub login; defaults to the authenticated user')
 parser.add_argument('--config',default=str(ROOT/'config.json'))
 parser.add_argument('--port',type=int,default=int(os.environ.get('PORT','8765')))
 args=parser.parse_args()
 path=pathlib.Path(args.config)
 try:
  config=json.loads(path.read_text()) if path.exists() else {}
  REPOS=list(dict.fromkeys(args.repo or config.get('repos',[])))
  if any(not isinstance(r,str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',r) for r in REPOS):
   parser.error('repos must use the owner/name format')
  AUTHOR=args.author or config.get('author') or None
  if AUTHOR and not re.fullmatch(r'[A-Za-z0-9-]+',AUTHOR): parser.error('author must be a GitHub login')
  INTERVAL=int(config.get('refresh_seconds',60))
  if INTERVAL<30: parser.error('refresh_seconds must be at least 30')
  PORT=args.port
  if not 1<=PORT<=65535: parser.error('port must be between 1 and 65535')
  REVIEW_LABELS=config.get('review_labels',{})
  if not isinstance(REVIEW_LABELS,dict) or any(not isinstance(v,dict) or any(not isinstance(k,str) or not isinstance(label,str) for k,label in v.items()) for v in REVIEW_LABELS.values()):
   parser.error('review_labels must map repositories to team-slug/label objects')
  WATCH_DEPLOYMENTS=config.get('watch_deployments',{})
  if not isinstance(WATCH_DEPLOYMENTS,dict) or any(not isinstance(v,list) or any(not isinstance(e,str) for e in v) for v in WATCH_DEPLOYMENTS.values()):
   parser.error('watch_deployments must map repositories to lists of environment names')
  WATCH_SCHEDULED_WORKFLOWS=config.get('watch_scheduled_workflows',{})
  if not isinstance(WATCH_SCHEDULED_WORKFLOWS,dict) or any(not isinstance(v,list) or any(not isinstance(w,str) or not re.fullmatch(r'[A-Za-z0-9_.-]+\.ya?ml',w) for w in v) for v in WATCH_SCHEDULED_WORKFLOWS.values()):
   parser.error('watch_scheduled_workflows must map repositories to lists of workflow file names')
 except (ValueError,TypeError,OSError) as e: parser.error(str(e))
PORT=int(os.environ.get('PORT','8765'))
CACHE={'data':None,'error':None,'refreshing':False,'rateLimitedUntil':None}
LOCK=threading.Lock()
# Set by any GitHub call that hits a rate limit during the current refresh.
RATE_LIMITED=threading.Event()
# Ready-for-review lists and default-branch audits change slowly; refresh them less often.
SLOW_SECONDS=900
LAST_FULL=0
BACKOFF=0
def note_rate_limit(message):
 if 'rate limit' in message.lower() or 'RATE_LIMIT' in message: RATE_LIMITED.set()
def run(args,cwd=None):
 p=subprocess.run(args,cwd=cwd,capture_output=True,text=True,timeout=90)
 if p.returncode:
  note_rate_limit(p.stderr)
  raise RuntimeError(p.stderr.strip()[:500] or 'Command failed')
 return p.stdout.strip()
def gh(*args): return json.loads(run(['gh',*args]))
def graph(query,partial=False):
 """Run a GraphQL query. With partial, top-level fields that failed come back as {alias: message}
 next to the data instead of failing the whole query."""
 p=subprocess.run(['gh','api','graphql','-f','query='+query],capture_output=True,text=True,timeout=90)
 try: x=json.loads(p.stdout)
 except ValueError: x={}
 errors=x.get('errors') or []
 if p.returncode or errors: note_rate_limit(p.stderr+str(errors))
 if not x.get('data') or errors and not partial:
  raise RuntimeError(str(errors) if errors else p.stderr.strip()[:500] or 'Command failed')
 if not partial: return x['data']
 failed={}
 for e in errors: failed.setdefault(str((e.get('path') or ['?'])[0]),e.get('message') or str(e))
 return x['data'],failed
# Last response and ETag per REST path. GitHub doesn't count 304 Not Modified against the rate limit.
ETAGS={}
def rest(path):
 cached=ETAGS.get(path)
 args=['gh','api','--include',path]+(['-H','If-None-Match: '+cached[0]] if cached else [])
 p=subprocess.run(args,capture_output=True,text=True,timeout=90)
 head,_,body=p.stdout.replace('\r\n','\n').partition('\n\n')
 status=head.split(' ',2)[1] if head.startswith('HTTP/') else ''
 if cached and status=='304': return cached[1]
 if p.returncode:
  note_rate_limit(p.stderr+body)
  raise RuntimeError(p.stderr.strip()[:500] or 'Command failed')
 data=json.loads(body)
 etag=next((line.split(':',1)[1].strip() for line in head.split('\n') if line.lower().startswith('etag:')),None)
 if etag: ETAGS[path]=(etag,data)
 return data
THREAD_FIELDS='isResolved isOutdated path line comments(first:1) { nodes { body url author { login __typename } } }'
def discussion(repo,number):
 owner,name=repo.split('/')
 threads=[]; cursor=None
 while True:
  field='after:'+json.dumps(cursor)+',' if cursor else ''
  q='query { repository(owner:'+json.dumps(owner)+',name:'+json.dumps(name)+') { pullRequest(number:'+str(number)+') { reviewThreads(first:100,'+field+') { pageInfo { hasNextPage endCursor } nodes { '+THREAD_FIELDS+' } } } } }'
  c=graph(q)['repository']['pullRequest']['reviewThreads']; threads+=c['nodes']
  if not c['pageInfo']['hasNextPage']: break
  cursor=c['pageInfo']['endCursor']
 return threads
def check_state(c):
 value=(c.get('conclusion') or c.get('state') or '').upper()
 if value in ('FAILURE','ERROR','TIMED_OUT','CANCELLED','ACTION_REQUIRED','STARTUP_FAILURE','STALE'):
  name=' '.join(str(c.get(k) or '') for k in ('name','context','workflowName'))
  return 'advisory' if re.search(r'\b(?:pnpm|npm)\s+audit\b',name,re.I) else 'failed'
 if c.get('status')=='WAITING': return 'waiting'
 if c.get('status') and c['status']!='COMPLETED' or value in ('PENDING','EXPECTED'): return 'pending'
 if value=='SUCCESS': return 'passed'
 if value in ('NEUTRAL','SKIPPED'): return 'neutral'
 return 'unknown'
def retry_job_id(repo,check):
 if check.get('status')!='COMPLETED' or check_state(check) not in ('failed','advisory'): return None
 match=re.fullmatch(r'https://github\.com/'+re.escape(repo)+r'/actions/runs/[0-9]+/job/([0-9]+)(?:\?[^#]*)?',check.get('detailsUrl') or '')
 return match.group(1) if match else None

def retry_check(repo,number,job_id):
 if not isinstance(repo,str) or type(number) is not int or not isinstance(job_id,str):
  raise ValueError('Invalid retry request')
 with LOCK:
  prs=[p for r in (CACHE.get('data') or {}).get('repositories',[]) if r['name']==repo for p in r['prs']+r.get('reviews',[])+r.get('ready',[]) if p['number']==number]
  eligible=any(retry_job_id(repo,c)==job_id for p in prs for c in p['checks'])
 if not eligible: raise ValueError('Check is unavailable or cannot be retried. Refresh and try again.')
 run(['gh','api','--method','POST',f'repos/{repo}/actions/jobs/{job_id}/rerun'])

def merge_pull_request(repo,number):
 if not isinstance(repo,str) or type(number) is not int: raise ValueError('Invalid merge request')
 with LOCK:
  prs=[p for r in (CACHE.get('data') or {}).get('repositories',[]) if r['name']==repo for p in r['prs'] if p['number']==number]
 # Only the user's own PRs, and only the commit the dashboard last showed.
 if not prs or not prs[0].get('headRefOid'): raise ValueError('Pull request is unavailable. Refresh and try again.')
 if prs[0].get('isDraft'): raise ValueError('Draft pull requests cannot be merged.')
 allowed=gh('repo','view',repo,'--json','squashMergeAllowed,mergeCommitAllowed,rebaseMergeAllowed')
 method=next((flag for key,flag in (('mergeCommitAllowed','--merge'),('squashMergeAllowed','--squash'),('rebaseMergeAllowed','--rebase')) if allowed.get(key)),None)
 if not method: raise ValueError('The repository allows no merge method.')
 run(['gh','pr','merge',str(number),'--repo',repo,method,'--match-head-commit',prs[0]['headRefOid']])

# Each refresh polls cheap fields that change whenever a pull request would be shown differently: new
# commits, comments and reviews move updatedAt, and the counts follow checks and threads. Full details,
# which cost about one rate-limit point per pull request, are only reloaded when these fields change.
SEEN_FIELDS=('id number updatedAt headRefOid isDraft state mergeable reviewDecision repository { nameWithOwner } author { __typename }'
 ' reviewRequests { totalCount } reviewThreads(first:100) { nodes { isResolved } }'
 ' statusCheckRollup { state contexts { checkRunCountsByState { state count } statusContextCountsByState { state count } } }')
CHECK_FIELDS=('__typename ... on CheckRun { name status conclusion detailsUrl startedAt completedAt checkSuite { workflowRun { workflow { name } } } }'
 ' ... on StatusContext { context state targetUrl createdAt }')
PR_FIELDS=('id number title url isDraft mergeable mergeStateStatus reviewDecision updatedAt createdAt additions deletions changedFiles'
 ' headRefName headRefOid baseRefName repository { nameWithOwner } author { login __typename } headRepositoryOwner { login } headRepository { name }'
 ' reviewRequests(first:100) { nodes { requestedReviewer { __typename ... on User { login } ... on Bot { login } ... on Mannequin { login } ... on Team { name slug } } } }'
 ' reviews(first:100) { nodes { author { login } state submittedAt body } }'
 ' comments(first:100) { nodes { author { login } body url createdAt } }'
 ' reviewThreads(first:100) { pageInfo { hasNextPage } nodes { '+THREAD_FIELDS+' } }'
 ' statusCheckRollup { contexts(first:100) { nodes { '+CHECK_FIELDS+' } } }')
OPEN='is:pr is:open archived:false '
READY_DAYS=7
READY_LIMIT=30
# Search is slow and a GraphQL query times out after 10 seconds, so details are loaded by node id.
DETAIL_BATCH=10
SCAN_BATCH=5
# node id -> (seen fields, pull request) as last loaded.
DETAILS={}

def search(alias,query,first=100,after=None):
 cursor=',after:'+json.dumps(after) if after else ''
 return f'{alias}: search(type:ISSUE,first:{first},query:{json.dumps(query)}{cursor}) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ ... on PullRequest {{ {SEEN_FIELDS} }} }} }}'

def search_rest(query,page):
 """Remaining pages of a search; GitHub search stops at 1000 results."""
 nodes=page['nodes']
 while page['pageInfo']['hasNextPage'] and len(nodes)<1000:
  page=graph('query { '+search('page',query,after=page['pageInfo']['endCursor'])+' }')['page']
  nodes=nodes+page['nodes']
 return nodes

def deployment(environment,nodes):
 """Combined state of the latest deployment to an environment.
 One release deploys several jobs, so all deployments of the newest commit count together."""
 if not nodes: return None
 latest=[d for d in nodes if d['commitOid']==nodes[0]['commitOid']]
 statuses=[d.get('latestStatus') or {'state':'PENDING'} for d in latest]
 states={s_['state'].lower() for s_ in statuses}
 state=('failed' if states&{'failure','error'} else 'waiting' if 'waiting' in states
        else 'in_progress' if states&{'queued','in_progress','pending'} else 'success')
 run=next((re.sub(r'/job/[0-9]+.*$','',s_['logUrl']) for s_ in statuses if s_.get('logUrl')),None)
 return {'environment':environment,'state':state,'ref':(nodes[0].get('ref') or {}).get('name') or nodes[0]['commitOid'][:7],'url':run,
         'createdAt':nodes[0].get('createdAt'),'actor':(nodes[0].get('creator') or {}).get('login'),
         'updatedAt':max((s_.get('createdAt') or '' for s_ in statuses),default=None)}

def poll(who):
 """The signed-in login, the user's open pull requests, their review requests and the watched
 deployments, in one query. A deployment that failed to load is an exception."""
 mine,requested=OPEN+f'author:{who}',OPEN+f'draft:false review-requested:{who}'
 parts=['viewer { login }',search('mine',mine),search('requested',requested)]
 watched=[(repo,envs) for repo,envs in WATCH_DEPLOYMENTS.items() if envs]
 for i,(repo,envs) in enumerate(watched):
  owner,name=repo.split('/')
  fields=' '.join(f'e{j}: deployments(environments:[{json.dumps(env)}],first:10,orderBy:{{field:CREATED_AT,direction:DESC}}) {{ nodes {{ commitOid createdAt creator {{ login }} ref {{ name }} latestStatus {{ state logUrl createdAt }} }} }}' for j,env in enumerate(envs))
  parts.append(f'd{i}: repository(owner:{json.dumps(owner)},name:{json.dumps(name)}) {{ {fields} }}')
 data,failed=graph('query { '+' '.join(parts)+' }',partial=True)
 for key in ('viewer','mine','requested'):
  if key in failed: raise RuntimeError(failed[key])
 deployments={}
 for i,(repo,envs) in enumerate(watched):
  for j,env in enumerate(envs):
   if f'd{i}' in failed: deployments[repo,env]=RuntimeError(failed[f'd{i}'])
   else: deployments[repo,env]=deployment(env,(((data.get(f'd{i}') or {}).get(f'e{j}') or {}).get('nodes')) or [])
 return data['viewer']['login'],search_rest(mine,data['mine']),search_rest(requested,data['requested']),deployments

def audit_fields(cursor=None):
 after=',after:'+json.dumps(cursor) if cursor else ''
 return 'defaultBranchRef { name target { ... on Commit { statusCheckRollup { contexts(first:100'+after+') { pageInfo { hasNextPage endCursor } nodes { '+CHECK_FIELDS+' } } } } } }'

def main_branch_audit(repo,repository=None):
 """Failing audit checks on the default branch's latest commit, starting from an already loaded first page."""
 owner,name=repo.split('/')
 checks=[]; cursor=None; branch=None
 while True:
  if repository is None: repository=graph('query { repository(owner:'+json.dumps(owner)+',name:'+json.dumps(name)+') { '+audit_fields(cursor)+' } }')['repository']
  ref=repository['defaultBranchRef']; repository=None
  rollup=((ref or {}).get('target') or {}).get('statusCheckRollup')
  if not rollup: break
  branch=ref['name']
  for c in rollup['contexts']['nodes']: checks.append(flatten_check(c))
  if not rollup['contexts']['pageInfo']['hasNextPage']: break
  cursor=rollup['contexts']['pageInfo']['endCursor']
 failures=[{'name':c.get('name') or c.get('context'),'url':c.get('detailsUrl') or c.get('targetUrl')} for c in checks if check_state(c)=='advisory']
 return {'branch':branch,'failures':failures}

def scan(repos,who):
 """Others' recently updated pull requests that still need a review and weren't requested from the user,
 and default-branch audits, SCAN_BATCH repositories per query. A ready list that failed is an exception."""
 since=time.strftime('%Y-%m-%d',time.gmtime(time.time()-READY_DAYS*86400))
 ready={}; audits={}
 for i in range(0,len(repos),SCAN_BATCH):
  chunk=repos[i:i+SCAN_BATCH]; parts=[]
  for j,repo in enumerate(chunk):
   owner,name=repo.split('/')
   parts.append(search(f'r{j}',f'repo:{repo} {OPEN}draft:false -author:{who} -review-requested:{who} -review:approved updated:>={since}',first=READY_LIMIT))
   parts.append(f'a{j}: repository(owner:{json.dumps(owner)},name:{json.dumps(name)}) {{ {audit_fields()} }}')
  try: data,failed=graph('query { '+' '.join(parts)+' }',partial=True)
  except Exception as e: data,failed={},{f'{k}{j}':str(e) for j in range(len(chunk)) for k in 'ra'}
  for j,repo in enumerate(chunk):
   ready[repo]=RuntimeError(failed[f'r{j}']) if f'r{j}' in failed else data[f'r{j}']['nodes']
   try:
    if f'a{j}' in failed: raise RuntimeError(failed[f'a{j}'])
    audits[repo]=main_branch_audit(repo,data[f'a{j}'])
   except Exception as e: audits[repo]={'branch':None,'failures':[],'error':str(e)}
 return ready,audits

def flatten_check(c):
 c['workflowName']=(((c.pop('checkSuite',None) or {}).get('workflowRun') or {}).get('workflow') or {}).get('name') or ''
 return c

def pull_request(n):
 """A GraphQL pull request shaped like `gh pr list --json` output."""
 author=n.get('author')
 threads=n.pop('reviewThreads')
 p=dict(n,repo=n.pop('repository')['nameWithOwner'],reviewDecision=n.get('reviewDecision') or '',
        author=author and {'login':author['login'],'is_bot':author.get('__typename')=='Bot'},
        reviewRequests=[r['requestedReviewer'] for r in n['reviewRequests']['nodes'] if r.get('requestedReviewer')],
        reviews=n['reviews']['nodes'],comments=n['comments']['nodes'],
        statusCheckRollup=[flatten_check(c) for c in (((n.get('statusCheckRollup') or {}).get('contexts') or {}).get('nodes') or [])],
        threads=threads['nodes'],discussionError=None)
 if threads['pageInfo']['hasNextPage']:
  try: p['threads']=discussion(p['repo'],p['number'])
  except Exception as e: p['discussionError']=str(e)
 return p

def load_details(seen,reload=False):
 """Load full details for pull requests that are new or changed since they were last loaded.
 Returns {node id: error} for the ones that failed; they keep their previous details, if any."""
 stale=list({n['id']:n for n in seen if reload or DETAILS.get(n['id'],(None,))[0]!=n}.values())
 def load(batch):
  nodes=graph('query { nodes(ids:'+json.dumps([n['id'] for n in batch])+') { ... on PullRequest { '+PR_FIELDS+' } } }')['nodes']
  return [(n,pull_request(node)) for n,node in zip(batch,nodes) if node]
 errors={}
 with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
  batches=[(batch,pool.submit(load,batch)) for batch in (stale[i:i+DETAIL_BATCH] for i in range(0,len(stale),DETAIL_BATCH))]
  for batch,future in batches:
   try:
    for n,p in future.result(): DETAILS[n['id']]=(n,p)
   except Exception as e:
    for n in batch: errors[n['id']]=str(e)
 return errors

def finish_prs(repo,login,prs,reviewer=False):
 prs=[dict(p) for p in prs]
 for p in prs:
  p['repo']=repo
  # Being requested again after reviewing means the author wants a re-review.
  if reviewer: p['rereview']=any((r.get('author') or {}).get('login')==login for r in p['reviews'])
  p['reviewLabels']=[REVIEW_LABELS.get(repo,{}).get((r.get('slug') or r.get('name') or '').split('/')[-1],r.get('name') or r.get('slug')) for r in p['reviewRequests'] if r.get('__typename')=='Team']
  p['checks']=[dict(c,category=check_state(c)) for c in p.pop('statusCheckRollup') or []]
  for c in p['checks']: c['retryJobId']=retry_job_id(repo,c)
  p['unresolved']=[t for t in p['threads'] if not t['isResolved']]
  for t in p['unresolved']:
   author=(t['comments']['nodes'][0].get('author') or {}) if t['comments']['nodes'] else {}
   login2=author.get('login','deleted')
   t['kind']='bugbot' if 'bugbot' in login2.lower() or login2.lower() in ('cursor','cursor[bot]') else 'bot' if author.get('__typename')=='Bot' else 'human'
  p['failed']=sum(c['category']=='failed' for c in p['checks'])
  p['advisory']=sum(c['category']=='advisory' for c in p['checks'])
  p['pending']=sum(c['category']=='pending' for c in p['checks'])
 return prs

def scheduled_run(repo,workflow):
 """Latest finished scheduled run of a workflow (REST, not GraphQL). Schedules only run on the default branch.
 A run being re-run isn't finished, so its failure gives way to the previous run until the retry ends."""
 runs=rest(f'repos/{repo}/actions/workflows/{workflow}/runs?event=schedule&status=completed&per_page=1').get('workflow_runs') or []
 if not runs: return None
 latest=runs[0]
 return {'workflow':workflow,'name':latest.get('name') or workflow,'failed':latest.get('conclusion') in ('failure','timed_out','startup_failure'),
         'branch':latest.get('head_branch'),'url':latest.get('html_url'),'updatedAt':latest.get('updated_at')}

def rate_limit_until():
 """When the paused dashboard should try again: GitHub's reset time, else an increasing backoff."""
 global BACKOFF
 BACKOFF+=1
 try:
  graphql=gh('api','rate_limit')['resources']['graphql']
  if graphql['remaining']==0 and graphql['reset']>time.time(): return graphql['reset']
 except Exception: pass
 return time.time()+min(3600,300*2**(BACKOFF-1))

def refresh(full=False):
 """full: a manual refresh, which also reloads every pull request's details."""
 global LAST_FULL, BACKOFF
 with LOCK:
  if CACHE['refreshing']: return
  CACHE['refreshing']=True
 RATE_LIMITED.clear()
 started=time.time()
 try:
  who=AUTHOR or '@me'
  viewer,mine,requested,deployments=poll(who)
  login=AUTHOR or viewer
  with LOCK: previous=CACHE['data']
  old={r['name']:r for r in (previous or {}).get('repositories',[])} if previous and previous['login']==login else {}
  reload=full
  full=full or not old or started-LAST_FULL>=SLOW_SECONDS
  repo_of=lambda n:n['repository']['nameWithOwner']
  # Search results can lag behind; the node fields are current.
  mine=[n for n in mine if n['state']=='OPEN']
  requested=[n for n in requested if n['state']=='OPEN' and not n['isDraft']]
  if REPOS: mine,requested=[n for n in mine if repo_of(n) in REPOS],[n for n in requested if repo_of(n) in REPOS]
  repos=REPOS or sorted({repo_of(n) for n in mine+requested})
  ready,audits=scan(repos,who) if full else ({},{})
  asked={n['id'] for n in requested}
  # The search can't exclude team review requests, so drop PRs already listed as requested.
  ready={repo:nodes if isinstance(nodes,Exception) else [n for n in nodes if n['state']=='OPEN' and not n['isDraft'] and n['id'] not in asked and (n.get('author') or {}).get('__typename')!='Bot'] for repo,nodes in ready.items()}
  seen=mine+requested+[n for nodes in ready.values() if isinstance(nodes,list) for n in nodes]
  failed=load_details(seen,reload)
  if full:
   ids={n['id'] for n in seen}
   for key in [key for key in DETAILS if key not in ids]: del DETAILS[key]
  repositories=[]
  for repo in repos:
   prev=old.get(repo,{})
   lists={key:[n for n in nodes if repo_of(n)==repo] for key,nodes in (('prs',mine),('reviews',requested))}
   errors=[]
   if isinstance(ready.get(repo),list): lists['ready']=ready[repo]
   if isinstance(ready.get(repo),Exception): errors.append(f'Ready for review: {ready[repo]}')
   missing=[failed[n['id']] for nodes in lists.values() for n in nodes if n['id'] not in DETAILS and n['id'] in failed]
   if missing: errors.append(f'{len(missing)} pull request(s) could not be loaded: {missing[0]}')
   shown={key:finish_prs(repo,login,[DETAILS[n['id']][1] for n in nodes if n['id'] in DETAILS],reviewer=key=='reviews') for key,nodes in lists.items()}
   if 'ready' not in shown: shown['ready']=[p for p in prev.get('ready',[]) if p.get('id') not in asked]
   deployed=[]
   for environment in WATCH_DEPLOYMENTS.get(repo,[]):
    status=deployments.get((repo,environment))
    if isinstance(status,Exception): status=next((d for d in prev.get('deployments',[]) if d['environment']==environment),None)
    if status: deployed.append(status)
   scheduled=[]
   for workflow in WATCH_SCHEDULED_WORKFLOWS.get(repo,[]):
    try: latest=scheduled_run(repo,workflow)
    except Exception: latest=next((s_ for s_ in prev.get('scheduledRuns',[]) if s_['workflow']==workflow),None)
    if latest: scheduled.append(latest)
   repositories.append(dict(prev,name=repo,**shown,mainAudit=audits.get(repo) or prev.get('mainAudit'),deployments=deployed,scheduledRuns=scheduled,error='; '.join(errors) or None,updatedAt=time.time()))
  with LOCK: CACHE.update(data={'login':login,'repositories':repositories,'updatedAt':time.time()},error=None)
  if full and not RATE_LIMITED.is_set(): LAST_FULL=started
 except Exception as e:
  with LOCK: CACHE['error']=str(e)
 finally:
  until=rate_limit_until() if RATE_LIMITED.is_set() else None
  if until is None: BACKOFF=0
  with LOCK: CACHE.update(refreshing=False,rateLimitedUntil=until)

def loop():
 while True:
  refresh()
  # While rate limited, wait for the reset instead of spending the shared budget on failing calls.
  with LOCK: until=CACHE.get('rateLimitedUntil') or 0
  time.sleep(max(INTERVAL,until-time.time()))
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  if self.headers.get('Host') not in (f'127.0.0.1:{PORT}',f'localhost:{PORT}'):
   self.send_error(403); return
  path=urlparse(self.path).path
  if path=='/api/status':
   with LOCK: body=json.dumps(CACHE).encode()
   content='application/json'
  else:
   assets=(ROOT/'dist').resolve()
   file=(assets/('index.html' if path=='/' else path.lstrip('/'))).resolve()
   if assets not in file.parents or not file.is_file():
    self.send_error(404,'Frontend unavailable; run pnpm install and pnpm build' if path=='/' else 'Not found'); return
   body=file.read_bytes()
   content=mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
  self.send_response(200); self.send_header('Content-Type',content+'; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data: https://avatars.githubusercontent.com; connect-src 'self'; frame-ancestors 'none'"); self.end_headers(); self.wfile.write(body)
 def do_POST(self):
  if self.path not in ('/api/refresh','/api/checks/retry','/api/pulls/merge') or self.headers.get('Origin') not in (f'http://127.0.0.1:{PORT}',f'http://localhost:{PORT}') or self.headers.get('Host') not in (f'127.0.0.1:{PORT}',f'localhost:{PORT}'):
   self.send_error(403);return
  if self.path in ('/api/checks/retry','/api/pulls/merge'):
   try:
    length=int(self.headers.get('Content-Length','0'))
    if not 0<length<=4096: raise ValueError('Invalid request size')
    payload=json.loads(self.rfile.read(length))
    if not isinstance(payload,dict): raise ValueError('Invalid request')
    if self.path=='/api/pulls/merge': merge_pull_request(payload.get('repo'),payload.get('number'))
    else: retry_check(payload.get('repo'),payload.get('number'),payload.get('jobId'))
   except (ValueError,UnicodeDecodeError) as e:
    self.send_json_error(400,str(e));return
   except Exception as e:
    self.send_json_error(502,str(e));return
  # A manual refresh also reloads the slow parts.
  threading.Thread(target=refresh,kwargs={'full':self.path=='/api/refresh'},daemon=True).start(); self.send_response(202);self.end_headers()
 def send_json_error(self,status,message):
  self.send_response(status);self.send_header('Content-Type','application/json');self.end_headers()
  self.wfile.write(json.dumps({'error':message}).encode())
 def log_message(self,*args): pass
if __name__=='__main__':
 configure()
 threading.Thread(target=loop,daemon=True).start()
 print(f'Dashboard listening at http://127.0.0.1:{PORT}',flush=True)
 ThreadingHTTPServer(('127.0.0.1',PORT),Handler).serve_forever()
