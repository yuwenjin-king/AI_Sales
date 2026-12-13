import csv
import io
import re
from datetime import date, datetime
from zipfile import ZipFile

from engine import plan, assemble, record
from assistant_service import local_draft
from openpyxl import load_workbook

FIELDS = ['公司', '联系人', '邮箱', '跟进日期', '沟通摘要']


def rows_from(file):
    data = file.read()
    if file.filename.lower().endswith('.xlsx'):
        with ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 30_000_000:
                raise ValueError
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            yield from book.active.values
        finally:
            book.close()
    elif file.filename.lower().endswith('.csv'):
        yield from csv.reader(io.StringIO(data.decode('utf-8-sig')), strict=True)
    else:
        raise ValueError


def parse_import(file):
    rows = rows_from(file)
    if list(next(rows, ())) != FIELDS:
        raise ValueError
    valid, errors = [], []
    for number, row in enumerate(rows, 2):
        if number > 5001:
            raise ValueError
        if len(row) != 5:
            errors.append(number)
            continue
        company, contact, email, due, note = [
            str(v if v is not None else '').strip() for v in row
        ]
        if isinstance(row[3], datetime):
            due = row[3].date().isoformat()
        try:
            due = date.fromisoformat(due).isoformat()
        except ValueError:
            errors.append(number)
            continue
        if not (company and contact and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email)):
            errors.append(number)
            continue
        valid.append((company, contact, email.lower(), due, note))
    return valid, errors


def scan(db, tenant, owner, today, name=None, tone="专业"):
    customers = db.execute('''SELECT * FROM customer WHERE tenant_id=? AND owner=?
                              AND blocked=0 AND due<=?
        AND coalesce((SELECT stage FROM deal WHERE customer_id=customer.id AND tenant_id=customer.tenant_id
                      ORDER BY id DESC LIMIT 1),0)<4
        AND NOT EXISTS (SELECT 1 FROM task t LEFT JOIN delivery d ON d.task_id=t.id
            WHERE t.customer_id=customer.id AND (t.state='pending' OR d.status IN ('queued','sending','unknown')))''', (tenant, owner, today))
    count = 0
    default = db.execute('SELECT id,agent,tone FROM workspace WHERE id=?',(tenant,)).fetchone()
    for c in customers:
        program = plan(db,default,c)
        subject, body, topic, step = local_draft(c, name or owner, program[0][2])
        body, article, steps = assemble(db,tenant,c['note'],body,program,'本地规则')
        cursor = db.execute("""INSERT INTO task(tenant_id,customer_id,subject,body,state)
                               VALUES(?,?,?,?,'pending') ON CONFLICT DO NOTHING RETURNING id""",
                            (tenant, c['id'], subject, body))
        inserted = cursor.fetchone()
        if inserted:
            db.execute("INSERT INTO insight VALUES(?,?,?,?)",
                       (inserted[0], '本地规则', topic, step))
            record(db,tenant,inserted[0],1,program,steps)
            cite(db,inserted[0],article)
            count += 1
    return count


def cite(db, tid, article):
    db.execute('DELETE FROM citation WHERE task_id=?',(tid,))
    if article:
        db.execute('INSERT INTO citation VALUES(?,?)',(tid,article['id']))
