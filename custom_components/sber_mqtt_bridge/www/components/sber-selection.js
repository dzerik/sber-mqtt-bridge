/**
 * One-off export from a fresh HA registry snapshot. A channel can match
 * several labels or parents, but appears and is submitted only once.
 */
const _q = new URL(import.meta.url).search;
const { LitElement, html, css } = await import(`../lit-base.js${_q}`);
const { t } = await import(`../localize.js${_q}`);
const { buttonStyles, filterInputStyles, dialogStyles } = await import(`../shared-styles.js${_q}`);

class SberSelection extends LitElement {
  static properties = {
    hass: { attribute: false }, categories: { attribute: false }, method: { type: String },
    _data: { state: true }, _stage: { state: true }, _scope: { state: true },
    _parents: { state: true }, _manual: { state: true }, _selected: { state: true },
    _query: { state: true }, _error: { state: true }, _saving: { state: true },
  };

  willUpdate(changed) {
    if (!changed.has("method")) return;
    // Reuse a loaded or in-flight snapshot. A failed/stale one needs a fresh request.
    if (this._data === undefined || this._error) this._load();
    else this._reset();
  }

  shouldUpdate(changed) {
    // HA passes a new state object on every sensor update. The list is a snapshot.
    return changed.size !== 1 || !changed.has("hass") || changed.get("hass")?.language !== this.hass.language;
  }

  _reset() {
    this._stage = this.method === "all" ? "channels" : "sources";
    this._parents = true;
    this._manual = false;
    this._scope = new Set();
    this._selected = new Set();
    this._query = "";
    this._error = "";
  }

  async _load() {
    this._reset();
    this._data = null;
    try {
      const result = await this.hass.callWS({ type: "sber_mqtt_bridge/list_selection" });
      this._data = result;
    } catch (err) {
      this._error = this._text("error", { reason: err.message || err });
    }
  }

  _text(key, args) {
    return t(this.hass, `selection.${key}`, args);
  }

  _ids(row) {
    if (this.method === "areas") return [row.area_id];
    if (this.method === "domains") return [row.entity_id.split(".")[0]];
    if (!this._parents) return row.entity_labels;
    return new Set([...row.entity_labels, ...row.device_labels, ...row.area_labels]);
  }

  _sourceName(id, row) {
    if (this.method === "labels") return this._data.labels[id] || id;
    if (this.method === "areas") return row.area || this._text("no_area");
    const title = this._text(`domain_${id}`);
    return title === `selection.domain_${id}` ? id : `${title} (${id})`;
  }

  _sourceOptions() {
    const byId = new Map();
    for (const row of this._data.channels) {
      for (const id of this._ids(row)) {
        if (!byId.has(id)) byId.set(id, { id, name: this._sourceName(id, row), count: 0 });
        byId.get(id).count++;
      }
    }
    return [...byId.values()].sort((a, b) => a.name.localeCompare(b.name, this.hass.language));
  }

  _matches() {
    if (this.method === "all") return this._data.channels;
    return this._data.channels.filter((row) => [...this._ids(row)].some((id) => this._scope.has(id)));
  }

  _recommended(row) {
    return !row.manual_reason && !(row.telemetry && this.method === "all");
  }

  _go(stage) {
    this._query = "";
    this._stage = stage;
    this.updateComplete.then(() => {
      const body = this.shadowRoot.querySelector(".body");
      body?.scrollTo(0, 0);
      body?.focus();
    });
  }

  _openChannels() {
    const matches = this._matches();
    this._selected = new Set(matches.filter((r) => this._recommended(r)).map((r) => r.entity_id));
    // A label can exist only on hidden relays behind switch_as_x. Explain each
    // match immediately, but never select those channels on the user's behalf.
    this._manual = matches.length > 0 && this._selected.size === 0;
    this._go("channels");
  }

  _toggle(set, id, checked) {
    const next = new Set(set);
    if (checked) next.add(id);
    else next.delete(id);
    return next;
  }

  _busy(value) {
    this._saving = value;
    this.dispatchEvent(new CustomEvent("saving-selection", { detail: value }));
  }

  async _save(rows) {
    if (!rows.length || this._saving || this._stage !== "review") return;
    this._busy(true);
    let response;
    try {
      response = await this.hass.callWS({
        type: "sber_mqtt_bridge/add_selection",
        selection: Object.fromEntries(rows.map((r) => [r.entity_id, r.revision])),
      });
    } catch (err) {
      this._error = err.code === "selection_changed"
        ? this._text("stale") : this._text("error", { reason: err.message || err });
      return;
    } finally {
      this._busy(false);
    }
    this.dispatchEvent(new CustomEvent("wizard-complete", {
      bubbles: true, composed: true, detail: { bulk: true, added_entity_ids: response.added },
    }));
  }

