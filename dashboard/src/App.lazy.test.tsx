// dashboard/src/App.lazy.test.tsx — the world editor is only downloaded when it is opened.
//
// The editor carries CodeMirror, more than half of the dashboard's script. Pins that opening the
// dashboard does not load it, that opening the tab does, and that a failed download costs only
// that tab.
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import * as api from './api';

const loaded = { times: 0, fail: false };

beforeEach(() => {
  vi.resetModules();
  // Registered again for each test: a mocked module keeps its first outcome otherwise.
  vi.doMock('./world/WorldEditor', () => {
    loaded.times += 1;
    if (loaded.fail) throw new Error('Failed to fetch dynamically imported module');
    return { default: () => <p>编辑器到了</p> };
  });
  loaded.times = 0;
  loaded.fail = false;
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
});

afterEach(() => {
  cleanup();
  vi.doUnmock('./world/WorldEditor');
  vi.restoreAllMocks();
});

async function openDashboard() {
  // A fresh copy of the app each time: React.lazy keeps the outcome of its first import.
  const fresh = await import('./api');
  vi.spyOn(fresh, 'fetchAuthSession').mockResolvedValue({
    mode: 'development',
    auth_required: false,
    authenticated: true,
    principal: {
      principal_id: 'dev',
      username: 'dev',
      kind: 'service',
      role: 'admin',
      scopes: ['read', 'operate', 'accounts:manage'],
      via: 'open-development',
    },
  } as api.AuthSession);
  vi.spyOn(fresh, 'fetchConfig').mockResolvedValue({ has_key: true } as api.ConfigStatus);
  vi.spyOn(fresh, 'fetchPersistentWorlds').mockResolvedValue({ worlds: [] });
  vi.spyOn(fresh, 'fetchUsageSummary').mockReturnValue(new Promise(() => {}));
  const { default: App } = await import('./App');
  render(<App />);
  await screen.findByText(/没有开着的世界/);
}

it('does not download the editor until its tab is opened', async () => {
  await openDashboard();
  expect(loaded.times).toBe(0);

  fireEvent.click(screen.getByRole('tab', { name: '世界编辑' }));
  await screen.findByText('编辑器到了');
  expect(loaded.times).toBe(1);
});

it('keeps the rest of the dashboard working when the download fails', async () => {
  loaded.fail = true;
  await openDashboard();

  fireEvent.click(screen.getByRole('tab', { name: '世界编辑' }));
  await screen.findByText(/这一页没能打开/);
  expect(screen.getByRole('button', { name: '刷新页面' })).toBeTruthy();

  fireEvent.click(screen.getByRole('tab', { name: '世界' }));
  await screen.findByText(/没有开着的世界/);
});
