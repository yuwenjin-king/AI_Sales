from responses import present
import os
import re
import smtplib
from storage import connect, Postgres
import ssl
import threading
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, g, redirect, request

from crm import scan

automation = Blueprint('automation', __name__)
TZ = ZoneInfo('Asia/Shanghai')
LABEL = {'queued':'等待发送','sending':'提交中','accepted':'渠道已受理','unknown':'待核对',
         'failed':'发送失败','cancelled':'已撤销','simulated':'模拟发送'}


def now():
    return datetime.now(TZ)


def migrate(db, schema):
    if isinstance(db,Postgres):
        return db.init(schema)
    # Rebuild the old CHECK constraint while preserving task IDs and all references.
    old = db.execute("SELECT sql FROM sqlite_master WHERE name='task'").fetchone()
    if old and "'approved'" not in old[0]:
        definition = old[0].replace("'simulated'", "'simulated','approved'")
        db.execute('PRAGMA foreign_keys=OFF')
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(definition.replace('TABLE task', 'TABLE task_v3'))
            db.execute('INSERT INTO task_v3 SELECT * FROM task')
            db.execute('DROP TABLE task')
            db.execute('ALTER TABLE task_v3 RENAME TO task')
            db.execute("CREATE UNIQUE INDEX one_pending ON task(tenant_id,customer_id) WHERE state='pending'")
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('任务关联校验失败')
    db.executescript(schema)
    db.execute('PRAGMA foreign_keys=ON')


def settings(db, tenant):
    return db.execute('SELECT * FROM flow WHERE tenant_id=?',(tenant,)).fetchone() or {
        'scheduled':0,'at_time':'09:00','gap':7,'live':0}


