"""Build isolated, source-backed evaluation FAQs. No import or update of production settings."""
from pathlib import Path
import ast, json, hashlib
root=Path(__file__).resolve().parent
project=root.parents[2]
profiles='app/rules/mission_profiles.py'
reference='app/rules/cruise.py'
schema='app/schemas/recommendation.py'
sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
def dump(name,value):
    dest=root/name
    raw=(json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    if dest.exists(): assert raw==dest.read_bytes(),name+' differs'
    else:dest.write_bytes(raw)
    return sha(dest)
def tree(f):return ast.parse((project/f).read_text(encoding='utf-8-sig'))
def keywords(expr):return {v.arg:v.value for v in expr.keywords}
def at(f,expr):return f+'#L'+str(expr.lineno)
source=next(n.value for n in tree(profiles).body if isinstance(n,ast.AnnAssign) and n.target.id=='MISSION_RULE_PROFILES')
missions={ast.literal_eval(k):keywords(v) for k,v in zip(source.keys,source.values)}
fields={x.target.id:keywords(x.value) for n in tree(schema).body if isinstance(n,ast.ClassDef) and n.name=='RecommendationRequest' for x in n.body if isinstance(x,ast.AnnAssign) and isinstance(x.value,ast.Call)}
docs,cases,refs=[],[],{}
def add(ident,task,title,body,where,questions):
    full='numeric-'+ident
    docs.append(dict(id=full,category='execution_advice',knowledge_type='faq',task_type=[task],priority='medium',
                     applicable_scenes=['knowledge'],title=title,advice_text=body,source=where))
    refs[full]=where
    for question,answer in questions:
        assert answer in body
        cases.append(dict(id=f'NP{len(cases)+1:02}',group='numeric_positive',expected=full,evidence=[full+'::chunk-1'],
                          payload=dict(task_type='cruise' if task=='all' else task,query=question,top_k=3),
                          fact=answer,reference=where))
tests={
'cruise':[
('巡航时，降水量达到多少毫米会触发系统禁飞？','只看雨量这个指标，巡航那套配置每小时下多少毫米就变成禁飞？'),
('巡航降水概率禁飞阈值是百分之几？','不是看下了多少雨，出门跑巡航时预报的下雨概率到多少会被判禁飞？'),
('巡航的相对湿度慎飞阈值是多少？','巡航空气特别潮，湿度达到百分之几才有慎飞提醒？'),
('巡航的风速禁飞阈值是每小时多少公里？','跑巡航时风刮到多快系统会直接判禁飞？请给出风速数值。')],
'inspection':[
('设备巡检的逐小时降水量禁飞阈值是多少毫米？','巡检设备时系统看的是雨量，这个值到几毫米会被拦下？'),
('设备巡检降水概率到百分之几会禁飞？','靠近设备做巡检，预报说可能下雨，这个几率得多高才算禁飞？'),
('设备巡检的湿度达到多少会触发慎飞？','不是问镜头怎么擦，设备巡检时相对湿度到百分之几就提示慎飞？'),
('设备巡检的禁飞风速是多少 km/h？','出去检查设备，系统设的那条风速禁飞线是每小时多少公里？')],
'hover':[
('悬停拍摄时禁飞的小时降水量阈值是多少毫米？','把机器定住拍照，系统按雨量判断禁飞的线画在几毫米？'),
('定点悬停拍摄的降水概率禁飞阈值是多少？','要定点拍照，天气里下雨的可能性到百分之几会触发禁飞？'),
('定点悬停拍摄的相对湿度慎飞值是百分之多少？','想让飞机悬在空中拍，只看湿度，多高就会进入慎飞档？'),
('悬停拍摄时风速达到多少公里每小时会判禁飞？','做定点拍摄时，系统遇到多大的风速才会说禁飞？')],
'survey':[
('测绘的小时降水量达到多少毫米会被判禁飞？','做航测遇到雨，想知道内置规则每小时的雨量红线是多少毫米。'),
('低空测绘的降水概率要到百分之几才禁飞？','航测时不问雨量，预报里下雨概率多高系统才会给禁飞？'),
('测绘相对湿度的慎飞阈值是多少？','做测图的活，空气潮湿到百分之几会有慎飞提示？'),
('测绘的禁飞风速阈值是多少千米每小时？','做航测时系统用哪个风速数值判定禁飞，按每小时多少公里算？')]}
facts=[('prohibited_precip_mm','小时降水量','毫米','禁飞'),('prohibited_pop_percent','降水概率','%','禁飞'),
       ('caution_humidity_percent','相对湿度','%','慎飞'),('prohibited_wind_speed_kmh','风速','km/h','禁飞')]
for task,qs in tests.items():
    entry=missions[task];label=ast.literal_eval(entry['display_name']);values=keywords(entry['hourly'])
    for (field,title,unit,verdict),questions in zip(facts,qs):
        node=values[field];v=ast.literal_eval(node)
        assert type(v) in (int,float)
        literal=str(v)+unit
        extra='未触发禁飞条件时，' if verdict=='慎飞' else ''
        body=f'在项目内置的{label}逐小时规则中，{extra}{title}达到或超过 {literal} 时触发{verdict}判定。'
        add(task+'-'+field,task,f'{label}的{title}{verdict}阈值',body,at(profiles,node),[(q,literal) for q in questions])
for key,topic,prompts in [
('scan_hours','推荐窗口扫描时长',[
 ('推荐窗口扫描时长默认是多少小时？','default'),('求一段好天气，不手动填扫描时长的话系统会往后看几个小时？','default'),
 ('推荐窗口的扫描时长最多可以设为多少小时？','le'),('一次查推荐时段，要是想多往后看一看，上限是几个小时？','le')]),
('min_window_hours','推荐窗口最短连续时长',[
 ('推荐窗口的最短连续时长默认是几小时？','default'),('找个连着能飞的空当儿，没填最小窗口时默认要凑够几个小时？','default'),
 ('推荐窗口的最短连续时长参数上限是多少小时？','le'),('自己填最小窗口的时候，最多能要求连续几个钟头？','le')])]:
    node=fields[key]
    hrs={k:str(ast.literal_eval(node[k]))+'小时' for k in ['default','ge','le']}
    body=f"项目的{topic}参数默认值为 {hrs['default']}，下限为 {hrs['ge']}，上限为 {hrs['le']}。"
    add(key,'all',topic+'配置',body,at(schema,node['default']),[(q,hrs[k]) for q,k in prompts])
negatives=[
('cruise','巡航降水概率达到禁飞阈值后，必须等多少分钟才可以重新评估？','重评等待时长'),
('survey','低空测绘湿度触发慎飞后，返航电量至少要留百分之几？','电量占比'),
('hover','悬停拍摄风速达到禁飞阈值后，机身姿态误差上限是多少度？','姿态误差'),
('inspection','设备巡检降水量达到禁飞阈值后，镜头要加热到多少摄氏度？','除雾温度'),
('cruise','推荐窗口的扫描时长超过上限后，系统自动重试间隔是多少小时？','重试间隔'),
('cruise','推荐窗口最短连续时长设置好后，推荐结果缓存多少小时？','缓存时长'),
('inspection','设备巡检相对湿度触发慎飞的场景中，镜头透光率最低为百分之几？','透光率'),
('survey','低空测绘风速达到禁飞阈值后，返航航速上限是多少公里每小时？','返航航速')]
for i,(task,q,absent) in enumerate(negatives,1):
    cases.append(dict(id=f'NN{i:02}',group='numeric_contrast',expected=None,evidence=[],payload=dict(task_type=task,query=q,top_k=3),missing=absent))
assert len(docs)==18 and len(cases)==48 and len(set(c['payload']['query'] for c in cases))==48
meta=dict(cases=dump('numeric.json',cases),docs=dump('extra-docs.json',docs),sources={f:sha(project/f) for f in (profiles,reference,schema)},references=refs)
print(dump('provenance.json',meta),len(docs),len(cases))
