import type { ReactNode } from 'react';
import { Navigate, Route } from 'react-router-dom';
import type { TabConfig } from './TabbedLayout';

/**
 * Builds the child `<Route>` elements for a section mounted with `TabbedLayout`,
 * from the same `tabs` config passed to the component, so the tab bar and the
 * routing table are declared once, not duplicated. One route per visible tab,
 * plus an index redirect to the first visible tab's segment. There is no
 * catch-all: a hidden or nonexistent sub-path matches nothing here, so it goes
 * to whatever else the app's routes match, normally the top-level Not Found.
 *
 * Usage (in whatever module declares the app's routes):
 *
 *   const tabs: TabConfig[] = [...]
 *   <Route path="/emulators" element={<TabbedLayout tabs={tabs} title="Emulators" />}>
 *     {buildTabRoutes(tabs)}
 *   </Route>
 */
export function buildTabRoutes(tabs: TabConfig[]): ReactNode[] {
  const visibleTabs = tabs.filter((tab) => tab.visible !== false);
  const defaultSegment = visibleTabs[0]?.segment;
  const routes: ReactNode[] = visibleTabs.map((tab) => (
    <Route key={tab.segment} path={tab.segment} element={tab.element} />
  ));
  if (defaultSegment) {
    routes.push(
      <Route
        key="__tabbed-layout-index"
        index
        element={<Navigate to={defaultSegment} replace />}
      />,
    );
  }
  return routes;
}
