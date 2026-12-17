/**
 * Sber MQTT Bridge -- Device-centric Add Device Wizard (v1.26.0, 3 steps).
 *
 * The label, area, HA domain and all-channel paths share sber-selection.
 * The default path is a three-step wizard for one physical device.
 * Step 1: Pick a Sber device type from a category grid.
 * Step 2: Pick an HA device whose primary entity can be promoted into
 *         the chosen category.  Each card is expanded in place with
 *         native linked sensors (preselected) and cross-device
 *         compatible sensors (opt-in).
 * Step 3: Enter name + room, submit one ``add_ha_device`` call per
 *         selected primary entity.
 *
 * Multi-add is a batch of independent calls, not a transaction: the
 * wizard remembers which primaries the backend already accepted, reports
 * the per-entity outcome and retries only the ones that failed, so a
 * second click can never register the same entity twice.
 *
 * Fires ``wizard-complete`` with ``added``/``failed`` entity id lists.
 */

/* Cache-busting: propagate our own ?v= down the import graph (lit-base.js
 * forwards it to vendor/lit.js).  Static imports would drop the query and
 * pin the browser to a stale copy of lit after an upgrade. */
const _q = new URL(import.meta.url).search;
const { LitElement, html, css } = await import(`../lit-base.js${_q}`);
const { isValidSalutName, deepActiveElement } = await import(`../utils.js${_q}`);
const { t, ensurePanelTranslations } = await import(`../localize.js${_q}`);
const { acceptsEnergyRoles, linkRoleLabel, linkRoleNames, missingEnergyRoles, roleNames, splitEnergyLinks } = await import(`../link-roles.js${_q}`);
const { dialogStyles, buttonStyles, filterInputStyles } = await import(`../shared-styles.js${_q}`);

await import(`./sber-selection.js${_q}`);

const METHODS = ["category", "labels", "areas", "domains", "all"];

class SberWizard extends LitElement {
  static get properties() {
    return {
      hass: { type: Object },
      open: { type: Boolean, reflect: true },
      _step: { type: Number },
      _method: { state: true },
      _savingSelection: { state: true },
      _categories: { type: Array },
      _categoryGroups: { type: Array },
      _selectedCategory: { type: String },
      _devices: { type: Array },
      _deviceFilter: { type: String },
      _showManual: { type: Boolean },
      _selectedDeviceId: { type: String },
      _selectedPrimaries: { type: Array },
      _enabledLinks: { type: Object },
      /* Per-primary Step 3 form values keyed by entity_id.
       * Multi-select case (e.g. power strip with 5 sockets) keeps an
       * independent {name, room} for each selected primary. */
      _perPrimary: { type: Object },
      /** Primaries the backend already accepted in this session. */
      _added: { type: Object },
      /** Per-entity failures from the last submit: [{entity_id, message}]. */
      _failed: { type: Array },
      _loading: { type: Boolean },
      _error: { type: String },
    };
  }

  constructor() {
    super();
    this.open = false;
    this._reset();
  }

  _reset() {
    this._step = 1;
    this._method = "category";
    this._savingSelection = false;
    this._categories = [];
    this._categoryGroups = [];
    this._selectedCategory = "";
    this._devices = [];
    this._deviceFilter = "";
    this._showManual = false;
    this._selectedDeviceId = "";
    this._selectedPrimaries = [];
    this._enabledLinks = new Set();
    this._perPrimary = {};
    this._added = new Set();
    this._failed = [];
    this._linksAttached = false;
    this._loading = false;
    this._error = "";
  }

  connectedCallback() {
    super.connectedCallback();
    /* Modal keyboard contract: Escape closes.  Bound on the element so it
     * survives shadow-DOM boundaries but never leaks past detach. */
    this._escHandler = (e) => {
      if (this.open && e.key === "Escape") {
        e.stopPropagation();
        this.hide();
      }
    };
    document.addEventListener("keydown", this._escHandler);
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    if (this._escHandler) {
      document.removeEventListener("keydown", this._escHandler);
      this._escHandler = null;
    }
  }

  async show() {
    this._reset();
    /* Load translations before showing the first steps and any errors. */
    ensurePanelTranslations(this.hass, this);
    this._returnFocusTo = deepActiveElement();
    this.open = true;
    await this.updateComplete;
    const dialog = this.shadowRoot.querySelector(".dialog");
    if (dialog) dialog.focus();
    await this._loadCategories();
  }

  /**
   * Render a backend failure for the user.
   *
   * A backend error code that has a translation under
   * `config_panel.gate_options.<code>` is shown translated — those
   * describe something the user can act on, such as a missing link.
   * There is deliberately no list of "translatable" codes here: `t()`
   * returns the key unchanged when nothing is defined for it, so adding
   * the string is all it takes to localize a new code, and everything
   * else keeps the backend's own developer-English message.
   *
   * @param {{code?: string, message?: string}} err WebSocket error.
   * @returns {string} Text to show next to the failed entity.
   */
  _errorText(err) {
    if (err?.code === "primary_unavailable") return t(this.hass, "wizard.channel_unavailable");
    const key = err?.code ? `gate_options.${err.code}` : null;
    const translated = key ? t(this.hass, key) : null;
    if (translated && translated !== key) return translated;
    return err?.message || String(err);
  }

  hide() {
    if (this._savingSelection) return;
    this.open = false;
    /* Return focus to whatever opened the wizard (WCAG 2.4.3). */
    const target = this._returnFocusTo;
    this._returnFocusTo = null;
    if (target && typeof target.focus === "function") target.focus();
  }

  /* ---------- data helpers ---------- */

  async _loadCategories() {
    if (!this.hass) return;
    this._loading = true;
    this._error = "";
    try {
      const result = await this.hass.callWS({
        type: "sber_mqtt_bridge/list_categories",
      });
      this._categories = result.categories || [];
      this._categoryGroups = result.groups || [];
    } catch (err) {
      this._error = t(this.hass, "wizard.categories_failed", { reason: err.message || err });
      this._categories = [];
      this._categoryGroups = [];
    } finally {
      this._loading = false;
    }
  }

  async _loadDevicesForCategory() {
    if (!this.hass || !this._selectedCategory) return;
    this._loading = true;
    this._error = "";
    this._devices = [];
    try {
      const result = await this.hass.callWS({
        type: "sber_mqtt_bridge/list_devices_for_category",
        category: this._selectedCategory,
      });
      this._devices = result.devices || [];
    } catch (err) {
      this._error = t(this.hass, "wizard.devices_failed", { reason: err.message || err });
    } finally {
      this._loading = false;
    }
  }

