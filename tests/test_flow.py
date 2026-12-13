import io
import os
import uuid
from storage import connect

import pytest
from openpyxl import Workbook

from app import create_app
from crm import FIELDS


@pytest.fixture
def client(tmp_path):
    target = os.getenv('SALES_TEST_POSTGRES')
    if not target:
        app = create_app(tmp_path/'test.db')
        app.testing = True
        yield app.test_client()
        return
    db = connect(target)
    schema = 'test_' + uuid.uuid4().hex
    with db:
        db.execute('CREATE SCHEMA ' + schema)
    try:
        app = create_app(target + '?options=-csearch_path%3D' + schema)
        app.testing = True
        yield app.test_client()
    finally:
        with db:
            db.execute('DROP SCHEMA ' + schema + ' CASCADE')
        db.close()


def post(client, url, **fields):
    client.get('/')
    with client.session_transaction() as session:
        fields['token'] = session['token']
    return client.post(url, data=fields)


def upload(client):
    raw = ','.join(FIELDS)+'\n测试客户,张总,test@example.com,2020-03-01,演示\n错误行,a,b,abc,c'
    return post(client, '/import', file=(io.BytesIO(raw.encode()),'test.csv'))


def prepare(client):
    upload(client)
    post(client,'/scan')
    post(client,'/scan')


def approve(client, version=1):
    return post(client,'/tasks/1/approve',version=version,subject='更新版',body='重新编辑正文',confirm='yes')


def test_import_scan_approve(client,tmp_path):
    prepare(client)
    upload(client)
    assert '重复 1，错误 1' in client.get('/customers').text
    assert approve(client,2).status_code == 409
    assert approve(client).status_code == 302
    assert approve(client).status_code == 409
    assert '重新编辑正文' in client.get('/customers').text
    db=connection(client)
    with db:
        assert db.execute('SELECT count(*) FROM task').fetchone()[0]==1
        assert tuple(db.execute('SELECT version,recipient FROM message').fetchone())==(2,'test@example.com')
    db.close()


def test_switch(client):
    prepare(client)
    post(client,'/switch')
    assert '测试客户' not in client.get('/customers').text
    assert approve(client).status_code == 404
    upload(client)
    assert '测试客户' in client.get('/customers').text


@pytest.mark.parametrize('blocked',[True,False])
def test_stale_after_update(client,blocked):
    prepare(client)
    post(client,'/customers/1/update',due='2020-01-01',note='新信息',**({'block':'on'} if blocked else {}))
    assert approve(client).status_code in (404,409)
    post(client,'/scan')
    assert ('新信息' in client.get('/').text) == (not blocked)


def test_excel(client):
    book=Workbook()
    book.active.append(FIELDS)
    book.active.append(['测试导入','小王','x@example.com','2020-01-01','摘要'])
    data=io.BytesIO()
    book.save(data)
    data.seek(0)
    post(client,'/import',file=(data,'test.xlsx'))
    assert '测试导入' in client.get('/customers').text


def test_confirmation(client):
    prepare(client)
    assert post(client,'/tasks/1/approve',version=1,subject='测试',body='正文').status_code==400
    assert client.post('/scan').status_code==403


def register(client, email='admin@example.org'):
    assert post(client,'/register',name='小云',company='测试企业',email=email,
                password='test-only-123').status_code == 302


def test_roles_and_deactivation(client):
    register(client)
    assert '团队管理' in client.get('/team').text
    for role, team in [('sales','甲组'),('manager','乙组')]:
        post(client,'/team',role=role,team=team,email=role+'@example.org',
             name=role,password='test-only-123')
    sales = client.application.test_client()
    manager = client.application.test_client()
    for member,role in [(sales,'sales'),(manager,'manager')]:
        post(member,'/login',email=role+'@example.org',password='test-only-123')
    assert sales.get('/team').status_code == 403
    assert post(sales,'/agent').status_code == 403
    assert post(manager,'/scan').status_code == 403
    assert 'sales@example.org' not in manager.get('/team').text
    assert 'manager@example.org' in manager.get('/team').text
    prepare(sales)
    assert '测试客户' not in client.get('/customers').text
    assert approve(client).status_code == 404
    assert post(client,'/team/2/toggle').status_code == 302
    assert sales.get('/').location == '/login'


