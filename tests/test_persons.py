"""Persons (contract 2.8 `people`, HMC#619): HMC reads an app's people on the events poll and keeps
the last answer, the Persons page decides what the app only proposes (add to the household without
sign-in, same as, not a person, undo, rename), and a proposed person is a yellow Attention item.
Synthetic apps and a stubbed transport that behaves as the spec says an app does."""
import json
from urllib.parse import unquote

import pytest

from app import web  # noqa: F401  (first: it imports the modules in the order their cycle needs)
from app import accounts, attention, config, db, menu, persons, routing
from conftest import ADMIN
from test_menu import API
from test_person_api import H, _bearer

import hmcontract

ACTOR = 'synthetic'
DOC = {'contract': '2.8', 'people': 'api/hm/people'}


def issue(handle):
    return 'token-' + handle


def person(pid, name, state='proposed', handle=None, count=1):
    return {'id': pid, 'name': name, 'handle': handle, 'state': state, 'count': count}


class Source:
    """An app's `people` as the spec words it: PUT binds (a second person on the same handle merges
    into the first, which answers), ignores, renames (400 empty or taken), 404 unknown."""
    def __init__(self, monkeypatch, people):
        self.people, self.status, self.puts = people, 200, []
        monkeypatch.setattr(routing, '_call', self.call)

    def call(self, method, url, token, body=None, ctype=None, **kw):
        path = url.split('.invalid/', 1)[1]
        if method == 'GET' and path == 'api/hm/people':
            return self.status, {'label': 'documents', 'people': self.people}
        assert method == 'PUT' and path.startswith('api/hm/people/'), (method, url)
        pid, data = unquote(path.rsplit('/', 1)[1]), json.loads(body)
        self.puts.append((pid, data))
        me = next((p for p in self.people if p['id'] == pid), None)
        if not me:
            return 404, {'error': 'no such person'}
        if 'name' in data:
            name = data['name'].strip()
            if not name or any(p['name'] == name and p is not me for p in self.people):
                return 400, {'error': 'That name is empty or taken.'}
            me['name'] = name
        if 'handle' in data:
            con = db.connect()
            try:
                if not accounts.get(con, data['handle']):
                    return 400, {'error': 'not in the household'}
            finally:
                con.close()
            twin = next((p for p in self.people if p is not me and p['handle'] == data['handle']), None)
            if twin:
                twin['count'] += me['count']
                self.people.remove(me)
                return 200, twin
            me.update(handle=data['handle'], state='bound')
        if 'state' in data:
            me['state'] = data['state']
            me['handle'] = me['handle'] if data['state'] == 'bound' else None
        return 200, me


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    db.init()
    con = db.connect()
    assert accounts.create_first_admin(con, ACTOR, 'Synthetic', 'cedar willow quartz meadow')
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES ('source','Source','http://source.invalid/','/source',?,'enrolled','{}',0)", (json.dumps(DOC),))
    yield con
    con.close()


def row(con):
    return routing.registry.get(con, 'source')


def household(con, handle='anna', display='Anna Smith'):
    assert accounts.create(con, ACTOR, handle, display, '', sign_in=False) is None


def test_the_last_answer_is_kept_whole_and_a_bad_or_failed_read_keeps_it(store, monkeypatch):
    src = Source(monkeypatch, [person('1', 'Anna'), person('2', 'Bob', 'ignored')])
    assert persons.read(store, issue, row(store))
    got = persons.last(store, 'source')
    assert got['label'] == 'documents' and [p['name'] for p in got['people']] == ['Anna', 'Bob']
    assert persons.proposed(store, 'source') == 1
    src.people = [person('3', 'Carl', 'bound', 'carl')]
    assert persons.read(store, issue, row(store))
    assert [p['name'] for p in persons.last(store, 'source')['people']] == ['Carl']       # replaced, not merged
    src.status = 503
    assert not persons.read(store, issue, row(store))
    src.status, src.people = 200, [{'id': 'x', 'name': 'No state'}]                          # invalid: handle/state rules
    assert not persons.read(store, issue, row(store))
    src.people = [person('4', 'Dora', 'bound', None)]                                        # bound without a handle
    assert not persons.read(store, issue, row(store))
    assert [p['name'] for p in persons.last(store, 'source')['people']] == ['Carl']
    # an app that stops declaring people loses its row
    store.execute("UPDATE apps SET contract=? WHERE app='source'", (json.dumps({'contract': '2.7'}),))
    assert not persons.read(store, issue, row(store)) and persons.last(store, 'source') is None