  /* ---------- navigation ---------- */

  async _goNext() {
    if (this._step === 1 && this._selectedCategory) {
      this._step = 2;
      await this._loadDevicesForCategory();
      return;
    }
    if (this._step === 2 && this._selectedDeviceId && this._selectedPrimaries.length > 0) {
      this._prefillStep3FromSelectedDevice();
      this._step = 3;
      await this.updateComplete;
      this.shadowRoot.querySelector(".body")?.scrollTo(0, 0);
    }
  }

  _goBack() {
    if (this._loading) return;
    if (this._step === 3) {
      this._step = 2;
      return;
    }
    if (this._step === 2) {
      this._deviceFilter = "";
      this._showManual = false;
      this._selectedDeviceId = "";
      this._selectedPrimaries = [];
      this._enabledLinks = new Set();
      this._perPrimary = {};
      this._step = 1;
    }
  }

  _prefillStep3FromSelectedDevice() {
    const device = this._devices.find((d) => d.device_id === this._selectedDeviceId);
    if (!device) return;
    const allPrimaries = [device.primary, ...(device.primary_alternatives || [])];
    const next = { ...this._perPrimary };
    for (const eid of this._selectedPrimaries) {
      if (next[eid]) continue; /* preserve user edits on Back/Next */
      const opt = allPrimaries.find((p) => p.entity_id === eid);
      const friendly = opt?.friendly_name || eid;
      const area = opt?.area || device.area || "";
      next[eid] = {
        name: friendly,
        room: area,
      };
    }
    this._perPrimary = next;
  }

  /**
   * Advisory (never blocking) verdict on a device name.
   *
   * Mirrors ``name_utils.warn_if_suspicious_name`` on the backend, which
   * only *logs*: Sber accepts Latin names, and the wizard must not refuse
   * to submit something the bridge would happily publish.
   *
   * @param {string} name - Candidate name.
   * @returns {{level: string, text: string}} ``level`` is "", "info" or "warn".
   */
  _nameAdvice(name) {
    const value = name || "";
    if (!value) {
      return { level: "warn", text: t(this.hass, "wizard.empty_name") };
    }
    if (value.length > 63) {
      return { level: "warn", text: `${value.length} chars (>63) — Sber may truncate or reject` };
    }
    if (!isValidSalutName(value)) {
      return {
        level: "info",
        text: "Not Salut-friendly (3-33 Cyrillic letters, digits, spaces, hyphens) — the device still works, but voice control by this exact name may not",
      };
    }
    return { level: "", text: "" };
  }

  /** Primaries still waiting to be sent (already-added ones are skipped). */
  get _pendingPrimaries() {
    return this._selectedPrimaries.filter((eid) => !this._added.has(eid));
  }

  /**
   * Submit the batch, one ``add_ha_device`` call per pending primary.
   *
   * Each call is independent, so a mid-batch failure leaves the earlier
   * entities registered.  Those are recorded in ``_added`` and skipped on
   * retry — clicking the button again re-sends only what failed.
   */
  async _finish() {
    const device = this._devices.find((d) => d.device_id === this._selectedDeviceId);
    if (!device) return;
    const pending = this._pendingPrimaries;
    if (pending.length === 0) {
      /* Everything already went through and the submit that accepted it
       * has already emitted ``wizard-complete`` — closing must not fire a
       * second event, or the panel re-polls and toasts the same batch
       * twice.  Nothing left to send, so just close. */
      this.hide();
      return;
    }

    /* Linked sensors only attach to the FIRST accepted primary of the
     * batch — they describe the parent device once, not N times.  The
     * battery / signal sensor under a 5-socket strip is naturally one
     * shared role and Sber rejects duplicate-linked entries anyway. */
    const linkedEntityIds = Array.from(this._enabledLinks);

    this._loading = true;
    this._error = "";
    this._failed = [];
    const added = [];
    const failed = [];
    for (const primaryId of pending) {
      const form = this._perPrimary[primaryId] || { name: "", room: "" };
      try {
        await this.hass.callWS({
          type: "sber_mqtt_bridge/add_ha_device",
          device_id: device.device_id,
          primary_entity_id: primaryId,
          category: this._selectedCategory,
          linked_entity_ids: this._linksAttached ? [] : linkedEntityIds,
          name: form.name,
          room: form.room,
        });
        this._linksAttached = true;
        added.push(primaryId);
      } catch (err) {
        failed.push({ entity_id: primaryId, message: this._errorText(err) });
      }
    }
    /* Reassign instead of mutating: ``_added`` is a reactive property, and
     * Lit compares by reference — an in-place ``.add()`` leaves the badge,
     * the "(N already added)" summary and the retry label frozen. */
    this._added = new Set([...this._added, ...added]);
    this._loading = false;
    this._failed = failed;
    this._emitComplete(device, added, failed);
    if (failed.length === 0) {
      this.hide();
      return;
    }
    this._error = t(this.hass, added.length ? "wizard.partial_failure" : "wizard.all_failed", {
      added: added.length, total: pending.length, failed: failed.length,
    });
  }

  /**
   * Tell the panel what actually happened, including partial batches.
   *
   * @param {object} device - Selected HA device descriptor.
   * @param {string[]} added - Entity ids accepted by this submit.
   * @param {Array} failed - ``[{entity_id, message}]`` for this submit.
   */
  _emitComplete(device, added, failed) {
    this.dispatchEvent(
      new CustomEvent("wizard-complete", {
        detail: {
          device_id: device.device_id,
          category: this._selectedCategory,
          /* Everything registered during this wizard session, not just
           * the last submit — the panel polls until all of it shows up. */
          added_entity_ids: [...this._added],
          added_now: [...added],
          failed: failed.map((f) => ({ ...f })),
          added_count: this._added.size,
          failed_count: failed.length,
          primary_entity_ids: [...this._selectedPrimaries],
          primary_entity_id: [...this._added][0] || this._selectedPrimaries[0],
          linked_count: this._enabledLinks.size,
        },
        bubbles: true,
        composed: true,
      })
    );
  }

  /* ---------- Step 2 interaction ---------- */

  _channels(device) {
    return [device.primary, ...(device.primary_alternatives || [])];
  }

