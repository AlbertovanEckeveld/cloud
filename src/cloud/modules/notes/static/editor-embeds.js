// ![[Attachments]] in the editor (ADR-0006, N5b): after ![[ a list of this
// note's attachments; one looks like a link; Ctrl+click (Cmd+click on a Mac)
// or Alt+Enter opens it in a new tab. The reading view shows an image in
// place (markdown.py); the editor shows the name only, so that typing never
// fetches files.
//
// The attachments come from the list under the note (note_page.html), read
// again each time; their names are text, never parsed as HTML.
//
// A file pasted or dropped in the text (N5c-2) becomes an attachment, sent
// as from the note's menu; then ![[name]] goes where it was put, with the
// name the server gave it.

import {
  Decoration,
  EditorView,
  MatchDecorator,
  ViewPlugin,
  keymap,
} from "./vendor/codemirror-view.js";

// As the server reads one (markdown.py): a [[link]] with "!" in front.
const EMBED = /!\[\[([^[\]|\n]{1,1000})(?:\|[^[\]\n]{0,1000})?\]\]/g;
const TYPING = /!\[\[[^[\]|\n]*$/;

// What ![[ offers: a source for the editor's single autocompletion.
export function completeEmbed(context) {
  const typed = context.matchBefore(TYPING);
  if (!typed) {
    return null;
  }
  const closed = context.state.sliceDoc(context.pos, context.pos + 2) === "]]";
  const options = attachments().map((item) => ({
    label: item.name,
    detail: item.image ? "afbeelding" : "bestand",
    type: "text",
    apply: closed ? item.name : `${item.name}]]`,
  }));
  return { from: typed.from + 3, options, validFor: /^[^[\]|\n]*$/ };
}

export function embedFeatures() {
  const openAt = (view, pos) => {
    const name = embedAt(view.state, pos);
    if (name === null) {
      return false;
    }
    const found = attachments().find(
      (item) => item.name.toLowerCase() === name.trim().toLowerCase(),
    );
    if (found) {
      // noopener: the new tab gets no handle on this page.
      window.open(found.url, "_blank", "noopener");
    }
    return true; // a missing one does nothing, but is not a [[link]] either
  };
  return [
    keymap.of([
      { key: "Alt-Enter", run: (view) => openAt(view, view.state.selection.main.head) },
    ]),
    highlight,
    EditorView.domEventHandlers({
      mousedown(event, view) {
        if (event.button !== 0 || !(event.ctrlKey || event.metaKey)) {
          return false;
        }
        const pos = view.posAtCoords({ x: event.clientX, y: event.clientY });
        if (pos === null || !openAt(view, pos)) {
          return false;
        }
        event.preventDefault();
        return true;
      },
    }),
  ];
}

// The name between ![[ and ]] (without |text) of the embed at `pos`, or null.
function embedAt(state, pos) {
  const line = state.doc.lineAt(pos);
  for (const found of line.text.matchAll(EMBED)) {
    const start = line.from + found.index;
    if (start <= pos && pos <= start + found[0].length) {
      return found[1];
    }
  }
  return null;
}

function attachments() {
  const found = [];
  for (const link of document.querySelectorAll(".attachments a[data-name]")) {
    // Only this note's own files: a link elsewhere is never opened.
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith("/notes/")) {
      continue;
    }
    found.push({
      name: link.dataset.name,
      image: link.dataset.image === "true",
      url: url.pathname,
    });
  }
  return found;
}

// --- a file pasted or dropped ----------------------------------------------

// `say(text, kind)`: what happens, in the page's status line.
export function fileFeatures(say) {
  const form = document.querySelector("#note-menu form.attachment-form");
  if (!form) {
    return [];
  }
  // Where each upload under way will put its ![[name]]: moved along with
  // whatever is typed meanwhile.
  const spots = new Set();

  async function upload(view, files, pos) {
    const spot = { pos };
    spots.add(spot);
    const names = [];
    try {
      // One at a time: the server checks the limits for each in turn.
      for (const file of files) {
        say(`"${file.name}" uploaden…`);
        const answer = await send(form, file);
        if (answer.error) {
          say(answer.error, "error");
          break;
        }
        names.push(answer.name);
      }
    } finally {
      spots.delete(spot);
    }
    if (!names.length) {
      return;
    }
    if (names.length === files.length) {
      say(names.length === 1 ? `"${names[0]}" is toegevoegd.` : `${names.length} bestanden toegevoegd.`);
    }
    const text = names.map((name) => `![[${name}]]`).join("\n");
    // The cursor follows only if it is still where the files were put.
    const here = view.state.selection.main.empty && view.state.selection.main.head === spot.pos;
    view.dispatch({
      changes: { from: spot.pos, insert: text },
      selection: here ? { anchor: spot.pos + text.length } : undefined,
      userEvent: "input.paste",
    });
    await refreshList();
  }

  const files = (data) => [...(data?.files || [])];
  return [
    EditorView.updateListener.of((update) => {
      if (update.docChanged) {
        for (const spot of spots) {
          spot.pos = update.changes.mapPos(spot.pos);
        }
      }
    }),
    EditorView.domEventHandlers({
      paste(event, view) {
        const pasted = files(event.clipboardData);
        if (!pasted.length) {
          return false; // text: pasted as usual
        }
        event.preventDefault();
        upload(view, pasted, view.state.selection.main.head);
        return true;
      },
      drop(event, view) {
        const dropped = files(event.dataTransfer);
        if (!dropped.length) {
          return false;
        }
        // Never the browser's own: that would open the file instead.
        event.preventDefault();
        const at = view.posAtCoords({ x: event.clientX, y: event.clientY });
        upload(view, dropped, at ?? view.state.selection.main.head);
        return true;
      },
    }),
  ];
}

async function send(form, file) {
  const fields = new FormData(form); // with the CSRF token
  fields.set("file", file, file.name);
  const response = await fetch(form.action, {
    method: "POST",
    body: fields,
    headers: { Accept: "application/json" },
    credentials: "same-origin",
  }).catch(() => null);
  if (!response) {
    return { error: "Geen verbinding. Probeer het opnieuw." };
  }
  const answer = await response.json().catch(() => ({}));
  if (response.ok && typeof answer.name === "string") {
    return answer;
  }
  if (response.status === 413) {
    return { error: answer.error || "Dit bestand is te groot." };
  }
  return { error: answer.error || "Uploaden lukte niet; probeer het opnieuw." };
}

// The list under the note, as the server shows it now: what ![[ offers.
async function refreshList() {
  const response = await fetch(location.pathname, { credentials: "same-origin" })
    .catch(() => null);
  if (!response || !response.ok) {
    return;
  }
  const page = new DOMParser().parseFromString(await response.text(), "text/html");
  const fresh = page.getElementById("attachments");
  const old = document.getElementById("attachments");
  if (fresh && old) {
    old.replaceChildren(...fresh.childNodes);
  }
}

// --- an embed looks like a link -------------------------------------------

const mark = Decoration.mark({ class: "cm-embed" });
const decorator = new MatchDecorator({ regexp: EMBED, decoration: () => mark });
const highlight = ViewPlugin.fromClass(
  class {
    constructor(view) {
      this.decorations = decorator.createDeco(view);
    }

    update(update) {
      this.decorations = decorator.updateDeco(update, this.decorations);
    }
  },
  { decorations: (plugin) => plugin.decorations },
);
