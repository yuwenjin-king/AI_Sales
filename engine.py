"""Acyclic follow-up program. No step has access to the delivery adapter."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from builder import route, compose, assign, pipeline, NODES
from assistant_service import local_draft

CONDITIONS = {'contains':'摘要包含','empty':'未填写摘要','overdue':'已逾期','always':'所有到期客户'}


def branch(db, tenant):
    row = db.execute('SELECT definition FROM branch_rule WHERE tenant_id=?',(tenant,)).fetchone()
    if row:
        return json.loads(row[0])
    nodes,extra = pipeline(db,tenant)
    return dict(condition='always',keyword='',nodes=nodes,extra=extra,tone='',
                other=['draft'],fallback='',otherTone='')


def validate(config):
    if not isinstance(config,dict) or not all(isinstance(config.get(k),str)
            for k in ('condition','keyword','extra','fallback','tone','otherTone')):
        raise ValueError
    if config['condition'] not in CONDITIONS or any(config[k] not in ('','专业','亲切') for k in ('tone','otherTone')):
        raise ValueError
    keyword = config['keyword'].strip()
    if len(keyword)>50 or (config['condition']=='contains' and not keyword):
        raise ValueError
    for path,field in [('nodes','extra'),('other','fallback')]:
        nodes = config.get(path)
        if (not isinstance(nodes,list) or not all(isinstance(k,str) for k in nodes)
                or nodes.count('draft')!=1 or len(set(nodes))!=len(nodes) or not set(nodes)<=NODES.keys()
                or len(config[field])>300 or ('extra' in nodes and not config[field].strip())):
            raise ValueError
    return {k:config[k] for k in ('condition','keyword','nodes','extra','tone','other','fallback','otherTone')}


def plan(db,agent,customer,config=None):
    cfg = config or branch(db,agent['id'])
    note = customer['note'].strip()
    test = cfg['condition']
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    matched = {'contains':cfg['keyword'].strip().casefold() in note.casefold(),
               'empty':not note,'overdue':customer['due']<today,'always':True}[test]
    sid,name,tone = route(db,agent['id'],note,agent)
    tone = cfg['tone' if matched else 'otherTone'] or tone
    config = (cfg['nodes'],cfg['extra']) if matched else (cfg['other'],cfg['fallback'])
    trace = ['分配给 '+name, CONDITIONS[test]+('「'+cfg['keyword']+'」' if test=='contains' else '')+
             (' · 命中' if matched else ' · 未命中'),tone+'语气']
    return (sid,name,tone),config,trace


def assemble(db,tenant,note,body,program,source):
    selected,config,trace = program
    body,article = compose(db,tenant,note,body,config)
    steps = trace + [source+'生成']
    for node in config[0]:
        if node=='knowledge':
            steps.append('引用 '+article['title'] if article else '无匹配资料，跳过引用')
        else:
            steps.append(NODES[node])
    return body,article,steps+['交负责人审批']


def record(db,tenant,tid,version,program,steps):
    assign(db,tid,program[0])
    db.execute("""INSERT INTO execution(tenant_id,task_id,version,revision,created,steps)
               SELECT id,?,?,revision,?,? FROM workspace WHERE id=?""",
               (tid,version,datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds'),
                json.dumps(steps,ensure_ascii=False),tenant))


def simulate(db,agent,customer,config):
    program = plan(db,agent,customer,config)
    subject,body,_,_ = local_draft(customer,'销售顾问',program[0][2])
    body,_,steps = assemble(db,agent['id'],customer['note'],body,program,'本地规则')
    return dict(subject=subject,body=body,steps=steps)
