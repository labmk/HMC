"""Conservative, stdlib-only adoption of the existing Traefik subnet middleware.

Only a strict block-YAML/JSON subset is accepted. Unsupported syntax is refused
before writes. Unknown router/service/authentication fields are preserved and
the complete resulting document is compared against the planned semantic edit.
"""
import copy
import hashlib
import ipaddress
import json
import re
import stat
from pathlib import Path


class Invalid(ValueError):
    pass


def scalar(value):
    value = value.strip()
    if not value:
        return None
    if value.startswith(('&','*','!','|','>','{')) and value != '{}':
        raise Invalid('Unsupported YAML syntax; use the recovery path.')
    if value[0] in ('"', "'"):
        try:
            result = json.loads(value) if value[0] == '"' else value[1:-1].replace("''", "'")
            if value[-1] != value[0] or not isinstance(result, str):
                raise ValueError()
            return result
        except ValueError:
            raise Invalid('Unsupported quoted scalar.') from None
    if value.startswith('['):
        if not value.endswith(']'):
            raise Invalid('Unsupported inline list.')
        # Middleware names and CIDRs contain no commas or brackets.
        return [scalar(v) for v in value[1:-1].split(',')] if value[1:-1].strip() else []
    if value in ('{}','true','false','null'):
        return json.loads(value)
    if re.fullmatch('-?[0-9]+', value):
        return int(value)
    if any(c in value for c in ('[',']','{','}')) or ': ' in value:
        raise Invalid('Unsupported YAML scalar.')
    return value


def parse(text):
    # Duplicate JSON keys are ambiguous too.
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise Invalid('Duplicate configuration key.')
            out[key] = value
        return out
    stripped = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#')).strip()
    if stripped.startswith('{'):
        try:
            return json.loads(stripped, object_pairs_hook=pairs)
        except ValueError:
            raise Invalid('Invalid JSON configuration.') from None
    lines = []
    for line in text.splitlines():
        if '\t' in line or len(line) > 16384:
            raise Invalid('Unsupported YAML indentation or line size.')
        # Reject inline comments rather than risking a different YAML interpretation.
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if ' #' in line:
            raise Invalid('Inline YAML comments require the recovery path.')
        indent, value = len(line)-len(line.lstrip()), line.strip()
        if value.startswith('- '):
            rest = value[2:]
            if re.match(r'[A-Za-z0-9_.-]+:\s', rest):
                lines.extend([(indent, '-'), (indent+2, rest)])
                continue
        lines.append((indent, value))
    def block(index, indent):
        sequence = lines[index][1] == '-' or lines[index][1].startswith('- ')
        out = [] if sequence else {}
        while index < len(lines) and lines[index][0] == indent:
            value = lines[index][1]
            if sequence:
                if value != '-' and not value.startswith('- '):
                    break  # end of an indentation-less sequence under a mapping key
                rest, key = value[1:].strip(), None
            else:
                match = re.fullmatch(r'([A-Za-z0-9_.-]+):(?:\s+(.*))?', value)
                if not match or match[1] in out:
                    raise Invalid('Unsupported or duplicate YAML mapping key.')
                key, rest = match[1], match[2] or ''
            index += 1
            if not rest and index < len(lines) and (lines[index][0] > indent or
                    lines[index][0] == indent and (lines[index][1] == '-' or lines[index][1].startswith('- '))):
                item, index = block(index, lines[index][0])
            else:
                item = scalar(rest)
            if sequence:
                out.append(item)
            else:
                out[key] = item
            if index < len(lines) and lines[index][0] > indent:
                raise Invalid('Unsupported YAML continuation.')
        return out, index
    if not lines or lines[0][0] != 0:
        raise Invalid('Configuration must have a root mapping.')
    out, end = block(0, 0)
    if end != len(lines) or not isinstance(out, dict):
        raise Invalid('Incomplete YAML configuration.')
    return out


def files(directory):
    out = {}
    for path in sorted(directory.iterdir()):
        if path.suffix not in ('.yml','.yaml','.json'):
            continue
        if not re.fullmatch(r'[A-Za-z0-9_.-]+\.(?:yml|yaml|json)', path.name):
            raise Invalid('Unsupported configuration filename.')
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024*1024:
            raise Invalid('Unsupported configuration file or symlink.')
        out[path.name] = path.read_text()
        if len(out) > 256 or sum(len(t) for t in out.values()) > 5*1024*1024:
            raise Invalid('Traefik configuration exceeds adoption bounds.')
    return out


