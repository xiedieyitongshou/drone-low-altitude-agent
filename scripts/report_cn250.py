from pathlib import Path
import csv,json,math,statistics
root=Path("evals/rag/cn250")
def read(f):
    with (root/f).open(encoding="utf-8-sig") as h:return list(csv.DictReader(h))
def write(f,rows):
    with (root/f).open("w",encoding="utf-8-sig",newline="") as h:
        w=csv.DictWriter(h,fieldnames=rows[0],lineterminator="\n")
        w.writeheader();w.writerows(rows)
labels=read("labels.csv")
assert [(m['id'],m['question'],m['targets'])for m in labels]==[(m['id'],m['question'],m['targets'])for m in read('../business250/questions250.csv')]
def docs(keys):return {v.split('::')[0] for v in keys}
def analyze(group,log):
    lines=(root/log).read_text(encoding='utf8').splitlines()
    assert any('1 passed' in l for l in lines)
    index=next(json.loads(l[6:]) for l in lines if l.startswith("INDEX "))
    print(group,index)
    rows=[json.loads(l[4:])for l in lines if l.startswith("ROW ")]
    assert len(rows)==250
    out=[]
    for r,m in zip(rows,labels,strict=True):
        assert r['id']==m['id']
        target=m['targets'] if group=='S5' else m['cn_targets']
        t=set(filter(None,target.split('|')))
        def match(x):
            return bool(t.intersection(x)) if m['id'].startswith('biz-') else bool(t) and t.issubset(x)
        hits=r['local']
        assert len(hits)<=3
        out.append(dict(group=group,id=m['id'],kind=m['kind'],question=m['question'],status=m['status'],
            target=target,local='|'.join(hits),doc1=bool(docs(t)&docs(hits[:1])),doc3=bool(docs(t)&docs(hits)),
            first=bool(t.intersection(hits[:1])),complete=match(hits),
            any3=bool(t.intersection(hits)),union=match(r['bm25']+r['vector']),hybrid=match(r["hybrid"]),ms=r["ms"]))
    return out
def summary(g,label,rows):
    times=sorted(r['ms'] for r in rows)
    pos=[r for r in rows if r['target']]
    neg=[r for r in rows if r['status']=='negative']
    missing=[r for r in rows if not r['target'] and r['status']!='negative']
    return dict(group=g,scope=label,n=len(rows),scorable_positive=len(pos),negative=len(neg),unmapped=len(missing),
        **{k:sum(r[k] for r in pos) for k in ('doc1','doc3','first','complete','any3','union','hybrid')},
        neg_candidates=sum(bool(r['local']) for r in neg),
        unmapped_candidates=sum(bool(r['local']) for r in missing),
        mean_ms=round(statistics.mean(times)),p95_ms=round(times[math.ceil(len(times)*.95)-1]))
records=[];report=[];res={}
for g,path in [('S5','../business250/experiment.log'),('S6','S6.log'),('S7','S7.log')]:
    if not (root/path).exists() or '1 passed' not in (root/path).read_text(encoding='utf8'):break
    r=res[g]=analyze(g,path)
    records+=r
    groups={'all':r,'legacy150':r[:150],'legacy_text':[x for x in r[:150] if x['question']],
        'fixed134':[x for x in r if x['status'] in ('original','mapped')],
        'fixed_text':[x for x in r if x['status'] in ('original','mapped') and x['question']],
        'guide25':[x for x in r if x['status']=='mapped'],'guide_unconfirmed':r[150+0:190],
        'old_cases':r[190:230],'negative20':r[230:]}
    groups['guide_unconfirmed']=[x for x in r if x['status']=='unconfirmed_guide']
    for k in ('expanded+','single','multi'):groups[k]=[x for x in r if x['kind']==k]
    report.extend(summary(g,k,v) for k,v in groups.items())
write('summary.csv',report);write('details.csv',records)
if 'S7' in res:
    changes=[]
    for a,b in zip(res['S6'],res['S7'],strict=True):
        if a['local']==b['local']:continue
        changes.append(dict(id=a['id'],question=a['question'],status=a['status'],targets=a['target'],
            S6=a['local'],S7=b['local'],before=a['complete'],after=b['complete']))
    write('changes.csv',changes)
