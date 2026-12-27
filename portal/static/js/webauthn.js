/* Windows Hello on the PC: unlock the app with the system PIN, face or
   fingerprint, using the browser's built-in passkey support (WebAuthn). Works
   at the PC's own address (localhost). The helpers convert between the server's
   base64url text and the ArrayBuffers the browser needs. */
(function (w) {
  var ROOT = (w.PORTAL_ROOT || "").replace(/\/$/, "");

  function b64urlToBuf(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    var pad = s.length % 4; if (pad) s += "====".slice(pad);
    var bin = atob(s), buf = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    return buf.buffer;
  }
  function bufToB64url(buf) {
    var bytes = new Uint8Array(buf), bin = "";
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  // Is Windows Hello (a platform authenticator) usable in this browser here?
  function available() {
    if (!(w.PublicKeyCredential && navigator.credentials)) return Promise.resolve(false);
    if (!w.isSecureContext) return Promise.resolve(false); // needs localhost or https
    return PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()
      .then(function (ok) { return !!ok; }).catch(function () { return false; });
  }

  function regOptions(j) {
    j.challenge = b64urlToBuf(j.challenge);
    j.user.id = b64urlToBuf(j.user.id);
    (j.excludeCredentials || []).forEach(function (c) { c.id = b64urlToBuf(c.id); });
    return j;
  }
  function authOptions(j) {
    j.challenge = b64urlToBuf(j.challenge);
    (j.allowCredentials || []).forEach(function (c) { c.id = b64urlToBuf(c.id); });
    return j;
  }

  // Register this PC's Windows Hello for the logged-in staff member.
  function setup() {
    return fetch(ROOT + "/webauthn/register/begin", { method: "POST", credentials: "include" })
      .then(function (r) { return r.json(); })
      .then(function (opts) {
        return navigator.credentials.create({ publicKey: regOptions(opts) });
      })
      .then(function (cred) {
        var body = {
          id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
          response: {
            attestationObject: bufToB64url(cred.response.attestationObject),
            clientDataJSON: bufToB64url(cred.response.clientDataJSON)
          }
        };
        return fetch(ROOT + "/webauthn/register/complete", {
          method: "POST", credentials: "include",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
        }).then(function (r) { return r.json(); });
      });
  }

  // Unlock with Windows Hello for the given username.
  function login(username) {
    return fetch(ROOT + "/webauthn/login/begin", {
      method: "POST", credentials: "include",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: username })
    }).then(function (r) {
      if (!r.ok) return r.json().then(function (j) { throw new Error(j.error || "begin_failed"); });
      return r.json();
    }).then(function (opts) {
      return navigator.credentials.get({ publicKey: authOptions(opts) });
    }).then(function (assertion) {
      var body = {
        id: assertion.id, rawId: bufToB64url(assertion.rawId), type: assertion.type,
        response: {
          authenticatorData: bufToB64url(assertion.response.authenticatorData),
          clientDataJSON: bufToB64url(assertion.response.clientDataJSON),
          signature: bufToB64url(assertion.response.signature),
          userHandle: assertion.response.userHandle ? bufToB64url(assertion.response.userHandle) : null
        }
      };
      return fetch(ROOT + "/webauthn/login/complete", {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      }).then(function (r) { return r.json(); });
    });
  }

  // Does this username have Windows Hello set up on the server?
  function has(username) {
    return fetch(ROOT + "/webauthn/has", {
      method: "POST", credentials: "include",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: username })
    }).then(function (r) { return r.json(); }).then(function (j) { return !!(j && j.has); }).catch(function () { return false; });
  }

  w.AJOSEHello = { available: available, setup: setup, login: login, has: has };
})(window);