def ranges(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 64:
        raise Invalid('Unsupported subnet list.')
    try:
        return list(dict.fromkeys(str(ipaddress.ip_network(v, strict=True)) for v in values))
    except (ValueError, TypeError):
        raise Invalid('Invalid subnet list.') from None


def plan(directory):
    original = files(directory)
    revision = hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest()
    docs = {n: parse(t) for n, t in original.items()}
    middlewares = {}
    for doc in docs.values():
        for name, value in doc.get('http', {}).get('middlewares', {}).items():
            if name in middlewares:
                raise Invalid('Duplicate middleware definitions.')
            middlewares[name] = value
    policies, edits, changed = {}, [], {}
    for filename, doc in docs.items():
        expected = copy.deepcopy(doc)
        for name, router in doc.get('http', {}).get('routers', {}).items():
            current = router.get('middlewares', [])
            if not isinstance(current, list) or not all(isinstance(v,str) for v in current):
                raise Invalid('Router middleware must be an explicit list.')
            if not any(m in ('intranet','intranet@file') for m in current):
                continue  # Public routers remain byte-identical; no new public policy.
            rule = router.get('rule', '')
            # Multiple hosts, path expressions and alternate boolean branches are ambiguous.
            match = re.fullmatch(r'Host\(`([A-Za-z0-9.-]+)`\)(?:\s*&&\s*PathPrefix\(`/([a-z][a-z0-9]{1,23})/?`\))?', rule)
            if not match:
                raise Invalid('Cannot unambiguously identify a router resource.')
            resource = match[2] or match[1].split('.')[0]
            if not re.fullmatch('[a-z][a-z0-9]{1,23}', resource):
                raise Invalid('Unsupported resource identifier.')
            intranet = middlewares.get('intranet', {})
            if set(intranet) != {'ipAllowList'} or set(intranet['ipAllowList']) != {'sourceRange'}:
                raise Invalid('Intranet middleware includes unsupported policy fields.')
            cidrs = ranges(intranet['ipAllowList']['sourceRange'])
            middleware = 'hmc-access-' + resource
            # Do not add Tailscale or otherwise widen existing permissions.
            for value in current:
                config = middlewares.get(value.removesuffix('@file'), {})
                if value not in ('intranet','intranet@file') and ('ipAllowList' in config or 'ipWhiteList' in config):
                    raise Invalid('Router has another subnet middleware; adoption is ambiguous.')
            if middleware in middlewares and middlewares[middleware] != {'ipAllowList': {'sourceRange': cidrs}}:
                raise Invalid('Existing resource policy differs from the router policy.')
            policies[resource] = cidrs
            updated = [middleware] + [v for v in current if v not in ('intranet','intranet@file')]
            expected['http']['routers'][name]['middlewares'] = updated
            edits.append({'file': filename, 'router': name, 'resource': resource, 'source_ranges': cidrs})
        if expected != doc:
            text = original[filename]
            if text.lstrip().startswith('{') or text.startswith('# hmc-agent:') and '\n{' in text:
                text = '# hmc-agent: managed\n' + json.dumps(expected, indent=2)+'\n'
            else:
                for edit in [e for e in edits if e['file'] == filename]:
                    name = edit['router']
                    # A service can share a router's name. Scope the edit to
                    # http.routers rather than every key at that indentation.
                    http = re.search(r'(^http:\n)(.*?)(?=^\S|\Z)', text, re.M|re.S)
                    routers = re.search(r'(^  routers:\n)(.*?)(?=^  [^ #\n]|^\S|\Z)', http[2], re.M|re.S) if http else None
                    if not routers:
                        raise Invalid('Router section formatting is unsupported; no files changed.')
                    section = routers[2]
                    pattern = re.compile(r'(^    '+re.escape(name)+r':\n)(.*?)(?=^    [^ #\n]|^  [^ #\n]|^\S|\Z)', re.M|re.S)
                    matches = list(pattern.finditer(section))
                    if len(matches) != 1:
                        raise Invalid('Router formatting is unsupported; no files changed.')
                    match = matches[0]
                    block = match[2]
                    mw = re.search(r'^      middlewares:[^\n]*\n(?:        [^\n]*\n|      -[^\n]*\n)*', block, re.M)
                    if not mw:
                        raise Invalid('Router middleware formatting is unsupported.')
                    replacement = '      middlewares: '+json.dumps(expected['http']['routers'][name]['middlewares'])+'\n'
                    block = block[:mw.start()] + replacement + block[mw.end():]
                    start = http.start(2) + routers.start(2) + match.start(2)
                    end = http.start(2) + routers.start(2) + match.end(2)
                    text = text[:start] + block + text[end:]
            if parse(text) != expected:
                raise Invalid('Edited router does not exactly match the planned change.')
            changed[filename] = text
    for resource, cidrs in policies.items():
        name = 'hmc-access-'+resource+'.yml'
        policy = {'http': {'middlewares': {'hmc-access-'+resource: {'ipAllowList': {'sourceRange': cidrs}}}}}
        if name in docs:
            if docs[name] != policy:
                raise Invalid('Existing resource policy is ambiguous.')
        else:
            changed[name] = '# hmc-agent: managed\n'+json.dumps(policy, indent=2)+'\n'
    return revision, edits, original, changed
