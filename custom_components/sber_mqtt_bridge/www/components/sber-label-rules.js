/** Label export is opt-in. The server owns the plan and verifies its revision. */
const _q = new URL(import.meta.url).search;
const { LitElement, html, css } = await import(`../lit-base.js${_q}`);
const { t } = await import(`../localize.js${_q}`);
const { buttonStyles, filterInputStyles, dialogStyles } = await import(`../shared-styles.js${_q}`);

class SberLabelRules extends LitElement {
  static properties = {
    hass: { attribute: false }, _plan: { state: true }, _rules: { state: true },
    _error: { state: true }, _review: { state: true }, _pending: { state: true },
    _saving: { state: true }, _query: { state: true },
  };

  firstUpdated() { this._preview(); }

  _text(key, args) { return t(this.hass, `rules.${key}`, args); }

  _failed(err) {
    this._error = err.code === "selection_changed"
      ? t(this.hass, "selection.stale")
      : t(this.hass, "selection.error", { reason: err.message || err });
  }

  async _preview(rules) {
    this._request = (this._request || 0) + 1;
    const request = this._request;
    this._pending = true;
    this._error = "";
    this._rules = rules;
    if (!rules) {
      this._review = false;
      this._query = "";
      this._plan = null;
    }
    try {
      const plan = await this.hass.callWS({
        type: "sber_mqtt_bridge/preview_label_rules", ...(rules ? { rules } : {}),
      });
      if (request !== this._request) return;
      if (rules && (plan.base !== this._plan.base || rules.labels.some(id => !(id in plan.labels)))) {
        this._failed({code:"selection_changed"});
        return;
      }
      if (!rules) this._original = plan.rules;
      this._plan = plan;
      this._rules = plan.rules;
    } catch (err) {
      if (request === this._request) this._failed(err);
    } finally {
      if (request === this._request) this._pending = false;
    }
  }

  _toggle(key, id, checked) {
    const rules = {...this._rules};
    const values = new Set(rules[key]);
    if (checked) values.add(id); else values.delete(id);
    rules[key] = [...values];
    if (checked && key !== "labels") {
      const opposite = key === "excluded" ? "keep" : "excluded";
      rules[opposite] = rules[opposite].filter(other => other !== id);
    }
    this._preview(rules);
  }

  async _save() {
    if (this._saving || this._pending || !this._review) return;
    this._saving = true;
    this.dispatchEvent(new CustomEvent("rules-busy", {detail:true}));
    let result;
    try {
      result = await this.hass.callWS({
        type:"sber_mqtt_bridge/save_label_rules", rules:this._rules, revision:this._plan.revision,
      });
    } catch (err) {
      this._failed(err);
      return;
    } finally {
      this._saving = false;
      this.dispatchEvent(new CustomEvent("rules-busy", {detail:false}));
    }
    this.dispatchEvent(new CustomEvent("wizard-complete", {
      bubbles:true, composed:true,
      detail:{rules:true, added_entity_ids:result.added, removed:result.removed.length},
    }));
  }

  _switchStage() {
    this._review = !this._review;
    this._query = "";
    this.updateComplete.then(() => {
      const body = this.renderRoot.querySelector(".body");
      if (body) { body.scrollTop = 0; body.focus(); }
    });
  }

  _row(row, added, removed) {
    const id = row.entity_id;
    const change = added.has(id) ? "added" : removed.has(id) ? "removed" : "";
    const canExclude = ["automatic", "excluded", "replaced"].includes(row.reason) ||
      this._rules.excluded.includes(id);
    return html`
      <div class="channel">
        <div class="identity">
          <strong>${row.name}</strong>
          ${row.name !== id ? html`<code>${id}</code>` : ""}
          <small>${row.reason === "removed" ? "" : this._text(row.reason)}${row.labels.length ? " · " + row.labels.map(l => this._plan.labels[l]).join(", ") : ""}</small>
          ${Object.values(row.links).map(sensor => html`<small>+ ${sensor}</small>`)}
        </div>
        <div class="actions">
          ${change ? html`<strong class=${change}>${this._text(change)}</strong>` : ""}
          ${!this._review && row.can_keep ? html`
            <label><input type="checkbox" .checked=${this._rules.keep.includes(id)}
              aria-label=${this._text("pin") + " " + id}
              @change=${e => this._toggle("keep", id, e.target.checked)} />${this._text("pin")}</label>` : ""}
          ${!this._review && canExclude && this._rules.labels.length ? html`
            <label><input type="checkbox" .checked=${this._rules.excluded.includes(id)}
              aria-label=${this._text("exclude") + " " + id}
              @change=${e => this._toggle("excluded", id, e.target.checked)} />${this._text("exclude")}</label>` : ""}
        </div>
      </div>`;
  }