  /* Keep the full set of siblings visible when one channel matches. A
   * channel name or id takes precedence over a match on its parent. */
  _matchDevice(device) {
    const visible = this._channels(device).filter((c) => this._showManual || !c.manual_reason);
    const available = visible.filter((c) => !c.already_exposed);
    const channels = available.length ? available : visible;
    if (!channels.length) return null;
    const query = this._deviceFilter.trim().toLowerCase();
    if (!query) return { channels, match: null };
    const includes = (value) => String(value || "").toLowerCase().includes(query);
    const match = channels.find((c) => c.entity_id === query)
      || channels.find((c) => c.friendly_name?.toLowerCase() === query)
      || channels.find((c) => includes(c.friendly_name) || includes(c.entity_id));
    if (!match && ![device.name, device.manufacturer, device.model, device.area].some(includes)) return null;
    return { channels, match };
  }

  _updateFilter(query, showManual) {
    this._deviceFilter = query;
    this._showManual = showManual;
    const device = this._devices.find((d) => d.device_id === this._selectedDeviceId);
    if (!device) return;
    const result = this._matchDevice(device);
    if (!result || result.channels.every((c) => c.already_exposed)
        || (result.match && !this._selectedPrimaries.includes(result.match.entity_id))) {
      this._selectedDeviceId = "";
      this._selectedPrimaries = [];
      this._enabledLinks = new Set();
      return;
    }
    const visible = new Set(result.channels.map((c) => c.entity_id));
    this._selectedPrimaries = this._selectedPrimaries.filter((id) => visible.has(id));
  }

  _selectDevice(device, { channels, match }) {
    if (device.already_exposed || this._selectedDeviceId === device.device_id) return;
    this._selectedDeviceId = device.device_id;
    this._linksAttached = false;
    this._failed = [];
    this._error = "";
    const first = match || channels.find((c) => !c.manual_reason);
    this._selectedPrimaries = first && !first.manual_reason ? [first.entity_id] : [];
    this._perPrimary = {};
    this._enabledLinks = new Set((device.linked_native || [])
      .filter((link) => link.preselected).map((link) => link.entity_id));
  }

  _setChannels(channels, checked) {
    /* Keep a stable order for the review and the shared sensor attachment. */
    const ids = new Set(checked);
    this._selectedPrimaries = channels.map((c) => c.entity_id).filter((id) => ids.has(id));
  }

  _toggleLink(device, link) {
    if (device.device_id !== this._selectedDeviceId) return;
    const next = new Set(this._enabledLinks);
    if (next.has(link.entity_id)) {
      next.delete(link.entity_id);
    } else {
      /* Role conflict guard: unselect any other link with the same role */
      if (link.link_role) {
        const allLinks = [...(device.linked_native || []), ...(device.linked_compatible || [])];
        for (const other of allLinks) {
          if (
            other.entity_id !== link.entity_id &&
            other.link_role === link.link_role &&
            next.has(other.entity_id)
          ) {
            next.delete(other.entity_id);
          }
        }
      }
      next.add(link.entity_id);
    }
    this._enabledLinks = next;
    this.requestUpdate();
  }

  _onPrimaryNameInput(primaryId, value) {
    const current = this._perPrimary[primaryId] || { name: "", room: "" };
    this._perPrimary = {
      ...this._perPrimary,
      [primaryId]: { ...current, name: value },
    };
  }

  _onPrimaryRoomInput(primaryId, value) {
    const current = this._perPrimary[primaryId] || { name: "", room: "" };
    this._perPrimary = {
      ...this._perPrimary,
      [primaryId]: { ...current, room: value },
    };
  }

  /** Activate a ``role="button"`` card from the keyboard (Enter/Space). */
  _onKeyActivate(e, handler) {
    if (e.key !== "Enter" && e.key !== " " && e.key !== "Spacebar") return;
    e.preventDefault();
    handler();
  }

  /* ---------- render ---------- */

  render() {
    if (!this.open) return html``;
    return html`
      <div class="overlay" @click=${(e) => { if (e.target === e.currentTarget) this.hide(); }}>
        <div
          class="dialog"
          role="dialog"
          aria-modal="true"
          aria-labelledby="wizard-title"
          tabindex="-1"
        >
          <div class="dialog-header">
            <h2 id="wizard-title">${t(this.hass, "wizard.title")}</h2>
            <button class="close-btn" ?disabled=${this._savingSelection} aria-label="${t(this.hass, 'wizard.close')}" @click=${this.hide}>\u2715</button>
          </div>
          ${this._step === 1 ? this._renderMethods() : ""}
          ${this._method === "category" ? this._renderCategoryWizard() : html`
            <sber-selection .hass=${this.hass} .method=${this._method} .categories=${this._categories}
              @saving-selection=${(e) => { this._savingSelection = e.detail; }}
              @wizard-complete=${this.hide}></sber-selection>
          `}
        </div>
      </div>
    `;
  }

  _renderMethods() {
    return html`
      <div class="methods" role="radiogroup" aria-label=${t(this.hass, "selection.method")}>
        ${METHODS.map((method) => html`
          <label>
            <input type="radio" name="method" .checked=${this._method === method}
              ?disabled=${this._savingSelection} @change=${() => { this._method = method; }} />
            <span>${t(this.hass, `selection.${method}`)}</span>
          </label>
        `)}
      </div>
    `;
  }

  _renderCategoryWizard() {
    return html`
      ${this._renderStepper()}
      <div class="body">
        ${this._error ? html`<div class="error-banner">${this._error}</div>` : ""}
        ${this._step === 1 ? this._renderStep1()
          : this._step === 2 ? this._renderStep2()
          : this._renderStep3()}
      </div>
      ${this._renderFooter()}
    `;
  }

  _renderStepper() {
    const steps = [1, 2, 3];
    return html`
      <div class="stepper">
        ${steps.map((n, i) => html`
          ${i > 0 ? html`<div class="step-line ${this._step > n - 1 ? "done" : ""}"></div>` : ""}
          <div class="step-dot ${this._step === n ? "active" : ""} ${this._step > n ? "done" : ""}">
            ${this._step > n ? "\u2713" : n}
          </div>
        `)}
      </div>
    `;
  }