def test_workspace_and_pause(client):
    prepare(client)
    register(client)
    assert '测试客户' not in client.get('/customers').text
    assert post(client,'/switch').status_code == 403
    prepare(client)
    assert '销售跟进专员' in client.get('/agent').text
    post(client,'/agent',agent='小帆',tone='亲切',model='')
    assert post(client,'/scan').status_code == 409
    assert post(client,'/tasks/2/approve').status_code == 409
    post(client,'/agent',agent='小帆',tone='亲切',model='',enabled='on')
    assert post(client,'/tasks/2/generate',version=1).status_code == 409
    assert post(client,'/tasks/2/generate',version=3).status_code == 302
    assert '你好呀' in client.get('/').text
    second = client.application.test_client()
    register(second,'second@example.org')
    assert '测试客户' not in second.get('/customers').text
    assert post(second,'/tasks/2/generate',version=4).status_code == 404


def test_model(client,monkeypatch):
    import requests
    import json
    monkeypatch.setenv('SALES_MODEL_URL','https://example.invalid/chat/completions')
    monkeypatch.setenv('SALES_MODELS','mock')
    register(client)
    post(client,'/agent',agent='小帆',tone='专业',model='mock',enabled='on')
    prepare(client)

    def fail(*args,**kwargs):
        raise requests.Timeout()
    monkeypatch.setattr(requests,'post',fail)
    post(client,'/tasks/1/generate',version=1)
    assert '已保留原稿' in client.get('/').text

    def success(url,**kwargs):
        assert kwargs['json']['messages'][1]['content'] == '演示'
        result = dict(subject='演示预约',body='请问下周是否方便？',summary='想看演示',recommendation='确认时间')
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({'choices':[{'message':{'content':json.dumps(result)}}]}).encode()
        return response
    monkeypatch.setattr(requests,'post',success)
    post(client,'/tasks/1/generate',version=1)
    assert '想看演示' in client.get('/').text
    assert approve(client).status_code == 409
    assert approve(client,2).status_code == 302


def connection(client):
    return connect(client.application.config['DATABASE'])


def test_knowledge_and_timer(client):
    from automation import schedule, now
    register(client)
    upload(client)
    post(client,'/knowledge',title='产品手册',keyword='演示',content='支持多终端同步。')
    assert '草稿' in client.get('/knowledge').text
    post(client,'/knowledge',id=1)
    post(client,'/workflow',scheduled='on',gap=3,at_time='09:00')
    db = connection(client)
    stamp = now().replace(hour=9,minute=0)
    schedule(db,stamp.replace(hour=8))
    assert db.execute('SELECT count(*) FROM task').fetchone()[0] == 0
    schedule(db,stamp)
    schedule(db,stamp)
    assert '新增 1 条草稿' in client.get('/workflow').text
    assert '支持多终端同步。' in client.get('/').text
    assert db.execute('SELECT count(*) FROM run').fetchone()[0] == 1
    other = client.application.test_client()
    register(other,'other@example.org')
    prepare(other)
    assert '支持多终端同步。' not in other.get('/').text
    assert post(other,'/knowledge',id=1).status_code == 404
    post(client,'/knowledge',id=1)
    assert approve(client).status_code == 409
    post(client,'/scan')
    assert '支持多终端同步。' not in client.get('/').text
    db.close()


