document.querySelectorAll("[data-archive-files]").forEach((section) => {
  const panel = section.querySelector("[data-file-picker]");
  const picker = panel.querySelector("input");
  const message = panel.querySelector("[data-file-message]");
  const list = section.querySelector("[data-original-rows]");
  const total = section.querySelector('[name="originals-TOTAL_FORMS"]');
  const template = section.querySelector("[data-empty-original]");
  const limit = Number(section.querySelector('[name="originals-MAX_NUM_FORMS"]').value);
  if (!window.DataTransfer || !window.crypto?.randomUUID) return;

  const rows = () => [...list.querySelectorAll("[data-original-row]")];
  const fileInput = (row) => row.querySelector('input[type="file"]');

  function updateName(row) {
    const file = fileInput(row).files[0];
    const label = row.querySelector("[data-file-name]");
    label.textContent = file
      ? file.name + " · " + (file.size / (1024 * 1024)).toLocaleString("ru", {maximumFractionDigits: 2}) + " МиБ"
      : "";
  }

  function indexRows() {
    rows().forEach((row, index) => {
      row.querySelectorAll("[id], [name], [for], [aria-describedby]").forEach((field) => {
        for (const attribute of ["id", "name", "for", "aria-describedby"]) {
          if (!field.hasAttribute(attribute)) continue;
          field.setAttribute(attribute, field.getAttribute(attribute).replace(/originals-(?:\d+|__prefix__)-/g, "originals-" + index + "-"));
        }
      });
      row.querySelector("[data-remove-file]").hidden = false;
    });
    total.value = String(rows().length);
  }

  function addRow() {
    const fragment = template.content.cloneNode(true);
    const row = fragment.querySelector("[data-original-row]");
    row.querySelector('[name$="-command_key"]').value = window.crypto.randomUUID();
    list.append(fragment);
    return row;
  }

  picker.addEventListener("change", () => {
    const selected = [...picker.files];
    const empty = rows().find((row) => (
      !fileInput(row).files.length && !row.querySelector('select[name$="-document_type"]').value
      && !row.querySelector("details").open
    ));
    const available = limit - rows().length + Number(Boolean(empty));
    if (selected.length > available) {
      message.textContent = "За один раз можно выбрать до " + limit + " файлов.";
      picker.value = "";
      return;
    }
    message.textContent = "";
    selected.forEach((file, index) => {
      const row = index === 0 && empty ? empty : addRow();
      const transfer = new DataTransfer();
      transfer.items.add(file);
      fileInput(row).files = transfer.files;
      updateName(row);
    });
    indexRows();
    picker.value = "";
  });

  list.addEventListener("change", (event) => {
    if (event.target.type === "file") updateName(event.target.closest("[data-original-row]"));
  });
  list.addEventListener("click", (event) => {
    const remove = event.target.closest("[data-remove-file]");
    if (!remove) return;
    remove.closest("[data-original-row]").remove();
    if (!rows().length) addRow();
    indexRows();
    message.textContent = "";
    picker.focus();
  });
  panel.hidden = false;
  indexRows();
});
