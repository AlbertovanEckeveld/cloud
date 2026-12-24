// Quickly to another note (ADR-0006, N4b): Ctrl+O or Ctrl+K opens a dialog
// that finds a note by its title or its folders, as typed. The notes come
// from the tree on the page, so there is no request and nothing shows that
// the page does not already show. Enter opens the note; the last row
// searches the text, with the search the tree already has. Names are only
// ever set as text. Without this script the tree and its search still work.

const MAX_SHOWN = 50;

const tree = document.querySelector("nav.tree");
if (tree) {
  // Capture: the editor sees the keys first otherwise.
  document.addEventListener(
    "keydown",
    (event) => {
      if (isShortcut(event)) {
        event.preventDefault(); // not the browser's "open file" or search bar
        if (!document.querySelector("dialog[open]")) {
          showSwitcher(tree);
        }
      }
    },
    { capture: true },
  );
  // Only with this script does the shortcut work, so only then is it named.
  const search = document.getElementById("q");
  if (search) {
    search.title = "Zoeken in de tekst. Snel naar een notitie: Ctrl+O";
  }
}

function isShortcut(event) {
  const key = event.key.toLowerCase();
  return (
    (event.ctrlKey || event.metaKey) &&
    !event.altKey &&
    !event.shiftKey &&
    (key === "o" || key === "k")
  );
}

function showSwitcher(tree) {
  const notes = notesIn(tree);
  const before = focused();

  const dialog = document.createElement("dialog");
  dialog.className = "switcher";
  dialog.setAttribute("aria-label", "Naar een notitie");
  const field = document.createElement("input");
  field.type = "text";
  field.placeholder = "Naar notitie…";
  field.maxLength = searchLimit();
  field.autocomplete = "off";
  field.spellcheck = false;
  field.setAttribute("role", "combobox");
  field.setAttribute("aria-expanded", "true");
  field.setAttribute("aria-controls", "switcher-list");
  field.setAttribute("aria-autocomplete", "list");
  const list = document.createElement("ul");
  list.id = "switcher-list";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", "Notities");
  const hint = document.createElement("p");
  hint.className = "switcher-hint";
  hint.textContent = "↑↓ kiezen · Enter openen · Esc sluiten";
  dialog.append(field, list, hint);

  let choices = [];
  let active = 0;

  const choose = (index) => {
    choices[active]?.element.setAttribute("aria-selected", "false");
    active = index;
    const choice = choices[active];
    if (choice) {
      choice.element.setAttribute("aria-selected", "true");
      choice.element.scrollIntoView({ block: "nearest" });
      field.setAttribute("aria-activedescendant", choice.element.id);
    } else {
      field.removeAttribute("aria-activedescendant");
    }
  };

  const show = () => {
    const query = field.value.trim();
    choices = matching(notes, query).map((note) => ({
      element: option(note.title, note.folders.join(" / ")),
      url: note.url,
    }));
    if (query) {
      const search = option(`Zoeken in tekst: “${query}”`, "");
      search.classList.add("switcher-search");
      choices.push({ element: search, url: `/notes?q=${encodeURIComponent(query)}` });
    }
    choices.forEach((choice, index) => {
      choice.element.id = `switcher-${index}`;
      choice.element.dataset.index = index;
    });
    list.replaceChildren(...choices.map((choice) => choice.element));
    if (!choices.length) {
      const none = document.createElement("li");
      none.className = "switcher-none";
      none.textContent = "Nog geen notities.";
      list.append(none);
    }
    active = 0;
    choose(0);
  };

  const go = (index) => {
    const choice = choices[index];
    if (!choice) {
      return;
    }
    dialog.close();
    // The editor saves first; if that fails it says so, and stays.
    const request = { saved: Promise.resolve(true) };
    document.dispatchEvent(new CustomEvent("notes:flush", { detail: request }));
    request.saved.then((saved) => saved && location.assign(choice.url));
  };

  field.addEventListener("input", show);
  field.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (choices.length) {
        const step = event.key === "ArrowDown" ? 1 : -1;
        choose((active + step + choices.length) % choices.length);
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      go(active);
    }
  });
  // Keep the typing in the field while a row is clicked.
  list.addEventListener("mousedown", (event) => event.preventDefault());
  list.addEventListener("click", (event) => {
    const row = event.target.closest("[role=option]");
    if (row) {
      go(Number(row.dataset.index));
    }
  });
  // A click on the backdrop lands on the dialog itself.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) {
      dialog.close();
    }
  });
  dialog.addEventListener("close", () => {
    dialog.remove();
    before?.focus();
  });

  document.body.append(dialog);
  show();
  dialog.showModal();
  field.focus();
}

// --- finding ------------------------------------------------------------------

// Every word typed is somewhere in the folders or the title. A title that
// starts with what is typed comes first, then one that holds it, then one
// that holds every word; then by title.
function matching(notes, query) {
  const typed = query.toLowerCase();
  const words = typed.split(/\s+/).filter(Boolean);
  const found = [];
  for (const note of notes) {
    const rank = rankOf(note, typed, words);
    if (rank !== null) {
      found.push({ note, rank });
    }
  }
  found.sort(
    (a, b) => a.rank - b.rank || a.note.title.localeCompare(b.note.title, "nl"),
  );
  return found.slice(0, MAX_SHOWN).map((item) => item.note);
}

function rankOf(note, typed, words) {
  const title = note.title.toLowerCase();
  const everything = `${note.folders.join(" ").toLowerCase()} ${title}`;
  if (!words.every((word) => everything.includes(word))) {
    return null;
  }
  if (title.startsWith(typed)) {
    return 0;
  }
  if (title.includes(typed)) {
    return 1;
  }
  return words.every((word) => title.includes(word)) ? 2 : 3;
}

// Read again each time: after a change in the tree the list is up to date.
function notesIn(tree) {
  const notes = [];
  for (const item of tree.querySelectorAll('a.tree-item[data-kind="note"]')) {
    const folders = [];
    for (let at = item.closest("details"); at; at = at.parentElement.closest("details")) {
      folders.unshift(at.querySelector(":scope > summary").dataset.name);
    }
    notes.push({ url: item.getAttribute("href"), title: item.dataset.name, folders });
  }
  return notes;
}

// --- building blocks ----------------------------------------------------------

function option(text, detail) {
  const row = document.createElement("li");
  row.setAttribute("role", "option");
  row.setAttribute("aria-selected", "false");
  const name = document.createElement("span");
  name.className = "switcher-title";
  name.textContent = text; // textContent: never parsed as HTML
  row.append(name);
  if (detail) {
    const where = document.createElement("span");
    where.className = "switcher-path";
    where.textContent = detail;
    row.append(where);
  }
  return row;
}

// The same limit as the tree's search, which the last row goes to.
function searchLimit() {
  const search = document.getElementById("q");
  return search && search.maxLength > 0 ? search.maxLength : 200;
}

// The editor lives in a shadow root: the element with focus is inside it.
function focused() {
  let element = document.activeElement;
  while (element?.shadowRoot?.activeElement) {
    element = element.shadowRoot.activeElement;
  }
  return element;
}