def queue_live(client,monkeypatch):
    register(client)
    monkeypatch.setenv('SALES_SMTP_TENANT','3')
    monkeypatch.setenv('SALES_SMTP_HOST','smtp.example.invalid')
    monkeypatch.setenv('SALES_SMTP_FROM','test@example.org')
    post(client,'/workflow',gap=4,at_time='10:00',live='on')
    prepare(client)
    assert approve(client).status_code == 400
    result = post(client,'/tasks/1/approve',version=1,subject='邮件',body='内容',
                  confirm='yes',sender='test@example.org')
    assert result.location == '/outbox'
    assert '等待发送' in client.get('/outbox').text
    assert approve(client).status_code == 409


@pytest.mark.parametrize('scenario',['success','timeout','pause','revoke','blocked','failure'])
def test_delivery(client,monkeypatch,scenario):
    import automation
    import smtplib
    from datetime import timedelta
    calls = []

    class Mailbox:
        def __init__(self,*args,**kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self,*args):
            pass

        def send_message(self,msg,from_addr,to_addrs):
            calls.append(msg)
            assert from_addr == 'test@example.org'
            assert to_addrs == ['test@example.com']
            if scenario == 'timeout':
                raise TimeoutError
            if scenario == 'failure':
                raise smtplib.SMTPRecipientsRefused({})

    monkeypatch.setattr(smtplib,'SMTP_SSL',Mailbox)
    monkeypatch.delenv('SALES_SMTP_USER',raising=False)
    queue_live(client,monkeypatch)
    db = connection(client)
    if scenario == 'pause':
        post(client,'/agent',agent='员工',tone='专业',model='')
    if scenario == 'revoke':
        post(client,'/outbox',id=1,status='cancelled')
    if scenario == 'blocked':
        post(client,'/customers/1/update',due='2020-01-01',note='拒收',block='on')
    automation.dispatch(db)
    assert not automation.dispatch(db)
    page = client.get('/outbox').text
    if scenario in ['pause','revoke','blocked']:
        assert not calls and '已撤销' in page
    elif scenario == 'timeout':
        assert '待核对' in page and len(calls)==1
        post(client,'/scan')
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == 1
        post(client,'/outbox',id=1,status='failed')
        post(client,'/scan')
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == 2
    elif scenario == 'failure':
        assert len(calls)==1 and '发送失败' in page
    else:
        assert len(calls)==1 and '渠道已受理' in page
        assert db.execute('SELECT due FROM customer').fetchone()[0] == (
            automation.now().date()+timedelta(days=4)).isoformat()
    db.close()


def test_editor_and_staff(client):
    register(client)
    post(client,'/specialists',name='演示顾问',keyword='演示',tone='亲切')
    assert '演示顾问' in client.get('/agent').text
    assert '跟进正文' in client.get('/builder').text
    options = dict(node=['extra','draft'],extra='专属开场',sample='演示',revision=2)
    result = post(client,'/builder',**options,action='preview')
    assert '演示顾问' in result.text
    assert post(client,'/builder',node=['extra'],extra='内容',action='save').status_code==400
    assert post(client,'/builder',**options,action='save').status_code==302
    assert post(client,'/builder',**options,action='save').status_code==409
    prepare(client)
    db = connection(client)
    body = db.execute('SELECT body FROM task').fetchone()[0]
    assert body.index('你好呀') < body.index('专属开场') < body.index('关于产品演示')
    assert '演示顾问' in client.get('/').text
    post(client,'/specialists',id=1)
    post(client,'/tasks/1/generate',version=2)
    assert '演示顾问' not in client.get('/').text
    db.close()


def test_dashboard_scope(client):
    register(client)
    prepare(client)
    approve(client)
    for role,team in [('manager','甲组'),('sales','乙组')]:
        post(client,'/team',role=role,team=team,email=role+'@example.org',
             name=role,password='test-only-123')
        other=client.application.test_client()
        post(other,'/login',email=role+'@example.org',password='test-only-123')
        assert '小云' not in other.get('/dashboard').text
        assert post(other,'/builder',node=['draft'],action='save').status_code==403
        assert post(other,'/specialists',id=1).status_code==403
    for days in (7,14,30):
        page=client.get('/dashboard?days='+str(days))
        assert '小云' in page.text and '模拟发送' in page.text
    assert client.get('/dashboard?days=999').status_code==400


