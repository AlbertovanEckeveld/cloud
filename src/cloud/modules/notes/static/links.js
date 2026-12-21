// [[Links]] in the reading view (ADR-0006, N3a): a link to a note that is
// not there yet is a button; a click makes that note and opens it. A
// separate file, never inline: the CSP only allows scripts from this site.
// The title goes as form data with the CSRF token, as every other change.

const article = document.querySelector("article.markdown");
const nav = document.querySelector("nav.tree");
if (article && nav) {
  article.addEventListener("click", (event) => {
    const button = event.target.closest("button.wikilink-missing");
    if (button && !button.disabled) {
      create(button);
    }
  });
}

async function create(button) {
  const body = new FormData();
  body.set("csrf_token", nav.dataset.csrf);
  body.set("title", button.dataset.title);
  body.set("folder_id", button.dataset.folder);
  button.disabled = true;
  const response = await fetch("/notes/new", {
    method: "POST",
    body,
    headers: { Accept: "application/json" },
    credentials: "same-origin",
  }).catch(() => null);
  const answer = response ? await response.json().catch(() => ({})) : {};
  if (response && response.ok && typeof answer.url === "string"
      && answer.url.startsWith("/notes/")) {
    location.assign(answer.url); // the new note, in the editor
    return;
  }
  button.disabled = false;
  say(answer.error || (response ? "Dat lukte niet. Laad de pagina opnieuw."
    : "Geen verbinding. Probeer het opnieuw."));
}

function say(text) {
  const status = document.getElementById("tree-status");
  if (status) {
    status.textContent = text; // textContent: never parsed as HTML
    status.dataset.kind = "error";
  }
}
