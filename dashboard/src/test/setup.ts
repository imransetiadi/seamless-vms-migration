import '@testing-library/jest-dom/vitest';
import { cleanup, configure } from '@testing-library/react';
import { afterEach } from 'vitest';

// findBy*/waitFor default to 1 s; give a busy CI machine some headroom (failures still fail).
configure({ asyncUtilTimeout: 3_000 });

afterEach(() => {
  cleanup();
  try {
    window.sessionStorage.clear();
    window.localStorage.clear();
  } catch {
    // storage unavailable in this environment — nothing to clear
  }
});

// jsdom gaps used by the app (theme, charts, scroll restoration).
if (typeof window !== 'undefined') {
  if (!window.matchMedia) {
    window.matchMedia = (query: string): MediaQueryList =>
      ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => undefined,
        removeListener: () => undefined,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        dispatchEvent: () => false,
      }) as MediaQueryList;
  }
  if (!('ResizeObserver' in window)) {
    class ResizeObserverStub {
      readonly callback: ResizeObserverCallback;
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback;
      }
      observe(): void {}
      unobserve(): void {}
      disconnect(): void {}
    }
    (window as unknown as { ResizeObserver: unknown }).ResizeObserver = ResizeObserverStub;
  }
  window.scrollTo = (() => undefined) as typeof window.scrollTo;

  // jsdom implements no canvas: getContext reports "Not implemented" with a stack trace, then answers
  // null. axe-core measures a control's visible text on a canvas to leave icon ligatures out, so every
  // a11y check printed that trace in a green run (audit F-10). Answer null as jsdom does, unreported.
  HTMLCanvasElement.prototype.getContext = (() => null) as typeof HTMLCanvasElement.prototype.getContext;

  // jsdom has no layout: give Recharts' ResponsiveContainer a real size so charts render their SVG
  // in tests (and axe-core checks it) instead of warning about a 0×0 container.
  const originalRect = HTMLElement.prototype.getBoundingClientRect;
  HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect(this: HTMLElement) {
    if (this.classList.contains('recharts-responsive-container')) {
      return { x: 0, y: 0, top: 0, left: 0, right: 640, bottom: 240, width: 640, height: 240, toJSON: () => ({}) } as DOMRect;
    }
    return originalRect.call(this);
  };
  // Recharts 3.11.3 measures the layout size, not the transformed one: the content box from clientWidth/
  // clientHeight, the border box from offsetWidth/offsetHeight. jsdom reports 0 for all four; give the
  // container the same 640×240 as above, as a browser does for a box without padding or border
  for (const [prop, size] of [
    ['clientWidth', 640],
    ['clientHeight', 240],
    ['offsetWidth', 640],
    ['offsetHeight', 240],
  ] as const) {
    // clientWidth/clientHeight live on Element.prototype, offsetWidth/offsetHeight on HTMLElement.prototype
    const original =
      Object.getOwnPropertyDescriptor(HTMLElement.prototype, prop) ?? Object.getOwnPropertyDescriptor(Element.prototype, prop);
    Object.defineProperty(HTMLElement.prototype, prop, {
      configurable: true,
      get(this: HTMLElement) {
        if (this.classList.contains('recharts-responsive-container')) return size;
        return original?.get?.call(this) ?? 0;
      },
    });
  }
}