def test_platform_and_pause(client,monkeypatch):
    import automation
    queue_live(client,monkeypatch)
    assert client.get('/platform').status_code==403
    ops=client.application.test_client()
    register(ops,'ops@example.org')
    runner=client.application.test_cli_runner()
    assert runner.invoke(args=['operator','ops@example.org']).exit_code==0
    ops.get('/')
    post(ops,'/login',email='ops@example.org',password='test-only-123')
    page=ops.get('/platform')
    assert '企业与席位' in page.text and '测试客户' not in page.text
    changes=dict(tenant=3,plan='团队版',seats=1,reason='临时暂停')
    assert post(ops,'/platform',**changes,paused='on').status_code==302
    assert '临时暂停' in ops.get('/platform').text
    assert client.get('/').status_code==403
    db=connection(client)
    monkeypatch.setattr(automation,'smtp',lambda row:pytest.fail('paused'))
    assert automation.dispatch(db)
    assert db.execute('SELECT status FROM delivery').fetchone()[0]=='cancelled'
    post(ops,'/platform',**changes)
    assert client.get('/').status_code==200
    assert post(client,'/team',role='sales',name='小李',team='销售',email='sales@example.org',
                password='test-only-123').status_code==409
    assert runner.invoke(args=['operator','--revoke','ops@example.org']).exit_code==0
    assert ops.get('/platform').status_code==302
    db.close()


def deal(client, **changes):
    data = dict(customer_id=1,title='年度采购',expected='2026-06-15',amount='1234.56')
    data.update(changes)
    return post(client,'/deals',**data)


def test_deal_progress_and_close(client):
    register(client)
    prepare(client)
    assert deal(client,amount='3.141').status_code==400
    assert deal(client).status_code==302
    assert deal(client).status_code==409
    assert approve(client).status_code==409
    assert deal(client,id=1,stage=4,version=1).status_code==400
    for stage in range(1,5):
        assert deal(client,id=1,stage=stage,version=stage,note='已确认').status_code==302
    assert deal(client,id=1,stage=4,version=4).status_code==409
    post(client,'/scan')
    db = connection(client)
    assert db.execute("SELECT count(*) FROM task WHERE state='pending'").fetchone()[0]==0
    assert db.execute('SELECT count(*) FROM milestone').fetchone()[0]==5
    assert db.execute('SELECT cents FROM deal').fetchone()[0]==123456
    db.close()
    assert '1,234.56' in client.get('/deals').text
    assert '100.0%' in client.get('/deals').text
    assert '年度采购' in client.get('/profile/1').text
    assert deal(client).status_code==302
    db = connection(client)
    latest_id = db.execute('SELECT max(id) FROM deal').fetchone()[0]
    db.close()
    assert deal(client,id=latest_id,version=1,stage=5).status_code==400
    assert deal(client,id=latest_id,version=1,stage=5,note='预算取消').status_code==302
    assert '预算取消' in client.get('/profile/1').text
    assert '50.0%' in client.get('/deals').text


def test_profile_and_tenant(client):
    register(client)
    upload(client)
    post(client,'/profile/1',industry='零售',scale='30人',needs='团队协作',obstacle='预算未定')
    assert '优先解决已记录的阻碍' in client.get('/profile/1').text
    assert deal(client).status_code==302
    other=client.application.test_client()
    register(other,'different@example.org')
    assert other.get('/profile/1').status_code==404
    assert '年度采购' not in other.get('/deals').text
    assert deal(other).status_code==404
    post(client,'/team',role='manager',team='另一组',name='张主管',
         email='lead@example.org',password='secret-123')
    manager=client.application.test_client()
    post(manager,'/login',email='lead@example.org',password='secret-123')
    assert '年度采购' not in manager.get('/deals').text
    assert manager.get('/profile/1').status_code==403
    assert deal(manager).status_code==403