  /* ---------- Step 1: category grid ---------- */
  _renderStep1() {
    if (this._loading) {
      return html`<div class="empty-state">${t(this.hass, "wizard.loading_categories")}</div>`;
    }
    if (!this._categories.length) {
      return html`<div class="empty-state">${t(this.hass, "wizard.no_categories")}</div>`;
    }
    const byGroup = new Map();
    for (const group of this._categoryGroups) {
      byGroup.set(group.id, { label: group.label, items: [] });
    }
    for (const cat of this._categories) {
      const bucket = byGroup.get(cat.group);
      if (bucket) bucket.items.push(cat);
      else byGroup.set(cat.group, { label: cat.group, items: [cat] });
    }
    return html`
      ${[...byGroup.values()].map((group) => group.items.length === 0 ? "" : html`
        <div class="group-label">${group.label}</div>
        <div class="type-grid" role="radiogroup" aria-label="${group.label} categories">
          ${group.items.map((cat) => html`
            <div
              class="type-card ${this._selectedCategory === cat.id ? "selected" : ""}"
              role="radio"
              tabindex="0"
              aria-checked=${this._selectedCategory === cat.id ? "true" : "false"}
              aria-label=${cat.label}
              @click=${() => { this._selectedCategory = cat.id; }}
              @keydown=${(e) => this._onKeyActivate(e, () => { this._selectedCategory = cat.id; })}
            >
              <span class="type-icon">${cat.icon}</span>
              <span class="type-label">${cat.label}</span>
            </div>
          `)}
        </div>
      `)}
    `;
  }

  /* ---------- Step 2: HA device list with inline sensors ---------- */
  _renderStep2() {
    if (this._loading) {
      return html`<div class="empty-state">${t(this.hass, "wizard.loading_devices")}</div>`;
    }
    const hasManual = this._devices.some((d) => this._channels(d).some((c) => c.manual_reason));
    const filtered = this._devices.map((device) => ({
      device, result: this._matchDevice(device),
    })).filter(({ result }) => result);

    const categoryLabel =
      this._categories.find((c) => c.id === this._selectedCategory)?.label ||
      this._selectedCategory;

    return html`
      <div class="step2-header">
        <div class="step2-category">
          <span class="step2-category-icon">${
            this._categories.find((c) => c.id === this._selectedCategory)?.icon || ""
          }</span>
          <span>${categoryLabel}</span>
        </div>
        <input
          class="filter-input"
          type="search"
          aria-label="${t(this.hass, 'wizard.search')}"
          placeholder="${t(this.hass, 'wizard.search_placeholder')}"
          .value=${this._deviceFilter}
          @input=${(e) => this._updateFilter(e.target.value, this._showManual)}
        />
        ${hasManual ? html`
          <label class="show-manual">
            <input type="checkbox" .checked=${this._showManual}
              @change=${(e) => this._updateFilter(this._deviceFilter, e.target.checked)} />
            ${t(this.hass, "wizard.show_manual")}
          </label>
        ` : ""}
      </div>

      ${filtered.length === 0
        ? html`<div class="empty-state">${t(this.hass, "wizard.no_devices")}</div>`
        : html`
            <div class="device-list">
              ${filtered.map(({ device, result }) => this._renderDeviceCard(device, result))}
            </div>
          `}
    `;
  }

  _renderId(id) {
    // Offer natural wrap points without changing copied or spoken entity IDs.
    return id.split(/(?<=[._])/).map((part) => html`${part}<wbr>`);
  }

  _renderDeviceCard(device, result = this._matchDevice(device)) {
    const { channels, match } = result;
    const isSelected = this._selectedDeviceId === device.device_id;
    const isDisabled = device.already_exposed || channels.every((c) => c.already_exposed);
    const subtitle = [device.area, device.manufacturer, device.model].filter(Boolean).join(" · ");
    const focus = match || channels[0];
    const domain = focus.entity_id.split(".")[0];
    const hint = domain === "input_boolean"
      ? t(this.hass, "input_boolean.representations")
      : ["input_button", "scene"].includes(domain)
        ? t(this.hass, "action_events.description")
        : "";
    const count = channels.filter((c) => !c.manual_reason).length;
    return html`
      <div class="device-card ${isSelected ? "selected" : ""} ${isDisabled ? "disabled" : ""}">
        <div class="device-heading">
          <button type="button" class="device-card-header" ?disabled=${isDisabled}
            aria-pressed=${isSelected ? "true" : "false"}
            @click=${() => this._selectDevice(device, result)}>
            <span class="device-title">
              <span class="device-name">${device.name}</span>
              ${subtitle ? html`<span class="device-subtitle">${subtitle}</span>` : ""}
              ${match || channels.length === 1
                ? html`<span class="entity-id">${this._renderId(focus.entity_id)}</span>` : ""}
            </span>
            <span class="channel-count">
              ${isDisabled ? t(this.hass, "wizard.already_added")
                : count > 1 ? t(this.hass, "wizard.channels", { count })
                : !count ? t(this.hass, "wizard.manual_only") : ""}
            </span>
          </button>
          ${hint ? html`
            <button type="button" class="representation-info" title=${hint} aria-label=${hint}>ⓘ</button>
          ` : ""}
        </div>
        ${isSelected && !isDisabled ? this._renderDeviceCardExpanded(device, channels) : ""}
      </div>
    `;
  }

  /**
   * Every link candidate offered for a device, energy readings apart.
   *
   * The socket's `power` / `voltage` / `current` sensors are the one
   * group a user opens the card to *check* rather than to discover —
   * they are what a smart plug is bought for — so they are pulled out of
   * the "native" / "from other devices" lists and shown together.  The
   * origin chip on a cross-device sensor survives the move, since
   * {@link _renderLinkRow} only prints it when the backend supplied one.
   *
   * @param {object} device - Device descriptor from the backend.
   * @returns {{energy: Array, native: Array, compatible: Array}} The
   *   three lists in render order.  `energy` is empty when the backend
   *   reports no electrical roles — for every category but `socket`, and
   *   for a socket with no meter — and the section then disappears
   *   instead of showing an empty heading.
   */
  _partitionLinks(device) {
    const native = splitEnergyLinks(device.linked_native || []);
    const compatible = splitEnergyLinks(device.linked_compatible || []);
    return {
      energy: [...native.energy, ...compatible.energy],
      native: native.other,
      compatible: compatible.other,
    };
  }

  /** Link candidates currently checked, in backend order. */
  _selectedLinksOf(device, links) {
    return links.filter((link) => this._enabledLinks.has(link.entity_id));
  }

