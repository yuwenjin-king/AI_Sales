from responses import present
from datetime import date
from decimal import Decimal
import re
from storage import INTEGRITY_ERRORS
import requests

from flask import Blueprint, abort, flash, g, redirect, request

from assistant_service import analyse, sales_advice
from automation import now
from console import subscription

sales = Blueprint('sales', __name__)
STAGES = ('需求确认','方案演示','商务报价','签约洽谈','赢单','输单')
ACTIONS = ('确认使用场景、决策人及采购时间。','约定演示时间，核对验收标准和参与人员。',
           '核对采购范围、预算和报价有效期。','确认合同审批节点及预计签约时间。',
           '安排交付交接，停止售前跟进。','记录流失原因，停止常规跟进。')


@sales.app_template_filter('yuan')
def yuan(cents):
    return f'{cents//100:,}.{cents%100:02d}'


def money(field):
    raw = request.form.get(field,'').strip()
    if not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,2})?',raw):
        abort(400,'金额必须为非负数字，最多两位小数')
    return int(Decimal(raw)*100)


def field(key,limit,required=False):
    value = request.form.get(key,'').strip()
    if (required and not value) or len(value)>limit:
        abort(400,'请检查必填项和文本长度')
    return value


def owned(cid):
    if g.role=='manager':
        abort(403)
    row = g.db.execute('SELECT * FROM customer WHERE tenant_id=? AND owner=? AND id=?',
                       (*g.scope,cid)).fetchone()
    if not row:
        abort(404)
    return row


def invalidate_contact(cid):
    g.db.execute("UPDATE task SET state='cancelled' WHERE customer_id=? AND tenant_id=? AND state='pending'",
                 (cid,g.tenant))
    g.db.execute("""UPDATE delivery SET status='cancelled',updated=? WHERE status='queued'
                 AND task_id IN (SELECT id FROM task WHERE customer_id=? AND tenant_id=?)""",
                 (now().isoformat(),cid,g.tenant))


@sales.route('/profile/<int:cid>',methods=['GET','POST'])
def profile(cid):
    customer = owned(cid)
    advice = None
    if request.method=='POST' and request.endpoint!='sales.advice':
        values = [field(k,n) for k,n in [('industry',50),('scale',50),('needs',500),('obstacle',300)]]
        with g.db:
            g.db.execute('INSERT INTO portrait VALUES(?,?,?,?,?,?) ON CONFLICT(customer_id) DO UPDATE SET tenant_id=excluded.tenant_id,industry=excluded.industry,scale=excluded.scale,needs=excluded.needs,obstacle=excluded.obstacle',(g.tenant,cid,*values))
        flash('客户画像已保存，仅作内部参考。')
        return redirect(f'/profile/{cid}')
    info = g.db.execute('SELECT * FROM portrait WHERE tenant_id=? AND customer_id=?',(g.tenant,cid)).fetchone()
    deals = g.db.execute('SELECT * FROM deal WHERE tenant_id=? AND customer_id=? ORDER BY id DESC',
                         (g.tenant,cid)).fetchall()
    history = g.db.execute("""SELECT h.*,d.title FROM milestone h JOIN deal d ON d.id=h.deal_id
               WHERE d.tenant_id=? AND d.customer_id=? ORDER BY h.id DESC""",(g.tenant,cid)).fetchall()
    insight = g.db.execute("""SELECT i.*,t.id AS tid FROM task t JOIN insight i ON i.task_id=t.id
        WHERE t.tenant_id=? AND t.customer_id=? AND t.state='pending'""",(g.tenant,cid)).fetchone()
    latest = deals[0] if deals else None
    tips = []
    today = now().date().isoformat()
    if customer['blocked']:
        tips.append('客户已拒收，请勿联系。')
    elif latest and latest['stage']>=4:
        tips.append(ACTIONS[latest['stage']])
    else:
        if latest and latest['expected']<today:
            tips.append('预计签约日已过，先核实项目是否继续，再更新日期。')
        if info and info['obstacle']:
            tips.append('优先解决已记录的阻碍：'+info['obstacle'])
        if latest:
            tips.append(ACTIONS[latest['stage']])
        if not info or not info['needs']:
            tips.append('补充客户的核心需求与成功标准。')
        if customer['due']<=today:
            tips.append('跟进已到期，请核对工作台待办。')
    if request.endpoint=='sales.advice':
        if customer['blocked'] or not g.agent['enabled'] or not g.agent['model'] or (latest and latest['stage']>=4):
            abort(409,'当前客户或模型不可用')
        try:
            advice = sales_advice(g.agent['model'],customer['note'],STAGES[latest['stage']] if latest else '未建商机')
        except (ValueError,TypeError,KeyError,IndexError,requests.RequestException):
            flash('模型暂不可用，请参考本地建议。')
    return present('profile.html',advice=advice,c=customer,info=info or {},latest=latest,
                           history=history,tips=tips,stages=STAGES,insight=insight,
                           topic=analyse(customer['note'])[0])


