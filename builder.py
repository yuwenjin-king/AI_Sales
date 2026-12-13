"""Tenant-scoped draft steps shared by the scheduler, preview and manual generation."""
from assistant_service import local_draft

NODES = {'draft':'跟进正文', 'knowledge':'引用产品说明', 'extra':'附加话术'}


def pipeline(db, tenant):
    row = db.execute('SELECT * FROM pipeline WHERE tenant_id=?',(tenant,)).fetchone()
    return (row['nodes'].split(','),row['extra']) if row else (['draft','knowledge'],'')


def parse_nodes(form):
    nodes = form.getlist('node')
    extra = form.get('extra','').strip()
    if ('draft' not in nodes or len(nodes)!=len(set(nodes)) or not set(nodes)<=NODES.keys()
            or len(extra)>300 or ('extra' in nodes and not extra)):
        raise ValueError
    return nodes, extra


def route(db, tenant, note, default):
    match = db.execute("""SELECT * FROM specialist WHERE tenant_id=? AND enabled=1
        AND instr(lower(?),lower(keyword))>0 ORDER BY length(keyword) DESC,id LIMIT 1""",
        (tenant,note)).fetchone()
    if match:
        return match['id'],match['name'],match['tone']
    return None,default['agent'],default['tone']


def compose(db, tenant, note, body, config=None):
    nodes,extra = config or pipeline(db,tenant)
    article = None
    if 'knowledge' in nodes:
        article = db.execute("""SELECT * FROM article WHERE tenant_id=? AND published=1
            AND instr(lower(?),lower(keyword))>0 ORDER BY length(keyword) DESC,id DESC LIMIT 1""",
            (tenant,note)).fetchone()
    greeting,_,middle = body.partition('\n\n')
    text,_,signature = middle.rpartition('\n\n')
    parts = {'draft':text,'knowledge':article['content'] if article else '', 'extra':extra}
    return '\n\n'.join(v for v in [greeting,*(parts[n] for n in nodes),signature] if v), article


def preview(db, agent, note, config):
    tenant = agent['id']
    _,name,tone = route(db,tenant,note,agent)
    _,body,_,_ = local_draft({'note':note,'contact':'王经理','company':'示例公司'},'销售顾问',tone)
    result,article = compose(db,tenant,note,body,config)
    return name,result,article


def assign(db, tid, selected):
    db.execute('INSERT INTO assignment VALUES(?,?,?) ON CONFLICT(task_id) DO UPDATE SET agent_name=excluded.agent_name,specialist_id=excluded.specialist_id',(tid,selected[1],selected[0]))
