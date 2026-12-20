"""Run only inside the isolated benchmark container. No API calls or shared-index writes."""
import hashlib, json, math, os, platform, shutil, statistics, sys, tempfile, time
from pathlib import Path
from datetime import datetime, timezone
from functools import partial
from collections import Counter
from unittest.mock import patch

clock = time.perf_counter
def ms(t): return round(1000*(clock()-t), 5)
def digest(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def dump(p, obj): Path(p).write_text(json.dumps(obj, ensure_ascii=False,indent=2),encoding='utf8')
def read(p): return json.loads(Path(p).read_text(encoding='utf-8-sig'))

kind, n = sys.argv[1], int(sys.argv[2])
assert kind in {'bind','tmpfs'} and n>0
work=tempfile.TemporaryDirectory(prefix='bench-',dir='/out' if kind=='bind' else '/tmp')
os.chdir(work.name)
assert Path.cwd().parent in [Path('/out'),Path('/tmp')]
started=datetime.now(timezone.utc).isoformat()
from app.schemas.advice import KnowledgeRetrievalRequest
from app.services import knowledge_index_versions as versions, knowledge_retrievers as kr, advice_retriever as ar
from app.services.knowledge_runtime_control import read_control
from app.services.knowledge_reranker import is_llm_enabled
from app.services.embedding_knowledge_store import LocalEmbeddingKnowledgeStore
from app.services.rag_fallback import load_rag_confidence_threshold
from app.services.vector_knowledge_store import get_default_knowledge_path
assert not is_llm_enabled()
assert load_rag_confidence_threshold()==0.2
root=versions.default_index_root()
assert root.resolve()==Path.cwd()/'data/knowledge/index'
root.mkdir(parents=True)
assert not any(root.iterdir())
published=versions.current_snapshot(Path('/published/index'))
assert published.version=='static-c46bf0615c5b4b54877301f88e06a66c'
versions.validate_bundle(published)
control=read_control(published.root)
assert not control['paused'] and not control['documents']
corpus_hash=digest(published.source)
assert corpus_hash=='7b317dcb629d2389192eb7042a944efbbc91543d9a6b64432248222af26d91fa'
assert corpus_hash==digest('/published/advice_rules.json')
cases=read('/bench/cases.json')
assert digest('/bench/cases.json')=='ab9680ee4617188b7bb2ce4f94d76088bf7faccc373582690d87a9c1e5184c25'
items=read(published.source)['items']
assert {c['expected'] for c in cases if c['expected']}=={x['id'] for x in items}
requests={c['id']:KnowledgeRetrievalRequest.model_validate(c['payload']) for c in cases}
assert all(r.top_k==3 for r in requests.values())
model_hashes={f:digest('/model/'+f) for f in ('model.safetensors','tokenizer.json','config.json','vocab.txt','tokenizer_config.json','special_tokens_map.json')}
assert model_hashes['model.safetensors']=='354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026'
assert model_hashes['tokenizer.json']=='48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26'
assert model_hashes['config.json']=='3853a7979202c348751b753e36f579c41d8da7d36af617d3d907e1fc9b441f2a'
t=clock()
import torch, transformers
from transformers import AutoModel, AutoTokenizer
torch.set_num_threads(2)
torch.set_num_interop_threads(1)
import_ms=ms(t)
t=clock()
tok=AutoTokenizer.from_pretrained('/model',local_files_only=True,trust_remote_code=False)
net=AutoModel.from_pretrained('/model',local_files_only=True,trust_remote_code=False,use_safetensors=True).eval()
load_ms=ms(t)
assert net.config.hidden_size==512 and str(next(net.parameters()).device)=='cpu'
instruction='为这个句子生成表示以用于检索相关文章：'
class BGE:
    name='transformers-cpu'
    model='BAAI/bge-small-zh-v1.5'
    dimension=512
    def __init__(self, is_query):
        self.is_query=is_query
        self.timings=[]
        self.count=0
        self.max_length=0
    @torch.inference_mode()
    def embed_texts(self,texts):
        tick=clock()
        vectors=[]
        for i in range(0,len(texts),8):
            inputs=tok([(instruction if self.is_query else '')+x for x in texts[i:i+8]],
                       padding=True,truncation=False,return_tensors='pt')
            length=inputs['input_ids'].shape[1]
            self.max_length=max(self.max_length,length)
            assert length<=512
            output=net(**inputs).last_hidden_state[:,0]
            norm=torch.nn.functional.normalize(output,p=2,dim=1)
            assert torch.isfinite(norm).all() and norm.shape[1]==512
            vectors.extend(norm.tolist())
        self.timings.append(ms(tick))
        self.count+=len(vectors)
        return vectors

docs=BGE(False)
queries=BGE(True)
source=root.parent/'advice_rules.json'
shutil.copyfile(published.source,source)
assert get_default_knowledge_path().resolve()==source.resolve()
s=versions.prepare_snapshot(root,source=source,origin='static')
for f in ('bm25_index.pkl','bm25_documents.json','documents.json','tfidf_vectorizer.pkl','tfidf_matrix.pkl'):
    shutil.copyfile(published.directory/f,s.directory/f)
store=versions.bind_store(LocalEmbeddingKnowledgeStore(provider=docs,knowledge_path=s.source,index_dir=s.directory),s)
t=clock()
size=store._build_index()
build_ms=ms(t)
assert size==docs.count==24
assert digest(store.documents_path)==digest(published.directory/'bm25_documents.json')
assert digest(store.index_path)!=digest(published.directory/'embedding_index.pkl')
doc_vectors=store._load_index().embeddings
assert all(len(v)==512 and abs(math.sqrt(sum(x*x for x in v))-1)<1e-5 for v in doc_vectors)
versions.complete_snapshot(s)
versions.validate_bundle(s)
versions.publish_snapshot(s)
assert versions.ensure_default_snapshot().version==s.version
assert digest(s.source)==corpus_hash
print(kind, 'snapshot validated',len(items),size, 'torch/transformers import, model load, embedding index build (ms)',import_ms,load_ms,build_ms)
original_factory=ar.create_default_knowledge_retriever
modes=['bm25','embedding','hybrid']
def describe(x):
    return dict(id=x.id,chunk=x.metadata['chunk_id'],score=x.score,
                via=x.metadata.get('retrievers',[x.metadata['retriever']]),
                **{k:x.metadata[k] for k in ('bm25_score','embedding_score','metadata_boost','relevance_method') if k in x.metadata})
class Capture:
    def __init__(self,base): self.base,self.name,self.raw=base,base.name,[]
    def retrieve(self,query,**kw):
        hits=self.base.retrieve(query,**kw)
        self.raw.append([describe(x) for x in hits])
        return hits
def rank(hits,expected):
    return next((i for i,h in enumerate(hits,1) if h['id']==expected),None)

def run(c,mode,detail):
    os.environ['KNOWLEDGE_RETRIEVER']=mode
    count=queries.count
    rec=[]
    def capture():
        obj=Capture(original_factory())
        rec.append(obj)
        return obj
    if detail: ar.create_default_knowledge_retriever=capture
    try:
        tick=clock()
        r=ar.retrieve_knowledge_by_request(requests[c['id']])
        cost=ms(tick)
    finally:
        ar.create_default_knowledge_retriever=original_factory
    a=r.retrieval_metadata
    assert r.retrieval_status in ['success','rewritten_success','fallback'], (c,mode,a)
    assert a['retriever']==mode and a['index_version']==s.version
    assert queries.count-count==(len(a['attempts']) if mode!='bm25' else 0)
    assert all(t['llm_review_status'] in ['disabled','not_needed'] for t in a['attempts'])
    hits=[describe(h) for h in r.snippets]
    signature=(r.retrieval_status,[(h['chunk'],h['score']) for h in hits],len(a['attempts']))
    if not detail:
        return signature, cost, sum(queries.timings[count:]) if mode!='bm25' else 0
    raw=rec[0].raw
    expect=c['expected']
    assert len(raw)==len(a['attempts'])
    attempts=[]
    for batch,att in zip(raw,a['attempts']):
        rejected=[z for z in att['rejected_candidates'] if expect and z['id'].split('::')[0]==expect]
        attempts.append(dict(query=att['query'],rank=rank(batch,expect),candidates=batch,review=att['llm_review_status'],
                             target_rejected=rejected,accepted=att['result_count']))
    return signature,dict(status=r.retrieval_status,first_rank=attempts[0]['rank'],final_rank=rank(hits,expect),
                           returned=hits,attempts=attempts,advice_ids=[v.id for v in r.advice])
def stats(v):
    if not v: return {}
    return {'n':len(v),'mean':round(statistics.mean(v),3),'median':round(statistics.median(v),3),
            'p95':round(sorted(v)[math.ceil(.95*len(v))-1],3),'max':round(max(v),3)}
def metrics(rs):
    a=[r for r in rs if r['expected']]
    b=[r for r in rs if not r['expected']]
    out={'answerable':len(a),'unanswerable':len(b)}
    for key in ('first_rank','final_rank'):
        out[key]={f'top{k}':sum(0<(r[key] or 999)<=k for r in a) for k in [1,3,10]}
        out[key]['mrr3']=round(sum(1/r[key] if r[key] and r[key]<=3 else 0 for r in a)/len(a),5) if a else None
    out['fallback_negative']=sum(not r['returned'] and r['status']=='fallback' for r in b)
    out['fallback_positive']=sum(not r['returned'] for r in a)
    out['positive_miss_nonempty']=sum(bool(r['returned']) and not r['final_rank'] for r in a)
    out['first3_lost']=sum(0<(r['first_rank'] or 999)<=3 and not r['final_rank'] for r in a)
    out['first3_recovered']=sum((r['first_rank'] or 999)>3 and bool(r['final_rank']) for r in a)
    out['rewrite']=sum(len(r['attempts'])==2 for r in rs)
    return out

info=dict(started=started,storage=kind,model=docs.model,files=model_hashes,torch=torch.__version__,
          transformers=transformers.__version__,python=platform.python_version(),device='cpu',threads=torch.get_num_threads(),
          cpu_model=next((l.split(':')[-1].strip() for l in Path('/proc/cpuinfo').read_text().splitlines() if l.startswith('model name')),None),
          cpu_max=Path('/sys/fs/cgroup/cpu.max').read_text().strip() if Path('/sys/fs/cgroup/cpu.max').exists() else None,
          corpus_sha256=corpus_hash,source_version=published.version,documents=len(items),chunks=size,
          chunk_sha256=digest(store.documents_path),cases_sha256=digest('/bench/cases.json'),script_sha256=digest(__file__),
          doc_max_tokens=docs.max_length,dimension=docs.dimension,query_prefix=instruction,import_ms=import_ms,load_ms=load_ms,
          build_ms=build_ms,doc_inference_ms=sum(docs.timings),timed_rounds=n,threshold=load_rag_confidence_threshold(),
          offline=True,query_cache=False,llm_review=False,parameters=sum(p.numel() for p in net.parameters()))
groups=[*dict.fromkeys(c['group'] for c in cases),'questions','negative','all']
def member(group,r):
    return group=='all' or r['group']==group or (group=='questions' and r['group']!='business' and r['expected'] is not None) or (group=='negative' and not r['expected'])
references={}
rows=[]
samples=[]
summary={}
with patch.object(kr,'LocalEmbeddingKnowledgeStore',partial(LocalEmbeddingKnowledgeStore,provider=queries)):
    for mode in modes:
        os.environ['KNOWLEDGE_RETRIEVER']=mode
        ret=original_factory()
        if mode=='hybrid':
            info['weights']=[ret.bm25_weight,ret.embedding_weight,ret.metadata_weight]
            info['hybrid_min']=ret.embedding_store.min_score
            assert ret.embedding_store.provider is queries and info['weights']==[.45,.45,.1] and info['hybrid_min']==0
        elif mode=='embedding':
            info['embedding_min']=ret.store.min_score
            assert ret.store.provider is queries and info['embedding_min']==.25
        for c in cases:
            references[(mode,c['id'])],detail=run(c,mode,True)
            rows.append(dict(**c,mode=mode,**detail))
        summary[mode]={g:metrics([r for r in rows if r['mode']==mode and member(g,r)]) for g in groups}
        print(mode,summary[mode]['questions'], 'correct fallback', summary[mode]['negative']['fallback_negative'], 'business',summary[mode]['business']['final_rank'])
    dump('/out/'+kind+'-cases.json',rows)
    warm=queries.count
    for turn in range(n):
        for idx in range(len(cases)):
            c=cases[(idx+turn*7)%len(cases)]
            rot=(turn+idx)%3
            for mode in modes[rot:]+modes[:rot]:
                sig,cost,enc=run(c,mode,False)
                assert references[(mode,c['id'])]==sig,(c,mode,turn,sig)
                samples.append(dict(id=c['id'],group=c['group'],expected=c['expected'],mode=mode,round=turn+1,
                                    ms=cost,encoder_ms=round(enc,5),attempts=sig[-1]))
        print('timed round',turn+1,len(samples))
    info['timed_query_encodes']=queries.count-warm
    info['query_max_tokens']=queries.max_length
    assert queries.count==len(queries.timings)
    assert info['timed_query_encodes']==sum(r['attempts'] for r in samples if r['mode']!='bm25')
    for mode in modes:
        for g in groups:
            chosen=[r for r in samples if r['mode']==mode and member(g,r)]
            summary[mode][g]['latency_ms']=stats([r['ms'] for r in chosen])
            summary[mode][g]['encoder_per_request_ms']=stats([r['encoder_ms'] for r in chosen])
        print('latency',mode,summary[mode]['all']['latency_ms'])
info['per_encoding_ms']=stats(queries.timings[warm:])
info['finished']=datetime.now(timezone.utc).isoformat()
assert versions.current_snapshot(root).version==s.version
assert versions.current_snapshot(published.root).version==published.version
versions.validate_bundle(published)
dump('/out/'+kind+'-timings.json',samples)
dump('/out/'+kind+'-summary.json',dict(info=info,metrics=summary))
os.chdir('/app')
work.cleanup()