@sales.post('/profile/<int:cid>/advice')
def advice(cid):
    return profile(cid)


@sales.post('/deals')
def save_deal():
    cid = request.form.get('customer_id',type=int)
    customer = owned(cid)
    ident = request.form.get('id',type=int)
    amount = money('amount')
    try:
        expected = date.fromisoformat(request.form['expected']).isoformat()
    except ValueError:
        abort(400)
    stamp = now().isoformat(timespec='seconds')
    with g.db:
        if 'id' not in request.form:
            if customer['blocked']:
                abort(409,'已禁联客户不能新建商机')
            title = field('title',80,True)
            stage = 0
            try:
                ident = g.db.execute("""INSERT INTO deal(tenant_id,customer_id,title,cents,expected,created)
                                        VALUES(?,?,?,?,?,?) RETURNING id""",(g.tenant,cid,title,amount,expected,stamp)).fetchone()[0]
            except INTEGRITY_ERRORS:
                abort(409,'已有进行中的商机')
        else:
            row = g.db.execute('SELECT * FROM deal WHERE id=? AND tenant_id=? AND customer_id=?',
                               (ident,g.tenant,cid)).fetchone()
            if not row:
                abort(404)
            stage = request.form.get('stage',type=int)
            if row['version']!=request.form.get('version',type=int) or row['stage']>=4:
                abort(409,'商机已变更，请刷新后检查')
            if stage not in (row['stage'],row['stage']+1,5):
                abort(400,'请按顺序推进或标记输单')
            g.db.execute('UPDATE deal SET stage=?,cents=?,expected=?,version=version+1 WHERE id=?',
                         (stage,amount,expected,ident))
        note = field('note',300,stage==5)
        g.db.execute('INSERT INTO milestone(deal_id,stage,cents,expected,actor,stamp,note) VALUES(?,?,?,?,?,?,?)',
                     (ident,stage,amount,expected,g.owner,stamp,note))
        invalidate_contact(cid)
    flash('商机已结单，停止常规跟进。' if stage>=4 else '商机已保存。旧待审和排队邮件已撤销，请重新扫描到期客户。')
    return redirect(f'/profile/{cid}')


