"""Real host policy files through agent, admin web/JSON API, and router regeneration."""
import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from conftest import ADMIN, ADMIN_PW, login
from test_agent import A, env  # noqa: F401
from app import agent, db


def seed(cfg, resource='forge', ranges=None):
    p = A.web_access_path(cfg, resource)
    p.write_text(A.web_access_text(resource, ranges or ['192.168.15.0/24']))
    return p


def test_policy_cas_isolation_and_router_regeneration(env):
    cfg, drv, call, root = env
    p = seed(cfg)
    unrelated = seed(cfg, 'hmfoto').read_bytes()
    row = next(x for x in call('web_access.list')['out']['resources'] if x['resource'] == 'forge')
    out = call('web_access.set', resource='forge', revision=row['revision'],
               source_ranges=['100.64.0.0/10', 'fd7a:115c:a1e0::/48'])
    assert out['ok'] and out['out']['state'] == 'written'
    assert '100.64.0.0/10' in p.read_text()
    assert seed_path(cfg, 'hmfoto').read_bytes() == unrelated
    assert not call('web_access.set', resource='forge', revision=row['revision'],
                    source_ranges=['0.0.0.0/0'])['ok']
    assert not call('web_access.set', resource='missing', revision=row['revision'], source_ranges=['0.0.0.0/0'])['ok']
    out = call('router.put', app='hmfoto', host='hmc.example.org', prefix='/hmfoto', port=8172,
               middlewares=['intranet', 'hmc-edge'], auth_header='X-User')
    assert out['ok']
    text = A.router_path(cfg, 'hmfoto').read_text()
    assert 'hmc-access-hmfoto' in text and 'intranet' not in text
    assert 'hmc-edge' in text and 'forwardAuth' in text


def seed_path(cfg, resource):
    return A.web_access_path(cfg, resource)


@pytest.mark.parametrize('ranges', [[], '10.0.0.0/8', [1], ['10.0.0.1/24'], ['10.0.0.1'],
                                  ['999.0.0.0/8'], ['fd7a::/129'], ['1.2.3.4/32\nfoo'],
                                  ['0.0.0.0/0'] * 65])
def test_invalid_ranges_leave_policy_unchanged(env, ranges):
    cfg, drv, call, _ = env
    p = seed(cfg)
    before = p.read_bytes()
    rev = A.web_access_read(cfg, 'forge')['revision']
    assert not call('web_access.set', resource='forge', revision=rev, source_ranges=ranges)['ok']
    assert p.read_bytes() == before


def test_symlink_path_and_config_injection_refused(env):
    cfg, drv, call, root = env
    p = seed(cfg)
    outside = root / 'outside'; p.rename(outside); p.symlink_to(outside)
    assert not call('web_access.list')['ok']
    for name in ['../outside', '', 'hmc@file']:
        assert not call('web_access.set', resource=name, revision='a' * 64, source_ranges=['0.0.0.0/0'])['ok']


def test_concurrent_writes_use_one_revision_even_with_different_app_arguments(env):
    cfg, drv, call, _ = env
    seed(cfg)
    revision = A.web_access_read(cfg, 'forge')['revision']
    def write(i):
        return call('web_access.set', app=f'app{i}', resource='forge', revision=revision,
                    source_ranges=[f'192.0.{i}.0/24'])
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, [1, 2]))
    assert sum(r['ok'] for r in results) == 1
    assert 'policy changed' in next(r['error'] for r in results if not r['ok'])


def test_web_and_json_share_real_policy_validation_and_audit(admin, env, monkeypatch):
    cfg, drv, call, _ = env
    p = seed(cfg)
    monkeypatch.setattr(agent, 'transport', lambda req, timeout: A.handle(cfg, {}, drv, req))
    assert '<summary>Web access' not in admin.get('/_hmc/system').text
    page = admin.get('/_hmc/system/web-access')
    assert page.status_code == 200 and '192.168.15.0/24' in page.text
    editor = admin.get('/_hmc/system/web-access/forge')
    assert editor.status_code == 200 and 'name="source_ranges"' in editor.text
    from test_nav import Folds
    for response in [page, editor]:
        folds = Folds()
        folds.feed(response.text)
        assert folds.top == 0  # the resource list and editor are not a page of folds
    row = admin.get('/_hmc/api/system/web-access').json()['resources'][0]
    body = {'revision': row['revision'], 'source_ranges': ['100.64.0.0/10', 'fd7a:115c:a1e0::/48']}
    result = admin.put('/_hmc/api/system/web-access/forge', json=body)
    assert result.status_code == 200 and result.json()['source_ranges'] == body['source_ranges']
    assert admin.put('/_hmc/api/system/web-access/forge', json=body).status_code == 409
    new = result.json()
    bad = admin.put('/_hmc/api/system/web-access/forge', json={**body, 'revision': new['revision'], 'source_ranges': ['bad']})
    assert bad.status_code == 400
    r = admin.post('/_hmc/system/web-access/forge', data={'revision': new['revision'],
                   'source_ranges': '192.168.15.0/24\n100.64.0.0/10'}, follow_redirects=False)
    assert r.status_code == 303
    assert A.web_access_read(cfg, 'forge')['source_ranges'] == ['192.168.15.0/24', '100.64.0.0/10']
    con = db.connect()
    try:
        rows = con.execute("SELECT * FROM audit WHERE action='web-access-set'").fetchall()
        assert len(rows) == 2 and all(r['target'] == 'forge' for r in rows)
    finally:
        con.close()
    # Bearer-only native access uses the same routes.
    token = login(admin, ADMIN, ADMIN_PW)['access_token']; admin.cookies.clear()
    assert admin.get('/_hmc/api/system/web-access', headers={'Authorization': 'Bearer ' + token}).status_code == 200
    assert admin.get('/_hmc/api/system/web-access').status_code == 401
    assert admin.put('/_hmc/api/system/web-access/forge', json=body).status_code == 401


