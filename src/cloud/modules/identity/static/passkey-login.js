"use strict";
// Logging in with a passkey: get options, let the device sign them, send
// the answer back. A separate file, never inline: the CSP only allows
// scripts from this site.
(() => {
  const button = document.getElementById("passkey-login");
  if (!button) {
    return;
  }
  const status = document.getElementById("passkey-login-status");
  const show = (text) => {
    status.textContent = text; // textContent: never parsed as HTML
  };

  if (
    !window.PublicKeyCredential ||
    !PublicKeyCredential.parseRequestOptionsFromJSON
  ) {
    button.hidden = true;
    return;
  }

  class ServerError extends Error {}

  async function post(url, fields) {
    const response = await fetch(url, {
      method: "POST",
      body: new URLSearchParams(fields),
      credentials: "same-origin",
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new ServerError(body.error || "Er ging iets mis.");
    }
    return body;
  }

  button.addEventListener("click", async () => {
    const csrf = document.querySelector('input[name="csrf_token"]').value;
    show("Volg de stappen op je apparaat…");
    try {
      const options = await post("/login/passkey/options", { csrf_token: csrf });
      const credential = await navigator.credentials.get({
        publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options),
      });
      await post("/login/passkey", {
        csrf_token: csrf,
        response: JSON.stringify(credential.toJSON()),
      });
      // A fixed page, never one named by the server's answer.
      window.location.assign("/");
    } catch (error) {
      show(
        error instanceof ServerError
          ? error.message
          : "Inloggen met een passkey is niet gelukt.",
      );
    }
  });
})();
