/**
 * Integration tests for the route shape introduced by
 * dev_docs/v2/08_emulator_profiles_navigation.md, redirects, the
 * `/emulators/:slug` exception, and the promoted-Profiles no-`:slug`-route
 * fix, exercised against the real page/route-array exports main.tsx wires up.
 *
 * main.tsx itself is not imported: it self-mounts into `document.getElementById('root')`
 * as a module side effect (`ReactDOM.createRoot(...).render(...)`) and is wrapped
 * in FirstRunGuard/RequireAuth, which are orthogonal to this doc's routing shape.
 * Instead this file reconstructs the same nesting from the same building blocks
 * main.tsx consumes (`Software`+`softwareTabRoutes`, `Emulators`+`emulatorsTabRoutes`,
 * `System`+`systemTabRoutes`, `CollectionDetail` and `EmulatorDetail`), verified against main.tsx's actual route
 * declarations (read directly, not assumed from the doc's prose) before writing
 * this file.
 */
import { screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route, useLocation } from 'react-router-dom';
import { cleanup, render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AppProvider } from '@/context/AppContext';
import { ToastProvider } from '@/ui/ToastProvider';
import Software from '@/pages/Software';
import { softwareTabRoutes } from '@/pages/Software/tabs';
import CollectionDetail from '@/pages/Software/CollectionDetail';
import Emulators from '@/pages/Emulators';
import { emulatorsTabRoutes } from '@/pages/Emulators/tabs';
import EmulatorDetail from '@/pages/Emulators/EmulatorDetail';
import System from '@/pages/System';
import { systemTabRoutes } from '@/pages/System/tabs';
import NotFound from '@/pages/NotFound';
import { apiFetch } from '@/api/client';

let queryClient: QueryClient | undefined;

afterEach(async () => {
  cleanup();
  if (queryClient) {
    await queryClient.cancelQueries();
    queryClient.clear();
    queryClient = undefined;
  }
  vi.resetAllMocks();
});

vi.mock('@/api/client', () => ({
  apiFetch: vi.fn(),
  ApiError: class ApiError extends Error {
    status: number;
    detail: string;
    constructor(status: number, detail: string) {
      super(detail);
      this.status = status;
      this.detail = detail;
      this.name = 'ApiError';
    }
  },
}));

vi.mock('@/components/layout/TopBar', () => ({
  default: ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="topbar">{children}</div>
  ),
}));

vi.mock('@/pages/Emulators/components/OverviewTab', () => ({
  OverviewTab: () => <div data-testid="overview-tab">overview-tab</div>,
}));

vi.mock('@/pages/Emulators/components/RomPackTab', () => ({
  RomPackTab: () => <div data-testid="rompack-tab">rompack-tab</div>,
}));

vi.mock('@/pages/Emulators/components/ExtensionsTab', () => ({
  ExtensionsTab: () => <div data-testid="extensions-tab">extensions-tab</div>,
}));

vi.mock('@/pages/Emulators/components/LimitationsTab', () => ({
  LimitationsTab: () => <div data-testid="limitations-tab">limitations-tab</div>,
}));

function mockApiGenerically() {
  vi.mocked(apiFetch).mockImplementation((url) => {
    if (typeof url !== 'string') {
      throw new Error(`Unexpected non-string apiFetch arg: ${String(url)}`);
    }

    if (url.includes('/api/v1/auth/me')) {
      return Promise.resolve({ id: 'test-user', email: 'test@example.com', username: 'test' });
    }

    if (url.includes('/api/v1/profile-items')) {
      return Promise.resolve({ items: [], total: 0, limit: 200, offset: 0 });
    }

    if (url.includes('/api/v1/bios')) {
      return Promise.resolve({ items: [], total: 0, limit: 200, offset: 0 });
    }

    if (url === '/api/v1/emulator-items') {
      return Promise.resolve([]);
    }

    if (url.includes('/api/v1/emulator-items/') && url.endsWith('/status')) {
      return Promise.resolve({ status: 'idle', binary_detected: false, error: null });
    }

    // System/Health.tsx renders these unconditionally once loaded (storageFootprint.categories.map(...),
    // summary.library.total, etc.), the bare-array catch-all below is truthy but shapeless, so without
    // these explicit branches both queries resolving to [] crashes the /system tests.
    if (url === '/api/v1/health/storage') {
      return Promise.resolve({
        categories: [],
        total_bytes: 0,
        last_updated: new Date().toISOString(),
      });
    }

    if (url === '/api/v1/health/summary') {
      return Promise.resolve({
        environments: { total: 0, healthy: 0, degraded: 0, unconfigured: 0 },
        library: { total: 0 },
        drives: { total: 0 },
        extensions: { total: 0 },
        emulators: { total: 0, installed: 0 },
        bios: { total: 0, present: 0 },
        rom_packs: { total: 0, installed: 0 },
      });
    }

    return Promise.resolve([]);
  });
}

function LocationDisplay() {
  const location = useLocation();
  return <div data-testid="location-display">{location.pathname}</div>;
}

