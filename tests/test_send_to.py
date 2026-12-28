"""Send to (HMC#670 phase 4): items of one instance offered to another instance of the product and
copied in when a person of it accepts. Synthetic apps and people, a stubbed transport."""
import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import attention, db, routing, sendto
from conftest import ADMIN, login
from test_instance_routing import grant, instance
from test_kind_rules import ACTOR, SOURCE, TARGET, issue, store  # noqa: F401  (store is a fixture)
from test_person_api import H, _bearer


class Apps:
    """resolve as the caller (a uri in `hidden` is not theirs to see), `file` and ingest."""
    def __init__(self, monkeypatch):
        self.hidden, self.sent, self.fetched = set(), [], []
        monkeypatch.setattr(routing, '_call', self.call)
        monkeypatch.setattr(routing, '_fetch_item', self.fetch)

    def call(self, method, url, token, body=None, ctype=None, **kwargs):
        if '/resolve?' in url:
            u = url.split('uri=', 1)[1].replace('%3A', ':').replace('%2F', '/')
            return (404, None) if u in self.hidden else (200, {'url': 'x', 'label': 'Doc ' + u.rsplit('/', 1)[1]})
        if url.endswith('/ingest'):
            self.sent.append(url)
            return 201, {'from': {'app': 'sourcezed', 'uri': f'hm://sourcezed/doc/{len(self.sent)}', 'label': 'Copy'}}
        raise AssertionError(url)

    def fetch(self, con, issue, r, row, picks):
        self.fetched.append((r['uri'], r['handle']))
        return routing.spool(con, r['handle'], 'synthetic.pdf', 'application/pdf', r['uri'].encode())['id']


def uris(*ids):
    return [f'hm://source/doc/{i}' for i in ids]


@pytest.fixture
def zed(store):
    """`source` and Zed's `sourcezed`, one product; the actor sees only `source`."""
    instance(store, 'sourcezed', 'source', SOURCE)
    grant(store, 'sourcezed', 'zed', 'admin')
    return store


def test_a_send_waits_for_the_recipient_and_copies_in_as_them(zed, monkeypatch):
    apps = Apps(monkeypatch)
    assert [t['app'] for t in sendto.targets(zed, 'source')] == ['sourcezed']
    s, problem = sendto.create(zed, issue, ACTOR, uris(1, 2), 'sourcezed', 'for you')
    assert problem is None and s['state'] == 'open' and apps.sent == []
    assert [i['label'] for i in s['items']] == ['Doc 1', 'Doc 2']
    found = attention.items(zed)
    assert [i['key'] for i in attention.for_user(found, 'zed') if i['key'].startswith('send:')] == [f"send:{s['id']}/zed"]
    assert not [i for i in attention.for_user(found, ACTOR) if i['key'].startswith('send:')]
    assert sendto.accept(zed, issue, s['id'], ACTOR) is None            # the sender is no recipient
    done = sendto.accept(zed, issue, s['id'], 'zed')
    assert done['state'] == 'accepted' and done['result'] == {'copied': 2}
    assert apps.sent == ['http://sourcezed.invalid/ingest'] * 2
    assert {h for _, h in apps.fetched} == {'zed'}
    rows = zed.execute("SELECT c.handle, c.via, c.app, p.uri FROM receipts c JOIN receipts p ON p.id=c.parent "
                       "WHERE c.via='send' ORDER BY c.id").fetchall()
    assert [tuple(r) for r in rows] == [('zed', 'send', 'sourcezed', u) for u in uris(1, 2)]
    assert sendto.accept(zed, issue, s['id'], 'zed') is None            # once
    assert not [i for i in attention.items(zed) if i['key'].startswith('send:')]


def test_a_send_is_refused_before_anything_is_kept(zed, monkeypatch):
    apps = Apps(monkeypatch)
    apps.hidden.add('hm://source/doc/2')
    assert 'not found' in sendto.create(zed, issue, ACTOR, uris(1, 2), 'sourcezed')[1]
    assert 'not another instance' in sendto.create(zed, issue, ACTOR, uris(1), 'target')[1]
    assert 'one app' in sendto.create(zed, issue, ACTOR, uris(1) + ['hm://target/doc/1'], 'sourcezed')[1]
    assert 'Up to' in sendto.create(zed, issue, ACTOR, uris(*range(sendto.MAX + 1)), 'sourcezed')[1]
    zed.execute("DELETE FROM access WHERE app='sourcezed'")
    assert 'Nobody' in sendto.create(zed, issue, ACTOR, uris(1), 'sourcezed')[1]
    assert zed.execute("SELECT COUNT(*) FROM sends").fetchone()[0] == 0


