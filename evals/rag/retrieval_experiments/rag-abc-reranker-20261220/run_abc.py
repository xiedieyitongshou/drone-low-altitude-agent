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

def stats(v):
    if not v: return {}
    return {'n':len(v),'mean':round(statistics.mean(v),3),'median':round(statistics.median(v),3),
            'p95':round(sorted(v)[math.ceil(.95*len(v))-1],3),'max':round(max(v),3)}
info=dict(started=started,storage=kind,model=docs.model,files=model_hashes,torch=torch.__version__,
          transformers=transformers.__version__,python=platform.python_version(),device='cpu',threads=torch.get_num_threads(),
          cpu_model=next((l.split(':')[-1].strip() for l in Path('/proc/cpuinfo').read_text().splitlines() if l.startswith('model name')),None),
          cpu_max=Path('/sys/fs/cgroup/cpu.max').read_text().strip() if Path('/sys/fs/cgroup/cpu.max').exists() else None,
          corpus_sha256=corpus_hash,source_version=published.version,documents=len(items),chunks=size,
          chunk_sha256=digest(store.documents_path),cases_sha256=digest('/bench/cases.json'),script_sha256=digest(__file__),
          doc_max_tokens=docs.max_length,dimension=docs.dimension,query_prefix=instruction,import_ms=import_ms,load_ms=load_ms,
          build_ms=build_ms,doc_inference_ms=sum(docs.timings),timed_rounds=n,threshold=load_rag_confidence_threshold(),
          offline=True,query_cache=False,llm_review=False,parameters=sum(p.numel() for p in net.parameters()))
import importlib.util, types
from unittest.mock import patch
from pathlib import Path
import time, sys, hashlib
def load_ranker():
    assert hashlib.sha256(Path('/opinion/app/services/semantic_models.py').read_bytes()).hexdigest()=='90aef6200580698ad855429f46e2b7926a75c2ebdd1c1eeda26045214918ac15'
    cfg=types.SimpleNamespace(semantic_cache_path=None,semantic_cpu_threads=2)
    spec=importlib.util.spec_from_file_location('opinion_models','/opinion/app/services/semantic_models.py')
    mod=importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules,{'app.core.config':types.SimpleNamespace(settings=cfg)}):
        spec.loader.exec_module(mod)
    obj=mod.LocalSemanticModels(Path('/models'),device='cpu')
    obj._load('reranker')
    assert obj._reranker.get_providers()==['CPUExecutionProvider']
    return obj

import re
from app.services import knowledge_reranker as rr
assert digest('/previous.json')=='52c0eec853f084119081d4f28eec4b3872b44edf01d09767e26bb846f3ec7c06'
prior={(r['mode'],r['id']):r for r in read('/previous.json')}
files=['onnx/model_quantized.onnx','sentencepiece.bpe.model','config.json','tokenizer_config.json','special_tokens_map.json','quantize_config.json']
hashes={f:digest('/models/reranker/'+f) for f in files}
assert hashes['onnx/model_quantized.onnx']=='dd98f3e67837d23210a6b7550c08cced4f61845b940ac45be3565840a10f3244'
assert hashes['sentencepiece.bpe.model']=='cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865'
assert read('/models/reranker/config.json')['_name_or_path']=='BAAI/bge-reranker-base'
t=clock()
reranker=load_ranker()
import onnxruntime as ort
main_threshold=0.50
grid=[0.0,0.01,0.05,0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.80,0.85,0.90,0.95,0.99]
info.update(reranker_load_ms=ms(t),reranker="BAAI/bge-reranker-base",providers=reranker._reranker.get_providers(),
    runtime=ort.__version__,reranker_files=hashes,reranker_source_sha256=digest('/opinion/app/services/semantic_models.py'),
    intra_threads=reranker._reranker.get_session_options().intra_op_num_threads,rerank_batch=8,
    experiment_threshold=main_threshold,grid=grid,model_cache='within request only; no cache across requests',
    base_results_sha256=digest('/previous.json'),sources={p:digest('/app/app/services/'+p+'.py') for p in [
    'advice_retriever','knowledge_retrievers','knowledge_reranker','embedding_knowledge_store','bm25_knowledge_store','vector_knowledge_store']})
print('ONNX ready',info['runtime'],info['providers'],info['reranker_load_ms'])
old_review=ar.assess_candidate_relevance
modes=['A','B','C']
def ident(x):
    return x.metadata['chunk_id']
