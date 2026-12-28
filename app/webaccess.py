"""Administrator web subnet settings, one adopted Traefik policy per resource."""
import json

from . import agent, db


def adopt(con, who, revision=None):
    args = {'apply': False} if revision is None else {'apply': True, 'revision': revision}
    if revision is not None and (not isinstance(revision, str) or not __import__('re').fullmatch('[a-f0-9]{64}', revision)):
        raise ValueError('Preview existing rules before applying.')
    try:
        result = agent.call(who, 'web_access.adopt', **args)
    except agent.Error:
        db.audit(con, who, 'web-access-adopt.failed', 'host', 'Integrated adoption failed; preview and retry or use the recovery fallback.')
        raise
    db.audit(con, who, 'web-access-adopt.'+result['state'], 'host', json.dumps({'revision': result['revision']}))
    return result


def listing(who):
    return agent.call(who, 'web_access.list')


def save(con, who, resource, body):
    if not isinstance(body, dict) or set(body) != {'source_ranges', 'revision'}:
        raise ValueError('expected source_ranges and revision')
    if not isinstance(body['revision'], str) or len(body['revision']) != 64:
        raise ValueError('revision: reload the policy before saving')
    result = agent.call(who, 'web_access.set', resource=resource, **body)
    db.audit(con, who, 'web-access-set', resource,
             json.dumps({'source_ranges': result['source_ranges'], 'revision': result['revision'],
                         'state': result['state']}))
    return result