@sales.get('/deals')
def funnel():
    scope = 'd.tenant_id=?'
    args = [g.tenant]
    if g.role=='manager':
        scope += ' AND u.team=?'
        args.append(g.user['team'])
    elif g.role!='admin':
        scope += ' AND c.owner=?'
        args.append(g.owner)
    rows = g.db.execute("""SELECT d.*,c.company,c.owner,coalesce(u.name,c.owner) AS person,
        (SELECT max(h.stage) FROM milestone h WHERE h.deal_id=d.id AND h.stage<5) AS reached
        FROM deal d JOIN customer c ON c.id=d.customer_id AND c.tenant_id=d.tenant_id
        LEFT JOIN member u ON u.email=c.owner AND u.tenant_id=c.tenant_id WHERE """+scope+
        ' ORDER BY d.stage>=4,d.expected,d.id',args).fetchall()
    selected = request.args.get('stage','all')
    if selected not in ('all','active','late','0','1','2','3','4','5'):
        abort(400)
    today = now().date().isoformat()
    active = [r for r in rows if r['stage']<4]
    late = [r for r in active if r['expected']<today]
    visible = {'all':rows,'active':active,'late':late}.get(selected,[r for r in rows if str(r['stage'])==selected])
    counts = [sum(r['reached']>=i for r in rows) for i in range(5)]
    closed = len(rows)-len(active)
    return present('deals.html',rows=visible,active=active,late=late,stages=STAGES,
        counts=counts,closed=closed,selected=selected,today=today,
        won=sum(r['cents'] for r in rows if r['stage']==4),
        customers=g.db.execute("""SELECT id,company FROM customer WHERE tenant_id=? AND owner=? AND blocked=0
        AND NOT EXISTS(SELECT 1 FROM deal WHERE customer_id=customer.id AND stage<4) ORDER BY company""",
        g.scope).fetchall() if g.role!='manager' else [])


@sales.route('/billing',methods=['GET','POST'])
def billing():
    if not g.operator and g.role!='admin':
        abort(403)
    month = now().strftime('%Y-%m')
    if request.method=='POST':
        if not g.operator:
            abort(403)
        stamp = now().isoformat(timespec='seconds')
        action = request.form['action']
        with g.db:
            if action=='issue':
                tenant = request.form.get('tenant',type=int)
                if not tenant or tenant<=2 or tenant==g.tenant or not g.db.execute(
                        'SELECT id FROM workspace WHERE id=?',(tenant,)).fetchone():
                    abort(400)
                plan = subscription(g.db,tenant)
                price = money('price')
                if (plan['seats']!=request.form.get('seats',type=int) or plan['plan']!=request.form['plan']
                        or request.form['period']!=month):
                    abort(409,'套餐、席位或账期已变化，请刷新后重试')
                try:
                    g.db.execute("""INSERT INTO bill(tenant_id,period,plan,seats,price,state,issued,issuer)
                        VALUES(?,?,?,?,?,'open',?,?)""",(tenant,month,plan['plan'],plan['seats'],price,stamp,g.user['id']))
                except INTEGRITY_ERRORS:
                    abort(409,'该企业本月已有有效账单')
            elif action in ('paid','void'):
                memo = field('memo',120,True)
                result = g.db.execute("""UPDATE bill SET state=?,memo=?,updated=?,operator_id=?
                    WHERE id=? AND state='open' AND tenant_id!=?""",
                    (action,memo,stamp,g.user['id'],request.form.get('id',type=int),g.tenant))
                if not result.rowcount:
                    abort(409,'该账单不可变更')
            else:
                abort(400)
        flash('已更新内部账单，没有执行扣款。')
        return redirect('/billing')
    bills = g.db.execute("""SELECT b.*,w.name FROM bill b JOIN workspace w ON w.id=b.tenant_id
               WHERE b.tenant_id=? OR ? ORDER BY b.id DESC""",(g.tenant,g.operator)).fetchall()
    totals = {s:sum(r['price']*r['seats'] for r in bills if r['state']==s and r['period']==month)
              for s in ('open','paid')}
    targets = g.db.execute("""SELECT w.name,w.id,coalesce(s.plan,'试用版') AS plan,coalesce(s.seats,10) AS seats
              FROM workspace w LEFT JOIN subscription s ON s.tenant_id=w.id WHERE w.id>2 AND w.id!=?
              AND NOT EXISTS(SELECT 1 FROM bill WHERE tenant_id=w.id AND period=? AND state!='void')""",
              (g.tenant,month)).fetchall() if g.operator else []
    return present('billing.html',month=month,bills=bills,targets=targets,totals=totals)
