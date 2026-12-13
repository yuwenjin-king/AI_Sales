from responses import present
import re
from storage import INTEGRITY_ERRORS
import requests
from flask import Blueprint, abort, flash, g, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from crm import cite
from engine import plan, assemble, record
from console import seats_full
from assistant_service import generate, models

enterprise = Blueprint('enterprise', __name__)


def account():
    email = request.form.get('email','').strip().lower()
    password = request.form.get('password','')
    name = request.form.get('name','').strip()
    if not (re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',email)
            and 8 <= len(password) <= 128 and 0 < len(name) <= 40):
        abort(400, '请填写姓名、邮箱和 8 至 128 位密码')
    return email, name, generate_password_hash(password)


def sign_in(uid, epoch):
    session.clear()
    session.update(uid=uid, epoch=epoch)
    return redirect('/')


@enterprise.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'GET':
        return present('login.html')
    user = g.db.execute('SELECT * FROM member WHERE email=? AND active=1',
                        (request.form['email'].strip().lower(),)).fetchone()
    if user and check_password_hash(user['password_hash'], request.form['password']):
        return sign_in(user['id'], user['epoch'])
    flash('账号不可用或密码错误')
    return redirect('/login')


@enterprise.post('/register')
def register():
    company = request.form['company'].strip()
    if not 0 < len(company) <= 60:
        abort(400)
    fields = account()
    try:
        with g.db:
            tenant = g.db.execute('INSERT INTO workspace(name) VALUES(?) RETURNING id',(company,)).fetchone()[0]
            uid = g.db.execute("""INSERT INTO member(tenant_id,email,name,password_hash,role,team)
                                VALUES(?,?,?,?,'admin','销售一组') RETURNING id""",(tenant,*fields)).fetchone()[0]
    except INTEGRITY_ERRORS:
        flash('该邮箱已注册，请登录')
        return redirect('/login?register=1')
    return sign_in(uid,1)


@enterprise.post('/logout')
def logout():
    session.clear()
    return redirect('/login')


@enterprise.route('/team', methods=['GET','POST'])
def team():
    if g.role not in ('admin','manager'):
        abort(403)
    if request.method == 'POST':
        if g.role != 'admin':
            abort(403)
        if seats_full(g.db,g.tenant):
            abort(409,'席位已满，请先停用成员或调整套餐')
        role = request.form['role']
        group = request.form['team'].strip()
        if role not in ('sales','manager') or not 0 < len(group) <= 40:
            abort(400)
        try:
            with g.db:
                g.db.execute("""INSERT INTO member(tenant_id,email,name,password_hash,role,team)
                                VALUES(?,?,?,?,?,?)""",(g.tenant,*account(),role,group))
            flash('已添加成员')
        except INTEGRITY_ERRORS:
            flash('该邮箱已被使用')
        return redirect('/team')
    members = g.db.execute("""SELECT m.id,m.name,m.email,m.role,m.active,m.team,
        count(c.id) AS total, count(t.id) AS pending
        FROM member m LEFT JOIN customer c ON c.tenant_id=m.tenant_id AND c.owner=m.email
        LEFT JOIN task t ON t.tenant_id=c.tenant_id AND t.customer_id=c.id AND t.state='pending'
        WHERE m.tenant_id=? AND (?='admin' OR m.team=?) GROUP BY m.id ORDER BY m.team,m.id""",
        (g.tenant,g.role,g.user['team'])).fetchall()
    return present('team.html',members=members)


@enterprise.post('/team/<int:uid>/toggle')
def toggle(uid):
    if g.role != 'admin':
        abort(403)
    with g.db:
        if seats_full(g.db,g.tenant) and g.db.execute(
                'SELECT 1 FROM member WHERE tenant_id=? AND id=? AND active=0',(g.tenant,uid)).fetchone():
            abort(409,'席位已满')
        if not g.db.execute("""UPDATE member SET active=1-active,epoch=epoch+1
                WHERE tenant_id=? AND id=? AND role!='admin'""",(g.tenant,uid)).rowcount:
            abort(404)
    return redirect('/team')


@enterprise.route('/agent', methods=['GET','POST'])
def agent():
    available = models() if g.user else []
    if request.method == 'POST':
        if g.role != 'admin':
            abort(403)
        name = request.form['agent'].strip()
        tone, model = request.form['tone'], request.form['model']
        if not 0 < len(name) <= 40 or tone not in ('专业','亲切') or model not in ['',*available]:
            abort(400)
        with g.db:
            g.db.execute("""UPDATE workspace SET agent=?,tone=?,model=?,enabled=?,revision=revision+1
                         WHERE id=?""",(name,tone,model,int('enabled' in request.form),g.tenant))
            g.db.execute("""UPDATE task SET version=version+1
                         WHERE tenant_id=? AND state='pending'""",(g.tenant,))
        flash('设置已更新。已有草稿保留，重新生成后应用新配置。')
        return redirect('/agent')
    staff = g.db.execute("""SELECT s.*,count(t.id) AS pending FROM specialist s
        LEFT JOIN assignment z ON z.specialist_id=s.id LEFT JOIN task t ON t.id=z.task_id AND t.state='pending'
        WHERE s.tenant_id=? GROUP BY s.id ORDER BY length(s.keyword) DESC,s.id""",(g.tenant,)).fetchall()
    return present('agent.html',models=available,staff=staff)


@enterprise.post('/api/v1/tasks/<int:tid>/generate')
@enterprise.post('/tasks/<int:tid>/generate')
def regenerate(tid):
    row = g.db.execute("""SELECT c.*,t.version FROM task t JOIN customer c
        ON c.tenant_id=t.tenant_id AND t.customer_id=c.id WHERE t.id=? AND c.tenant_id=?
        AND c.owner=? AND c.blocked=0 AND t.state='pending'""",(tid,*g.scope)).fetchone()
    if not row:
        abort(404)
    version = request.form.get('version',type=int)
    if version != row['version'] or not g.agent['enabled']:
        abort(409)
    try:
        program = plan(g.db,g.agent,row)
        subject,body,summary,step = generate(row,g.name,dict(g.agent,tone=program[0][2]))
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
        flash('生成失败，已保留原稿。请检查模型设置或手动编辑。')
        return redirect(f'/?task={tid}')
    with g.db:
        g.db.execute('BEGIN IMMEDIATE')
        if g.user and not g.db.execute('SELECT 1 FROM member WHERE id=? AND epoch=? AND active=1',
                                      (g.user['id'],session['epoch'])).fetchone():
            abort(403)
        body,article,steps = assemble(g.db,g.tenant,row['note'],body,program,g.agent['model'] or '本地规则')
        changed = g.db.execute("""UPDATE task SET subject=?,body=?,version=version+1
            WHERE tenant_id=? AND id=? AND version=? AND state='pending'""",
            (subject,body,g.tenant,tid,version))
        if not changed.rowcount:
            abort(409)
        record(g.db,g.tenant,tid,version+1,program,steps)
        cite(g.db,tid,article)
        g.db.execute('INSERT INTO insight VALUES(?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET source=excluded.source,summary=excluded.summary,recommendation=excluded.recommendation',
                     (tid,g.agent['model'] or '本地规则',summary,step))
    return redirect(f'/?task={tid}')