  _renderChannels(channels) {
    if (channels.length === 1 && !channels[0].manual_reason && this._selectedPrimaries.length) return "";
    const recommended = channels.filter((c) => !c.manual_reason).map((c) => c.entity_id);
    const checked = this._selectedPrimaries;
    return html`
      <div class="channel-section">
        <div class="channel-toolbar">
          <span role="status">${t(this.hass, "wizard.selected_channels", {
            selected: checked.length, total: channels.length,
          })}</span>
          ${recommended.length > 1 ? html`
            <button type="button" ?disabled=${recommended.every((id) => checked.includes(id))}
              @click=${() => this._setChannels(channels, [...checked, ...recommended])}>
              ${t(this.hass, "wizard.select_channels")}
            </button>
          ` : ""}
          <button type="button" ?disabled=${!checked.length}
            @click=${() => this._setChannels(channels, [])}>${t(this.hass, "wizard.clear_channels")}</button>
        </div>
        <div class="primary-options">
          ${channels.map((opt) => {
            const id = opt.entity_id;
            const selected = checked.includes(id);
            return html`
              <label class="primary-option ${selected ? "selected" : ""}">
                <input type="checkbox" .checked=${selected}
                  @change=${(e) => this._setChannels(channels, e.target.checked
                    ? [...checked, id] : checked.filter((other) => other !== id))} />
                <span class="device-title">
                  ${opt.friendly_name ? html`<span>${opt.friendly_name}</span>` : ""}
                  <span class="entity-id">${this._renderId(id)}</span>
                  ${opt.manual_reason
                    ? html`<span class="manual-note">${t(this.hass, `wizard.reason_${opt.manual_reason}`)}</span>`
                    : ""}
                </span>
              </label>
            `;
          })}
        </div>
      </div>
    `;
  }

  _renderDeviceCardExpanded(device, channels) {
    const { energy: energyLinks, native: nativeLinks, compatible: compatibleLinks } =
      this._partitionLinks(device);
    const unsupported = device.unsupported || [];
    return html`
      <div class="device-card-body">
        ${this._renderChannels(channels)}

        ${this._renderEnergySection(device, energyLinks)}

        ${nativeLinks.length > 0 ? html`
          <div class="expanded-section">
            <div class="expanded-title">${t(this.hass, "wizard.native_sensors")}</div>
            ${nativeLinks.map((link) => this._renderLinkRow(device, link, false))}
          </div>
        ` : ""}

        ${compatibleLinks.length > 0 ? html`
          <div class="expanded-section">
            <div class="expanded-title">${t(this.hass, "wizard.other_sensors")}</div>
            ${compatibleLinks.map((link) => this._renderLinkRow(device, link, true))}
          </div>
        ` : ""}

        ${unsupported.length > 0 ? html`
          <div class="expanded-section unsupported-section">
            <div class="expanded-title">${t(this.hass, "wizard.not_usable")}</div>
            ${unsupported.map((e) => html`
              <div class="link-row disabled">
                <span class="link-name">🚫 ${e.friendly_name || e.entity_id}</span>
                <span class="entity-id">${e.entity_id}</span>
              </div>
            `)}
          </div>
        ` : ""}
      </div>
    `;
  }

  /**
   * Whether a device group stands for a bare entity, not an HA device.
   *
   * `HaDeviceGrouper._build_orphan_group` wraps an entity that has no
   * `device_id` (template switch, SmartIR, helper) into a "virtual"
   * group whose `device_id` *is* the entity id.  Such a group can never
   * gain a linked sensor: `ws_suggest_links` returns an empty candidate
   * list for an entity without a device, so telling its owner to "link
   * the sensors later from the device row" sends them to a dead end.
   *
   * @param {?object} device - Device descriptor from the backend.
   * @returns {boolean} True for the virtual group of an orphan entity.
   */
  _isVirtualDevice(device) {
    return Boolean(device) && device.device_id === device.primary?.entity_id;
  }

  /**
   * The energy readings of a metering device, as one confirmable group.
   *
   * Rendered with the same `link-row` checkboxes as every other linked
   * sensor — the group exists so the user can *see* what was found, not
   * so energy gets a control of its own.
   *
   * Three things the caption has to get right, because each of them is a
   * user walking away without energy monitoring:
   *
   * 1. **Nothing ticked.** Cross-device sensors arrive `preselected:
   *    false`, and on a multi-channel strip the backend deliberately
   *    preselects nothing rather than guess which outlet a meter belongs
   *    to.  A caption saying "untick to leave one out" over three empty
   *    boxes is simply false, so the empty case asks for a tick instead.
   * 2. **Nothing found.** Explained only where a reading was possible —
   *    decided by the backend's `accepted_roles`, not by a category list
   *    (see `acceptsEnergyRoles`) — and with different wording for an
   *    orphan entity, which has nowhere to link a sensor from.
   * 3. **Something missing.** Two of three readings found is the common
   *    Zigbee case; the third is named rather than passed over, since
   *    its absence is what the user will notice in the Sber app.
   *
   * @param {object} device - Device descriptor from the backend.
   * @param {Array} energyLinks - Energy link candidates for this device.
   * @returns {*} A lit template, or `""` when there is nothing to say.
   */
  _renderEnergySection(device, energyLinks) {
    if (energyLinks.length === 0) {
      /* A role the backend did report is rendered whatever the category;
       * only the explanation of an *absence* needs to know whether the
       * device could have metered at all. */
      if (!acceptsEnergyRoles(device)) return "";
      /* Literal t() calls, not a ternary inside one: the translation
       * guard greps for them to prove the key exists in all four files. */
      const none = this._isVirtualDevice(device)
        ? t(this.hass, "wizard.energy_none_orphan")
        : t(this.hass, "wizard.energy_none");
      return html`
        <div class="expanded-section">
          <div class="expanded-title">${t(this.hass, "wizard.energy_sensors")}</div>
          <div class="section-hint">${none}</div>
        </div>
      `;
    }
    const ticked = this._selectedLinksOf(device, energyLinks).length;
    const hint =
      ticked === 0 ? t(this.hass, "wizard.energy_unlinked") : t(this.hass, "wizard.energy_hint");
    const missing = missingEnergyRoles(device, energyLinks);
    return html`
      <div class="expanded-section">
        <div class="expanded-title">${t(this.hass, "wizard.energy_sensors")}</div>
        <div class="section-hint">${hint}</div>
        ${energyLinks.map((link) => this._renderLinkRow(device, link, true))}
        ${missing.length > 0
          ? html`<div class="section-hint">${t(this.hass, "wizard.energy_missing", { roles: roleNames(this.hass, missing) })}</div>`
          : ""}
      </div>
    `;
  }

