"""Freeze question-level and evidence-level labels before running any retrieval."""
import csv, json, hashlib
from pathlib import Path
p=Path(__file__).resolve().parent
base=p.parent/'rag-abc-reranker-20261220'
kb=p.parents[1]/'knowledge/index'
def sha(f): return hashlib.sha256(f.read_bytes()).hexdigest()
def read(f): return json.loads(f.read_text('utf-8-sig'))
d=kb/'versions'/read(kb/'current.json')['version']/'bm25_documents.json'
assert sha(d)=='8d01e7a2861b8191b035da2498c0ad3b77a769e03a19f9fa508dc9d224856e06'
assert sha(base/'cases.json')=='ab9680ee4617188b7bb2ce4f94d76088bf7faccc373582690d87a9c1e5184c25'
docs={i:x for i,x in enumerate(read(d),1)}
orig=read(base/'cases.json')
# One designated confusable negative for each active query.
foils={'SZ1':21,'SZ2':23,'REG':22,'GZ':21,'WIND':2,'RAIN':1,
       **{'NA'+str(i):k for i,k in enumerate([8,8,22,23,8,14,24,20],1)},
       **{f'{s}{i:02}':v for s in ('P','D') for i,v in enumerate([7,5,8,2,1,7,11,10,2,5,24,24,23,22,21],1)}}
new=[]
with (p/'pairs.tsv').open(encoding='utf8') as f:
    for i,line in enumerate(csv.DictReader(f,delimiter='\t'),1):
        gold=int(line['gold_no'])
        for yes,field in [(True,'positive'),(False,'negative')]:
            uid=f"H{'P' if yes else 'N'}{i:02}"
            extra={'city':line['city']} if line['city']!='-' else {}
            if gold in (16,18):extra.update(scene='recommend' if gold==16 else 'compare',overall_decision='适飞')
            payload=dict(task_type=line['task'],top_k=3,query=line[field],**extra)
            foils[uid]=int(line['distractor_no']) if yes else gold
            new.append(dict(id=uid,group='hard_'+field,payload=payload,expected=docs[gold]['knowledge_id'] if yes else None,
                            topic=line['topic'],missing='' if yes else line['missing']))
cases=orig+new
assert len(cases)==len(set(c['id'] for c in cases))==100
assert len(set(c['payload']['query'] for c in cases if c['payload'].get('query')))==len(foils)==94
for c in cases:
    if c['id'] not in foils:continue
    # Each target's chunk-1 contains the substantive instruction, unlike short supplemental notes.
    c['evidence']=[x['id'] for x in docs.values() if x['knowledge_id']==c['expected'] and x['chunk_index']==0]
    c['foil']=docs[foils[c['id']]]['id']
    assert len(c['evidence'])==int(bool(c['expected'])) and c['foil'] not in c['evidence']
for file,x in [('frozen.json',cases),('catalog.json',[{'no':i,'chunk':v['id'],'content':v['content']} for i,v in docs.items()])]:
    target=p/file
    buf=(json.dumps(x,ensure_ascii=False,indent=2)+'\n').encode('utf8')
    if target.exists(): assert target.read_bytes()==buf, 'Label set changed'
    else: target.write_bytes(buf)
    print(file,sha(target))