def valid_address(value):
    return bool(re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",value))


def sender(tenant):
    address = os.getenv('SALES_SMTP_FROM','')
    if (tenant > 2 and os.getenv('SALES_SMTP_TENANT') == str(tenant)
            and os.getenv('SALES_SMTP_HOST') and valid_address(address)):
        return address
    return ''


def invalidate():
    g.db.execute('UPDATE workspace SET revision=revision+1 WHERE id=?',(g.tenant,))
    g.db.execute("UPDATE task SET version=version+1 WHERE tenant_id=? AND state='pending'",(g.tenant,))


@automation.route('/workflow',methods=['GET','POST'])
def workflow():
    if request.method == 'POST':
        if g.role != 'admin':
            abort(403)
        at = request.form['at_time']
        gap = request.form.get('gap',type=int)
        live = 'live' in request.form
        if (not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',at) or not gap
                or not 1 <= gap <= 90 or (live and not g.sender)):
            abort(400)
        with g.db:
            g.db.execute('INSERT INTO flow VALUES(?,?,?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET scheduled=excluded.scheduled,at_time=excluded.at_time,gap=excluded.gap,live=excluded.live',
                         (g.tenant,int('scheduled' in request.form),at,gap,int(live)))
            invalidate()
        flash('流程已更新，未提交的旧审批将被拦截。')
        return redirect('/workflow')
    runs = g.db.execute('SELECT * FROM run WHERE tenant_id=? ORDER BY day DESC LIMIT 10',
                        (g.tenant,)).fetchall()
    return present('workflow.html',runs=runs)


@automation.route('/knowledge',methods=['GET','POST'])
def knowledge():
    if request.method == 'POST':
        if g.role != 'admin':
            abort(403)
        with g.db:
            if 'id' in request.form:
                aid = request.form.get('id',type=int)
                if not g.db.execute('UPDATE article SET published=1-published WHERE tenant_id=? AND id=?',
                                    (g.tenant,aid)).rowcount:
                    abort(404)
                # Never allow a pending draft to quote a withdrawn article.
                g.db.execute("""UPDATE task SET state='cancelled' WHERE tenant_id=? AND state='pending'
                             AND id IN (SELECT task_id FROM citation WHERE article_id=?)""",(g.tenant,aid))
                invalidate()
            else:
                fields = [request.form[k].strip() for k in ('title','keyword','content')]
                if not all(0 < len(v) <= n for v,n in zip(fields,[60,30,500])):
                    abort(400)
                g.db.execute('INSERT INTO article(tenant_id,title,keyword,content) VALUES(?,?,?,?)',
                             (g.tenant,*fields))
        return redirect('/knowledge')
    rows = g.db.execute("""SELECT * FROM article WHERE tenant_id=? AND (published=1 OR ?='admin')
                         ORDER BY id DESC""",(g.tenant,g.role)).fetchall()
    return present('knowledge.html',articles=rows)


def schedule(db, stamp):
    day = stamp.date().isoformat()
    with db:
        db.execute('BEGIN IMMEDIATE')
        workspaces = db.execute("""SELECT w.id,w.tone FROM workspace w JOIN flow f ON f.tenant_id=w.id
            WHERE w.enabled=1 AND NOT EXISTS(
            SELECT 1 FROM subscription WHERE tenant_id=w.id AND paused=1) AND f.scheduled=1 AND f.at_time<=?
            AND NOT EXISTS(SELECT 1 FROM run WHERE tenant_id=w.id AND day=?)""",
            (stamp.strftime('%H:%M'),day)).fetchall()
        for ws in workspaces:
            members = db.execute("""SELECT name,email FROM member WHERE active=1
                AND role!='manager' AND tenant_id=?""",(ws['id'],)).fetchall()
            total = sum(scan(db,ws['id'],m['email'],day,m['name'],ws['tone']) for m in members)
            db.execute('INSERT INTO run VALUES(?,?,?,?)',(ws['id'],day,stamp.strftime('%H:%M'),total))


def enqueue(db, tid, address, revision, epoch, gap):
    db.execute("""INSERT INTO delivery(task_id,sender,status,revision,epoch,gap,updated,reference)
                  VALUES(?,?,'queued',?,?,?,?,?)""",
               (tid,address,revision,epoch,gap,now().isoformat(),make_msgid(domain=address.split('@')[1])))


def smtp(row):
    mail = EmailMessage()
    mail['From'],mail['To'] = row['sender'],row['recipient']
    mail['Subject'],mail['Message-ID'] = row['subject'],row['reference']
    mail.set_content(row['body'])
    with smtplib.SMTP_SSL(os.environ['SALES_SMTP_HOST'],465,timeout=15,
                          context=ssl.create_default_context()) as conn:
        if os.getenv('SALES_SMTP_USER'):
            conn.login(os.environ['SALES_SMTP_USER'],os.environ['SALES_SMTP_PASSWORD'])
        conn.send_message(mail,from_addr=row['sender'],to_addrs=[row['recipient']])


def finish(db, row, status, stamp, resolution=None):
    db.execute('UPDATE delivery SET status=?, updated=?, resolution=? WHERE task_id=?',
               (status,stamp.isoformat(),resolution,row['task_id']))
    if status == 'accepted':
        due = (stamp.date()+timedelta(days=row['gap'])).isoformat()
        db.execute('UPDATE customer SET due=? WHERE id=? AND blocked=0 AND due<=?',
                   (due,row['customer_id'],stamp.date().isoformat()))


def dispatch(db):
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""UPDATE delivery SET status='unknown' WHERE status='sending' AND updated<?""",
                   ((now()-timedelta(minutes=5)).isoformat(),))
        row = db.execute("""SELECT d.*,m.recipient,m.subject,m.body,t.customer_id,t.tenant_id,
            w.enabled,w.revision AS current_revision,c.blocked,c.email,u.active,u.epoch AS current_epoch
            FROM delivery d JOIN message m ON m.task_id=d.task_id JOIN task t ON t.id=d.task_id
            JOIN workspace w ON w.id=t.tenant_id JOIN customer c ON c.id=t.customer_id
            LEFT JOIN member u ON u.tenant_id=w.id AND u.email=c.owner AND u.email=m.approver
            WHERE d.status='queued' ORDER BY d.updated LIMIT 1""").fetchone()
        if not row:
            return False
        if (db.execute('SELECT 1 FROM subscription WHERE tenant_id=? AND paused=1',(row['tenant_id'],)).fetchone()
                or not row['enabled'] or not row['active'] or row['blocked'] or row['email']!=row['recipient']
                or row['epoch']!=row['current_epoch'] or row['revision']!=row['current_revision']
                or sender(row['tenant_id'])!=row['sender']):
            finish(db,row,'cancelled',now())
            return True
        finish(db,row,'sending',now())
    try:
        smtp(row)
        status = 'accepted'
    except (smtplib.SMTPRecipientsRefused,smtplib.SMTPAuthenticationError,
            smtplib.SMTPSenderRefused,smtplib.SMTPDataError):
        status = 'failed'
    except (OSError,ValueError,KeyError):
        status = 'unknown'
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM delivery WHERE task_id=? AND status='sending'",
                      (row['task_id'],)).fetchone():
            finish(db,row,status,now())
    return True


@automation.route('/outbox',methods=['GET','POST'])
def outbox():
    if g.role=='manager':
        abort(403)
    query = """SELECT m.*,t.customer_id,c.company,d.status,d.gap,d.reference,d.sender,d.resolution
        FROM message m JOIN task t ON t.id=m.task_id JOIN customer c ON c.id=t.customer_id
        LEFT JOIN delivery d ON d.task_id=t.id WHERE m.tenant_id=? AND m.approver=?"""
    if request.method=='POST':
        row = g.db.execute(query+' AND t.id=?',(*g.scope,request.form.get('id',type=int))).fetchone()
        status = request.form['status']
        if not row or (row['status'],status) not in {
                ('unknown','accepted'),('unknown','failed'),('queued','cancelled')}:
            abort(409)
        with g.db:
            finish(g.db,row,status,now(),g.owner+' · '+now().isoformat(timespec='seconds'))
        return redirect('/outbox')
    return present('outbox.html',rows=g.db.execute(query+' ORDER BY m.id DESC',g.scope))


def start_worker(app):
    def loop():
        while True:
            db = None
            try:
                db = connect(app.config['DATABASE'])
                schedule(db,now())
                for _ in range(20):
                    if not dispatch(db):
                        break
            except Exception:
                app.logger.exception('后台任务异常')
            finally:
                if db is not None:
                    db.close()
            threading.Event().wait(30)
    threading.Thread(target=loop,daemon=True,name='sales-worker').start()