  _renderLinkRow(device, link, showOrigin) {
    const enabled = this._enabledLinks.has(link.entity_id);
    /* The wire identifier stays in the tooltip: it is what the docs, the
     * logs and the WebSocket payloads call this slot. */
    const role = linkRoleLabel(this.hass, link.link_role, link.device_class);
    return html`
      <label class="link-row">
        <input
          type="checkbox"
          .checked=${enabled}
          @change=${() => this._toggleLink(device, link)}
        />
        <span class="link-role" title="${role.hint}">${role.text}</span>
        <span class="link-name">${link.friendly_name || link.entity_id}</span>
        <span class="entity-id">${link.entity_id}</span>
        ${showOrigin && link.origin_device_name
          ? html`<span class="origin-chip">from: ${link.origin_device_name}</span>`
          : ""}
      </label>
    `;
  }

  /**
   * What the confirmation step says about energy monitoring.
   *
   * Confirmation, not a second chance to choose: the summary names the
   * readings that are about to reach the Sber app so the user does not
   * have to go back and count checkboxes.  It is deliberately *not*
   * silent when nothing is ticked — silence there reads as "fine", and
   * the whole point of adding a smart plug is the reading that would
   * then be missing.  Silent only where no reading was ever possible.
   *
   * @param {?object} device - Selected device descriptor.
   * @returns {string} Readable role names, the "none selected" text, or
   *   `""` when the device takes no electrical readings at all and the
   *   line should not be rendered.
   */
  _energySummary(device) {
    if (!acceptsEnergyRoles(device)) return "";
    const picked = this._selectedLinksOf(device, this._partitionLinks(device).energy);
    if (picked.length === 0) return t(this.hass, "wizard.summary_energy_none");
    return linkRoleNames(this.hass, picked);
  }

  /* ---------- Step 3: name + room (single or multi-primary) ---------- */
  _renderStep3() {
    const device = this._devices.find((d) => d.device_id === this._selectedDeviceId);
    const linkedCount = this._enabledLinks.size;
    const energySummary = this._energySummary(device);
    const categoryLabel =
      this._categories.find((c) => c.id === this._selectedCategory)?.label || this._selectedCategory;
    const isMulti = this._selectedPrimaries.length > 1;

    return html`
      <div class="summary-block">
        <div class="summary-line"><b>${t(this.hass, "wizard.summary_device")}</b> ${device?.name || ""}</div>
        <div class="summary-line"><b>${t(this.hass, "wizard.summary_category")}</b> ${categoryLabel}</div>
        <div class="summary-line">
          <b>${t(this.hass, "wizard.adding")}</b> ${t(this.hass, "wizard.device_count", { count: this._pendingPrimaries.length })}${
            this._added.size > 0 ? html` <span class="hint-inline">(${t(this.hass, "wizard.added_count", { count: this._added.size })})</span>` : ""
          }
        </div>
        <div class="summary-line"><b>${t(this.hass, "wizard.summary_linked")}</b> ${linkedCount}${
          isMulti && linkedCount > 0
            ? html` <span class="hint-inline">(${t(this.hass, "wizard.shared_links")})</span>`
            : ""
        }</div>
        ${energySummary
          ? html`<div class="summary-line"><b>${t(this.hass, "wizard.summary_energy")}</b> ${energySummary}</div>`
          : ""}
      </div>

      ${this._selectedPrimaries.map((primaryId) => this._renderPrimaryForm(primaryId, isMulti))}
    `;
  }

  _renderPrimaryForm(primaryId, isMulti) {
    const form = this._perPrimary[primaryId] || { name: "", room: "" };
    /* Advisory only: the backend merely logs about non-Salut names, so the
     * wizard must not refuse to submit one (see _nameAdvice). */
    const advice = this._nameAdvice(form.name);
    const isAdded = this._added.has(primaryId);
    const failure = (this._failed || []).find((f) => f.entity_id === primaryId);
    return html`
      <div class="primary-form ${isMulti ? "compact" : ""}">
        <div class="primary-form-header"><code>${this._renderId(primaryId)}</code></div>
        ${isAdded
          ? html`<div class="outcome outcome-ok" role="status">${t(this.hass, "wizard.already_added")}</div>`
          : ""}
        ${failure
          ? html`<div class="outcome outcome-fail" role="status">${t(this.hass, "wizard.failed", { reason: failure.message })}</div>`
          : ""}
        <div class="field">
          <label>${isMulti ? t(this.hass, "wizard.name") : t(this.hass, "wizard.name_voice")}</label>
          <input
            type="text"
            aria-label="${t(this.hass, 'wizard.name')}"
            aria-describedby="name-advice-${primaryId}"
            class="${advice.level === "warn" ? "warn" : ""}"
            placeholder="${t(this.hass, 'wizard.name_example')}"
            ?disabled=${isAdded}
            .value=${form.name}
            @input=${(e) => this._onPrimaryNameInput(primaryId, e.target.value)}
          />
          <div class="hint hint-${advice.level}" id="name-advice-${primaryId}">
            ${advice.text || (isMulti ? "" : t(this.hass, "wizard.name_hint"))}
          </div>
        </div>

        <div class="field">
          <label>${t(this.hass, "wizard.room")}</label>
          <input
            type="text"
            aria-label="${t(this.hass, 'wizard.room_short')}"
            placeholder="${t(this.hass, 'wizard.room_example')}"
            ?disabled=${isAdded}
            .value=${form.room}
            @input=${(e) => this._onPrimaryRoomInput(primaryId, e.target.value)}
          />
        </div>
      </div>
    `;
  }

