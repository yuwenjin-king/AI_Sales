from responses import present
import click
import os
import secrets
from storage import connect
from gateway import configure
from api import api, register_views
from flask import jsonify, get_flashed_messages
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, g, redirect, request,
                   session)

from automation import (automation, migrate, settings, sender, enqueue, valid_address,
                        start_worker, LABEL)
from console import console, subscription
from enterprise import enterprise
from sales import sales
from crm import parse_import, scan

DEMO = {1: ('云帆科技', '林晓'), 2: ('星河软件', '陈安')}
TZ = ZoneInfo('Asia/Shanghai')


def now():
    return datetime.now(TZ)


def create_app(database=None):
    app = Flask(__name__)
    configure(app)
    app.register_blueprint(api)
    app.register_blueprint(sales)
    app.register_blueprint(console)
    app.register_blueprint(enterprise)
    app.register_blueprint(automation)
    app.jinja_env.globals['labels'] = LABEL
    app.config.update(SECRET_KEY=os.getenv("SALES_SECRET") or secrets.token_bytes(32), MAX_CONTENT_LENGTH=10*1024*1024,
                      SESSION_COOKIE_SAMESITE='Strict')
    path = database or os.getenv('SALES_DB_URL') or Path(app.instance_path) / 'demo.sqlite3'
    if isinstance(path,Path):
        path.parent.mkdir(parents=True, exist_ok=True)
    if str(path).startswith(('postgresql://','postgres://')):
        app.config['SESSION_COOKIE_NAME']='sales_pg_session'
    db = connect(path)
    app.config["DATABASE"] = path
    migrate(db, Path(app.root_path, 'schema.sql').read_text())
    if not database:
        today = now().date()
        for i, (company, contact, note, days) in enumerate([
            ('远山科技', '陈经理', '希望了解权限管理，约一次产品演示。', -2),
            ('南风设计', '李总', '上次讨论了团队协作，待确认参会人员。', 0),
            ('青禾制造', '周老师', '试用后收集团队意见。', 0),
            ('北辰物流', '吴经理', '下周确认试点范围。', 7)
        ]):
            db.execute('''INSERT INTO customer
                       (tenant_id,owner,company,contact,email,due,note) VALUES(1,?,?,?,?,?,?) ON CONFLICT DO NOTHING''',
                       (DEMO[1][1], company, contact, f'demo{i}@example.com',
                        (today + timedelta(days=days)).isoformat(), note))
        scan(db, 1, DEMO[1][1], today.isoformat())
        db.commit()
    db.close()

    @app.cli.command('operator')
    @click.argument('email')
    @click.option('--revoke',is_flag=True)
    def operator(email,revoke):
        connection = connect(path)
        with connection:
            row = connection.execute('SELECT id FROM member WHERE email=?',(email.strip().lower(),)).fetchone()
            if not row:
                raise click.ClickException('账号不存在')
            connection.execute('DELETE FROM operator WHERE member_id=?' if revoke else
                               'INSERT INTO operator VALUES(?) ON CONFLICT DO NOTHING',row)
            connection.execute('UPDATE member SET epoch=epoch+1 WHERE id=?',row)
        connection.close()
        click.echo('已撤销' if revoke else '已授予平台权限，请重新登录')

    @app.get('/studio/')
    def studio():
        return app.send_static_file('ui/index.html')

    @app.before_request
    def context():
        if request.endpoint in ('static','studio'):
            return
        g.token = session.setdefault('token', secrets.token_hex(24))
        if request.method == 'POST' and request.form.get('token') != g.token:
            abort(403, '页面已过期，请刷新后重试')
        g.db = connect(path)


        if request.method == 'POST' and request.endpoint not in ('enterprise.regenerate','sales.advice'):
            g.db.execute('BEGIN IMMEDIATE')
        if request.endpoint=='api.health':
            return
        g.user = None
        if 'uid' in session:
            g.user = g.db.execute("""SELECT * FROM member WHERE id=? AND active=1 AND epoch=?""",
                                  (session['uid'],session['epoch'])).fetchone()
            if not g.user:
                session.clear()
                return redirect('/login')
            g.tenant, g.owner = g.user['tenant_id'],g.user['email']
            g.role, g.name = g.user['role'],g.user['name']
        else:
            g.tenant = session.get('tenant',1)
            if g.tenant not in DEMO:
                abort(403)
            g.role = 'demo'
            g.name = g.owner = DEMO[g.tenant][1]
        g.operator = bool(g.user and g.db.execute('SELECT 1 FROM operator WHERE member_id=?',
                                                (g.user['id'],)).fetchone())
        g.plan = subscription(g.db,g.tenant)
        if g.plan['paused'] and request.endpoint not in {
                'enterprise.logout','enterprise.login','static'}:
            return present('paused.html'),403
        g.scope = (g.tenant,g.owner)
        g.agent = g.db.execute('SELECT * FROM workspace WHERE id=?',(g.tenant,)).fetchone()
        g.company = g.agent['name']
        g.flow = settings(g.db,g.tenant)
        g.sender = sender(g.tenant)
        if g.role == 'manager' and request.endpoint in {
                'home','run_scan','upload','update','approve','enterprise.regenerate'}:
            if request.method == 'GET' and not request.path.startswith('/api/v1/'):
                return redirect('/team')
            abort(403)
        if not g.agent['enabled'] and request.endpoint in {'run_scan','approve'}:
            abort(409,'数字员工已暂停')

    @app.errorhandler(409)
    @app.errorhandler(403)
    @app.errorhandler(400)
    def bad_input(error):
        default = {400:'请检查表单内容',403:'当前账号没有访问权限',409:'数据已变更，请刷新后重试'}
        message = error.description if not error.description.isascii() else default[error.code]
        return present('error.html',message=message),error.code

    @app.after_request
    def private(response):
        if request.path.startswith('/api/v1/'):
            if response.status_code in (301,302):
                if request.endpoint in ('enterprise.logout','enterprise.login','enterprise.register') and request.method=='POST':
                    notice = ' '.join(get_flashed_messages())
                    response = jsonify(message=notice or '账号状态已更新',authenticated='uid' in session)
                    if notice:
                        response.status_code=400
                elif response.location=='/login':
                    response = jsonify(message='登录已过期，请重新登录')
                    response.status_code=401
                else:
                    response = jsonify(message=' '.join(get_flashed_messages()) or '操作已完成',location=response.location)
            elif not response.is_json:
                status = response.status_code
                response = jsonify(message={400:'参数有误',403:'权限不足或页面已过期，请刷新',404:'任务不存在',
                                            409:'任务或配置已变更，请刷新'}.get(status,'服务暂不可用'))
                response.status_code=status
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.teardown_request
    def close(error):
        if 'db' in g:
            g.db.close()

    @app.post('/switch')
    def switch():
        if g.user:
            abort(403)
        session.clear()
        session['tenant'] = 3 - g.tenant
        return redirect('/')

    @app.get('/')
    @app.get('/customers')
    def home():
        customers = g.db.execute('''SELECT * FROM customer WHERE tenant_id=? AND owner=?
                                    ORDER BY due,id''', g.scope).fetchall()
        tasks = g.db.execute('''SELECT c.*, t.id AS tid,z.agent_name,t.subject,t.body,t.version,i.summary,i.recommendation,i.source,a.title AS citation,a.content AS excerpt
            FROM task t LEFT JOIN assignment z ON z.task_id=t.id LEFT JOIN insight i ON i.task_id=t.id
            LEFT JOIN citation x ON x.task_id=t.id LEFT JOIN article a ON a.id=x.article_id AND a.tenant_id=t.tenant_id
            JOIN customer c ON c.tenant_id=t.tenant_id AND c.id=t.customer_id
            WHERE c.tenant_id=? AND c.owner=? AND t.state='pending' ORDER BY c.due,t.id''',
                             g.scope).fetchall()
        messages = g.db.execute('''SELECT m.*,t.customer_id,d.status FROM message m LEFT JOIN delivery d ON d.task_id=m.task_id
            JOIN task t ON m.task_id=t.id AND m.tenant_id=t.tenant_id
            JOIN customer c ON t.customer_id=c.id AND c.tenant_id=t.tenant_id
            WHERE c.tenant_id=? AND c.owner=? ORDER BY m.id DESC''', g.scope).fetchall()
        current = next((t for t in tasks if t['tid']==request.args.get('task',type=int)),
                       tasks[0] if tasks else None)
        return present('home.html', customers=customers, tasks=tasks, messages=messages,
                               active=current, today=now().date().isoformat())

    @app.post('/import')
    def upload():
        try:
            rows, errors = parse_import(request.files['file'])
        except Exception:
            flash('无法读取，请按模板上传 CSV 或 XLSX，最多 5000 行。')
            return redirect('/customers')
        with g.db:
            count = g.db.executemany('''INSERT INTO customer
                (tenant_id,owner,company,contact,email,due,note) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(tenant_id,email) DO NOTHING''', [g.scope+r for r in rows]).rowcount
        flash(f'新增 {count}，重复 {len(rows)-count}，错误 {len(errors)}。' +
              (f'请检查行号 {errors[:10]}' if errors else ''))
        return redirect('/customers')

    @app.post('/api/v1/scan')
    @app.post('/scan')
    def run_scan():
        with g.db:
            count = scan(g.db, *g.scope, now().date().isoformat(), g.name, g.agent['tone'])
        flash(f'扫描完成，新增 {count} 条草稿。')
        return redirect('/')

    @app.post('/customers/<int:cid>/update')
    def update(cid):
        try:
            due = date.fromisoformat(request.form['due']).isoformat()
        except ValueError:
            abort(400)
        with g.db:
            changed = g.db.execute('''UPDATE customer SET due=?,note=?,blocked=?
                WHERE tenant_id=? AND owner=? AND id=? AND blocked=0''',
                (due, request.form['note'], int('block' in request.form), *g.scope, cid))
            if not changed.rowcount:
                abort(404)
            g.db.execute("UPDATE task SET state='cancelled' WHERE tenant_id=? AND customer_id=? AND state='pending'",
                         (g.tenant,cid))
            g.db.execute("""UPDATE delivery SET status='cancelled' WHERE status='queued' AND task_id IN
                (SELECT id FROM task WHERE tenant_id=? AND customer_id=?)""",(g.tenant,cid))
        flash('档案已更新，原待审草稿已撤销。')
        return redirect('/customers')

    @app.post('/api/v1/tasks/<int:tid>/approve')
    @app.post('/tasks/<int:tid>/approve')
    def approve(tid):
        subject, body = (request.form[key].strip() for key in ('subject','body'))
        if not subject or not body or request.form.get('confirm') != 'yes':
            abort(400)
        with g.db:
            row = g.db.execute('''SELECT t.*, c.email FROM task t JOIN customer c
                ON c.tenant_id=t.tenant_id AND c.id=t.customer_id
                WHERE c.tenant_id=? AND c.owner=? AND t.id=? AND c.blocked=0''',
                (*g.scope,tid)).fetchone()
            if not row:
                abort(404)
            if row['state']!='pending' or row['version']!=request.form.get('version',type=int):
                abort(409,'任务已变更，请返回工作台刷新')
            if g.flow['live']:
                if (not g.sender or request.form.get('sender')!=g.sender or
                        not valid_address(row['email']) or '\r' in subject or '\n' in subject):
                    abort(400,'请核对发件账号、收件地址与主题')
            version = row['version'] + int((subject,body)!=(row['subject'],row['body']))
            g.db.execute('''INSERT INTO message
                (tenant_id,task_id,approver,recipient,subject,body,version,approved_at)
                VALUES(?,?,?,?,?,?,?,?)''',
                (g.tenant,tid,g.owner,row['email'],subject,body,version,now().isoformat(timespec='seconds')))
            if g.flow['live']:
                g.db.execute("UPDATE task SET state='approved',version=? WHERE id=?", (version,tid))
                enqueue(g.db,tid,g.sender,g.agent['revision'],g.user['epoch'],g.flow['gap'])
                flash('已批准，请在发件箱核对提交结果。')
                return redirect('/outbox')
            g.db.execute("UPDATE task SET state='simulated',version=? WHERE id=?", (version,tid))
            g.db.execute('UPDATE customer SET due=? WHERE tenant_id=? AND id=?',
                         ((now().date()+timedelta(days=g.flow['gap'])).isoformat(),g.tenant,row['customer_id']))
        flash(f"已模拟发送并写入档案，{g.flow['gap']} 天后再次提醒。未实际外发。")
        return redirect('/')
    register_views(app)
    return app


if __name__ == '__main__':
    app = create_app()
    start_worker(app)
    app.run(host=os.getenv('SALES_BIND','127.0.0.1'), port=int(os.getenv('PORT', '5088')))