def test_the_events_poll_reads_people_also_without_events(store, monkeypatch):
    Source(monkeypatch, [person('1', 'Anna')])
    routing.poll_events(store, issue)
    assert persons.proposed(store, 'source') == 1


def test_a_handle_is_folded_from_the_name_and_always_passes(store):
    for name, want in (('Anna Smith', 'annasmith'), ('Zoë Müller', 'zoemuller'), ('Иван Петров', 'ivanpetrov'),
                       ('7 Dwarfs', 'p7dwarfs'), ('Ж', 'zh'), ('!!', 'person'), ('X', 'person'), ('Hmc', 'hmc2'),
                       ('A' * 60, 'a' * 28)):
        got = persons.handle_for(store, name)
        assert got == want and accounts.handle_problem(got) is None, (name, got)
    household(store, 'annasmith')
    household(store, 'annasmith2')
    assert persons.handle_for(store, 'Anna Smith') == 'annasmith3'


def test_add_to_household_makes_a_person_without_sign_in_and_binds(store, monkeypatch):
    src = Source(monkeypatch, [person('1', 'Mia Kowalski', count=4)])
    persons.read(store, issue, row(store))
    assert persons.act(store, issue, ADMIN, row(store), '1', 'add') == (True, 'person_added')
    u = accounts.get(store, 'miakowalski')
    assert (u['display'], u['sign_in'], u['is_admin']) == ('Mia Kowalski', 0, 0)
    assert src.puts == [('1', {'handle': 'miakowalski'})]
    assert persons.last(store, 'source')['people'][0]['state'] == 'bound' and persons.proposed(store, 'source') == 0
    assert [a['action'] for a in store.execute("SELECT action FROM audit WHERE actor=? ORDER BY id", (ADMIN,))] \
        == ['create-user', 'people.add']
    # only a proposed person is added
    assert not persons.act(store, issue, ADMIN, row(store), '1', 'add')[0]


def test_same_as_binds_renames_to_the_household_name_and_merges_into_the_bound_one(store, monkeypatch):
    household(store)
    src = Source(monkeypatch, [person('1', 'Annie', count=2), person('2', 'Anna', 'bound', 'anna', 5), person('3', 'Bob')])
    persons.read(store, issue, row(store))
    assert persons.act(store, issue, ADMIN, row(store), '1', 'same', 'anna') == (True, 'person_same')
    # 2 is bound to anna already: 1 merged into it, no rename sent for a merge, the id is gone
    assert src.puts == [('1', {'handle': 'anna'})]
    got = {p['id']: p for p in persons.last(store, 'source')['people']}
    assert set(got) == {'2', '3'} and got['2']['count'] == 7
    assert json.loads(store.execute("SELECT detail FROM audit WHERE action='people.same'").fetchone()[0])['merged'] is True
    # a plain bind: the local name becomes the household's display at that moment
    household(store, 'bob', 'Robert Brown')
    assert persons.act(store, issue, ADMIN, row(store), '3', 'same', 'bob')[0]
    assert src.puts[-2:] == [('3', {'handle': 'bob'}), ('3', {'name': 'Robert Brown'})]
    got = {p['id']: p for p in persons.last(store, 'source')['people']}
    assert (got['3']['name'], got['3']['handle'], got['3']['state']) == ('Robert Brown', 'bob', 'bound')
    # no such household person, a disabled one, or an app that refuses
    assert persons.act(store, issue, ADMIN, row(store), '3', 'same', 'nobody') == (False, 'Choose a household person.')
    assert not persons.act(store, issue, ADMIN, row(store), '3', 'same', '')[0]