  _editor() {
    const labels = Object.entries(this._plan.labels).sort((a,b) => a[1].localeCompare(b[1]));
    return html`
      <p>${this._text("intro")}</p>
      <fieldset>
        <legend>${this._text("choose")}</legend>
        <div class="labels">
          ${labels.map(([id,name]) => html`
            <label><input type="checkbox" .checked=${this._rules.labels.includes(id)}
              @change=${e => this._toggle("labels",id,e.target.checked)} />${name}</label>`)}
          ${!labels.length ? html`<span>${this._text("empty")}</span>` : ""}
        </div>
        <label><input type="checkbox" .checked=${this._rules.parents}
          @change=${e => this._preview({...this._rules,parents:e.target.checked})} />
          ${t(this.hass, "selection.include_parents")}</label>
      </fieldset>`;
  }

  render() {
    const error = this._error;
    const plan = this._plan;
    const back = () => this._review && !error ? this._switchStage() : this.dispatchEvent(new CustomEvent("close-rules"));
    if (!plan || error) return html`
      <div class="body">
        ${error ? html`<p role="alert">${error}</p>` : html`<p role="status">${t(this.hass, "wizard.loading_devices")}</p>`}
      </div>
      <div class="dialog-footer">
        <button class="btn btn-secondary" @click=${back}>${t(this.hass, "wizard.back")}</button>
        ${error ? html`<button class="btn btn-primary" @click=${() => this._preview()}>${t(this.hass, "selection.refresh")}</button>` : ""}
      </div>`;
    const added = new Set(plan.added), removed = new Set(plan.removed);
    const rules = this._rules;
    const dirty = JSON.stringify(rules) !== JSON.stringify(this._original) && (rules.labels.length || this._original.labels.length);
    const rows = plan.rows.filter(r => (r.name+" "+r.entity_id).toLowerCase().includes(this._query.toLowerCase()));
    const priority = r => removed.has(r.entity_id) ? 0 : added.has(r.entity_id) ? 1 : 2;
    rows.sort((a,b) => priority(a) - priority(b));
    const search = t(this.hass,"selection.filter_rows");
    return html`
      <div class="body" tabindex="-1" aria-busy=${this._pending}>
        <h3>${this._text(this._review ? "confirm" : "title")} <small>${this._text("beta")}</small></h3>
        ${this._review ? html`<p>${rules.labels.length ?
          rules.labels.map(id => plan.labels[id]).join(", ") : this._text("none")}</p>` : this._editor()}
        <p class="summary" role="status">${this._text("summary",{added:added.size,removed:removed.size,total:plan.total})}</p>
        ${!this._review && plan.rows.some(r => r.can_keep) ? html`<p>${this._text("keep_hint")}</p>` : ""}
        ${plan.rows.length > 8 && !this._review ? html`
          <input type="search" class="filter-input" placeholder=${search} aria-label=${search}
            .value=${this._query} @input=${e => {this._query=e.target.value;}} />` : ""}
        ${rows.map(row => this._row(row, added, removed))}
        ${!rows.length && rules.labels.length ? html`<p>${this._query ?
          t(this.hass, "selection.no_match") : this._text("unchanged")}</p>` : ""}
      </div>
      <div class="dialog-footer">
        <button class="btn btn-secondary" ?disabled=${this._saving} @click=${back}>${t(this.hass, "wizard.back")}</button>
        <button class="btn btn-primary" ?disabled=${!dirty || this._pending || this._saving}
          @click=${this._review ? this._save : this._switchStage}>
          ${this._text(!this._review ? "check" : rules.labels.length ? "save" : "disable")}
        </button>
      </div>`;
  }

  static styles = [dialogStyles,buttonStyles,filterInputStyles,css`
    :host { display:flex; flex-direction:column; min-height:0; color:var(--primary-text-color); }
    .body { overflow-wrap:anywhere; }
    h3 { margin:0 0 8px; font-size:17px; font-weight:500; }
    small, code { font-size:12px; color:var(--secondary-text-color,#666); }
    h3 small { font-weight:500; color:var(--primary-color,#0288d1); }
    p { margin:0 0 12px; }
    fieldset { border:0; padding:0; margin:0; min-width:0; }
    legend, strong { padding:0; font-weight:500; }
    .labels { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr));
      border-bottom:1px solid var(--divider-color,#ddd); margin:4px 0; max-height:175px; overflow:auto; }
    label { display:flex; gap:8px; align-items:center; min-height:36px; cursor:pointer; }
    input[type=checkbox] { width:17px; height:17px; margin:0; flex-shrink:0; accent-color:var(--primary-color); }
    .filter-input { width:100%; box-sizing:border-box; }
    .summary { padding:10px 12px; margin:10px 0; background:var(--secondary-background-color,#f3f5f6); border-radius:6px; }
    .channel { display:flex; justify-content:space-between; gap:6px; flex-wrap:wrap;
      padding:10px 0; border-bottom:1px solid var(--divider-color,#ddd); }
    .actions,.identity { display:flex; flex-direction:column; min-width:0; gap:3px; }
    .actions { font-size:13px; }
    .added { color:var(--primary-color,#006ba6); }
    .removed { color:var(--error-color,#c62828); }
    .dialog-footer { flex-wrap:wrap; }
    @media (max-width:480px) {
      .body,.dialog-footer { padding:10px 12px; }
      .channel { flex-direction:column; }
      .actions { flex-direction:row; flex-wrap:wrap; align-items:center; gap:10px; }
    }
  `];
}
customElements.define("sber-label-rules", SberLabelRules);
