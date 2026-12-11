const askForm = document.querySelector("#ask-form");

if (askForm) {
  const question = askForm.elements.question;
  const length = document.querySelector("#question-length");
  const progress = document.querySelector("#ask-progress");
  const send = askForm.querySelector(".send-button");

  function updateLength() {
    length.value = `${question.value.length} / ${question.maxLength}`;
  }

  question.addEventListener("input", updateLength);
  document.querySelectorAll(".example-question").forEach((example) => {
    example.addEventListener("click", () => {
      askForm.elements.product_id.value = example.dataset.product;
      question.value = example.dataset.question;
      updateLength();
      question.focus();
    });
  });

  askForm.addEventListener("submit", () => {
    progress.hidden = false;
    askForm.setAttribute("aria-busy", "true");
    // Keep the clicked button included in the form data, then block another submit.
    window.setTimeout(() => { send.disabled = true; }, 0);
  });

  window.addEventListener("pageshow", () => {
    send.disabled = false;
    progress.hidden = true;
    askForm.removeAttribute("aria-busy");
    updateLength();
  });
}
