const filters = document.querySelector(".filters");
const range = filters.elements.namedItem("range");
const appliedRange = range.value;
const dialog = document.querySelector(".date-dialog");
const custom = dialog.querySelector("form");
const start = custom.elements.namedItem("start");
const end = custom.elements.namedItem("end");

filters.addEventListener("change", ({target}) => {
  if (target === range && range.value === "custom") {
    dialog.showModal();
  } else {
    filters.requestSubmit();
  }
});

filters.addEventListener("formdata", ({formData}) => {
  if (formData.get("range") !== "custom") {
    formData.delete("start");
    formData.delete("end");
  }
  if (!formData.get("vendor")) {
    formData.delete("vendor");
  }
});

filters.querySelector("[data-edit-dates]")?.addEventListener("click", () => dialog.showModal());
dialog.querySelector("[data-cancel-dates]").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => {
  range.value = appliedRange;
  custom.reset();
  end.setCustomValidity("");
});

custom.addEventListener("change", () => {
  const reversed = start.valueAsNumber > end.valueAsNumber;
  end.setCustomValidity(reversed ? "The end date must be on or after the start date." : "");
  if (start.value && end.value && custom.reportValidity()) {
    custom.requestSubmit();
  }
});

window.addEventListener("pageshow", ({persisted}) => {
  if (persisted) {
    filters.reset();
    if (dialog.open) dialog.close();
  }
});
