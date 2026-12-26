from analyze import *
def avg(key):return sum(v[key] for v in diag)/2
diag=json.loads((p2:=(root/'run2'/'batch.json')).read_bytes())
for g in 'EF':
 assert abs(avg(g+'_score')-sum(d['NA4',g,1]['aux']['policy-guangzhou-controlled-airspace-001::chunk-1'][:2])/2)<1e-6
def timings(g,i):
 return [d[k,g,i]['ms'] for k in qa]
def diff(i):
 return st.mean(timings('E',i))-st.mean(timings('F',i))
assert len(qa)==142
text=f"""# 多问法向量是否需要参与初筛

同一套 85 个问法、同一批 148 条样本，同一发布镜像和模型。两组均保留同义词归一化、BM25、正文向量、业务过滤和 E1+ 数值证据校验。E-E 初筛取每个分片正文与关联问法中的最高向量相似度，E-F 初筛只用正文向量。两轮词面规则都空时，两组均按首轮查询向量选择最匹配的关联问法，BGE 对正文和问法各打一次分，等权平均，阈值 0.50。没有问法的分片沿用正文分。

## 问题级混淆矩阵

每题只计一次。查准率按有返回的问题里库内确实可答的比例计算。查全率与误杀率以可答题为分母，误放行率以无答案题为分母。严格口径另要求返回集合含指定核心分片。

{table(m)}

无原问的业务请求单独核对，{'，'.join('E-'+g+' 命中 '+str(sum(cls(d[k,g,1])=='业务命中' for k in ids))+'/6' for g in 'EF')}。

## 初筛与最终结果

{table(rec)}

142 道问答中，首轮候选顺序或成员有 {sum(d[k,'E',1]['candidates'][0]!=d[k,'F',1]['candidates'][0] for k in qa)} 道不同，其中集合本身不同的有 {sum(set(d[k,'E',1]['candidates'][0])!=set(d[k,'F',1]['candidates'][0]) for k in qa)} 道。以下列出 148 条中最终返回片段列表不同的全部题目。

{table(changed)}

### NA4 分数复查

两组首位都为广州管控提示，正文不含精确边界。首位正文及匹配问法相同。E-E 和 E-F 的综合分为 {avg('E_score'):.6f} 和 {avg('F_score'):.6f}。将 E-E 的输入按 E-F 的候选顺序和数量重新成批，重新计算为 {avg('E_with_F_batch'):.6f}。单独将首位送入重排为 {avg('singleton'):.6f}。这一差异可由批次变化复现，无法从单题推断问法召回有稳定的拒答优势。详见[复查记录](run2/batch.json)。

## 检索速度

{table(t)}

同题轮流先跑两组，第二轮交换顺序。按 E-E 减 E-F 计算，问答两轮分别相差 {diff(1):.2f} ms、{diff(2):.2f} ms。每组两轮共 296 次，其中问答 284 次。仅测预热后检索函数，含重试、重排与校验，不含建库、模型加载、外层 HTTP 或生成。两组都需准备问法向量。小幅差异受主机负载影响。

## 核验范围

两组各轮返回、状态、首轮及重试候选、辅助评分逐题一致。E-E 逐项复现上次记录（排除耗时），E-F 仅在重排阶段访问问法。100 条使用原库 17 篇 24 片，其中 6 条业务输入，48 条另用扩展了 18 篇 FAQ 的临时副本。原有 85 条问法未更改。已知固定样本，不代表独立新题。

断网 Docker，2 vCPU，3 GiB，原库与模型只读挂载。两组均不调用 DeepSeek。正式知识源、索引指针和默认配置摘要在运行前后一致。

[逐题对比](逐题对比.csv) · [速度](速度.csv) · [混淆矩阵](混淆矩阵.csv) · [原库明细](run2/original.jsonl) · [数值明细](run2/numeric.jsonl)
"""
(root/'实验报告.md').write_text(text,encoding='utf8')
print(text.split('### NA4')[1][:220])
print(diff(1),diff(2))
