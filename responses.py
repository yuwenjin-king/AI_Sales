"""Serve the same authorized view data to Jinja and the React client."""
import sqlite3
from flask import g, request, render_template, jsonify, get_flashed_messages


def serial(value):
    if isinstance(value,(str,int,bool,float,type(None))):
        return value
    if isinstance(value,sqlite3.Row) or hasattr(value,'keys'):
        return {key:serial(value[key]) for key in value.keys()}
    return [serial(item) for item in value]


def present(template,**values):
    if not request.path.startswith('/api/v1/'):
        return render_template(template,**values)
    if template=='paused.html':
        return jsonify(message='企业服务已暂停，请联系平台运营。',paused=True,csrf=g.token)
    if template=='error.html':
        return jsonify(**values)
    if template=='home.html':
        values = {'customers':values['customers'],'messages':values['messages']}
    if template=='workflow.html' and g.role!='admin':
        values['runs']=[]
    data = serial(values)
    if template=='billing.html' and not g.operator:
        for bill in data['bills']:
            for k in ('issuer','operator_id','memo'):
                bill.pop(k,None)
    if template=='agent.html' and g.role!='admin':
        data['models']=[]
        for staff in data['staff']:
            staff.pop('pending',None)
    if template=='deals.html':
        data['open_cents']=sum(d['cents'] for d in data.pop('active'))
        data['late']=len(data['late'])
    if request.method=='POST':
        data['message']=' '.join(get_flashed_messages())
    return jsonify(data)