class Review:
    def __init__(self,mode,detail,cut):
        self.mode=mode
        self.detail=detail
        self.cut=cut
        self.history=[]
        self.ms=0
        self.calls=0
    def __call__(self,query,snippets,ctx):
        self.calls+=1
        scores={}
        if self.mode!='C':
            accepted,rejected,status=old_review(query,snippets,ctx)
        else:
            t=clock()
            required=set(re.findall(r"(?<![a-z0-9_-])[a-z]+[a-z0-9_-]*\d[a-z0-9_-]*(?![a-z0-9_-])",query.lower()))
            eligible, pairs, rejected=[],[],[]
            for x in snippets:
                full=rr.INDEX_LABELS.sub('',x.title+'\n'+x.content).lower()
                if required and not all(k in full for k in required):
                    rejected.append(dict(id=ident(x),reason='subject_not_supported'))
                    continue
                eligible.append(x)
                # Indexed fragments already include their title, passage and keywords.
                pairs.append((query,rr.INDEX_LABELS.sub('',x.content).strip()))
            predicted=reranker.rerank(pairs) if pairs else []
            assert len(predicted)==len(pairs) and all(math.isfinite(v) and 0<=v<=1 for v in predicted)
            accepted=[]
            for x,v in zip(eligible,predicted,strict=True):
                scores[ident(x)]=v
                if v>=self.cut:
                    accepted.append(x.model_copy(update={'metadata':dict(x.metadata,relevance_method='bge_onnx',rerank_score=v)}))
                else:
                    rejected.append(dict(id=ident(x),reason='below_rerank_cutoff',rerank_score=v))
            accepted.sort(key=lambda x:-scores[ident(x)])
            status='not_needed'
            self.ms+=ms(t)
        if self.detail:
            self.history.append(dict(input=[ident(x) for x in snippets],passed=[ident(x) for x in accepted],
                                 rejected=rejected,scores=scores))
        return accepted,rejected,status

def execute(c,mode,detail,cut=main_threshold):
    retriever='bm25' if mode=='A' else 'hybrid'
    os.environ['KNOWLEDGE_RETRIEVER']=retriever
    request=requests[c['id']]
    q0=queries.count
    b0=reranker.calls['rerank_batches']
    # Use the original service cache for identical pairs only inside one request.
    reranker._scores.clear()
    hook=Review(mode,detail,cut)
    rec=[]
    def capture():
        obj=Capture(original_factory())
        rec.append(obj)
        return obj
    ar.assess_candidate_relevance=hook
    if detail: ar.create_default_knowledge_retriever=capture
    try:
        t=clock()
        r=ar.retrieve_knowledge_by_request(request)
        cost=ms(t)
    finally:
        ar.assess_candidate_relevance=old_review
        ar.create_default_knowledge_retriever=original_factory
    batches=reranker.calls['rerank_batches']-b0
    pairs=len(reranker._scores)
    if mode!='C' or not request.query: assert batches==pairs==0
    if pairs: assert batches>0
    a=r.retrieval_metadata
    assert r.retrieval_status in ['success','rewritten_success','fallback'],(mode,c,a)
    assert a['retriever']==retriever and a['index_version']==s.version
    ntry=len(a['attempts'])
    assert 1<=ntry<=2 and hook.calls==(ntry if request.query else 0)
    assert queries.count-q0==(ntry if mode!='A' else 0)
    assert all(t['llm_review_status'] in ['disabled','not_needed'] for t in a['attempts'])
    hits=[describe(h) for h in r.snippets]
    sig=(r.retrieval_status,[h['chunk'] for h in hits],ntry,pairs,batches)
    if not detail:
        return sig,dict(ms=cost,encode_ms=round(sum(queries.timings[q0:]),5),rerank_ms=round(hook.ms,5),
                        pairs=pairs,batches=batches,attempts=ntry)
    raw=rec[0].raw
    assert len(raw)==ntry
    attempts=[]
    for i,(batch,att) in enumerate(zip(raw,a['attempts'],strict=True)):
        hist=hook.history[i] if request.query else None
        if hist is not None:
            assert set(hist['input'])==set(hist['passed'])|{j['id'] for j in hist['rejected']}
            assert len(hist['passed'])==att['result_count']
        attempts.append(dict(query=att['query'],raw=batch,review=hist,
                        filter_counts=att['filter_counts'],status=att['status']))
    if request.query: assert sig[1]==hook.history[-1]['passed'][:3]
    expected=c['expected']
    if ntry==2: assert a['attempts'][0]['result_count']==0
    if mode in ('A','B'):
        prev=prior[retriever,c['id']]
        assert r.retrieval_status==prev['status'] and hits==prev['returned'] and raw==[x['candidates'] for x in prev['attempts']], (mode,c['id'],'previous mismatch')
    return sig,dict(**c,mode=mode,attempts=attempts,returned=hits,first_rank=rank(raw[0],expected),
                    final_rank=rank(hits,expected),status=r.retrieval_status,advice_ids=[v.id for v in r.advice],
                    pairs=pairs,batches=batches)
