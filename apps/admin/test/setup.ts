import { afterEach } from 'vitest';
import { cleanup } from '@testing-library/preact';

if (!window.matchMedia) {
  Object.defineProperty(window, 'matchMedia', { value: (media: string) => ({
    matches: false, media, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; },
  }) });
}
afterEach(() => { cleanup(); });
