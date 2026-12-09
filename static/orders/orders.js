(() => {
  const form = document.getElementById("order-editor");
  const initial = JSON.parse(document.getElementById("order-initial").textContent);
  const lines = document.getElementById("order-lines");
  const template = document.getElementById("order-line-template");
  const apply = document.getElementById("order-apply");
  const error = document.getElementById("order-error");
  const fields = ["coefficient", "vat", "delivery", "extra_expenses"];
  const money = new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB"});
  const coefficient = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1});
  const vatFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
  const percent = new Intl.NumberFormat("ru-RU", {style: "percent", maximumFractionDigits: 1});
  // Preserve historical precision until the user actually changes the field.
  function trimCoefficient(value) {
    return String(value).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
  }
  function normalizeCoefficient(field) {
    const value = field.value.trim().replace(",", ".");
    if (!/^\d+(?:\.\d*)?$/.test(value) || Number(value) > 999999.9999) return;
    const [whole, fraction = ""] = value.split(".");
    const tenths = Number(whole) * 10 + Number(fraction[0] || 0) + (Number(fraction[1] || 0) >= 5 ? 1 : 0);
    if (tenths >= 10000000) { field.value = "999999.9"; return; }
    field.value = (tenths / 10).toString();
  }
  const input = (row, key) => row.querySelector(`[data-field="${key}"]`);
  let previewController;
  let dragging;
  let changed = false;
  let saving = false;
  const removedLineIds = [];

  function message(text = "") {
    error.textContent = text;
    error.hidden = !text;
  }
  function format(value) {
    return value === null || value === undefined || value === "None" || value === "" || !Number.isFinite(Number(value)) ? "—" : money.format(value);
  }
  function totals(summary) {
    form.querySelectorAll("[data-total]").forEach(node => {
      const value = summary[node.dataset.total];
      node.textContent = format(value);
      if (node.dataset.total === "profit") {
        const known = node.textContent !== "—";
        node.classList.toggle("order-positive", known && Number(value) > 0);
        node.classList.toggle("order-negative", known && Number(value) < 0);
      }
    });
  }
  function updateMarkup() {
    const raw = form.elements.coefficient.value;
    const value = Number(raw.replace(",", "."));
    document.getElementById("order-markup").textContent = raw && Number.isFinite(value) ? `${value > 1 ? "+" : ""}${percent.format(value - 1)}` : "";
    const vat = form.elements.vat.value.trim().replace(",", ".");
    document.getElementById("order-vat-label").textContent = vat && Number.isFinite(Number(vat)) ? `НДС ${vatFormat.format(Number(vat))}%` : "НДС";
  }
  function renderMode(row) {
    const sale = input(row, "sale_unit");
    const costKnown = Boolean(input(row, "unit_cost").value.trim());
    sale.classList.toggle("is-manual", row.manual);
    const reset = row.querySelector(".order-reset");
    reset.hidden = !row.manual;
    reset.disabled = !costKnown;
    reset.title = costKnown ? "Вернуть общую наценку" : "Сначала укажите себестоимость";
    const manualRows = Array.from(lines.children).filter(el => el.manual);
    apply.hidden = !manualRows.length;
    apply.disabled = !manualRows.some(el => input(el, "unit_cost").value.trim());
    apply.title = apply.disabled ? "Сначала укажите себестоимость товаров" : "Применить коэффициент ко всем товарам";
    document.getElementById("order-count").textContent = lines.children.length;
  }
  function data() {
    return {
      ...Object.fromEntries(fields.map(name => [name, form.elements[name].value])),
      name: form.elements.name.value,
      notes: form.elements.notes.value,
      request_key: initial.request_key,
      revision: initial.revision,
      removed_line_ids: removedLineIds,
      lines: Array.from(lines.children, row => ({
        ...Object.fromEntries(Array.from(row.querySelectorAll("[data-field]"), el => [el.dataset.field, el.value])),
        id: row.lineId, manual: row.manual
      })).filter(row => row.id !== null || row.name.trim() || row.quantity || row.unit_cost || row.sale_unit)
    };
  }
  async function post(url, payload, signal) {
    const response = await fetch(url, {
      method: "POST", credentials: "same-origin", signal,
      headers: {"Content-Type": "application/json", "X-CSRFToken": form.elements.csrfmiddlewaretoken.value},
      body: JSON.stringify(payload)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Не удалось сохранить заказ.");
    return result;
  }
  function showLineAmounts(row, values) {
    const output = row.querySelector("[data-sale-total]");
    output.textContent = format(values.sale_total);
    output.title = `Себестоимость позиции: ${format(values.cost_total)}`;
    const sale = input(row, "sale_unit");
    sale.title = row.manual ? (values.coefficient != null ? `Ручная цена · ×${coefficient.format(values.coefficient)}` : "Ручная цена") : "Общий коэффициент";
  }
  async function preview() {
    updateMarkup();
    previewController?.abort();
    previewController = new AbortController();
    const signal = previewController.signal;
    const payload = data();
    const visible = Array.from(lines.children).filter(row => row.lineId !== null ||
      ["name", "quantity", "unit_cost", "sale_unit"].some(key => input(row, key).value.trim()));
    try {
      const result = await post(form.dataset.preview, payload, signal);
      if (signal.aborted) return;
      result.prices.forEach((price, index) => {
        const row = visible[index];
        if (!row) return;
        const sale = input(row, "sale_unit");
        if (!row.manual) {
          sale.value = price.sale_unit ?? "";
          if (sale === document.activeElement) sale.dataset.beforePrice = sale.value;
        }
        showLineAmounts(row, price);
      });
      totals(result.summary);
      message();
    } catch (err) {
      if (!signal.aborted) message(err.message);
    }
  }
  function addRow(values = {}) {
    const row = template.content.firstElementChild.cloneNode(true);
    row.manual = Boolean(values.manual);
    row.lineId = values.id ?? null;
    row.querySelectorAll("[data-field]").forEach(el => { el.value = values[el.dataset.field] ?? ""; });
    lines.append(row);
    renderMode(row);
    if (values.id != null) showLineAmounts(row, values);
    return row;
  }
  fields.forEach(name => { form.elements[name].value = name === "coefficient" ? trimCoefficient(initial[name]) : initial[name]; });
  if (initial.lines.length) initial.lines.forEach(addRow);
  else addRow();
  totals(initial.summary);
  updateMarkup();

  form.addEventListener("focusin", event => {
    if (event.target.dataset.field === "sale_unit") event.target.dataset.beforePrice = event.target.value;
  });
  form.addEventListener("input", event => {
    changed = true;
    if (event.target.dataset.field || fields.includes(event.target.name)) previewController?.abort();
  });
  form.addEventListener("change", event => {
    const el = event.target;
    const row = el.closest(".order-line");
    if (el.name === "coefficient") normalizeCoefficient(el);
    if (el.dataset.field === "sale_unit") {
      const before = (el.dataset.beforePrice ?? "").trim().replace(",", ".");
      const after = el.value.trim().replace(",", ".");
      const equivalent = before === after || (before !== "" && after !== "" && Number(before) === Number(after));
      if (!equivalent) row.manual = true;
    }
    if (row) renderMode(row);
    if (el.dataset.field && el.dataset.field !== "name" || fields.includes(el.name)) preview();
  });
  document.getElementById("order-add").addEventListener("click", () => {
    input(addRow(), "name").focus();
  });
  lines.addEventListener("click", event => {
    const row = event.target.closest(".order-line");
    if (!row) return;
    if (event.target.closest(".order-reset")) {
      changed = true;
      row.manual = false;
      input(row, "sale_unit").value = "";
      renderMode(row);
      preview();
    }
    if (event.target.closest(".order-remove")) {
      changed = true;
      if (row.lineId !== null) removedLineIds.push(row.lineId);
      row.remove();
      if (!lines.children.length) addRow();
      else renderMode(lines.firstElementChild);
      preview();
    }
  });
  apply.addEventListener("click", () => {
    changed = true;
    Array.from(lines.children).filter(row => row.manual && input(row, "unit_cost").value.trim()).forEach(row => {
      row.manual = false;
      input(row, "sale_unit").value = "";
      renderMode(row);
    });
    preview();
  });
  lines.addEventListener("keydown", event => {
    if (!event.target.matches(".order-grip") || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    const row = event.target.closest(".order-line");
    const neighbor = event.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
    if (!neighbor) return;
    if (event.key === "ArrowUp") neighbor.before(row);
    else neighbor.after(row);
    changed = true;
    event.target.focus();
  });
  lines.addEventListener("pointerdown", event => {
    if (!event.target.matches(".order-grip") || event.button !== 0) return;
    dragging = event.target.closest(".order-line");
    dragging.classList.add("is-dragging");
    lines.setPointerCapture(event.pointerId);
  });
  lines.addEventListener("pointermove", event => {
    if (!dragging) return;
    const target = document.elementFromPoint(event.clientX, event.clientY)?.closest(".order-line");
    if (!target || target === dragging || target.parentNode !== lines) return;
    const rect = target.getBoundingClientRect();
    if (event.clientY < rect.top + rect.height / 2) target.before(dragging);
    else target.after(dragging);
    changed = true;
  });
  lines.addEventListener("lostpointercapture", () => { dragging?.classList.remove("is-dragging"); dragging = null; });

  form.addEventListener("keydown", event => {
    if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
      event.preventDefault();
      event.target.blur();
    }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving) return;
    saving = true;
    previewController?.abort();
    const send_to_board = event.submitter?.name === "to_board";
    try {
      const result = await post(form.action, {...data(), send_to_board});
      changed = false;
      location.assign(result.url);
    } catch (err) {
      message(err.message);
    } finally {
      saving = false;
    }
  });
  window.addEventListener("beforeunload", event => {
    if (changed) event.preventDefault();
  });
})();