def stats_for_sample(data):
    return {key:stats([x[key] for x in data]) for key in ['ms','encode_ms','rerank_ms']}
rows=[]
ref={}
samples=[]
with patch.object(kr,'LocalEmbeddingKnowledgeStore',partial(LocalEmbeddingKnowledgeStore,provider=queries)):
    os.environ['KNOWLEDGE_RETRIEVER']='hybrid'
    ret=original_factory()
    info['weights']=[ret.bm25_weight,ret.embedding_weight,ret.metadata_weight]
    assert info['weights']==[.45,.45,.1] and ret.embedding_store.provider is queries and ret.embedding_store.min_score==0
    # The first complete pass is for diagnostics only.
    for mode in modes:
        for c in cases:
            key=(mode,c['id'])
            ref[key],record=execute(c,mode,True)
            rows.append(record)
            if mode=='C':
                br=next(x for x in rows if x['mode']=='B' and x['id']==c['id'])
                assert br['attempts'][0]['raw']==record['attempts'][0]['raw']
                if not c['payload'].get('query'): assert record['returned']==br['returned']
        own=[r for r in rows if r['mode']==mode]
        print(kind,mode,'answerable hits',sum(bool(r['final_rank']) for r in own if r['payload'].get('query')),
              'false passes',[r['id'] for r in own if not r['expected'] and r['returned']],
              'misses',[r['id'] for r in own if r['expected'] and not r['final_rank']],
              'pairs',sum(r['pairs'] for r in own))
    dump('/out/'+kind+'-cases.json',rows)
    assert sum(r['batches'] for r in rows)>0
    warm=queries.count
    for turn in range(n):
        for idx in range(50):
            c=cases[(idx+turn*7)%50]
            rot=(idx+turn)%3
            for mode in modes[rot:]+modes[:rot]:
                sig,times=execute(c,mode,False)
                assert sig==ref[mode,c['id']],(turn,mode,c['id'],sig,ref[mode,c['id']])
                samples.append(dict(id=c['id'],mode=mode,group=c['group'],turn=turn+1,**times))
        print(kind,'round',turn+1,len(samples),{m:stats([t['ms'] for t in samples if t['mode']==m]) for m in modes})
    info.update(timed_query_encodes=queries.count-warm,query_max_tokens=queries.max_length,
                timed_reranker_pairs=sum(t['pairs'] for t in samples),timed_batches=sum(t['batches'] for t in samples))
    assert info['timed_query_encodes']==sum(t['attempts'] for t in samples if t['mode']!='A')
    dump('/out/'+kind+'-timings.json',samples)
    if kind=='tmpfs':
        # Score both possible passes for threshold analysis only. Replay stops on
        # the first nonempty pass. Never include this forced retry in timings.
        both=[]
        for c in cases:
            if not c['payload'].get('query'): continue
            _,record=execute(c,'C',True,cut=1.01)
            orig=next(r for r in rows if r['id']==c['id'] and r['mode']=='C')
            assert len(record['attempts'])==2
            for i,at in enumerate(orig['attempts']):
                assert at['review']['scores']==record['attempts'][i]['review']['scores']
            both.append(dict(id=c['id'],scores=[at['review']['scores'] for at in record['attempts']]))
        dump('/out/threshold-inputs.json',both)
info['finished']=datetime.now(timezone.utc).isoformat()
assert versions.current_snapshot(root).version==s.version and versions.current_snapshot(published.root).version==published.version
versions.validate_bundle(published)
dump('/out/'+kind+'-runtime.json',info)
os.chdir('/app')
work.cleanup()
print(kind,'verified and finished')