def test_billing_lifecycle(client):
    from automation import now
    register(client)
    ops=client.application.test_client()
    register(ops,'billing@example.org')
    runner=client.application.test_cli_runner()
    assert runner.invoke(args=['operator','billing@example.org']).exit_code==0
    ops.get('/')
    post(ops,'/login',email='billing@example.org',password='test-only-123')
    data=dict(tenant=3,plan='试用版',seats=10,price='19.99',period=now().strftime('%Y-%m'),action='issue')
    assert post(client,'/billing',**data).status_code==403
    assert '测试企业' in ops.get('/billing').text
    assert post(ops,'/billing',**data).status_code==302
    assert post(ops,'/billing',**data).status_code==409
    assert '199.90' in client.get('/billing').text
    assert post(ops,'/billing',id=1,action='void',memo='价格有误').status_code==302
    assert post(ops,'/billing',**data).status_code==302
    db=connection(client)
    bill_id=db.execute('SELECT max(id) FROM bill').fetchone()[0]
    db.close()
    assert post(ops,'/billing',id=bill_id,action='paid',memo='offline-1').status_code==302
    assert post(ops,'/billing',id=bill_id,action='void',memo='不允许').status_code==409
    assert 'offline-1' not in client.get('/billing').text
    assert 'offline-1' in ops.get('/billing').text
    other=client.application.test_client()
    register(other,'unrelated@example.org')
    assert '199.90' not in other.get('/billing').text


def test_advice_input(client,monkeypatch):
    import requests
    import json
    register(client)
    upload(client)
    monkeypatch.setenv('SALES_MODEL_URL','https://example.invalid/chat/completions')
    monkeypatch.setenv('SALES_MODELS','mock')
    post(client,'/agent',agent='顾问',tone='专业',model='mock',enabled='on')
    post(client,'/profile/1',obstacle='内部记录')
    deal(client)

    def fake(url,**kwargs):
        assert json.loads(kwargs['json']['messages'][1]['content'])=={'沟通摘要':'演示','阶段':'需求确认'}
        response=requests.Response()
        response.status_code=200
        response._content=json.dumps({'choices':[{'message':{'content':'核实演示目标'}}]}).encode()
        return response
    monkeypatch.setattr(requests,'post',fake)
    assert '核实演示目标' in post(client,'/profile/1/advice').text
    assert '核实演示目标' not in client.get('/profile/1').text


def test_api(client):
    register(client)
    prepare(client)
    data=client.get('/api/v1/workspace').get_json()
    assert data['tasks'][0]['email']=='test@example.com'
    assert client.get('/api/v1/health').get_json()['ok']
    assert post(client,'/api/v1/model',model='',revision=data['revision']).is_json
    assert post(client,'/api/v1/model',model='',revision=data['revision']).status_code==409
    assert post(client,'/api/v1/scan').is_json
    tid=data['tasks'][0]['id']
    assert post(client,f'/api/v1/tasks/{tid}/generate',version=2).status_code==200
    payload=dict(version=3,subject='新主题',body='正文',confirm='yes')
    assert post(client,f'/api/v1/tasks/{tid}/approve',**payload).is_json
    assert post(client,f'/api/v1/tasks/{tid}/approve',**payload).status_code==409
    assert not client.get('/api/v1/workspace').get_json()['tasks']