def test_ignore_undo_and_rename(store, monkeypatch):
    src = Source(monkeypatch, [person('1', 'Acme Ltd'), person('2', 'Bob')])
    persons.read(store, issue, row(store))
    assert persons.act(store, issue, ADMIN, row(store), '1', 'ignore') == (True, 'person_ignored')
    assert src.people[0]['state'] == 'ignored' and persons.proposed(store, 'source') == 1
    assert not persons.act(store, issue, ADMIN, row(store), '1', 'ignore')[0]               # no longer proposed
    assert persons.act(store, issue, ADMIN, row(store), '1', 'undo') == (True, 'person_undone')
    assert persons.proposed(store, 'source') == 2
    assert persons.act(store, issue, ADMIN, row(store), '2', 'name', '  Robert   B ') == (True, 'person_named')
    assert src.puts[-1] == ('2', {'name': 'Robert B'})
    ok, why = persons.act(store, issue, ADMIN, row(store), '2', 'name', 'Acme Ltd')            # the app says taken
    assert (ok, why) == (False, 'That name is empty or taken.')
    assert persons.act(store, issue, ADMIN, row(store), '2', 'name', '   ')[0] is False
    assert persons.act(store, issue, ADMIN, row(store), '9', 'ignore') == (False, 'source has no such person any more.')
    assert [a[0] for a in store.execute("SELECT action FROM audit WHERE action LIKE 'people.%' ORDER BY id")] \
        == ['people.ignore', 'people.undo', 'people.name']


def test_a_proposed_person_is_one_yellow_item_that_goes_to_telegram_and_clears(store, monkeypatch):
    src = Source(monkeypatch, [person('1', 'Anna'), person('2', 'Bob')])
    persons.read(store, issue, row(store))
    found = [i for i in attention.items(store) if i['key'] == 'people:source']
    assert len(found) == 1
    i = found[0]
    assert (i['severity'], i['text'], i['href'], i['app']) == \
        ('yellow', 'Source found 2 new people.', '/_hmc/apps/source/people', 'source')
    sent = []
    assert 'people:source' in attention.notify(store, send=lambda text: sent.append(text) or True)
    # another test's cached HMC release item may be sent too, and before this one
    assert any('Source found 2 new people' in t and '/_hmc/apps/source/people' in t for t in sent)
    for pid in ('1', '2'):
        persons.act(store, issue, ADMIN, row(store), pid, 'ignore')
    assert not [i for i in attention.items(store) if i['key'] == 'people:source']
    src.people.append(person('3', 'Carl'))
    persons.read(store, issue, row(store))
    assert [i['text'] for i in attention.items(store) if i['key'] == 'people:source'] == ['Source found 1 new person.']


def test_the_menu_has_a_persons_link_with_the_waiting_count(admin, monkeypatch):
    con = db.connect()
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES ('source','Source','http://source.invalid/','/source',?,'enrolled','{}',0)", (json.dumps(DOC),))
    Source(monkeypatch, [person('1', 'Anna'), person('2', 'Bob', 'ignored')])
    persons.read(con, issue, routing.registry.get(con, 'source'))
    con.close()
    tok = _bearer(admin)
    body = admin.get(API + 'menu/apps/source', headers=H(tok)).json()
    assert hmcontract.menu_children_errors(body, 'apps/hm/source') == []
    link = next(n for s in body['children'] for n in ([s] + s.get('children', [])) if n['kind'] == 'link')
    assert (link['id'], link['title'], link['href'], link['sub']) == \
        ('apps/hm/source/app/people', {'en': 'Persons'}, '/_hmc/apps/source/people', 'registry/{app}/people/count')
    assert admin.get(API + 'registry/source/people/count', headers=H(tok)).json() == {'values': {'sub': '1 new'}}
    assert admin.get(API + 'registry/source/people/count').status_code == 401


