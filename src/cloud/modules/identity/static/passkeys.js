"use strict";
// Adding a passkey: get options from the server, let the device make the
// passkey, send the result back. A separate file, never inline: the CSP
// only allows scripts from this site.
(() => {
  const form = document.getElementById("passkey-form");
  if (!form) {
    return;
  }
  const status = document.getElementById("passkey-status");
  const show = (text) => {
    status.textContent = text; // textContent: never parsed as HTML
  };

  if (
    !window.PublicKeyCredential ||
    !PublicKeyCredential.parseCreationOptionsFromJSON
  ) {
    show("Deze browser ondersteunt geen passkeys.");
    form.querySelector("button").disabled = true;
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

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const fields = new FormData(form);
    const csrf = fields.get("csrf_token");
    show("Volg de stappen op je apparaat…");
    try {
      const options = await post("/account/passkeys/options", {
        csrf_token: csrf,
        password: fields.get("password"),
      });
      const credential = await navigator.credentials.create({
        publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options),
      });
      await post("/account/passkeys", {
        csrf_token: csrf,
        name: fields.get("name"),
        response: JSON.stringify(credential.toJSON()),
      });
      window.location.reload();
    } catch (error) {
      show(
        error instanceof ServerError
          ? error.message
          : "Het toevoegen van de passkey is niet gelukt.",
      );
    }
  });
})();