def test_refuse_cancel_and_an_item_gone_by_the_accept(zed, monkeypatch):
    apps = Apps(monkeypatch)
    a, _ = sendto.create(zed, issue, ACTOR, uris(1), 'sourcezed')
    b, _ = sendto.create(zed, issue, ACTOR, uris(2), 'sourcezed')
    c, _ = sendto.create(zed, issue, ACTOR, uris(3, 4), 'sourcezed')
    assert sendto.cancel(zed, a['id'], 'zed') is None and sendto.cancel(zed, a['id'], ACTOR)['state'] == 'cancelled'
    assert sendto.refuse(zed, b['id'], ACTOR) is None and sendto.refuse(zed, b['id'], 'zed')['state'] == 'refused'
    apps.hidden.add('hm://source/doc/4')                                 # removed meanwhile
    assert sendto.accept(zed, issue, c['id'], 'zed')['result'] == {'copied': 1, 'gone': 1}
    assert [s['state'] for s in sendto.mine(zed, 'zed')] == ['accepted', 'refused', 'cancelled']


def test_a_sender_who_administers_the_target_takes_it_in_at_once(zed, monkeypatch):
    apps = Apps(monkeypatch)
    grant(zed, 'sourcezed', ACTOR, 'admin')
    s, _ = sendto.create(zed, issue, ACTOR, uris(1), 'sourcezed')
    assert s['state'] == 'accepted' and s['by'] == ACTOR and len(apps.sent) == 1


def test_the_api_and_the_pages(admin, monkeypatch):
    apps = Apps(monkeypatch)
    tok = _bearer(admin)
    con = db.connect()
    try:
        instance(con, 'source', None, SOURCE, 'Source')
        instance(con, 'sourcezed', 'source', SOURCE, 'Source · Zed')
        instance(con, 'target', None, TARGET)
        grant(con, 'source', ADMIN)
        grant(con, 'sourcezed', 'zed', 'admin')
        con.commit()
    finally:
        con.close()
    assert admin.get("/_hmc/api/sends/targets?uri=hm://source/doc/1", headers=H(tok)).json() == \
        [{'app': 'sourcezed', 'label': 'Source · Zed'}]
    assert admin.get("/_hmc/api/sends/targets?uri=hm://sourcezed/doc/1", headers=H(tok)).json() == []
    r = admin.post("/_hmc/api/sends", headers=H(tok), json={"uris": uris(1), "to": "target"})
    assert r.status_code == 400
    r = admin.post("/_hmc/api/sends", headers=H(tok), json={"uris": uris(1, 2), "to": "sourcezed", "note": "hi"})
    assert r.status_code == 201
    s = r.json()
    assert s['state'] == 'open' and s['can'] == ['cancel'] and s['to_label'] == 'Source · Zed'
    assert [x['id'] for x in admin.get("/_hmc/api/sends", headers=H(tok)).json()['items']] == [s['id']]
    assert admin.get(f"/_hmc/api/sends/{s['id']}", headers=H(tok)).json()['note'] == 'hi'
    r = admin.post(f"/_hmc/api/sends/{s['id']}", headers=H(tok), json={"action": "accept"})
    assert r.status_code == 409
    assert admin.post(f"/_hmc/api/sends/{s['id']}", headers=H(tok), json={"action": "cancel"}).json()['state'] == 'cancelled'
    assert admin.get("/_hmc/api/sends/999", headers=H(tok)).status_code == 404
    login(admin)                                    # _bearer dropped the session cookie
    page = admin.get("/_hmc/send/new?uri=hm://source/doc/1&uri=hm://source/doc/2").text
    assert 'action="/_hmc/send"' in page and '<option value="sourcezed">' in page and 'Doc 2' in page
    r = admin.post("/_hmc/send", data={"uri": uris(3), "to": "sourcezed"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'].endswith('?m=sent')
    page = admin.get(r.headers['location']).text
    assert 'value="cancel"' in page and 'value="accept"' not in page
    sid = r.headers['location'].split('/')[-1].split('?')[0]
    assert admin.post(f"/_hmc/send/{sid}", data={"action": "cancel"}, follow_redirects=False).status_code == 303
    con = db.connect()
    try:
        assert sendto.get(con, sid)['state'] == 'cancelled'
    finally:
        con.close()
    assert apps.sent == []


def test_app_state_names_the_instances_its_items_can_go_to(zed):
    from app import appstate, registry
    st = appstate.state(zed, registry.get(zed, 'source'))
    assert st['siblings'] == [{'app': 'sourcezed', 'label': sendto.targets(zed, 'source')[0]['label']}]
    other = appstate.state(zed, registry.get(zed, 'sourcezed'))
    assert [s['app'] for s in other['siblings']] == ['source'] and other['version'] != st['version']