def test_the_page_lists_each_state_with_its_buttons_and_every_button_posts(admin, monkeypatch):
    con = db.connect()
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES ('source','Source','http://source.invalid/','/source',?,'enrolled','{}',0)", (json.dumps(DOC),))
    household(con)
    src = Source(monkeypatch, [person('1', 'Mia', count=3), person('2', 'Anna', 'bound', 'anna', 8), person('3', 'Acme', 'ignored')])
    con.close()
    page = admin.get('/_hmc/apps/source/people').text
    assert 'Persons: Source' in page and '3 documents' in page and 'Not in the household' in page
    new, bound, ignored = (page.index(x) for x in ('<summary>New', '<summary>In the household', '<summary>Not a person'))
    assert new < bound < ignored and '<details class="foldsec" open' in page
    prop = page[new:bound]
    for want in ('/_hmc/apps/source/people/1/add', '/_hmc/apps/source/people/1/same', '/_hmc/apps/source/people/1/ignore',
                 '/_hmc/apps/source/people/1/name', 'Add to household (no sign-in)', 'Not a person', 'Anna Smith (anna)'):
        assert want in prop, want
    assert '/2/same' in page[bound:ignored] and '/2/add' not in page and '/3/undo' in page[ignored:]
    r = admin.post('/_hmc/apps/source/people/1/add', follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == '/_hmc/apps/source/people?m=person_added'
    assert 'Added to the household' in admin.get(r.headers['location']).text
    assert src.puts == [('1', {'handle': 'mia'})]
    r = admin.post('/_hmc/apps/source/people/3/undo', follow_redirects=False)
    assert r.status_code == 303 and src.people[2]['state'] == 'proposed'
    # a refusal is shown on the page, not lost
    r = admin.post('/_hmc/apps/source/people/3/name', data={'name': 'Anna'})
    assert r.status_code == 400 and 'That name is empty or taken.' in r.text
    assert admin.post('/_hmc/apps/source/people/3/bogus').status_code == 404
    assert admin.post('/_hmc/apps/nosuch/people/3/undo').status_code == 404
    # the app does not answer: the last answer stands, and says so
    src.status = 502
    assert 'its last answer' in admin.get('/_hmc/apps/source/people').text


def test_persons_are_the_admins_only(admin, monkeypatch):
    con = db.connect()
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES ('source','Source','http://source.invalid/','/source',?,'enrolled','{}',0)", (json.dumps(DOC),))
    con.close()
    Source(monkeypatch, [person('1', 'Mia')])
    tok = _bearer(admin)
    admin.post(API + 'people', headers=H(tok), json={'handle': 'marta', 'display': 'Marta', 'passphrase': 'cedar willow quartz meadow'})
    admin.post('/_hmc/logout')
    from conftest import login
    login(admin, 'marta')
    assert admin.get('/_hmc/apps/source/people').status_code == 404
    assert admin.post('/_hmc/apps/source/people/1/add').status_code == 404
    assert accounts.get(db.connect(), 'mia') is None


def test_the_json_twin_reads_the_list_and_runs_each_button(admin, monkeypatch):
    con = db.connect()
    con.execute("INSERT INTO apps(app,name,upstream,base_path,contract,state,gate,enrolled_at) "
                "VALUES ('source','Source','http://source.invalid/','/source',?,'enrolled','{}',0)", (json.dumps(DOC),))
    household(con)
    con.close()
    src = Source(monkeypatch, [person('1', 'Mia'), person('2', 'Acme')])
    tok = _bearer(admin)
    got = admin.get(API + 'registry/source/people', headers=H(tok)).json()
    assert got['label'] == 'documents' and [p['id'] for p in got['people']] == ['2', '1'] and got['fresh']
    r = admin.post(API + 'registry/source/people/1/same', headers=H(tok), json={'handle': 'anna'})
    assert r.json() == {'ok': True, 'done': 'person_same'} and src.puts[0] == ('1', {'handle': 'anna'})
    r = admin.post(API + 'registry/source/people/2/name', headers=H(tok), json={'name': 'Anna Smith'})
    assert r.status_code == 400 and r.json()['error'] == 'That name is empty or taken.'
    assert admin.post(API + 'registry/source/people/2/bogus', headers=H(tok), json={}).status_code == 404
    assert admin.get(API + 'registry/source/people').status_code == 401