  _search(placeholder) {
    return html`<input type="search" class="filter-input" aria-label=${placeholder} placeholder=${placeholder}
      .value=${this._query} @input=${(e) => { this._query = e.target.value; }} />`;
  }

  _contains(text) {
    return text.toLowerCase().includes(this._query.trim().toLowerCase());
  }

  _refresh() {
    return html`<button class="link" @click=${this._load}>${this._text("refresh")}</button>`;
  }

  _sources() {
    const options = this._sourceOptions();
    const visible = options.filter((o) => this._contains(o.name));
    const hint = { labels: "label_hint", areas: "area_hint", domains: "domain_hint" };
    const count = this._scope.size ? this._matches().length : 0;
    return html`
      <div class="body" tabindex="-1">
        <p>${this._text(hint[this.method])}</p>
        ${this.method === "labels" ? html`
          <label class="option"><input type="checkbox" .checked=${this._parents}
            @change=${(e) => {
              this._parents = e.target.checked;
              const ids = new Set(this._sourceOptions().map((o) => o.id));
              this._scope = new Set([...this._scope].filter((id) => ids.has(id)));
            }} />${this._text("include_parents")}</label>` : ""}
        ${options.length ? this._search(this._text("filter_sources")) : ""}
        ${visible.map((opt) => html`
          <label class="row">
            <input type="checkbox" .checked=${this._scope.has(opt.id)}
              @change=${(e) => { this._scope = this._toggle(this._scope, opt.id, e.target.checked); }} />
            <span class="name">${opt.name}</span><span class="count">${opt.count}</span>
          </label>`)}
        ${!visible.length ? html`<div class="empty-state">${this._text(options.length ? "no_match"
          : this.method === "labels" ? "no_labels" : "empty")}</div>` : ""}
      </div>
      <div class="dialog-footer">
        ${this._refresh()}
        <span class="count" role="status">${this._text("matched", { count })}</span>
        <button class="btn btn-primary" ?disabled=${!count}
          @click=${this._openChannels}>${t(this.hass, "wizard.next")}</button>
      </div>`;
  }

  _origins(row) {
    if (this.method !== "labels") return "";
    const origins = [];
    for (const source of this._parents ? ["entity", "device", "area"] : ["entity"]) {
      const ids = row[`${source}_labels`].filter((id) => this._scope.has(id));
      if (ids.length) origins.push(`${this._text("source_" + source)} · ${ids.map((id) => this._data.labels[id]).join(", ")}`);
    }
    return html`<small class="origins">${origins.join(" / ")}</small>`;
  }

  _channel(row, review) {
    const id = row.entity_id;
    const type = this.categories?.find((cat) => cat.id === row.category)?.label || row.category;
    const reason = row.manual_reason ? t(this.hass, `wizard.reason_${row.manual_reason}`)
      : !this._recommended(row) ? this._text("secondary_sensor") : "";
    const info = html`
      <span class="details">
        <span class="name">${row.name}</span>
        <small>${[row.device, row.area || this._text("no_area"), type].filter(Boolean).join(" · ")}</small>
        <small>${id}</small>
        ${this._origins(row)}
        ${reason ? html`<small class="reason">${reason}</small>` : ""}
      </span>`;
    if (review) return html`<div class="row">${info}</div>`;
    return html`<label class="row">
      <input type="checkbox" .checked=${this._selected.has(id)}
        @change=${(e) => { this._selected = this._toggle(this._selected, id, e.target.checked); }} />
      ${info}
    </label>`;
  }

  _channels() {
    const matches = this._matches();
    const extra = matches.filter((r) => !this._recommended(r)).length;
    const visible = matches.filter((r) => (this._manual || this._recommended(r))
      && this._contains([r.name, r.entity_id, r.device, r.area, r.category].join(" ")));
    const primaryIds = visible.filter((r) => this._recommended(r)).map((r) => r.entity_id);
    const count = this._selected.size;
    const empty = !matches.length ? "empty"
      : extra === matches.length && !this._manual ? "hidden_only" : "no_match";
    return html`
      <div class="body" tabindex="-1">
        <h3>${this._text("pick")}</h3>
        ${this._search(this._text("filter_rows"))}
        <div class="tools">
          <button class="link" ?disabled=${!primaryIds.length}
            @click=${() => { this._selected = new Set([...this._selected, ...primaryIds]); }}>
            ${this._text("recommended")}
          </button>
          <button class="link" ?disabled=${!count} @click=${() => { this._selected = new Set(); }}>${this._text("clear")}</button>
          ${this.method === "all" ? this._refresh() : ""}
        </div>
        ${extra ? html`<label class="option"><input type="checkbox" .checked=${this._manual}
          @change=${(e) => {
            this._manual = e.target.checked;
            if (!this._manual) {
              this._selected = new Set(matches.filter((r) => this._recommended(r)
                && this._selected.has(r.entity_id)).map((r) => r.entity_id));
            }
          }} />${this._text("show_manual", { count: extra })}</label>` : ""}
        ${visible.map((r) => this._channel(r, false))}
        ${!visible.length ? html`<div class="empty-state">${this._text(empty)}</div>` : ""}
      </div>
      <div class="dialog-footer">
        ${this.method !== "all" ? html`<button class="btn btn-secondary"
          @click=${() => this._go("sources")}>${t(this.hass, "wizard.back")}</button>` : html`<span></span>`}
        <button class="btn btn-primary" ?disabled=${!count}
          @click=${() => this._go("review")}>${this._text("check", { count })}</button>
      </div>`;
  }

