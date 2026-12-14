// Client-only bridge between the admin assistant's `navigate_to` action and
// already-mounted admin pages. `router.push(route)` to the route you are ALREADY
// on is a no-op in the App Router, so a client page that fetches its data in a
// mount `useEffect` never re-fetches (e.g. creating an automation block, whose
// `on_success_ui` navigates to /admin/automations/blocks while you are already there —
// the new block wouldn't appear). The navigate handler broadcasts this event on
// every navigation; a page listens and reloads when `detail.route` is its own.
export const AGENT_NAVIGATE_EVENT = "collhive:agent-navigate";

export interface AgentNavigateDetail {
  route: string;
}
