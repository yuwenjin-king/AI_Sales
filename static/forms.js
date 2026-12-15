// CSP-safe replacements for inline event handlers in server-rendered pages.
document.addEventListener('submit', (event) => {
  const message = event.target.dataset && event.target.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
}, true);

document.addEventListener('input', (event) => {
  const field = event.target;
  if (!field.dataset || !field.dataset.seats) return;
  const output = field.form && field.form.querySelector('output');
  if (output) {
    output.textContent = (Math.round(Number(field.value) * 100) * Number(field.dataset.seats) / 100).toFixed(2);
  }
});