  _review() {
    const chosen = this._matches().filter((r) => this._selected.has(r.entity_id));
    return html`
      <div class="body" tabindex="-1">
        <h3>${this._text("confirm")}</h3>
        <p>${this._text("kept", { count: this._data.kept })}</p>
        ${this.method === "labels" ? html`<p>${this._text("once")}</p>` : ""}
        ${chosen.map((r) => this._channel(r, true))}
      </div>
      <div class="dialog-footer">
        <button class="btn btn-secondary" ?disabled=${this._saving}
          @click=${() => this._go("channels")}>${t(this.hass, "wizard.back")}</button>
        <button class="btn btn-success" ?disabled=${this._saving || !chosen.length}
          @click=${() => this._save(chosen)}>${this._saving ? t(this.hass, "wizard.adding_progress")
          : t(this.hass, "wizard.add_count", { count: chosen.length })}</button>
      </div>`;
  }

  render() {
    if (this._error) return html`<div class="empty-state" role="alert">${this._error}<div>${this._refresh()}</div></div>`;
    if (!this._data) return html`<div class="empty-state" role="status">${t(this.hass, "wizard.loading_devices")}</div>`;
    if (this._stage === "sources") return this._sources();
    if (this._stage === "channels") return this._channels();
    return this._review();
  }

  static styles = [dialogStyles, buttonStyles, filterInputStyles, css`
    :host {
      display: flex; flex-direction: column; min-height: 0;
      color: var(--primary-text-color, #212121); font-size: 14px; line-height: 1.4;
    }
    .body { padding-top: 16px; }
    h3 { font-weight: 500; font-size: 16px; margin: 0 0 10px; }
    p { margin: 0 0 10px; }
    .filter-input { box-sizing: border-box; height: 38px; margin-bottom: 6px; }
    .row, .option { display: flex; align-items: center; gap: 12px; cursor: pointer; }
    .option { padding: 6px 0 12px; font-size: 13px; }
    .row { padding: 11px 6px; border-bottom: 1px solid var(--divider-color, #ddd); }
    div.row { cursor: auto; }
    .row:last-child { border-bottom: none; }
    label.row:hover { background: var(--secondary-background-color, #f3f5f6); }
    input[type=checkbox] { margin: 0; width: 17px; height: 17px; flex: none; accent-color: var(--primary-color, #0288d1); }
    .details, .name { flex: 1; min-width: 0; overflow-wrap: anywhere; }
    .name { font-weight: 500; }
    small, .count { color: var(--secondary-text-color, #60666c); font-size: 12px; }
    small { display: block; margin-top: 2px; }
    .count { text-align: center; font-variant-numeric: tabular-nums; }
    .reason { color: var(--warning-color, #996000); }
    .origins { color: var(--primary-text-color); }
    .tools { display: flex; flex-wrap: wrap; column-gap: 16px; margin-bottom: 4px; }
    .link {
      background: none; border: 0; cursor: pointer; color: var(--primary-color, #0277bd);
      font-size: 13px; padding: 7px 0;
    }
    .link:hover { text-decoration: underline; }
    .link:disabled { color: var(--secondary-text-color); opacity: .7; cursor: auto; }
    .link:focus-visible { outline: 2px solid var(--primary-color); }
    .btn-primary, .btn-success {
      color: #fff;
      background: color-mix(in srgb, var(--primary-color, #0277bd) 66%, #00374d);
    }
    .btn-success { background: color-mix(in srgb, var(--success-color, #34883c) 64%, #063921); }
    .btn:not(:disabled):hover { filter: brightness(.94); opacity: 1; }
    .dialog-footer { flex-wrap: wrap; }
    .body:focus-visible { outline: none; }
    @media (max-width: 480px) {
      .body, .dialog-footer { padding: 10px 12px; }
      .dialog-footer .count { order: -1; flex-basis: 100%; }
      .tools { column-gap: 12px; }
      .row { padding: 10px 2px; gap: 10px; }
      .filter-input { font-size: 16px; }
    }
  `];
}

customElements.define("sber-selection", SberSelection);