def test_model_registry(client,monkeypatch):
    import json
    import requests
    monkeypatch.setenv('SALES_MODEL_PROVIDERS',json.dumps({
        '测试模型':{'url':'https://example.invalid/chat','model':'model-a','key_env':'TEST_KEY'}}))
    monkeypatch.setenv('TEST_KEY','dummy-not-real')
    assert not client.get('/api/v1/workspace').get_json()['models']
    register(client)
    api=client.get('/api/v1/workspace')
    assert '测试模型' in api.get_json()['models']
    assert 'dummy-not-real' not in api.text and 'example.invalid' not in api.text
    assert post(client,'/api/v1/model',model='测试模型',revision=1).status_code==200
    upload(client)
    called=[]
    def fake(url,**kwargs):
        called.append(kwargs['json']['model'])
        assert url=='https://example.invalid/chat'
        response=requests.Response()
        response.status_code=200
        response._content=json.dumps({'choices':[{'message':{'content':'确认计划'}}]}).encode()
        return response
    monkeypatch.setattr(requests,'post',fake)
    assert '确认计划' in post(client,'/profile/1/advice').text
    if client.application.extensions['redis']:
        client.application.config['MODEL_RPM']=0
        assert '模型暂不可用' in post(client,'/profile/1/advice').text
    assert called==['model-a']


def test_react_routes_and_identity(client):
    data=dict(company='云海',name='张三',email='react@example.org',password='example-123')
    assert post(client,'/api/v1/register',**data).get_json()['authenticated']
    prepare(client)
    for path in ('dashboard','customers','deals','profile/1','outbox','agent','team',
                 'workflow','knowledge','program','executions','billing'):
        result=client.get('/api/v1/'+path)
        assert result.is_json and result.status_code==200,path
        assert 'password_hash' not in result.text
    assert client.get('/api/v1/platform').status_code==403
    assert not post(client,'/api/v1/logout').get_json()['authenticated']
    assert post(client,'/api/v1/login',email=data['email'],password='bad-password').status_code==400
    assert post(client,'/api/v1/login',**data).get_json()['authenticated']


def test_graph_execution(client):
    import json
    register(client)
    cfg=dict(condition='contains',keyword='演示',nodes=['extra','draft'],extra='命中话术',
             tone='亲切',other=['draft','extra'],fallback='常规话术',otherTone='专业')
    endpoint='/api/v1/program'
    payload=dict(config=json.dumps(cfg),revision=1)
    for note,expected in [('演示','命中话术'),('普通','常规话术')]:
        result=post(client,endpoint,**payload,action='preview',sample=note).get_json()
        assert expected in result['body']
    assert not client.get('/api/v1/executions').get_json()['rows']
    assert post(client,endpoint,**payload,action='publish').status_code==200
    assert post(client,endpoint,**payload,action='publish').status_code==409
    assert post(client,endpoint,action='publish',config=json.dumps(dict(cfg,nodes=['send']))).status_code==400
    prepare(client)
    pending=client.get('/api/v1/workspace').get_json()['tasks'][0]
    assert '命中话术' in pending['body'] and '你好呀' in pending['body']
    assert post(client,'/api/v1/tasks/1/generate',version=1).status_code==200
    rows=client.get('/api/v1/executions').get_json()['rows']
    assert [r['version'] for r in rows]==[2,1]
    assert rows[0]['steps'][-1]=='交负责人审批'
    assert client.get('/api/v1/outbox').get_json()['rows']==[]
    other=client.application.test_client()
    register(other,'other@example.net')
    assert other.get('/api/v1/executions').get_json()['rows']==[]
    assert other.get(endpoint).get_json()['config']['condition']=='always'


def test_api_manager_guard(client):
    import json
    register(client)
    prepare(client)
    post(client,'/api/v1/team',name='主管',role='manager',team='销售一组',
         email='lead@example.org',password='password123')
    manager=client.application.test_client()
    post(manager,'/api/v1/login',email='lead@example.org',password='password123')
    for name in ('customers','outbox','profile/1','executions','billing','platform'):
        assert manager.get('/api/v1/'+name).status_code==403
    cfg=manager.get('/api/v1/program').get_json()['config']
    assert post(manager,'/api/v1/program',action='publish',config=json.dumps(cfg),revision=1).status_code==403
    assert manager.get('/api/v1/workflow').get_json()['runs']==[]
    assert 'tasks' not in manager.get('/api/v1/workspace').get_json()