  _renderFooter() {
    const canNext =
      (this._step === 1 && this._selectedCategory) ||
      (this._step === 2 && this._selectedDeviceId && this._selectedPrimaries.length > 0);
    /* Name quality is advisory (see _nameAdvice) — it never gates Finish,
     * because the backend would publish the device regardless. */
    const canFinish =
      this._step === 3 && this._selectedPrimaries.length > 0 && !this._loading;
    const pending = this._pendingPrimaries.length;
    const finishLabel =
      this._failed.length > 0
        ? t(this.hass, "wizard.retry_count", { count: pending })
        : pending > 1
          ? t(this.hass, "wizard.add_count", { count: pending })
          : t(this.hass, "wizard.finish");

    return html`
      <div class="dialog-footer">
        <div>
          ${this._step > 1
            ? html`<button class="btn btn-secondary" ?disabled=${this._loading} @click=${this._goBack}>${t(this.hass, "wizard.back")}</button>`
            : html`<span></span>`}
        </div>
        <div>
          ${this._step < 3
            ? html`<button class="btn btn-primary" ?disabled=${!canNext || this._loading} @click=${this._goNext}>
                ${t(this.hass, "wizard.next")}
              </button>`
            : html`<button class="btn btn-success" ?disabled=${!canFinish} @click=${this._finish}>
                ${this._loading ? t(this.hass, "wizard.adding_progress") : finishLabel}
              </button>`}
        </div>
      </div>
    `;
  }

