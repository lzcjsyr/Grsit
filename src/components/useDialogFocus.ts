import { useLayoutEffect, useRef } from "react";

function tabStops(dialog: HTMLElement) {
  return [...dialog.querySelectorAll<HTMLElement>(
    'button, input, select, textarea, a[href], summary, [tabindex], [contenteditable="true"]',
  )].filter(element => element.tabIndex >= 0 && !element.matches(":disabled") &&
    !element.closest("[inert]") && element.getClientRects().length &&
    getComputedStyle(element).visibility === "visible");
}

export function useDialogFocus(enabled = true) {
  const ref = useRef<HTMLElement>(null);

  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!enabled || !dialog) return;

    const previous = document.activeElement;
    (tabStops(dialog)[0] ?? dialog).focus({ preventScroll: true });
    const keepTabInside = (event: KeyboardEvent) => {
      if (event.key !== "Tab" || event.defaultPrevented || !dialog.getClientRects().length) return;
      const active = document.activeElement;
      const focusedDialog = active?.closest('[aria-modal="true"]');
      if (focusedDialog && focusedDialog !== dialog) return;

      const stops = tabStops(dialog);
      const edge = event.shiftKey ? stops[0] : stops.at(-1);
      if (!active || !dialog.contains(active) || active === dialog || active === edge) {
        event.preventDefault();
        ((event.shiftKey ? stops.at(-1) : stops[0]) ?? dialog).focus();
      }
    };

    document.addEventListener("keydown", keepTabInside);
    return () => {
      document.removeEventListener("keydown", keepTabInside);
      const active = document.activeElement;
      if (previous instanceof HTMLElement && previous.isConnected &&
        (active === document.body || dialog.contains(active))) {
        previous.focus({ preventScroll: true });
      }
    };
  }, [enabled]);

  return ref;
}
