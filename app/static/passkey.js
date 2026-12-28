// Passkeys (HMC#337): the sign-in button and the Account fold's Add. Linked only on the pages that
// render the control, and the control ships hidden: it is shown here, and only where it can work.
// WebAuthn needs a secure context and an origin the RP ID covers. The host test is exact-or-dot:
// endsWith(rp) alone accepts evilexample.com. The server checks the same on the request's Origin.
const fromB64 = s => {
  const bin = atob(s.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(s.length / 4) * 4, '='));
  return Uint8Array.from(bin, c => c.charCodeAt(0)).buffer;
};
const toB64 = buf => btoa(String.fromCharCode(...new Uint8Array(buf)))
  .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

function usable(rp) {
  const h = location.hostname;
  return !!rp && window.isSecureContext && !!window.PublicKeyCredential
    && (h === rp || h.endsWith('.' + rp));
}

// Its words in the reader's language, from <body data-say> as hmc.js reads them; a refusal's
// `code` names its key, and the server's English is the fallback (docs/architecture.md).
const SAY = (() => { try { return JSON.parse(document.body.dataset.say || '{}'); } catch (_) { return {}; } })();
const words = (key, english, vars = {}) =>
  Object.entries(vars).reduce((s, [k, v]) => s.split(`{${k}}`).join(v), SAY[key] || english);

async function post(url, body) {
  const r = await fetch(url, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.code && data.error ? words(`js.passkey_${data.code}`, data.error, data.vars)
    : words('js.passkey_try_again', 'That did not work. Try again.'));
  return data;
}

// The ceremony ends in a person cancelling as often as in an error; the browser's own wording
// for a cancel is not for them, so it becomes a plain line.
function show(box, e) {
  box.textContent = e && e.name === 'NotAllowedError' ? words('js.passkey_cancelled', 'Cancelled, or this device has no passkey for HMC.') : e.message;
  box.hidden = false;
}

const withDescriptors = list => (list || []).map(c => ({ ...c, id: fromB64(c.id) }));

async function signIn(root) {
  const opts = await post('/_hmc/passkeys/login/begin');
  const cred = await navigator.credentials.get({
    publicKey: { ...opts, challenge: fromB64(opts.challenge), allowCredentials: withDescriptors(opts.allowCredentials) },
  });
  const r = cred.response;
  const next = document.querySelector('input[name="next"]');
  const done = await post('/_hmc/passkeys/login/finish', {
    next: next ? next.value : '',
    credential: {
      id: cred.id, rawId: toB64(cred.rawId), type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment,
      clientExtensionResults: cred.getClientExtensionResults(),
      response: {
        clientDataJSON: toB64(r.clientDataJSON), authenticatorData: toB64(r.authenticatorData),
        signature: toB64(r.signature), userHandle: r.userHandle ? toB64(r.userHandle) : null,
      },
    },
  });
  location.assign(done.next);
}

async function enrol(root) {
  const nick = root.querySelector('input[name="nickname"]');
  const opts = await post('/_hmc/passkeys/register/begin');
  const cred = await navigator.credentials.create({
    publicKey: {
      ...opts, challenge: fromB64(opts.challenge),
      user: { ...opts.user, id: fromB64(opts.user.id) },
      excludeCredentials: withDescriptors(opts.excludeCredentials),
    },
  });
  const r = cred.response;
  await post('/_hmc/passkeys/register/finish', {
    nickname: nick ? nick.value : '',
    credential: {
      id: cred.id, rawId: toB64(cred.rawId), type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment,
      clientExtensionResults: cred.getClientExtensionResults(),
      response: {
        clientDataJSON: toB64(r.clientDataJSON), attestationObject: toB64(r.attestationObject),
        transports: r.getTransports ? r.getTransports() : [],
      },
    },
  });
  location.assign('/_hmc/account?m=pk-added');
}

for (const [selector, run] of [['[data-passkey-login]', signIn], ['[data-passkey-add]', enrol]]) {
  const root = document.querySelector(selector);
  if (!root || !usable(root.dataset.rp)) continue;
  root.hidden = false;
  const button = root.querySelector('[data-passkey-go]');
  const box = root.querySelector('[data-passkey-error]');
  button.addEventListener('click', async () => {
    box.hidden = true;
    button.disabled = true;
    try { await run(root); } catch (e) { show(box, e); } finally { button.disabled = false; }
  });
}
