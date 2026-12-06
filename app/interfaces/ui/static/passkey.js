/* WebAuthn helpers called from NiceGUI via ui.run_javascript() */

function _lprDec(s) {
  var b = s.replace(/-/g, '+').replace(/_/g, '/');
  var pad = b.length % 4 ? '='.repeat(4 - b.length % 4) : '';
  return Uint8Array.from(atob(b + pad), function(c) { return c.charCodeAt(0); });
}

function _lprEnc(buf) {
  return btoa(String.fromCharCode.apply(null, new Uint8Array(buf)))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=/g, '');
}

async function _lprPasskeyRegister(optionsJson) {
  try {
    var opts = typeof optionsJson === 'string' ? JSON.parse(optionsJson) : optionsJson;
    opts.challenge = _lprDec(opts.challenge);
    opts.user.id = _lprDec(opts.user.id);
    if (opts.excludeCredentials) {
      opts.excludeCredentials = opts.excludeCredentials.map(function(c) {
        return Object.assign({}, c, { id: _lprDec(c.id) });
      });
    }
    var cred = await navigator.credentials.create({ publicKey: opts });
    return JSON.stringify({
      id: cred.id,
      rawId: _lprEnc(cred.rawId),
      type: cred.type,
      response: {
        attestationObject: _lprEnc(cred.response.attestationObject),
        clientDataJSON: _lprEnc(cred.response.clientDataJSON)
      }
    });
  } catch (e) {
    return JSON.stringify({ error: e.message || String(e) });
  }
}

async function _lprPasskeyAuthenticate(optionsJson) {
  try {
    var opts = typeof optionsJson === 'string' ? JSON.parse(optionsJson) : optionsJson;
    opts.challenge = _lprDec(opts.challenge);
    if (opts.allowCredentials) {
      opts.allowCredentials = opts.allowCredentials.map(function(c) {
        return Object.assign({}, c, { id: _lprDec(c.id) });
      });
    }
    var cred = await navigator.credentials.get({ publicKey: opts });
    var uh = cred.response.userHandle;
    return JSON.stringify({
      id: cred.id,
      rawId: _lprEnc(cred.rawId),
      type: cred.type,
      response: {
        authenticatorData: _lprEnc(cred.response.authenticatorData),
        clientDataJSON: _lprEnc(cred.response.clientDataJSON),
        signature: _lprEnc(cred.response.signature),
        userHandle: uh ? _lprEnc(uh) : null
      }
    });
  } catch (e) {
    return JSON.stringify({ error: e.message || String(e) });
  }
}
