"""Model registry and per-workspace call limits. No provider credentials go to the browser."""
import json
import os
from time import time

import redis
import requests
from flask import current_app, g


def providers():
    url = os.getenv('SALES_MODEL_URL')
    result = {}
    if url:
        for name in os.getenv('SALES_MODELS','').split(','):
            if name.strip():
                result[name.strip()] = (url, name.strip(), 'SALES_MODEL_KEY')
    for alias, spec in json.loads(os.getenv('SALES_MODEL_PROVIDERS') or '{}').items():
        result[alias] = (spec['url'],spec['model'],spec.get('key_env',''))
    return result


def models():
    return list(providers())


def configure(app):
    url = os.getenv('SALES_REDIS_URL')
    app.extensions['redis'] = redis.Redis.from_url(url,socket_timeout=2,socket_connect_timeout=2) if url else None
    app.config['MODEL_RPM'] = int(os.getenv('SALES_MODEL_RPM','30'))
    providers()


def invoke(alias,system,user):
    url, model, key_env = providers()[alias]
    cache = current_app.extensions['redis']
    if cache:
        key = f'sales:rpm:{g.tenant}:{int(time()//60)}'
        try:
            calls,_ = cache.pipeline().incr(key).expire(key,120).execute()
        except redis.RedisError as exc:
            raise ValueError('无法校验调用额度') from exc
        if calls>current_app.config['MODEL_RPM']:
            raise ValueError('调用超过每分钟上限')
    headers = {}
    if key_env and os.getenv(key_env):
        headers['Authorization'] = 'Bearer '+os.environ[key_env]
    response = requests.post(url,headers=headers,timeout=(3,20),allow_redirects=False,
        json={'model':model,'messages':[{'role':'system','content':system},{'role':'user','content':user}]})
    response.raise_for_status()
    return response.json()['choices'][0]['message']['content']
