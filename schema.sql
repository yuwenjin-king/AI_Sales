CREATE TABLE IF NOT EXISTS customer (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, owner TEXT NOT NULL,
 company TEXT NOT NULL, contact TEXT NOT NULL, email TEXT NOT NULL,
 due TEXT, note TEXT NOT NULL, blocked INTEGER NOT NULL DEFAULT 0,
 UNIQUE(tenant_id,email), UNIQUE(tenant_id,id)
);
CREATE TABLE IF NOT EXISTS task (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, customer_id INTEGER NOT NULL,
 subject TEXT NOT NULL, body TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL CHECK(state IN ('pending','cancelled','simulated','approved')),
 FOREIGN KEY(tenant_id,customer_id) REFERENCES customer(tenant_id,id),
 UNIQUE(tenant_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON task(tenant_id,customer_id) WHERE state='pending';
CREATE TABLE IF NOT EXISTS message (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, task_id INTEGER NOT NULL UNIQUE,
 approver TEXT NOT NULL, recipient TEXT NOT NULL, subject TEXT NOT NULL,
 body TEXT NOT NULL, version INTEGER NOT NULL, approved_at TEXT NOT NULL,
 FOREIGN KEY(tenant_id,task_id) REFERENCES task(tenant_id,id)
);

CREATE TABLE IF NOT EXISTS workspace (
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
 agent TEXT NOT NULL DEFAULT '销售跟进专员', tone TEXT NOT NULL DEFAULT '专业',
 enabled INTEGER NOT NULL DEFAULT 1, model TEXT NOT NULL DEFAULT '',
 revision INTEGER NOT NULL DEFAULT 1
);
INSERT OR IGNORE INTO workspace(id,name) VALUES(1,'云帆科技'),(2,'星河软件');
CREATE TABLE IF NOT EXISTS member (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES workspace(id),
 email TEXT NOT NULL UNIQUE, name TEXT NOT NULL, password_hash TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('admin','sales','manager')),
 team TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, epoch INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS insight (
 task_id INTEGER PRIMARY KEY REFERENCES task(id), source TEXT NOT NULL,
 summary TEXT NOT NULL, recommendation TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flow (
 tenant_id INTEGER PRIMARY KEY REFERENCES workspace(id),
 scheduled INTEGER NOT NULL DEFAULT 0, at_time TEXT NOT NULL DEFAULT '09:00',
 gap INTEGER NOT NULL DEFAULT 7 CHECK(gap BETWEEN 1 AND 90),
 live INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS run (
 tenant_id INTEGER REFERENCES workspace(id), day TEXT, started TEXT, created INTEGER,
 PRIMARY KEY(tenant_id,day)
);
CREATE TABLE IF NOT EXISTS article (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES workspace(id),
 title TEXT NOT NULL, keyword TEXT NOT NULL, content TEXT NOT NULL, published INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS citation (
 task_id INTEGER PRIMARY KEY REFERENCES task(id), article_id INTEGER REFERENCES article(id)
);
CREATE TABLE IF NOT EXISTS delivery (
 task_id INTEGER PRIMARY KEY REFERENCES task(id), sender TEXT NOT NULL,
 status TEXT NOT NULL, revision INTEGER, epoch INTEGER, gap INTEGER,
 updated TEXT NOT NULL, reference TEXT UNIQUE NOT NULL, resolution TEXT
);
CREATE INDEX IF NOT EXISTS delivery_status ON delivery(status);

CREATE TABLE IF NOT EXISTS pipeline (
 tenant_id INTEGER PRIMARY KEY REFERENCES workspace(id),
 nodes TEXT NOT NULL, extra TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS specialist (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES workspace(id),
 name TEXT NOT NULL, keyword TEXT NOT NULL COLLATE NOCASE, tone TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1,
 UNIQUE(tenant_id,keyword), UNIQUE(tenant_id,name)
);
CREATE TABLE IF NOT EXISTS assignment (
 task_id INTEGER PRIMARY KEY REFERENCES task(id), agent_name TEXT NOT NULL,
 specialist_id INTEGER REFERENCES specialist(id)
);
CREATE TABLE IF NOT EXISTS subscription (
 tenant_id INTEGER PRIMARY KEY REFERENCES workspace(id), plan TEXT NOT NULL,
 seats INTEGER NOT NULL CHECK(seats>0), paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS operation (
 id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES workspace(id),
 operator_id INTEGER REFERENCES member(id), changed_at TEXT NOT NULL,
 previous TEXT NOT NULL, current TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operator (
 member_id INTEGER PRIMARY KEY REFERENCES member(id)
);

CREATE TABLE IF NOT EXISTS portrait (
 tenant_id INTEGER NOT NULL, customer_id INTEGER PRIMARY KEY, industry TEXT NOT NULL,
 scale TEXT NOT NULL, needs TEXT NOT NULL, obstacle TEXT NOT NULL,
 FOREIGN KEY(tenant_id,customer_id) REFERENCES customer(tenant_id,id)
);
CREATE TABLE IF NOT EXISTS deal (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, customer_id INTEGER NOT NULL,
 title TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents>=0), expected TEXT NOT NULL,
 stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 5),
 version INTEGER NOT NULL DEFAULT 1, created TEXT NOT NULL,
 FOREIGN KEY(tenant_id,customer_id) REFERENCES customer(tenant_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_deal ON deal(customer_id) WHERE stage<4;
CREATE INDEX IF NOT EXISTS deal_scope ON deal(tenant_id,customer_id,id);
CREATE TABLE IF NOT EXISTS milestone (
 id INTEGER PRIMARY KEY, deal_id INTEGER NOT NULL REFERENCES deal(id), stage INTEGER NOT NULL,
 cents INTEGER NOT NULL, expected TEXT NOT NULL, actor TEXT NOT NULL, stamp TEXT NOT NULL,
 note TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deal_history ON milestone(deal_id,id);
CREATE TABLE IF NOT EXISTS bill (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES workspace(id),
 period TEXT NOT NULL, plan TEXT NOT NULL, seats INTEGER NOT NULL,
 price INTEGER NOT NULL CHECK(price>=0), state TEXT NOT NULL CHECK(state IN ('open','paid','void')),
 issued TEXT NOT NULL, issuer INTEGER NOT NULL REFERENCES member(id),
 updated TEXT, operator_id INTEGER REFERENCES member(id), memo TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_bill ON bill(tenant_id,period) WHERE state!='void';

CREATE TABLE IF NOT EXISTS branch_rule (
 tenant_id INTEGER PRIMARY KEY REFERENCES workspace(id),
 definition TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS execution (
 id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, task_id INTEGER NOT NULL,
 version INTEGER NOT NULL, revision INTEGER NOT NULL, created TEXT NOT NULL,
 steps TEXT NOT NULL, FOREIGN KEY(tenant_id,task_id) REFERENCES task(tenant_id,id),
 UNIQUE(task_id,version)
);
