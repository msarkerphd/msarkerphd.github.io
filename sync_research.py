#!/usr/bin/env python3
"""Build a public snapshot of scholarly metadata. No web scraping or private APIs."""
import json, os, re, shutil, sys, unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import quote, urlencode
from urllib.error import HTTPError

ORCID = '0000-0002-1541-7066'
# Optional: paste the URN from a public LinkedIn post's official Embed code.
# Example format only: 'urn:li:activity:1234567890123456789'
LINKEDIN_POSTS = []
ROOT = Path(__file__).resolve().parent
CACHE = ROOT / '.research-cache' / 'snapshot.json'
OUTPUT = ROOT / '_site'
BASELINE = json.loads((ROOT / 'research_baseline.json').read_text())
KEY = os.environ.get('OPENALEX_API_KEY', '').strip()

def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
def norm(text): return ''.join(c for c in unicodedata.normalize('NFKD', str(text)).casefold() if c.isalnum())
def doi_value(value):
    value = re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', '', str(value).strip(), flags=re.I).lower()
    return value if re.fullmatch(r'10\.\d{4,9}/\S+', value) else ''
def fetch(url, *, openalex=False, accept='application/json'):
    headers = {'Accept':accept,'User-Agent':'MamunSarkerResearchPortfolio/1.0 (https://msarkerphd.github.io)'}
    if openalex and KEY: headers['Authorization'] = 'Bearer '+KEY
    with urlopen(Request(url,headers=headers),timeout=15) as response:
        return json.load(response)
def count(value): return value if type(value) is int and value >= 0 else None

def fetch_metrics():
    a=fetch('https://api.openalex.org/authors/orcid:'+ORCID, openalex=True)
    ids=a.get('ids') or {}
    if ORCID not in [str(a.get('orcid','')).rsplit('/',1)[-1],str(ids.get('orcid','')).rsplit('/',1)[-1]]:
        raise ValueError('ORCID identity mismatch')
    name=norm(a.get('display_name',''))
    if 'sarker' not in name or not ('mamun' in name or name in ('msarker','sarkerm')):
        raise ValueError('Author name mismatch')
    url=a.get('id','')
    if not re.fullmatch(r'https://openalex\.org/A\d+',url): raise ValueError('Invalid author URL')
    stats=a.get('summary_stats') or {}
    values={'citations':count(a.get('cited_by_count')),'h_index':count(stats.get('h_index')),'i10_index':count(stats.get('i10_index'))}
    if all(v is None for v in values.values()): raise ValueError('No citation metrics returned')
    values.update(author_url=url,updated_at=now(),by_year=[{'year':x['year'],'count':x['cited_by_count']} for x in (a.get('counts_by_year') or []) if type(x.get('year')) is int and count(x.get('cited_by_count')) is not None])
    return values

def orcid_records():
    data=fetch('https://pub.orcid.org/v3.0/'+ORCID+'/works',accept='application/vnd.orcid+json')
    if not isinstance(data.get('group'),list): raise ValueError('Invalid ORCID works response')
    records={}
    for group in data['group']:
        for work in group.get('work-summary',[]):
            if work.get('type') not in ('journal-article','journal-issue','journal-editorial','journal-comment','review'): continue
            title=((work.get('title') or {}).get('title') or {}).get('value','')
            yr=(((work.get('publication-date') or {}).get('year') or {}).get('value') or '0')
            if not title: continue
            for item in (work.get('external-ids') or {}).get('external-id',[]):
                if item.get('external-id-type','').lower()!='doi' or item.get('external-id-relationship') not in (None,'self'): continue
                doi=doi_value(item.get('external-id-value',''))
                if doi: records.setdefault(doi,{'title':title,'year':int(yr) if str(yr).isdigit() else 0})
    return records

def crossref(doi, record):
    m=fetch('https://api.crossref.org/works/'+quote(doi,safe='/'))['message']
    titles=m.get('title') or []
    if m.get('type')!='journal-article' or not titles or norm(titles[0])!=norm(record['title']) or doi_value(m.get('DOI'))!=doi: return None
    authors=m.get('author') or []
    # Identity is anchored to the author's ORCID works record, then checked against Crossref byline.
    # Prefer the exact ORCID; otherwise accept Mamun Sarker / M. Sarker only if no conflicting ORCID.
    def is_owner(a):
        oid=str(a.get('ORCID') or '').rsplit('/',1)[-1]
        if oid: return oid==ORCID
        return norm(a.get('family',''))=='sarker' and norm(a.get('given','')) in ('mamun','m')
    if not any(is_owner(a) for a in authors): return None
    date=m.get('published') or m.get('published-print') or m.get('published-online') or {}
    parts=date.get('date-parts') or [[]]
    year=parts[0][0] if parts[0] else record['year']
    journal=(m.get('container-title') or [''])[0]
    if type(year) is not int or year<1900 or year>datetime.now(timezone.utc).year+1 or not journal: return None
    first=authors[0].get('family') or authors[0].get('name') or 'Authors'
    return {'title':titles[0],'year':year,'journal':journal,'authors':first+(' et al.' if len(authors)>1 else ''),'doi':doi}