def test_network_map_columns_links_and_app_names(admin, env, monkeypatch):
    cfg, drv, call, _ = env
    seed(cfg, 'forge', ['0.0.0.0/0'])
    seed(cfg, 'hmfoto', ['192.168.15.0/24', '100.64.0.0/10'])
    monkeypatch.setattr(agent, 'transport', lambda req, timeout: A.handle(cfg, {}, drv, req))
    from app import edge
    monkeypatch.setattr(edge, '_routers', lambda: [{'name': 'forgejo@file', 'rule': 'Host(`forge.example.org`)', 'middlewares': ['hmc-access-forge@file']}])
    con = db.connect()
    try:
        for app, path in (('hmfoto', '/hmfoto'), ('hmedge', '/')):
            con.execute("INSERT INTO apps(app, name, upstream, base_path, contract, state, gate, enrolled_at) "
                        "VALUES (?,?,?,?,?,?,?,?)", (app, app, 'http://x/', path, '{}', 'enrolled', 'hmc', 0))
        con.execute("INSERT INTO app_edge(app, host, tunnel_id, dns_id, at) VALUES (?,?,?,?,?)",
                    ('hmedge', 'edge.example.org', 't', 'd', 0))
        con.commit()
    finally:
        con.close()
    page = admin.get('/_hmc/system/web-access').text
    heads = re.findall(r'<h2>([^<]*)</h2>', page.split('class="rb rb-map"')[1].split('</section>')[0])
    assert heads == ['LAN', 'Traefik', 'Apps', 'Tunnels', 'Internet']
    assert 'data-node="t:edge:hmedge"' in page and 'edge.example.org' in page
    assert 'data-node="traefik"' in page and 'data-node="a:forge"' in page
    assert 'data-action' not in page.split('<section class="rb rb-map"')[1].split('>')[0]
    assert 'href="/_hmc/registry/hmfoto"' in page      # a registered app opens its page
    assert 'href="/_hmc/system/web-access/forge"' in page   # a policy with no app opens its editor
    assert 'open to all' in page and '192.168.15.0/24, 100.64.0.0/10' in page and 'forge.example.org' in page
    # the key above the map names both wire tones, in the board's own classes
    key = page.split('class="hmc-netmap-key"')[1].split('</ul>')[0]
    assert 'class="person"' in key and 'class="trying"' in key and 'Limited:' in key
    links = json.loads(html.unescape(re.search(r'data-links="([^"]*)"', page).group(1)))
    # left to right: LAN -> Traefik -> app -> tunnel -> Internet
    assert {'from': 'a:hmedge', 'to': 't:edge:hmedge', 'tone': 'person'} in links
    assert {'from': 't:edge:hmedge', 'to': 'internet', 'tone': 'person'} in links
    assert {'from': 'a:hmfoto', 'to': 't:hmc', 'tone': 'person'} in links
    assert {'from': 't:hmc', 'to': 'internet', 'tone': 'person'} in links
    assert {'from': 'traefik', 'to': 'a:forge', 'tone': 'person'} in links
    assert {'from': 'traefik', 'to': 'a:hmfoto', 'tone': 'trying'} in links
    assert {'from': 'lan', 'to': 'traefik', 'tone': 'person'} in links


def test_non_admin_cannot_read_or_write(client):
    from conftest import setup_admin
    from app import accounts
    setup_admin(client)
    con = db.connect()
    try:
        assert accounts.create(con, ADMIN, 'reader', 'Reader', 'cedar amber river stone') is None
    finally:
        con.close()
    tok = login(client, 'reader', 'cedar amber river stone')['access_token']; client.cookies.clear()
    headers = {'Authorization': 'Bearer ' + tok}
    for method, path, kw in [('get', '/_hmc/api/system/web-access', {}),
                             ('put', '/_hmc/api/system/web-access/forge', {'json': {}}),
                             ('get', '/_hmc/system/web-access', {})]:
        assert getattr(client, method)(path, headers=headers, **kw).status_code == 404