  /* ---------- styles ---------- */
  static get styles() {
    return [dialogStyles, buttonStyles, filterInputStyles, css`
      .dialog { width: 94%; max-width: 820px; max-height: 88vh; }

      .type-card:focus-visible,
      .device-card-header:focus-visible,
      .channel-toolbar button:focus-visible {
        outline: 2px solid var(--primary-color, #03a9f4);
        outline-offset: 2px;
      }

      .methods {
        display: flex; flex-wrap: wrap; padding: 0 16px;
        border-bottom: 1px solid var(--divider-color, #ddd);
      }
      .methods label { position: relative; flex: 1 0 auto; text-align: center; }
      .methods input {
        position: absolute; inset: 0; width: 100%; height: 100%; margin: 0;
        opacity: 0; cursor: pointer;
      }
      .methods span {
        display: block; padding: 13px 6px 11px; font-size: 14px; font-weight: 500;
        color: var(--secondary-text-color); border-bottom: 2px solid transparent;
      }
      .methods label:hover span, .methods input:checked + span { color: var(--primary-text-color); }
      .methods input:checked + span { border-color: var(--primary-color, #0288d1); }
      .methods input:focus-visible + span { outline: 2px solid var(--primary-color, #0288d1); outline-offset: -3px; }
      @media (max-width: 440px) {
        .methods { padding: 0 4px; }
        .methods span { font-size: 12px; padding: 14px 3px 12px; }
      }

      /* Stepper */
      .stepper {
        display: flex; align-items: center; justify-content: center;
        gap: 0; padding: 16px 20px;
      }
      .step-dot {
        width: 32px; height: 32px; border-radius: 50%;
        display: flex; align-items: center; justify-content: center;
        font-size: 13px; font-weight: 600;
        border: 2px solid var(--divider-color, #ccc);
        color: var(--secondary-text-color);
        background: transparent;
        transition: all 0.2s;
      }
      .step-dot.active {
        border-color: var(--primary-color);
        background: var(--primary-color);
        color: #fff;
      }
      .step-dot.done {
        border-color: var(--success-color, #4caf50);
        background: var(--success-color, #4caf50);
        color: #fff;
      }
      .step-line {
        width: 48px; height: 2px;
        background: var(--divider-color, #ccc);
        margin: 0 4px;
      }
      .step-line.done { background: var(--success-color, #4caf50); }

      .error-banner {
        padding: 10px 14px; margin-bottom: 12px;
        border-radius: 8px;
        background: color-mix(in srgb, var(--error-color, #f44336) 12%, transparent);
        color: var(--error-color, #f44336);
        font-size: 13px;
      }

      /* Step 1: category grid */
      .group-label {
        font-size: 13px; font-weight: 600; text-transform: uppercase;
        letter-spacing: 0.5px; color: var(--secondary-text-color);
        margin: 12px 0 8px;
      }
      .type-grid {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(120px, 1fr));
        gap: 8px;
      }
      .type-card {
        display: flex; flex-direction: column; align-items: center; justify-content: center;
        padding: 14px 8px; border-radius: 8px; cursor: pointer;
        border: 2px solid var(--divider-color, #e0e0e0);
        transition: border-color 0.15s, background 0.15s;
        text-align: center;
        user-select: none;
      }
      .type-card:hover { border-color: var(--primary-color); }
      .type-card.selected {
        border-color: var(--primary-color);
        background: color-mix(in srgb, var(--primary-color) 10%, transparent);
      }
      .type-icon { font-size: 28px; margin-bottom: 4px; }
      .type-label { font-size: 12px; color: var(--primary-text-color); }

      /* Step 2: device list */
      .step2-header {
        display: flex; flex-direction: column; gap: 10px; margin-bottom: 12px;
      }
      .step2-category {
        display: flex; align-items: center; gap: 8px;
        font-size: 14px; font-weight: 500;
        color: var(--primary-text-color);
      }
      .step2-category-icon { font-size: 22px; }
      .representation-info {
        padding: 4px;
        border: none;
        background: none;
        color: var(--secondary-text-color);
        font-size: 18px;
        line-height: 1;
        cursor: help;
      }
      .representation-info:focus-visible {
        outline: 2px solid var(--primary-color);
        outline-offset: 2px;
        border-radius: 50%;
      }

      .device-list { display: flex; flex-direction: column; gap: 10px; }

      .device-card {
        border: 1px solid var(--divider-color, #e0e0e0);
        border-radius: 10px;
        background: var(--card-background-color, #fff);
        transition: border-color 0.15s;
        overflow-wrap: anywhere;
      }
      .device-card:not(.disabled):hover, .device-card.selected {
        border-color: var(--primary-color);
      }
      .device-card.disabled { opacity: 0.65; }
      .device-heading { display: flex; align-items: center; }
      .device-card-header {
        flex: 1; min-width: 0;
        display: flex; align-items: center; justify-content: space-between;
        gap: 8px; padding: 12px 14px; border: 0; border-radius: 9px;
        background: none; text-align: start; font: inherit; color: inherit;
        cursor: pointer;
      }
      .device-card-header:disabled { cursor: default; }
      .device-title { display: flex; flex-direction: column; min-width: 0; gap: 3px; }
      .device-name { font-size: 14px; font-weight: 500; color: var(--primary-text-color); }
      .device-subtitle, .manual-note { font-size: 12px; color: var(--secondary-text-color); }
      .channel-count { flex: none; font-size: 12px; font-weight: 500; }
      .device-card-body { padding: 0 12px; }
      .device-card-body > :last-child { margin-bottom: 12px; }
      .show-manual {
        display: flex; align-items: center; gap: 8px;
        font-size: 13px; min-height: 36px; cursor: pointer;
      }
      .channel-section { border-top: 1px solid var(--divider-color, #e0e0e0); }
      .channel-toolbar {
        display: flex; align-items: center; gap: 0 12px; flex-wrap: wrap;
        padding: 6px 0; font-size: 12px;
      }
      .channel-toolbar span { margin-inline-end: auto; line-height: 28px; }
      .channel-toolbar button {
        border: none; background: none; color: var(--primary-text-color);
        cursor: pointer; font-size: 13px; font-weight: 500; min-height: 36px;
        padding: 0;
      }
      .channel-toolbar button:disabled { color: var(--secondary-text-color); cursor: default; }
      .channel-toolbar button:enabled:hover { text-decoration: underline; }
      .show-manual input, .primary-option input {
        width: 18px; height: 18px; flex: none;
        accent-color: var(--primary-color); cursor: pointer;
      }

      .expanded-section { margin-top: 10px; }
      .expanded-section.unsupported-section { opacity: 0.6; }
      .section-hint {
        font-size: 12px; color: var(--secondary-text-color);
        margin: -2px 0 6px; line-height: 1.35;
      }
      .expanded-title {
        font-size: 11px; font-weight: 600; text-transform: uppercase;
        letter-spacing: 0.5px; color: var(--secondary-text-color);
        margin-bottom: 6px;
      }

      .primary-options { display: flex; flex-direction: column; gap: 4px; }
      .primary-option {
        display: flex; align-items: center; gap: 8px;
        padding: 8px 6px; font-size: 14px;
        border-radius: 6px; cursor: pointer;
      }
      .primary-option.selected {
        background: color-mix(in srgb, var(--primary-color) 10%, transparent);
      }

      .link-row {
        display: flex; align-items: center; gap: 8px;
        padding: 4px 6px; font-size: 13px;
        cursor: pointer;
      }
      .link-row.disabled { cursor: default; color: var(--secondary-text-color); }
      .link-row input[type="checkbox"] { cursor: pointer; }
      .link-role {
        display: inline-block; padding: 1px 6px; border-radius: 4px;
        font-size: 11px; font-weight: 500;
        background: color-mix(in srgb, var(--primary-color) 15%, transparent);
        color: var(--primary-color);
        min-width: 60px; text-align: center;
      }
      .link-name { flex: 1; min-width: 0; color: var(--primary-text-color); }
      .entity-id {
        text-wrap: balance;
        font-family: monospace; font-size: 11px;
        color: var(--secondary-text-color);
      }
      .origin-chip {
        font-size: 10px; padding: 1px 6px; border-radius: 4px;
        background: var(--secondary-background-color, #eee);
        color: var(--secondary-text-color);
      }

      /* Step 3 */
      .summary-block {
        padding: 12px 14px; margin-bottom: 16px;
        border-radius: 8px;
        background: var(--secondary-background-color, #f5f5f5);
        font-size: 13px;
      }
      .summary-line { margin: 3px 0; color: var(--primary-text-color); overflow-wrap: anywhere; }
      .summary-line b { margin-inline-end: 4px; font-weight: 500; }
      .summary-line code {
        font-family: monospace; font-size: 12px;
        background: var(--card-background-color, #fff);
        padding: 1px 4px; border-radius: 3px;
      }

      .hint-inline {
        font-size: 11px; color: var(--secondary-text-color); margin-left: 4px;
      }

      .primary-form {
        background: var(--secondary-background-color, #f5f5f5);
        padding: 12px 14px; border-radius: 8px;
        margin-bottom: 12px;
      }
      .primary-form.compact .field { margin-bottom: 8px; }
      .primary-form.compact .field:last-child { margin-bottom: 0; }
      .primary-form-header {
        overflow-wrap: anywhere;
        margin: 0 0 8px 0;
        font-size: 11px; color: var(--secondary-text-color);
        font-family: monospace;
      }
      @media (max-width: 500px) {
        .dialog { max-height: 94dvh; }
        .body { padding: 8px 12px; }
        .dialog-header, .dialog-footer { padding: 10px 12px; }
        .dialog-header h2 { font-size: 16px; }
        .stepper { padding: 10px; }
        .step2-header { gap: 6px; margin-bottom: 6px; }
        .channel-toolbar { justify-content: space-between; gap: 0 6px; }
        .channel-toolbar span { flex-basis: 100%; }
        .channel-toolbar button { min-height: 40px; }
        .btn { min-height: 40px; }
        .link-row { flex-wrap: wrap; }
      }
      .primary-form-header code {
        background: var(--card-background-color, #fff);
        padding: 2px 6px; border-radius: 4px;
      }

      .field { margin-bottom: 16px; }
      .field label { display: block; font-size: 13px; font-weight: 500; margin-bottom: 4px; color: var(--primary-text-color); }
      .field input {
        width: 100%; padding: 8px 12px; border: 1px solid var(--divider-color, #ccc);
        border-radius: 8px; font-size: 13px; background: var(--card-background-color, #fff);
        color: var(--primary-text-color); outline: none; box-sizing: border-box;
      }
      .field input:focus { border-color: var(--primary-color); }
      .field input:disabled { opacity: 0.6; cursor: not-allowed; }
      /* Advisory, not an error: the value is still submitted. */
      .field input.warn { border-color: var(--warning-color, #ff9800); }
      .field .hint { font-size: 11px; color: var(--secondary-text-color); margin-top: 2px; }
      .field .hint-info { color: var(--secondary-text-color); }
      .field .hint-warn { color: var(--warning-color, #ff9800); }

      .outcome {
        font-size: 12px; padding: 4px 8px; border-radius: 4px; margin-bottom: 8px;
      }
      .outcome-ok {
        background: color-mix(in srgb, var(--success-color, #4caf50) 12%, transparent);
        color: var(--success-color, #4caf50);
      }
      .outcome-fail {
        background: color-mix(in srgb, var(--error-color, #f44336) 12%, transparent);
        color: var(--error-color, #f44336);
      }

    `];
  }
}

customElements.define("sber-wizard", SberWizard);
