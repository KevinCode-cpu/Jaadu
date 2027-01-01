(() => {
  const shell = document.querySelector('.shell');
  const compact = window.matchMedia('(max-width: 1000px)');
  const panels = [
    { id: 'pipeline', side: 'left', min: 224, initial: 280, max: 440 },
    { id: 'trace', side: 'right', min: 240, initial: 320, max: 540 }
  ];
  const minChat = 480;
  let priority = panels[0];

  function preferenceKey(panel) {
    return 'jaadu.width.' + panel.id + (compact.matches ? '.drawer' : '.desktop');
  }

  function restoreWidth(panel) {
    let saved;
    try {
      saved = Number(localStorage.getItem(preferenceKey(panel)));
    } catch {
      // Storage may be disabled in a private browser.
    }
    panel.preferred = saved > 0 ? saved : null;
  }

  function layout() {
    const available = shell.clientWidth;
    if (compact.matches) {
      for (const panel of panels) {
        panel.upper = Math.min(480, available - 16);
        panel.lower = Math.min(248, panel.upper);
        panel.width = Math.min(panel.upper, Math.max(panel.lower,
          panel.preferred ?? Math.min(360, Math.round(available * 0.86))));
      }
    } else {
      // Refit both sides when resizing the window without losing the saved widths.
      const budget = available - minChat;
      const other = panels.find(panel => panel !== priority);
      for (const panel of panels) {
        panel.lower = panel.min;
        panel.upper = Math.min(panel.max, budget - (panel === priority ? other.min : priority.min));
        panel.width = Math.max(panel.min, Math.min(panel.preferred ?? panel.initial, panel.upper));
      }
      other.width = Math.min(other.width, budget - priority.width);
    }
    for (const panel of panels) {
      panel.slot.style.width = panel.width + 'px';
      panel.handle.setAttribute('aria-valuemin', panel.lower);
      panel.handle.setAttribute('aria-valuemax', panel.upper);
      panel.handle.setAttribute('aria-valuenow', panel.width);
      panel.handle.setAttribute('aria-valuetext', panel.width + ' pixels');
    }
  }

  function resize(panel, width) {
    if (!compact.matches) priority = panel;
    panel.preferred = Math.max(panel.lower, Math.min(panel.upper, Math.round(width)));
    layout();
  }

  function saveWidth(panel) {
    try {
      localStorage.setItem(preferenceKey(panel), panel.width);
      if (!compact.matches) localStorage.setItem('jaadu.lastPanel', panel.id);
    } catch {
      // The chosen width still applies to this page.
    }
  }

  for (const panel of panels) {
    const slot = document.getElementById(panel.id + 'Slot');
    const dialog = document.getElementById(panel.id + 'Dialog');
    const handle = slot.querySelector('.panel-grip');
    const direction = panel.side === 'left' ? 1 : -1;
    panel.slot = slot;
    panel.handle = handle;
    panel.dialog = dialog;
    document.querySelector('[aria-controls="' + dialog.id + '"]').addEventListener('click', () => {
      dialog.showModal();
    });
    slot.querySelector('.panel-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('click', event => {
      if (event.target === dialog) dialog.close();
    });

    let drag = null;
    handle.addEventListener('pointerdown', event => {
      if (event.button !== 0 || drag) return;
      handle.setPointerCapture(event.pointerId);
      drag = { x: event.clientX, width: panel.width, pointer: event.pointerId };
      handle.classList.add('dragging');
    });
    handle.addEventListener('pointermove', event => {
      if (drag?.pointer !== event.pointerId) return;
      resize(panel, drag.width + direction * (event.clientX - drag.x));
    });
    handle.addEventListener('pointerup', event => {
      if (drag?.pointer !== event.pointerId) return;
      const width = drag.width + direction * (event.clientX - drag.x);
      if (dialog.open && width < panel.lower - 40) {
        dialog.close();
        resize(panel, drag.width);
      } else {
        resize(panel, width);
        saveWidth(panel);
      }
    });
    handle.addEventListener('lostpointercapture', () => {
      drag = null;
      handle.classList.remove('dragging');
    });
    handle.addEventListener('keydown', event => {
      const widths = {
        ArrowLeft: panel.width - direction * 16,
        ArrowRight: panel.width + direction * 16,
        Home: panel.lower,
        End: panel.upper
      };
      if (!Object.hasOwn(widths, event.key)) return;
      event.preventDefault();
      resize(panel, widths[event.key]);
      saveWidth(panel);
    });
  }

  function switchLayout() {
    try {
      const lastPanel = localStorage.getItem('jaadu.lastPanel');
      priority = panels.find(panel => panel.id === lastPanel) ?? panels[0];
    } catch {
      // Retain the current priority when storage is unavailable.
    }
    for (const panel of panels) {
      panel.dialog.close();
      if (compact.matches) panel.dialog.append(panel.slot);
      else if (panel.side === 'left') shell.prepend(panel.slot);
      else shell.append(panel.slot);
      restoreWidth(panel);
    }
    layout();
  }

  compact.addEventListener('change', switchLayout);
  window.addEventListener('resize', layout);
  switchLayout();
})();
