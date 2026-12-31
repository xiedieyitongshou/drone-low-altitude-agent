"""Report source-document and passage metrics without re-ranking or accessing a model."""
import csv,json,math,statistics,re
from pathlib import Path
root=Path('evals/rag/business250')
def load(name):return json.loads((root/name).read_bytes())
def read(name):
    with (root/name).open(encoding="utf-8-sig") as f:return list(csv.DictReader(f))
def write(name,rows):
    with (root/name).open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=rows[0],lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
def docs(keys):return {k.split("::")[0] for k in keys}
def hits(row):
    return list(filter(None,row.split('|')))
gold={x['id']:dict(id=x['id'],kind=x['kind'],question=x['question'],targets=hits(x['targets'])) for x in read('../scale150/details.csv') if x["n"]=="167" and x['kind']!='new'}
assert len(gold)==150
for x in load("gold.json"):gold[x["id"]]=x
assert len(gold)==250
chunks=load('chunks.json')
sources={x["id"]:x["title"] for x in read("sources.csv")}
def compute(rows):
    out=[]
    for r in rows:
        key=r["id"]
        x=gold[key]
        t=set(x['targets'])
        def ok(seq):
            return bool(t.intersection(seq)) if key.startswith('biz-') else bool(t) and t.issubset(seq)
        local=r['local']
        assert len(local)<=3
        # Historical multi-evidence questions use AND. New anchors within a document use OR.
        out.append(dict(id=key,kind=x['kind'],question=x['question'],positive=bool(t),
            lang=('zh' if any(re.search('[一-龥]',chunks[k]) for k in t) else 'en') if t and key.startswith('biz-') else '',
            targets='|'.join(sorted(t)),local='|'.join(local),
            top_title=sources.get(local[0].split('::')[0],'') if local else '',
            doc1=bool(docs(local[:1])&docs(t)),doc3=bool(docs(local)&docs(t)),
            hit1=bool(t.intersection(local[:1])),hit3=ok(local),any3=bool(t.intersection(local)),
            rr=next((1/i for i,k in enumerate(local,1) if k in t),0),
            union=ok(r["bm25"]+r["vector"]),hybrid=ok(r["hybrid"]),
            has_hits=bool(local),ms=r['ms']))
    return out
def summarize(label,rows):
    pos=[r for r in rows if r['positive']]
    neg=[r for r in rows if not r['positive']]
    times=sorted(r['ms'] for r in rows)
    return dict(group=label,n=len(rows),pos=len(pos),neg=len(neg),
        **{k:sum(r[k] for r in pos) for k in ['doc1','doc3','hit1','hit3','any3','union','hybrid']},
        mrr3=round(statistics.mean(r['rr'] for r in pos),4),neg_with_hits=sum(r['has_hits'] for r in neg),
        mean_ms=round(statistics.mean(times)),p95_ms=round(times[math.ceil(.95*len(times))-1]))
def log(name):
    lines=(root/name).read_text(encoding='utf8').splitlines()
    assert any("1 passed" in s for s in lines)
    print(next(l for l in lines if l.startswith("INDEX ")))
    return compute([json.loads(s[4:]) for s in lines if s.startswith('ROW ') and json.loads(s[4:])['id'] in gold])
base=log('../scale150/167.log')
allrows=log('experiment.log')
assert len(allrows)==len(gold) and [r['id'] for r in allrows]==list(gold)
old=allrows[:150]
new=allrows[150:]
groups={'S4':base,'S5_original':old,'S5_new':new,'S5_all':allrows,'S5_text':[r for r in allrows if r['question']]}
for kind in ['expanded+','single','multi','guide','aaib','pilot']:
    groups[kind]=[r for r in allrows if r['kind']==kind]
for lang in ['zh','en']:
    groups['guide_'+lang]=[r for r in new if r['kind']=='guide' and r['lang']==lang]
    groups['new_'+lang]=[r for r in new if r['lang']==lang]
summary=[summarize(label,rows) for label,rows in groups.items()]
write('summary.csv',summary)
write('details.csv',allrows)
write('changes.csv',[dict(**r,previous=b['local'],prior_hit3=b['hit3']) for b,r in zip(base,old,strict=True) if b['local']!=r['local']])
write('questions250.csv',[{k:r[k] for k in ('id','kind','question','positive','targets')} for r in allrows])
write('failures.csv',[dict(**r,stage='recall' if not r['union'] else 'fusion' if not r['hybrid'] else 'post_fusion') for r in allrows if r['positive'] and not r['hit3']])
