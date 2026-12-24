// The tree of notes and folders, changed in place (ADR-0006, N2b): a
// context menu (right mouse button, Shift+F10, or the ⋯ button), renaming
// in place (double-click a folder, or F2), Delete, and dragging. A separate
// file, never inline: the CSP only allows scripts from this site.
//
// Everything goes through the same routes as before, with the same CSRF
// check; the server answers in JSON. Names are only ever set as text.
// Without this script the tree still shows and opens everything.

const nav = document.querySelector("nav.tree");
if (nav) {
  start(nav);
}

function start(nav) {
  const status = document.getElementById("tree-status");
  const csrf = nav.dataset.csrf;
  const editing = document.getElementById("note-form"); // the editor's page
  const currentNote = editing ? editing.action.split("/").pop() : null;
  const menu = contextMenu();
  let statusTimer = null;
  // A message for after a reload, which would otherwise wipe it; and after
  // a delete, the batch to take out of the trash again (N4e).
  const CARRIED = "notes:status";
  const CARRIED_UNDO = "notes:undo";
  // A menu stays short: more templates than this, and the first ones show.
  const MAX_TEMPLATES_SHOWN = 10;

  // --- small helpers ------------------------------------------------------

  class Problem extends Error {}

  const say = (text, kind = "", undo = null) => {
    status.textContent = text; // textContent: never parsed as HTML
    status.dataset.kind = kind;
    if (undo) {
      const again = button("Ongedaan maken", "status-action");
      again.addEventListener("click", () => restore(undo));
      status.append(" ", again);
    }
    clearTimeout(statusTimer);
    if (text) {
      statusTimer = setTimeout(() => say(""), undo ? 15000 : 6000);
    }
  };

  async function post(url, fields) {
    const body = new FormData();
    body.set("csrf_token", csrf);
    for (const [name, value] of Object.entries(fields)) {
      // A list is the same field repeated, in its order.
      for (const one of Array.isArray(value) ? value : [value]) {
        body.append(name, one);
      }
    }
    return send(url, body);
  }

  async function send(url, body) {
    const response = await fetch(url, {
      method: "POST",
      body,
      headers: { Accept: "application/json" },
      credentials: "same-origin",
    }).catch(() => null);
    if (!response) {
      throw new Problem("Geen verbinding. Probeer het opnieuw.");
    }
    const answer = await response.json().catch(() => ({}));
    if (response.ok) {
      return answer;
    }
    if (response.status === 404) {
      throw new Problem("Dit bestaat niet meer. Laad de pagina opnieuw.");
    }
    if (response.status === 403) {
      throw new Problem("Je sessie is verlopen. Laad de pagina opnieuw.");
    }
    if (response.status === 413 && !answer.error) {
      throw new Problem("Dit bestand is te groot."); // refused before it was read
    }
    throw new Problem(answer.error || "Dat lukte niet.");
  }

  // The editor saves first, so a change here starts from its revision.
  async function saveEditor() {
    const request = { saved: Promise.resolve(true) };
    document.dispatchEvent(new CustomEvent("notes:flush", { detail: request }));
    return request.saved;
  }

  async function act(work) {
    try {
      await work();
    } catch (error) {
      if (!(error instanceof Problem)) {
        throw error;
      }
      say(error.message, "error");
    }
  }

  const itemOf = (element) => element && element.closest(".tree-item");
  const info = (item) => ({
    kind: item.dataset.kind,
    id: item.dataset.id,
    name: item.dataset.name,
    revision: item.dataset.revision,
  });
  const folderOf = (item) => {
    // The folder a note is in, or a folder's own parent: "" is the top.
    const details = item.closest("details");
    const own = item.dataset.kind === "folder" ? details : null;
    const parent = (own || item).parentElement.closest("details");
    return parent ? parent.querySelector(":scope > summary").dataset.id : "";
  };

  // --- after a change: show the new tree ----------------------------------

  // `relinked`: other notes whose [[links]] the change rewrote (ADR-0006).
  async function refresh(changed, relinked = []) {
    const note = relinked.length === 1
      ? "De links in 1 andere notitie zijn bijgewerkt."
      : `De links in ${relinked.length} andere notities zijn bijgewerkt.`;
    if (relinked.length) {
      sessionStorage.setItem(CARRIED, note);
    }
    // Its text changed on the server: the editor would hold the old one.
    if (!editing || changed === currentNote || relinked.includes(currentNote)) {
      // A list or folder page shows the change too; the editor has saved.
      location.reload();
      return;
    }
    // On the editor's page only the tree and the path: the text, the
    // cursor and the undo history stay as they are.
    const response = await fetch(location.pathname, { credentials: "same-origin" });
    if (!response.ok) {
      location.reload();
      return;
    }
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const open = [...nav.querySelectorAll("details[open] > summary")].map(
      (summary) => summary.dataset.id,
    );
    const parts = ["nav.tree", ".breadcrumb", ".tree-header", "nav.tag-section", "nav.favourites"];
    for (const selector of parts) {
      const fresh = page.querySelector(selector);
      const old = document.querySelector(selector);
      if (fresh && old) {
        old.replaceChildren(...fresh.childNodes);
      }
    }
    for (const id of open) {
      const summary = nav.querySelector(`summary[data-id="${CSS.escape(id)}"]`);
      if (summary) {
        summary.parentElement.open = true;
      }
    }
    decorate();
    sayCarried();
  }

  function sayCarried() {
    const carried = sessionStorage.getItem(CARRIED);
    const undo = sessionStorage.getItem(CARRIED_UNDO);
    sessionStorage.removeItem(CARRIED_UNDO);
    if (carried) {
      sessionStorage.removeItem(CARRIED);
      say(carried, "", undo);
    }
  }

  // --- the actions --------------------------------------------------------

  // `templateId`: a template to start from (N6b); the server fills it in.
  function newNote(folderId, templateId = "") {
    act(async () => {
      await saveEditor();
      const fields = { folder_id: folderId };
      if (templateId) {
        fields.template = templateId;
      }
      const answer = await post("/notes/new", fields);
      location.assign(answer.url);
    });
  }

  // The buttons above the tree (a new note, today's note): the editor saves
  // first, instead of the browser asking whether to leave the page. On the
  // document: the header is swapped after a change (refresh).
  document.addEventListener("submit", (event) => {
    const form = event.target.closest('.tree-header form[method="post"]');
    if (!form) {
      return;
    }
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(form));
    delete fields.csrf_token; // post() adds it
    act(async () => {
      await saveEditor();
      const answer = await post(form.action, fields);
      location.assign(answer.url);
    });
  });

  // The templates, as the server marked them in the tree: one entry each.
  function fromTemplates(folderId) {
    const found = [...nav.querySelectorAll('a.tree-item[data-template="true"]')]
      .slice(0, MAX_TEMPLATES_SHOWN);
    if (!found.length) {
      return [];
    }
    return [
      null,
      ...found.map((template) => [
        `Uit sjabloon: ${template.dataset.name}`,
        "file-plus",
        () => newNote(folderId, template.dataset.id),
      ]),
    ];
  }

  function open(item, inNewTab = false) {
    const url = item.dataset.kind === "note" ? item.href : `/notes/folders/${item.dataset.id}`;
    if (inNewTab) {
      window.open(url, "_blank", "noopener");
    } else {
      saveEditor().then((saved) => saved && location.assign(url));
    }
  }

  // Into the trash, without asking first: "Ongedaan maken" takes it out.
  function remove(item) {
    const { kind, id, name } = info(item);
    // What is open here, if it goes too: this note, or a folder (in) this one.
    const inside = (target) =>
      target === id ||
      (kind === "folder" &&
        item.closest("details").querySelector(`[data-id="${CSS.escape(target)}"]`) !== null);
    const openFolder = location.pathname.match(/^\/notes\/folders\/([^/]+)$/);
    act(async () => {
      if (currentNote && inside(currentNote) && !(await saveEditor())) {
        return;
      }
      const revision = item.dataset.revision; // after the editor's save
      const url = kind === "note" ? `/notes/${id}/delete` : `/notes/folders/${id}/delete`;
      const { trash } = await post(url, { revision });
      const what = kind === "note" ? `"${name}"` : `De map "${name}"`;
      sessionStorage.setItem(CARRIED, `${what} staat in de prullenbak.`);
      sessionStorage.setItem(CARRIED_UNDO, trash);
      const gone = (currentNote && inside(currentNote)) || (openFolder && inside(openFolder[1]));
      if (gone) {
        location.assign("/notes");
      } else {
        await refresh(id);
      }
    });
  }

  function restore(batch) {
    act(async () => {
      say("");
      await post(`/notes/trash/${encodeURIComponent(batch)}/restore`, {});
      sessionStorage.setItem(CARRIED, "Teruggezet.");
      await refresh(null);
    });
  }

  // On or off: the server answers with how it is now (N4d).
  const starred = (id) =>
    document.querySelector(`nav.favourites [data-id="${CSS.escape(id)}"]`) !== null;

  function favourite(id, on) {
    act(async () => {
      await post(`/notes/${id}/favourite`, { on: on ? "1" : "0" });
      await refresh(null);
    });
  }

  // A new order (N4d-2). Refused (409): someone added or took off a
  // favourite elsewhere; then the list as it is now, with why.
  const favouriteIds = () =>
    [...document.querySelectorAll("nav.favourites .favourite-item")].map(
      (item) => item.dataset.id,
    );

  function putInOrder(ids) {
    const list = document.querySelector("nav.favourites .favourite-list");
    for (const id of ids) {
      const item = list.querySelector(`[data-id="${CSS.escape(id)}"]`);
      if (item) {
        list.append(item.parentElement);
      }
    }
  }

  function orderFavourites(ids) {
    act(async () => {
      try {
        await post("/notes/favourites/order", { note_id: ids });
      } catch (error) {
        if (!(error instanceof Problem)) {
          throw error;
        }
        sessionStorage.setItem(CARRIED, error.message);
        await refresh(null);
      }
    });
  }

  function stepFavourite(item, step) {
    const ids = favouriteIds();
    const from = ids.indexOf(item.dataset.id);
    const to = from + step;
    [ids[from], ids[to]] = [ids[to], ids[from]];
    putInOrder(ids);
    orderFavourites(ids);
  }

  function move(item, folderId) {
    const { kind, id } = info(item);
    if (folderId === folderOf(item) || folderId === id) {
      return;
    }
    act(async () => {
      // Always: links in the open note may be rewritten too.
      if (!(await saveEditor())) {
        return;
      }
      const revision = item.dataset.revision;
      const answer = kind === "note"
        ? await post(`/notes/${id}/move`, { revision, folder_id: folderId })
        : await post(`/notes/folders/${id}/move`, { revision, parent_id: folderId });
      await refresh(id, answer.relinked);
    });
  }

  // A name typed in place; Enter keeps it, Escape does not.
  function nameField(name, label, onDone) {
    const field = document.createElement("input");
    field.className = "tree-input";
    field.value = name;
    field.maxLength = 200;
    field.setAttribute("aria-label", label);
    field.spellcheck = false;
    let done = false;
    const finish = (keep) => {
      if (done) {
        return;
      }
      done = true;
      onDone(keep ? field.value.trim() : null, () => {
        done = false; // refused: the field stays, to try again
        field.focus();
      });
    };
    field.addEventListener("keydown", (event) => {
      event.stopPropagation(); // F2, Delete and the like are typing here
      if (event.key === "Enter") {
        event.preventDefault();
        finish(true);
      } else if (event.key === "Escape") {
        event.preventDefault();
        finish(false);
      }
    });
    field.addEventListener("blur", () => finish(true));
    return field;
  }

  function rename(item) {
    const { kind, id, name } = info(item);
    const label = item.querySelector(".tree-name");
    const field = nameField(name, `Nieuwe naam voor ${name}`, (newName, retry) => {
      if (newName === null || newName === "" || newName === name) {
        field.remove();
        label.hidden = false;
        item.focus();
        return;
      }
      act(async () => {
        let answer;
        try {
          // Always: links in the open note may be rewritten too.
          if (!(await saveEditor())) {
            throw new Problem("Sla eerst je tekst op.");
          }
          const revision = item.dataset.revision;
          answer = kind === "note"
            ? await post(`/notes/${id}/rename`, { revision, title: newName })
            : await post(`/notes/folders/${id}/rename`, { revision, name: newName });
        } catch (error) {
          retry();
          throw error;
        }
        await refresh(id, answer.relinked);
      });
    });
    label.hidden = true;
    label.after(field);
    field.focus();
    field.select();
  }

  function newFolder(parentId) {
    let list = nav;
    if (parentId) {
      const summary = nav.querySelector(`summary[data-id="${CSS.escape(parentId)}"]`);
      if (!summary) {
        return;
      }
      summary.parentElement.open = true;
      list = summary.parentElement;
    }
    let ul = list.querySelector(":scope > ul");
    if (!ul) {
      ul = document.createElement("ul");
      list.append(ul);
      nav.querySelector(".tree-empty")?.remove();
    }
    const row = document.createElement("li");
    row.className = "tree-new";
    const field = nameField("", "Naam van de nieuwe map", (name, retry) => {
      if (!name) {
        row.remove();
        return;
      }
      act(async () => {
        try {
          await post("/notes/folders", { name, parent_id: parentId });
        } catch (error) {
          retry();
          throw error;
        }
        await refresh(null);
      });
    });
    row.append(icon("folder"), field);
    ul.prepend(row);
    field.focus();
  }

  function moveDialog(item) {
    const { kind, id, name } = info(item);
    const dialog = document.createElement("dialog");
    dialog.className = "move-dialog";
    const form = document.createElement("form");
    form.method = "dialog";
    const title = document.createElement("h2");
    title.textContent = `"${name}" verplaatsen naar`;
    const select = document.createElement("select");
    select.setAttribute("aria-label", "Map");
    select.append(new Option("Bovenaan (geen map)", ""));
    for (const summary of nav.querySelectorAll("summary.tree-item")) {
      // A folder never into itself or a folder inside it.
      const inside = kind === "folder" && item.parentElement.contains(summary);
      if (!inside) {
        select.append(new Option(pathOf(summary), summary.dataset.id));
      }
    }
    select.value = folderOf(item);
    const actions = document.createElement("p");
    actions.className = "actions";
    const ok = button("Verplaatsen", "");
    ok.type = "submit";
    ok.value = "move";
    const cancel = button("Annuleren", "button-secondary");
    cancel.addEventListener("click", () => dialog.close());
    actions.append(ok, cancel);
    form.append(title, select, actions);
    dialog.append(form);
    document.body.append(dialog);
    dialog.addEventListener("close", () => {
      if (dialog.returnValue === "move") {
        move(item, select.value);
      }
      dialog.remove();
      item.focus();
    });
    dialog.showModal();
    select.focus();
  }

  const pathOf = (summary) => {
    const names = [];
    for (let at = summary.parentElement; at; at = at.parentElement.closest("details")) {
      names.unshift(at.querySelector(":scope > summary").dataset.name);
    }
    return names.join(" / "); // "/" cannot be in a name
  };

  // --- the context menu ---------------------------------------------------

  function menuFor(item) {
    if (!item) {
      return [
        ["Nieuwe notitie", "file-plus", () => newNote("")],
        ["Nieuwe map", "folder-plus", () => newFolder("")],
        ...fromTemplates(""),
      ];
    }
    const kind = item.dataset.kind;
    if (kind === "folder") {
      const id = item.dataset.id;
      return [
        ["Nieuwe notitie hierin", "file-plus", () => newNote(id)],
        ["Nieuwe map hierin", "folder-plus", () => newFolder(id)],
        ...fromTemplates(id),
        null,
        ["Openen als pagina", "folder", () => open(item)],
        ["Naam wijzigen", "pencil", () => rename(item), "F2"],
        ["Verplaatsen naar…", "folder-input", () => moveDialog(item)],
        null,
        ["Verwijderen", "trash", () => remove(item), "Del", "danger"],
      ];
    }
    const id = item.dataset.id;
    const on = starred(id);
    if (item.matches(".favourite-item")) {
      // Without a mouse to drag with (a touch screen, the keyboard).
      const ids = favouriteIds();
      const place = ids.indexOf(id);
      return [
        ["Openen", "file-text", () => open(item)],
        ["Openen in nieuw tabblad", "external-link", () => open(item, true)],
        null,
        place > 0 && ["Omhoog", "arrow-up", () => stepFavourite(item, -1)],
        place < ids.length - 1 && ["Omlaag", "arrow-down", () => stepFavourite(item, 1)],
        ["Uit favorieten", "star", () => favourite(id, false)],
      ].filter((entry) => entry !== false);
    }
    return [
      ["Openen", "file-text", () => open(item)],
      ["Openen in nieuw tabblad", "external-link", () => open(item, true)],
      [on ? "Uit favorieten" : "Aan favorieten toevoegen", "star", () => favourite(id, !on)],
      null,
      ["Naam wijzigen", "pencil", () => rename(item), "F2"],
      ["Verplaatsen naar…", "folder-input", () => moveDialog(item)],
      null,
      ["Verwijderen", "trash", () => remove(item), "Del", "danger"],
    ];
  }

  function contextMenu() {
    const element = document.createElement("div");
    element.className = "context-menu";
    element.setAttribute("role", "menu");
    // "manual", with our own closing: an "auto" popover closes again at
    // once on Linux and macOS, where the menu opens on pressing the right
    // button and releasing it counts as a click outside.
    element.popover = "manual";
    document.body.append(element);
    let returnTo = null;
    const close = () => {
      if (element.matches(":popover-open")) {
        element.hidePopover();
      }
    };
    const outside = (event) => {
      if (!element.contains(event.target)) {
        close();
      }
    };
    element.addEventListener("toggle", (event) => {
      const listen = event.newState === "open" ? addEventListener : removeEventListener;
      listen("pointerdown", outside, true);
      listen("blur", close);
      listen("resize", close);
      listen("scroll", close, true);
      if (event.newState === "closed" && returnTo && !element.contains(document.activeElement)
          && document.activeElement === document.body) {
        returnTo.focus();
      }
    });
    element.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
        returnTo?.focus();
        return;
      }
      const items = [...element.querySelectorAll("[role=menuitem]")];
      const at = items.indexOf(document.activeElement);
      const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
      if (step) {
        event.preventDefault();
        items[(at + step + items.length) % items.length].focus();
      } else if (event.key === "Home" || event.key === "End") {
        event.preventDefault();
        items[event.key === "Home" ? 0 : items.length - 1].focus();
      } else if (event.key === "Tab") {
        close();
      }
    });
    return {
      show(entries, x, y, from) {
        close();
        returnTo = from;
        element.replaceChildren();
        for (const entry of entries) {
          if (!entry) {
            const line = document.createElement("hr");
            line.setAttribute("role", "separator");
            element.append(line);
            continue;
          }
          const [label, symbol, run, key, kind] = entry;
          const choice = button("", kind === "danger" ? "menu-danger" : "");
          choice.setAttribute("role", "menuitem");
          const text = document.createElement("span");
          text.textContent = label;
          choice.append(icon(symbol), text);
          if (key) {
            const hint = document.createElement("kbd");
            hint.textContent = key;
            choice.append(hint);
          }
          choice.addEventListener("click", () => {
            close();
            run();
          });
          element.append(choice);
        }
        element.showPopover();
        // Where it was asked for, but always fully on the screen.
        const { width, height } = element.getBoundingClientRect();
        element.style.left = `${Math.max(4, Math.min(x, innerWidth - width - 4))}px`;
        element.style.top = `${Math.max(4, Math.min(y, innerHeight - height - 4))}px`;
        element.querySelector("[role=menuitem]").focus();
      },
    };
  }

  function showMenu(item, x, y, from) {
    menu.show(menuFor(item), x, y, from);
  }

  nav.parentElement.addEventListener("contextmenu", (event) => {
    if (event.target.closest(".tree-input, .tree-search, .tree-header")) {
      return; // the browser's own menu, to paste a name and the like
    }
    event.preventDefault();
    const item = event.target.closest(".favourite-item") || itemOf(event.target);
    let { clientX: x, clientY: y } = event;
    if (x === 0 && y === 0) {
      // From the keyboard (Shift+F10, the menu key): under the item.
      const box = (item || nav).getBoundingClientRect();
      [x, y] = [box.left + 16, box.bottom];
    }
    showMenu(item, x, y, item || nav);
  });

  // --- mouse and keyboard in the tree -------------------------------------

  nav.addEventListener("click", (event) => {
    const more = event.target.closest(".tree-more");
    if (more) {
      event.preventDefault();
      const item = itemOf(more);
      const box = more.getBoundingClientRect();
      showMenu(item, box.left, box.bottom, more);
      return;
    }
    if (event.target.closest(".tree-input")) {
      event.preventDefault(); // typing a name, not opening the note
    }
  });
  // The favourites above the tree: their own ⋯ (they are not renamed).
  nav.parentElement.addEventListener("click", (event) => {
    const more = event.target.closest("nav.favourites .tree-more");
    if (more) {
      event.preventDefault();
      const box = more.getBoundingClientRect();
      showMenu(more.closest(".favourite-item"), box.left, box.bottom, more);
    }
  });
  nav.addEventListener("dblclick", (event) => {
    const item = itemOf(event.target);
    if (item && item.dataset.kind === "folder" && !event.target.closest(".tree-input")) {
      // Each click of the two toggled the folder: it is as it was.
      event.preventDefault();
      rename(item);
    }
  });
  nav.addEventListener("keydown", (event) => {
    const item = itemOf(event.target);
    if (!item || event.target.closest(".tree-input")) {
      return;
    }
    if (event.key === "F2") {
      event.preventDefault();
      rename(item);
    } else if (event.key === "Delete") {
      event.preventDefault();
      remove(item);
    }
  });

  // --- dragging -----------------------------------------------------------

  const DRAG_TYPE = "application/x-cloud-notes-item";
  let dragged = null;
  let openTimer = null;

  const dropFolder = (target) => {
    // Onto a folder: into it. Onto a note: next to it. Elsewhere: the top.
    const item = itemOf(target);
    if (!item) {
      return "";
    }
    return item.dataset.kind === "folder" ? item.dataset.id : folderOf(item);
  };
  const clearDrop = () => {
    for (const element of nav.querySelectorAll(".drop-target")) {
      element.classList.remove("drop-target");
    }
    nav.classList.remove("drop-target");
  };

  nav.addEventListener("dragstart", (event) => {
    const item = itemOf(event.target);
    if (!item || event.target.closest(".tree-input")) {
      return;
    }
    dragged = item;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData(DRAG_TYPE, item.dataset.id);
  });
  nav.addEventListener("dragover", (event) => {
    if (!dragged || !event.dataTransfer.types.includes(DRAG_TYPE)) {
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    const folderId = dropFolder(event.target);
    const summary = folderId
      ? nav.querySelector(`summary[data-id="${CSS.escape(folderId)}"]`)
      : null;
    clearDrop();
    (summary || nav).classList.add("drop-target");
    // Held over a closed folder for a moment: it opens, to go deeper.
    clearTimeout(openTimer);
    if (summary && !summary.parentElement.open) {
      openTimer = setTimeout(() => {
        summary.parentElement.open = true;
      }, 700);
    }
  });
  nav.addEventListener("dragleave", (event) => {
    if (!nav.contains(event.relatedTarget)) {
      clearDrop();
    }
  });
  nav.addEventListener("drop", (event) => {
    if (!dragged) {
      return;
    }
    event.preventDefault();
    clearDrop();
    clearTimeout(openTimer);
    const item = dragged;
    dragged = null;
    move(item, dropFolder(event.target));
  });
  nav.addEventListener("dragend", () => {
    dragged = null;
    clearDrop();
    clearTimeout(openTimer);
  });

  // --- dragging favourites into an order of one's own (N4d-2) -----------------

  // Shown while dragging: the item moves between the others. Let go outside
  // the list, or Escape, and it goes back to where it was.
  const side = document.querySelector("nav.favourites");
  const FAVOURITE_TYPE = "application/x-cloud-notes-favourite";
  let draggedFavourite = null; // its <li>
  let orderBefore = null;

  side?.addEventListener("dragstart", (event) => {
    const item = event.target.closest(".favourite-item");
    if (!item) {
      return;
    }
    draggedFavourite = item.parentElement;
    orderBefore = favouriteIds();
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData(FAVOURITE_TYPE, item.dataset.id);
    draggedFavourite.classList.add("dragging");
  });
  side?.addEventListener("dragover", (event) => {
    if (!draggedFavourite) {
      return;
    }
    event.preventDefault(); // anywhere in the list: also between items
    event.dataTransfer.dropEffect = "move";
    const over = event.target.closest(".favourite-list > li");
    if (!over || over === draggedFavourite) {
      return;
    }
    const box = over.getBoundingClientRect();
    const below = event.clientY > box.top + box.height / 2;
    over.parentElement.insertBefore(draggedFavourite, below ? over.nextSibling : over);
  });
  side?.addEventListener("drop", (event) => {
    if (!draggedFavourite) {
      return;
    }
    event.preventDefault();
    const before = orderBefore;
    orderBefore = null; // dropped: dragend keeps this order
    const ids = favouriteIds();
    if (ids.join() !== before.join()) {
      orderFavourites(ids);
    }
  });
  side?.addEventListener("dragend", () => {
    if (orderBefore) {
      putInOrder(orderBefore);
    }
    draggedFavourite?.classList.remove("dragging");
    draggedFavourite = null;
    orderBefore = null;
  });

  // --- buttons elsewhere on the page --------------------------------------

  // A file for the open note (N5a): sent as soon as one is chosen, after the
  // editor saved; an error is said here instead of on a bare error page.
  const attach = document.querySelector("#note-menu form.attachment-form");
  attach?.querySelector("input[type=file]").addEventListener("change", () => {
    attach.requestSubmit();
  });
  attach?.addEventListener("submit", (event) => {
    event.preventDefault();
    document.getElementById("note-menu").hidePopover();
    act(async () => {
      if (!(await saveEditor())) {
        return;
      }
      say("Bezig met uploaden…");
      const { name } = await send(attach.action, new FormData(attach));
      sessionStorage.setItem(CARRIED, `"${name}" is toegevoegd.`);
      location.reload(); // the list of attachments below the note
    });
  });

  // The note's own ⋯ menu on its page: the same delete, with its undo.
  const deleteForm = document.querySelector('#note-menu form[action$="/delete"]');
  deleteForm?.addEventListener("submit", (event) => {
    const item = nav.querySelector(
      `.tree-item[data-kind="note"][data-id="${CSS.escape(currentNote || "")}"]`,
    );
    if (item) {
      event.preventDefault();
      document.getElementById("note-menu").hidePopover();
      remove(item);
    }
  });

  // Delegated: the tree's header is replaced after a change.
  document.addEventListener("click", (event) => {
    const add = event.target.closest("[data-action=new-folder]");
    if (add) {
      newFolder(add.dataset.parent);
    }
  });

  // Each item gets a ⋯ button: the menu for touch screens, and for anyone
  // who does not think of the right mouse button.
  function decorate() {
    for (const add of document.querySelectorAll("[data-action=new-folder]")) {
      add.hidden = false; // only with this script does it work
    }
    for (const item of document.querySelectorAll("nav.tree .tree-item, .favourite-item")) {
      item.draggable = true; // a favourite only within its own list
      if (!item.querySelector(".tree-more")) {
        // For the pointer only: the keyboard has Shift+F10 and the menu key.
        const more = document.createElement("span");
        more.className = "tree-more";
        more.setAttribute("aria-hidden", "true");
        more.title = "Acties";
        more.append(icon("ellipsis"));
        item.append(more);
      }
    }
  }
  decorate();
  sayCarried();

  // The editor saved a new title, and links to it elsewhere were rewritten:
  // the tree takes their new revisions, so its next change is not refused.
  // The editor saved other tags: the "Tags" below counts again.
  document.addEventListener("notes:tagged", () => act(() => refresh(null)));
  // What the editor has to say that is no saving (N5c-2: a file pasted).
  document.addEventListener("notes:say", (event) => {
    say(event.detail.text, event.detail.kind);
  });
  document.addEventListener("notes:relinked", (event) => {
    act(() => refresh(null, event.detail.relinked));
  });
}

// --- building blocks ---------------------------------------------------------

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `/static/core/icons/icons.svg#${name}`);
  svg.append(use);
  return svg;
}

function button(label, kind) {
  const element = document.createElement("button");
  element.type = "button";
  element.className = kind;
  element.textContent = label;
  return element;
}
