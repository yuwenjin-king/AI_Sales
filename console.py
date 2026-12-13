from responses import present
from storage import INTEGRITY_ERRORS
from datetime import timedelta

from flask import Blueprint, abort, flash, g, redirect, request

from automation import invalidate, now
from builder import NODES, parse_nodes, pipeline, preview

console = Blueprint('console',__name__)


def subscription(db,tenant):
    return db.execute('SELECT * FROM subscription WHERE tenant_id=?',(tenant,)).fetchone() or {
        'plan':'试用版','seats':10,'paused':0}


def seats_full(db,tenant):
    count = db.execute('SELECT count(*) FROM member WHERE tenant_id=? AND active=1',(tenant,)).fetchone()[0]
    return count >= subscription(db,tenant)['seats']


@console.post('/specialists')
def specialists():
    if g.role!='admin':
        abort(403)
    try:
        with g.db:
            if 'id' in request.form:
                result = g.db.execute('UPDATE specialist SET enabled=1-enabled WHERE id=? AND tenant_id=?',
                                      (request.form.get('id',type=int),g.tenant))
                if not result.rowcount:
                    abort(404)
            else:
                name,keyword,tone = (request.form[k].strip() for k in ('name','keyword','tone'))
                if (not 0<len(name)<=40 or not 0<len(keyword)<=30 or tone not in ['亲切','专业']
                        or name==g.agent['agent']):
                    abort(400)
                g.db.execute('INSERT INTO specialist(tenant_id,name,keyword,tone) VALUES(?,?,?,?)',
                             (g.tenant,name,keyword,tone))
            invalidate()
        flash('已更新分工。新任务或重新生成的草稿将采用新规则。')
    except INTEGRITY_ERRORS:
        flash('岗位名称或关键词已使用。')
    return redirect('/agent')


@console.route('/builder',methods=['GET','POST'])
def editor():
    if g.db.execute('SELECT 1 FROM branch_rule WHERE tenant_id=?',(g.tenant,)).fetchone():
        return redirect('/studio/#program')
    nodes,extra = pipeline(g.db,g.tenant)
    sample = '想预约一次产品演示，重点看权限管理。'
    result = None
    if request.method=='POST':
        try:
            nodes,extra = parse_nodes(request.form)
        except ValueError:
            abort(400,'需保留一个跟进正文，节点不可重复，附加话术不能为空。')
        sample = request.form.get('sample','')[:500]
        if request.form.get('action')=='save':
            if g.role!='admin':
                abort(403)
            if request.form.get('revision',type=int)!=g.agent['revision']:
                abort(409,'配置已更新，请刷新后重新编排')
            with g.db:
                g.db.execute('INSERT INTO pipeline VALUES(?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET nodes=excluded.nodes,extra=excluded.extra',
                             (g.tenant,','.join(nodes),extra))
                invalidate()
            flash('已发布，新草稿将使用此顺序。旧草稿可手动重新生成。')
            return redirect('/builder')
        result = preview(g.db,g.agent,sample,(nodes,extra))
    return present('builder.html',nodes=nodes,labels=NODES,extra=extra,sample=sample,result=result)


@console.get('/dashboard')
def dashboard():
    days = request.args.get('days',7,type=int)
    if days not in (7,14,30):
        abort(400)
    today = now().date()
    dates = [(today-timedelta(days=i)).isoformat() for i in reversed(range(days))]
    scope = 'c.tenant_id=?'
    args = [g.tenant]
    if g.role=='manager':
        scope += ' AND u.team=?'
        args.append(g.user['team'])
    elif g.role!='admin':
        scope += ' AND c.owner=?'
        args.append(g.owner)
    join = ' FROM customer c LEFT JOIN member u ON u.tenant_id=c.tenant_id AND u.email=c.owner '
    summary = g.db.execute("""SELECT c.owner,coalesce(u.name,c.owner) AS name,count(*) AS total,
        count(t.id) AS pending,count(CASE WHEN t.id IS NOT NULL AND c.due<? THEN 1 END) AS overdue"""
        +join+" LEFT JOIN task t ON t.customer_id=c.id AND t.state='pending' WHERE "+scope+
        ' GROUP BY c.owner,u.name ORDER BY overdue DESC,pending DESC',[dates[-1],*args]).fetchall()
    events = g.db.execute("""SELECT substr(m.approved_at,1,10) AS day,
        coalesce(d.status,'simulated') AS status,count(*) AS amount"""+join+
        """ JOIN task t ON t.customer_id=c.id JOIN message m ON m.task_id=t.id
        LEFT JOIN delivery d ON d.task_id=t.id WHERE """+scope+
        ' AND substr(m.approved_at,1,10) BETWEEN ? AND ? GROUP BY 1,2',
        [*args,dates[0],dates[-1]]).fetchall()
    trend = dict.fromkeys(dates,0)
    statuses = {}
    for row in events:
        trend[row['day']] += row['amount']
        statuses[row['status']] = statuses.get(row['status'],0)+row['amount']
    return present('dashboard.html',days=days,trend=trend,summary=summary,
                           statuses=statuses,peak=max(1,max(trend.values())))


@console.route('/platform',methods=['GET','POST'])
def platform():
    if not g.operator:
        abort(403)
    if request.method=='POST':
        tenant = request.form.get('tenant',type=int)
        seats = request.form.get('seats',type=int)
        plan = request.form['plan']
        reason = request.form['reason'].strip()
        paused = int('paused' in request.form)
        if (not tenant or tenant<=2 or tenant==g.tenant or not seats or not 1<=seats<=10000
                or plan not in ('试用版','团队版','企业版') or not 0<len(reason)<=160):
            abort(400)
        with g.db:
            if not g.db.execute('SELECT 1 FROM workspace WHERE id=?',(tenant,)).fetchone():
                abort(404)
            active = g.db.execute('SELECT count(*) FROM member WHERE tenant_id=? AND active=1',(tenant,)).fetchone()[0]
            if active>seats:
                abort(409,'席位不能低于已启用成员数量')
            old = subscription(g.db,tenant)
            g.db.execute('INSERT INTO subscription VALUES(?,?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET plan=excluded.plan,seats=excluded.seats,paused=excluded.paused',(tenant,plan,seats,paused))
            if old['paused']!=paused:
                g.db.execute('UPDATE workspace SET revision=revision+1 WHERE id=?',(tenant,))
                g.db.execute("UPDATE task SET version=version+1 WHERE tenant_id=? AND state='pending'",(tenant,))
            g.db.execute("""INSERT INTO operation(tenant_id,operator_id,changed_at,previous,current,reason)
                         VALUES(?,?,?,?,?,?)""",(tenant,g.user['id'],now().isoformat(timespec='seconds'),
                         f"{old['plan']} / {old['seats']} / {old['paused']}",f'{plan} / {seats} / {paused}',reason))
        flash('企业设置已保存，操作已记录。')
        return redirect('/platform')
    rows = g.db.execute("""SELECT w.id,w.name,coalesce(s.plan,'试用版') AS plan,
        coalesce(s.seats,10) AS seats,coalesce(s.paused,0) AS paused,
        (SELECT count(*) FROM member WHERE tenant_id=w.id AND active=1) AS used,
        (SELECT count(*) FROM message WHERE tenant_id=w.id) AS approvals
        FROM workspace w LEFT JOIN subscription s ON s.tenant_id=w.id WHERE w.id>2 ORDER BY w.id""")
    return present('platform.html',rows=rows,logs=g.db.execute('SELECT * FROM operation ORDER BY id DESC LIMIT 30'))