function renderAt(initialPath: string) {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <AppProvider>
            <Routes>
              <Route path="/software" element={<Software />}>
                {softwareTabRoutes}
              </Route>
              <Route path="/software/games/:slug" element={<CollectionDetail />} />
              <Route path="/emulators" element={<Emulators />}>
                {emulatorsTabRoutes}
              </Route>
              <Route path="/emulators/:slug" element={<EmulatorDetail />} />
              <Route path="/system" element={<System />}>
                {systemTabRoutes}
              </Route>
              <Route path="*" element={<NotFound />} />
            </Routes>
            <LocationDisplay />
          </AppProvider>
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

async function expectFinalPath(path: string) {
  await waitFor(() => {
    expect(screen.getByTestId('location-display')).toHaveTextContent(path);
  });
}

describe('Section redirects (dev_docs/v2/08_emulator_profiles_navigation.md)', () => {
  it('/system redirects to /system/health (default-tab convention)', async () => {
    mockApiGenerically();
    renderAt('/system');
    await expectFinalPath('/system/health');
    // The path alone would also pass on a 404, so check the tab really mounted.
    await waitFor(() => {
      expect(screen.getByRole('link', { name: 'Health' })).toHaveAttribute('aria-current', 'page');
    });
  });

  it('/emulators redirects to /emulators/emulators (default-tab convention)', async () => {
    mockApiGenerically();
    renderAt('/emulators');
    await expectFinalPath('/emulators/emulators');
    // The default tab is the existing, unchanged Emulators list.
    await waitFor(() => {
      expect(screen.getByText(/no emulators found/i)).toBeInTheDocument();
    });
  });

  it('/software redirects to /software/games, confirmed as the actual default tab from Software/index.tsx, not assumed', async () => {
    mockApiGenerically();
    renderAt('/software');
    await expectFinalPath('/software/games');
    // Post-EntityListPage-cutover copy: EntityListPage's generic empty state
    // is "No {entityLabelPlural} yet" (see templates/EntityListPage.tsx),
    // replacing the old bespoke Games.tsx-only "Your software library is
    // empty" heading.
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: /no games yet/i })).toBeInTheDocument();
    });
  });
});

describe('/emulators/:slug exception (Locked decision 13), static tab segments resolve first', () => {
  it.each([
    ['/emulators/emulators', /no emulators found/i],
    ['/emulators/bios', /no bios requirements/i],
    ['/emulators/rom-packs', /no rom packs/i],
    ['/emulators/profiles', /no launch profiles/i],
  ] as const)(
    '%s resolves to the static tab, not the /:slug dynamic route',
    async (segmentPath, marker) => {
      mockApiGenerically();
      renderAt(segmentPath);
      await expectFinalPath(segmentPath);
      await waitFor(() => {
        expect(screen.getByText(marker)).toBeInTheDocument();
      });
      // If the dynamic route had swallowed this path, EmulatorDetail would render
      // an <h1> falling back to the raw slug text (e.g. "bios") instead.
      expect(screen.queryByText('bios', { selector: 'h1' })).not.toBeInTheDocument();
    },
  );

  it('/emulators/:slug still resolves to EmulatorDetail for a real (non-reserved) slug', async () => {
    mockApiGenerically();
    // Remove is admin only, so this test signs in an admin.
    const generic = vi.mocked(apiFetch).getMockImplementation()!;
    const admin = { id: 'test-user', username: 'test', is_admin: true };
    vi.mocked(apiFetch).mockImplementation((url, init) => {
      if (url === '/api/v1/auth/me') return Promise.resolve(admin);
      if (url === '/api/v1/auth/refresh') return Promise.resolve({ user: admin });
      return generic(url, init);
    });
    renderAt('/emulators/dosbox-x');
    await expectFinalPath('/emulators/dosbox-x');
    // EmulatorDetail's heading falls back to the raw slug when the catalog
    // entry isn't found in `entry?.name ?? slug`, a reliable, page-specific
    // marker that this is EmulatorDetail and not NotFound or a tab route.
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'dosbox-x' })).toBeInTheDocument();
    });
    // Defense-in-depth beyond the fallback heading: neither button is gated on
    // the catalog entry being found. The back button always renders and Remove
    // needs an admin user, so they stay a reliable EmulatorDetail-specific
    // signal even if some future unrelated page adopted the same `?? slug`
    // fallback heading pattern.
    expect(screen.getByRole('button', { name: '← Emulators' })).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: 'Remove' })).toBeInTheDocument();
  });
});

describe('Profiles has no per-profile route (Locked decision 11, reconciles an earlier inconsistent revision)', () => {
  it('/emulators/profiles/some-slug is not a registered route, shows the top-level Not Found', async () => {
    mockApiGenerically();
    renderAt('/emulators/profiles/some-slug');
    // No `/emulators/profiles/:slug` route exists, so this falls through to the
    // top-level 404. It does NOT redirect and does NOT render Profiles with a
    // specific profile selected (there is no such concept).
    expect(await screen.findByRole('heading', { name: 'Page not found' })).toBeInTheDocument();
    await expectFinalPath('/emulators/profiles/some-slug');
  });
});
