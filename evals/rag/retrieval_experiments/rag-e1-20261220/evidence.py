"""E1: local, deterministic, post-retrieval evidence check. No benchmark input IDs or labels."""
import re
import unicodedata

N = r'(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万点半]+)'
Q = r'(?:多少|几|多大|多高)'
UNITS = {
    'speed':r'(?:公里每小时|千米每小时|每小时公里|公里/小时|千米/小时|km/h|kmh|米每秒|米/秒|m/s|码每小时)',
    'rain':r'(?:毫米|mm)(?:/h|/小时)?',
    'distance':r'(?:千米|公里|km|米)(?!每|/)',
    'duration':r'(?:分钟|小时|秒钟?|个?钟头|个小时|工作日|天|min\b|h\b|s\b)',
    'mass':r'(?:千克|公斤|kg|克)',
    'degree':r'(?:摄氏度|℃|°c|°|度)',
    'money':r'(?:元|块钱|人民币)',
    'ratio':r'(?:%|个百分点|成)',
}
# Scope explicit quantities to the metric in the same passage. These do not encode threshold values.
METRICS = {
    'ratio':[(r'降水概率|降雨概率|下雨.*(?:可能|概率)|下雨.*几率',r'降水概率|降雨概率|下雨几率'),
             (r'湿度|潮湿',r'湿度|潮湿'),(r'电量|电池|剩余电|留.*电',r'电量|电池|剩余电|余量'),
             (r'飞行时长|作业时长|任务窗口',r'时长|窗口|时间')],
    'speed':[(r'风速|风力|风多大',r'风速|风力')],
    'rain':[(r'降水|降雨|雨量|下雨|雨下',r'降水|降雨|雨量|下雨')],
    'duration':[(r'待机|观察',r'待机|观察'),(r'扫描|搜索范围|向后看|往后看',r'扫描|搜索范围|向后看|往后看'),
                (r'连续|最短窗口|最小窗口',r'连续|最短窗口|最小窗口')],
    'degree':[(r'温度|加热|除雾',r'温度|加热|除雾'),(r'抖动|姿态',r'抖动|姿态')],
    'mass':[(r'重量|载重',r'重量|载重')],
}
def clean(s):
    return unicodedata.normalize('NFKC',s).lower().replace(' ','')
def requirements(text):
    q=clean(text)
    # A decision about whether to re-evaluate is not itself a demand for a value.
    if re.search(r'(?:要|需要|是否|该|用不用|要不要)(?:再|重新)?(?:考虑|确认|检查|核对|调整|评估|盘算)(?:一下)?[吗么呢?]*$',q):
        return []
    # Referencing a set of already given hours is not asking for a duration.
    q=re.sub(r'(?:的|这|那|前面|已有)几个小时(?=都|是|已经|之间|里|内|中)', '上述时段', q)
    kinds=set()
    for kind,u in UNITS.items():
        if re.search(Q+u,q):kinds.add(kind)
    if re.search(r'百分之几|百分之多少|几个百分点|几成|占比多少|具体比例|(?:湿度|概率|几率|比例|占比|百分比).{0,10}(?:多少|多高|多大)',q):
        kinds.add('ratio')
    if re.search(r'多久|多长时间|时长.{0,4}多少|多少个小时',q):kinds.add('duration')
    if re.search(r'风速.{0,10}(?:多少|多高|多大)|时速多少|每小时多少公里',q):
        kinds.add('speed')
        if re.search(r'每小时多少公里',q):kinds.discard('distance')
    if re.search(r'降[雨水]量.{0,8}多少|雨量.{0,5}多少',q):kinds.add('rain')
    if re.search(r'多远|距离.{0,5}多少',q):kinds.add('distance')
    if re.search(r'默认(?:值)?(?:取|为|是|设为)几|最多(?:取|能配到|设为)几|最大能配到几',q) and not kinds:kinds.add('count')
    if re.search(r'多少钱|金额.{0,4}多少',q):kinds.add('money')
    return sorted(kinds)
def sufficient(content,q,kinds):
    # Only the passage itself, never identifiers, keyword tags, title or source URL.
    text=clean(content.split('片段:',1)[-1].split('\n知识类型:',1)[0])
    parts=re.split(r'[。\n；;！？]',text)
    for kind in kinds:
        scope=next((body for query,body in METRICS.get(kind,[]) if re.search(query,clean(q))),None)
        if kind=='count': pattern=r'(?:取|默认|上限|最大|最多|可配|数量|k)[^\d]{0,5}'+N
        else:
            pattern=N+UNITS[kind]
            if kind=='ratio':pattern+='|百分之'+N
            if kind=='speed':pattern+='|每小时'+N+'(?:公里|千米)'
        if not any(re.search(pattern,p) and (not scope or re.search(scope,p)) for p in parts):
            return False,kind
    return True,None
def gate(original,snippets):
    kinds=requirements(original)
    if not kinds:return snippets,[],[]
    kept,removed=[],[]
    for x in snippets:
        ok,reason=sufficient(x.content,original,kinds)
        if ok:kept.append(x)
        else:removed.append({'chunk':x.metadata['chunk_id'],'missing':reason})
    return kept,kinds,removed
