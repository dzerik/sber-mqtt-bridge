/**
 * Working selection for one wizard snapshot. A reading can belong to
 * one primary or be exported independently, never both.
 */
export class SelectionPlan {
  constructor(snapshot) {
    this.companions = snapshot.companions || {};
    this.primaries = new Map();  // entity_id -> Map(role -> sensor)
    this.owners = new Map();     // sensor -> primary row
    this.byRole = new Map();
    for (const [id, sensor] of Object.entries(this.companions)) {
      if (!this.byRole.has(sensor.role)) this.byRole.set(sensor.role, []);
      this.byRole.get(sensor.role).push(id);
    }
  }

  choices(row, role) {
    const slot = row.link_slots[role];
    if (!slot.external) return slot.native;
    return (this.byRole.get(role) || []).filter((id) => this.companions[id].device_id !== row.device_id);
  }

  busy(id, row) {
    const owner = this.owners.get(id);
    return this.primaries.has(id) || (owner && owner !== row);
  }

  link(row, role, id) {
    const selected = this.primaries.get(row.entity_id);
    if (!selected || (id && this.busy(id, row))) return;
    this.owners.delete(selected.get(role));
    selected.delete(role);
    if (id) {
      selected.set(role, id);
      this.owners.set(id, row);
    }
  }

  toggle(row, checked) {
    const id = row.entity_id;
    if (!checked) {
      const current = this.primaries.get(id);
      if (current) for (const sensor of current.values()) this.owners.delete(sensor);
      this.primaries.delete(id);
      return;
    }
    if (this.primaries.has(id)) return;
    // Explicitly promoting a reading releases its old assignment.
    const owner = this.owners.get(id);
    if (owner) this.link(owner, this.companions[id].role, "");
    this.primaries.set(id, new Map());
    for (const [role, slot] of Object.entries(row.link_slots || {})) {
      if (slot.suggested) this.link(row, role, slot.suggested);
    }
  }

  recommend(rows) {
    // When temperature and humidity can host one another, prefer the
    // thermometer. Controls precede standalone readings, as in the catalog.
    const rank = (r) => {
      const sensor = this.companions[r.entity_id];
      if (!sensor) return 0;
      return sensor.role === "temperature" ? 1 : 2;
    };
    const ordered = [...rows].sort((a, b) => rank(a) - rank(b) || a.entity_id.localeCompare(b.entity_id));
    for (const row of ordered) {
      if (!this.owners.has(row.entity_id)) this.toggle(row, true);
    }
  }

  incomplete(row) {
    const selected = this.primaries.get(row.entity_id);
    return selected && Object.entries(row.link_slots || {}).some(([role, slot]) => slot.required && !selected.has(role));
  }

  serialize() {
    const links = {};
    for (const [id, roles] of this.primaries) {
      if (roles.size) {
        links[id] = Object.fromEntries([...roles.values()].map((sensor) => [sensor, this.companions[sensor].revision]));
      }
    }
    return links;
  }
}
