'use strict';

const initializeDemo = () => {
  const toastElement = document.getElementById('demoToast');
  const showToast = document.getElementById('showToast');
  const taskForm = document.getElementById('taskForm');
  const taskModal = document.getElementById('taskModal');

  showToast?.addEventListener('click', () => {
    bootstrap.Toast.getOrCreateInstance(toastElement).show();
  });

  taskForm?.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!taskForm.checkValidity()) {
      event.stopPropagation();
      taskForm.classList.add('was-validated');
      taskForm.reportValidity();
      return;
    }
    bootstrap.Modal.getOrCreateInstance(taskModal).hide();
    bootstrap.Toast.getOrCreateInstance(toastElement).show();
  });

  taskModal?.addEventListener('hidden.bs.modal', () => {
    taskForm?.reset();
    taskForm?.classList.remove('was-validated');
  });
};

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializeDemo, { once: true });
} else {
  initializeDemo();
}
