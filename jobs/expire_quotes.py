#!/usr/bin/env python3
"""London quotes -> Closed Lost once a calendar month past effective date. Dry run unless --apply.

No effective date on the deal: a month after it was quoted instead.
Either way the quote must itself be over a month old, and putting a deal back to
Quoted restarts its month. Only London deals on stage QUOTED are touched.
Atlas still moves a Closed Lost deal to Closed Won if it binds.
Output is counts only (runs in a public repo). Set LEDGER_DIR to keep before-states.
"""
import json,urllib.request,urllib.parse,urllib.error,os,sys,time,datetime as D
HERE=os.path.dirname(os.path.abspath(__file__))
LED=os.environ.get('LEDGER_DIR')
TOK=os.environ.get('TWENTY_TOKEN') or open(os.path.expanduser('~/.twenty_mirror_token')).read().strip()
H=os.environ.get('TWENTY_BASE','https://insurance.crm.corgiinsure.com').rstrip('/')+'/rest/';L='7f2f3692-04aa-4eec-8d16-7cce0ff6cbf2'
CAP=150
def http(path,method='GET',body=None):
  for k in range(10):
    try:
      r=urllib.request.Request(H+path,json.dumps(body).encode() if body is not None else None,{'Authorization':'Bearer '+TOK,'Content-Type':'application/json','User-Agent':'Mozilla/5.0'},method=method)
      return json.load(urllib.request.urlopen(r,timeout=60))
    except urllib.error.HTTPError as e:
      if e.code not in(429,502,503,504): raise RuntimeError(f'HTTP {e.code}')
    except (urllib.error.URLError,OSError): pass
    time.sleep(min(60,5*(k+1)))
  raise RuntimeError('gave up after retries')
def pages(obj,flt,lim):
  cur=None
  while 1:
    d=http(f'{obj}?limit={lim}&depth=0&filter={urllib.parse.quote(flt)}'+(f'&starting_after={cur}' if cur else ''))
    yield from d['data'][obj]
    if not d['pageInfo']['hasNextPage']: return
    cur=d['pageInfo']['endCursor']
P=lambda s:D.datetime.fromisoformat(s[:19])
def month_ago(n):
  y,m=(n.year,n.month-1) if n.month>1 else (n.year-1,12)
  import calendar
  return n.replace(year=y,month=m,day=min(n.day,calendar.monthrange(y,m)[1]))
def main():
  if '--undo' in sys.argv:
    led=json.load(open(sys.argv[sys.argv.index('--undo')+1]));n=0
    for x in led:
      c=http('opportunities/%s?depth=0'%x['id'])['data']['opportunity']
      if c['stage']=='CLOSED_LOST': http('opportunities/'+x['id'],'PATCH',{'stage':'QUOTED'});n+=1
    print('undone',n);return
  now=D.datetime.utcnow();cut=month_ago(now)
  opps=list(pages('opportunities',f'and(teamId[eq]:{L},stage[eq]:QUOTED)',60))
  cand=[o for o in opps if P(o['createdAt'])+D.timedelta(hours=o.get('hoursToQuote') or 0)<cut]
  last={}
  ids=[o['id'] for o in cand]
  for i in range(0,len(ids),60):
    for a in pages('timelineActivities','and(targetOpportunityId[in]:[%s],happensAt[gte]:"%sZ")'%(','.join(ids[i:i+60]),cut.strftime('%Y-%m-%dT%H:%M:%S')),200):
      s=((a.get('properties') or {}).get('diff') or {}).get('stage')
      if isinstance(s,dict) and s.get('after')=='QUOTED': last[a['targetOpportunityId']]=1
  old=[o for o in cand if o['id'] not in last]
  eff=lambda o:(o.get('policyEffectiveDate') or '')[:10]
  cutday=cut.strftime('%Y-%m-%d')
  go=[o for o in old if not eff(o) or eff(o)<cutday]
  held=len(old)-len(go)
  stamp=now.strftime('%Y-%m-%dT%H%M%SZ')
  print(stamp,f'quoted={len(opps)} older_than_{cut:%Y-%m-%d}={len(old)} held_effective_under_a_month_past={held} to_move={len(go)} premium=${sum((o["amount"]["amountMicros"] or 0)/1e6 for o in go):,.0f}')
  if os.environ.get('GITHUB_ACTIONS'): print(f'::notice::quoted={len(opps)} to_move={len(go)} held={held}')
  if '--check-write' in sys.argv:  # no-change write: proves the key can edit deals
    d=next(pages('opportunities',f'and(teamId[eq]:{L},stage[eq]:CLOSED_LOST)',1))
    http('opportunities/'+d['id'],'PATCH',{'stage':'CLOSED_LOST'});print('::notice::write check ok')
  if '--apply' not in sys.argv: return
  if '--limit' in sys.argv: go=go[:int(sys.argv[sys.argv.index('--limit')+1])]
  if len(go)>CAP and '--force' not in sys.argv: sys.exit('STOPPED: %d deals is over the cap of %d, nothing moved'%(len(go),CAP))
  if not go: return
  
  if LED: json.dump(go,open(f'{LED}/{stamp}.json','w'))
  ok=0;skip=0
  for o in go:
    c=http('opportunities/%s?depth=0'%o['id'])['data']['opportunity']
    if c['stage']!='QUOTED' or c['teamId']!=L: skip+=1;continue
    http('opportunities/'+o['id'],'PATCH',{'stage':'CLOSED_LOST'});ok+=1
  print(stamp,'moved',ok,'skipped',skip)
main()
