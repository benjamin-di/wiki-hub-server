/* Same-origin browser client. Tokens are never available to this script. */
"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const labels = {read: "Viewer", contribute: "Contributor", write: "Editor", admin: "Manager", none: "No access"};
  const descriptions = {
    read: "Read pages, sources and history.",
    contribute: "Also submit sources. Accepted ingests save automatically.",
    write: "Also edit through Git or drive and restore content history.",
    admin: "Also share this wiki with other people and manage its settings."
  };
  let stopped = false, requestEpoch = 0;
  const pendingRequests = new Set(), accessInvalidators = new Set();
  const authEvents = typeof BroadcastChannel === "function" ? new BroadcastChannel("wiki-auth") : null;
  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function message(text, error = false, id = "message") {
    const node = $(id);
    if (node) { node.textContent = text; node.classList.toggle("error", error); }
  }
  function clearProtected(text) {
    stopped = true;
    requestEpoch++;
    for (const invalidate of accessInvalidators) invalidate();
    try {
      for (const key of Object.keys(sessionStorage)) {
        if (key.startsWith("wiki-conversation:")) sessionStorage.removeItem(key);
      }
    } catch { /* Protected in-memory content is cleared regardless of storage availability. */ }
    for (const controller of pendingRequests) controller.abort();
    document.title = "Access unavailable · Wiki Hub";
    const area = element("section", undefined, "welcome");
    const heading = element("h1", "Access unavailable"); heading.tabIndex = -1;
    area.append(heading, element("p", text, "muted"));
    const back = element("a", "Go to My wikis", "button"); back.href = "/"; area.append(back);
    $("credential-values")?.replaceChildren();
    for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
    document.querySelector(".suite-nav")?.remove();
    $("main").replaceChildren(area);
    heading.focus();
  }
  const suiteSwitch = document.querySelector("details.suite-switch");
  if (suiteSwitch) {
    document.addEventListener("click", event => {
      if (suiteSwitch.open && !suiteSwitch.contains(event.target)) suiteSwitch.open = false;
    });
    document.addEventListener("keydown", event => {
      if (event.key !== "Escape" || !suiteSwitch.open) return;
      event.preventDefault();
      suiteSwitch.open = false;
      suiteSwitch.querySelector("summary")?.focus();
    });
  }
  authEvents?.addEventListener("message", event => {
    const scope = document.querySelector('meta[name="conversation-scope"]')?.content;
    if ((event.data === "signed-out" || (event.data?.type === "session" && event.data.scope !== scope))
        && document.querySelector('meta[name="csrf-token"]')) {
      clearProtected("You signed out in another tab. Sign in again to continue.");
    }
  });
  const loginScope = document.querySelector('meta[name="conversation-scope"]')?.content;
  if (loginScope) authEvents?.postMessage({type: "session", scope: loginScope});
  async function request(path, data, method = data === undefined ? "GET" : "POST") {
    const signingOut = path === "/auth/logout";
    if (stopped && !signingOut) throw new Error("Your access changed. Reload before continuing.");
    const epoch = requestEpoch, controller = new AbortController();
    pendingRequests.add(controller);
    const headers = {Accept: "application/json"};
    if (data !== undefined) {
      headers["Content-Type"] = "application/json";
      headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    }
    try {
      const response = await fetch(path, {method, headers, signal: controller.signal,
        credentials: "same-origin", cache: "no-store", body: data === undefined ? undefined : JSON.stringify(data)});
      let value;
      if (path.startsWith("/ui/api/workspace-sessions")) {
        const reader = response.body.getReader(), chunks = []; let length = 0;
        try {
          while (true) {
            const part = await reader.read();
            if (part.done) break;
            length += part.value.byteLength;
            if (length > 512 * 1024) throw new Error("Conversation reply exceeded its bound. Check status before retrying.");
            chunks.push(part.value);
          }
          const bytes = new Uint8Array(length); let offset = 0;
          for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
          value = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(bytes));
        } finally { await reader.cancel(); }
      } else value = await response.json();
      if (epoch !== requestEpoch || (stopped && !signingOut)) {
        throw new Error("Your access changed. This response was discarded.");
      }
      if (response.status === 401 || (response.status === 403 && value.access_lost)) {
        clearProtected(value.error || "Your access has changed. Sign in again to continue.");
      }
      if (!response.ok) {
        const error = new Error(value.error || "This request could not be completed.");
        error.status = response.status; error.code = value.code; error.suggestedSlug = value.suggested_slug; throw error;
      }
      return value;
    } finally {
      pendingRequests.delete(controller);
    }
  }
  for (const button of document.querySelectorAll(".close-dialog")) {
    button.addEventListener("click", () => {
      if (button.closest("dialog").id === "confirm-dialog") finishConfirmation(false);
      else button.closest("dialog").close();
    });
  }
  for (const form of document.querySelectorAll(".retire-creation-form")) {
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const slug = form.dataset.wiki;
      if (!await confirmDialog("Retire creation attempt “" + slug + "”?",
        "The saved title and purpose will be removed. This name remains permanently reserved.",
        "Backend storage deletion is unconfirmed and cleanup remains pending. This cannot be undone.",
        true, "Retire attempt")) return;
      const button = form.querySelector("button"); button.disabled = true;
      try {
        const result = await request("/ui/api/creation-attempts/" + encodeURIComponent(slug) + "/retire", {});
        if (result.wiki !== slug || result.status !== "retired" || result.cleanup_pending !== true)
          throw new Error("Retirement could not be confirmed. Refresh Creation attempts to inspect status.");
        location.reload();
      } catch (error) {
        message(error.message || "Retirement is unconfirmed. Refresh Creation attempts before retrying.", true);
      } finally { button.disabled = false; }
    });
  }
  let confirmation = null, confirmationTrigger = null;
  function confirmDialog(title, description, help, destructive = false, apply = "Save change", slug = null) {
    $("confirm-title").textContent = title;
    $("confirm-description").textContent = description;
    $("confirm-help").textContent = help;
    $("confirm-apply").textContent = apply;
    $("confirm-apply").className = "button " + (destructive ? "danger" : "primary");
    $("confirm-name-field").hidden = slug === null;
    $("confirm-name").value = "";
    $("confirm-name").dataset.expected = slug || "";
    $("confirm-apply").disabled = slug !== null;
    confirmationTrigger = document.activeElement;
    const result = new Promise(resolve => { confirmation = resolve; });
    $("confirm-dialog").showModal(); $("confirm-cancel").focus();
    return result;
  }
  function finishConfirmation(accepted) {
    const resolve = confirmation, trigger = confirmationTrigger;
    confirmation = null; confirmationTrigger = null;
    $("confirm-dialog").close();
    if (trigger?.isConnected) trigger.focus();
    resolve?.(accepted);
  }
  $("confirm-dialog")?.addEventListener("cancel", event => {
    event.preventDefault(); finishConfirmation(false);
  });
  $("confirm-apply")?.addEventListener("click", () => finishConfirmation(true));
  $("confirm-name")?.addEventListener("input", () => {
    $("confirm-apply").disabled = $("confirm-name").value !== $("confirm-name").dataset.expected;
  });
  function confirmChange(title, description, help, action, destructive = false) {
    confirmDialog(title, description, help, destructive, destructive ? "Remove access" : "Save change")
      .then(accepted => { if (accepted) action(); });
  }
  $("logout")?.addEventListener("click", async () => {
    authEvents?.postMessage("signed-out");
    clearProtected("Signing out…");
    try { await request("/auth/logout", {}); location.assign("/auth/signed-out"); }
    catch (error) {
      const status = $("main")?.querySelector("p");
      if (status) { status.textContent = error.message || "Sign out failed. Reload the page and try again."; status.className = "status error"; }
    }
  });
  $("drive-download")?.addEventListener("click", () => {
    message("Download requested. Open the Wiki helper from your browser’s downloads, then approve sign-in.",
      false, "drive-download-status");
  });
  $("drive-copy")?.addEventListener("click", async () => {
    const command = $("drive-command");
    try {
      await navigator.clipboard.writeText(command.value);
      message("Copied. Paste into PowerShell and press Enter.", false, "drive-copy-status");
    } catch {
      command.focus(); command.select();
      message("Command selected. Press Ctrl+C to copy, then paste into PowerShell.", false, "drive-copy-status");
    }
  });
  for (const button of document.querySelectorAll("[data-copy]")) {
    let resetTimer = null;
    button.addEventListener("click", async () => {
      const value = button.dataset.copy;
      const original = button.dataset.copyLabel || button.textContent;
      button.dataset.copyLabel = original;
      try {
        await navigator.clipboard.writeText(value);
        button.textContent = "Copied";
        message("Copied to clipboard.", false);
        clearTimeout(resetTimer);
        resetTimer = setTimeout(() => { if (button.isConnected) button.textContent = original; }, 1800);
      } catch {
        message("Copy failed. Select and copy: " + value, true);
      }
    });
  }
  for (const banner of document.querySelectorAll("[data-dismiss-key]")) {
    const key = banner.dataset.dismissKey;
    try {
      if (localStorage.getItem(key) === "1") banner.hidden = true;
    } catch { /* Keep banner visible when browser storage is restricted. */ }
    banner.querySelector("[data-dismiss-banner]")?.addEventListener("click", () => {
      banner.hidden = true;
      try { localStorage.setItem(key, "1"); } catch { /* Ignore storage errors. */ }
    });
  }
  const osTabList = document.querySelector("[data-os-tabs]");
  if (osTabList) {
    const tabs = Array.from(osTabList.querySelectorAll("[data-os]"));
    const panels = Array.from(document.querySelectorAll("[data-os-panel]"));
    const selectOs = (target, focusTab = false) => {
      for (const tab of tabs) {
        const active = tab.dataset.os === target;
        tab.setAttribute("aria-selected", active ? "true" : "false");
        tab.tabIndex = active ? 0 : -1;
        if (active && focusTab) tab.focus();
      }
      for (const panel of panels) {
        panel.hidden = panel.dataset.osPanel !== target;
      }
    };
    for (const [index, tab] of tabs.entries()) {
      tab.addEventListener("click", () => selectOs(tab.dataset.os));
      tab.addEventListener("keydown", event => {
        let next = null;
        if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
        else if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = tabs.length - 1;
        if (next !== null) {
          event.preventDefault();
          selectOs(tabs[next].dataset.os, true);
        }
      });
    }
    const hint = (navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || "").toLowerCase();
    if (hint.includes("mac")) selectOs("macos");
    else if (hint.includes("linux") && !hint.includes("android")) selectOs("linux");
    else selectOs("windows");
  }
  const relativeTimes = document.querySelectorAll("time[data-relative][datetime]");
  if (relativeTimes.length) {
    const nowMs = Date.now();
    for (const node of relativeTimes) {
      const parsed = Date.parse(node.getAttribute("datetime"));
      if (Number.isNaN(parsed)) continue;
      const diffSec = Math.round((nowMs - parsed) / 1000);
      if (diffSec < 0) continue;
      if (diffSec < 60) node.textContent = "just now";
      else if (diffSec < 3600) node.textContent = Math.floor(diffSec / 60) + "m ago";
      else if (diffSec < 86400) node.textContent = Math.floor(diffSec / 3600) + "h ago";
      else if (diffSec < 86400 * 14) node.textContent = Math.floor(diffSec / 86400) + "d ago";
      else node.textContent = new Date(parsed).toLocaleDateString(undefined, {month: "short", day: "numeric", year: "numeric"});
    }
  }
  const filterWikis = () => {
    const query = $("wiki-search").value.toLocaleLowerCase();
    let count = 0;
    for (const row of document.querySelectorAll("[data-wiki-name]")) {
      row.hidden = !row.dataset.wikiName.toLocaleLowerCase().includes(query)
        || ($("wiki-filter")?.value === "owned" && row.dataset.owned !== "true")
        || ($("wiki-filter")?.value === "shared" && row.dataset.owned !== "false")
        || (row.dataset.archived === "true" && !$("show-archived").checked);
      if (!row.hidden) count++;
    }
    const allArchived = Array.from(document.querySelectorAll("[data-wiki-name]"))
      .every(row => row.dataset.archived === "true");
    const archivedOnly = allArchived && !query && $("wiki-filter").value === "all"
      && !$("show-archived").checked;
    $("wiki-all-archived").hidden = !archivedOnly;
    $("wiki-no-match").hidden = count !== 0 || archivedOnly;
  };
  $("show-archived-action")?.addEventListener("click", () => {
    $("show-archived").checked = true; filterWikis(); $("show-archived").focus();
  });
  $("wiki-search")?.addEventListener("input", filterWikis);
  $("show-archived")?.addEventListener("change", filterWikis);
  $("wiki-filter")?.addEventListener("change", filterWikis);
  if ($("wiki-search")) filterWikis();
  let customSlug = false, createSuffix = null, createPending = false, createLocked = false;
  function randomSlugSuffix() {
    return crypto.randomUUID().slice(0, 8);
  }
  function suggestedSlug() {
    if (!createSuffix) createSuffix = randomSlugSuffix();
    let base = $("wiki-title").value.normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
      .toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
    if (!base) base = "wiki";
    else if (!/^[a-z]/.test(base)) base = "wiki-" + base;
    base = base.slice(0, 63 - 1 - createSuffix.length).replace(/-+$/g, "") || "wiki";
    return base + "-" + createSuffix;
  }
  $("create-open")?.addEventListener("click", () => {
    if (!createPending && !createLocked) {
      if (!customSlug) $("wiki-slug").value = suggestedSlug();
    }
    if (!$("create-dialog").open) $("create-dialog").showModal();
    if (!createPending && !createLocked) $("wiki-title").focus();
  });
  $("create-dialog")?.addEventListener("close", () => {
    if (!createPending && !createLocked) createSuffix = null;
  });
  $("wiki-title")?.addEventListener("input", () => {
    if (createPending || createLocked) return;
    if (!customSlug) $("wiki-slug").value = suggestedSlug();
    $("slug-suggestion").hidden = true;
    $("slug-regenerate").hidden = true;
  });
  $("wiki-slug")?.addEventListener("input", () => {
    if (createPending || createLocked) return;
    customSlug = true;
    $("slug-suggestion").hidden = true;
    $("slug-regenerate").hidden = true;
  });
  $("wiki-slug")?.addEventListener("invalid", () => { $("create-advanced").open = true; });
  $("slug-suggestion")?.addEventListener("click", () => {
    if (createPending || createLocked) return;
    $("wiki-slug").value = $("slug-suggestion").dataset.slug;
    customSlug = true;
    $("slug-suggestion").hidden = true;
    $("slug-regenerate").hidden = true;
    $("create-advanced").open = true;
    $("wiki-slug").focus();
  });
  $("slug-regenerate")?.addEventListener("click", () => {
    if (createPending || createLocked) return;
    createSuffix = randomSlugSuffix();
    customSlug = false;
    $("wiki-slug").value = suggestedSlug();
    $("slug-regenerate").hidden = true;
    $("slug-suggestion").hidden = true;
    message("", false, "create-error");
    $("create-advanced").open = true;
    $("wiki-slug").focus();
  });
  $("short-name-form")?.addEventListener("submit", async event => {
    event.preventDefault();
    const form = event.currentTarget, button = event.submitter; button.disabled = true;
    try {
      await request("/ui/api/wikis/" + encodeURIComponent(form.dataset.wiki) + "/short-name",
        {short_name: $("short-name").value, expected_short_name: form.dataset.expectedName,
          expected_name_version: Number(form.dataset.nameVersion)}, "PATCH");
      location.reload();
    } catch (error) {
      if (stopped) return;
      message(error.message, true, "short-name-error");
      const review = error.status === 409 || !error.status || error.status >= 500;
      if (review) {
        const link = element("a", "Reload current alias", "button"); link.href = location.pathname;
        $("short-name-error").append(" ", link);
      }
      button.disabled = review;
    }
  });
  $("rename-cancel")?.addEventListener("click", () => { $("rename-editor").open = false; });
  $("rename-form")?.addEventListener("submit", async event => {
    event.preventDefault();
    const button = event.submitter; button.disabled = true;
    const title = $("rename-title").value.trim();
    try {
      await request("/ui/api/wikis/" + encodeURIComponent(event.currentTarget.dataset.wiki),
        {title, expected_title: event.currentTarget.dataset.expectedTitle,
          update_index: $("rename-index").checked}, "PATCH");
      location.reload();
    } catch (error) {
      if (stopped) return;
      message(error.message, true, "rename-error");
      const review = error.status === 409 || !error.status || error.status >= 500;
      if (review) {
        const link = element("a", "Reload current title", "button"); link.href = location.pathname;
        $("rename-error").append(" ", link);
      }
      button.disabled = review;
    }
  });
  $("create-form")?.addEventListener("submit", async event => {
    event.preventDefault();
    if (createPending || createLocked || stopped) return;
    const button = event.submitter || $("create-form").querySelector('button[type="submit"]');
    const slug = $("wiki-slug").value;
    const fields = [$("wiki-title"), $("wiki-purpose"), $("wiki-slug")];
    createPending = true;
    for (const field of fields) field.readOnly = true;
    if (button) button.disabled = true;
    $("slug-suggestion").hidden = true;
    $("slug-regenerate").hidden = true;
    message("", false, "create-error");
    try {
      const value = await request("/ui/api/wikis", {slug,
        title: $("wiki-title").value.trim(), purpose: $("wiki-purpose").value.trim()});
      if (stopped) return;
      if (value?.slug !== slug || value.status !== "ready") {
        throw new Error("Creation could not be confirmed.");
      }
      createLocked = true;
      location.assign("/wikis/" + encodeURIComponent(value.slug));
    } catch (error) {
      if (stopped) return;
      if (!error.status || error.status >= 500) {
        createLocked = true;
        message(
          "Creation could not be confirmed. Check My wikis and Creation attempts before trying again.",
          true,
          "create-error",
        );
        const links = element("div", undefined, "dialog-actions");
        const myWikis = element("a", "My wikis", "button"); myWikis.href = "/";
        const attempts = element("a", "Creation attempts", "button"); attempts.href = "/creation-attempts";
        links.append(myWikis, attempts);
        $("create-error").append(links);
        return;
      }
      message(error.message === "That short name is unavailable." ? "That wiki ID is unavailable." : error.message, true, "create-error");
      if (error.status === 409) {
        $("create-advanced").open = true;
        $("wiki-slug").focus();
        $("slug-regenerate").hidden = false;
        if (customSlug && error.suggestedSlug) {
          $("slug-suggestion").dataset.slug = error.suggestedSlug;
          $("slug-suggestion").textContent = "Use " + error.suggestedSlug;
          $("slug-suggestion").hidden = false;
        }
      }
      if (button) button.disabled = false;
    } finally {
      createPending = false;
      for (const field of fields) field.readOnly = createLocked;
    }
  });

  $("credential-close")?.addEventListener("click", () => {
    $("credential-values").replaceChildren(); $("credential-dialog").close(); location.reload();
  });
  $("credential-dialog")?.addEventListener("cancel", event => {
    // Do not silently lose a one-time credential with Escape.
    event.preventDefault(); $("credential-close").focus();
  });
  for (const form of document.querySelectorAll(".manage-form[data-endpoint]")) {
    let submitting = false, reviewRequired = false;
    function review(text, label = "Refresh status", href = location.href) {
      message(text, true);
      const link = element("a", label, "button"); link.href = href;
      $("message").append(element("br"), link);
    }
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (submitting || reviewRequired || stopped) return;
      const button = event.submitter || form.querySelector('[type="submit"]');
      submitting = true;
      button.disabled = true;
      const data = {};
      for (const input of form.querySelectorAll("[name]")) {
        data[input.name] = input.type === "checkbox" ? input.checked
          : input.hasAttribute("data-boolean") ? input.value === "true" : input.value;
      }
      try {
        let accepted = true;
        if (form.dataset.archiveTitle) {
          const current = await request(form.dataset.endpoint);
          if (stopped) return;
          const target = data.archived ? ["ready", "archiving"] : ["archived", "reopening"];
          if (!target.includes(current.status)) {
            review("The wiki state changed. Refresh status before choosing an action."); return;
          }
          const title = form.dataset.archiveTitle;
          button.disabled = false; button.focus();
          accepted = await confirmDialog((data.archived ? "Archive “" : "Reopen “") + title + "”?",
            data.archived
              ? "Nobody, including you and agents, can read its content until a Manager reopens it. Git copies and drive views are disconnected. "
                + current.active_ingests + " queued or running ingests will be interrupted and not retried."
              : "Content becomes available under current grants after reopening completes. Interrupted ingests are not retried.",
            "Members and access stay. Existing downloaded copies cannot be recalled.", data.archived,
            data.archived ? "Archive wiki" : "Reopen wiki");
        } else if (form.dataset.confirm) {
          button.disabled = false; button.focus();
          const danger = button.classList.contains("danger");
          accepted = await confirmDialog(
            form.dataset.confirmTitle || "Confirm change",
            form.dataset.confirm,
            form.dataset.confirmHelp || "",
            danger,
            form.dataset.confirmApply || (danger ? "Remove access" : "Save change"),
          );
        }
        if (!accepted || stopped) return;
        button.disabled = true;
        const result = await request(form.dataset.endpoint, data);
        if (stopped) return;
        if (result.credential || result.password) {
          const values = $("credential-values"); values.replaceChildren();
          const fields = result.credential ? {"Agent ID": result.id, "Agent key": result.credential}
            : {"Drive": result.unc, "Username": result.login || result.username, "Password": result.password};
          for (const [label, value] of Object.entries(fields)) {
            values.append(element("dt", label), element("dd", value));
          }
          $("credential-dialog").showModal(); $("credential-close").focus();
        } else if (result.pending) {
          review(form.dataset.pendingMessage || "This update is pending. Refresh its status before retrying.");
        } else location.reload();
      } catch (error) {
        if (!stopped) {
          if (!error.status || error.status >= 500) {
            if (form.dataset.registration) {
              reviewRequired = true;
              const agent = form.dataset.registration === "agent";
              review(agent
                ? (data.client_id ? "The agent registration could not be confirmed. Review your agents before registering again."
                  : "The agent may have been registered, but its key was not received. Review your agents and revoke the new registration before trying again.")
                : "The device may have been created, but its password was not received. Review your devices and revoke the new device before creating another.",
                agent ? "Review agents" : "Review devices", agent ? "/agents" : "/connections");
            } else {
              review("The result could not be confirmed. Refresh status before retrying; the change may already have been applied.");
            }
          } else message(error.message, true);
        }
      } finally { submitting = false; button.disabled = reviewRequired; }
    });
  }

  async function restoreWiki(slug, button) {
    button.disabled = true;
    try {
      const result = await request("/ui/api/wikis/" + encodeURIComponent(slug) + "/restore", {});
      if (stopped) return;
      if (result.pending === false && result.wiki === slug
          && ["ready", "archived", "initializing"].includes(result.status)) location.assign("/trash");
      else message("Restore is pending or unconfirmed. Content stays sealed until restoration completes. "
        + "Refresh Trash to check status before retrying.", true);
    } catch (error) {
      if (!stopped) message(error.status && error.status < 500 ? error.message
        : "Restore could not be confirmed. Refresh Trash to check status before retrying.", true);
    } finally { button.disabled = false; }
  }
  for (const form of document.querySelectorAll(".lifecycle-form")) {
    let submitting = false;
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (submitting || stopped) return;
      const {action, wiki: slug, title} = form.dataset;
      const button = event.submitter || form.querySelector("button");
      submitting = true;
      try {
        if (action === "restore") { await restoreWiki(slug, button); return; }
        button.focus();
        const accepted = await confirmDialog((action === "purge" ? "Permanently delete “" : "Delete “")
          + title + "”?", action === "purge"
          ? "This is irreversible. All wiki content, original sources and retained history will be permanently lost. "
            + "The original slug and every historical alias stay permanently reserved; a new wiki needs a different name."
          : "All access stops, including yours and agents’. Queued and running ingests are interrupted and will not be retried. "
            + "Its owner can recover this wiki from Trash for 30 days; then it is permanently deleted.",
          action === "purge" ? "Type “" + slug + "” to confirm. Existing clones, downloads and backups follow their own retention."
            : "Members and grants are retained. Restore returns the previous state under current access restrictions. "
              + "Existing clones and downloads cannot be recalled.", true,
          action === "purge" ? "Delete permanently" : "Move to Trash", action === "purge" ? slug : null);
        if (!accepted || stopped) return;
        button.disabled = true;
        const base = "/ui/api/wikis/" + encodeURIComponent(slug);
        const result = await request(action === "purge" ? base : base + "/trash",
          action === "purge" ? {confirm: slug} : {}, action === "purge" ? "DELETE" : "POST");
        if (stopped) return;
        const complete = result.pending === false && result.wiki === slug
          && result.status === (action === "purge" ? "purged" : "trashed");
        if (action === "purge") {
          if (complete) location.reload();
          else message("Permanent deletion is pending or unconfirmed. Refresh Trash to check status before retrying.", true);
          return;
        }
        // Leave protected wiki pages after trashing. Undo exists only for a confirmed seal.
        history.replaceState(null, "", "/trash");
        document.title = "Trash · Wiki Hub";
        const area = element("section", undefined, "panel");
        area.append(element("h1", complete ? "Moved to Trash" : "Move to Trash pending or unconfirmed"),
          element("p", complete ? title + " is sealed. " + (result.can_restore === true
            ? "Recover it within 30 days." : "Only its owner can restore it within 30 days.")
            : "Completion has not been confirmed. Open Trash to check status before retrying."));
        const status = element("div", "", "status"); status.id = "message"; status.setAttribute("role", "status");
        area.append(status);
        if (complete && result.can_restore === true) {
          const undo = element("button", "Undo", "button primary"); undo.type = "button";
          undo.addEventListener("click", () => restoreWiki(slug, undo)); area.append(undo);
        }
        const link = element("a", "Open Trash", "button"); link.href = "/trash"; area.append(link);
        $("main").replaceChildren(area);
        area.querySelector("h1").tabIndex = -1; area.querySelector("h1").focus();
      } catch (error) {
        if (!stopped) message(error.status && error.status < 500 ? error.message
          : "The result could not be confirmed. Open Trash to check status before retrying; the change may already be applied.", true);
      } finally { submitting = false; button.disabled = false; }
    });
  }

  const refreshNames = $("refresh-account-names");
  if (refreshNames) {
    const refreshAccountNames = async () => {
      if (refreshNames.disabled || stopped) return;
      refreshNames.disabled = true;
      message("Updating account names…", false, "profile-message");
      try {
        const result = await request("/ui/api/accounts/profiles", {});
        if (stopped) return;
        const people = new Map(result.people.map(person => [person.subject, person]));
        for (const row of document.querySelectorAll("[data-account]")) {
          const person = people.get(row.dataset.account);
          if (!person) continue;
          row.querySelector("[data-account-name]").textContent = person.name;
          row.querySelector("[data-account-detail]").textContent = person.email || person.username || person.subject;
        }
        const missing = Number(result.not_found || 0);
        const missingLabel = `${missing} ${missing === 1 ? "account was" : "accounts were"} not found in the identity provider.`;
        if (result.unavailable && missing) {
          message(`Some account names could not be refreshed, and ${missingLabel} Saved names and account settings remain available. Try Refresh names again shortly.`, true, "profile-message");
        } else if (result.unavailable) {
          message("Some account names could not be refreshed. Saved names and account settings remain available. Try Refresh names again shortly.", true, "profile-message");
        } else if (missing) {
          message(`Account names updated. ${missingLabel}`, false, "profile-message");
        } else {
          message("Account names updated.", false, "profile-message");
        }
      } catch (error) { if (!stopped) message(error.message, true, "profile-message"); }
      finally { refreshNames.disabled = false; }
    };
    refreshNames.addEventListener("click", refreshAccountNames);
    refreshAccountNames();
  }

  const sources = $("sources-page");
  if (sources) {
    const base = "/ui/api/wikis/" + encodeURIComponent(sources.dataset.wiki);
    const receiptKey = "wiki-submission:" + sources.dataset.subject + ":" + sources.dataset.wiki;
    let pending = null, sending = false, checkingSubmission = false, refreshing = false, refreshAgain = false, timer, polls = 0;
    try { pending = JSON.parse(sessionStorage.getItem(receiptKey)); } catch { /* Storage may be disabled. */ }
    if (!pending || typeof pending.id !== "string" || typeof pending.fingerprint !== "string") pending = null;
    function remember(value) {
      pending = value;
      try {
        if (value) sessionStorage.setItem(receiptKey, JSON.stringify(value));
        else sessionStorage.removeItem(receiptKey);
      } catch { /* The receipt stays in memory; source bytes never enter browser storage. */ }
    }
    function notice(text, error = false) { message(text, error, "source-message"); }
    function accepted(job, clearDraft = true) {
      remember(null);
      $("source-check").hidden = true;
      $("source-different").hidden = true;
      const text = document.querySelector('[name="source-kind"]:checked').value === "text";
      const otherDraft = text ? $("source-file").files.length : $("source-name").value || $("source-text").value;
      if (clearDraft) {
        // Clear only the confirmed source, keeping drafts entered in the other mode.
        if (text) { $("source-name").value = ""; $("source-text").value = ""; }
        else $("source-file").value = "";
        if (otherDraft) {
          document.querySelector('[name="source-kind"][value="' + (text ? "file" : "text") + '"]').checked = true;
          chooseKind();
        }
      }
      notice(clearDraft && !otherDraft ? "Source received. Its progress is shown below; you can leave this page."
        : "Previous source received. Your unsent source is still here and has not been submitted.");
      polls = 0;
    }
    async function refreshSources() {
      if (stopped || document.hidden) return;
      if (refreshing) { refreshAgain = true; return; }
      refreshing = true; clearTimeout(timer);
      try {
        const result = await request(base + "/sources");
        if (stopped) return;
        message("", false, "sources-error");
        if ($("source-form")) $("source-form").hidden = result.access.read_only || result.access.role === "read";
        $("overview-sharing")?.toggleAttribute("hidden", !result.access.manage);
        $("rename-editor")?.toggleAttribute("hidden", !result.access.manage || result.access.read_only);
        $("wiki-label").textContent = result.access.label;
        document.title = result.access.label + " · Wiki Hub";
        $("wiki-ownership").textContent = result.access.is_owner
          ? "Owned by you · shared with " + result.access.shared_count : "Shared by " + result.access.owner.name;
        $("overview-access").textContent = result.access.private ? "Only you have access"
          : result.access.is_owner ? "Owner" : labels[result.access.role];
        if ($("source-heading")) $("source-heading").textContent = result.has_sources ? "Add a source" : "Add your first source";
        $("source-folders")?.replaceChildren(...(result.filing_folders || []).map(folder => {
          const option = element("option"); option.value = folder.path; return option;
        }));
        const list = $("source-jobs");
        const openJobs = new Set(
          Array.from(list.querySelectorAll("article[data-job]"))
            .filter(row => row.querySelector("details")?.open)
            .map(row => row.dataset.job)
        );
        const focusedSummaryJob = document.activeElement?.closest?.("#source-jobs article[data-job]")?.dataset.job || null;
        list.replaceChildren();
        const states = {queued: "Waiting to organize", running: "Organizing", publishing: "Saving",
          completed: "Saved automatically", failed: "Needs review · failed", interrupted: "Needs review · interrupted",
          uncertain: "Needs review · save not confirmed"};
        if (!result.jobs.length) list.append(element("p", "No sources submitted yet.", "muted"));
        let refocusSummary = null;
        for (const job of result.jobs) {
          const row = element("article", undefined, "activity-item"); row.dataset.job = job.id;
          row.append(element("strong", job.filename), element("p", states[job.status] || job.status));
          if (job.filed_path) row.append(element("p", "Filed as: " + job.filed_path, "help"));
          if (job.filing_note) row.append(element("p", job.filing_note, "help"));
          if (job.error) row.append(element("p", job.error, "error"));
          if (["failed", "interrupted", "uncertain"].includes(job.status)) {
            row.append(element("p", "Review this source before submitting it again. It will not be retried automatically.", "help"));
          }
          const detail = element("details"), summary = element("summary", "Job details"); detail.append(summary);
          if (openJobs.has(job.id)) detail.open = true;
          if (focusedSummaryJob === job.id) refocusSummary = summary;
          detail.append(element("p", "Job: " + job.id, "help"));
          if (job.revision) detail.append(element("p", "Accepted revision: " + job.revision, "help"));
          row.append(detail); list.append(row);
        }
        if (refocusSummary) refocusSummary.focus();
        if (result.jobs.some(job => ["queued", "running", "publishing"].includes(job.status)) && polls++ < 40) {
          timer = setTimeout(refreshSources, 3000);
        }
      } catch (error) { if (!stopped) message(error.message, true, "sources-error"); }
      finally {
        refreshing = false;
        if (refreshAgain) { refreshAgain = false; refreshSources(); }
      }
    }
    function chooseKind() {
      const text = document.querySelector('[name="source-kind"]:checked')?.value === "text";
      $("source-file-fields").hidden = text; $("source-text-fields").hidden = !text;
      $("source-file").disabled = text; $("source-file").required = !text;
      for (const id of ["source-name", "source-text"]) { $(id).disabled = !text; $(id).required = text; }
    }
    document.querySelectorAll('[name="source-kind"]').forEach(input => input.addEventListener("change", chooseKind));
    async function checkSubmission() {
      if (!pending || sending || checkingSubmission || stopped) return;
      checkingSubmission = true;
      for (const id of ["source-check", "source-submit", "source-inputs", "source-different"]) $(id).disabled = true;
      try {
        const result = await request(base + "/submission?id=" + encodeURIComponent(pending.id));
        if (stopped) return;
        if (result.job) {
          let clearDraft = !$("source-file").files.length && !$("source-name").value && !$("source-text").value;
          if (!clearDraft) {
            try { clearDraft = (await sourceInput()).fingerprint === pending.fingerprint; }
            catch { /* Keep partial or invalid unsent edits as well. */ }
          }
          accepted(result.job, clearDraft); await refreshSources();
        }
        else notice("No saved submission found yet. Check again or retry the same source; it won't create a duplicate.", true);
      } catch (error) { if (!stopped) notice(error.message, true); }
      finally {
        checkingSubmission = false;
        for (const id of ["source-check", "source-submit", "source-inputs", "source-different"]) {
          if ($(id)) $(id).disabled = false;
        }
      }
    }
    $("source-check")?.addEventListener("click", checkSubmission);
    $("source-different")?.addEventListener("click", () => {
      if (sending || checkingSubmission || stopped || !window.confirm("This clears the current inputs without cancelling the previous submission. It may still finish; check recent activity before adding it again. Start a different source?")) return;
      remember(null); $("source-form").reset(); chooseKind();
      $("source-check").hidden = true; $("source-different").hidden = true;
      notice("Ready for a different source. The previous submission has not been cancelled.");
    });
    $("sources-refresh").addEventListener("click", () => { polls = 0; refreshSources(); });
    async function sourceInput() {
      let bytes, filename;
      if (document.querySelector('[name="source-kind"]:checked').value === "text") {
        filename = $("source-name").value.trim() + ".txt";
        if (!$("source-text").value.trim()) throw new Error("Paste some text before adding this source.");
        bytes = new TextEncoder().encode($("source-text").value);
      } else {
        const file = $("source-file").files[0];
        if (!file || file.size > Number(sources.dataset.limit)) throw new Error("Choose a file within the size limit.");
        filename = file.name; bytes = new Uint8Array(await file.arrayBuffer());
      }
      if (!bytes.length || bytes.length > Number(sources.dataset.limit)) throw new Error("The source is empty or exceeds the size limit.");
      const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
        value => value.toString(16).padStart(2, "0")).join("");
      const folder = $("source-folder").value;
      const placement = folder ? {mode: "exact", folder} : {mode: "auto"};
      const fingerprint = filename + ":" + digest + (folder ? ":" + folder.replace(/\/$/, "") : "");
      return {bytes, filename, fingerprint, placement};
    }
    $("source-form")?.addEventListener("submit", async event => {
      event.preventDefault(); if (sending || checkingSubmission || stopped) return;
      const recovering = Boolean(pending);
      sending = true; $("source-submit").disabled = true; $("source-inputs").disabled = true;
      let submitted = false;
      try {
        const {bytes, filename, fingerprint, placement} = await sourceInput();
        if (pending && pending.fingerprint !== fingerprint) {
          throw new Error("A previous submission is unconfirmed. Check it first, or retry with the same name, source and folder.");
        }
        if (!pending) remember({id: crypto.randomUUID(), fingerprint});
        let binary = "";
        for (let offset = 0; offset < bytes.length; offset += 8192) {
          binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
        }
        notice("Sending source…");
        submitted = true;
        const job = await request(base + "/sources", {filename, content_base64: btoa(binary), submission_id: pending.id, placement});
        if (stopped) return;
        accepted(job); await refreshSources();
      } catch (error) {
        if (stopped) return;
        notice(error.message, true);
        if (pending && submitted) {
          if (!recovering && error.status && error.status < 500 && error.status !== 429) remember(null);
          else {
            $("source-check").hidden = false;
            $("source-different").hidden = false;
            notice(recovering && error.status && error.status < 500
              ? error.message + " The earlier submission is still unconfirmed. Check its status before retrying."
              : "Submission could not be confirmed. Check its status before retrying. Your source has not been cleared.", true);
            if (!error.status || error.status === 429 || error.status >= 500) {
              polls = 0;
              await refreshSources();
            }
          }
        }
      } finally {
        sending = false;
        if ($("source-submit")) { $("source-submit").disabled = false; $("source-inputs").disabled = false; }
      }
    });
    if (pending && $("source-form")) {
      $("source-check").hidden = false; $("source-different").hidden = false; checkSubmission();
    }
    window.addEventListener("focus", refreshSources);
    window.addEventListener("pageshow", event => { if (event.persisted) refreshSources(); });
    document.addEventListener("visibilitychange", refreshSources);
    refreshSources();
  }

  const conversationPage = $("conversation-page");
  if (conversationPage) {
    const namespace = "wiki-conversation:" + loginScope + ":", key = namespace + conversationPage.dataset.wiki;
    const base = "/ui/api/workspace-sessions", output = $("conversation-output");
    let state = {}, currentEpoch = null, cursor = 0, timer = null, polling = false, acting = false, ready = false;
    let lastPoll = 0, transcriptGeneration = 0;
    const turns = new Map();
    const id = () => crypto.randomUUID().replaceAll("-", "");
    const isId = value => typeof value === "string" && /^[a-f0-9]{32}$/.test(value);
    try {
      for (const stored of Object.keys(sessionStorage)) {
        if (stored.startsWith("wiki-conversation:") && !stored.startsWith(namespace)) sessionStorage.removeItem(stored);
      }
      const saved = JSON.parse(sessionStorage.getItem(key));
      if (saved && /^[a-f0-9]{16}$/.test(saved.session) && (!saved.conversation || isId(saved.conversation))
          && (!saved.turn || isId(saved.turn))
          && (!saved.contextEpoch || (Number.isSafeInteger(saved.contextEpoch) && saved.contextEpoch > 0))
          && (!saved.openRequest || (isId(saved.openRequest.id) && typeof saved.openRequest.fresh === "boolean"))
          && (!saved.pending || (isId(saved.pending.request_id) && /^[a-f0-9]{64}$/.test(saved.pending.hash)))) state = saved;
    } catch { /* Sending refuses below if its receipt cannot be persisted. */ }
    const notice = (text, error = false) => message(text, error, "conversation-status");
    function remember() {
      sessionStorage.setItem(key, JSON.stringify(state));
    }
    function controls() {
      if (stopped) return;
      $("workspace-open").disabled = acting;
      for (const name of ["conversation-resume", "conversation-new"]) $(name).disabled = acting || !ready;
      $("workspace-stop").disabled = acting || !state.session;
      $("conversation-check").disabled = acting || !state.conversation || !ready;
      $("conversation-cancel").disabled = acting || !state.turn;
      const writable = ready && state.conversation && state.contextEpoch === currentEpoch && !state.active;
      $("conversation-prompt").disabled = acting || !writable;
      $("conversation-send").disabled = acting || !writable;
      $("conversation-send").textContent = state.pending ? "Check/retry saved submission" : "Send prompt";
    }
    function discardTranscript() {
      transcriptGeneration++; clearTimeout(timer); output.replaceChildren(); turns.clear(); cursor = 0;
    }
    accessInvalidators.add(() => { discardTranscript(); state = {}; ready = false; });
    function failed(error) {
      if (stopped) return;
      if (error.status === 403) {
        discardTranscript(); state = {session: state.session};
        try { remember(); } catch { /* No protected content is persisted. */ }
        notice("Retained content is unavailable under your current access. You can start a new empty conversation.", true);
      } else {
        if ([409, 503].includes(error.status)) { discardTranscript(); ready = false; controls(); }
        if (error.status === 429) timer = setTimeout(poll, 1500);
        notice(state.pending ? "Submission unconfirmed. Check status before explicitly retrying the same prompt and ID. "
          + error.message : error.message, true);
      }
    }
    function snapshot(value) {
      if (!isId(value.conversation) || !Number.isSafeInteger(value.context_epoch)) throw new Error("Invalid conversation state.");
      state.conversation = value.conversation; state.contextEpoch = value.context_epoch;
      state.active = Boolean(value.active_turn); state.turn = value.active_turn?.turn || null;
      remember(); controls();
      notice(state.contextEpoch !== currentEpoch
        ? "Retained conversation from an earlier epoch. Start a new empty conversation before another turn."
        : state.pending ? "Submission unconfirmed. Inspect output first; only an explicit retry uses the saved ID."
        : state.active ? "Turn is running…" : "Ready for your prompt.");
    }
    async function sessionStatus() {
      const rows = (await request(base)).filter(row => row.status !== "closed");
      const view = rows.find(row => row.wiki === conversationPage.dataset.wiki && row.id === state.session)
        || rows.find(row => row.wiki === conversationPage.dataset.wiki);
      if (view) {
        if (state.session && view.id !== state.session) { discardTranscript(); state = {}; }
        state.session = view.id; ready = view.status === "running"; currentEpoch = view.epoch || null;
        remember();
        if (!ready) {
          discardTranscript();
          notice("Workspace " + view.status + ". Its retained edits are preserved.");
        }
      } else {
        discardTranscript(); state = {}; ready = false; remember();
        notice("Open a workspace to begin.");
      }
      controls(); return ready;
    }
    async function poll() {
      if (stopped || polling || acting || document.hidden || !state.session) return;
      clearTimeout(timer);
      const elapsed = performance.now() - lastPoll;
      if (lastPoll && elapsed < 1100) { timer = setTimeout(poll, 1100 - elapsed); return; }
      lastPoll = performance.now();
      polling = true;
      try {
        if (!await sessionStatus()) { if (state.session) timer = setTimeout(poll, 1500); return; }
        if (!state.conversation) return;
        const generation = transcriptGeneration;
        const batch = await request(base + "/" + state.session + "/events", {
          request_id: id(), conversation: state.conversation, after: cursor});
        if (stopped) return;
        if (!await sessionStatus() || stopped || generation !== transcriptGeneration) return;
        if (!Number.isSafeInteger(batch.next) || batch.next !== cursor + batch.events.length) throw new Error("Invalid output cursor.");
        for (const event of batch.events) {
          let row = turns.get(event.turn);
          if (!row) {
            row = element("article", undefined, "activity-item");
            const status = element("p", "Turn output"), text = element("pre");
            text.style.whiteSpace = "pre-wrap"; text.style.overflowWrap = "anywhere";
            row.append(status, text); output.append(row); turns.set(event.turn, row);
          }
          if (event.type === "text") row.lastChild.append(document.createTextNode(event.payload.text));
          else {
            row.firstChild.textContent = event.payload.state + (event.payload.reason === "none" ? "" : " · " + event.payload.reason);
            state.turn = event.turn; state.active = ["accepted", "running"].includes(event.payload.state);
            if (!state.pending) notice(state.active ? "Turn is running…" : "Turn " + event.payload.state + ".");
          }
        }
        cursor = batch.next; remember(); controls();
        timer = setTimeout(poll, 1500);
      } catch (error) { failed(error); }
      finally { polling = false; }
    }
    async function act(action) {
      if (stopped || acting) return;
      acting = true; clearTimeout(timer); controls();
      try { await action(); }
      catch (error) { failed(error); }
      finally { acting = false; controls(); if (!stopped && state.session) timer = setTimeout(poll, 1500); }
    }
    $("workspace-open").addEventListener("click", () => act(async () => {
      const view = await request(base, {wiki: conversationPage.dataset.wiki});
      if (state.session && state.session !== view.id) { discardTranscript(); state = {}; }
      state.session = view.id; remember();
      if (await sessionStatus()) notice("Workspace ready. Resume a conversation or start an empty one.");
      else timer = setTimeout(poll, 1500);
    }));
    async function openConversation(fresh) {
      if (fresh && !await confirmDialog("Start a new empty conversation?", "Earlier transcripts and edits remain retained.",
        "They will not be copied into the new model context.", false, "Start empty")) return;
      return act(async () => {
        if (!ready || !state.session) return;
        if (!state.openRequest || state.openRequest.fresh !== fresh) state.openRequest = {id: id(), fresh};
        remember();
        const result = await request(base + "/" + state.session + "/conversation", {
          request_id: state.openRequest.id, new_conversation: fresh});
        discardTranscript(); state.pending = null; state.openRequest = null; snapshot(result);
      });
    }
    $("conversation-resume").addEventListener("click", () => openConversation(false));
    $("conversation-new").addEventListener("click", () => openConversation(true));
    $("conversation-check").addEventListener("click", () => act(async () => {
      snapshot(await request(base + "/" + state.session + "/status", {
        request_id: id(), conversation: state.conversation}));
    }));
    $("conversation-form").addEventListener("submit", event => {
      event.preventDefault();
      act(async () => {
        const epoch = requestEpoch, prompt = $("conversation-prompt").value, bytes = new TextEncoder().encode(prompt);
        if (!bytes.length || bytes.length > 65536) throw new Error("Enter a prompt up to 64 KiB of UTF-8 text.");
        const hash = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
          value => value.toString(16).padStart(2, "0")).join("");
        if (stopped || epoch !== requestEpoch) return;
        if (state.pending && state.pending.hash !== hash) throw new Error("An earlier submission is unconfirmed. Check status or enter the same prompt for an explicit retry.");
        if (!state.pending) state.pending = {request_id: id(), hash};
        remember();
        notice("Submitting… If the response is lost, this request will not be replayed automatically.");
        try {
          const turn = await request(base + "/" + state.session + "/submit", {
            request_id: state.pending.request_id, conversation: state.conversation, prompt});
          state.turn = turn.turn; state.active = ["accepted", "running"].includes(turn.state);
          state.pending = null; remember(); $("conversation-prompt").value = "";
          notice("Turn " + turn.state + ".");
        } catch (error) {
          if (!stopped) notice("Submission unconfirmed. Check status before explicitly retrying the same prompt and ID.", true);
          throw error;
        }
      });
    });
    $("conversation-cancel").addEventListener("click", () => act(async () => {
      await request(base + "/" + state.session + "/cancel", {
        request_id: id(), conversation: state.conversation, turn: state.turn});
      notice("Cancellation requested. Check status to inspect the retained outcome.");
    }));
    $("workspace-stop").addEventListener("click", () => act(async () => {
      await request(base + "/" + state.session + "/stop", {});
      discardTranscript(); state = {}; ready = false; remember(); notice("Stop requested. Unpublished edits and history remain retained.");
    }));
    window.addEventListener("focus", () => { if (!stopped) poll(); });
    document.addEventListener("visibilitychange", () => { if (!document.hidden && !stopped) poll(); });
    act(async () => { if (await sessionStatus() && state.conversation) {
      snapshot(await request(base + "/" + state.session + "/status", {request_id: id(), conversation: state.conversation}));
    }});
  }

  const root = $("access-page");
  if (!root) {
    if (!document.querySelector('meta[name="csrf-token"]')) return;
    let checking = false;
    const revalidate = async () => {
      if (checking || stopped || document.hidden) return;
      checking = true;
      try {
        const query = "page=" + encodeURIComponent(location.pathname + location.search);
        await request("/ui/api/session?" + query);
      }
      catch (error) { if (!stopped) message(error.message, true); }
      finally { checking = false; }
    };
    window.addEventListener("focus", revalidate);
    window.addEventListener("pageshow", event => { if (event.persisted) revalidate(); });
    document.addEventListener("visibilitychange", revalidate);
    return;
  }
  const base = "/ui/api/wikis/" + encodeURIComponent(root.dataset.wiki);
  let state = null, dirty = false, selected = null, searchSerial = 0, searchTimer, pollTimer, polls = 0;
  let loadSerial = 0;
  function who(person) { return person?.name === "Unknown person" ? person.subject : person?.name || "Unknown person"; }
  function details(person) { return person.email || person.username || person.subject; }
  function roleSelect(value, agent, name) {
    const select = element("select"); select.setAttribute("aria-label", "Role for " + name);
    for (const key of agent ? ["read", "contribute"] : ["read", "contribute", "write", "admin"]) {
      const option = element("option", labels[key]); option.value = key; select.append(option);
    }
    select.value = value; return select;
  }
  function personRow(person) {
    const row = element("div", undefined, "member");
    const avatar = element("div", (person.name || "?").slice(0, 1).toUpperCase(), "avatar");
    avatar.setAttribute("aria-hidden", "true");
    const text = element("div", undefined, "member-name");
    text.append(element("strong", who(person) + (person.subject === root.dataset.subject ? " (you)" : "")),
      element("span", details(person), "small muted"));
    row.append(avatar, text); return row;
  }
  function memberFocus() {
    const control = document.activeElement;
    const row = control.closest("[data-member]");
    return row && control.dataset.accessControl ? {subject: row.dataset.member, control: control.dataset.accessControl} : null;
  }
  function restoreMemberFocus(focus) {
    if (!focus) return;
    const row = Array.from($("member-list").children).find(row => row.dataset.member === focus.subject);
    const control = row?.querySelector('[data-access-control="' + focus.control + '"]');
    // A saved draft loses its Save button; a removed member loses its whole row.
    const target = control && !control.hidden && !control.disabled
      ? control : row?.querySelector("select, button:not([hidden]):not(:disabled)");
    (target || $("add-open")).focus();
  }
  function renderMembers() {
    const focus = memberFocus();
    const list = $("member-list"); list.replaceChildren();
    const owner = personRow(state.owner_profile);
    const fixed = element("span", "Owner · fixed", "pill");
    fixed.title = "Owner access cannot be changed by sharing"; owner.append(fixed); list.append(owner);
    for (const grant of state.grants) {
      const row = personRow(grant.profile); row.dataset.member = grant.subject;
      if (grant.profile.agent) {
        row.querySelector(".member-name").append(element("span", "Agent · owner: " + grant.profile.owner, "small muted"));
      }
      if (!grant.pending && grant.effective_role !== grant.role) {
        row.querySelector(".member-name").append(element("span", "Effective access: "
          + (labels[grant.effective_role] || "No access") + ". Current account, owner or archive restrictions apply.", "small muted"));
      }
      if (grant.pending) {
        row.classList.add("has-pending");
        row.append(element("span", grant.role === "none" ? "Removal pending" : labels[grant.role] + " pending", "pill"));
        const notice = element("div", undefined, "pending-notice");
        notice.append(element("p", "Wiki API access is blocked while this change is pending. Git or drive access may remain until the update completes."));
        const retry = element("button", "Retry update", "button"); retry.type = "button";
        retry.dataset.accessControl = "retry";
        const operation = state.pending_operations.find(op => op.subject === grant.subject);
        retry.addEventListener("click", () => mutate(grant.subject, grant.role, retry, operation?.id, Boolean(operation)));
        notice.append(retry); row.append(notice);
      } else {
        const controls = element("div", undefined, "member-controls");
        const select = roleSelect(grant.role, grant.profile.agent, who(grant.profile));
        select.dataset.accessControl = "role";
        const save = element("button", "Save", "button primary"); save.type = "button"; save.hidden = true;
        save.dataset.accessControl = "save";
        select.addEventListener("change", () => {
          save.hidden = select.value === grant.role;
          dirty = Array.from(list.querySelectorAll(".member-controls .primary")).some(button => !button.hidden);
          select.title = descriptions[select.value];
        });
        const apply = () => mutate(grant.subject, select.value, save);
        save.addEventListener("click", () => {
          if (grant.subject === root.dataset.subject && select.value !== "admin") {
            confirmChange("Change your own access?", "You will no longer be able to manage access to this wiki.",
              "Another manager or the owner would need to restore your Manager role.", apply);
          } else if (select.value === "admin") {
            confirmChange("Make " + who(grant.profile) + " a Manager?",
              "They will be able to share this wiki with other people and manage its settings.", "", apply);
          } else apply();
        });
        const remove = element("button", "Remove", "button subtle danger"); remove.type = "button";
        remove.dataset.accessControl = "remove";
        remove.setAttribute("aria-label", "Remove access for " + who(grant.profile));
        remove.addEventListener("click", () => confirmChange("Remove access?",
          "Remove " + who(grant.profile) + " from this wiki?",
          "This also stops new managed copies. Previously downloaded content cannot be recalled.",
          () => mutate(grant.subject, "none", remove), true));
        controls.append(select, save, remove); row.append(controls);
      }
      list.append(row);
    }
    restoreMemberFocus(focus);
  }
  function renderActivity() {
    const list = $("activity-list"); list.replaceChildren();
    if (!state.activity.length) list.append(element("p", "No access changes have been recorded yet.", "muted small"));
    for (const activity of state.activity) {
      const row = element("div", undefined, "activity-item");
      if (activity.kind === "rename") {
        row.append(element("span", who(activity.actor_profile) + " renamed “" + activity.old_title +
          "” to “" + activity.new_title + "”."));
      } else if (activity.kind === "short_name") {
        row.append(element("span", who(activity.actor_profile) + " changed the short name from “" +
          activity.old_title + "” to “" + activity.new_title + "”."));
      } else {
        const confirmed = activity.status === "completed";
        const role = activity.role === "none"
          ? (confirmed ? "removed access for " : "requested removal of access for ")
          : (confirmed ? "set " : "requested ") + labels[activity.role] + " access for ";
        row.append(element("span", who(activity.actor_profile) + " " + role + who(activity.target_profile) + "."));
      }
      const time = element("time", new Date(activity.created).toLocaleString() + " · " + activity.status, "activity-time");
      time.dateTime = activity.created; row.append(time); list.append(row);
    }
  }
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (state?.grants.some(grant => grant.pending) && polls < 20 && !stopped) {
      pollTimer = setTimeout(() => { polls++; if (!document.hidden) loadAccess(); else schedulePoll(); }, 3000);
    }
  }
  function memberEdits(exclude) {
    const edits = new Map();
    for (const row of document.querySelectorAll("[data-member]")) {
      const select = row.querySelector("select");
      const grant = state?.grants.find(item => item.subject === row.dataset.member);
      if (select && grant && grant.subject !== exclude && select.value !== grant.role) {
        edits.set(grant.subject, {before: grant.role, role: select.value});
      }
    }
    return edits;
  }
  async function loadAccess(force = false, savedSubject = null) {
    if (stopped) return;
    const serial = ++loadSerial;
    try {
      const current = await request(base + "/access");
      // Focus, polling and mutation recovery can overlap. An older reply must
      // never replace newer membership or an edit made against that membership.
      if (stopped || serial !== loadSerial || (state && current.version < state.version)) return;
      const hasDraft = dirty || $("add-dialog").open || $("confirm-dialog").open;
      if (hasDraft && state && !force) {
        if (current.version !== state.version) $("stale-notice").hidden = false;
        return;
      }
      const edits = savedSubject === null ? new Map() : memberEdits(savedSubject);
      $("add-open").disabled = false;
      $("agent-share-form")?.querySelector("button").removeAttribute("disabled");
      state = current; dirty = false; $("stale-notice").hidden = true;
      renderMembers(); renderActivity();
      for (const row of document.querySelectorAll("[data-member]")) {
        const edit = edits.get(row.dataset.member), select = row.querySelector("select");
        if (edit && select && select.value === edit.before) {
          select.value = edit.role;
          select.dispatchEvent(new Event("change"));
        }
      }
      schedulePoll();
      return true;
    } catch (error) { if (!stopped && serial === loadSerial) message(error.message, true); }
  }
  async function mutate(subject, role, button, identifier, retry = false, feedbackId = "message") {
    if (!state || stopped) return;
    const focus = document.activeElement === button ? memberFocus() : null;
    button.disabled = true; message("Applying access change…", false, feedbackId);
    const operationId = identifier || crypto.randomUUID();
    try {
      const result = await request(base + "/access", {subject, role, version: state.version,
        operation_id: operationId, retry});
      dirty = false; polls = 0;
      message("Access change recorded. Refreshing current access…");
      const refreshed = await loadAccess(true, subject);
      if (stopped) return;
      if (!refreshed) {
        message("The change was recorded. Reload access to check its current status before making another change.", true);
        $("stale-notice").hidden = false;
        return result.operation;
      }
      message(result.operation.status === "pending"
        ? "This update is pending. Retry when the backend is available."
        : "Access change confirmed. Current access is shown below.");
      return result.operation;
    } catch (error) {
      if (!stopped) {
        if (error.status === 409) {
          message(error.message, true, feedbackId); $("stale-notice").hidden = false;
        } else if (!error.status) {
          dirty = false;
          message("The reply was lost. Checking current access…");
          const refreshed = await loadAccess(true, subject);
          if (stopped) return;
          try {
            const observed = await request(base + "/operation?id=" + encodeURIComponent(operationId));
            if (["completed", "pending"].includes(observed.operation.status)) {
              if (!refreshed) {
                message("The change was recorded. Reload access to check its current status before making another change.", true);
                $("stale-notice").hidden = false;
                return observed.operation;
              }
              message(observed.operation.status === "completed"
                ? "The recorded change is confirmed. Current access is shown below."
                : "The recorded change is pending. Retry when the backend is available.");
              return observed.operation;
            }
          } catch { /* Keep an unobservable outcome explicit; never repeat a mutation here. */ }
          if (!stopped) message("The reply was lost. Check current access and activity before making another change.", true, feedbackId);
        } else message(error.message, true, feedbackId);
      }
    } finally {
      button.disabled = false;
      // Disabling/replacing the initiating button can leave focus on the body.
      // Do not move it if the person navigated to another control while waiting.
      if (!stopped && document.activeElement === document.body) restoreMemberFocus(focus);
    }
  }
  $("agent-share-form")?.addEventListener("submit", async event => {
    event.preventDefault();
    await mutate($("share-agent").value, $("share-agent-role").value, event.submitter);
  });
  $("refresh-access").addEventListener("click", () => { polls = 0; loadAccess(true); });
  $("activity-refresh").addEventListener("click", () => { polls = 0; loadAccess(); });
  $("copy-link").addEventListener("click", async () => {
    const url = location.origin + "/wikis/" + encodeURIComponent(root.dataset.wiki);
    try { await navigator.clipboard.writeText(url); message("Wiki link copied. It works only for people who already have access."); }
    catch { message("Wiki link: " + url + " — existing access required."); }
  });
  $("add-open").addEventListener("click", () => {
    $("add-form").reset(); selected = null; $("selected-person").hidden = true;
    $("people-results").replaceChildren(); $("add-submit").disabled = true;
    message("", false, "add-error"); message("", false, "search-status");
    $("role-description").textContent = descriptions.read;
    $("add-dialog").showModal(); $("person-search").focus();
  });
  $("add-dialog").addEventListener("close", () => { searchSerial++; clearTimeout(searchTimer); });
  $("new-role").addEventListener("change", () => { $("role-description").textContent = descriptions[$("new-role").value]; });
  $("person-subject").addEventListener("input", () => {
    selected = $("person-subject").value.trim() ? {subject: $("person-subject").value.trim()} : null;
    $("selected-person").hidden = true; $("add-submit").disabled = !selected;
  });
  $("person-search").addEventListener("input", () => {
    clearTimeout(searchTimer); const serial = ++searchSerial;
    selected = null; $("selected-person").hidden = true; $("add-submit").disabled = true;
    $("people-results").replaceChildren();
    const query = $("person-search").value.trim();
    if (query.length < 2) { message("Type at least two characters.", false, "search-status"); return; }
    searchTimer = setTimeout(async () => {
      message("Searching…", false, "search-status");
      try {
        const result = await request(base + "/people?q=" + encodeURIComponent(query));
        if (serial !== searchSerial || stopped) return;
        $("advanced-subject").hidden = result.directory;
        const people = result.people.filter(person => person.subject !== root.dataset.owner
          && !state?.grants.some(grant => grant.subject === person.subject));
        message(people.length ? "Select a person below." : result.people.length
          ? "All matching people are already listed. Review their current access in the access list."
          : "No matching people found.", false, "search-status");
        $("search-help").textContent = result.directory ? "Select a person from your identity directory."
          : "Showing people who have signed in before. Use an exact subject for another account.";
        for (const person of people) {
          const choice = element("button", undefined, "person-result"); choice.type = "button";
          choice.append(element("strong", who(person)), element("span", details(person)));
          choice.addEventListener("click", () => {
            selected = person; $("people-results").replaceChildren();
            $("selected-person").textContent = who(person) + " · " + details(person);
            $("selected-person").hidden = false; $("add-submit").disabled = false;
            message("Person selected.", false, "search-status"); $("new-role").focus();
          });
          $("people-results").append(choice);
        }
      } catch (error) { if (serial === searchSerial) message(error.message, true, "search-status"); }
    }, 300);
  });
  $("add-form").addEventListener("submit", async event => {
    event.preventDefault(); if (!selected || !state) return;
    const person = selected, role = $("new-role").value;
    const result = await mutate(person.subject, role, $("add-submit"), undefined, false, "add-error");
    if (result && !stopped) $("add-dialog").close();
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden && !stopped) { polls = 0; loadAccess(); } });
  window.addEventListener("focus", () => { if (!stopped) loadAccess(); });
  window.addEventListener("pageshow", event => { if (event.persisted && !stopped) loadAccess(); });
  loadAccess();
})();