def sync_publications(previous):
    records=orcid_records()
    titles={norm(p['title']):p['title'] for p in BASELINE}
    # Keep prior verified matches when a transient service error occurs. Refresh at most 12 new records each run.
    links=dict(previous.get('doi_links') or {})
    candidates={x['doi']:x for x in previous.get('discovered',[]) if x.get('doi') in records}
    pending=sorted(records.items(),key=lambda pair:pair[1]['year'],reverse=True)
    rejected=set(previous.get('unmatched_dois') or [])
    verified=set(links.values())|set(candidates)|rejected
    calls=0; errors=0
    for doi,r in pending:
        if doi in verified: continue
        if calls>=12: break
        calls+=1
        try: work=crossref(doi,r)
        except Exception as e:
            print('Crossref record not updated:',type(e).__name__);errors+=1;continue
        if not work:
            rejected.add(doi);continue
        if norm(work['title']) in titles: links[titles[norm(work['title'])]]=doi
        elif work['year']>=2026: candidates[doi]=work
    # Remove duplicates against the curated list, including DOI matches. Only unreviewed 2026+ records shown.
    seen=set(); result=[]
    for w in sorted(candidates.values(),key=lambda w:(-w['year'],w['title'])):
        k=norm(w['title'])
        if k in titles or k in seen or w['doi'] in links.values(): continue
        seen.add(k);result.append(w)
    result_dict={'doi_links':links,'discovered':result,'unmatched_dois':sorted(rejected)}
    # An empty ORCID response is valid, but don't imply a successful Crossref refresh if every request failed.
    if calls and errors==calls:
        raise RuntimeError('Crossref requests unavailable')
    result_dict['publications_updated_at']=now()
    return result_dict

def build(snapshot):
    OUTPUT.mkdir(exist_ok=True)
    # Only deploy the site and intended public assets; not original private CVs, ZIPs, or repository metadata.
    html=(ROOT/'index.html').read_text()
    payload=json.dumps(snapshot,ensure_ascii=True,separators=(',',':')).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    html,n=re.subn(r'(<script id="research-data" type="application/json">).*?(</script>)',lambda m:m[1]+payload+m[2],html,flags=re.S)
    if n!=1: raise ValueError('Research data element not found or repeated')
    logos={}
    for key in ('unl','nstu','aiub','du'):
        for ext in ('png','svg','webp'):
            candidate=ROOT/f'institution-{key}.{ext}'
            if candidate.is_file():
                shutil.copy2(candidate, OUTPUT/candidate.name)
                logos[key]=candidate.name
                break
    html=re.sub(r'(<script id="institution-logo-data" type="application/json">).*?(</script>)',lambda m:m[1]+json.dumps(logos,separators=(',',':'))+m[2],html,flags=re.S)
    (OUTPUT/'index.html').write_text(html)
    for name in ['profile.jpg','academic-cv.pdf','industry-resume.pdf','porous-carbon.png','topology.png','magnetic-dots.png','nanoelectronics.png']:
        if (ROOT/name).is_file(): shutil.copy2(ROOT/name,OUTPUT/name)
    if (ROOT/'figures').is_dir(): shutil.copytree(ROOT/'figures',OUTPUT/'figures',dirs_exist_ok=True)
    # Public gallery assets only.
    for file in ROOT.iterdir():
        if file.is_file() and (file.name == 'gallery.json' or re.fullmatch(r'gallery-[a-z0-9-]+\.(jpg|jpeg|png|webp)', file.name, re.I)):
            shutil.copy2(file, OUTPUT/file.name)
    (OUTPUT/'.nojekyll').touch()

def main():
    try: snapshot=json.loads(CACHE.read_text())
    except (FileNotFoundError, ValueError): snapshot={}
    if '--offline' not in sys.argv:
        try: snapshot['metrics']=fetch_metrics()
        except Exception as e: print('OpenAlex unavailable; keeping last successful snapshot:',type(e).__name__)
        try: snapshot.update(sync_publications(snapshot))
        except Exception as e: print('Publication discovery unavailable; retaining prior records:',type(e).__name__)
    snapshot['linkedin_posts']=[x for x in LINKEDIN_POSTS if re.fullmatch(r'urn:li:(activity|share|ugcPost):\d+',x)]
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps(snapshot,ensure_ascii=False,indent=2)+'\n')
    build(snapshot)
    print('Site generated. OpenAlex metrics present:',bool(snapshot.get('metrics')),'additional records:',len(snapshot.get('discovered',[])))
if __name__=='__main__': main()
