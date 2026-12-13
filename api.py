import redis
from flask import Blueprint, abort, current_app, g, request
from automation import invalidate, now
from gateway import models
from storage import Postgres

api = Blueprint('api',__name__,url_prefix='/api/v1')


@api.get('/health')
def health():
    g.db.execute('SELECT 1')
    cache = current_app.extensions['redis']
    try:
        if cache:
            cache.ping()
    except redis.RedisError:
        return {'ok':False,'redis':'offline'},503
    return {'ok':True,'database':'PostgreSQL' if isinstance(g.db,Postgres) else 'SQLite',
            'redis':'online' if cache else 'disabled'}


@api.get('/workspace')
def workspace():
    data = dict(operator=g.operator,tenant=g.tenant,owner=g.owner,team=g.user['team'] if g.user else '',
                plan=dict(g.plan),flow=dict(g.flow),sender=g.sender,tone=g.agent['tone'],name=g.name,company=g.company,role=g.role,agent=g.agent['agent'],
                enabled=bool(g.agent['enabled']),live=bool(g.flow['live']),csrf=g.token,
                today=now().date().isoformat(),model=g.agent['model'],revision=g.agent['revision'],
                models=models() if g.role=='admin' else [],
                rpm=current_app.config['MODEL_RPM'] if current_app.extensions['redis'] else None)
    if g.role=='manager':
        return data
    counts = g.db.execute("""SELECT count(*) AS customers,
        count(CASE WHEN blocked=1 THEN 1 END) AS blocked FROM customer
        WHERE tenant_id=? AND owner=?""",g.scope).fetchone()
    tasks = g.db.execute("""SELECT t.id,t.version,t.subject,t.body,c.id AS cid,c.company,
        c.contact,c.email,c.due,c.note,z.agent_name,i.source,i.recommendation,a.title AS citation
        FROM task t JOIN customer c ON c.tenant_id=t.tenant_id AND c.id=t.customer_id
        LEFT JOIN assignment z ON z.task_id=t.id LEFT JOIN insight i ON i.task_id=t.id
        LEFT JOIN citation x ON x.task_id=t.id LEFT JOIN article a ON a.id=x.article_id AND a.tenant_id=t.tenant_id
        WHERE c.tenant_id=? AND c.owner=? AND c.blocked=0 AND t.state='pending'
        ORDER BY c.due,t.id""",g.scope)
    data.update(dict(counts),tasks=[dict(row) for row in tasks])
    return data


@api.post('/model')
def choose_model():
    if g.role!='admin':
        abort(403)
    choice = request.form['model']
    if choice and choice not in models():
        abort(400)
    if request.form.get('revision',type=int)!=g.agent['revision']:
        abort(409,'配置已更新，请刷新')
    with g.db:
        g.db.execute('UPDATE workspace SET model=? WHERE id=?',(choice,g.tenant))
        invalidate()
    return {'message':'企业模型已更新，已有草稿需手动重新生成。'}


@api.route('/program',methods=['GET','POST'])
def program():
    import json
    from engine import branch, validate, simulate, CONDITIONS
    if request.method=='GET':
        return {'config':branch(g.db,g.tenant),'conditions':CONDITIONS}
    try:
        cfg = validate(json.loads(request.form['config']))
    except (ValueError,TypeError):
        abort(400,'检查分支条件和节点。每条路径必须包含一个正文，话术节点需要填写内容。')
    if request.form.get('action')=='preview':
        customer = dict(note=request.form.get('sample','')[:500],contact='王经理',company='示例公司',
                        due='2000-01-01' if request.form.get('late')=='yes' else now().date().isoformat())
        return simulate(g.db,g.agent,customer,cfg)
    if g.role!='admin':
        abort(403)
    if request.form.get('action')!='publish' or request.form.get('revision',type=int)!=g.agent['revision']:
        abort(409,'版本已变化，请刷新后重新编排')
    with g.db:
        g.db.execute("""INSERT INTO branch_rule VALUES(?,?) ON CONFLICT(tenant_id)
                     DO UPDATE SET definition=excluded.definition""",(g.tenant,json.dumps(cfg,ensure_ascii=False)))
        invalidate()
    return {'message':'流程已发布，新建和重新生成的草稿将按新流程执行。'}


@api.get('/executions')
def executions():
    import json
    if g.role=='manager':
        abort(403)
    rows = g.db.execute("""SELECT e.task_id,e.created,e.version,e.revision,e.steps,c.company,t.state
        FROM execution e JOIN task t ON t.id=e.task_id AND t.tenant_id=e.tenant_id
        JOIN customer c ON t.customer_id=c.id AND c.tenant_id=t.tenant_id
        WHERE e.tenant_id=? AND c.owner=? ORDER BY e.id DESC LIMIT 100""",g.scope)
    return {'rows':[dict(row,steps=json.loads(row['steps'])) for row in rows]}


def register_views(app):
    # Keep endpoint identities for the request-level authorization hooks.
    paths = {'/login','/register','/logout','/switch','/customers','/import',
             '/customers/<int:cid>/update','/workflow','/knowledge','/outbox','/team',
             '/team/<int:uid>/toggle','/agent','/specialists','/dashboard','/platform',
             '/profile/<int:cid>','/profile/<int:cid>/advice','/deals','/billing'}
    for rule in list(app.url_map.iter_rules()):
        if rule.rule in paths:
            app.add_url_rule('/api/v1'+rule.rule,rule.endpoint,app.view_functions[rule.endpoint],
                             methods=rule.methods & {'GET','POST'})
